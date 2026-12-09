"""Private report generation uses the submitting account's files, credential and output directory."""

import os
import threading
from contextlib import closing

import pytest

from cloud import db
from cloud.accounts import passwords, service, sessions
from cloud.api.app import create_app
from cloud.private import files, report_jobs
from cloud.worker.workbench import run_one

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
    from cloud.worker.workbench import run_feed_once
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


def test_linked_meeting_uses_imported_text_and_stores_sources_separately(setup, monkeypatch):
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
        return b"WEBVTT\n\n00:00:01.000 --> 00:00:05.000\nBob will review the test results.\n\n", url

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
        claimed = report_jobs.claim(conn)
        assert claimed["id"] == first["id"]
        report_jobs.recover(conn)
        assert once() and submitted == [recording, recording]
        assert not once() and submitted == [recording, recording]
        assert action(alice, "resume").json["paused"] is False
        assert once() and submitted[-1] == b"test remote bytes"
    a_jobs = {row["id"]: row for row in call(client, "GET", REPORTS, alice).json["jobs"]}
    b_jobs = {row["id"]: row for row in call(client, "GET", REPORTS, bob).json["jobs"]}
    assert set(b_jobs) == {bob_job["id"]}
    for job_id in (first["id"], second.json["id"]):
        job = a_jobs[job_id]
        assert job["status"] == "done"
        assert "续跑" in read_owned(client, alice, bob, job["path"])
    assert "移出转写队列" in a_jobs[discarded["id"]]["error"]
    assert not list((root / "users").glob("*/tmp/audio-*.tmp"))


def test_private_feed_discovers_site_feed_and_apple_podcast(monkeypatch):
    from cloud.worker import private_feed, urlguard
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
