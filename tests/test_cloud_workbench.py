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
