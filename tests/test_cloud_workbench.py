"""Private report generation uses the submitting account's files, credential and output directory."""

import os
import threading
from contextlib import closing

import pytest

from cloud import db
from cloud.accounts import passwords, service, sessions
from cloud.api import workbench as workbench_api
from cloud.api.app import create_app
from cloud.private import files, report_jobs
from cloud.workbench.runner import run_one, run_preview_once

DOMAIN = "spark.example.com"
REPORTS = "/api/v1/workbench/reports"
PRIVATE_FILE = "/api/v1/private/file"
NOTE = "Spark/笔记/选中的笔记.md"
KEY = "fixture-openrouter-key"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(passwords, "CURRENT", passwords.Params(n=2 ** 10, r=8, p=1))
    keyfile = tmp_path / "test-report-key"
    keyfile.write_bytes(os.urandom(32))
    monkeypatch.setenv(report_jobs.KEY_ENV, str(keyfile))
    root = tmp_path / "data"
    root.mkdir()
    (root / "users").mkdir()
    with closing(db.open_db(str(root))) as conn:
        tokens = []
        for address in ["a@example.com", "b@example.com"]:
            acct = service.create_account(conn, address, "test account password")
            tokens.append(sessions.issue(conn, acct["id"]).token)
    app = create_app(str(root), DOMAIN)
    return root, app, tokens


def call(client, method, url, token=None, **kwargs):
    headers = {"Host": DOMAIN, **kwargs.pop("headers", {})}
    if token:
        headers["Authorization"] = "Bearer " + token
    return client.open(url, method=method, headers=headers, **kwargs)


def add_source(client, token, content):
    resp = call(client, "PUT", PRIVATE_FILE, token, query_string={"path": NOTE},
                headers={"If-None-Match": "*"}, data=content.encode())
    assert resp.status_code == 201
    return resp.json["sha"]


def body(kind, sha):
    return {
        "kind": kind, "title": "测试主题", "api_key": KEY, "consent": True,
        "sources": [{"path": NOTE, "sha": sha}],
    }


@pytest.mark.parametrize("kind, folder", [("insight", "洞察分析"), ("review", "复盘")])
def test_report_roundtrip_isolated(setup, kind, folder, monkeypatch):
    root, app, (alice, bob) = setup
    client = app.test_client()
    alice_sha = add_source(client, alice, "# Alice 的笔记\n只有 Alice 能看。")
    add_source(client, bob, "# Bob 的笔记\n只有 Bob 能看。")
    assert call(client, "POST", REPORTS, json=body(kind, alice_sha)).status_code == 401
    no_consent = {**body(kind, alice_sha), "consent": False}
    assert call(client, "POST", REPORTS, alice, json=no_consent).status_code == 400

    result = call(client, "POST", REPORTS, alice, json=body(kind, alice_sha))
    assert result.status_code == 202
    assert result.json["status"] == "queued"
    assert KEY not in result.get_data(as_text=True)
    assert call(client, "POST", REPORTS, alice, json=body(kind, alice_sha)).status_code == 409
    assert call(client, "GET", REPORTS, bob).json["jobs"] == []

    from apps.insight import llm as insight_llm
    from core import llm

    prompts = []

    def generate(prompt, backend, **config):
        assert backend == "openrouter"
        assert config["api_base"] == "https://openrouter.ai/api/v1"
        assert config["api_key"] == KEY
        assert "Bob 的笔记" not in prompt
        prompts.append(prompt)
        return "TITLE: 私有测试报告\n\n## 结论\n一份测试结果。"

    monkeypatch.setattr(insight_llm, "complete", generate)
    monkeypatch.setattr(llm, "complete", generate)
    with closing(db.connect(db.db_path(str(root)))) as conn:
        queued = conn.execute("SELECT credential FROM private_report_jobs").fetchone()[0]
        assert KEY.encode() not in queued
        assert run_one(conn, str(root), report_jobs.load_cipher(), "test/model", files.Limits(), threading.Event(), pytest.fail)
        assert conn.execute("SELECT credential FROM private_report_jobs").fetchone()[0] is None
    assert any("Alice 的笔记" in prompt for prompt in prompts)
    job = call(client, "GET", REPORTS, alice).json["jobs"][0]
    assert job["status"] == "done"
    assert job["path"].startswith(f"Spark/报告/{folder}/")
    assert call(client, "GET", REPORTS, bob).json["jobs"] == []
    own = call(client, "GET", PRIVATE_FILE, alice, query_string={"path": job["path"]})
    assert own.status_code == 200 and "一份测试结果" in own.get_data(as_text=True)
    assert call(client, "GET", PRIVATE_FILE, bob, query_string={"path": job["path"]}).status_code == 404


def test_report_refuses_changed_material(setup):
    root, app, (alice, _) = setup
    client = app.test_client()
    sha = add_source(client, alice, "# 第一版")
    assert call(client, "POST", REPORTS, alice, json=body("insight", sha)).status_code == 202
    overwrite = call(client, "PUT", PRIVATE_FILE, alice, query_string={"path": NOTE},
                     headers={"If-Match": sha}, data="# 第二版".encode())
    assert overwrite.status_code == 200
    with closing(db.connect(db.db_path(str(root)))) as conn:
        assert run_one(conn, str(root), report_jobs.load_cipher(), "test/model", files.Limits(), threading.Event(), pytest.fail)
        row = conn.execute("SELECT credential, status, path FROM private_report_jobs").fetchone()
        assert tuple(row) == (None, "failed", None)
    assert "文件已更新" in call(client, "GET", REPORTS, alice).json["jobs"][0]["error"]


def test_report_disabled_without_worker_key(setup, monkeypatch):
    root, _, (alice, _) = setup
    monkeypatch.delenv(report_jobs.KEY_ENV)
    client = create_app(str(root), DOMAIN).test_client()
    assert not call(client, "GET", REPORTS, alice).json["enabled"]
    assert call(client, "POST", REPORTS, alice, json=body("review", "a" * 40)).status_code == 503


def test_reading_flags_are_per_account_and_scope(setup):
    _, app, (alice, bob) = setup
    client = app.test_client()
    flags = "/api/v1/reading/flags"
    star = {"scope": "private", "path": NOTE, "flag": "starred", "enabled": True, "title": "笔记"}
    assert call(client, "PUT", flags, json=star).status_code == 401
    assert call(client, "PUT", flags, alice, json={**star, "path": "../笔记.md"}).status_code == 400
    assert call(client, "PUT", flags, alice, json=star).json == {"starred": True, "later": False}
    assert call(client, "PUT", flags, alice, json=star).status_code == 200
    assert call(client, "PUT", flags, alice, json={**star, "scope": "public", "flag": "later"}).status_code == 200
    assert call(client, "GET", flags, alice, query_string={"flag": "starred"}).json["entries"][0]["path"] == NOTE
    assert call(client, "GET", flags, bob, query_string={"flag": "starred"}).json == {"entries": []}
    assert call(client, "GET", flags, alice, query_string={"scope": "public", "path": NOTE}).json == {
        "starred": False, "later": True,
    }
    assert call(client, "PUT", flags, alice, json={**star, "enabled": False}).json == {"starred": False, "later": False}
    assert call(client, "GET", flags, alice, query_string={"flag": "starred"}).json == {"entries": []}


def test_jotting_roundtrip_and_optimistic_lock(setup):
    _, app, (alice, bob) = setup
    client = app.test_client()
    jottings = "/api/v1/reading/jottings"
    created = call(client, "POST", jottings, alice, json={"title": "第一条", "body": "从浏览器写的正文。"})
    assert created.status_code == 201
    path = created.json["path"]
    assert path.startswith("Spark/笔记/") and path.endswith(".md")
    assert call(client, "GET", jottings, bob, query_string={"path": path}).status_code == 404
    original = call(client, "GET", jottings, alice, query_string={"path": path}).json
    assert original["title"] == "第一条" and original["body"] == "从浏览器写的正文。"
    payload = {"path": path, "sha": original["sha"], "title": "改后的标题", "body": "新的正文。"}
    assert call(client, "PUT", jottings, bob, json=payload).status_code == 404
    updated = call(client, "PUT", jottings, alice, json=payload)
    assert updated.status_code == 200
    assert updated.json["path"] == path
    assert call(client, "PUT", jottings, alice, json={**payload, "body": "过期版本"}).status_code == 412
    saved = call(client, "GET", jottings, alice, query_string={"path": path}).json
    assert saved["title"] == "改后的标题" and saved["body"] == "新的正文。"


TRANSCRIPTIONS = "/api/v1/workbench/transcriptions"
FEEDS = "/api/v1/workbench/subscriptions"
TREE = "/api/v1/private/tree"


def read_owned(client, alice, bob, path):
    own = call(client, "GET", PRIVATE_FILE, alice, query_string={"path": path})
    assert own.status_code == 200
    assert call(client, "GET", PRIVATE_FILE, bob, query_string={"path": path}).status_code == 404
    return own.get_data(as_text=True)


@pytest.mark.parametrize("pasted", [True, False])
def test_meeting_minutes_owned_by_submitter(setup, monkeypatch, pasted):
    from core import llm

    root, app, (alice, bob) = setup
    client = app.test_client()
    source = "18 日前由 Alice 完成测试交付。"
    private_sha = add_source(client, alice, source)
    add_source(client, bob, "另一个账号的会议内容")
    payload = body("meeting", private_sha)
    if pasted:
        payload = {**payload, "transcript": source, "sources": []}
    queued = call(client, "POST", REPORTS, alice, json=payload)
    assert queued.status_code == 202, queued.json
    assert source not in queued.get_data(as_text=True)

    def mock_llm(prompt, backend, **options):
        assert source in prompt and "另一个账号" not in prompt
        assert backend == "openrouter" and options["api_key"] == KEY
        assert "行动项只写记录中已经分派或明确答应做的事" in prompt
        notes = "## 行动项\nAlice 完成测试交付。"
        return f"```markdown\n{notes}\n```" if pasted else notes

    monkeypatch.setattr(llm, "complete", mock_llm)
    with closing(db.connect(db.db_path(str(root)))) as conn:
        row = conn.execute("SELECT sources, credential FROM private_report_jobs").fetchone()
        assert source not in row["sources"] and source.encode() not in row["credential"]
        assert run_one(conn, str(root), report_jobs.load_cipher(), "test/model", files.Limits(), threading.Event(), pytest.fail)
    job = call(client, "GET", REPORTS, alice).json["jobs"][0]
    assert job["status"] == "done" and job["path"].startswith("Spark/会议/会议纪要/")
    saved = read_owned(client, alice, bob, job["path"])
    assert "## 行动项" in saved and "```" not in saved


@pytest.mark.parametrize("provider_fails", [False, True])
def test_transcription_staging_and_cleanup(setup, monkeypatch, provider_fails):
    from io import BytesIO

    from cloud.processing import seam

    root, app, (alice, bob) = setup
    client = app.test_client()
    data = b"RIFF\x04\x00\x00\x00WAVE"
    secret = "fixture-openai-secret"

    def upload(token, consent="true", filename="private-name.wav"):
        return call(client, "POST", TRANSCRIPTIONS, token, data={
            "title": "私有录音", "consent": consent, "api_key": secret, "audio": (BytesIO(data), filename),
        })

    assert upload(None).status_code == 401
    assert upload(alice, "false").status_code == 400
    assert upload(alice, filename="private-name.txt").status_code == 400
    assert upload(alice).status_code == 202
    staged, = (root / "users").glob("*/tmp/*.tmp")
    assert staged.stat().st_mode & 0o777 == 0o600
    assert staged.read_bytes() == data

    def mock_asr(raw, ext, mime, key):
        assert (raw, ext, mime, key) == (data, ".wav", "audio/wav", secret)
        if provider_fails:
            raise RuntimeError(secret)
        return "这是本机模拟生成的文字记录。"

    monkeypatch.setattr(seam, "private_transcription", mock_asr)
    logs = []
    with closing(db.connect(db.db_path(str(root)))) as conn:
        assert run_one(conn, str(root), report_jobs.load_cipher(), "test/model", files.Limits(), threading.Event(), logs.append)
        assert conn.execute("SELECT credential FROM private_report_jobs").fetchone()[0] is None
    assert not staged.exists()
    assert all(secret not in log for log in logs)
    assert call(client, "GET", REPORTS, bob).json["jobs"] == []
    job = call(client, "GET", REPORTS, alice).json["jobs"][0]
    if provider_fails:
        assert job["status"] == "failed" and job["path"] is None
    else:
        assert job["status"] == "done" and job["path"].startswith("Spark/会议/文字记录/")
        assert "本机模拟" in read_owned(client, alice, bob, job["path"])


@pytest.mark.parametrize("kind", ["podcast", "track"])
def test_private_feed_roundtrip(setup, monkeypatch, kind):
    from cloud.processing import seam
    from cloud.worker import urlguard
    from cloud.workbench.runner import run_feed_once
    from core import llm

    root, app, (alice, bob) = setup
    client = app.test_client()
    audio_url = "https://media.example.org/episode.mp3"
    url = "https://feed.example.org/rss?token=private-feed-token"
    rss = f"""<rss version="2.0"><channel><title>测试</title>
        <item><guid>ep-1</guid><title>第一期</title><description>订阅资料。</description>
        <link>https://feed.example.org/ep-1</link>
        <enclosure type="audio/mpeg" url="{audio_url}"/></item>
        </channel></rss>""".encode()
    fetched = []

    def mock_fetch(location, limit):
        fetched.append(location)
        assert location in (audio_url, url)
        return (b"recording" if location == audio_url else rss), location

    def mock_asr(raw, ext, mime, key):
        assert raw == b"recording" and ext == ".mp3" and mime == "audio/mpeg" and key == "fixture-openai-secret"
        return "测试播客文字记录。"

    monkeypatch.setattr(urlguard, "fetch_private", mock_fetch)
    monkeypatch.setattr(seam, "private_transcription", mock_asr)
    monkeypatch.setattr(llm, "complete", lambda *_args, **_kwargs: "测试订阅小结。")
    payload = {
        "kind": kind, "title": "只给我的订阅", "url": url, "consent": True, "model_key": KEY,
        "asr_key": "fixture-openai-secret" if kind == "podcast" else "",
    }
    assert call(client, "POST", FEEDS, json=payload).status_code == 401
    assert call(client, "POST", FEEDS, alice, json={**payload, "consent": False}).status_code == 400
    assert call(client, "POST", FEEDS, alice, json={**payload, "url": "http://example.org/rss"}).status_code == 400
    created = call(client, "POST", FEEDS, alice, json=payload)
    assert created.status_code == 201, created.json
    assert "private-feed-token" not in created.get_data(as_text=True)
    feed_id = created.json["id"]
    route = f"{FEEDS}/{feed_id}"
    assert call(client, "POST", FEEDS, alice, json=payload).status_code == 409
    assert call(client, "GET", FEEDS, bob).json["items"] == []
    assert call(client, "PUT", route, bob, json={"action": "pause"}).status_code == 404
    assert call(client, "DELETE", route, bob).status_code == 404
    assert call(client, "PUT", route, alice, json={"action": "pause"}).json["enabled"] == 0
    assert call(client, "PUT", route, alice, json={"action": "check"}).status_code == 409
    assert call(client, "PUT", route, alice, json={"action": "resume"}).json["enabled"] == 1
    with closing(db.connect(db.db_path(str(root)))) as conn:
        protected = conn.execute("SELECT config FROM private_feeds").fetchone()[0]
        assert b"private-feed-token" not in protected and KEY.encode() not in protected

        def check():
            assert run_feed_once(conn, str(root), report_jobs.load_cipher(), "test/model", files.Limits(),
                                 threading.Event(), pytest.fail)

        check()
        item = call(client, "GET", FEEDS, alice).json["items"][0]
        assert item["status"] == "done" and item["detail"] == "新增 1 条"
        page = call(client, "GET", TREE, alice).json
        entry, = page["files"]
        path = entry["path"]
        expected_folder = "播客" if kind == "podcast" else "信息"
        assert path.startswith(f"Spark/{expected_folder}/")
        feed_items = call(client, "GET", route + "/items", alice)
        assert feed_items.json["items"] == [{"path": path, "title": "第一期", "published": ""}]
        assert call(client, "GET", route + "/items", bob).status_code == 404
        notes = read_owned(client, alice, bob, path)
        assert "测试订阅小结" in notes and "订阅资料" in notes
        if kind == "podcast":
            assert fetched.count(audio_url) == 0
            assert run_one(conn, str(root), report_jobs.load_cipher(), "test/model", files.Limits(),
                           threading.Event(), pytest.fail)
            transcription = call(client, "GET", REPORTS, alice).json["jobs"][0]
            assert transcription["path"].startswith("Spark/播客/")
            assert "测试播客文字记录" in read_owned(client, alice, bob, transcription["path"])
            assert fetched.count(audio_url) == 1
        else:
            assert audio_url not in fetched and "文字记录" not in notes

        assert call(client, "PUT", route, alice, json={"action": "check"}).status_code == 200
        check()
        assert call(client, "GET", FEEDS, alice).json["items"][0]["detail"] == "新增 0 条"
        assert conn.execute("SELECT count(*) FROM private_feed_items WHERE saved = 1").fetchone()[0] == 1
        assert call(client, "POST", FEEDS, bob, json=payload).status_code == 201
        check()
        bob_entry, = call(client, "GET", TREE, bob).json["files"]
        assert bob_entry["path"] != path
    assert call(client, "DELETE", route, alice).status_code == 200
    assert call(client, "GET", FEEDS, alice).json["items"] == []
    assert "订阅资料" in read_owned(client, alice, bob, path)


def test_private_feed_only_connects_to_checked_public_https(monkeypatch):
    import socket

    from cloud.worker import urlguard
    from core import sources

    connections = []

    def resolve(host, port, *, type):
        ip = "93.184.216.34" if host == "feed.example.org" else "127.0.0.1"
        return [(socket.AF_INET, type, socket.IPPROTO_TCP, "", (ip, port))]

    class Redirect:
        status = 302

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def getheader(self, name):
            assert name == "Location"
            return "https://unapproved.example.org/feed"

    class Https:
        def __init__(self, host, port, *, pinned, timeout):
            connections.append((host, port, pinned))

        def request(self, method, path, *, headers):
            assert method == "GET" and path == "/feed"
            assert "Cookie" not in headers and "Authorization" not in headers

        def getresponse(self):
            return Redirect()

        def close(self):
            pass

    monkeypatch.setattr(urlguard.socket, "getaddrinfo", resolve)
    monkeypatch.setattr(sources, "_PinnedHTTPSConnection", Https)
    with pytest.raises(urlguard.BlockedURL):
        urlguard.fetch_private("https://feed.example.org/feed", 100)
    assert connections == [("feed.example.org", 443, [(socket.AF_INET, ("93.184.216.34", 443))])]


def test_recording_provider_request_uses_fixed_endpoint(monkeypatch):
    import http.client

    from cloud.processing import seam

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, size):
            return b'{"text": "fixture provider transcription"}'

    class Connection:
        def __init__(self, host, *, timeout):
            assert host == "api.openai.com" and timeout > 0

        def request(self, method, path, body, headers):
            assert (method, path) == ("POST", "/v1/audio/transcriptions")
            assert headers["Authorization"] == "Bearer fixture-recording-key"
            assert headers["Content-Type"].startswith("multipart/form-data;")
            assert b'name="model"\r\n\r\ngpt-transcribe' in body
            assert b'name="file"; filename="recording.wav"' in body
            assert b"\r\n\r\nRIFF" in body

        def getresponse(self):
            return Response()

        def close(self):
            pass

    monkeypatch.setattr(http.client, "HTTPSConnection", Connection)
    assert seam.private_transcription(b"RIFF", ".wav", "audio/wav", "fixture-recording-key") == "fixture provider transcription"


@pytest.mark.parametrize("timing", [
    "00:00:01.000 --> 00:00:05.000",
    "00:01.000 --> 00:05.000",
    "59:59.500 --> 01:00:00.500 align:start",
])
def test_linked_meeting_uses_imported_text_and_stores_sources_separately(setup, monkeypatch, timing):
    from cloud.worker import urlguard
    from core import llm

    root, app, (alice, bob) = setup
    client = app.test_client()
    html_url = "https://example.org/meeting?token=private-link-token"
    captions = "https://media.example.org/recording.vtt"
    requests = []

    def fetch(url, limit):
        requests.append(url)
        if url == html_url:
            return (b"<html><head><title>Meeting notes</title></head><body><article>"
                    b"<p>Alice agreed to deploy the revised documentation by Friday.</p>"
                    b"</article></body></html>"), url
        assert url == captions
        return f"WEBVTT\n\n{timing}\nBob will review the test results.\n\n".encode(), url

    def generate(prompt, provider, **config):
        assert "Alice agreed to deploy" in prompt and "Bob will review" in prompt
        assert "private-link-token" not in prompt
        assert provider == "openrouter" and config["api_key"] == KEY
        return "## 行动项\n两条公开材料已经整理。"

    monkeypatch.setattr(urlguard, "fetch_private", fetch)
    monkeypatch.setattr(llm, "complete", generate)
    payload = {"kind": "meeting", "title": "链接会议", "sources": [], "api_key": KEY,
               "link_text": f"资料一：{html_url}\n字幕：{captions}", "consent": True}
    invalid = call(client, "POST", REPORTS, alice, json={**payload, "link_text": "http://example.org/transcript"})
    assert invalid.status_code == 400
    queued = call(client, "POST", REPORTS, alice, json=payload)
    assert queued.status_code == 202, queued.json
    with closing(db.connect(db.db_path(str(root)))) as conn:
        row = conn.execute("SELECT sources, credential FROM private_report_jobs").fetchone()
        assert "example.org" not in row["sources"] and b"private-link-token" not in row["credential"]
        assert run_one(conn, str(root), report_jobs.load_cipher(), "test/model", files.Limits(), threading.Event(), pytest.fail)
    assert requests == [html_url, captions]
    job = call(client, "GET", REPORTS, alice).json["jobs"][0]
    assert job["status"] == "done", job
    assert "两条公开材料" in read_owned(client, alice, bob, job["path"])
    material, = [item["path"] for item in call(client, "GET", TREE, alice).json["files"]
                 if item["path"].startswith("Spark/会议/文字记录/")]
    saved = read_owned(client, alice, bob, material)
    assert "Alice agreed" in saved and "Bob will review" in saved and "private-link-token" not in saved


def test_pause_transcription_queue_and_resume_after_restart(setup, monkeypatch):
    from io import BytesIO

    from cloud.private import files, vaults
    from cloud.processing import seam
    from cloud.worker import urlguard
    from cloud.workbench import runner

    root, app, (alice, bob) = setup
    client = app.test_client()
    submitted = []
    recording = b"RIFF fixture"
    remote_audio = "https://media.example.org/recording.mp3?token=private-audio"

    def enqueue(token, title):
        result = call(client, "POST", TRANSCRIPTIONS, token, data={
            "title": title, "consent": "true", "api_key": "fixture-openai-key",
            "audio": (BytesIO(recording), title + ".wav"),
        })
        assert result.status_code == 202
        return result.json

    def action(token, value):
        return call(client, "PUT", TRANSCRIPTIONS, token, json={"action": value})

    def fetch(url, limit):
        assert url == remote_audio
        return b"test remote bytes", url

    def transcribe(raw, ext, mime, key):
        submitted.append(raw)
        if raw == recording and len(submitted) == 2:
            assert action(alice, "pause").json["paused"]  # the one already running still finishes
        return "测试账号隔离与续跑。"

    assert action(alice, "pause").json["paused"]
    assert not call(client, "GET", REPORTS, bob).json["transcription_queue"]["paused"]
    first = enqueue(alice, "甲上传")
    discarded = enqueue(alice, "甲撤销")
    bob_job = enqueue(bob, "乙上传")
    second = call(client, "POST", "/api/v1/workbench/transcription-links", alice, json={
        "title": "甲链接", "url": remote_audio, "api_key": "fixture-openai-key", "consent": True,
    })
    assert second.status_code == 202
    cancelled = TRANSCRIPTIONS + "/" + discarded["id"]
    assert call(client, "DELETE", cancelled, bob).status_code == 404
    assert call(client, "DELETE", cancelled, alice).status_code == 200
    assert len(list((root / "users").glob("*/tmp/audio-*.tmp"))) == 2

    monkeypatch.setattr(urlguard, "fetch_private", fetch)
    monkeypatch.setattr(seam, "private_transcription", transcribe)
    with closing(db.connect(db.db_path(str(root)))) as conn:
        cipher = report_jobs.load_cipher()

        def once():
            return run_one(conn, str(root), cipher, "test/model", files.Limits(), threading.Event(), pytest.fail)

        # Simulate a pause across a service restart and a long break.
        conn.execute("UPDATE private_report_jobs SET created_at = created_at - 7200 WHERE id = ?", (first["id"],))
        account_id = conn.execute("SELECT account_id FROM private_report_jobs WHERE id = ?", (first["id"],)).fetchone()[0]
        pv = vaults.locate(str(root), account_id)
        current = next((root / "users" / account_id / "tmp").glob("audio-*.tmp"))
        import time
        import os
        os.utime(current, (time.time() - 7200, time.time() - 7200))
        assert files.sweep_stale_tmp(pv, files.AccountCache(account_id)) == 0
        report_jobs.recover(conn)
        assert once() and submitted == [recording]
        assert not once() and submitted == [recording]
        assert action(alice, "resume").json["paused"] is False
        # 重启时正在跑的转写不再自动重跑：标为失败，用户重新提交
        claimed = report_jobs.claim(conn)
        assert claimed["id"] == first["id"]
        runner.remove_staged(str(root), report_jobs.recover(conn), pytest.fail)
        row = conn.execute("SELECT status, credential, error FROM private_report_jobs WHERE id = ?",
                           (first["id"],)).fetchone()
        assert row["status"] == "failed" and row["credential"] is None and "重新提交" in row["error"]
        assert once() and submitted == [recording, b"test remote bytes"]
        assert not once() and len(submitted) == 2
    a_jobs = {row["id"]: row for row in call(client, "GET", REPORTS, alice).json["jobs"]}
    b_jobs = {row["id"]: row for row in call(client, "GET", REPORTS, bob).json["jobs"]}
    assert set(b_jobs) == {bob_job["id"]}
    assert a_jobs[first["id"]]["status"] == "failed"
    assert a_jobs[second.json["id"]]["status"] == "done"
    assert "续跑" in read_owned(client, alice, bob, a_jobs[second.json["id"]]["path"])
    assert "移出转写队列" in a_jobs[discarded["id"]]["error"]
    assert not list((root / "users").glob("*/tmp/audio-*.tmp"))


def test_private_feed_discovers_site_feed_and_apple_podcast(monkeypatch):
    from cloud.workbench import feed as private_feed
    from cloud.worker import urlguard
    article = "https://journal.example.org/"
    feed = "https://journal.example.org/feed.xml"
    apple = "https://podcasts.apple.com/us/podcast/fixture/id123456"
    lookup = "https://itunes.apple.com/lookup?id=123456&entity=podcast"
    content = b'<rss version="2.0"><channel><item><guid>one</guid><title>Headline</title></item></channel></rss>'

    def fetch(url, limit):
        bodies = {
            article: b'<link rel="alternate" type="application/rss+xml" href="/feed.xml">',
            lookup: ('{"results":[{"collectionId":123456,"feedUrl":"' + feed + '"}]}').encode(),
            feed: content,
        }
        return bodies[url], url

    monkeypatch.setattr(urlguard, "fetch_private", fetch)
    for url in (article, apple):
        entry, = private_feed.load(url)
        assert entry["title"] == "Headline"


def test_private_playlist_passes_only_canonical_ids_to_caption_reader(tmp_path, monkeypatch):
    from cloud.processing import seam

    vid = "2fxk2FBPHhY"
    source = tmp_path / "fixture.en.vtt"
    source.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:04.000\nPublic captions from the meeting.\n")
    calls = []

    def playlist(url, *, cookies, playlist_limit):
        assert url == "https://www.youtube.com/playlist?list=PLabcdef0123456789012345"
        assert cookies == seam.COOKIES and playlist_limit == 3
        return {"entries": [{"id": vid, "title": "Opening remarks", "url": f"https://www.youtube.com/watch?v={vid}"}]}

    def captions(video_id, folder, languages, *, cookies):
        assert video_id == vid and folder == str(tmp_path)
        assert languages == ["zh", "zh-Hans", "en"] and cookies == seam.COOKIES
        calls.append(video_id)
        return {"path": str(source)}

    monkeypatch.setattr(seam.pipeline, "_fetch_youtube_playlist", playlist)
    monkeypatch.setattr(seam.pipeline, "download_subtitle", captions)
    result = seam.private_youtube_material(
        "https://youtube.com/playlist?list=PLabcdef0123456789012345&arbitrary=unused", str(tmp_path), 3, lambda: False,
    )
    assert calls == [vid]
    assert result == [("Opening remarks", f"https://www.youtube.com/watch?v={vid}", "Public captions from the meeting.")]



def test_preview_and_generate_selected_meeting_documents(setup, monkeypatch):
    from cloud.processing import seam
    from cloud.worker import urlguard

    root, app, (alice, bob) = setup
    client = app.test_client()
    agenda = "https://conference.example.org/program"
    first = "https://www.youtube.com/watch?v=aaaaaaaaaaa"
    second = "https://www.youtube.com/watch?v=bbbbbbbbbbb"
    third = "https://www.youtube.com/watch?v=ccccccccccc"
    seen = []

    def playlist(url, limit):
        return {"summit_title": "公开技术会议", "entries": [
            {"url": first, "id": "aaaaaaaaaaa", "title": "Talk A", "duration": 300},
            {"url": second, "id": "bbbbbbbbbbb", "title": "Talk B", "duration": 500},
            {"url": third, "id": "ccccccccccc", "title": "Main Stage", "is_raw_session": True},
        ]}

    def get_page(url, _):
        assert url == agenda
        return (b'<div class="event"><div class="event-time">9:00 AM</div><a href="' + second.encode()
                + b'">B</a></div>', url)

    def captions(url, directory, limit, stop, *, subtitle):
        assert url in (first, second)
        assert subtitle == "en"
        seen.append(url)
        return [(("Talk B" if url == second else "Talk A"), url, f"{url[-1]} testing transcript")]

    monkeypatch.setattr(seam, "private_youtube_entries", playlist)
    monkeypatch.setattr(urlguard, "fetch_private", get_page)
    route = "/api/v1/workbench/meeting-topics"
    request = {"link_text": "https://www.youtube.com/playlist?list=PL-example", "agenda_url": agenda}
    assert call(client, "POST", route, json=request).status_code == 401
    assert call(client, "POST", route, alice, json={**request, "agenda_url": "http://localhost/"}).status_code == 400
    response = call(client, "POST", route, alice, json=request)
    assert response.status_code == 202, response.json
    result_uri = f"{route}/{response.json['id']}"
    assert call(client, "GET", result_uri, bob).status_code == 404
    assert call(client, "GET", result_uri, alice).json["status"] == "queued"
    with closing(db.connect(db.db_path(str(root)))) as conn:
        assert run_preview_once(conn, report_jobs.load_cipher(), threading.Event(), pytest.fail)
    state = call(client, "GET", result_uri, alice).json
    assert state["status"] == "done", state
    preview = state["result"]
    assert preview["title"] == "公开技术会议"
    assert preview["agenda_matched"] == 1
    assert [item["url"] for item in preview["entries"]] == [second, first, third]
    assert preview["entries"][-1]["full_session"]
    assert call(client, "GET", result_uri, bob).status_code == 404

    models = call(client, "GET", REPORTS, alice).json["openrouter_models"]
    selected_model = models[0]["v"]
    assert call(client, "PUT", "/api/v1/workbench/settings", alice,
                json={"provider": "openrouter", "model": "test/account-default"}).status_code == 200

    def generate_summary(title, text, length, key, model, stop):
        assert (length, key, model) == ("detailed", KEY, selected_model)
        return f"{title} 的议题小结"

    def generate_speech(title, text, subtitle, language, key, model, stop):
        assert (subtitle, language, key, model) == ("en", "separate", KEY, selected_model)
        return [("整理稿（中文）", "中文版"), ("整理稿（英文）", "English version")]

    monkeypatch.setattr(seam, "private_youtube_material", captions)
    monkeypatch.setattr(seam, "private_topic_summary", generate_summary)
    monkeypatch.setattr(seam, "private_speech_scripts", generate_speech)
    def generate_overall(title, text, key, model, stop):
        assert model == selected_model
        assert text.index("Talk B") < text.index("Talk A")
        return "# 大会总结\n\n" + text

    monkeypatch.setattr(seam, "private_meeting", generate_overall)
    payload = {"kind": "meeting", "title": "公开技术会议", "links": [second, first],
               "api_key": KEY, "consent": True, "meeting_options": {
                   "outputs": ["transcript", "summary", "speech", "overall"], "subtitle": "en",
                   "speech_language": "separate", "summary_length": "detailed", "model": selected_model,
               }}
    invalid = {**payload, "meeting_options": {**payload["meeting_options"], "model": "invalid model id"}}
    assert call(client, "POST", REPORTS, alice, json=invalid).status_code == 400
    response = call(client, "POST", REPORTS, alice, json=payload)
    assert response.status_code == 202, response.json
    with closing(db.connect(db.db_path(str(root)))) as conn:
        assert run_one(conn, str(root), report_jobs.load_cipher(), "test/model", files.Limits(), threading.Event(), pytest.fail)
    assert seen == [second, first]
    job, = call(client, "GET", REPORTS, alice).json["jobs"]
    assert job["status"] == "done" and job["path"].endswith("/会议导览.md"), job
    folder = job["path"].rsplit("/", 1)[0]
    overview = read_owned(client, alice, bob, job["path"])
    assert "01 整理稿（中文）.md" in overview and "02 议题小结.md" in overview
    assert "Main Stage" not in overview and overview.index("Talk B") < overview.index("Talk A")
    assert "b testing transcript" in read_owned(client, alice, bob, f"{folder}/01 文字记录.md")
    assert "English version" in read_owned(client, alice, bob, f"{folder}/02 整理稿（英文）.md")
    assert "Talk A 的议题小结" in read_owned(client, alice, bob, f"{folder}/02 议题小结.md")
    assert "大会总结" in read_owned(client, alice, bob, f"{folder}/大会总结.md")


def test_meeting_only_saves_transcript_without_provider_key_or_consent(setup, monkeypatch):
    from core import llm

    root, app, (alice, bob) = setup
    client = app.test_client()
    monkeypatch.setattr(llm, "complete", lambda *args, **kwargs: pytest.fail("transcript only used a provider"))
    request = {"kind": "meeting", "title": "私有记录", "transcript": "已有的私有会议原文。",
               "meeting_options": {"outputs": ["transcript"]}}
    assert call(client, "POST", REPORTS, alice, json=request).status_code == 202
    with closing(db.connect(db.db_path(str(root)))) as conn:
        assert run_one(conn, str(root), report_jobs.load_cipher(), "test/model", files.Limits(), threading.Event(), pytest.fail)
    job, = call(client, "GET", REPORTS, alice).json["jobs"]
    assert job["status"] == "done", job
    folder = job["path"].rsplit("/", 1)[0]
    assert "已有的私有会议原文" in read_owned(client, alice, bob, f"{folder}/01 文字记录.md")
    assert call(client, "GET", PRIVATE_FILE, alice, query_string={"path": f"{folder}/大会总结.md"}).status_code == 404


def test_manual_feed_preview_and_selected_import_are_account_scoped(setup, monkeypatch):
    from cloud.workbench import feed as private_feed
    from cloud.workbench.runner import run_feed_once

    root, app, (alice, bob) = setup
    client = app.test_client()
    entries = [{"id": char * 64, "title": title, "day": "20261208",
                "link": "https://example.org/article", "body": "公开来源的正文", "audio": "", "ext": ""}
               for char, title in [("a", "保留这篇"), ("b", "不导入这篇")]]
    monkeypatch.setattr(private_feed, "load", lambda url: entries)
    request = {"title": "手动信息订阅", "kind": "track", "url": "https://example.org/feed", "run_mode": "manual"}
    response = call(client, "POST", FEEDS, alice, json=request)
    assert response.status_code == 201, response.json
    item_id = response.json["id"]
    route = f"{FEEDS}/{item_id}/candidates"
    with closing(db.connect(db.db_path(str(root)))) as conn:
        def run():
            assert run_feed_once(conn, str(root), report_jobs.load_cipher(), "test/model", files.Limits(),
                                 threading.Event(), pytest.fail)
        run()
        assert call(client, "GET", TREE, alice).json["files"] == []
        inbox = "/api/v1/workbench/subscription-inbox?kind=track"
        assert len(call(client, "GET", inbox, alice).json["items"]) == 2
        assert not call(client, "GET", inbox, bob).json["items"]
        selection = {"items": ["a" * 64]}
        assert call(client, "POST", route, bob, json=selection).status_code == 404
        assert call(client, "POST", route, alice, json=selection).status_code == 202
        assert call(client, "POST", route, alice, json=selection).status_code == 202
        run()
        library = "/api/v1/workbench/subscription-library?kind=track"
        item, = call(client, "GET", library, alice).json["items"]
        assert item["title"] == "保留这篇"
        assert "公开来源的正文" in read_owned(client, alice, bob, item["path"])
        assert call(client, "GET", library, bob).json["items"] == []
        remaining, = call(client, "GET", inbox, alice).json["items"]
        assert remaining["title"] == "不导入这篇" and not remaining["requested"]


def test_temporary_capture_finishes_once_and_clears_processing_key(setup, monkeypatch):
    from cloud.worker import urlguard
    from cloud.workbench.runner import run_feed_once
    from core import llm

    root, app, (alice, bob) = setup
    client = app.test_client()
    public = b"<html><head><title>Example</title></head><body><article><p>One-time source content.</p></article></body></html>"
    monkeypatch.setattr(urlguard, "fetch_private", lambda url, limit: (public, url))
    monkeypatch.setattr(llm, "complete", lambda *args, **kwargs: "临时小结")
    request = {"title": "临时阅读", "kind": "track", "url": "https://example.org/article",
               "run_mode": "once", "model_key": KEY, "consent": True}
    response = call(client, "POST", FEEDS, alice, json=request)
    assert response.status_code == 201, response.json
    with closing(db.connect(db.db_path(str(root)))) as conn:
        args = (conn, str(root), report_jobs.load_cipher(), "test/model", files.Limits(),
                threading.Event(), pytest.fail)
        assert run_feed_once(*args)
        row = conn.execute("SELECT enabled, config FROM private_feeds").fetchone()
        assert tuple(row) == (0, b"")
        assert not run_feed_once(*args)
    item, = call(client, "GET", TREE, alice).json["files"]
    assert "临时小结" in read_owned(client, alice, bob, item["path"])


def test_stop_leaves_account_transcriptions_pending(setup):
    root, app, (alice, bob) = setup
    client = app.test_client()
    route = "/api/v1/workbench/transcriptions"
    response = call(client, "PUT", route, alice, json={"action": "stop"})
    assert response.json == {"paused": True, "stopped": True, "max_pending": 8}
    assert not call(client, "GET", REPORTS, bob).json["transcription_queue"]["paused"]
    request = {"title": "待转写", "url": "https://example.org/sample.mp3", "api_key": KEY, "consent": True}
    assert call(client, "POST", "/api/v1/workbench/transcription-links", alice, json=request).status_code == 202
    with closing(db.connect(db.db_path(str(root)))) as conn:
        assert report_jobs.claim(conn) is None
        assert call(client, "PUT", route, alice, json={"action": "resume"}).json["paused"] is False
        assert report_jobs.claim(conn)["kind"] == "transcribe"


@pytest.mark.parametrize(("variant", "marker"), [("reading", "阅读复盘"), ("topic", "时间线"),
                                                 ("clips", "以前的剪藏"), ("discuss", "我的问题")])
def test_report_variants_use_only_selected_private_notes(setup, monkeypatch, variant, marker):
    from core import llm

    root, app, (alice, bob) = setup
    client = app.test_client()
    sha = add_source(client, alice, "# 一份私有读物\n\n只有 Alice 的内容。")
    add_source(client, bob, "# 不应被读取的内容")
    calls = []

    def generate(prompt, backend, **options):
        assert marker in prompt and "一份私有读物" in prompt and "不应被读取" not in prompt
        assert backend == "openrouter" and options["model"] == "test/custom"
        calls.append(prompt)
        return "TITLE: 测试复盘\n\n## 核对\n生成完成。"

    monkeypatch.setattr(llm, "complete", generate)
    request = {**body("review", sha), "report_options": {"variant": variant, "focus": "我的问题", "model": "test/custom"}}
    response = call(client, "POST", REPORTS, alice, json=request)
    assert response.status_code == 202, response.json
    with closing(db.connect(db.db_path(str(root)))) as conn:
        assert run_one(conn, str(root), report_jobs.load_cipher(), "test/model", files.Limits(), threading.Event(), pytest.fail)
    assert len(calls) == 1
    job, = call(client, "GET", REPORTS, alice).json["jobs"]
    assert "生成完成" in read_owned(client, alice, bob, job["path"])


def test_private_annotations_save_reflection_without_losing_marks(setup):
    _, app, (alice, bob) = setup
    client = app.test_client()
    sha = add_source(client, alice, "# 标题\n\n==记下来的话==[^note-1]\n\n[^note-1]: 原批注\n")
    endpoint = "/api/v1/reading/annotations"
    query = {"path": NOTE}
    payload = {"path": NOTE, "sha": sha, "reflection": "读完以后留下的想法"}
    assert call(client, "GET", endpoint, bob, query_string=query).status_code == 404
    assert call(client, "PUT", endpoint, bob, json=payload).status_code == 404
    response = call(client, "PUT", endpoint, alice, json=payload)
    assert response.status_code == 200, response.json
    assert response.json["items"][0]["notes"] == ["原批注"]
    assert response.json["reflection"] == payload["reflection"]
    assert call(client, "PUT", endpoint, alice, json=payload).status_code == 412


def test_复盘_根目录的笔记不崩():
    from cloud.processing import seam
    seen = {}

    def fake(prompt, *a, **k):
        seen["prompt"] = prompt
        return "# 标题\n正文"
    import core.llm as llm
    orig = llm.complete
    llm.complete = fake
    try:
        out = seam.private_report("review", "t", {"笔记.md": "# 甲\n正文", "a/b.md": "# 乙\n正文"},
                                  "k" * 20, "m", lambda: False, options={"variant": "picked"})
    finally:
        llm.complete = orig
    assert "正文" in out


def test_订阅_http音频不排转写():
    from cloud.workbench import runner as workbench
    class Boom:
        def __getattr__(self, name):
            raise AssertionError("不该入队")
    entry = {"id": "x", "title": "t", "audio": "http://cdn.example/a.mp3", "ext": ".mp3"}
    assert workbench._queue_episode(Boom(), None, "a", "f", "Spark/播客/x.md", entry, "k" * 20) is None


def test_停用账号_排队任务取消_密钥清掉_订阅停用(setup):
    from cloud.workbench import runner

    root, app, (alice, bob) = setup
    client = app.test_client()
    sha = add_source(client, alice, "# 笔记\n正文")
    bob_sha = add_source(client, bob, "# 笔记\n正文")
    assert call(client, "POST", REPORTS, alice, json=body("insight", sha)).status_code == 202
    assert call(client, "POST", REPORTS, bob, json=body("insight", bob_sha)).status_code == 202
    with closing(db.connect(db.db_path(str(root)))) as conn:
        ids = [r[0] for r in conn.execute("SELECT id FROM accounts ORDER BY email").fetchall()]
        conn.execute("UPDATE accounts SET status = 'disabled' WHERE id = ?", (ids[0],))
        conn.commit()
        runner.purge_inactive(conn, str(root), pytest.fail)
        rows = {r["account_id"]: r for r in conn.execute(
            "SELECT account_id, status, credential FROM private_report_jobs").fetchall()}
    assert rows[ids[0]]["status"] == "failed" and rows[ids[0]]["credential"] is None
    assert rows[ids[1]]["status"] == "queued" and rows[ids[1]]["credential"] is not None


def test_workbench_defaults_are_private_and_task_override_wins(setup):
    root, app, (alice, bob) = setup
    client = app.test_client()
    settings = "/api/v1/workbench/settings"
    update = {"provider": "openrouter", "key": KEY, "model": "example/custom"}
    assert call(client, "PUT", settings, json=update).status_code == 401
    assert call(client, "PUT", settings, alice, json={**update, "account_id": "bob"}).status_code == 400
    saved = call(client, "PUT", settings, alice, json=update)
    assert saved.json["openrouter"] == {"configured": True, "model": "example/custom"}
    assert KEY not in saved.get_data(as_text=True)
    assert not call(client, "GET", REPORTS, bob).json["settings"]["openrouter"]["configured"]
    sha = add_source(client, alice, "# Alice")
    request = {**body("insight", sha), "api_key": ""}
    assert call(client, "POST", REPORTS, alice, json={**request, "consent": False}).status_code == 400
    assert call(client, "POST", REPORTS, bob, json=request).status_code == 400
    assert call(client, "POST", REPORTS, alice, json=request).status_code == 202
    with closing(db.connect(db.db_path(str(root)))) as conn:
        cipher = report_jobs.load_cipher()
        job = report_jobs.claim(conn)
        assert report_jobs.credential(cipher, job) == KEY
        report_jobs.finish(conn, job["id"], error="fixture")
        stored = conn.execute("SELECT credential FROM private_workbench_settings").fetchone()[0]
        assert KEY.encode() not in stored
    override = "fixture-temporary-key"
    assert call(client, "POST", REPORTS, alice, json={**request, "api_key": override}).status_code == 202
    with closing(db.connect(db.db_path(str(root)))) as conn:
        job = report_jobs.claim(conn)
        assert report_jobs.credential(cipher, job) == override
        report_jobs.finish(conn, job["id"], error="fixture")
    assert call(client, "PUT", settings, alice, json={"provider": "openrouter", "key": None}).status_code == 200
    assert call(client, "POST", REPORTS, alice, json=request).status_code == 400


def test_workbench_settings_write_is_rate_limited(setup):
    root, app, (alice, bob) = setup
    client = app.test_client()
    settings = "/api/v1/workbench/settings"
    clear = {"provider": "openrouter", "key": None}
    for _ in range(workbench_api.SETTINGS_WRITES_PER_MINUTE):
        assert call(client, "PUT", settings, alice, json=clear).status_code == 200
    limited = call(client, "PUT", settings, alice, json=clear)
    assert limited.status_code == 429 and int(limited.headers["Retry-After"]) >= 1
    assert call(client, "PUT", settings, bob, json=clear).status_code == 200      # 别的账号不受影响


def test_第三方库异常带着钥匙_日志和任务状态里都没有(setup, monkeypatch):
    """服务商的错误文字可能回显请求里的钥匙。运行日志只写异常类型名，任务状态是固定句子。"""
    from apps.insight import llm as insight_llm
    from core import llm
    root, app, (alice, _bob) = setup
    client = app.test_client()
    saved_key = "fixture-saved-key-0001"
    assert call(client, "PUT", "/api/v1/workbench/settings", alice,
                json={"provider": "openrouter", "key": saved_key}).status_code == 200
    sha = add_source(client, alice, "# 笔记\n正文")
    assert call(client, "POST", REPORTS, alice, json={**body("insight", sha), "api_key": ""}).status_code == 202

    def boom(prompt, backend, **config):
        raise RuntimeError(f"401 invalid key {config['api_key']} for {config['api_base']}")

    monkeypatch.setattr(insight_llm, "complete", boom)
    monkeypatch.setattr(llm, "complete", boom)
    logs = []
    with closing(db.connect(db.db_path(str(root)))) as conn:
        assert run_one(conn, str(root), report_jobs.load_cipher(), "test/model", files.Limits(),
                       threading.Event(), logs.append)
    assert logs and not any(saved_key in line for line in logs)
    listing = call(client, "GET", REPORTS, alice)
    assert listing.json["jobs"][0]["status"] == "failed"
    assert saved_key not in listing.get_data(as_text=True)
