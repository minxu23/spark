"""Mac 上添加剪藏：Mac 应用抓好正文（跟手机共用 Clipper），交到这里；
这里跟手机收进剪藏一样（apps/mobile-ios/Spark/Clips.swift 的 ClipProcessor）：下图片、写摘要和标签、
全英文的逐段翻译、按手机的写法存一篇（core/clip_compose.py）、更新索引。一次只做一篇，在后台跑。"""
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
import unicodedata
import uuid
from datetime import datetime

from core import clip_compose, clips, doctime, jobs, layout, remote_tasks, vault, vault_events

_LOCK = threading.RLock()
_JOBS = {}
# 任务注册表（core/jobs.REGISTRY）：剪藏、论文、信息文章补译共用这一个任务位，登记成一类；/api/activity 从那里数
jobs.REGISTRY.register('clips', table=lambda: _JOBS, lock=_LOCK)
_KEEP_SECONDS = 24 * 3600    # 做完的任务留一天、最多 40 个，Mac 应用查得到结果就行
_KEEP_DONE = 40
_MAX_MARKDOWN = 2_000_000
_SUMMARY_IMAGES = 6           # 纯图片的文章最多给模型看几张（同手机 ClipProcessor.shots）
_IMAGE_EDGE = 1280


def status(job_id):
    return jobs.REGISTRY.handle('clips', job_id).snapshot()


def active_count():
    """剪藏任务位上在跑的任务数（0 或 1）。/api/activity 不调它，直接问注册表。"""
    return jobs.REGISTRY.count('clips')


def _text(raw, key, limit, required=False):
    v = raw.get(key, '')
    if not isinstance(v, str) or len(v) > limit or (required and not v.strip()):
        raise remote_tasks.TaskError(f'剪藏的 {key} 不对')
    return v


def parse(raw, folder=clips.CLIPS_DIR):
    """Mac 应用交来的：{article: {url, title, source, published, publishedAt, markdown, images, titleGuessed, imagesOnly}, note}
    folder：存到哪个文章文件夹（默认剪藏，论文是 clips.PAPERS_DIR，补抓信息文章时是那个订阅的文件夹），图片键按它拼。"""
    a = raw.get('article') if isinstance(raw, dict) else None
    if not isinstance(a, dict):
        raise remote_tasks.TaskError('剪藏内容格式不对')
    article = {
        'url': _text(a, 'url', 2000, required=True),
        'title': _text(a, 'title', 500).strip(),
        'source': _text(a, 'source', 200),
        'published': _text(a, 'published', 10),
        'publishedAt': _text(a, 'publishedAt', 40),   # 知道发表时刻时：ISO 8601 带时差（旧版 Mac 应用不带）
        'markdown': _text(a, 'markdown', _MAX_MARKDOWN),
        'titleGuessed': a.get('titleGuessed') is True,
        'imagesOnly': a.get('imagesOnly') is True,
    }
    # X 贴文的视频（只存链接）：直链必须是 https 的 mp4，时长 0 到 12 小时；不合格的当没有，不挡住剪藏
    video = a.get('videoUrl')
    has_direct = isinstance(video, str) and clip_compose.video_url_ok(video)
    if has_direct:
        article['videoUrl'] = video
    elif a.get('videoLink') is True:
        article['videoLink'] = True   # 有视频但没有 mp4 直链：只写标记，「下载视频」交给 yt-dlp
    if has_direct or a.get('videoLink') is True:
        seconds = a.get('videoSeconds')
        if isinstance(seconds, int) and not isinstance(seconds, bool) and 0 < seconds <= 12 * 3600:
            article['videoSeconds'] = seconds
        if a.get('videoGif') is True:
            article['videoGif'] = True
    if not re.match(r'^https?://\S+$', article['url']):
        raise remote_tasks.TaskError('剪藏的链接不对')
    if article['published'] and not re.fullmatch(r'\d{4}-\d{2}-\d{2}', article['published']):
        raise remote_tasks.TaskError('剪藏的发布日期不对')
    if article['publishedAt'] and not isinstance(doctime.parse(article['publishedAt']), datetime):
        raise remote_tasks.TaskError('剪藏的发布时间不对')
    if not article['markdown'].strip() and not article['imagesOnly']:
        raise remote_tasks.TaskError('没有正文')
    images = a.get('images') or {}
    if not isinstance(images, dict) or len(images) > clips.MAX_IMAGES:
        raise remote_tasks.TaskError('剪藏的图片不对')
    article['images'] = {}
    for local, url in images.items():
        key = f'{folder}/{local}'
        if not (isinstance(url, str) and url and clips.image_key_ok_for(folder, key, url)):
            raise remote_tasks.TaskError('剪藏的图片不对')
        article['images'][key] = url
    return article, _text(raw, 'note', 2000).strip()


_BUSY = {'clip': '已有一篇剪藏正在处理，请等它做完', 'video': '已有一个视频正在下载，请等它做完', 'track': '已有一篇信息文章正在翻译，请等它做完',
         'paper': '已有一篇论文正在处理，请等它做完'}


def _new_job(phase, kind='clip', **extra):
    """一次只做一篇。查「有没有在做的」和登记新任务在同一把锁里，前一篇标完成的同时就能接下一篇
    （core/jobs.JobSlots 要等线程退出才还名额，紧接着的请求会被误拒，这里不用它）。
    kind：clip（剪藏）、track（信息文章补译，core/track_translate.py）或 paper（论文，core/papers.py），共用这一个任务位。"""
    def admit(table):
        running = next((j for j in table.values() if not j['done']), None)
        if running:
            raise remote_tasks.TaskError(_BUSY.get(running.get('kind'), _BUSY['clip']))
        jobs.prune_finished(table, retention_seconds=_KEEP_SECONDS, max_completed=_KEEP_DONE)

    job_id = uuid.uuid4().hex
    jobs.REGISTRY.start('clips', job_id, dict(id=job_id, done=False, phase=phase, path='', title='', error='', warning='',
                                              created_at=time.time(), kind=kind, **extra), admit=admit)
    return job_id


def _later_flag(raw):
    """可选的「稍后再读」：later 是 true 才算；别的值（不带、false、字符串）都当没有，旧调用不受影响。"""
    return isinstance(raw, dict) and raw.get('later') is True


def _link_only(raw):
    """存链接（只在带 later 时认）：没给 article，或者给的 article 没有正文。返回 (url, title, note)，不是这种返回 None。"""
    a = raw.get('article')
    if a is not None and not isinstance(a, dict):
        return None
    a = a or {}
    if isinstance(a.get('markdown'), str) and a['markdown'].strip() or a.get('imagesOnly') is True:
        return None
    url = a.get('url') if a.get('url') is not None else raw.get('url')
    title = a.get('title') if a.get('title') is not None else raw.get('title', '')
    if not isinstance(url, str) or len(url) > 2000 or not re.match(r'^https?://\S+$', url.strip()):
        raise remote_tasks.TaskError('剪藏的链接不对')
    if not isinstance(title, str) or len(title) > 500:
        raise remote_tasks.TaskError('剪藏的 title 不对')
    return url.strip(), title.strip(), _text(raw, 'note', 2000).strip()


def start(raw, folder=clips.CLIPS_DIR):
    """新剪藏。可选 later: true（稍后再读）：存下的剪藏文件头带 later: <此刻>；
    这时也可以只给链接（{url, title?, note?, later: true}，或 article 里没有正文）：电脑这边抓正文，抓不到就存一篇占位剪藏。
    不带 later 时跟原来完全一样。
    folder：存到哪个剪藏式文件夹（默认剪藏；论文传 clips.PAPERS_DIR，文件、图片、索引都落在那里）。只由代码传，不从请求里读。"""
    if folder not in clips.CLIP_DIRS:
        raise remote_tasks.TaskError('只能存进剪藏或论文')
    later = doctime.iso(doctime.now()) if _later_flag(raw) else ''
    link = _link_only(raw) if later else None
    if link:
        url, title, note = link
        job_id = _new_job('正在抓取正文')
        _update(job_id, title=title or clip_compose.stub_title(url))
        root = vault.vault_root()
        threading.Thread(target=_run_link, args=(job_id, url, title, note, root, later, folder), daemon=True).start()
        return status(job_id)
    article, note = parse(raw, folder)
    job_id = _new_job('正在下载图片')
    _update(job_id, title=article['title'])
    root = vault.vault_root()
    threading.Thread(target=_run, args=(job_id, article, note, root, later, folder), daemon=True).start()
    return status(job_id)


# ---------------------------------------------------------------- 电脑这边抓正文（存链接、补抓）

def fetch_article(url):
    """按链接抓一篇的正文，返回跟 parse 一样的 article。抓不到抛 RuntimeError。
    用 core/sources 的通用文章抓取（只连公网地址）；Mac 应用自己的 Clipper 抓得更全，抓到了会直接交 article 来。
    网页的正文用跟手机同一套转换（core/html_markdown.to_article）：带图片、链接、列表、表格、代码。
    images 的键是 attachments/<名>（不带文件夹），调用方用 _in_folder 换成存进哪个文件夹的写法。PDF 照旧是纯文字。"""
    from core import html_markdown, sources, x_post
    if x_post.is_x(url):
        # X 的网页要登录、靠脚本渲染，通用抓取拿不到正文：先用公开接口取（同手机 XPost），取不到再退回网页
        try:
            return x_post.fetch_article(url)
        except Exception as e:   # 接口返回的结构不对（缺字段、类型变了）也退回网页，不让它冒到上层
            logging.getLogger(__name__).info('X 链接走接口失败，退回通用抓取：%s', e)
    entry = sources.fetch_generic_article_entry(url)
    article = article_from_entry(url, entry)
    html = entry.get('article_content_html')
    if html and not entry.get('article_text'):
        got = html_markdown.to_article(html, entry.get('body_url') or url, article['title'], whole=True)
        # 转出来的字比段落那份少很多（丢了一节、没有字）：留着纯文字那份（sources.markdown_lost_text）
        if not sources.markdown_lost_text(got['markdown'], sources._html_to_paragraphs(html)):
            article['markdown'] = got['markdown'].strip('\n')[:_MAX_MARKDOWN]
            article['images'] = {k: v for k, v in got['images'].items() if f']({k})' in article['markdown']}
    return article


def _in_folder(article, folder):
    """fetch_article 抓到的图片键（attachments/<名>）换成库内写法 <文件夹>/attachments/<名>；写法不对的不要。"""
    article['images'] = {f'{folder}/{k}': v for k, v in (article.get('images') or {}).items()
                         if clips.image_key_ok_for(folder, f'{folder}/{k}', v)}
    return article


def article_from_entry(url, entry):
    """sources 解析好的一条（fetch_generic_article_entry / article_entry_from_raw 的结果）换成 parse 那样的 article。
    论文抓 arXiv 网页版时也用它（core/papers.py）。"""
    from bs4 import BeautifulSoup
    if entry.get('article_text'):
        markdown = entry['article_text']
    else:
        soup = BeautifulSoup(entry.get('article_content_html') or '', 'html.parser')
        blocks = []
        for el in soup.find_all(['h1', 'h2', 'h3', 'h4', 'p', 'li', 'blockquote', 'pre']):
            if el.find_parent(['li', 'blockquote', 'pre']) and el.name in ('p', 'li'):
                continue
            t = re.sub(r'\s+', ' ', el.get_text()).strip()   # 不加分隔：中文里的粗体前后不多出空格
            if not t:
                continue
            if el.name in ('h1', 'h2', 'h3', 'h4'):
                blocks.append('#' * max(2, int(el.name[1])) + ' ' + t)
            elif el.name == 'li':
                blocks.append('- ' + t)
            elif el.name == 'blockquote':
                blocks.append('> ' + t)
            else:
                blocks.append(t)
        markdown = '\n\n'.join(blocks)
    if not markdown.strip():
        raise RuntimeError('没能在页面里抠出正文')
    when = doctime.entry_published(entry)
    title = str(entry.get('title') or '').strip()
    return {'url': url, 'title': '' if title in ('', 'Untitled', url) else title[:500],
            'source': clip_compose.stub_source(url),
            'published': doctime.day(when).isoformat() if when else '',
            'publishedAt': doctime.iso(when) if isinstance(when, datetime) else '',
            'markdown': markdown[:_MAX_MARKDOWN], 'images': {}, 'titleGuessed': False, 'imagesOnly': False}


def _run_link(job_id, url, title, note, root, later, folder=clips.CLIPS_DIR):
    """存链接：先抓正文，抓到了照常存；抓不到存占位剪藏，任务不算失败，提示里说一句。"""
    try:
        article = _in_folder(fetch_article(url), folder)
    except Exception as e:  # noqa: BLE001  抓不到（打不开、不是文章、超时）都存占位
        _save_stub(job_id, url, title, note, root, later, why=str(e), folder=folder)
        return
    if title:
        article['title'] = title
    elif not article['title']:
        article['title'], article['titleGuessed'] = clip_compose.stub_title(url), True
    _update(job_id, title=article['title'])
    _run(job_id, article, note, root, later, folder)


def _save_stub(job_id, url, title, note, root, later, why='', folder=clips.CLIPS_DIR):
    from core import annotations, atomic
    try:
        captured = doctime.now()
        title = title or clip_compose.stub_title(url)
        rel = _unique_path(root, clip_compose.file_name(title, doctime.day(captured)), folder)
        text = annotations.with_later(clip_compose.render_stub(url, title, note, captured), True, later)
        atomic.write_text(os.path.join(root, *rel.split('/')), text)
        clips.rebuild_index(root, folder)
        tail = f'（{why}）' if why else ''
        _update(job_id, done=True, path=rel, title=title, phase='已保存',
                warning=f'正文没抓到{tail}，先存了标题和链接，之后可以在阅读页补抓正文')
        vault_events.notify('clip_stub')
    except Exception as e:  # noqa: BLE001
        _update(job_id, done=True, error=str(e), phase='保存失败')


# ---------------------------------------------------------------- 占位剪藏补抓正文

def start_refetch(raw):
    """{path: 文章的路径（Spark/剪藏/…md 这样的）, article?: 跟 start 一样的 article（Mac 应用抓好的；不给就电脑这边抓）,
    force?: true, force_shorter?: true}。
    不带 force：只收占位剪藏。带 force：已有正文的文章（剪藏、论文、剪藏写法的信息文章）也重新抓，正文换成抓到的。
    抓到了：照新剪藏的做法写摘要、翻译，换掉原来的正文，去掉 stub；星标、置顶、稍后再读、划线、批注、读后感、
    备注、收录时间、文件名都留着；没变的段落连译文一起留着（track_translate.carry_paragraphs），
    找不到原处的划线放进「以前的划线」（annotations.with_carried）。抓不到：任务报错，文件不动。
    电脑这边抓：信息文章走订阅收文章的那一套（_fetch_for_refetch → fetch_feed_article，不读不写缓存）；
    剪藏、论文、文件夹对不上订阅的信息文章走 fetch_article。
    已有正文的重新抓：新正文明显变短（_much_shorter）时不覆盖，任务报错；force_shorter=true 才照样覆盖
    （只给以后手动用，界面上不带）。旧文件没有「以前的划线」一节、换完却多出这一节的也不写（_new_carried_section：
    旧正文里的代码像「== NULL」会被当成划线，找不到原处）。
    旧写法的信息文章（「## 小结」「## 原文」）不收：换成剪藏写法要等迁移工具，这里不顺手改格式。"""
    rel = raw.get('path') if isinstance(raw, dict) else None
    force = isinstance(raw, dict) and raw.get('force') is True
    force_shorter = isinstance(raw, dict) and raw.get('force_shorter') is True
    if not isinstance(rel, str) or not clips.is_article_path(rel):
        raise remote_tasks.TaskError('只能补抓文章（剪藏、论文、信息）')
    root = vault.vault_root()
    full = os.path.join(root, *rel.split('/'))
    if not os.path.isfile(full):
        raise remote_tasks.TaskError('找不到这篇文章')
    from core import annotations
    text = _read(full)
    if not force and not annotations.is_stub(text):
        raise remote_tasks.TaskError('这篇的正文已经有了，不用补抓')
    if _old_feed(rel, text):
        raise remote_tasks.TaskError('这篇是旧写法的信息文章（「小结」「原文」），还不能重新抓取正文')
    article = None
    if raw.get('article') is not None:
        article, _ = parse({'article': raw['article'], 'note': ''}, clips.article_folder(rel))
    job_id = _new_job('正在抓取正文')
    _update(job_id, path=rel)
    threading.Thread(target=_refetch_run, args=(job_id, rel, article, root, force, force_shorter),
                     daemon=True).start()
    return status(job_id)


# 信息文章重新抓取走订阅收文章的那一套（sources.fetch_source_article）的来源类型。
# wechat 的正文在 feed 里（manifest 没存），substack 是对话文字稿（apps/summit/pipeline）：这两种和别的照旧走 fetch_article
_FEED_REFETCH_TYPES = ('rss', 'article')


def _nfc(path):
    return unicodedata.normalize('NFC', os.path.realpath(path))


def _track_subs():
    """信息订阅列表；读不出来当没有（重新抓取退回 fetch_article）。"""
    from core import subscriptions_store
    try:
        return subscriptions_store.list_all('track')
    except Exception:  # noqa: BLE001
        return []


def feed_entry(root, rel, url, subs):
    """信息文章 rel 所属的订阅和收它时的条目，照 apps/summit/tracking.process_item 的写法拼：
    返回 (订阅, entry, cache_dir)；文件夹对不上任何订阅、来源类型不在 _FEED_REFETCH_TYPES 里返回 None。
    订阅按文件夹认（真实路径、NFC，名字和文件夹可以不一样）。entry 是 .manifest.json 里按文件名找到的那一行
    的 entry（带 id、title：切掉开头重复的标题要用），来源类型取订阅的，url 取文件头的；找不到那一行就只有
    source_type 和 url，不设 id（fetch_source_article 按网址的摘要取缓存名，网址里的斜杠不进文件名）。
    cache_dir 跟收文章时同一个：<订阅文件夹>/.cache/sources。"""
    from core import manifest as core_manifest
    folder_rel, name = rel.replace('\\', '/').strip('/').rsplit('/', 1)
    folder = os.path.join(root, *folder_rel.split('/'))
    want = _nfc(folder)
    sub = next((s for s in subs if isinstance(s, dict) and s.get('folder') and _nfc(s['folder']) == want), None)
    if sub is None or sub.get('source_type') not in _FEED_REFETCH_TYPES:
        return None
    key = unicodedata.normalize('NFC', name)
    try:
        records = core_manifest.load(folder).get('entries') or {}
    except Exception:  # noqa: BLE001  处理记录读不出来：按没有这一行算
        records = {}
    row = next((r for r in records.values() if isinstance(r, dict) and isinstance(r.get('relative_path'), str)
                and unicodedata.normalize('NFC', r['relative_path']) == key), None) or {}
    base = row.get('entry') if isinstance(row.get('entry'), dict) else {}
    entry = {k: v for k, v in base.items() if k in ('id', 'title', 'publish_date', 'publish_at', 'captured_at',
                                                     'publish_guessed', 'categories') and v}
    if url and base.get('url') and _url_key(url) != _url_key(base['url']):
        # 处理记录那一行的网址跟文件头的对不上（去掉查询串也不同）：这行的 id 不可信，去订阅源里按文件头的网址找
        entry.pop('id', None)
    entry['source_type'] = sub['source_type']
    entry['url'] = url or base.get('url') or ''
    return sub, entry, os.path.join(folder, '.cache', 'sources')


def _url_key(url):
    """比网址用：去掉查询串、#后面的和末尾的斜杠。"""
    return str(url).split('#', 1)[0].split('?', 1)[0].rstrip('/')


# 订阅源的解析结果：{订阅地址: (取到的时刻, 条目)}。同一个订阅连着重抓几篇时只下载一次源；FEED_CACHE_SECONDS 后过期
FEED_CACHE_SECONDS = 600
_FEED_CACHE = {}
_FEED_CACHE_LOCK = threading.Lock()


def _feed_items(url):
    """订阅源的条目（sources.fetch_rss_playlist），进程里按地址缓存 FEED_CACHE_SECONDS 秒。取不到的不缓存，抛原来的错。"""
    from core import sources
    now = time.monotonic()
    with _FEED_CACHE_LOCK:
        hit = _FEED_CACHE.get(url)
        if hit and now - hit[0] < FEED_CACHE_SECONDS:
            return hit[1]
    items = sources.fetch_rss_playlist(url).get('entries') or []
    with _FEED_CACHE_LOCK:
        _FEED_CACHE[url] = (now, items)
    return items


def _with_feed_item(sub, entry):
    """RSS 订阅：重新拉一次订阅源，按 id、再按网址找到这一条，把 feed 才有的几项（rss_ 开头：feed 里的正文、语言、
    是不是摘要源）并进 entry，跟订阅检查时交给 process_item 的条目一样。正文只在 feed 里的站（antirez 这类：
    文章页的 <article> 里只有标题）靠它。拉不到、找不到：照旧只用处理记录里那份，去文章页抓。"""
    if sub.get('source_type') != 'rss' or not sub.get('url'):
        return entry
    try:
        items = _feed_items(sub['url'])
    except Exception:  # noqa: BLE001  订阅源打不开、解析不了
        return entry
    eid, url = entry.get('id'), entry.get('url')
    item = (next((e for e in items if eid and e.get('id') == eid), None)
            or next((e for e in items if url and e.get('url') == url), None))
    if item:
        entry.update({k: v for k, v in item.items() if k.startswith('rss_') and v})
    return entry


def fetch_feed_article(sub, entry, cache_dir):
    """按订阅收文章的那一套联网重抓一篇（sources.fetch_source_article，refresh=True：不读也不写缓存），
    换成 parse 那样的 article（照 tracking._article：来源是订阅名）。images 的键是 attachments/<名>，
    调用方用 _in_folder 换成库内写法。
    strict_fetch=True：文章页被拦截、不在、网络出错都往外抛，不拿 feed 里的节选盖掉原来的全文；抓到的仍是节选
    （这批没去文章页、或文章页抠出来的不比节选长）也当没抓到。抓不到正文抛 RuntimeError；FetchBlocked、PageGone 原样抛。"""
    from core import sources
    entry = _with_feed_item(sub, entry)
    got = sources.fetch_source_article(entry, cache_dir, strict_fetch=True, refresh=True)
    if not got or not (got.get('markdown') or '').strip():
        raise RuntimeError('没能在页面里抠出足够的正文内容')
    if got.get(sources.FULLTEXT_SKIPPED_KEY) or (
            entry.get('source_type') == 'rss' and sources._rss_excerpt_result(entry, got.get('paragraphs') or [])):
        raise RuntimeError('只抓到订阅源里的节选，没抓到全文')
    if sources.medium_member_only(entry, got):   # 不登录打开会员文章给的预告页：同节选
        raise RuntimeError('只抓到订阅源里的节选，没抓到全文（Medium 会员文章的预告）')
    when = None if entry.get('publish_guessed') else doctime.entry_published(entry)
    markdown = got['markdown'].strip('\n')[:_MAX_MARKDOWN]
    return {'url': entry.get('url') or '', 'title': str(entry.get('title') or '').strip()[:500],
            'source': sub.get('name') or '',
            'published': doctime.day(when).isoformat() if when else '',
            'publishedAt': doctime.iso(when) if isinstance(when, datetime) else '',
            'markdown': markdown,
            'images': {k: v for k, v in (got.get('images') or {}).items() if f']({k})' in markdown},
            'titleGuessed': False, 'imagesOnly': False}


def _fetch_for_refetch(root, rel, url, folder):
    """重新抓取拿 article：信息文章（订阅对得上、rss/article）走订阅那一套，别的（剪藏、论文、对不上订阅的信息文章）走 fetch_article。"""
    if clips.is_feed_article(rel):
        found = feed_entry(root, rel, url, _track_subs())
        if found is not None:
            return _in_folder(fetch_feed_article(*found), folder)
    return _in_folder(fetch_article(url), folder)


# 重新抓取已有正文的文章：新正文的原文字数不到原来的 SHORTER_RATIO，并且原来的超过 SHORTER_MIN_CHARS 字，不覆盖
SHORTER_RATIO = 0.6
SHORTER_MIN_CHARS = 800


def _plain_chars(markdown):
    """正文的纯文字字数：按块（clip_compose.markdown_blocks）去掉图片、链接地址、标题和加粗的符号、
    划线的「==」、批注号，空白并成一个空格（sources._block_plain）。"""
    from core import sources
    n = 0
    for block in clip_compose.markdown_blocks(markdown or ''):
        t = re.sub(r'\[\^note-\d+\]', '', block).replace('==', '')
        n += len(sources._block_plain(t).replace('**', ''))
    return n


def _much_shorter(old_text, new_markdown, paper=False):
    """新抓的正文比文件里原来的短很多：返回 (新字数, 原字数)，不是返回 None。
    原来的按「原文部分」算：track_translate.original_only 去掉译文后取「## 正文」一节；新的按抓到的 markdown 算。"""
    from core import track_translate
    old_n = _plain_chars(clip_compose.body_of(track_translate.original_only(old_text), paper))
    new_n = _plain_chars(new_markdown)
    if old_n > SHORTER_MIN_CHARS and new_n < old_n * SHORTER_RATIO:
        return new_n, old_n
    return None


CARRIED_ERROR = '重抓后有划线对不上原处，没有写入'


def _new_carried_section(old_text, new_text):
    """旧文件没有「以前的划线」一节，换完正文的新文件却多出了这一节：有划线在新正文里找不到原处。
    重新抓取不写这种结果。旧正文里的代码（「if (x == NULL)」压成一段）会被划线规则当成划线，换正文后就成了这一节里的假划线；
    划线规则（core/annotations）跟手机端对照，不在这里改。"""
    from core import annotations
    def has(t):
        return re.search(rf'(?m)^{re.escape(annotations.CARRIED_HEADING)}$', t or '') is not None
    return not has(old_text) and has(new_text)


def _shorter_error(counts):
    return f'新抓的正文比原来短很多（新 {counts[0]} 字 / 原 {counts[1]} 字），没覆盖'


def _refetch_run(job_id, rel, article, root, force=False, force_shorter=False):
    from core import annotations, atomic, feed_ledger, track_translate
    full = os.path.join(root, *rel.split('/'))
    folder = clips.article_folder(rel)
    try:
        old = _read(full)
        fm = clips.frontmatter(old)
        url = fm.get('url') or ''
        if article is None:
            try:
                article = _fetch_for_refetch(root, rel, url, folder)
            except Exception as e:  # noqa: BLE001
                _update(job_id, done=True, error=f'没抓到正文：{e}', phase='没抓到')
                return
        # 占位时的标题是网址凑的（或者没改过）：换成抓到的；自己改过的标题留着
        old_title = fm.get('title') or ''
        if old_title and old_title != clip_compose.stub_title(url):
            article['title'], article['titleGuessed'] = old_title, False
        elif not article['title']:
            article['title'], article['titleGuessed'] = clip_compose.stub_title(url), True
        _update(job_id, title=article['title'])
        paper = folder == clips.PAPERS_DIR
        body_only = force and not annotations.is_stub(old)   # 已有正文的重新抓：只换正文一节
        if body_only and not _body_slot(old, paper):
            _update(job_id, done=True, error='这篇的「## 正文」或文末「阅读原文」那一行找不到，没覆盖', phase='没覆盖')
            return
        shorter = body_only and not force_shorter and _much_shorter(old, article['markdown'], paper)
        if shorter:   # 在写摘要、翻译之前挡下：不白调模型
            _update(job_id, done=True, error=_shorter_error(shorter), phase='没覆盖')
            return
        fetched = clip_compose.markdown_blocks(article['markdown'])   # 块里的字不动、代码块不从中间分开
        if body_only and _new_carried_section(old, _with_new_body(old, fetched, article['markdown'], paper, None)):
            # 在写摘要、翻译之前先换一遍看看：多出「以前的划线」就不调模型（写回前按最新的文件再查一次）
            _update(job_id, done=True, error=CARRIED_ERROR, phase='没覆盖')
            return
        if body_only:
            # 跟旧正文里一样的段落先接上旧的译文，免得再送去翻译（写回时还会按最新的文件再接一遍，见下面）
            article['markdown'] = track_translate.carry_paragraphs(old, fetched)
        notes = []
        # 只换正文时摘要是用户这篇原来的：已经有了就不重写（要重写用「重写摘要」）
        summary = _process(job_id, article, root, notes, folder,
                           summarize=not body_only or clip_compose.lacks_summary(old))
        _update(job_id, phase='正在保存')
        with clips.DOC_LOCK:   # 重读到写回之间不让别的写（手机交来的存、阅读页的划线）插进来
            latest = _read(full)   # 抓取、写摘要的时候文件可能被改过：在最新的这份上接笔记和标记
            was_stub = annotations.is_stub(latest)
            if not force and not was_stub:
                _update(job_id, done=True, error='这篇在补抓时已经有正文了，没覆盖', phase='没覆盖')
                return
            if _old_feed(rel, latest):
                _update(job_id, done=True, error='这篇在重新抓取时被改成了旧写法，没覆盖', phase='没覆盖')
                return
            if not was_stub:
                if not _body_slot(latest, paper):
                    _update(job_id, done=True, error='这篇的「## 正文」或文末「阅读原文」那一行找不到，没覆盖', phase='没覆盖')
                    return
                # 抓取的时候文件可能被换过正文：按最新的这份再比一次（新的按翻译前的原文算）
                shorter = not force_shorter and _much_shorter(latest, clip_compose.without_translation(article['markdown']),
                                                              paper)
                if shorter:
                    _update(job_id, done=True, error=_shorter_error(shorter), phase='没覆盖')
                    return
                new = _with_new_body(latest, fetched, article['markdown'], paper, summary)
                if _new_carried_section(latest, new):
                    _update(job_id, done=True, error=CARRIED_ERROR, phase='没覆盖')
                    return
                summary = summary if clip_compose.lacks_summary(latest) else None
                new = clip_compose.with_translate_model(new, article.get('translateModel') or '')
            else:
                fm = clips.frontmatter(latest)
                clipped = doctime.parse(fm.get('clipped_at')) or doctime.parse(fm.get('clipped')) or doctime.now()
                new = clip_compose.render(article, fm.get('note') or '', summary, clipped)
                new = _with_followup(latest, new)               # 论文存进来的「## 追问」原样接回
                new, _ = annotations.carry_over(latest, new)   # 划线、批注、读后感
                new = _keep_flags(latest, new)                  # 星标、置顶、稍后再读：原样、原来的先后
            atomic.write_text(full, new)
        if folder in clips.CLIP_DIRS:
            clips.rebuild_index(root, folder)
        elif summary:
            feed_ledger.patch_file(full, summary=summary)
        _update(job_id, done=True, path=rel, phase='已补抓', warning='；'.join(notes))
        # 占位第一次补上正文：内容是新的，算 new（补标签、重算推荐）；已有正文的重新抓只换正文一节：edit
        vault_events.notify('clip_refetch', 'new' if was_stub else 'edit')
    except Exception as e:  # noqa: BLE001
        _update(job_id, done=True, error=str(e), phase='补抓失败')


_READ_ORIGINAL_LINE = '\n\n[阅读原文]('


def _body_slot(text, paper=False):
    """只换正文时要的两个边界都在：「## 正文」一行和它后面文末的「[阅读原文](」一行（clip_compose.replacing_body 按这两处换）。
    没有原文链接的文章换正文会把后面的读后感、追问一起换掉，不做。"""
    start = text.find('## 正文\n\n')
    return start >= 0 and text.rfind(_READ_ORIGINAL_LINE, start) >= 0


def _with_followup(old, new):
    """old 里有「## 追问」一节（论文存进来的问答）、new 里没有：整节原样接在 new 末尾。"""
    from core import paper_read
    r = paper_read.followup_range(old)
    if not r or paper_read.followup_range(new):
        return new
    return new.rstrip('\n') + '\n\n' + old[r[0]:r[1]].rstrip('\n') + '\n'


def _with_new_body(latest, fetched, translated, paper, summary):
    """已有正文的文章重新抓取后的整篇：在最新的文件上只换「## 正文」到「[阅读原文]」之间这一段，
    文件头、标题、说明行（来源、时间、备注）、摘要、文末链接后面的一切（以前的划线、读后感、追问、批注定义）一字不动。
    新正文：跟最新文件里一样的段落用文件里那段（带着划线、批注号和译文，track_translate.carry_paragraphs）；
    别的段落用抓到的，译文取这次译好的（translated 里同一段的译文，去掉划线和批注号）。
    原来划在变了的段落上的划线：新正文里还有同样的字就划回去，没有的放进「以前的划线」
    （annotations.carry_summary_marks、with_carried，跟重写摘要同一套）。
    文件没有摘要、这次写了的（summary）才加上摘要。"""
    from core import annotations, track_translate
    done = {}
    for p in clip_compose._pieces(translated):
        if not p['plain'] and p.get('translated'):
            done.setdefault(track_translate._plain(p['original']), track_translate._plain(p['translated']))
    out = []
    for p in clip_compose._pieces(track_translate.carry_paragraphs(latest, fetched)):
        block = p['original']
        if not p['plain'] and p.get('translated'):
            block += f"\n\n> {p['marker']}{p['translated']}"
        elif not p['plain'] and track_translate._plain(block) in done:
            block += f"\n\n> {p['marker']}{done[track_translate._plain(block)]}"
        out.append(block)
    # 旧正文里的划线只在新正文里找（摘要、文末这些不动的地方不往里划）；已经跟着段落接上的只补批注号，不重复
    body, missed = annotations.carry_summary_marks(clip_compose.body_of(latest, paper), '\n\n'.join(out))
    new = clip_compose.replacing_body(latest, body, paper)
    if summary and clip_compose.lacks_summary(new):
        new = clip_compose.with_summary(new, summary)
    return annotations.with_carried(new, missed)   # 找不到的放进「以前的划线」（读后感、批注脚注前面），批注号跟着


# ---------------------------------------------------------------- 已存的剪藏补摘要、补翻译

def fill_parts(text, paper=False, feed=False):
    """补摘要、补翻译各要不要做：返回 ""、"summary"、"translate"、"both"。Mac App 按它给菜单项起名
    （「补摘要」「翻译成中文」「补摘要和翻译」）。占位剪藏（正文还没抓到）不算：先补抓正文，补摘要会把那句说明当正文。
    paper：论文（末尾的「## 追问」不算正文）。feed：信息文章（正文只是订阅源预告的不算缺摘要）。
    正文太短、只是订阅源预告的不算缺摘要（clip_compose.needs_summary），只会是 "" 或 "translate"；翻译照旧看 wants_translation"""
    from core import annotations
    if annotations.is_stub(text):
        return ""
    summary = clip_compose.needs_summary(text, paper=paper, feed=feed)
    translate = clip_compose.wants_translation(text, paper=paper)
    return "both" if summary and translate else "summary" if summary else "translate" if translate else ""


def needs_fill(text, paper=False, feed=False):
    return bool(fill_parts(text, paper, feed))


# 复盘那边（apps/review/server.py：生成复盘、讨论、论文的追问）在跑的任务数。spark.py 启动时接上；core 不 import apps，免得循环导入
review_jobs = lambda: 0  # noqa: E731


def ollama_backend() -> bool:
    """模型后端是不是本地 Ollama（一次只能跑一件事，同时收两个请求会把内存顶满）。配置不对当不是。"""
    from core import llm_config
    try:
        return llm_config.resolve({}, default_backend='api')['backend'] == 'ollama'
    except llm_config.ConfigError:
        return False


def _old_feed(rel, text):
    """旧写法的信息文章（「## 小结」「## 原文」，没有「## 正文」）：只能补翻译（track_translate 那套），不写摘要、不重新抓。"""
    from core import track_translate
    return clips.is_feed_article(rel) and not track_translate.is_clip_format(text)


def start_fill(raw):
    """{paths: [文章的路径（Spark/剪藏/…md、Spark/论文/…md、Spark/信息跟进/<订阅>/…md）],
    mode: fill（缺什么补什么）或 resummarize（摘要重写，缺的翻译也补）}。
    旧写法的信息文章只补翻译（小结原来就有）；对它重写摘要直接拒绝，文件不动。"""
    paths = raw.get('paths') if isinstance(raw, dict) else None
    mode = raw.get('mode', 'fill') if isinstance(raw, dict) else ''
    if not isinstance(paths, list) or not paths or len(paths) > 200 or mode not in ('fill', 'resummarize'):
        raise remote_tasks.TaskError('要补的文章不对')
    if not all(isinstance(p, str) and clips.is_article_path(p) and not layout.is_vault_path(p) for p in paths):
        raise remote_tasks.TaskError('只能补文章（剪藏、论文、信息）')   # 保险箱里的不批量补（docs/方案-保险箱.md §6）
    root = vault.vault_root()
    if not all(os.path.isfile(os.path.join(root, *p.split('/'))) for p in paths):
        raise remote_tasks.TaskError('找不到这篇文章')
    from core import annotations
    texts = {p: _read(os.path.join(root, *p.split('/'))) for p in paths}
    if any(annotations.is_stub(t) for t in texts.values()):
        raise remote_tasks.TaskError('正文还没抓到的剪藏先补抓正文，再写摘要')
    if mode == 'resummarize' and any(_old_feed(p, t) for p, t in texts.items()):
        raise remote_tasks.TaskError('旧写法的信息文章（「小结」「原文」）还不能重写摘要，只能补翻译')
    if mode == 'resummarize':
        skips = {_summary_skip(p, t) for p, t in texts.items()}
        if '' not in skips:   # 每篇都不该写摘要：不占模型，直接说明（Mac「重写摘要」点了走这里）
            raise remote_tasks.TaskError('、'.join(sorted(skips)))
    if _ask() is None:
        raise remote_tasks.TaskError('没配好模型，去设置里填好再补')
    if ollama_backend() and review_jobs():
        raise remote_tasks.TaskError('复盘、讨论或追问还在跑，本地模型一次只跑一件事，等它结束再补')
    from core import llm_gate
    held = llm_gate.try_hold_for(*llm_gate.default_target())
    if held is None:
        raise remote_tasks.TaskError(llm_gate.BUSY_MESSAGE)
    try:
        job_id = _new_job('准备中', done_count=0, total=len(paths))
        threading.Thread(target=_fill_run, args=(job_id, paths, mode, root, held), daemon=True).start()
    except BaseException:
        held.__exit__(None, None, None)
        raise
    return status(job_id)


def _read(full):
    with open(full, encoding='utf-8') as f:
        return f.read()


def _fill_one(job_id, rel, mode, root, ask, label):
    """补一篇。模型跑的时候文件可能被改（比如划了重点），写之前重读，在最新的内容上改；
    正文变了的话译文不写，免得盖掉新改的。返回这一篇的提示（没有就空）。"""
    from core import atomic, feed_ledger
    full = os.path.join(root, *rel.split('/'))
    text = _read(full)
    if _old_feed(rel, text):
        return _fill_old_feed(job_id, full, ask, label)
    paper = clips.is_paper_path(rel)   # 论文：末尾存进来的「## 追问」不当正文，翻译写回时留着
    summary = None
    wanted = mode == 'resummarize' or clip_compose.lacks_summary(text)
    # 正文太短、只是订阅源预告：补摘要、重写摘要都不做，说明写进提示；翻译照旧
    note_skip = _summary_skip(rel, text) if wanted else ''
    if wanted and not note_skip:
        _update(job_id, phase=f'{label}正在写摘要')
        used = _used_tags(root, clips.article_folder(rel))
        # 重写摘要：剪藏和信息文章按正文长短定的档位提一档（简短→标准，标准→详细）；补缺的摘要照抓取时的档
        _reset_model(ask)
        summary = clip_compose.summarize(clip_compose.article_of(text, paper), used, ask,
                                         paper=clips.clip_folder(rel) == clips.PAPERS_DIR,
                                         # 文件里还没有摘要（没写成过）：点「重写摘要」等于第一次写，按补摘要走：
                                         # 用逐条的模型、不提档（有摘要才是真正的重写）
                                         rewrite=mode == 'resummarize' and not clip_compose.lacks_summary(text))
        summary['model'] = _used_model(ask)
    body = translated = None
    translate_model = ''
    # 论文不自动翻译（点「翻译成中文」才译）：重写摘要时不顺带补翻译
    if not (paper and mode == 'resummarize') and clip_compose.wants_translation(text, paper=paper):
        body = clip_compose.body_of(text, paper)

        def progress(n, total):
            _update(job_id, phase=f'{label}正在翻译（{n}/{total}）')
        _reset_model(ask)
        translated, missed = clip_compose.translate(body, ask, progress)   # 只译没译的段落
        translate_model = _used_model(ask)   # 没有要译的段落时没调模型，是空串：不改原来的记录
    with clips.DOC_LOCK:   # 重读到写回之间不让别的写（手机交来的存、存进本文、阅读页的划线）插进来
        latest = _read(full)
        note = ''
        if translated is not None:
            if clip_compose.body_of(latest, paper) == body:
                latest = clip_compose.replacing_body(latest, translated, paper)
                latest = clip_compose.with_translate_model(latest, translate_model)
                note = f'有 {missed} 段没译成' if missed else ''
            else:
                note = '翻译时正文被改过，译文没写进去，再补一次'
        if summary:
            latest = clip_compose.with_summary(latest, summary)
        atomic.write_text(full, latest)
    if summary and clips.is_feed_article(rel):
        feed_ledger.patch_file(full, summary=summary)   # 处理记录里存的摘要跟上（简报、复盘、手机书架在读）
    return '；'.join(x for x in (note_skip, note) if x)


def _summary_skip(rel, text):
    """这篇不写摘要的原因（clip_compose.summary_skip），要写返回空串。论文不管；信息文章才认订阅源预告。"""
    paper = clips.is_paper_path(rel)
    return clip_compose.summary_skip(clip_compose.body_of(text, paper), paper=paper, feed=clips.is_feed_article(rel))


def _fill_old_feed(job_id, full, ask, label):
    """旧写法的信息文章补翻译：只动「## 原文」一节（track_translate 的规则），小结不动、不写摘要。
    写之前重读，原文一节变了就不写。"""
    from core import atomic, track_translate
    text = _read(full)
    if not track_translate.wants_translation(text):
        return ''
    body = track_translate.original_section(text)

    def progress(n, total):
        _update(job_id, phase=f'{label}正在翻译（{n}/{total}）')
    translated, missed = track_translate.translate(body, ask, progress)
    with clips.DOC_LOCK:
        latest = _read(full)
        if track_translate.original_section(latest) != body:
            return '翻译时原文被改过，译文没写进去，再补一次'
        if translated != body:
            atomic.write_text(full, track_translate.replacing_original(latest, translated))
    return f'有 {missed} 段没译成' if missed else ''


def _used_tags(root, folder):
    """写摘要时给模型看的已有标签：剪藏式文件夹用自己的；信息文章用剪藏的（订阅文件夹里没有索引）。"""
    rel_dir = folder if folder in clips.CLIP_DIRS else clips.CLIPS_DIR
    return sorted({t for c in clips.load_clips(root, rel_dir) for t in c['tags']})


def _fill_run(job_id, paths, mode, root, held=None):
    import contextlib
    ask = _ask()
    notes = []
    with (held if held is not None else contextlib.nullcontext()):
        for n, rel in enumerate(paths, 1):
            label = f'第 {n}/{len(paths)} 篇：' if len(paths) > 1 else ''
            _update(job_id, path=rel, done_count=n - 1)
            try:
                note = _fill_one(job_id, rel, mode, root, ask, label)
                if note:
                    notes.append(note if len(paths) == 1 else f'{os.path.basename(rel)[:-3]}：{note}')
            except Exception as e:  # noqa: BLE001  一篇不成不影响后面的
                notes.append(f'{os.path.basename(rel)[:-3]}：{e}')
    try:
        for folder in dict.fromkeys(clips.clip_folder(p) for p in paths):   # 补了哪几个文件夹的就重写哪几个的索引
            if folder in clips.CLIP_DIRS:   # 信息文章没有索引（clip_folder 是空串）
                clips.rebuild_index(root, folder)
        vault_events.notify('clip_fill', 'edit')   # 已有的几篇补了摘要、翻译
    except Exception as e:  # noqa: BLE001
        notes.append(f'索引没更新：{e}')
    _update(job_id, done=True, done_count=len(paths), phase='补好了', warning='；'.join(notes))


def _update(job_id, **values):
    jobs.REGISTRY.handle('clips', job_id).update(**values)


def _ask():
    """跟设置里单集小结用的模型一样；没配好模型时返回 None，只存正文（同手机没填模型 Key 时）。"""
    from core import llm as core_llm, llm_config
    try:
        cfg = llm_config.resolve({}, default_backend='api')
    except llm_config.ConfigError:
        return None

    from core import settings as core_settings
    strong = (core_settings.get(f"ai.overall_models.{cfg['backend']}") or '').strip()
    # 高质量摘要（点「重写摘要」）用的模型：高质量设置 → 总结模型 → 逐条用的
    quality = (core_settings.get(f"ai.quality_models.{cfg['backend']}") or '').strip() or strong

    state = {'model': ''}   # 最近一次调用成功的模型（换总结模型重试、高质量退回逐条时是真正出结果的那个）

    def call(model, prompt, max_tokens, timeout, images):
        out = core_llm.complete(prompt, cfg['backend'], api_key=cfg['api_key'], model=model,
                                api_base=cfg['api_base'], max_tokens=max_tokens, timeout=timeout, images=images)
        state['model'] = model
        return out

    def ask(prompt, max_tokens=4000, timeout=600, images=None):
        try:
            return call(cfg['model'], prompt, max_tokens, timeout, images)
        except core_llm.LLMError as e:
            # 日常用的小模型偶尔整篇拒答（返回空内容，比如讲芯片出口的文章），换设置里的总结模型再试一次
            if '空内容' in str(e) and strong and strong != cfg['model']:
                return call(strong, prompt, max_tokens, timeout, images)
            raise

    if quality and quality != cfg['model']:
        # 点「重写摘要」（clip_compose.summarize 的 rewrite）用高质量摘要的模型；别的调用方不看这个属性
        def quality_ask(prompt, max_tokens=4000, timeout=600, images=None):
            try:
                return call(quality, prompt, max_tokens, timeout, images)
            except Exception as e:   # 空内容、模型名填错、后端不可用：退回逐条的模型（ask 自带换总结模型重试），别让重写摘要整个失败
                logging.getLogger(__name__).warning('高质量摘要模型 %s 调用失败（%s），改用逐条的模型', quality, type(e).__name__)
                return ask(prompt, max_tokens, timeout, images)
        ask.quality = quality_ask
    ask.reset_model = lambda: state.update(model='')
    ask.used_model = lambda: state['model']
    return ask


def _reset_model(ask):
    f = getattr(ask, 'reset_model', None)
    if f:
        f()


def _used_model(ask):
    f = getattr(ask, 'used_model', None)
    return f() if f else ''


def _shots(article, root):
    """纯图片的文章给模型看的图：最多 6 张，用系统的 sips 缩到长边 1280、转成 JPEG。"""
    out = []
    for key in list(article['images'])[:_SUMMARY_IMAGES]:
        src = os.path.join(root, *key.split('/'))
        if not os.path.exists(src):
            continue
        with tempfile.TemporaryDirectory() as tmp:
            dst = os.path.join(tmp, 'shot.jpg')
            try:
                subprocess.run(['sips', '-s', 'format', 'jpeg', '-Z', str(_IMAGE_EDGE), src, '--out', dst],
                               check=True, capture_output=True, timeout=30)
                with open(dst, 'rb') as f:
                    out.append(f.read())
            except (OSError, subprocess.SubprocessError):
                continue
    return out


def _unique_path(root, name, rel_dir=clips.CLIPS_DIR):
    """同名的另存 _2、_3（同手机 ClipProcessor）。rel_dir：剪藏或论文的文件夹。"""
    folder = os.path.join(root, *rel_dir.split('/'))
    os.makedirs(folder, exist_ok=True)
    for n in range(2, 100):
        if not os.path.exists(os.path.join(folder, name)):
            break
        name = re.sub(r'_\d+$', '', os.path.splitext(name)[0]) + f'_{n}.md'
    else:
        raise remote_tasks.TaskError('同名文章过多，请修改标题')
    return f'{rel_dir}/{name}'


_FLAG_KEYS = ('starred:', 'pinned:', 'later:')
# 论文的作者、arXiv 编号、PDF 原件：旧文件里有这一行才用旧的盖掉新渲染的；旧文件没有时留着新渲染的
_PAPER_KEYS = ('authors:', 'arxiv:', 'pdf:')


def _keep_flags(old, new):
    """old 文件头里的星标、置顶、稍后再读（还有论文的 authors、arxiv、pdf）几行原样搬到 new 的文件头最后（按 old 里的先后），
    new 里原有的星标、置顶、稍后再读去掉；论文那三行只在 old 里有同一项时才去掉 new 的（同手机 LaterRule.keepingFlags）。"""
    def head(text):
        if not text.startswith('---\n'):
            return None
        end = text.find('\n---\n', 4)
        return end if end >= 0 else None
    oe, ne = head(old), head(new)
    if ne is None:
        return new
    olds = old[4:oe].split('\n') if oe is not None else []
    flags = [ln for ln in olds if ln.startswith(_FLAG_KEYS + _PAPER_KEYS)]
    drop = _FLAG_KEYS + tuple(k for k in _PAPER_KEYS if any(ln.startswith(k) for ln in olds))
    kept = [ln for ln in new[4:ne].split('\n') if not ln.startswith(drop)]
    return '---\n' + '\n'.join(kept + flags) + new[ne:]


def _process(job_id, article, root, notes, folder=clips.CLIPS_DIR, summarize=True):
    """下图片、写摘要、翻译（新剪藏和补抓共用）。改 article 的正文、图片、标题，返回摘要（没写成是 None），提示加进 notes。
    summarize=False：不写摘要（重新抓已有摘要的文章），只下图片、翻译。"""
    # 同一张图只存一份：地址不同的几个版本先合并，下载以后字节一样的再合并（纯图片的文章重复的那行也去掉），再把看起来一样的（换了 id、分辨率的重复上传）合并
    article['markdown'], article['images'] = clips.merge_variants(article['markdown'], article['images'], article['imagesOnly'])
    images = list(article['images'].items())
    failed = 0
    for n, (key, url) in enumerate(images, 1):
        _update(job_id, phase=f'正在下载图片 {n}/{len(images)}')
        failed += clips.download_images({key: url}, root)[1]
    if failed:
        notes.append(f'{failed} 张图片没下载，可以看原文')
    article['markdown'], article['images'] = clips.merge_identical(article['markdown'], article['images'], root, article['imagesOnly'])
    article['markdown'], article['images'] = clips.merge_lookalikes(article['markdown'], article['images'], root)
    # 原地址记进这个文件夹的图片来源表：以后图丢了先按表重下（同信息文章，clips.ensure_images、redownload_image）
    clips.record_image_sources(root, article['images'])

    summary = None
    if summarize and not article['imagesOnly']:   # 纯图片的文章看图写摘要，不按字数算
        skip = clip_compose.summary_skip(article['markdown'], paper=folder == clips.PAPERS_DIR,
                                         feed=folder not in clips.CLIP_DIRS)
        if skip:   # 正文太短、只是订阅源预告：不写摘要，只翻译
            notes.append(skip)
            summarize = False
            # 标题是猜的或占位（网址凑的）：没有模型起的标题了，用正文第一句（不调模型）
            if article['titleGuessed'] or article['title'] == clip_compose.stub_title(article.get('url') or ''):
                title = clip_compose.title_from_body(article['markdown'])
                if title:
                    article['title'] = title
                    _update(job_id, title=title)
    ask = _ask()
    if ask is None:
        notes.append('没配好模型，没写摘要' if summarize else '没配好模型，新段落没翻译')
    else:
        from core import llm_gate
        held = llm_gate.try_hold_for(*llm_gate.default_target())
        if held is None:
            notes.append(llm_gate.BUSY_MESSAGE)
            return summary
        with held:
            _update(job_id, phase='正在写摘要' if summarize else '正在准备翻译')
            used = _used_tags(root, folder) if summarize else []
            shots = _shots(article, root) if summarize and article['imagesOnly'] else []
            why = ''
            for _ in range(2 if summarize else 0):   # 模型偶尔不按格式写或者超时，再试一次
                try:
                    _reset_model(ask)
                    summary = clip_compose.summarize(article, used, ask, images=shots, paper=folder == clips.PAPERS_DIR,
                                                          ask_meta=folder == clips.PAPERS_DIR)
                    summary['model'] = _used_model(ask)   # 记下是哪个模型写的（文件头 summary_model）
                    break
                except Exception as e:  # noqa: BLE001
                    why = str(e)
            if summary is None:
                if summarize:
                    notes.append(f'摘要没写成（{why}），正文已经存了')
            elif summary['title'] and article['titleGuessed']:
                article['title'] = summary['title']
                _update(job_id, title=article['title'])
            if summary is not None and folder == clips.PAPERS_DIR:
                # 论文缺发表时间、作者时模型顺带取到的（只补缺的，已有的不动）
                if summary.get('published') and clip_compose.published_of(article) is None:
                    article['published'] = summary['published']
                if summary.get('authors') and not article.get('authors'):
                    article['authors'] = summary['authors']
            # 全英文的文章逐段译成中文，阅读时能切换中文、英文、对照
            # 论文不自动译（一篇全文译下来调用太多）：要看中文在阅读页点「翻译成中文」
            if folder != clips.PAPERS_DIR and clip_compose.needs_translation(article['markdown']):
                def progress(n, total):
                    _update(job_id, phase=f'正在翻译（{n}/{total}）')
                try:
                    _reset_model(ask)
                    article['markdown'], missed = clip_compose.translate(article['markdown'], ask, progress)
                    article['translateModel'] = _used_model(ask)
                    if missed:
                        notes.append(f'有 {missed} 段没译成')
                except Exception as e:  # noqa: BLE001
                    notes.append(f'没翻译：{e}')
    return summary


def _run(job_id, article, note, root, later='', folder=clips.CLIPS_DIR):
    """later：稍后再读加入的时刻（ISO），空着是不带。folder：存进哪个剪藏式文件夹。"""
    from core import annotations, atomic
    notes = []
    try:
        summary = _process(job_id, article, root, notes, folder)
        _update(job_id, phase='正在保存')
        # 同一篇以前存过（小红书比笔记编号，每次分享的短链不一样；别的比去掉跟踪参数的 https 地址）：照旧另存一份，提醒一句
        if clips.find_by_link(article['url'], root, folder):
            notes.append('这篇以前存过，这次另存了一份')
        captured = doctime.now()
        # 文件名用发表那天（不知道发表时间用今天），文件头记收录的这一刻
        rel = _unique_path(root, clip_compose.file_name(article['title'], clip_compose.name_day(article, captured)), folder)
        text = clip_compose.render(article, note, summary, captured)
        if later:
            text = annotations.with_later(text, True, later)
        atomic.write_text(os.path.join(root, *rel.split('/')), text)
        clips.rebuild_index(root, folder)
        _update(job_id, done=True, path=rel, phase='已保存', warning='；'.join(notes))
        vault_events.notify('clip_save')
    except Exception as e:  # noqa: BLE001
        _update(job_id, done=True, error=str(e), phase='保存失败')
