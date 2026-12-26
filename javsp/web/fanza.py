"""从fanza抓取数据"""
import os
import re
import sys
import json
import logging
from typing import Dict, List, Tuple
from urllib.parse import urljoin

from lxml import html as lxml_html

from javsp.web.base import Request, resp2html
from javsp.web.exceptions import *
from javsp.config import Cfg
from javsp.datatype import MovieInfo


logger = logging.getLogger(__name__)
base_url = 'https://www.dmm.co.jp'
# 初始化Request实例（要求携带已通过R18认证的cookies，否则会被重定向到认证页面）
request = Request()
request.cookies = {'age_check_done': '1'}
request.headers['Accept-Language'] = 'ja,en-US;q=0.9'


# DMM当前主要条目位于mono/dvd，digital/videoa详情页会301跳转到新的播放器页面
_PRODUCT_PRIORITY = {'mono': 10, 'digital': 8, 'monthly': 2, 'rental': 1}
_TYPE_PRIORITY = {'dvd': 10, 'videoa': 8, 'anime': 6, 'nikkatsu': 5, 'doujin': 4, 'ppr': 2, 'paradisetv': 1}
# 参考tampermonkey_scripts/fanza.txt：番号在DMM上会带前缀，搜索无结果时可用这些前缀兜底
_FALLBACK_PREFIXES = ['2k', '4k', 'h', 'h_', 'd', 'd_', 'v', 'v_', 'm', 'm_', '1',
                      '118', '139', '1324', '1f', '1s']


def sort_search_result(result: List[Dict]):
    """排序搜索结果"""
    scores = {i['url']:(_PRODUCT_PRIORITY.get(i['product'], 0), _TYPE_PRIORITY.get(i['type'], 0)) for i in result}
    sorted_result = sorted(result, key=lambda x:scores[x['url']], reverse=True)
    return sorted_result


def _url_parts(url: str) -> Tuple[str, str, str]:
    """从详情页URL提取 (product, type, cid)"""
    match = re.search(r'/(digital|mono|monthly|rental)/([a-z]+)/-/detail/=/cid=([^/?]+)', url)
    if match:
        return match.group(1), match.group(2), match.group(3)
    return '', '', ''


def get_urls_of_cid(cid: str) -> List[Dict]:
    """通过FANZA搜索页查找番号对应的真实详情页URL。

    DMM的cid带有类似'h_254'/'h_346'的前缀，无法由番号直接推算，
    因此先从新版搜索页反查；搜索无结果时再尝试常见前缀。
    """
    search_url = f'{base_url}/search/?redirect=1&enc=UTF-8&category=&searchstr={cid}&commit.x=0&commit.y=0'
    r = request.get(search_url)
    if r.status_code == 404:
        raise MovieNotFoundError(__name__, cid)
    html = resp2html_wrapper(r)
    # 新版搜索页为Next.js，详情页链接直接位于a/@href；兼容旧版ul#list结构
    links = html.xpath("//a[contains(@href, '/detail/=/cid=')]/@href")
    parsed_result = {}
    for url in links:
        url = urljoin(base_url, url.split('?')[0])
        product, type_, real_cid = _url_parts(url)
        if not real_cid:
            continue
        parsed_result.setdefault(real_cid, []).append({'product': product, 'type': type_, 'url': url})
    if not parsed_result:
        # 兜底：按油猴脚本的前缀规则直接探测详情页
        low_cid = cid.replace('-', '').lower()
        for prefix in ['', *_FALLBACK_PREFIXES]:
            url = f'{base_url}/mono/dvd/-/detail/=/cid={prefix}{low_cid}/'
            try:
                r = request.get(url, delay_raise=True)
            except Exception:
                continue
            if r.status_code == 200 and '品番' in r.text:
                parsed_result.setdefault(f'{prefix}{low_cid}', []).append(
                    {'product': 'mono', 'type': 'dvd', 'url': url})
                break
    if not parsed_result:
        logger.debug(f'FANZA搜索无结果: {cid}')
        raise MovieNotFoundError(__name__, cid)
    flat = [item for items in parsed_result.values() for item in items]
    # 同一cid下去掉重复URL，优先与原始番号数字完全一致的主条目
    unique = {}
    for item in flat:
        unique.setdefault(item['url'], item)
    return sort_search_result(list(unique.values()))


def resp2html_wrapper(resp):
    html = resp2html(resp)
    text = html.text_content()
    if ('not available in your region' in text.lower()
            or 'お住まいの地域からご利用になれません' in text):
        raise SiteBlocked('FANZA不允许从当前IP所在地区访问，请检查你的网络和代理服务器设置')
    elif '/login/' in resp.url:
        raise SiteBlocked('FANZA要求当前IP登录账号才可访问，请尝试更换为日本IP')
    return html


def parse_data(movie: MovieInfo):
    """解析指定番号的影片数据"""
    cid = movie.cid or movie.dvdid
    if not cid:
        raise MovieNotFoundError(__name__, str(cid))
    if movie.cid and not movie.dvdid:
        # 以cid为数据源时直接访问mono/dvd详情页
        direct_url = f'{base_url}/mono/dvd/-/detail/=/cid={movie.cid}/'
        r = request.get(direct_url, delay_raise=True)
        if r.status_code == 200:
            html = resp2html_wrapper(r)
            parse_dvd_page(movie, html)
            movie.url = direct_url
            return
    urls = get_urls_of_cid(cid)
    for index, d in enumerate(urls):
        func_name = f"parse_{d['type']}_page"
        if func_name in globals():
            parse_func = globals()[func_name]
        else:
            logger.debug(f"不知道怎么解析 fanza {d['type']} 的页面: {d['url']}")
            continue
        r = request.get(d['url'], delay_raise=True)
        if r.status_code == 404:
            continue
        html = resp2html_wrapper(r)
        old_url = movie.url
        movie.url = d['url']
        try:
            parse_func(movie, html)
            break
        except Exception:
            movie.url = old_url
            logger.debug(f"Fail to parse {d['url']}", exc_info=True)
            if index == len(urls) - 1:
                logger.warning(f"在fanza查找到的cid={cid}的影片页面均解析失败")
                raise


def _row_text(html, label: str) -> str:
    """对应油猴脚本getText: 在mg-b20表格中按标签文本查找对应的值"""
    for row in html.xpath("//table[contains(@class,'mg-b20')]//tr"):
        if label in row.text_content():
            tds = row.xpath('./td')
            if len(tds) > 1:
                val = tds[1].text_content().strip()
                return '' if val == '----' else val
    return ''


def _split_tokens(text: str) -> list:
    """按空白字符切分并去重（兼容DMM页面中的不间断空格）"""
    return list(dict.fromkeys(t for t in re.split(r'\s+', text) if t))


def _clean_actress(name: str) -> str:
    return re.sub(r'[（(][^）)]*[）)]', '', name).strip()


_NOTICE_KEYWORDS = ('注文方法', '詳しくはこちら', 'ご覧ください', '対象商品です')


def _clean_plot_elem(elem) -> str:
    """保留<br>换行，去除其余HTML标签与空行"""
    raw = lxml_html.tostring(elem, encoding='unicode')
    raw = re.sub(r'<br\s*/?>', '\n', raw, flags=re.I)
    lines = [line.strip() for line in re.sub(r'<[^>]+>', '', raw).splitlines() if line.strip()]
    return '\n'.join(lines)


def _extract_plot(html) -> str:
    """只提取剧情简介，排除外层div中的促销/配送等非剧情文本。

    FANZA的mono/dvd页面剧情位于<p class="mg-b20">，其外层div.mg-b20.lh4还包含
    「特典・セット商品情報」「セール」「コンビニ受取」等无关内容。
    """
    candidates = html.xpath("//p[normalize-space(@class)='mg-b20']")
    if not candidates:
        candidates = html.xpath(
            "//p[contains(concat(' ', normalize-space(@class), ' '), ' mg-b20 ')]"
        )
    if not candidates:
        # 回退：外层容器中的直接<p>子节点（跳过促销div）
        candidates = html.xpath(
            "//div[contains(@class,'mg-b20') and contains(@class,'lh4')]/p"
        )
    for elem in candidates:
        text = _clean_plot_elem(elem)
        if text and not any(k in text for k in _NOTICE_KEYWORDS):
            return text
    return ''


def parse_dvd_page(movie: MovieInfo, html):
    """解析mono/dvd影片页面布局（对应tampermonkey_scripts/fanza.txt的parsePage）"""
    title_elems = html.xpath("//*[@id='title']")
    if title_elems:
        title = title_elems[0].text_content().strip()
    else:
        # 回退：从<title>中去掉FANZA站点名后缀
        page_titles = html.xpath('//title/text()')
        title = re.split(r'\s*-\s*(?:アダルト|単品アダルト|FANZA)', page_titles[0])[0].strip() if page_titles else ''
    if not title:
        raise WebsiteError('FANZA页面结构已变化，无法获取标题')

    cover_tags = (html.xpath('//meta[@property="og:image"]/@content')
                  or html.xpath("//img[@name='package-image']/@src"))
    cover = urljoin(base_url, cover_tags[0].strip()) if cover_tags else None

    date_str = _row_text(html, '発売日') or _row_text(html, '配信開始日')
    if date_str:
        movie.publish_date = date_str.replace('/', '-')
    duration_match = re.search(r'\d+', _row_text(html, '収録時間'))
    if duration_match:
        movie.duration = duration_match.group(0)
    movie.director = _row_text(html, '監督') or None
    movie.producer = _row_text(html, 'メーカー') or None
    movie.serial = _row_text(html, 'シリーズ') or None

    genre = _split_tokens(_row_text(html, 'ジャンル'))
    genre_id = []
    for tag in html.xpath("//td[contains(.,'ジャンル')]/following-sibling::td/a[contains(@href,'article=keyword') or contains(@href,'?keyword=')]"):
        gid = tag.get('href', '').split('=')[-1].strip('/')
        if gid and gid not in genre_id:
            genre_id.append(gid)

    plot = _extract_plot(html)

    # 演员：优先展开链接，回退出演者文本（油猴脚本同名逻辑）
    actress = []
    performer_links = html.xpath("//span[@id='performer']/a/text()")
    if performer_links:
        actress = list(dict.fromkeys(a for a in (_clean_actress(t) for t in performer_links) if a))
    if not actress:
        actor_text = _row_text(html, '出演者').replace('▼すべて表示する', '')
        actress = list(dict.fromkeys(a for a in (_clean_actress(t) for t in _split_tokens(actor_text)) if a))
    if html.xpath("//a[@id='a_performer']"):
        cid_match = re.search(r'cid=([^/?]+)', movie.url or '')
        if cid_match:
            performer_url = f'{base_url}/mono/dvd/-/detail/performer/=/cid={cid_match.group(1)}/'
            try:
                r2 = request.get(performer_url, delay_raise=True)
                if r2.status_code == 200:
                    h2 = resp2html_wrapper(r2)
                    names = [a.text_content() for a in h2.xpath('//a')]
                    expanded = [_clean_actress(t) for t in names]
                    expanded = [a for a in expanded if a and 'すべて表示する' not in a]
                    if expanded:
                        actress = list(dict.fromkeys(expanded))
            except Exception as e:
                logger.debug(f'展开FANZA演员列表失败: {e}')

    preview_pics = (html.xpath("//a[@name='sample-image']/img/@src")
                    or html.xpath("//a[@name='sample-image']/img/@data-lazy"))
    preview_pics = [urljoin(base_url, src.strip()) for src in preview_pics if src.strip()]

    score_tags = html.xpath("//p[@class='d-review__average']/strong/text()")
    if score_tags:
        match = re.search(r'\d+', score_tags[0])
        if match:
            movie.score = f'{float(match.group()) * 2:.2f}'
    else:
        score_img = html.xpath("//td[text()='平均評価：']/following-sibling::td//img/@src")
        if score_img:
            raw_score = int(score_img[0].split('/')[-1].split('.')[0])
            if raw_score > 0:
                movie.score = f'{raw_score / 5:.2f}'

    # 只记录DMM内部cid，不覆盖dvdid：respect_site_avid投票时不能把目录名改成h_254spz1037
    movie.cid = _row_text(html, '品番') or (movie.cid if movie.cid else None)
    movie.title = title
    movie.cover = cover
    movie.genre = genre
    movie.genre_id = genre_id
    movie.actress = actress
    movie.plot = plot
    movie.preview_pics = preview_pics
    movie.uncensored = False    # 服务器在日本且面向日本国内公开发售，不会包含无码影片


def parse_videoa_page(movie: MovieInfo, html):
    """解析AV影片的页面布局"""
    title = html.xpath("//div[@class='hreview']/h1/text()")[0]
    # 注意: 浏览器在渲染时会自动加上了'tbody'字段，但是原始html网页中并没有，因此xpath解析时还是要按原始网页的来
    container = html.xpath("//table[@class='mg-b12']/tr/td")[0]
    cover = container.xpath("//div[@id='sample-video']/a/@href")[0]
    # 采用'配信開始日'作为发布日期: https://www.zhihu.com/question/57513172/answer/153219083
    date_tag = container.xpath("//td[text()='配信開始日：']/following-sibling::td/text()")
    if date_tag:
        movie.publish_date = date_tag[0].strip().replace('/', '-')
    duration_str = container.xpath("//td[text()='収録時間：']/following-sibling::td/text()")[0].strip()
    match = re.search(r'\d+', duration_str)
    if match:
        movie.duration = match.group(0)
    # 女优、导演、系列：字段不存在时，匹配将得到空列表。暂未发现有名字不显示在a标签中的情况
    actress = container.xpath("//span[@id='performer']/a/text()")
    director_tag = container.xpath("//td[text()='監督：']/following-sibling::td/a/text()")
    if director_tag:
        movie.director = director_tag[0].strip()
    serial_tag = container.xpath("//td[text()='シリーズ：']/following-sibling::td/a/text()")
    if serial_tag:
        movie.serial = serial_tag[0].strip()
    producer_tag = container.xpath("//td[text()='メーカー：']/following-sibling::td/a/text()")
    if producer_tag:
        movie.producer = producer_tag[0].strip()
    # label: 大意是某个系列策划用同样的番号，例如ABS打头的番号label是'ABSOLUTELY PERFECT'，暂时用不到
    # label_tag = container.xpath("//td[text()='レーベル：']/following-sibling::td/a/text()")
    # if label_tag:
    #     label = label_tag[0].strip()
    # fanza会把促销信息也写进genre……因此要根据tag指向的链接类型进行筛选
    genre_tags = container.xpath("//td[text()='ジャンル：']/following-sibling::td/a[contains(@href,'?keyword=') or contains(@href,'article=keyword')]")
    genre, genre_id = [], []
    for tag in genre_tags:
        genre.append(tag.text.strip())
        genre_id.append(tag.get('href').split('=')[-1].strip('/'))
    cid = container.xpath("//td[text()='品番：']/following-sibling::td/text()")[0].strip()
    plot = container.xpath("//div[contains(@class, 'mg-b20 lh4')]/text()")[0].strip()
    preview_pics = container.xpath("//a[@name='sample-image']/img/@src")
    score_tag = container.xpath("//p[@class='d-review__average']/strong/text()")
    if score_tag:
        match = re.search(r'\d+', score_tag[0].strip())
        if match:
            score = float(match.group()) * 2
            movie.score = f'{score:.2f}'
    else:
        score_img = container.xpath("//td[text()='平均評価：']/following-sibling::td/img/@src")
        if score_img:
            movie.score = int(score_img[0].split('/')[-1].split('.')[0]) # 00, 05 ... 50

    if Cfg().crawler.hardworking:
        # 预览视频是动态加载的，不在静态网页中
        video_url = f'{base_url}/service/digitalapi/-/html5_player/=/cid={movie.cid}'
        try:
            html2 = request.get_html(video_url)
            script = html2.xpath("//script[contains(text(),'getElementById(\"dmmplayer\")')]/text()")[0].strip()
            match = re.search(r'\{.*\}', script)
            # 主要是为了捕捉json.loads的异常，但是也借助try-except判断是否正则表达式是否匹配
            try:
                data = json.loads(match.group())
                video_url = data.get('src')
                if video_url and video_url.startswith('//'):
                    video_url = 'https:' + video_url
                movie.preview_video = video_url
            except Exception as e:
                logger.debug('解析视频地址时异常: ' + repr(e))
        except Exception as e:
            logger.debug('获取预览视频失败: ' + repr(e))

    movie.cid = cid
    movie.title = title
    movie.cover = cover
    movie.actress = actress
    movie.genre = genre
    movie.genre_id = genre_id
    movie.plot = plot
    movie.preview_pics = preview_pics
    movie.uncensored = False    # 服务器在日本且面向日本国内公开发售，不会包含无码片


def parse_anime_page(movie: MovieInfo, html):
    """解析动画影片的页面布局"""
    title = html.xpath("//h1[@id='title']/text()")[0]
    container = html.xpath("//table[@class='mg-b12']/tr/td")[0]
    cover = container.xpath("//img[@name='package-image']/@src")[0]
    date_str = container.xpath("//td[text()='発売日：']/following-sibling::td/text()")[0].strip()
    publish_date = date_str.replace('/', '-')
    duration_tag = container.xpath("//td[text()='収録時間：']/following-sibling::td/text()")
    if duration_tag:
        movie.duration = duration_tag[0].strip().replace('分', '')
    serial_tag = container.xpath("//td[text()='シリーズ：']/following-sibling::td/a/text()")
    if serial_tag:
        movie.serial = serial_tag[0].strip()
    producer_tag = container.xpath("//td[text()='メーカー：']/following-sibling::td/a/text()")
    if producer_tag:
        movie.producer = producer_tag[0].strip()
    genre_tags = container.xpath("//td[text()='ジャンル：']/following-sibling::td/a[contains(@href,'article=keyword')]")
    genre, genre_id = [], []
    for tag in genre_tags:
        genre.append(tag.text.strip())
        genre_id.append(tag.get('href').split('=')[-1].strip('/'))
    cid = container.xpath("//td[text()='品番：']/following-sibling::td/text()")[0].strip()
    plot = container.xpath("//div[@class='mg-b20 lh4']/p")[0].text_content().strip()
    preview_pics = container.xpath("//a[@name='sample-image']/img/@data-lazy")
    score_img = container.xpath("//td[text()='平均評価：']/following-sibling::td/img/@src")[0]
    score = int(score_img.split('/')[-1].split('.')[0]) # 00, 05 ... 50

    movie.cid = cid
    movie.title = title
    movie.cover = cover
    movie.publish_date = publish_date
    movie.genre = genre
    movie.genre_id = genre_id
    movie.plot = plot
    movie.score = f'{score/5:.2f}'  # 转换为10分制
    movie.preview_pics = preview_pics
    movie.uncensored = False    # 服务器在日本且面向日本国内公开发售，不会包含无码片


parse_ppr_page = parse_dvd_page
parse_nikkatsu_page = parse_videoa_page
parse_doujin_page = parse_anime_page


if __name__ == "__main__":
    import pretty_errors
    pretty_errors.configure(display_link=True)
    logger.root.handlers[1].level = logging.DEBUG

    movie = MovieInfo(cid='d_aisoft3356')
    try:
        parse_data(movie)
        print(movie)
    except CrawlerError as e:
        logger.error(e, exc_info=1)
