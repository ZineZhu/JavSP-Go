"""从av-wiki抓取数据"""
import logging
import re


from javsp.web.base import *
from javsp.web.exceptions import *
from javsp.datatype import MovieInfo

logger = logging.getLogger(__name__)
base_url = 'https://av-wiki.net'

# 页面上女优名与番号表头的可能写法（与可用的油猴脚本保持一致）
NAME_KEYS = ('AV女優名', '女優名', '出演者', '名前', '女優')
ID_KEYS = ('メーカー品番', '品番')


def clean_actress_name(name: str) -> str:
    """去除艺名中的括号备注（如别名）和空白，过滤占位符"""
    name = re.sub(r'\(.*?\)|（.*?）', '', name)
    name = re.sub(r'\s+', '', name).strip()
    return '' if name == '＊＊＊' else name


def parse_data(movie: MovieInfo):
    """从网页抓取并解析指定番号的数据
    Args:
        movie (MovieInfo): 要解析的影片信息，解析后的信息直接更新到此变量内
    """
    # 带尾部斜杠直接返回 200，避免 301 重定向带来的额外请求
    movie.url = url = f'{base_url}/{movie.dvdid}/'
    resp = request_get(url, delay_raise=True)
    if resp.status_code == 404:
        raise MovieNotFoundError(__name__, movie.dvdid)
    html = resp2html(resp)

    cover_tag = html.xpath("//header/div/a[@class='image-link-border']/img")
    if cover_tag:
        try:
            srcset = cover_tag[0].get('srcset').split(', ')
            src_set_urls = {}
            for src in srcset:
                url, width = src.split()
                width = int(width.rstrip('w'))
                src_set_urls[width] = url
            max_pic = sorted(src_set_urls.items(), key=lambda x:x[0], reverse=True)
            movie.cover = max_pic[0][1]
        except:
            movie.cover = cover_tag[0].get('src')
    # 改版后的页面已移除 div/cite/a；标题与元数据从 article-body 和 dl.dltable 的 dt/dd 配对解析
    body_list = html.xpath("//section[@class='article-body']")
    title_list = body_list[0].xpath("div/p/text()") if body_list else []
    title = title_list[0].strip().replace(f"【{movie.dvdid}】", '') if title_list else ''
    info_list = html.xpath("//dl[contains(@class, 'dltable')]")
    if not info_list:
        raise MovieNotFoundError(__name__, movie.dvdid)
    info = info_list[0]
    data = {}
    for dt in info.xpath('dt'):
        dd = dt.getnext()
        if dd is None or dd.tag != 'dd':
            continue
        key = dt.text_content().strip()
        a_tags = dd.xpath('a')
        if a_tags:
            dd_txt = [a.text_content().strip() for a in a_tags]
            if key not in NAME_KEYS:    # 只有女优名以列表的数据格式保留
                dd_txt = dd_txt[0] if dd_txt else ''
        else:
            text = dd.text_content().strip()
            dd_txt = [s for s in re.split(r'[,，、・/\s]+', text) if s] if key in NAME_KEYS else text
        data[key] = dd_txt

    ATTR_MAP = {'メーカー': 'producer', 'シリーズ': 'serial', '配信開始日': 'publish_date'}
    for key, attr in ATTR_MAP.items():
        setattr(movie, attr, data.get(key))
    for key in ID_KEYS:
        if data.get(key):
            movie.dvdid = data[key]
            break
    actress = next((data[key] for key in NAME_KEYS if key in data), None)
    if isinstance(actress, str):
        actress = [actress]
    if actress is not None:
        actress = [name for name in (clean_actress_name(x) for x in actress) if name]
    movie.actress = actress or None
    movie.title = title
    if not title or not movie.cover:
        raise MovieNotFoundError(__name__, movie.dvdid)
    movie.uncensored = False    # 服务器在日本且面向日本国内公开发售，不会包含无码片


if __name__ == "__main__":
    import pretty_errors
    pretty_errors.configure(display_link=True)

    movie = MovieInfo('259LUXU-593')
    try:
        parse_data(movie)
        print(movie)
    except CrawlerError as e:
        logger.error(e, exc_info=1)
