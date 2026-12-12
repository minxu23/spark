"""X 贴文视频：阅读时手动「下载视频」（规格-摘要目录模型视频四项 第 4 条 第 b 批）。

剪藏时只存了链接（文件头 video_url、video_seconds）。点「下载视频」才下载，下载都在电脑上做：
  1. 先量大小（Range 取总长）。直链会过期，量不到就向 FxTwitter 重新要一次最新直链。
  2. 不超过 100MB 直接下；超过 100MB 先回 needs_confirm，用户在 Mac 上确认后带 confirm 再来（硬上限 1GB）。
  3. 存到文章所在文件夹的 video/<推文编号>.mp4（跟 attachments/ 同一层），文件头写 video_file，正文那行视频链接后面加「本地文件」。
只收 mp4；m3u8、webm 不下。网络请求都走 core/sources（带公网地址检查）。
"""
from __future__ import annotations

import json
import os
import shutil
import time
import urllib.request
import re
import threading
import urllib.error

from core import annotations, atomic, clip_capture, clip_compose, clips, jobs, keys, layout, remote_tasks, sources, vault, vault_events

CONFIRM_BYTES = 100 * 1024 * 1024      # 超过这个先问用户
HARD_BYTES = 1024 * 1024 * 1024        # 确认了也不下超过这个的
VIDEO_DIR = "video"
FXTWITTER = "https://api.fxtwitter.com/i/status/{id}"
YTDLP_URL = os.environ.get("SPARK_YTDLP_URL") or "http://127.0.0.1:8791"   # 本机 yt-dlp 服务（services/yt-dlp），Spark 不安装、不启动它
YTDLP_DOWNLOADS = os.environ.get("SPARK_YTDLP_DOWNLOADS") or os.path.expanduser("~/services/yt-dlp/downloads")
YTDLP_WAIT_SECONDS = 1800
YTDLP_HINT = "直链用不了，备用的 yt-dlp 服务也没起来。先运行 ytdlpctl start，再点一次「下载视频」"
_LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # 本机服务不走代理


def tweet_id(url: str) -> str:
    m = re.search(r"/status(?:es)?/(\d+)", url or "")
    return m.group(1) if m else ""


def best_mp4(video: dict) -> str:
    """接口给的几个 mp4 里：码率最高且体积不超 100 MB 的直链；都超就取体积最小的（下载时再弹确认）。
    体积：有 size 用 size；没有就用 码率÷8×时长 估（FxTwitter 实测 formats 只给 bitrate、container、codec，没有 size，12-12）；
    两样都缺算不超。没有 formats 用顶层 url（要是 .mp4）。同手机 XPost.bestMP4。"""
    def num(v):
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    def rate(f):
        return num(f.get("bitrate")) or 0
    seconds = num(video.get("duration"))

    def size(f):
        s = num(f.get("size"))
        if s is not None:
            return s
        if seconds and seconds > 0 and rate(f) > 0:
            return rate(f) / 8 * seconds
        return None
    mp4s = [f for f in video.get("formats") or [] if isinstance(f, dict) and f.get("container") == "mp4"
            and isinstance(f.get("url"), str) and clip_compose.video_url_ok(f["url"])]
    if mp4s:
        fits = [f for f in mp4s if size(f) is None or size(f) <= CONFIRM_BYTES]
        if fits:
            return max(fits, key=rate)["url"]
        return min(mp4s, key=lambda f: size(f) or 0)["url"]
    u = video.get("url")
    return u if isinstance(u, str) and clip_compose.video_url_ok(u) else ""


def fresh_direct(tweet_url: str) -> str:
    """直链过期时：向 FxTwitter 重新要这条推文的最新直链。取不到返回空串。"""
    tid = tweet_id(tweet_url)
    if not tid:
        return ""
    try:
        data = json.loads(sources.http_get(FXTWITTER.format(id=tid), timeout=20, max_bytes=2_000_000))
        videos = ((data.get("tweet") or {}).get("media") or {}).get("videos") or []
        return best_mp4(videos[0]) if videos and isinstance(videos[0], dict) else ""
    except (urllib.error.URLError, ValueError, AttributeError, TypeError):
        return ""


def _ytdlp_call(method: str, path: str, body: dict | None = None, timeout: int = 10) -> dict | None:
    """调本机 yt-dlp 服务。连不上、密钥不对、回的不是 JSON 都返回 None。"""
    key = keys.resolve("ytdlp")
    if not key:
        return None
    req = urllib.request.Request(YTDLP_URL.rstrip("/") + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {key}", "User-Agent": "Spark/1.0",
                                          "Content-Type": "application/json"})
    try:
        with _LOCAL.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read(100_000))
        return data if isinstance(data, dict) else None
    except (urllib.error.URLError, OSError, ValueError):
        return None


def ytdlp_ready() -> bool:
    """服务在跑、密钥也对（/health 不要密钥，所以再问一个要密钥的接口：不存在的任务回 404 才算密钥对）。"""
    key = keys.resolve("ytdlp")
    if not key:
        return False
    req = urllib.request.Request(YTDLP_URL.rstrip("/") + "/jobs/" + "0" * 32, headers={"Authorization": f"Bearer {key}", "User-Agent": "Spark/1.0"})
    try:
        _LOCAL.open(req, timeout=5)
    except urllib.error.HTTPError as e:
        return e.code == 404
    except (urllib.error.URLError, OSError):
        return False
    return False


def ytdlp_download(tweet_url: str, dest: str, max_bytes: int) -> None:
    """让 yt-dlp 服务下载，完成后把暂存目录里的文件搬到 dest（.partial）。失败抛 URLError（原因给用户看）。
    暂存文件只认服务的暂存目录里的，路径越界不搬。"""
    job = _ytdlp_call("POST", "/download", {"url": tweet_url, "max_bytes": max_bytes})
    if not job or not job.get("id"):
        raise urllib.error.URLError((job or {}).get("error") or YTDLP_HINT)
    deadline = time.time() + YTDLP_WAIT_SECONDS
    while time.time() < deadline:
        st = _ytdlp_call("GET", "/jobs/" + job["id"])
        if st is None:
            raise urllib.error.URLError("和 yt-dlp 服务断开了")
        if st.get("status") == "done":
            root = os.path.realpath(YTDLP_DOWNLOADS)
            src = os.path.realpath(os.path.join(root, str(st.get("file") or "")))
            if not src.startswith(root + os.sep) or not os.path.isfile(src):
                raise urllib.error.URLError("yt-dlp 服务给的文件不对")
            if os.path.getsize(src) > max_bytes:
                os.remove(src)
                raise urllib.error.URLError(f"超过 {max_bytes // (1024 * 1024)} MB，不下载")
            shutil.move(src, dest)
            job_dir = os.path.dirname(src)
            if job_dir != root:   # 文件直接放在 downloads 下时没有任务子目录：不删，免得整个目录没了
                shutil.rmtree(job_dir, ignore_errors=True)
            return
        if st.get("status") == "error":
            raise urllib.error.URLError(str(st.get("error") or "yt-dlp 没下成"))
        time.sleep(1)
    raise urllib.error.URLError("yt-dlp 下载超时")


def info(text: str) -> dict:
    """文件头里的视频信息：{url, seconds, gif, file, pending, confirm}；confirm 是自动处理发现超过 100 MB、等用户确认的字节数（0：没有），没有视频返回 {}。"""
    fm = clips.frontmatter(text)
    url = fm.get("video_url") or ""
    if not url and fm.get("video_link") != "true":   # video_link：有视频但没有 mp4 直链（交给 yt-dlp）
        return {}
    sec = fm.get("video_seconds") or ""
    conf = fm.get("video_confirm") or ""
    return {"url": url, "seconds": int(sec) if sec.isdigit() else 0, "gif": fm.get("video_gif") == "true",
            "file": fm.get("video_file") or "", "pending": fm.get("video_pending") == "true",
            "confirm": int(conf) if conf.isdigit() else 0}


def state(text: str, folder: str = "") -> str:
    """给 Mac 菜单：''（没有视频）、link（只有链接，能下载）、have（已下载）、pending（手机上点了「待下载」）。
    folder 给了就核对文件还在不在，不在退回 link。"""
    v = info(text)
    if not v:
        return ""
    if v["file"]:
        if not folder or os.path.isfile(os.path.join(folder, *v["file"].split("/"))):
            return "have"
    return "pending" if v["pending"] else "link"


_FAIL_RE = re.compile(r"　（没下成：[^）\n]*）")


def with_failure(text: str, reason: str) -> str:
    """下载都失败：只存链接，把原因写在正文「视频：」那一行的最后（再失败就换成新原因）。没有那一行不改。"""
    reason = re.sub(r"[）\s]+", " ", reason).strip()[:120] or "原因不明"
    lines = text.split("\n")
    for i, ln in enumerate(lines):
        if re.match(r"^(视频|动图)[（：]", ln) and "[在 X 上看](" in ln:
            lines[i] = _FAIL_RE.sub("", ln) + f"　（没下成：{reason}）"
            return "\n".join(lines)
    return text


def _note_failure(full: str, reason: str) -> None:
    """失败原因写进笔记。写不进（文件没了、被占）不影响任务结果。"""
    try:
        with clips.DOC_LOCK:
            latest = clip_capture._read(full)
            new = with_failure(latest, reason)
            if new != latest:
                atomic.write_text(full, new)
                vault_events.notify("clip_video", "edit")
    except Exception:  # noqa: BLE001
        pass


def _with_file(text: str, rel_file: str) -> str:
    """文件头写 video_file、去掉 video_pending 和 video_confirm；正文那行视频链接后面加「本地文件」。"""
    m = annotations._FRONT_RE.match(text)
    if not m:
        return text
    head = [ln for ln in m.group(1).split("\n") if not ln.startswith(("video_file:", "video_pending:", "video_confirm:"))]
    at = max((i for i, ln in enumerate(head) if ln.startswith(("video_url:", "video_link:", "video_seconds:", "video_gif:"))), default=len(head) - 1)
    head.insert(at + 1, f"video_file: {clip_compose.yaml(rel_file)}")
    rest = text[m.end():]
    link = f"[本地文件]({rel_file})"
    lines = rest.split("\n")
    for i, ln in enumerate(lines):
        if re.match(r"^(视频|动图)[（：]", ln) and "[在 X 上看](" in ln:
            ln = _FAIL_RE.sub("", ln)   # 以前写过的失败原因，这次下成了就去掉
            lines[i] = ln if link in ln else ln + "　" + link
            break
    return "---\n" + "\n".join(head) + "\n---\n" + "\n".join(lines)


def _with_confirm(text: str, size: int) -> str:
    """文件头写 video_confirm: <字节数>（超 100 MB 等用户确认）。没有文件头不改。"""
    m = annotations._FRONT_RE.match(text)
    if not m:
        return text
    head = [ln for ln in m.group(1).split("\n") if not ln.startswith("video_confirm:")]
    at = max((i for i, ln in enumerate(head) if ln.startswith("video_pending:")), default=len(head) - 1)
    head.insert(at + 1, f"video_confirm: {int(size)}")
    return "---\n" + "\n".join(head) + "\n---\n" + text[m.end():]


def _mark_confirm(full: str, size: int) -> None:
    with clips.DOC_LOCK:
        latest = clip_capture._read(full)
        new = _with_confirm(latest, size)
        if new != latest:
            atomic.write_text(full, new)
            vault_events.notify("clip_video", "edit")


def _article_files(root: str):
    """剪藏式文件夹（剪藏、论文）下的文章：(阅读用的相对路径, 全路径, 文本)。只读文件头那一段先筛，不整篇读。"""
    for folder in clips.CLIP_DIRS:
        d = os.path.join(root, *folder.split("/"))
        if os.path.islink(d) or not os.path.isdir(d):
            continue
        for name in sorted(os.listdir(d)):
            full = os.path.join(d, name)
            if not name.endswith(".md") or name.startswith(".") or os.path.islink(full) or not os.path.isfile(full):
                continue
            try:
                with open(full, "rb") as f:
                    head = f.read(4096)
            except OSError:
                continue
            if b"video_pending: true" not in head and b"video_confirm:" not in head:
                continue
            try:
                yield f"{folder}/{name}", full, clip_capture._read(full)
            except OSError:
                continue


_TRIED: set[str] = set()   # 这个进程里已经自动试过的文章：失败了不反复重试（重启后再试）
AUTO_SECONDS = 300


def confirm_list(root: str | None = None) -> list[dict]:
    """超过 100 MB、等用户在 Mac 上确认的待下载项：[{path, size, seconds}]。"""
    out = []
    for rel, full, text in _article_files(root or vault.vault_root()):
        v = info(text)
        if v and v["pending"] and v["confirm"] and not v["file"]:
            title = (clips.frontmatter(text).get("title") or "").strip() or os.path.splitext(rel.rsplit("/", 1)[-1])[0]
            out.append({"path": rel, "title": title, "size": v["confirm"], "seconds": v["seconds"]})
    return out


def ignore(path: str, root: str | None = None) -> bool:
    """用户在 Mac 的待确认列表点「忽略」：去掉文件头的 video_pending 和 video_confirm，不再问、不再自动下。
    以后手机再点「待下载」会重新标记。没有标记返回 False。"""
    root = root or vault.vault_root()
    if not isinstance(path, str) or not clips.is_article_path(path) or layout.is_vault_path(path):
        raise remote_tasks.TaskError("只能处理文章里的视频")
    full = os.path.join(root, *path.split("/"))
    if os.path.islink(full) or not os.path.isfile(full):
        raise remote_tasks.TaskError("找不到这篇文章")
    with clips.DOC_LOCK:
        text = clip_capture._read(full)
        m = annotations._FRONT_RE.match(text)
        if not m:
            return False
        head = [ln for ln in m.group(1).split("\n") if not ln.startswith(("video_pending:", "video_confirm:"))]
        if len(head) == len(m.group(1).split("\n")):
            return False
        atomic.write_text(full, "---\n" + "\n".join(head) + "\n---\n" + text[m.end():])
    vault_events.notify("clip_video", "edit")
    return True


def process_pending(root: str | None = None) -> dict:
    """Mac 的 Spark 开着时处理手机打的「待下载」：不超 100 MB 的自动下（一篇一篇来，等做完）；
    超过的不下，文件头写 video_confirm，进待确认列表。没有可用的下载方式（直链过期又没起 yt-dlp）的留着标记，下一轮再试。
    返回 {started, confirm, waiting}（文章路径）。"""
    root = root or vault.vault_root()
    out: dict = {"started": [], "confirm": [], "waiting": []}
    for rel, full, text in _article_files(root):
        v = info(text)
        if not v or not v["pending"] or v["file"] or rel in _TRIED:
            continue
        if v["confirm"]:
            out["confirm"].append(rel)
            continue
        try:
            r = start({"path": rel})
        except remote_tasks.TaskError:
            out["waiting"].append(rel)
            continue
        if r.get("needs_confirm"):
            _mark_confirm(full, int(r.get("size") or 0))
            out["confirm"].append(rel)
            continue
        _TRIED.add(rel)
        out["started"].append(rel)
        for _ in range(YTDLP_WAIT_SECONDS + 60):   # 一次只下一个：等这个任务做完
            if clip_capture.status(r["id"]).get("done"):
                break
            time.sleep(1)
    return out


def start_auto(interval: float = AUTO_SECONDS) -> threading.Thread:
    """spark 服务起来后在后台定时处理待下载（server/server.py 调用）。先等一会儿，不跟启动抢网络。"""
    def loop():
        time.sleep(30)
        while True:
            try:
                process_pending()
            except Exception:  # noqa: BLE001  一轮出错不影响下一轮
                pass
            time.sleep(interval)
    t = threading.Thread(target=loop, name="clip-video-pending", daemon=True)
    t.start()
    return t


def start(raw: dict) -> dict:
    """{path: Spark/剪藏/….md 这样的文章路径, confirm?: true}。
    返回任务状态；要确认时返回 {needs_confirm: true, size, seconds}，不开任务。"""
    path = raw.get("path") if isinstance(raw, dict) else None
    if not isinstance(path, str) or not clips.is_article_path(path) or layout.is_vault_path(path):
        raise remote_tasks.TaskError("只能下载文章里的视频")
    root = vault.vault_root()
    full = os.path.join(root, *path.split("/"))
    if not os.path.isfile(full):
        raise remote_tasks.TaskError("找不到这篇文章")
    text = clip_capture._read(full)
    v = info(text)
    if not v:
        raise remote_tasks.TaskError("这篇文章里没有存视频链接")
    folder = os.path.dirname(full)
    if state(text, folder) == "have":
        raise remote_tasks.TaskError("视频已经下载过了")
    tid = tweet_id(clips.frontmatter(text).get("url") or "")
    if not tid:
        raise remote_tasks.TaskError("文章的原文链接不是一条推文，没法起视频文件名")
    url = v["url"]
    tweet = clips.frontmatter(text).get("url") or ""
    # 文件头可能被手机、同步或手写改过：直链先过一遍（只收 video.twimg.com 的 mp4），不合格的当没有，向 X 重新要
    size = sources.http_probe_size(url, public_only=True) if clip_compose.video_url_ok(url) else None
    if size is None:   # 直链过期了：向 X 重新要一次（fresh_direct 给的也只收 video_url_ok 的）
        fresh = fresh_direct(tweet)
        if fresh:
            url, size = fresh, sources.http_probe_size(fresh, public_only=True)
    if size is None:   # 还是量不到：交给 yt-dlp 服务（它不预报大小，由它在下载中卡上限）
        if not ytdlp_ready():
            raise remote_tasks.TaskError(YTDLP_HINT)
        url = ""
    confirm = raw.get("confirm") is True
    if size is not None and size > HARD_BYTES:
        raise remote_tasks.TaskError(f"视频有 {size // (1024 * 1024)} MB，超过 {HARD_BYTES // (1024 * 1024)} MB，不下载")
    if size is not None and size > CONFIRM_BYTES and not confirm:
        return {"needs_confirm": True, "size": size, "seconds": v["seconds"]}
    limit = HARD_BYTES if confirm else CONFIRM_BYTES
    job_id = clip_capture._new_job("正在下载视频", kind="video")
    threading.Thread(target=_run, args=(job_id, path, url, tid, limit, tweet), daemon=True).start()
    return clip_capture.status(job_id)


def _run(job_id: str, path: str, url: str, tid: str, limit: int, tweet: str = "") -> None:
    root = vault.vault_root()
    full = os.path.join(root, *path.split("/"))
    folder = os.path.dirname(full)
    rel_file = f"{VIDEO_DIR}/{tid}.mp4"
    dest = os.path.join(folder, *rel_file.split("/"))
    tmp = dest + ".partial"
    try:
        vdir = os.path.dirname(dest)
        if os.path.islink(vdir):   # video/ 是符号链接（同步带来的）：不往里写
            raise urllib.error.URLError("video 文件夹是符号链接，没下")
        os.makedirs(vdir, exist_ok=True)
        if os.path.realpath(vdir) != os.path.join(os.path.realpath(folder), VIDEO_DIR):
            raise urllib.error.URLError("video 文件夹不在文章文件夹里，没下")
        if os.path.lexists(tmp):
            os.remove(tmp)   # 上次留下的半个文件（符号链接只删链接本身）
        if url:
            try:
                sources.http_download(url, tmp, limit)
            except urllib.error.URLError as e:
                if "不下载" in str(e) or not tweet or not ytdlp_ready():
                    raise
                ytdlp_download(tweet, tmp, limit)   # 直链下到一半断了：换 yt-dlp 再来
        else:
            ytdlp_download(tweet, tmp, limit)
        with open(tmp, "rb") as f:
            head = f.read(12)
        if head[4:8] != b"ftyp":
            raise urllib.error.URLError("下到的不是 mp4 文件")
        os.replace(tmp, dest)
        latest = clip_capture._read(full)   # 下载这段时间文章可能被改过：按最新的这份写
        atomic.write_text(full, _with_file(latest, rel_file))
        vault_events.notify("clip_video", "edit")
        clip_capture._update(job_id, done=True, phase="视频已下载", path=path, error="")
    except urllib.error.URLError as e:
        reason = str(e.reason if hasattr(e, "reason") else e)
        if "不下载" in reason and limit == CONFIRM_BYTES:   # 超 100 MB 要用户确认：不算失败，不写进笔记
            reason = "下载中发现视频超过 100 MB，没下。再点一次「下载视频」确认后下载"
        else:
            _note_failure(full, reason)
        clip_capture._update(job_id, done=True, phase="没下成", error=f"没下成：{reason}")
    except Exception as e:  # noqa: BLE001  不留半个文件
        _note_failure(full, str(e))
        clip_capture._update(job_id, done=True, phase="没下成", error=f"没下成：{e}")
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
