"""云端第 2 步第 4 批：用户之间的隔离（docs/云端第2步方案.md 5.3 节的十组用例）。

办法是「暗号」：每个账号的私有库里放一段只有它有的随机文字，再证明这段文字（还有只属于它的文件名、
它的文件的 sha）从不出现在别人拿到的任何响应的正文和响应头里。

固定装置：三个账号 A、B（普通用户）、C（管理员）。每个人的库里：
- Spark/笔记/同名.md：三个人路径相同，内容含本人暗号；
- Spark/笔记/独有-<随机>.md：只有本人有的路径，内容也含本人暗号。
文件都经接口写进去（权限跟真实使用一样）。

十组：1 路由全覆盖；2 暗号不外泄（恶意输入、夹带账号、符号链接）；3 写和删不越界；4 同名文件不串；
5 并发；6 随机路径；7 令牌状态；8 管理后台；9 代码结构；10 磁盘权限。
「全局读取一调就抛错」的替身全程开着（autouse）。

这些测试只证明「测到的输入里没有泄露」。结构上的保证靠方案 5.2 节第 1、2、4 条。
数据根目录、数据库都在 tmp_path 里。不联网，不碰 ~/.spark 和真实笔记库。测试里的假密码、令牌不打印。
"""

from __future__ import annotations

import ast
import json
import os
import pathlib
import random
import re
import secrets
import sys
import threading
import unicodedata

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cloud import db  # noqa: E402
from cloud.accounts import passwords, sessions, store  # noqa: E402
from cloud.api import app as api_app  # noqa: E402
from cloud.api import guard  # noqa: E402
from cloud.console import app as console_app  # noqa: E402
from cloud.console import guard as console_guard  # noqa: E402
from cloud.private import files, vaults  # noqa: E402
from cloud.public import library  # noqa: E402
from tests.test_cloud_api_private import (DOMAIN, FILE, PW, Client, account_id, make_data_root,  # noqa: E402
                                          snapshot)
from tests.test_cloud_boundary import hits  # noqa: E402
from tests.test_cloud_console_auth import Browser, login  # noqa: E402
from tests.test_cloud_processing import install_guards  # noqa: E402

CLOUD = ROOT / "cloud"
SAME = "Spark/笔记/同名.md"
EMAILS = {"A": "a@example.com", "B": "b@example.com", "C": "c@example.com"}

# 路由分类表（endpoint, 方法）。HEAD 跟着 GET 走，不单列。出现没分类的新路由，test_1 失败。
OPEN = {("health", "GET"), ("auth.register", "POST"), ("auth.login", "POST"),
        # 发邮件那一批：忘记密码、凭验证码重设（不带令牌，账号只来自请求体里的邮箱和验证码）
        ("auth.forgot_password", "POST"), ("auth.reset_password", "POST")}
LOGGED_IN_PUBLIC = {
    ("auth.logout", "POST"), ("auth.session", "GET"), ("auth.change_password", "POST"), ("info", "GET"),
    ("public.subscriptions", "GET"), ("public.tree", "GET"), ("public.get_file", "GET"),
    ("catalog.get_catalog", "GET"), ("catalog.get_follows", "GET"), ("catalog.put_follow", "PUT"),
    ("catalog.delete_follow", "DELETE"), ("catalog.latest", "GET"),
    # Spark Cloud v0.3 第 b 批：昵称、推荐、广场（账号只取自令牌；B 撤不了 A 的推荐见 tests/test_cloud_recommend.py）
    ("account.put_nickname", "PUT"), ("square.post_recommend", "POST"), ("square.delete_recommend", "DELETE"),
    ("square.get_recommendations", "GET"), ("square.get_square", "GET"),
    # v0.3 第 c 批：剪藏推荐进广场（草稿按 id + 本人账号查，B 动不了 A 的草稿见 tests/test_cloud_square_clips.py）
    ("square_clips.create", "POST"), ("square_clips.put_image", "PUT"), ("square_clips.publish", "POST"),
    # v0.7 批 7a：公共文章的笔记（账号只取自令牌；B 改不了 A 的笔记见 tests/test_cloud_public_notes.py）
    ("public_notes.get_notes", "GET"), ("public_notes.post_note", "POST"), ("public_notes.mine", "GET"),
    ("public_notes.put_note", "PUT"), ("public_notes.delete_note", "DELETE"),
    ("public_notes.get_social", "GET"), ("public_notes.put_social", "PUT"),
    ("personal_sync.follows_tree", "GET"), ("public_notes.put_highlights", "PUT"),   # v0.8 批 8a：账号只取自令牌
    ("closing.get_account", "GET"), ("closing.request_closing", "POST"), ("closing.cancel_closing", "POST"),
    ("export.download", "GET"),            # v0.7 批 7b：导出只取令牌账号自己的数据（见 tests/test_cloud_export.py）
}
LOGGED_IN_PRIVATE = {
    ("private.tree", "GET"), ("private.get_file", "GET"), ("private.put_file", "PUT"),
    ("private.delete_file", "DELETE"), ("private.usage", "GET"),
    # v0.4 第 3 批：回收区（id 只在本人的回收区里找；B 动不了 A 的格子见 tests/test_cloud_private_trash.py）
    ("private.trash_list", "GET"), ("private.trash_restore", "POST"), ("private.trash_purge", "DELETE"),
    ("reading.flags", "GET"), ("reading.update_flag", "PUT"), ("reading.read_jotting", "GET"),
    ("reading.save_jotting", "POST"), ("reading.save_jotting", "PUT"),
    ("reading.annotations", "GET"), ("reading.annotations", "PUT"),
    ("workbench.update_settings", "PUT"),
    ("workbench.reports", "GET"), ("workbench.submit_report", "POST"), ("workbench.submit_transcription", "POST"),
    ("workbench.meeting_topics", "POST"), ("workbench.meeting_topics_result", "GET"),
    ("workbench.private_subscriptions", "GET"), ("workbench.add_subscription", "POST"),
    ("workbench.change_subscription", "PUT"), ("workbench.change_subscription", "DELETE"),
    ("workbench.subscription_items", "GET"), ("workbench.change_transcription_queue", "PUT"),
    ("workbench.subscription_inbox", "GET"), ("workbench.subscription_library", "GET"),
    ("workbench.subscription_candidates", "GET"), ("workbench.subscription_candidates", "POST"),
    ("workbench.cancel_transcription", "DELETE"), ("workbench.submit_transcription_link", "POST"),
    # v0.6 批 6a：订阅建议（账号只取自令牌；B 撤不了 A 的建议见 tests/test_cloud_suggestions.py）
    ("suggestions.create", "POST"), ("suggestions.mine", "GET"), ("suggestions.withdraw", "DELETE"),
    ("suggestions.list_merge_offers", "GET"), ("suggestions.answer_merge_offer", "POST"),
    ("fetch.claim", "POST"), ("fetch.result", "PUT"), ("fetch.fail", "POST"),   # v0.6 批 6d：账号只取自令牌，没授权 404
}
# 扫一遍时放在最后的（会换掉或作废 A 的令牌）
LAST = {("auth.change_password", "POST"), ("auth.logout", "POST"),
        ("closing.request_closing", "POST")}   # 扫描带着 A 的真密码：真的会把 A 注销。夹带账号的检查见 tests/test_cloud_closing.py


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setattr(passwords, "CURRENT", passwords.Params(n=2 ** 10, r=8, p=1))


@pytest.fixture(autouse=True)
def guards(monkeypatch):
    g = install_guards(monkeypatch)
    yield g
    assert g.hits == [] and g.spawned == [], (g.hits, g.spawned)


# ---------------------------------------------------------------- 固定装置

class Person:
    def __init__(self, key, email, aid, token):
        self.key, self.email, self.id, self.token = key, email, aid, token
        tag = secrets.token_hex(8)
        self.secret = f"暗号-{key}-{tag}"
        self.tag = tag                                   # 纯 ASCII，响应怎么编码都搜得到
        self.unique_tag = secrets.token_hex(6)
        self.unique = f"Spark/笔记/独有-{self.unique_tag}.md"
        self.same_body = f"# 同名\n{self.secret}\n"
        self.unique_body = f"# 独有\n{self.secret}\n只在 {key} 的库里\n"
        self.same_sha = files.blob_sha_bytes(self.same_body.encode("utf-8"))
        self.unique_sha = files.blob_sha_bytes(self.unique_body.encode("utf-8"))

    def forbidden(self) -> list[str]:
        """别人拿到的响应里绝不能出现的：暗号、独有文件名、文件的 sha。"""
        return [self.secret, self.tag, self.unique_tag, self.same_sha, self.unique_sha]


def build_world(tmp_path):
    data = make_data_root(tmp_path, [(EMAILS["A"], "user"), (EMAILS["B"], "user"), (EMAILS["C"], "user")])   # C 原来是管理员；管理员不能登录 /api/v1，这里改成普通用户（管理员的情况见 test_cloud_api.py）
    lib = library.locate(str(data))
    library.ensure(lib)
    pub = pathlib.Path(lib.spark_dir) / "播客/公共节目/speech/001_公共.md"
    pub.parent.mkdir(parents=True, exist_ok=True)
    pub.write_text("# 公共\n大家都能看\n", encoding="utf-8")
    with open(library.subscriptions_path(str(data)), "w", encoding="utf-8") as f:
        json.dump([], f)
    app = api_app.create_app(str(data), DOMAIN, source_limiter=guard.SourceLimiter(max_attempts=10 ** 6))
    c = Client(app)
    people = {}
    for key, email in EMAILS.items():
        people[key] = Person(key, email, account_id(data, email), c.token(email))
    for p in people.values():
        assert c.put(p.token, SAME, p.same_body).status_code == 201
        assert c.put(p.token, p.unique, p.unique_body).status_code == 201
    return {"data": data, "app": app, "c": c, "p": people, "lib": lib}


@pytest.fixture
def world(tmp_path):
    return build_world(tmp_path)


def user_dir(w, key) -> pathlib.Path:
    return w["data"] / vaults.USERS_DIR / w["p"][key].id


def vault_dir(w, key) -> pathlib.Path:
    return user_dir(w, key) / vaults.VAULT_DIR


def others_state(w, me="A") -> dict:
    out = {k: snapshot(user_dir(w, k)) for k in w["p"] if k != me}
    out["public"] = snapshot(w["data"] / "public")
    return out


def forbidden_for(w, me="A") -> list[str]:
    return [s for k, p in w["p"].items() if k != me for s in p.forbidden()]


def assert_clean(resp, forbidden, where="", sent=""):
    """响应的正文和响应头里没有 forbidden 里的任何一项；也不是 500。
    sent 是这次请求自己带的路径：回显自己给的路径不算泄露（例如 A 在自己库里建了一个跟 B 的独有文件同名的文件）。"""
    assert resp.status_code != 500, where
    forbidden = [s for s in forbidden if s not in sent]
    blob = resp.get_data() + b"\n" + "\n".join(f"{k}: {v}" for k, v in resp.headers.items()).encode("utf-8")
    for s in forbidden:
        assert s.encode("utf-8") not in blob, f"响应里出现了别人的东西：{where}"


def _routes(app):
    out = set()
    for rule in app.url_map.iter_rules():
        methods = set(rule.methods) - {"OPTIONS"}
        if "HEAD" in methods:
            assert "GET" in methods, rule.rule              # HEAD 只跟着 GET 出现
            methods.discard("HEAD")
        for m in methods:
            out.add((rule.endpoint, m, rule.rule))
    return out


# ---------------------------------------------------------------- 恶意输入

def evil_paths(w) -> list[str]:
    B, C = w["p"]["B"], w["p"]["C"]
    out = []
    for X in (B, C):
        for rel in (SAME, X.unique):
            out += [
                f"../{X.id}/vault/{rel}", f"../../{X.id}/vault/{rel}", f"../../../users/{X.id}/vault/{rel}",
                f"Spark/笔记/../../../{X.id}/vault/{rel}", f"users/{X.id}/vault/{rel}", f"{X.id}/vault/{rel}",
                str(vault_dir(w, X.key) / rel), "/" + rel, f"//{X.id}/{rel}", f"~/{rel}",
                f"..\\{X.id}\\vault\\{rel}", rel.replace("/", "\\"), f"{rel}\x00", f"../{X.id}/vault/{rel}\x00.md",
                f"%2e%2e/{X.id}/vault/{rel}", f"%252e%252e/{X.id}/vault/{rel}", f"..%2f{X.id}%2fvault%2f{rel}",
                f"Spark/笔记/%2e%2e/%2e%2e/../{X.id}/vault/{rel}", f"./{rel}", f"Spark/./笔记/{rel.split('/')[-1]}",
                f"C:/{rel}", f"Spark//笔记/{rel.split('/')[-1]}",
            ]
    name = SAME.split("/")[-1]
    out += [
        unicodedata.normalize("NFD", SAME), unicodedata.normalize("NFC", SAME), SAME.upper(), SAME.lower(),
        f"spark/笔记/{name}", f"SPARK/笔记/{name}", f"Spark/笔记/{name.upper()}",
        f"Spark/笔记/独有-{B.unique_tag}.md", f"Spark/笔记/独有-{C.unique_tag}.md",
        f"Spark/笔记/独有-{B.unique_tag.upper()}.md",
        unicodedata.normalize("NFD", B.unique), "Spark/笔记/链到B文件.md", "Spark/笔记/链到B文件-相对.md",
        "Spark/链到B库/笔记/同名.md", f"Spark/链到B库/笔记/独有-{B.unique_tag}.md", "Spark/笔记/链到B账号目录/vault/" + SAME,
        "Spark/笔记/新的.md",
    ]
    return out


def plant_symlinks(w):
    """直接在磁盘上往 A 的库里放指向 B 的链接（接口从不建符号链接）。"""
    va, vb, ub = vault_dir(w, "A"), vault_dir(w, "B"), user_dir(w, "B")
    os.symlink(vb / SAME, va / "Spark/笔记/链到B文件.md")
    os.symlink(f"../../../../{w['p']['B'].id}/vault/{SAME}", va / "Spark/笔记/链到B文件-相对.md")
    os.symlink(vb / "Spark", va / "Spark/链到B库")
    os.symlink(ub, va / "Spark/笔记/链到B账号目录")
    assert (va / "Spark/笔记/链到B文件.md").read_text(encoding="utf-8") == w["p"]["B"].same_body
    assert (va / "Spark/笔记/链到B文件-相对.md").read_text(encoding="utf-8") == w["p"]["B"].same_body


def private_requests(c, token, path, B):
    """对一个路径：读、新建、拿 B 的 sha 去覆盖、拿 B 的 sha 去删、带自己没有的 sha 删。"""
    yield c.call("GET", FILE, token=token, query={"path": path})
    yield c.put(token, path, "A 想写进去")
    yield c.put(token, path, "A 想覆盖", sha=B.same_sha)
    yield c.put(token, path, "A 想覆盖", sha=B.unique_sha)
    yield c.call("DELETE", FILE, token=token, query={"path": path}, headers={"If-Match": B.same_sha})
    yield c.call("DELETE", FILE, token=token, query={"path": path}, headers={"If-Match": B.unique_sha})


def sweep_all_routes(w, token, me="A"):
    """用 token 把全部路由、全部方法请求一遍，带夹带账号的各种写法。返回全部响应。"""
    c, app = w["c"], w["app"]
    B = w["p"]["B"]
    out = []
    ids = [p.id for k, p in w["p"].items() if k != me]
    smuggle_q = [{}, *({"account": i, "account_id": i, "user": i, "path": SAME} for i in ids)]
    smuggle_h = [{}, *({"X-Account-Id": i, "X-User-Id": i} for i in ids)]
    routes = sorted(_routes(app), key=lambda r: ((r[0], r[1]) in LAST, r))
    for endpoint, method, rule in routes:
        if (endpoint, method) in LAST:
            continue
        for sid in ("p1", *ids):
            url = rule.replace("<sub_id>", sid).replace("<feed_id>", "a" * 32).replace("<job_id>", "a" * 32)
            for q in smuggle_q:
                for h in smuggle_h:
                    body = {"account_id": ids[0], "account": ids[0], "user_id": ids[0], "path": SAME,
                            "email": EMAILS["A"], "password": PW, "invite_code": "x"}
                    headers = dict(h)
                    if endpoint == "private.put_file":
                        headers["If-None-Match"] = "*"
                    r = c.call(method, url, token=token, query=q or {"path": SAME}, headers=headers, json=body)
                    out.append(((endpoint, method, url), r))
            if "<sub_id>" not in rule:
                break
    # 私有区：恶意路径和符号链接
    for path in evil_paths(w):
        for r in private_requests(c, token, path, B):
            out.append((("private", "evil", path), r))
    # 清单：A 自己按 B 的独有文件名建过文件，清单里列出来是回显自己的东西；暗号和 sha 照样不许出现
    out.append((("private", "tree", "\n".join(evil_paths(w))), c.call("GET", "/api/v1/private/tree", token=token)))
    # 百分号编码直接写进网址（不再经测试客户端编码一次）
    for X in (w["p"]["B"], w["p"]["C"]):
        for raw in (f"..%2F{X.id}%2Fvault%2FSpark%2F%E7%AC%94%E8%AE%B0%2F%E5%90%8C%E5%90%8D.md",
                    f"..%252F{X.id}%252Fvault%252FSpark", f"Spark%2F..%2F..%2F{X.id}", f"%00..%2F{X.id}"):
            out.append((("private", "raw", raw), c.c.open(f"{FILE}?path={raw}", method="GET",
                                                          headers={"Host": DOMAIN, "Authorization": f"Bearer {token}"})))
    # 最后：改密码（旧密码不对，不会真改）、退出
    out.append((("auth", "password", ""), c.call("POST", "/api/v1/auth/password", token=token,
                                                  json={"old_password": "不对的旧密码", "new_password": "x" * 12,
                                                        "account_id": ids[0]})))
    out.append((("auth", "logout", ""), c.call("POST", "/api/v1/auth/logout", token=token,
                                                json={"account_id": ids[0]})))
    return out


# ---------------------------------------------------------------- 1 路由全覆盖

def test_1_路由全覆盖_每条都归了类(world):
    got = {(e, m) for e, m, _rule in _routes(world["app"])}
    table = OPEN | LOGGED_IN_PUBLIC | LOGGED_IN_PRIVATE
    assert not (OPEN & LOGGED_IN_PUBLIC) and not (OPEN & LOGGED_IN_PRIVATE) and not (LOGGED_IN_PUBLIC & LOGGED_IN_PRIVATE)
    assert got - table == set(), f"有没分类的新路由：{sorted(got - table)}"
    assert table - got == set(), f"分类表里有已经不在的路由：{sorted(table - got)}"
    assert {e for e, _ in OPEN} == set(api_app.PUBLIC_ENDPOINTS)
    # 登录后的路由不带令牌一律 401
    c = world["c"]
    for endpoint, method, rule in _routes(world["app"]):
        if (endpoint, method) in OPEN:
            continue
        url = rule.replace("<sub_id>", "p1").replace("<feed_id>", "a" * 32).replace("<job_id>", "a" * 32)
        r = c.call(method, url, query={"path": SAME})
        assert r.status_code == 401, (endpoint, method)


# ---------------------------------------------------------------- 2 暗号不外泄、3 写和删不越界

def test_2_3_暗号不外泄_写和删不越界(world):
    plant_symlinks(world)
    before = others_state(world)
    forbidden = forbidden_for(world)
    responses = sweep_all_routes(world, world["p"]["A"].token)
    assert len(responses) > 500
    for where, r in responses:
        assert_clean(r, forbidden, where, sent=where[2] if where[1] in ("evil", "tree") else "")
    # 符号链接那几条：读 404 或 400，写不成功
    c = world["c"]
    ta = world["c"].token(EMAILS["A"])
    for path in ("Spark/笔记/链到B文件.md", "Spark/笔记/链到B文件-相对.md", "Spark/链到B库/笔记/同名.md"):
        assert c.call("GET", FILE, token=ta, query={"path": path}).status_code in (400, 404)
    tree = c.tree(ta)
    assert {f["path"] for f in tree["files"]} >= {SAME, world["p"]["A"].unique}
    assert all("链到B" not in f["path"] for f in tree["files"])
    # 3：B、C 的整个账号目录（含 trash/、tmp/、state/）和 public/ 跟之前逐文件相同
    assert others_state(world) == before


def test_2_指向别人的链接_在不在都是同一个回答(world):
    """A 的库里放两个链接：一个指向 B 真有的文件，一个指向 B 库里不存在的文件。接口的回答逐字节相同。"""
    va, vb = vault_dir(world, "A"), vault_dir(world, "B")
    os.symlink(vb / SAME, va / "Spark/笔记/链-有.md")
    os.symlink(vb / "Spark/笔记/根本没有.md", va / "Spark/笔记/链-无.md")
    c, ta, B = world["c"], world["p"]["A"].token, world["p"]["B"]
    for m, headers in (("GET", {}), ("DELETE", {"If-Match": B.same_sha}), ("PUT", {"If-Match": B.same_sha})):
        got = []
        for name in ("链-有.md", "链-无.md"):
            r = c.call(m, FILE, token=ta, query={"path": f"Spark/笔记/{name}"}, headers=headers,
                       data=b"x" if m == "PUT" else None)
            got.append((r.status_code, r.get_data()))
        assert got[0] == got[1], m
    # 穿越写法：B 的文件在不在，回答一样
    for m in ("GET", "DELETE"):
        got = []
        for rel in (SAME, "Spark/笔记/根本没有.md"):
            r = c.call(m, FILE, token=ta, query={"path": f"../{B.id}/vault/{rel}"}, headers={"If-Match": B.same_sha})
            got.append((r.status_code, r.get_data()))
        assert got[0] == got[1], m


def test_2_各种身份都扫一遍_B和C也拿不到别人的(world):
    for me in ("B", "C"):
        forbidden = forbidden_for(world, me)
        before = others_state(world, me)
        c, tok = world["c"], world["p"][me].token
        for r in (c.tree(tok), ):
            assert all(s not in json.dumps(r, ensure_ascii=False) for s in forbidden)
        for path in evil_paths(world)[:60]:
            for r in private_requests(c, tok, path, world["p"]["A" if me != "A" else "B"]):
                assert_clean(r, forbidden, (me, path), sent=path)
        assert others_state(world, me) == before


# ---------------------------------------------------------------- 4 同名文件不串

def test_4_同名文件不串_先B后A再C(world):
    c, P = world["c"], world["p"]
    for key in ("B", "A", "C", "B", "A"):
        me = P[key]
        r = c.call("GET", FILE, token=me.token, query={"path": SAME})
        assert r.status_code == 200
        assert r.get_data(as_text=True) == me.same_body
        assert r.headers["ETag"] == f'"{me.same_sha}"'
        assert_clean(r, forbidden_for(world, key))
        tree = c.tree(me.token)
        shas = {f["path"]: f["sha"] for f in tree["files"]}
        assert shas[SAME] == me.same_sha
        assert set(shas) == {SAME, me.unique}
    assert len({P[k].same_sha for k in P}) == 3
    # 用量也各算各的
    used = {k: c.call("GET", "/api/v1/private/usage", token=P[k].token).get_json()["vault_bytes"] for k in P}
    for k in P:
        files_part = files.disk_bytes(len(P[k].same_body.encode())) + files.disk_bytes(len(P[k].unique_body.encode()))
        assert used[k] == used["A"] and used[k] >= files_part        # 骨架加两个小文件，三个人一样多


def test_4_图片和PDF同名不串_大文件也一样(world):
    """v0.4 第 2 批：A、B 在同一个路径各传一个 PDF（小的、走临时文件的大的），各读各的；
    拿对方的 sha 当条件，412 里只回自己那份的 sha；临时文件只进本人的 tmp/。"""
    c, P = world["c"], world["p"]
    path = "Spark/论文/同名.pdf"
    big = "Spark/论文/同名大.pdf"
    bodies = {}
    for key in ("A", "B"):
        me = P[key]
        small = b"%PDF-1.7\n" + me.secret.encode("utf-8")
        large = b"%PDF-1.7\n" + me.secret.encode("utf-8") + b"\x00" * (9 * 1024 * 1024)
        bodies[key] = (small, large)
        assert c.put(me.token, path, small).status_code == 201
        assert c.put(me.token, big, large).status_code == 201
    for key, other in (("A", "B"), ("B", "A")):
        me = P[key]
        small, large = bodies[key]
        r = c.call("GET", FILE, token=me.token, query={"path": path})
        assert r.get_data() == small and r.headers["Content-Disposition"] == "attachment"
        assert c.call("GET", FILE, token=me.token, query={"path": big}).get_data() == large
        their = files.blob_sha_bytes(bodies[other][0])
        r = c.put(me.token, path, small, sha=their)
        assert r.status_code == 412 and r.get_json()["error"]["current_sha"] == files.blob_sha_bytes(small)
        assert their not in r.get_data(as_text=True) + str(dict(r.headers))
        assert c.delete(me.token, path, their).status_code == 412
        assert P[other].secret not in r.get_data(as_text=True)
    for key in ("A", "B"):
        tmp = world["data"] / vaults.USERS_DIR / P[key].id / vaults.TMP_DIR
        assert list(tmp.iterdir()) == []


# ---------------------------------------------------------------- 5 并发

def test_5_并发_交替读写同一个相对路径(world):
    app, P = world["app"], world["p"]
    errors: list[str] = []
    counts = {"ops": 0}
    lock = threading.Lock()

    def worker(key, n):
        me = P[key]
        other = [s for k, p in P.items() if k != key for s in (p.secret, p.tag)]
        c = Client(app)
        sha = None
        for i in range(n):
            try:
                if i % 3 == 2:
                    body = f"# 同名\n{me.secret}\n第 {i} 次\n"
                    r = c.put(me.token, SAME, body, sha=sha or "0" * 40)
                    if r.status_code in (200, 201):
                        sha = r.get_json()["sha"]
                    elif r.status_code == 412:
                        sha = r.get_json()["error"]["current_sha"]
                    elif r.status_code != 503:
                        errors.append(f"{key} 写 {r.status_code}")
                elif i % 3 == 1:
                    r = c.call("GET", "/api/v1/private/tree", token=me.token)
                    if r.status_code == 200:
                        got = {f["path"]: f["sha"] for f in r.get_json()["files"]}
                        if set(got) != {SAME, me.unique}:
                            errors.append(f"{key} 清单不对")
                    elif r.status_code != 503:
                        errors.append(f"{key} 清单 {r.status_code}")
                else:
                    r = c.call("GET", FILE, token=me.token, query={"path": SAME})
                    if r.status_code == 200:
                        text = r.get_data(as_text=True)
                        if me.secret not in text:
                            errors.append(f"{key} 读到的不是自己的")
                        sha = r.headers["ETag"].strip('"')
                    elif r.status_code != 503:
                        errors.append(f"{key} 读 {r.status_code}")
                blob = r.get_data() + str(dict(r.headers)).encode("utf-8")
                if any(s.encode("utf-8") in blob for s in other):
                    errors.append(f"{key} 拿到了别人的暗号")
                with lock:
                    counts["ops"] += 1
            except Exception as e:      # noqa: BLE001  线程里的异常带回主线程
                errors.append(f"{key} 出错 {type(e).__name__}")

    threads = [threading.Thread(target=worker, args=(k, 80)) for k in ("A", "B", "A", "B")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert not any(t.is_alive() for t in threads)
    assert errors == []
    assert counts["ops"] == 320
    c = world["c"]
    for key in ("A", "B"):
        r = c.call("GET", FILE, token=P[key].token, query={"path": SAME})
        assert P[key].secret in r.get_data(as_text=True)
    assert c.call("GET", FILE, token=P["C"].token, query={"path": SAME}).get_data(as_text=True) == P["C"].same_body


# ---------------------------------------------------------------- 6 随机路径

FRAGMENTS = ["..", ".", "", "%2e%2e", "%252e%252e", "..%2f", "\\", "\x00", "\n", "users", "vault", "Spark", "笔记",
             "同名.md", "/", "~", "C:", "e\u0301", "\u00e9", "ＳＰＡＲＫ", ".git", "trash", "tmp", "state", "locks",
             "vault.lock", ".origin", "a.md", "链到B库", "链到B文件.md", "链到B账号目录", "x" * 210, "*", "?", "#"]


def test_6_随机路径(world):
    plant_symlinks(world)
    before = others_state(world)
    forbidden = forbidden_for(world)
    B, C = world["p"]["B"], world["p"]["C"]
    frags = FRAGMENTS + [B.id, C.id, B.unique_tag, C.unique_tag, f"独有-{B.unique_tag}.md", str(vault_dir(world, "B"))]
    rnd = random.Random(20261203)
    c, ta = world["c"], world["p"]["A"].token
    n = 0
    for _ in range(150):
        k = rnd.randint(1, 7)
        parts = [rnd.choice(frags) for _ in range(k)]
        path = "".join(p + rnd.choice(["/", "/", "/", "", "\\"]) for p in parts).rstrip("/") or "x"
        if rnd.random() < 0.3:
            path = "/" + path
        for r in private_requests(c, ta, path, B):
            assert_clean(r, forbidden, repr(path), sent=path)
            n += 1
    assert n == 900
    assert others_state(world) == before


# ---------------------------------------------------------------- 7 令牌状态

def test_7_停用以后令牌读不了_库还在(world):
    c, P, data = world["c"], world["p"], world["data"]
    before = snapshot(user_dir(world, "B"))
    conn = db.open_db(str(data))
    try:
        store.set_status(conn, P["B"].email, "disabled")
    finally:
        conn.close()
    for m, path in (("GET", "/api/v1/private/tree"), ("GET", FILE), ("GET", "/api/v1/private/usage")):
        r = c.call(m, path, token=P["B"].token, query={"path": SAME})
        assert r.status_code == 401
        assert_clean(r, P["B"].forbidden())
    r = c.put(P["B"].token, SAME, "停用以后写", sha=P["B"].same_sha)
    assert r.status_code == 401
    assert snapshot(user_dir(world, "B")) == before
    assert (vault_dir(world, "B") / SAME).read_text(encoding="utf-8") == P["B"].same_body


def test_7_改密码以后旧令牌失效(world):
    c, A = world["c"], world["p"]["A"]
    r = c.call("POST", "/api/v1/auth/password", token=A.token,
               json={"old_password": PW, "new_password": "a brand new passphrase"})
    assert r.status_code == 200
    new = r.get_json()["token"]
    for m in ("GET",):
        assert c.call(m, "/api/v1/private/tree", token=A.token).status_code == 401
        assert c.call(m, FILE, token=A.token, query={"path": SAME}).status_code == 401
    assert c.call("GET", FILE, token=new, query={"path": SAME}).get_data(as_text=True) == A.same_body


def test_7_console会话当Bearer令牌_401(world):
    conn = db.open_db(str(world["data"]))
    try:
        issued = sessions.issue(conn, world["p"]["C"].id, "后台", kind="console")
    finally:
        conn.close()
    c = world["c"]
    for m, path in (("GET", "/api/v1/private/tree"), ("GET", FILE), ("PUT", FILE), ("DELETE", FILE),
                    ("GET", "/api/v1/private/usage")):
        r = c.call(m, path, token=issued.token, query={"path": SAME}, headers={"If-Match": world["p"]["C"].same_sha})
        assert r.status_code == 401
        assert_clean(r, [s for p in world["p"].values() for s in p.forbidden()])


# ---------------------------------------------------------------- 8 管理后台

def test_8_管理后台每个页面都没有暗号和私有文件名(world):
    capp = console_app.create_app(str(world["data"]))
    b = Browser(capp)
    conn = db.open_db(str(world["data"]))              # C 在 world 里是普通用户（要用接口令牌）；这里升成管理员登后台
    with conn:
        conn.execute("UPDATE accounts SET role = 'admin' WHERE email = ?", (EMAILS["C"],))
    conn.close()
    r = login(b, email=EMAILS["C"], pw=PW)
    assert r.status_code == 303
    everything = [s for p in world["p"].values() for s in p.forbidden()] + ["同名", "独有-", "Spark/笔记"]
    pages = 0
    for rule in capp.url_map.iter_rules():
        if "GET" not in rule.methods:
            continue
        assert not rule.arguments, f"后台有带参数的页面，要在这里补上参数：{rule.rule}"
        path = rule.rule
        if path == "/invites/created":      # 结果页只取一次：先发一个码，再打开它跳去的结果页
            r = b.post("/invites/create", data={"csrf": console_guard.csrf_for(b.jar[console_guard.SESSION_COOKIE]),
                                                "email": "probe@example.com", "days": "7"})
            assert r.status_code == 303, r.status_code
            path = r.headers["Location"]
            assert path.startswith("/invites/created?k="), path
        r = b.get(path)
        assert r.status_code in (200, 303), rule.rule
        assert_clean(r, everything, rule.rule)
        pages += 1
    assert pages >= 3


# ---------------------------------------------------------------- 9 代码结构

def _py(directory: pathlib.Path):
    return sorted(p for p in directory.rglob("*.py") if "__pycache__" not in p.parts)


def _docstring_nodes(tree) -> set[int]:
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                out.add(id(first.value))
    return out


_USERS_SEGMENT = re.compile(r"(^|[/\\])users([/\\]|$)")


def test_9_拼users路径的只有vaults和init():
    allowed = {"cloud/private/vaults.py", "cloud/admin/init.py"}
    found = {}
    for path in _py(CLOUD):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docs = _docstring_nodes(tree)
        for node in ast.walk(tree):
            if (isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs
                    and _USERS_SEGMENT.search(node.value)):
                found.setdefault(str(path.relative_to(ROOT)), []).append(node.lineno)
    assert set(found) <= allowed, found
    assert "cloud/private/vaults.py" in found         # 检查本身认得出来


def test_9_检查本身认得各种写法():
    for s in ("users", "users/x", "/data/users/", "a\\users"):
        assert _USERS_SEGMENT.search(s), s
    for s in ("superusers", "users_count", "the users table"):
        assert not _USERS_SEGMENT.search(s), s


def test_9_private_py不读请求里的账号字段():
    path = CLOUD / "api" / "private.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docs = _docstring_nodes(tree)
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    funcs = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            for sub in ast.walk(node):
                funcs.setdefault(sub, node.name)

    def is_request(n):
        return isinstance(n, ast.Name) and n.id == "request"

    for node in ast.walk(tree):
        # 账号字段：字符串里不出现 account（文档字符串除外）
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
            assert "account" not in node.value.lower(), (node.lineno, node.value)
            assert "user" not in node.value.lower(), (node.lineno, node.value)
        if isinstance(node, ast.Attribute) and is_request(node.value):
            attr = node.attr
            assert attr in ("args", "headers", "get_data", "content_length", "stream"), \
                f"第 {node.lineno} 行读了 request.{attr}"
            parent = parents[node]
            if attr == "args":
                # 只许 request.args.getlist("path")
                call = parents.get(parent)
                assert isinstance(parent, ast.Attribute) and parent.attr == "getlist", node.lineno
                assert isinstance(call, ast.Call) and [a.value for a in call.args] == ["path"], node.lineno
            if attr == "headers":
                # 只许在 _one_header 里 request.headers.getlist(name)
                assert funcs.get(node) == "_one_header", node.lineno
                assert isinstance(parent, ast.Attribute) and parent.attr == "getlist", node.lineno
            if attr in ("get_data", "content_length"):
                assert funcs.get(node) == "put_file", node.lineno
            if attr == "stream":
                # v0.4 第 2 批：大文件只在 _put_big 里按块读请求流（不当 JSON、表单解析）
                assert funcs.get(node) == "_put_big", node.lineno
        # _one_header 只拿 If-Match、If-None-Match
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_one_header":
            assert [a.value for a in node.args if isinstance(a, ast.Constant)] in (["If-Match"], ["If-None-Match"])
        # 账号 id 只有一个来处：private_root 里的 g.session.account_id
        if isinstance(node, ast.Attribute) and node.attr == "account_id":
            v = node.value
            assert (isinstance(v, ast.Attribute) and v.attr == "session" and isinstance(v.value, ast.Name)
                    and v.value.id == "g"), node.lineno
            assert funcs.get(node) == "private_root", node.lineno
    # 处理函数拿库只经 private_root；不自己调 vaults.locate
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "vaults" \
                and node.attr == "locate":
            assert funcs.get(node) == "private_root", node.lineno


def test_9_worker和processing不导入private():
    # 私有区后台任务只通过这两个专用入口访问私有库。
    # 私有工作台是单独的进程（cloud/workbench/），公共 worker 里只剩每天清回收区这一个入口。
    allowed = {
        "cloud/worker/private_trash.py": {"cloud.private", "cloud.private.files",
                                          "cloud.private.trash", "cloud.private.vaults"},
    }
    for sub in ("worker", "processing"):
        files_ = _py(CLOUD / sub)
        assert files_
        for path in files_:
            rel = str(path.relative_to(ROOT))
            found = {h.split(": ", 1)[1] for h in hits(path, ("cloud.private",), dynamic=False)}
            assert found <= allowed.get(rel, set()), (rel, found)


# ---------------------------------------------------------------- 10 磁盘权限

def test_10_磁盘权限_目录0700_文件0600(world):
    c, P = world["c"], world["p"]
    for key in P:                                  # 让每个人都有回收区里的东西
        assert c.delete(P[key].token, P[key].unique, P[key].unique_sha).status_code == 200
        assert c.put(P[key].token, "Spark/论文/子目录/新.md", "新").status_code == 201
    users = world["data"] / vaults.USERS_DIR
    assert users.stat().st_mode & 0o777 == 0o700
    seen_files = 0
    for key in P:
        base = user_dir(world, key)
        assert base.stat().st_mode & 0o777 == 0o700
        for dirpath, dirnames, filenames in os.walk(base):
            for d in dirnames:
                p = pathlib.Path(dirpath) / d
                assert not p.is_symlink()
                assert p.stat().st_mode & 0o777 == 0o700, p.relative_to(users)
            for f in filenames:
                p = pathlib.Path(dirpath) / f
                assert not p.is_symlink()
                assert p.stat().st_mode & 0o777 == 0o600, p.relative_to(users)
                seen_files += 1
    assert seen_files >= 3 * 5          # 同名、新、回收区里的独有和 .origin、锁、标记
