"""整理规则：在「和智能体一起整理」里说一句就存下、以后自动生效的规则（core/tag_organize 的 fold、delete_rule 指令）。

现在只有一种：折叠。匹配的文章在列表里收成一组（只改显示，文章文件一个字不动），组名是规则的 name。
新进来的文章不用另外处理：列表每次按规则现算（annotate），匹配了就在那一组里。

存在笔记库的 Spark/.organize-rules.json（点开头，Obsidian 里看不到；跟 Spark/.tags.json 放一起，同步时一起带到手机，
手机以后按同样的条件在列表里折叠）：

    {"version": 1,
     "rules": [{"id": 12 位十六进制, "kind": "fold", "name": "a16z 投资短讯",
                "where": {条件}, "created_at": 秒}]}

条件只用列表每一行都带着的字段：types、domains、source_contains、folder、title_contains
（不用标签、日期：手机、Mac 的列表行上不一定有，以后两端按同样的写法判断）。写法和判断同 core/tag_organize（_where、_match）。
一篇命中几条规则时归第一条（按存下的先后）。坏文件读的时候当空的，写的时候先挪开再写（core/tag_chats.update_store），不删。
"""

from __future__ import annotations

import os
import re
import time
import urllib.parse
import uuid
from typing import Optional

from core import tag_chats, vault

NAME = ".organize-rules.json"
KINDS = ("fold",)
RULE_WHERE_KEYS = ("types", "domains", "source_contains", "folder", "title_contains", "paid")
MAX_RULES = 100
NAME_MAX = 40
RULE_ID_RE = re.compile(r"[0-9a-f]{12}")

# 笔记库第一层文件夹 → 类型（同 core/tag_organize.TYPES；core/layout 的分层）
_TOP_TYPES = {"剪藏": "clip", "论文": "paper", "信息": "track", "信息跟进": "track", "播客": "episode", "会议": "talk"}


class RulesError(ValueError):
    pass


def rules_path(root: str = "") -> str:
    return os.path.join(root or vault.vault_root(), vault.SPARK_DIRNAME, NAME)


def _valid(rule) -> bool:
    """条目合格：id、kind、组名对，条件按 core/tag_organize._where 的规矩校验得过（手改坏了、同步来的坏值读时跳过，
    不能让列表、规则栏、整理对话报错），而且只用列表行上有的字段。"""
    if not (isinstance(rule, dict) and isinstance(rule.get("id"), str) and RULE_ID_RE.fullmatch(rule["id"]) is not None
            and rule.get("kind") in KINDS and isinstance(rule.get("name"), str) and rule["name"].strip() != ""
            and isinstance(rule.get("where"), dict) and rule["where"] != {}
            and all(k in RULE_WHERE_KEYS for k in rule["where"])):
        return False
    from core import tag_organize
    try:
        tag_organize._where(rule["where"], "fold")
    except (tag_organize.OrganizeError, TypeError, ValueError, AttributeError):
        return False
    return True


def load(root: str = "") -> list[dict]:
    """存下的规则（按先后）。没有文件、坏文件、版本更高：空列表。条目不合格的跳过。"""
    try:
        data, state = tag_chats.read_store(rules_path(root))
    except OSError:
        return []
    if state or not data or not isinstance(data.get("rules"), list):
        return []
    return [r for r in data["rules"] if _valid(r)]


def _raw_rules(root: str) -> list[dict]:
    """文件里的全部条目（不管合不合格）：删的时候按 id 找，坏条目也能删掉。"""
    try:
        data, state = tag_chats.read_store(rules_path(root))
    except OSError:
        return []
    if state or not data or not isinstance(data.get("rules"), list):
        return []
    return [r for r in data["rules"] if isinstance(r, dict)]


def check_name(name) -> str:
    n = re.sub(r"\s+", " ", name).strip() if isinstance(name, str) else ""
    if not n:
        raise RulesError("折叠要给一个组名（name）")
    if len(n) > NAME_MAX:
        raise RulesError(f"组名最多 {NAME_MAX} 字")
    return n


def check_where(where: dict) -> dict:
    """已经过 core/tag_organize._where 规范化的条件：只许列表行上就有的那几种，不能是空的。"""
    bad = [k for k in where if k not in RULE_WHERE_KEYS]
    if bad:
        raise RulesError(f"折叠规则的条件只能用 {'、'.join(RULE_WHERE_KEYS)}，不能用 {'、'.join(bad)}")
    if not where:
        raise RulesError("折叠规则要有条件，不然整个列表都折起来了")
    return where


def check_rule_id(rule_id) -> str:
    if not isinstance(rule_id, str) or RULE_ID_RE.fullmatch(rule_id) is None:
        raise RulesError("规则 id 要是 12 位十六进制（小写）")
    return rule_id


def same_where(where: dict, root: str = "") -> Optional[dict]:
    """条件一模一样的那条已有规则；没有 None。where 要已经规范化过（core/tag_organize._where）。"""
    return next((r for r in load(root) if r["where"] == where), None)


def add(name: str, where: dict, root: str = "", now: Optional[float] = None, rule_id: Optional[str] = None) -> dict:
    """存一条折叠规则，返回它。条件一模一样的已经有了：抛 RulesError（要改组名先删掉那条）。
    rule_id：用指定的 id（手机在本机先存了这条，两边对得上）；要 12 位十六进制，已经有这个 id 的条目（合不合格都算）抛 RulesError。
    不给就新起一个。"""
    name, where = check_name(name), check_where(where)
    if rule_id is not None:
        check_rule_id(rule_id)
    rule = {"id": rule_id or uuid.uuid4().hex[:12], "kind": "fold", "name": name, "where": where,
            "created_at": time.time() if now is None else now}

    def change(data):
        rules = [r for r in data.get("rules") or [] if isinstance(r, dict)]
        if rule_id is not None and any(r.get("id") == rule_id for r in rules):
            raise RulesError("已经有一条同样 id 的规则")
        same = next((r for r in rules if _valid(r) and r["where"] == where), None)
        if same:
            raise RulesError(f"已经有一条条件一样的规则：「{same['name']}」")
        if sum(1 for r in rules if _valid(r)) >= MAX_RULES:
            raise RulesError(f"规则最多 {MAX_RULES} 条，先删掉几条")
        data["rules"] = rules + [rule]
    _update(root, change)
    return rule


def remove(rule_id: str, root: str = "") -> Optional[dict]:
    """删掉一条，返回删掉的那条；没有这条返回 None（不写文件、不排同步）。"""
    if not any(r.get("id") == rule_id for r in _raw_rules(root)):
        return None
    got: list = []

    def change(data):
        rules = [r for r in data.get("rules") or [] if isinstance(r, dict)]
        got.extend(r for r in rules if r.get("id") == rule_id)
        data["rules"] = [r for r in rules if r.get("id") != rule_id]
    _update(root, change)
    return got[0] if got else None


def restore(rule: dict, root: str = "") -> bool:
    """撤销「删规则」：把删掉的那条放回去（id 不变，放到最后）。已经有同 id、条件一样的：不放，返回 False。"""
    if not _valid(rule):
        return False
    done: list = []

    def change(data):
        rules = [r for r in data.get("rules") or [] if isinstance(r, dict)]
        if any(r.get("id") == rule["id"] or (_valid(r) and r["where"] == rule["where"]) for r in rules):
            return
        data["rules"] = rules + [rule]
        done.append(True)
    _update(root, change)
    return bool(done)


def _update(root: str, change) -> None:
    try:
        tag_chats.update_store(rules_path(root), change)
    except tag_chats.StoreError as e:
        raise RulesError(str(e)) from e
    try:
        from core import vault_events
        vault_events.notify("organize_rules", "edit")   # 排一次同步，手机拿到新规则
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------- 列表行按规则归组

def type_of(path: str) -> str:
    """相对 Spark/ 的路径 → 类型（clip、paper、track、episode、talk）；认不出来是空的。"""
    return _TOP_TYPES.get(path.split("/", 1)[0], "")


def host_of(url) -> str:
    try:
        return (urllib.parse.urlparse(url).hostname or "").lower() if isinstance(url, str) else ""
    except ValueError:
        return ""


def row_entry(path: str, title: str = "", source: str = "", url: str = "", paid: bool = False) -> dict:
    """一篇 → core/tag_organize._match 认的条目（只填规则会用到的字段）。预览（tag_organize._rule_rows）和列表（annotate）
    都走这里，两边按同样的字段判断：
    - 来源名：剪藏、论文用文件头里的来源（source）；别的（订阅文章、播客、会议）用它所在的那一层文件夹名（信息/<订阅>/…）；
    - 网址：只对剪藏、论文、信息文章算域名（播客、会议的列表行上没有原文网址）；
    - paid：付费文章（文件头 paid: true，列表行上的 paid）；只有信息文章会是真。"""
    typ = type_of(path)
    parts = path.split("/")
    src = (source or "") if typ in ("clip", "paper") else (parts[1] if len(parts) > 2 else "")
    host = host_of(url) if typ in ("clip", "paper", "track") else ""
    return {"path": path, "title": title or "", "source": src, "host": host, "type": typ, "tags": [], "date": "",
            "paid": bool(paid) and typ == "track"}


def fold_of(entry: dict, rules: list[dict]) -> Optional[dict]:
    """这一篇归哪个折叠组：{id, name}；不归任何组 None。"""
    from core import tag_organize
    for r in rules:
        if r["kind"] == "fold" and tag_organize._match(entry, r["where"], {}):
            return {"id": r["id"], "name": r["name"]}
    return None


def _clip_meta(root: str) -> dict[str, tuple[str, str]]:
    """剪藏、论文的 {相对 Spark/ 的路径: (文件头里的来源, 原文网址)}：列表行上剪藏不带原文网址，show 也随位置变，这里按文件现取。"""
    from core import clips
    out: dict[str, tuple[str, str]] = {}
    sp = vault.SPARK_DIRNAME + "/"
    for rel_dir in (clips.CLIPS_DIR, clips.PAPERS_DIR):
        for c in clips.load_clips(root, rel_dir):
            out[f"{rel_dir}/{c['name']}"[len(sp):]] = (c.get("source") or "", c.get("url") or "")
    return out


def annotate(items: list[dict], root: str = "") -> list[dict]:
    """/read/api/items 的每一行：命中折叠规则的加 fold: {id, name}（原地改，也返回 items）。
    行上用到的字段：id（相对 Spark/ 的路径）、title、origin（信息文章的原文网址）；剪藏、论文的来源和网址按文件现取。
    没有规则时不动。出了任何错都不加 fold、列表照常（折叠只是显示，不能让书架打不开）。
    排在哪里由客户端定：一组放在组里最新那篇的位置。"""
    try:
        rules = load(root)
        if not rules:
            return items
        root = root or vault.vault_root()
        meta = _clip_meta(root) if any(type_of(str(it.get("id") or "")) in ("clip", "paper") for it in items) else {}
        for it in items:
            path = it.get("id")
            if not isinstance(path, str):
                continue
            source, url = meta.get(path, ("", it.get("origin") or ""))
            hit = fold_of(row_entry(path, it.get("title") or "", source, url, it.get("paid") is True), rules)
            if hit:
                it["fold"] = hit
    except Exception:  # noqa: BLE001
        import logging
        logging.getLogger(__name__).exception("折叠规则加注出错，这次列表不折叠")
        for it in items:
            if isinstance(it, dict):
                it.pop("fold", None)
    return items
