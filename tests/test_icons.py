"""来源图标（set_icon、clear_icon、候选、覆盖表）。验收 A9。"""
import base64
import hashlib
import io
import json
import os
import re
import shutil

import pytest

from core import agent_ops, remote_tasks, source_icons, tag_organize
from core.agent_ops import icon_palette, icons
from core.api_v1 import app as api_app
from core.services import covers, sources

HOST = {"Host": "127.0.0.1:8760"}
V = {api_app.CLIENT_VERSION_HEADER: str(api_app.MIN_CLIENT_VERSION)}
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _show(sp, folder, kind="podcast"):
    d = sp / "播客" / folder
    (d / "notes").mkdir(parents=True)
    (d / ".manifest.json").write_text(json.dumps({"content_type": "series", "entries": {
        "e1": {"rank": 1, "ok": True, "entry": {"id": "e1", "title": "一", "publish_date": "20260110"},
               "note_relative_path": "notes/20260110 一.md"}}}, ensure_ascii=False), encoding="utf-8")
    (d / "notes" / "20260110 一.md").write_text("# 一\n", encoding="utf-8")


@pytest.fixture(autouse=True)
def _own_jobs(monkeypatch):
    from core import organize_remote
    monkeypatch.setattr(organize_remote, "_JOBS", {})


@pytest.fixture
def lib(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARK_VAULT", str(tmp_path / "v"))
    monkeypatch.setenv("SPARK_SETTINGS", str(tmp_path / "s" / "settings.json"))
    monkeypatch.setenv("SPARK_HOME", str(tmp_path / "home"))
    sp = tmp_path / "v" / "Spark"
    _show(sp, "Lex Fridman")
    _show(sp, "硅谷101")
    m = sp / "会议" / "某峰会 2026"
    m.mkdir(parents=True)
    (m / "notes").mkdir()
    (m / "notes" / "20260101 开场.md").write_text("# 开场\n", encoding="utf-8")
    (m / ".manifest.json").write_text(json.dumps({"content_type": "summit", "entries": {
        "s1": {"rank": 1, "ok": True, "entry": {"id": "s1", "title": "开场", "publish_date": "20260101"},
               "note_relative_path": "notes/20260101 开场.md"}}}, ensure_ascii=False), encoding="utf-8")
    return tmp_path


def _summit_rel():
    rows = sources.list_sources()
    return next(r["rel"] for r in rows if r["kind"] == "summit")


def _png_size(b):
    from PIL import Image
    return Image.open(io.BytesIO(b)).size


def _run(plan, now=100.0):
    plan = tag_organize.validate_plan(plan)
    return tag_organize.apply_instruction(plan, [], now=now)


# ---------------------------------------------------------------- 候选

def test_候选三张_同一rel两次字节相同(lib):
    a, b = icons.candidates("播客/Lex Fridman"), icons.candidates("播客/Lex Fridman")
    assert [c["id"] for c in a] == ["c1", "c2", "c3"]
    assert [c["png"] for c in a] == [c["png"] for c in b] and [c["svg"] for c in a] == [c["svg"] for c in b]
    assert len({c["png"] for c in a}) == 3


def test_三个候选外观不同_同一来源色相一致(lib):
    from PIL import Image
    cs = icons.candidates("会议/All-In Davos 2026", "All-In Davos 2026")
    ims = [Image.open(io.BytesIO(c["png"])).convert("RGBA") for c in cs]
    assert len({im.tobytes() for im in ims}) == 3
    # 角落是透明的（圆角方块），中间不透明
    assert all(im.getpixel((0, 0))[3] == 0 and im.getpixel((128, 128))[3] == 255 for im in ims)


def test_色板和Swift的badgePalette一致():
    text = open(os.path.join(ROOT, "apps/macos/Sources/Spark/Theme.swift"), encoding="utf-8").read()
    block = text[text.index("static let badgePalette"):]
    block = block[block.index("= ["):block.index("\n    ]")]
    lights = [tuple(int(x) for x in m) for m in re.findall(r"light: srgb\((\d+), (\d+), (\d+)\)", block)]
    assert tuple(lights) == icon_palette.LIGHT and len(lights) == 8


def test_区分词_徽记_按名字挑(lib):
    from core.agent_ops import icon_emblems as e
    assert e.label_words("2026 OCP Global Summit") == ["OCP", "Global"]
    assert e.label_words("All-In Summit 2026") == ["All-In", "Summit"]
    assert e.label_words("Dreamforce 2026 Main Stage") == ["Dreamforce"]
    assert e.label_words("红杉 - Own Your Intelligence") == ["红杉", "Own", "Intelligence"]
    assert e.label_words("Oracle Health and Life Sciences Summit 2026") == ["Oracle", "Health", "Life Sciences"]
    assert e.year_of("All-In Summit 2026") == "2026" and e.year_of("Lex Fridman") == ""
    assert e.family("All-In Davos 2026") == e.family("All-In Liquidity Summit 2026") == "all-in"
    assert e.family("AI Ascent 2026") == "ascent" and e.family("Mistral - AI Now Summit 2026") == "mistral"
    assert e.pick_emblem("All-In Davos 2026") == "peaks" and e.pick_emblem("All-In Liquidity Summit 2026") == "drop"
    assert e.pick_emblem("2026 OCP Global Summit") == "globe" and e.pick_emblem("Agentic AI Summit 2026") == "nodes"
    svg = icons.candidates("播客/Lex Fridman")[0]["svg"]
    assert ">Lex<" in svg and ">Fridman<" in svg    # 保持原来的大小写，不全大写
    assert "<text" in icons.candidates("播客/硅谷101")[0]["svg"]    # 汉字名也放字


def test_候选尺寸256_小于256KB(lib):
    for c in icons.candidates("播客/Lex Fridman") + icons.candidates("播客/硅谷101"):
        assert _png_size(c["png"]) == (256, 256) and len(c["png"]) < 256 * 1024


def test_候选接口_POST和手机GET结构一样(lib):
    from tests.test_reader import _client
    r = _client().post("/read/api/icons/candidates", json={"rel": "播客/Lex Fridman"})
    body = r.get_json()
    assert r.status_code == 200 and [x["id"] for x in body["items"]] == ["c1", "c2", "c3"]
    assert body["items"][0]["png"].startswith("data:image/png;base64,") and body["items"][0]["svg"].startswith("<svg")
    v1 = api_app.create_app(api_app.LOCAL).test_client()
    g = v1.get("/agent/icons/candidates", query_string={"rel": "播客/Lex Fridman"}, headers={**HOST, **V})
    assert g.status_code == 200 and g.get_json() == body


def test_候选接口_rel不在来源列表_400(lib):
    from tests.test_reader import _client
    assert _client().post("/read/api/icons/candidates", json={"rel": "播客/没有"}).status_code == 400
    assert _client().post("/read/api/icons/candidates", json={}).status_code == 400
    v1 = api_app.create_app(api_app.LOCAL).test_client()
    assert v1.get("/agent/icons/candidates", query_string={"rel": "播客/没有"}, headers={**HOST, **V}).status_code == 400


@pytest.fixture
def no_pillow(monkeypatch):
    def boom():
        raise icons.IconError(icons.NO_PILLOW, 503)
    monkeypatch.setattr(icons, "_pil", boom)


def test_没装Pillow_候选503_set_icon拒绝_别的功能照常(lib, no_pillow):
    from tests.test_reader import _client
    r = _client().post("/read/api/icons/candidates", json={"rel": "播客/Lex Fridman"})
    assert r.status_code == 503 and "没装 Pillow" in r.get_json()["error"]
    v1 = api_app.create_app(api_app.LOCAL).test_client()
    g = v1.get("/agent/icons/candidates", query_string={"rel": "播客/Lex Fridman"}, headers={**HOST, **V})
    assert g.status_code == 503 and "没装 Pillow" in g.get_json()["error"]["message"]
    with pytest.raises(tag_organize.OrganizeError, match="没装 Pillow"):
        tag_organize.validate_plan({"action": "set_icon", "rel": "播客/Lex Fridman", "candidate": "c1"})
    assert tag_organize.validate_plan({"action": "clear_icon", "rel": "播客/Lex Fridman"})["action"] == "clear_icon"
    assert sources.list_sources()


# ---------------------------------------------------------------- 操作

def test_已登记_分组(lib):
    assert agent_ops.get("set_icon").group == "icons" and agent_ops.get("clear_icon").group == "icons"


def test_set_icon_会议_封面可取_icon_v出现(lib):
    rel = _summit_rel()
    row = next(r for r in sources.list_sources() if r["rel"] == rel)
    assert row["cover"] is False and "icon_v" not in row
    got = _run({"action": "set_icon", "rel": rel, "candidate": "c2"})
    assert got["changed"] == [rel] and got["icon_v"] > 0
    row = next(r for r in sources.list_sources() if r["rel"] == rel)
    assert row["cover"] is True and row["icon_v"] == got["icon_v"]
    v1 = api_app.create_app(api_app.LOCAL).test_client()
    want = icons.candidates(rel)[1]["png"]
    for q in ({"rel": rel}, {"rel": rel, "v": "1"}, {"rel": rel, "v": str(row["icon_v"])}):
        r = v1.get("/sources/cover", query_string=q, headers={**HOST, **V})
        assert r.status_code == 200 and r.mimetype == "image/png" and r.data == want


def test_set_icon_覆盖抓来的封面_clear后恢复(lib, tmp_path):
    rel = "播客/Lex Fridman"
    home = str(tmp_path / "home")
    os.makedirs(os.path.join(home, "cache", "covers"), exist_ok=True)
    fetched = covers.cache_dir(home) + "/x.jpg"
    open(fetched, "wb").write(b"jpg")
    covers._save_index_unlocked({"version": 1, "items": {rel: {"file": "x.jpg", "content_type": "image/jpeg",
                                                               "fetched_at": 1}}}, home)
    assert covers.get_cover(rel, spark_home=home)[1] == "image/jpeg"
    _run({"action": "set_icon", "rel": rel, "candidate": "c1"})
    assert covers.get_cover(rel)[1] == "image/png"
    assert covers.get_cover(rel, spark_home=home)[1] == "image/jpeg"      # 抓来的缓存没动
    _run({"action": "clear_icon", "rel": rel})
    assert covers.get_cover(rel, spark_home=home)[1] == "image/jpeg"


def test_rel不在来源列表_拒绝(lib):
    for a in ({"action": "set_icon", "rel": "播客/没有", "candidate": "c1"}, {"action": "clear_icon", "rel": "x"},
              {"action": "set_icon", "rel": "播客/Lex Fridman", "candidate": "c9"},
              {"action": "set_icon", "rel": "播客/Lex Fridman", "candidate": "c1", "extra": 1}):
        with pytest.raises(tag_organize.OrganizeError):
            tag_organize.validate_plan(a)


def test_撤销set_icon_恢复旧条目_没有旧条目就无覆盖(lib):
    rel = "播客/Lex Fridman"
    r1 = _run({"action": "set_icon", "rel": rel, "candidate": "c1"}, 100.0)
    r2 = _run({"action": "set_icon", "rel": rel, "candidate": "c3"}, 101.0)
    assert source_icons.get(rel)["candidate"] == "c3"
    tag_organize.undo_op(r2["op"])
    assert source_icons.get(rel)["candidate"] == "c1"
    tag_organize.undo_op(r1["op"])
    assert source_icons.get(rel) is None
    assert next(r for r in sources.list_sources() if r["rel"] == rel)["cover"] is False


def test_每次改动icon_v都变_撤销也变(lib):
    rel = "播客/Lex Fridman"
    seen = []
    r = _run({"action": "set_icon", "rel": rel, "candidate": "c1"}, 100.0)
    seen.append(source_icons.versions()[rel])
    r2 = _run({"action": "set_icon", "rel": rel, "candidate": "c1"}, 100.0)     # 同一秒、同一张
    seen.append(source_icons.versions()[rel])
    tag_organize.undo_op(r2["op"], now=100.0)
    seen.append(source_icons.versions()[rel])
    assert len(set(seen)) == 3 and seen == sorted(seen)


def test_clear_icon_文件进removed_撤销挪回(lib):
    rel = "播客/Lex Fridman"
    _run({"action": "set_icon", "rel": rel, "candidate": "c1"})
    entry = source_icons.get(rel)
    got = _run({"action": "clear_icon", "rel": rel})
    d = source_icons.icons_dir()
    assert got["changed"] == [rel] and source_icons.get(rel) is None
    assert not os.path.exists(os.path.join(d, entry["file"]))
    assert len(os.listdir(os.path.join(d, ".removed"))) == 2
    tag_organize.undo_op(got["op"])
    assert source_icons.get(rel)["file"] == entry["file"] and os.path.isfile(os.path.join(d, entry["file"]))
    assert os.listdir(os.path.join(d, ".removed")) == []


def test_clear_icon_没有自选图标_不动(lib):
    got = _run({"action": "clear_icon", "rel": "播客/Lex Fridman"})
    assert got["changed"] == [] and "没有自选图标" in got["warning"]


def test_removed超过50个_最旧的进废纸篓不直接删(lib, monkeypatch):
    trashed = []
    monkeypatch.setattr(remote_tasks, "_to_trash", lambda p, kind="remove": trashed.append(os.path.basename(p)) or p)
    rd = os.path.join(source_icons.icons_dir(), ".removed")
    os.makedirs(rd)
    for i in range(51):
        p = os.path.join(rd, f"{i:03d}.png")
        open(p, "wb").write(b"x")
        os.utime(p, (1000 + i, 1000 + i))
    source_icons._trim_removed(rd)
    assert trashed == ["000.png"]


def test_覆盖表在设置目录_清缓存不影响(lib, tmp_path):
    rel = "播客/Lex Fridman"
    _run({"action": "set_icon", "rel": rel, "candidate": "c1"})
    from core import tag_chats
    assert source_icons.icons_dir() == os.path.join(tag_chats.settings_dir(), "source-icons")
    cache = tmp_path / "home" / "cache" / "covers"
    os.makedirs(cache, exist_ok=True)
    shutil.rmtree(cache)
    assert covers.get_cover(rel) is not None and rel in covers.cover_rels()
    assert source_icons.icons_dir(str(tmp_path / "other")) == os.path.join(str(tmp_path / "other"), "source-icons")


def test_覆盖表坏了_挪边_当空(lib):
    rel = "播客/Lex Fridman"
    _run({"action": "set_icon", "rel": rel, "candidate": "c1"})
    open(os.path.join(source_icons.icons_dir(), "index.json"), "w").write("{坏")
    assert source_icons.load() == {} and covers.get_cover(rel) is None
    assert any(n.startswith("index.json.bad-") for n in os.listdir(source_icons.icons_dir()))
    assert next(r for r in sources.list_sources() if r["rel"] == rel)["cover"] is False


def test_改名不影响候选_字母取文件夹名(lib):
    before = [c["png"] for c in icons.candidates("播客/Lex Fridman")]
    assert before == [c["png"] for c in icons.candidates("播客/Lex Fridman", "Lex Fridman")]


def test_手机agent_op走通_撤销走agent表(lib):
    from core import organize_remote
    v1 = api_app.create_app(api_app.LOCAL).test_client()
    h = {**HOST, **V, "Idempotency-Key": "k1"}
    r = v1.post("/tasks", json={"kind": "agent_op", "params": {"op_id": "ab" * 6, "plan": {
        "action": "set_icon", "rel": "播客/Lex Fridman", "candidate": "c1"}}}, headers=h)
    assert r.status_code == 202 and r.get_json()["result"]["status"] == "applied"
    assert source_icons.get("播客/Lex Fridman")
    assert organize_remote.run_undo("ab" * 6)["status"] == "undone"
    assert source_icons.get("播客/Lex Fridman") is None


def test_不联网():
    src = open(os.path.join(ROOT, "core/agent_ops/icons.py"), encoding="utf-8").read() + \
        open(os.path.join(ROOT, "core/source_icons.py"), encoding="utf-8").read()
    assert not re.search(r"urllib|requests|socket|http\.client|subprocess", src)



def test_撤销图标_之后又换过_跳过说明(lib):
    rel = "播客/Lex Fridman"
    r1 = _run({"action": "set_icon", "rel": rel, "candidate": "c1"}, 100.0)
    _run({"action": "set_icon", "rel": rel, "candidate": "c3"}, 101.0)
    out = tag_organize.undo_op(r1["op"])
    assert out["restored"] == [] and "又换过" in out["skipped"][0]["reason"]
    assert source_icons.get(rel)["candidate"] == "c3"


def test_撤销clear_icon_之后又设了新图标_跳过说明(lib):
    rel = "播客/Lex Fridman"
    _run({"action": "set_icon", "rel": rel, "candidate": "c1"}, 100.0)
    got = _run({"action": "clear_icon", "rel": rel}, 101.0)
    _run({"action": "set_icon", "rel": rel, "candidate": "c2"}, 102.0)
    out = tag_organize.undo_op(got["op"])
    assert out["restored"] == [] and "又设了图标" in out["skipped"][0]["reason"]
    assert source_icons.get(rel)["candidate"] == "c2"


def test_一批会议_徽记加区分词各不相同_同主办方同色相():
    from core.agent_ops import icon_emblems as e
    names = ["YC Startup School 2026", "2026 OCP Global Summit", "2026 Frontier and Pioneer Symposium",
             "All-In Summit 2026", "All-In Davos 2026", "2026 OCP APAC Summit - Future Technologies Symposium",
             "红杉 - Own Your Intelligence", "Oracle Health and Life Sciences Summit 2026",
             "Mistral - AI Now Summit 2026", "Dreamforce 2026 Main Stage", "All-In Liquidity Summit 2026",
             "AI Now Summit 2026 \u2014 Vision Track", "AI Infra Summit 2026", "AI Ascent 2026",
             "Agentic AI Summit 2026"]
    keys = [(e.pick_emblem(n), tuple(e.label_words(n))) for n in names]
    assert len(set(keys)) == len(names), keys
    assert len({e.pick_emblem(n) for n in names}) >= 12
    assert e._hue(e.family("All-In Davos 2026")) == e._hue(e.family("All-In Summit 2026"))
    assert e._hue(e.family("All-In Davos 2026")) != e._hue(e.family("2026 OCP Global Summit"))
