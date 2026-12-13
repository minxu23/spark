"""Mac 云端补取的本机接口。只用临时文件，不联网。"""
from pathlib import Path

import pytest

from apps.summit import pipeline, server, tracking

VID = "R0JKCYZ8hng"
ROUTE = "/api/fetch_subtitle"
VTT = b"WEBVTT\n\n00:01.000 --> 00:02.000\nHello\n"


def test_isolated_download(monkeypatch):
    dirs = []

    def download(vid, directory, prefs, *, status, cookies):
        assert vid == VID and prefs == tracking.YOUTUBE_LANG_PREFS
        assert cookies is pipeline.NO_COOKIES
        folder = Path(directory)
        assert not list(folder.iterdir())
        dirs.append(folder)
        path = folder / f"{vid}.en-orig.vtt"
        path.write_bytes(VTT)
        return {"path": str(path), "lang": "en-orig"}

    monkeypatch.setattr(pipeline, "download_subtitle", download)
    result = server.app.test_client().post(ROUTE, json={"video_id": VID})
    assert result.status_code == 200 and result.data == VTT
    assert result.headers["Content-Language"] == "en-orig"
    assert result.cache_control.no_store
    assert len(dirs) == 1 and not dirs[0].exists()


def test_rejected_before_download(monkeypatch):
    def unexpected(*a, **kw):
        pytest.fail("不应联网")

    monkeypatch.setattr(pipeline, "download_subtitle", unexpected)
    c = server.app.test_client()
    data = {"video_id": VID}
    assert c.get(ROUTE).status_code == 405
    for value in [None, [VID], "../bad/path", VID + "a", "https://example.org/"]:
        assert c.post(ROUTE, json={"video_id": value}).status_code == 400
    assert c.post(ROUTE, json={**data, "cookies": "browser"}).status_code == 400
    assert c.post(ROUTE, json={"video_id": "x" * 400}).status_code == 413
    assert c.post(ROUTE, json=data, headers={"Origin": "https://example.org"}).status_code == 403
    assert c.post(ROUTE, json=data, environ_base={"REMOTE_ADDR": "192.0.2.1"}).status_code == 403
    with server._FETCH_SLOT:
        assert c.post(ROUTE, json=data).status_code == 429


@pytest.mark.parametrize("mode,code", [("empty", 422), ("large", 413), ("wrong_id", 422),
                                       ("symlink", 422), ("rate_limited", 429), ("error", 502)])
def test_failure_cleanup(monkeypatch, tmp_path, mode, code):
    dirs = []

    def download(vid, directory, prefs, *, status, cookies):
        folder = Path(directory)
        dirs.append(folder)
        if mode == "error":
            raise RuntimeError("private details")
        if mode == "rate_limited":
            status["reason"] = mode
            return None
        path = folder / ("another.en.vtt" if mode == "wrong_id" else f"{vid}.en.vtt")
        if mode == "symlink":
            secret = tmp_path / "other.vtt"
            secret.write_bytes(VTT)
            path.symlink_to(secret)
        else:
            path.write_bytes(b"x" * (server._FETCH_LIMIT + 1) if mode == "large" else b"")
        return {"path": str(path), "lang": "en"}

    monkeypatch.setattr(pipeline, "download_subtitle", download)
    result = server.app.test_client().post(ROUTE, json={"video_id": VID})
    assert result.status_code == code and result.data == b""
    assert len(dirs) == 1 and not dirs[0].exists()
