"""从MissAV抓取数据（页面规则对应油猴脚本 MissAV BONG v0.12）"""
import atexit
import logging
import os
import queue
import re
import threading
import time
from urllib.parse import urljoin, urlparse

from lxml import html as lxml_html
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from javsp.avid import guess_av_type
from javsp.config import Cfg, CrawlerID
from javsp.cookiecloud import cookies_for_url
from javsp.datatype import MovieInfo
from javsp.web.base import Request, get_resp_text, resp2html
from javsp.web.exceptions import *


logger = logging.getLogger(__name__)
permanent_url = 'https://missav.ai'
# 允许在 network.proxy_free 中为 missav 指定免代理镜像，未配置时使用官网
_proxy_free = Cfg().network.proxy_free.get(CrawlerID.missav)
base_url = str(_proxy_free).rstrip('/') if _proxy_free else permanent_url

CF_MARKERS = ('ray id', 'cf-ray', '请稍候', 'checking your browser', 'just a moment')
ACCEPT_LANGUAGE = 'ja,en-US;q=0.9,en;q=0.8,zh-CN;q=0.7'
# MissAV站点固定宣传语（<p class="text-gray-500 text-base">），部分影片页会误填进og:description
SITE_PROMO_TEXT = ('オンラインで無料ハイビジョンAV映画を、ダウンロード不要で飽きるまで存分に見られます、'
                   '遅滞なく高速再生、10万本以上の動画、毎日更新、動画の再生中に広告が表示されない、'
                   'シリアル番号、女優、またはシリーズ名で動画を検索できます。')

# Playwright 会话（常驻专用线程，默认最小化窗口，仅CF质询时弹出，人工过 Turnstile 后跨影片复用）
_PLAYWRIGHT = None
_PW_CONTEXT = None
_PW_PAGE = None
_PW_CDP = None
_PW_WINDOW_ID = None
_PW_NETWORK_BLOCKED = False
# 浏览器原生屏蔽多媒体/广告资源（不使用 context.route：Python层请求钩子会触发CF质询）
BLOCKED_URL_PATTERNS = [
    '*://*/*.m3u8*', '*://*/*.mp4*', '*://*/*.m4s*', '*://*/*.webm*',
    '*://*/*.mp3*', '*://*/*.m4a*', '*://*/hls/*', '*://*/dash/*',
    '*://*.googlevideo.com/*',
]
_PW_LOCK = threading.Lock()
_PW_READY = threading.Event()
_PW_START_ERROR = None
_PW_CMD_Q = None
_PW_RES_Q = None
_PW_THREAD = None


def _is_cloudflare_block(resp, text: str) -> bool:
    """与油猴脚本 isCloudflareBlock 一致的拦截判定"""
    if resp.status_code in (403, 503):
        return True
    lower = text.lower()
    return 'cloudflare' in lower and any(marker in lower for marker in CF_MARKERS)


def _looks_like_cf_challenge(text: str, title: str = '') -> bool:
    """判断浏览器页面是否仍停留在Cloudflare质询页"""
    lower = (text or '').lower()
    title_lower = (title or '').lower()
    cf_title_words = ('just a moment', 'attention required', 'checking your browser', 'しばらくお待ち')
    # 正常详情页会内嵌Turnstile脚本/标记，标题是影片名时不能被HTML标记误判为质询
    if title_lower and not any(k in title_lower for k in cf_title_words):
        return False
    if any(k in title_lower for k in cf_title_words):
        return True
    if any(k in lower for k in ('cf-challenge-running', 'challenge-platform',
                                'turnstile-wrapper', 'cf-browser-verification')):
        return True
    return 'cloudflare' in lower and any(marker in lower for marker in CF_MARKERS)


def _parse_manual_cookies() -> dict:
    """解析环境变量 JAVSP_MISSAV_COOKIE 中的 'name=value; ...' 字符串"""
    raw = os.environ.get('JAVSP_MISSAV_COOKIE', '').strip()
    result = {}
    for part in raw.split(';'):
        if '=' in part:
            key, value = part.strip().split('=', 1)
            if key.strip():
                result[key.strip()] = value.strip()
    return result


def _apply_credentials() -> bool:
    """导入Cookie/UA并重建Request；返回是否获得cf_clearance。
    优先级：手动环境变量 > CookieCloud。不再读取本机Edge/Chrome Cookie。
    """
    global request
    cloud_cookies = cookies_for_url(base_url)
    manual_cookies = _parse_manual_cookies()
    ua = os.environ.get('JAVSP_MISSAV_UA', '').strip()
    request = Request(use_scraper=True)
    request.headers['Accept-Language'] = ACCEPT_LANGUAGE
    if ua:
        request.headers['User-Agent'] = ua
    request.cookies.update({**cloud_cookies, **manual_cookies})
    return 'cf_clearance' in request.cookies


def _get_proxy_setting():
    """直接使用 config.yml 中 network.proxy_server 作为 Playwright 代理"""
    proxy = Cfg().network.proxy_server
    if not proxy:
        return None
    proxy = str(proxy).strip()
    if not proxy:
        return None
    if not re.match(r'^(https?|socks5h?)://', proxy, re.I):
        proxy = 'http://' + proxy
    parsed = urlparse(proxy)
    setting = {'server': f'{parsed.scheme}://{parsed.hostname}:{parsed.port}' if parsed.port
               else f'{parsed.scheme}://{parsed.netloc}'}
    if parsed.username:
        setting['username'] = parsed.username
    if parsed.password:
        setting['password'] = parsed.password
    return setting


def _set_media_blocking(enabled: bool):
    """动态启用/关闭浏览器层多媒体屏蔽；CF质询期必须关闭以免挑战无法完成"""
    global _PW_NETWORK_BLOCKED
    if _PW_CDP is None:
        return
    try:
        if enabled and not _PW_NETWORK_BLOCKED:
            _PW_CDP.send('Network.enable')
            _PW_CDP.send('Network.setBlockedURLs', {'urls': BLOCKED_URL_PATTERNS})
            _PW_NETWORK_BLOCKED = True
        elif not enabled and _PW_NETWORK_BLOCKED:
            _PW_CDP.send('Network.setBlockedURLs', {'urls': []})
            _PW_CDP.send('Network.disable')
            _PW_NETWORK_BLOCKED = False
    except Exception as e:
        logger.debug(f'MissAV: 设置多媒体屏蔽失败(enabled={enabled}): {e}')


def _set_window_minimized(minimized: bool) -> bool:
    """通过CDP设置浏览器窗口最小化/恢复（仅在worker线程内调用）"""
    global _PW_CDP, _PW_WINDOW_ID
    if _PW_CDP is None or _PW_PAGE is None or _PW_PAGE.is_closed():
        return False
    try:
        if _PW_WINDOW_ID is None:
            _PW_WINDOW_ID = _PW_CDP.send('Browser.getWindowForTarget')['windowId']
        _PW_CDP.send('Browser.setWindowBounds', {
            'windowId': _PW_WINDOW_ID,
            'bounds': {'windowState': 'minimized' if minimized else 'normal'},
        })
        return True
    except Exception as e:
        logger.debug(f'MissAV: 设置浏览器窗口状态失败(minimized={minimized}): {e}')
        return False


def _backup_broken_profile(profile_dir: str) -> None:
    """持久化profile损坏时仅改名备份（不删除），让Chromium用干净目录启动"""
    if not os.path.isdir(profile_dir):
        return
    backup = f'{profile_dir}.broken-{time.strftime("%Y%m%d_%H%M%S")}'
    os.rename(profile_dir, backup)
    os.makedirs(profile_dir, exist_ok=True)
    logger.warning(f'MissAV: 浏览器配置目录异常，已备份至 {backup} 并重建')


def _ensure_playwright_page():
    """在常驻worker线程内启动默认最小化的Chromium窗口（使用 config.yml 的代理）"""
    global _PLAYWRIGHT, _PW_CONTEXT, _PW_PAGE, _PW_CDP, _PW_WINDOW_ID, _PW_NETWORK_BLOCKED
    if _PW_PAGE is not None and not _PW_PAGE.is_closed():
        return _PW_PAGE
    # 复用worker线程已启动的Playwright连接，仅在异常重建后为空时才重新启动
    if _PLAYWRIGHT is None:
        _PLAYWRIGHT = sync_playwright().start()
    launch_kwargs = {
        'headless': False,
        'locale': 'ja-JP',
        'args': ['--disable-blink-features=AutomationControlled', '--start-minimized', '--mute-audio'],
        'ignore_default_args': ['--enable-automation'],
    }
    proxy = _get_proxy_setting()
    if proxy:
        launch_kwargs['proxy'] = proxy
        logger.info(f'MissAV: 启动浏览器窗口（默认最小化，仅CF验证时弹出），代理={proxy["server"]}')
    else:
        logger.info('MissAV: 启动浏览器窗口（默认最小化，仅CF验证时弹出），未配置代理')
    # 使用Playwright独立持久化配置目录：过一次Turnstile后可复用，不读写Edge/Chrome Cookie
    profile_dir = os.environ.get('JAVSP_MISSAV_BROWSER_PROFILE') or os.path.join(
        os.getenv('LOCALAPPDATA') or os.environ.get('TEMP') or '.', 'JavSP', 'missav-playwright-profile')
    os.makedirs(profile_dir, exist_ok=True)
    try:
        _PW_CONTEXT = _PLAYWRIGHT.chromium.launch_persistent_context(profile_dir, **launch_kwargs)
    except Exception as e:
        if not any(k in str(e).lower() for k in FATAL_BROWSER_ERRORS):
            raise
        logger.warning(f'MissAV: 浏览器启动即关闭，判定为配置目录损坏，重建后重试: {str(e).splitlines()[0]}')
        _backup_broken_profile(profile_dir)
        _PW_CONTEXT = _PLAYWRIGHT.chromium.launch_persistent_context(profile_dir, **launch_kwargs)
    _PW_PAGE = _PW_CONTEXT.pages[0] if _PW_CONTEXT.pages else _PW_CONTEXT.new_page()
    _PW_CDP = _PW_CONTEXT.new_cdp_session(_PW_PAGE)
    _PW_WINDOW_ID = None
    _PW_NETWORK_BLOCKED = False
    # 在浏览器网络层直接屏蔽多媒体，不经过Python请求钩子以免触发CF质询
    _set_media_blocking(True)
    _set_window_minimized(True)
    return _PW_PAGE


FATAL_BROWSER_ERRORS = ('has been closed', 'connection closed', 'target closed',
                        'browser closed', 'epipe', 'broken pipe', 'session closed')


def _stop_page_activity(page):
    """停止页面后台请求，避免退出时driver仍有网络响应写入已关闭管道触发EPIPE"""
    try:
        page.evaluate('window.stop()')
    except Exception:
        pass
    time.sleep(0.5)


def _playwright_fetch(url: str, _retry: bool = True):
    """在常驻worker线程中用默认最小化的浏览器窗口抓取页面，
    仅在检测到CF Turnstile时恢复窗口提示人工验证；结束后重新最小化。
    返回 (html文本, 最终URL, UA)。
    """
    page = _ensure_playwright_page()
    timeout = max(30, int(os.environ.get('JAVSP_MISSAV_BROWSER_TIMEOUT', '300')))
    _set_window_minimized(True)
    _set_media_blocking(True)
    try:
        try:
            page.goto(url, wait_until='commit', timeout=20000)
        except PlaywrightTimeoutError:
            pass  # 页面加载慢或等待人工验证，交由下方轮询处理
        except Exception as e:
            if _retry and any(k in str(e).lower() for k in FATAL_BROWSER_ERRORS):
                logger.warning(f'MissAV: 浏览器窗口异常关闭，重启后重试一次: {e}')
                _close_playwright()
                return _playwright_fetch(url, _retry=False)
            if any(k in str(e).lower() for k in ('err_', 'net::', 'proxy', 'timed out', 'timeout')):
                net_warned = True
                msg = (f'MissAV: 浏览器打开页面失败（网络或代理不可达），已弹出窗口以便查看错误；'
                       f'请检查 config.yml 的 network.proxy_server: {str(e).splitlines()[0]}')
                logger.warning(msg)
                print(msg, flush=True)
                _set_window_minimized(False)
                try:
                    page.bring_to_front()
                except Exception:
                    pass
            raise
        deadline = time.time() + timeout
        warned = False
        net_warned = False
        blank_since = None
        no_content_since = None
        wrong_path_since = None
        detail_wait_since = None
        expected_path = urlparse(url).path.rstrip('/').lower()
        suffix = '/' + expected_path.lstrip('/') if expected_path else ''
        expr = """() => ({
            ready: document.readyState,
            url: location.href,
            ua: navigator.userAgent,
            ogTitle: (document.querySelector('meta[property="og:title"]')||{}).content || "",
            html: document.documentElement ? document.documentElement.outerHTML : ""
        })"""
        while time.time() < deadline:
            try:
                info = page.evaluate(expr)
            except Exception as e:
                msg = str(e)
                if any(k in msg.lower() for k in FATAL_BROWSER_ERRORS):
                    logger.warning(f'MissAV: 浏览器窗口在抓取中关闭: {msg}')
                    _close_playwright()
                    if _retry:
                        return _playwright_fetch(url, _retry=False)
                    raise WebsiteError(f'MissAV: 浏览器窗口异常关闭，重试仍失败: {msg}')
                logger.debug(f'MissAV: 读取浏览器页面状态失败: {msg}')
                time.sleep(1)
                continue
            text = info.get('html') or ''
            current_url = info.get('url') or ''
            current_path = urlparse(current_url).path.rstrip('/').lower()
            # 站点可能给详情页加路径前缀（如 /dm41/ja/HUNTC-100），以目标路径结尾即视为命中
            is_target_path = bool(suffix) and (current_path == expected_path or current_path.endswith(suffix))
            title = ''
            try:
                title = page.title()
            except Exception:
                pass
            # 先识别CF质询与浏览器错误页，避免interactive状态的挑战页被误判为详情页渲染中
            if _looks_like_cf_challenge(text, title):
                no_content_since = None
                wrong_path_since = None
                detail_wait_since = None
                if not warned:
                    warned = True
                    msg = (f'MissAV: 检测到 Cloudflare Turnstile 验证，已弹出浏览器窗口，'
                           f'请在窗口中完成验证（完成后脚本自动继续，最长等待 {timeout} 秒）: {url}')
                    logger.warning(msg)
                    print(msg, flush=True)
                    # 质询期放行页面全部资源（含CF挑战所需资源），并在结束后恢复屏蔽
                    _set_media_blocking(False)
                    _set_window_minimized(False)
                    try:
                        page.bring_to_front()
                    except Exception:
                        pass
                time.sleep(1.5)
                continue
            if not net_warned and (current_url in ('', 'about:blank') or current_url.startswith('chrome-error://')
                    or any(k in title.upper() for k in ('ERR_PROXY', 'ERR_CONNECTION', 'ERR_NAME_NOT_RESOLVED',
                                                        'ERR_TUNNEL', 'ERR_TIMED_OUT'))):
                if blank_since is None:
                    blank_since = time.time()
                elif time.time() - blank_since > 8:
                    net_warned = True
                    msg = (f'MissAV: 浏览器无法加载目标页面（网络或代理不可达），已弹出窗口以便查看错误；'
                           f'请检查 config.yml 的 network.proxy_server: {url}')
                    logger.warning(msg)
                    print(msg, flush=True)
                    _set_window_minimized(False)
                    try:
                        page.bring_to_front()
                    except Exception:
                        pass
            else:
                blank_since = None
            if info.get('ogTitle') and text and is_target_path:
                if info.get('ready') == 'complete' and '品番' in text:
                    logger.debug('MissAV: 已从浏览器窗口取得完整页面HTML')
                    _stop_page_activity(page)
                    _set_media_blocking(True)
                    _set_window_minimized(True)
                    return text, info.get('url') or url, info.get('ua')
                if info.get('ready') == 'complete':
                    if detail_wait_since is None:
                        detail_wait_since = time.time()
                    elif time.time() - detail_wait_since > 30:
                        raise WebsiteError(f'MissAV: 页面详情区未渲染完成: {url}')
                else:
                    detail_wait_since = None
                # 页面已通过验证但详情区尚未渲染完，继续等待
                no_content_since = None
                wrong_path_since = None
                time.sleep(1.5)
                continue
            if info.get('ready') == 'complete':
                if not is_target_path:
                    if wrong_path_since is None:
                        wrong_path_since = time.time()
                        logger.debug(f'MissAV: 页面跳转到非目标地址，继续观察: {info.get("url")}')
                    elif time.time() - wrong_path_since > 15:
                        raise MovieNotFoundError(__name__, expected_path.rsplit('/', 1)[-1])
                elif not info.get('ogTitle'):
                    if no_content_since is None:
                        no_content_since = time.time()
                    elif time.time() - no_content_since > 15:
                        raise MovieNotFoundError(__name__, expected_path.rsplit('/', 1)[-1])
            time.sleep(1.5)
        raise SiteBlocked(f'MissAV: 等待浏览器人工验证超时（{timeout}秒），请检查代理或网络: {url}')
    finally:
        if not net_warned:
            _set_window_minimized(True)


def _playwright_credentials():
    """返回Playwright浏览器上下文中的 (cookies字典, UA)，仅供调用线程写入request"""
    result = {}
    ua = None
    try:
        ua = _PW_PAGE.evaluate('navigator.userAgent')
        for item in _PW_CONTEXT.cookies():
            domain = (item.get('domain') or '').lower().lstrip('.')
            if domain != 'missav.ai' and not domain.endswith('.missav.ai'):
                continue
            expires = item.get('expires', -1)
            if expires and expires > 0 and expires < time.time():
                continue
            result[item['name']] = item.get('value', '')
    except Exception as e:
        logger.debug(f'MissAV: 同步浏览器凭据失败: {e}')
    return result, ua


def _terminate_playwright_driver():
    """关闭管道前终止Node驱动进程，避免其残留事件写入已关闭管道触发EPIPE。
    Playwright的PipeTransport.request_stop直接关闭stdin，若CDP/Frame事件尚未发完，
    Node驱动会向已关闭的stdout写入而报EPIPE。
    """
    try:
        impl = getattr(_PLAYWRIGHT, '_impl_obj', None)
        conn = getattr(impl, '_connection', None)
        proc = getattr(getattr(conn, '_transport', None), '_proc', None)
        if proc is not None and getattr(proc, 'returncode', 0) is None:
            proc.terminate()
            time.sleep(0.5)
    except Exception as e:
        logger.debug(f'MissAV: 终止Playwright驱动进程失败: {e}')


def _close_playwright():
    """关闭Playwright浏览器与驱动进程（仅在worker线程中调用）
    先停用CDP事件源、停止页面后台请求并关闭上下文，排空事件后再终止驱动并停连接，
    避免Node驱动在管道关闭瞬间写入CDP/Frame事件触发EPIPE。
    """
    global _PLAYWRIGHT, _PW_CONTEXT, _PW_PAGE, _PW_CDP, _PW_WINDOW_ID, _PW_NETWORK_BLOCKED
    if _PW_CDP is not None:
        try:
            _set_media_blocking(False)
            _PW_CDP.detach()
        except Exception:
            pass
        time.sleep(0.4)
    if _PW_PAGE is not None:
        try:
            _PW_PAGE.evaluate('window.stop()')
        except Exception:
            pass
    if _PW_CONTEXT is not None:
        try:
            _PW_CONTEXT.close()
        except Exception:
            pass
        time.sleep(1.5)
    if _PLAYWRIGHT is not None:
        _terminate_playwright_driver()
        try:
            _PLAYWRIGHT.stop()
        except Exception:
            pass
    _PLAYWRIGHT = None
    _PW_CONTEXT = None
    _PW_PAGE = None
    _PW_CDP = None
    _PW_WINDOW_ID = None
    _PW_NETWORK_BLOCKED = False


def _pw_worker_loop():
    """常驻线程：Playwright sync API 绑定的线程，避免 JavSP 多线程调度导致跨线程错误"""
    global _PLAYWRIGHT, _PW_START_ERROR
    try:
        _PLAYWRIGHT = sync_playwright().start()
    except Exception as e:
        _PW_START_ERROR = e
        _PW_READY.set()
        return
    _PW_READY.set()
    while True:
        cmd = _PW_CMD_Q.get()
        if cmd is None:
            break
        action, payload = cmd
        try:
            if action == 'fetch':
                result = _playwright_fetch(payload)
            elif action == 'credentials':
                result = _playwright_credentials()
            else:
                result = None
            _PW_RES_Q.put(('ok', result))
        except Exception as e:
            _PW_RES_Q.put(('err', e))
        finally:
            _PW_CMD_Q.task_done()
    _close_playwright()


def _pw_call(action: str, payload=None, timeout: float = 120):
    """由任意爬虫线程向常驻Playwright线程提交命令并等待结果"""
    global _PW_THREAD, _PW_CMD_Q, _PW_RES_Q, _PW_START_ERROR, _PW_READY
    with _PW_LOCK:
        if _PW_THREAD is None or not _PW_THREAD.is_alive():
            _PW_START_ERROR = None
            _PW_READY.clear()
            _PW_CMD_Q = queue.Queue()
            _PW_RES_Q = queue.Queue()
            _PW_THREAD = threading.Thread(target=_pw_worker_loop, name='javsp-missav-playwright', daemon=True)
            _PW_THREAD.start()
        cmd_q, res_q = _PW_CMD_Q, _PW_RES_Q
    if not _PW_READY.wait(timeout=20):
        raise WebsiteError('MissAV: 浏览器自动化启动超时')
    if _PW_START_ERROR is not None:
        raise WebsiteError(f'MissAV: 浏览器自动化启动失败: {_PW_START_ERROR}')
    cmd_q.put((action, payload))
    try:
        status, value = res_q.get(timeout=timeout)
    except queue.Empty:
        raise SiteBlocked(f'MissAV: 浏览器自动化响应超时（{timeout}秒）')
    if status == 'err':
        raise value
    return value


@atexit.register
def _pw_shutdown():
    """主进程退出前优雅关闭常驻浏览器线程"""
    with _PW_LOCK:
        if _PW_THREAD is not None and _PW_THREAD.is_alive() and _PW_CMD_Q is not None:
            try:
                _PW_CMD_Q.put(None, timeout=1)
                _PW_THREAD.join(timeout=15)
            except Exception:
                pass


def _browser_fetch(url: str):
    """用常驻可见Playwright窗口抓取页面，返回 (lxml文档, 最终URL)"""
    timeout = max(30, int(os.environ.get('JAVSP_MISSAV_BROWSER_TIMEOUT', '300')))
    text, final_url, ua = _pw_call('fetch', url, timeout=timeout + 30)
    if ua:
        request.headers['User-Agent'] = ua
    cookies, ua = _pw_call('credentials', timeout=15)
    request.cookies.update(cookies)
    html = lxml_html.fromstring(text)
    html.make_links_absolute(final_url, resolve_base_href=True)
    return html, final_url


def _label_spans(html, label: str):
    """查找textContent.trim()恰好等于指定标签的span"""
    return html.xpath('//span[normalize-space(.)=$label]', label=label)


def _span_text(html, label: str) -> str:
    """对应油猴脚本 getSpanText: 取标签span之后第一个非空 span 文本"""
    for label_span in _label_spans(html, label):
        parent = label_span.getparent()
        if parent is not None:
            spans = parent.xpath('.//span')
            if label_span in spans:
                for span in spans[spans.index(label_span) + 1:]:
                    txt = span.text_content().strip()
                    if txt and txt != label:
                        return txt
        for sibling in label_span.itersiblings():
            txt = sibling.text_content().strip()
            if txt and txt != label:
                return txt
    return ''


def _container_link_texts(html, label: str) -> list:
    """对应油猴脚本 getContainerLinkTexts: 取标签span所在父容器内所有链接文本"""
    for label_span in _label_spans(html, label):
        parent = label_span.getparent()
        if parent is not None:
            return [txt for txt in (a.text_content().strip() for a in parent.xpath('.//a')) if txt]
    return []


def _split_text(raw: str) -> list:
    """对应油猴脚本 getSpanTextArray 的分隔规则"""
    return [s.strip() for s in re.split(r'[、,/\s]+', raw) if s.strip()]


def _clean_actress_name(name: str) -> str:
    """去除女优名中的括号备注（别名等）"""
    return re.sub(r'（.*?）|\(.*?\)', '', name).strip()


def _og_content(html, prop: str) -> str:
    values = html.xpath(f'//meta[@property="{prop}"]/@content')
    return values[0].strip() if values else ''


def _strip_id_from_title(title: str, ids) -> str:
    """JavSP的title约定不含番号，移除og:title开头的番号前缀"""
    for dvdid in ids:
        if dvdid and title.upper().startswith(dvdid.upper()):
            rest = title[len(dvdid):].lstrip(' -_[]【】〔〕:：')
            return rest.strip() or title
    return title


def _query_id(dvdid: str) -> str:
    """JavSP识别FC2番号时会剥掉PPV，MissAV查询路径需补回FC2-PPV-前缀"""
    if not dvdid:
        return dvdid
    if guess_av_type(dvdid) == 'fc2' and not re.match(r'^FC2[-_]PPV[-_]', dvdid, re.I):
        return 'FC2-PPV-' + dvdid.split('-', 1)[-1]
    return dvdid


def parse_data(movie: MovieInfo):
    """解析指定番号的影片数据，结果原地写入movie"""
    _apply_credentials()
    orig_id = movie.dvdid
    query_id = _query_id(orig_id)
    url = f'{base_url}/ja/{query_id}'
    movie.url = url
    force_browser = os.environ.get('JAVSP_MISSAV_FORCE_BROWSER', '').strip().lower() in ('1', 'true', 'yes')
    if force_browser:
        html, final_url = _browser_fetch(url)
        _parse_document(html, movie, orig_id, query_id, final_url)
        return

    resp = request.get(url, delay_raise=True)
    text = get_resp_text(resp, encoding='utf-8')
    if _is_cloudflare_block(resp, text):
        # 用户可能刚在浏览器通过验证，重新导入Cookie/UA后重试一次
        if _apply_credentials() and 'cf_clearance' in request.cookies:
            resp = request.get(url, delay_raise=True)
            text = get_resp_text(resp, encoding='utf-8')
    if _is_cloudflare_block(resp, text):
        logger.info('MissAV: 常规请求被Cloudflare拦截，切换到可见Playwright浏览器窗口抓取')
        html, final_url = _browser_fetch(url)
        _parse_document(html, movie, orig_id, query_id, final_url)
        return
    if resp.status_code == 404:
        raise MovieNotFoundError(__name__, movie.dvdid)
    if resp.status_code != 200:
        raise WebsiteError(f'MissAV: 非预期状态码 {resp.status_code}: {url}')

    _parse_document(resp2html(resp, encoding='utf-8'), movie, orig_id, query_id, resp.url)


def _parse_document(html, movie, orig_id, query_id, final_url):
    """从已获取的MissAV页面HTML中提取影片信息"""
    og_title = _og_content(html, 'og:title')
    if not og_title:
        raise MovieNotFoundError(__name__, movie.dvdid)

    raw_id = _span_text(html, '品番:')
    if raw_id:
        movie.dvdid = raw_id
    movie.url = final_url
    movie.title = _strip_id_from_title(og_title, (raw_id, orig_id, query_id))
    # 严格对应油猴脚本 parsePage: meta[property="og:description"]，不回退到页面<p>等元素
    plot = _og_content(html, 'og:description')
    # 部分影片页的og:description被站点填成宣传语（与<p class="text-gray-500 text-base">相同），并非剧情
    promo_texts = {SITE_PROMO_TEXT}
    for p in html.xpath('//p[contains(concat(" ", normalize-space(@class), " "), " text-gray-500 ")'
                        ' and contains(concat(" ", normalize-space(@class), " "), " text-base ")]'):
        txt = p.text_content().strip()
        if txt:
            promo_texts.add(txt)
    if any(promo in plot for promo in promo_texts if promo):
        plot = ''
    movie.plot = plot or None
    cover = _og_content(html, 'og:image')
    if cover:
        movie.cover = urljoin(movie.url, cover)

    premiered = _span_text(html, '配信開始日:')
    if premiered:
        movie.publish_date = premiered.replace('/', '-')
    director = _span_text(html, '監督:')
    if director:
        movie.director = director
    producer = _span_text(html, 'メーカー:')
    if producer:
        movie.producer = producer
    series = _span_text(html, 'シリーズ:')
    if series:
        movie.serial = series

    genres = _container_link_texts(html, 'ジャンル:') or _split_text(_span_text(html, 'ジャンル:'))
    if genres:
        movie.genre = genres

    actresses = _container_link_texts(html, '女優:') or _split_text(_span_text(html, '女優:'))
    actresses = list(dict.fromkeys(a for a in (_clean_actress_name(x) for x in actresses) if a))
    if actresses:
        movie.actress = actresses


if __name__ == "__main__":
    import pretty_errors
    pretty_errors.configure(display_link=True)

    movie = MovieInfo('FC2-681980')
    try:
        parse_data(movie)
        print(movie)
    except CrawlerError as e:
        logger.error(e, exc_info=1)
