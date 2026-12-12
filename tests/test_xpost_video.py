"""X 贴文带视频：剪藏只存链接（推文链接、最高码率 mp4 直链、时长），不下载（规格-摘要目录模型视频四项 第 4 条 第 a 批）。

Shared/XPost.swift 没有 XCTest：用 swiftc 编一个小程序跑 XPost.article。接口的字段形状取自 2026-12-10 对 api.fxtwitter.com 的真实返回
（media.videos[]：type、duration、url、formats[]{container, bitrate, url}；没有文件大小）。电脑这边的校验和文件头直接测。
"""
import json
import os
import shutil
import subprocess
import tempfile

import pytest

from core import clip_capture, clip_compose, remote_tasks

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHARED = os.path.join(ROOT, "apps", "mobile-ios", "Shared")
FILES = [os.path.join(SHARED, f) for f in ("Clipper.swift", "XPost.swift", "DocTime.swift", "SparkError.swift", "XHS.swift",
                                           "ClipLink.swift", "ClipImages.swift", "Fixture.swift", "Paper.swift")]
V = "https://video.twimg.com/amplify_video/1/vid/avc1/"
TWEET = {
    "text": "看这个视频\n很长", "created_timestamp": 1790000000,
    "author": {"name": "某人"},
    "media": {"all": [{"type": "video", "thumbnail_url": "https://pbs.twimg.com/ext_tw_video_thumb/1/pu/img/a.jpg"}],
              "videos": [{"type": "video", "duration": 1077.6, "url": V + "790x426/b.mp4?tag=29",
                          "thumbnail_url": "https://pbs.twimg.com/ext_tw_video_thumb/1/pu/img/a.jpg",
                          "formats": [{"url": "https://video.twimg.com/amplify_video/1/pl/x.m3u8", "container": "m3u8"},
                                      {"url": V + "500x270/a.mp4?tag=29", "bitrate": 256000, "container": "mp4", "codec": "h264"},
                                      {"url": V + "790x426/b.mp4?tag=29", "bitrate": 832000, "container": "mp4", "codec": "h264"},
                                      {"url": V + "x.webm", "bitrate": 9999999, "container": "webm"}]}]}}
HARNESS = r'''
import Foundation
let input = CommandLine.arguments[1]
let obj = try! JSONSerialization.jsonObject(with: Data(contentsOf: URL(fileURLWithPath: input))) as! [String: Any]
var out: [[String: Any]] = []
for t in obj["tweets"] as! [[String: Any]] {
    let a = try! XPost.article(t, url: URL(string: "https://x.com/u/status/123")!)
    out.append(["md": a.markdown, "video": a.videoURL ?? NSNull(), "seconds": a.videoSeconds ?? NSNull(), "gif": a.videoGIF ?? NSNull(), "link": a.videoLink ?? NSNull()])
}
print(String(data: try! JSONSerialization.data(withJSONObject: out), encoding: .utf8)!)
'''


@pytest.fixture(scope="module")
def swift_out():
    if not shutil.which("swiftc"):
        pytest.skip("没有 swiftc")
    gif = json.loads(json.dumps(TWEET))
    gif["media"]["videos"][0].update({"type": "gif", "duration": 3, "formats": [], "url": "https://video.twimg.com/tweet_video/g.mp4"})
    noMp4 = json.loads(json.dumps(TWEET))
    noMp4["media"]["videos"][0].update({"formats": [{"url": "https://video.twimg.com/x.m3u8", "container": "m3u8"}], "url": "https://video.twimg.com/x.m3u8"})
    sized = json.loads(json.dumps(TWEET))   # formats 带 size：码率最高的超 100 MB，取不超的里最高的
    sized["media"]["videos"][0]["formats"] = [
        {"url": V + "500x270/a.mp4", "bitrate": 256000, "container": "mp4", "size": 5 * 1024 * 1024},
        {"url": V + "790x426/b.mp4", "bitrate": 832000, "container": "mp4", "size": 60 * 1024 * 1024},
        {"url": V + "1280x720/c.mp4", "bitrate": 2176000, "container": "mp4", "size": 300 * 1024 * 1024}]
    allbig = json.loads(json.dumps(sized))      # 都超：取 size 最小的
    allbig["media"]["videos"][0]["formats"] = [
        {"url": V + "a.mp4", "bitrate": 1, "container": "mp4", "size": 900 * 1024 * 1024},
        {"url": V + "b.mp4", "bitrate": 2, "container": "mp4", "size": 200 * 1024 * 1024}]
    plain = {"text": "只有文字", "created_timestamp": 1790000000, "author": {"name": "某人"}}
    tmp = tempfile.mkdtemp(prefix="xpost-video-")
    try:
        main = os.path.join(tmp, "main.swift")
        open(main, "w", encoding="utf-8").write(HARNESS)
        exe = os.path.join(tmp, "h")
        r = subprocess.run(["swiftc", "-o", exe, *FILES, main], capture_output=True, text=True, timeout=600)
        assert r.returncode == 0, r.stderr
        data = os.path.join(tmp, "in.json")
        json.dump({"tweets": [TWEET, gif, noMp4, plain, sized, allbig]}, open(data, "w"))
        out = subprocess.run([exe, data], capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr
        yield json.loads(out.stdout)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_swift_视频取不超100MB的最高码率mp4直链_不要m3u8和webm(swift_out):
    v = swift_out[0]
    # 17:58 的视频：832 kbps 估约 112 MB 超了，256 kbps 约 34 MB → 取 a（没有 size 时用 码率÷8×时长 估）
    assert v["video"] == V + "500x270/a.mp4?tag=29"
    assert v["seconds"] == 1078
    assert v["gif"] is None
    assert f"视频（17:58）：[在 X 上看](https://x.com/u/status/123)　[直链（会过期）]({V}500x270/a.mp4?tag=29)" in v["md"]


def test_swift_动图和没有mp4和没有视频(swift_out):
    gif, no_mp4, plain = swift_out[1:4]
    assert gif["gif"] is True and gif["video"] == "https://video.twimg.com/tweet_video/g.mp4"
    assert "动图：[在 X 上看]" in gif["md"] and "（" not in gif["md"].split("动图")[1].split("：")[0]
    assert no_mp4["video"] is None and no_mp4["link"] is True and no_mp4["seconds"] == 1078   # 没有直链：写 video_link 标记
    assert swift_out[0]["link"] is None and gif["link"] is None and plain["link"] is None
    assert no_mp4["video"] is None and "视频（17:58）：[在 X 上看](https://x.com/u/status/123)" in no_mp4["md"]
    assert "直链" not in no_mp4["md"]
    assert plain["video"] is None and "视频" not in plain["md"]


def test_swift_mp4按size选_不超100MB里码率最高_都超取最小(swift_out):
    sized, allbig = swift_out[4:6]
    assert sized["video"] == V + "790x426/b.mp4" and allbig["video"] == V + "b.mp4"
    from core import clip_video
    py_sized = {"formats": [{"url": V + "500x270/a.mp4", "bitrate": 256000, "container": "mp4", "size": 5 * 1024 * 1024},
                            {"url": V + "790x426/b.mp4", "bitrate": 832000, "container": "mp4", "size": 60 * 1024 * 1024},
                            {"url": V + "1280x720/c.mp4", "bitrate": 2176000, "container": "mp4", "size": 300 * 1024 * 1024}]}
    assert clip_video.best_mp4(py_sized) == sized["video"]       # 两端同一个结果
    assert clip_video.best_mp4({"formats": [{"url": V + "a.mp4", "bitrate": 1, "container": "mp4", "size": 900 * 1024 * 1024},
                                            {"url": V + "b.mp4", "bitrate": 2, "container": "mp4", "size": 200 * 1024 * 1024}]}) == allbig["video"]


def test_pbs_twimg_com_和别的子域不收():
    for bad in ("https://pbs.twimg.com/v/a.mp4", "https://twimg.com/v/a.mp4", "https://x.video.twimg.com/a.mp4",
                "http://video.twimg.com/a.mp4"):
        assert not clip_compose.video_url_ok(bad), bad
    assert clip_compose.video_url_ok("https://video.twimg.com/a.mp4")


def test_server_校验直链_不合格的当没有_不挡剪藏():
    base = {"url": "https://x.com/u/status/1", "title": "t", "source": "s", "published": "", "markdown": "正文", "images": {}}
    for url, ok in ((V + "a.mp4?tag=1", True), ("http://video.twimg.com/a.mp4", False), ("https://evil.example.com/a.mp4", False),
                    ("https://video.twimg.com/a.m3u8", False), ("https://video.twimg.com.evil.com/a.mp4", False), ("file:///etc/passwd", False)):
        a, _ = clip_capture.parse({"article": {**base, "videoUrl": url, "videoSeconds": 90, "videoGif": True}})
        assert ("videoUrl" in a) is ok, url
        assert (a.get("videoSeconds") == 90) is ok and (a.get("videoGif") is True) is ok
    a, _ = clip_capture.parse({"article": {**base, "videoUrl": V + "a.mp4", "videoSeconds": 10 ** 9}})
    assert "videoSeconds" not in a and "videoUrl" in a
    a, _ = clip_capture.parse({"article": {**base, "videoUrl": V + "a.mp4", "videoSeconds": True}})
    assert "videoSeconds" not in a


def test_render_文件头写直链和时长_没有视频不写():
    art = {"url": "https://x.com/u/status/1", "title": "t", "source": "s", "published": "", "markdown": "正文",
           "videoUrl": V + "a.mp4?tag=1", "videoSeconds": 90, "videoGif": True}
    text = clip_compose.render(art, "", None, clip_compose.doctime.now())
    head = text.split("---")[1]
    assert f'video_url: "{V}a.mp4?tag=1"' in head and "video_seconds: 90" in head and "video_gif: true" in head
    plain = clip_compose.render({k: v for k, v in art.items() if not k.startswith("video")}, "", None, clip_compose.doctime.now())
    assert "video_" not in plain


def test_手机_render_写同样的文件头():
    s = open(os.path.join(ROOT, "apps/mobile-ios/Spark/Clips.swift"), encoding="utf-8").read()
    assert 'fm.append("video_url: \\(yaml(v))")' in s
    assert 'fm.append("video_seconds: \\(s)")' in s
    assert 'fm.append("video_gif: true")' in s
    assert 'fm.append("video_link: true")' in s and "a.videoLink == true" in s
    d = open(os.path.join(ROOT, "apps/mobile-ios/Spark/DocEdits.swift"), encoding="utf-8").read()
    assert 'hasPrefix("video_url:") || $0.hasPrefix("video_link:")' in d     # 没有直链的也出「下载视频」
    x = open(os.path.join(ROOT, "apps/mobile-ios/Shared/XPost.swift"), encoding="utf-8").read()
    assert 'setValue("Spark/1.0", forHTTPHeaderField: "User-Agent")' in x


def test_mac_两处交给服务器的字段():
    for name in ("AddClip.swift", "ArticleLogin.swift"):
        s = open(os.path.join(ROOT, "apps/macos/Sources/Spark", name), encoding="utf-8").read()
        assert 'article["videoUrl"] = v' in s and 'article["videoSeconds"] = s' in s and 'article["videoGif"] = true' in s
        assert 'article["videoLink"] = true' in s
