"""折叠规则和整理指令：电脑 Python 和手机 Swift（apps/mobile-ios/Spark/OrganizeRules.swift）跑同一份用例，结果一样。

用例表 tests/fixtures/fold_match_cases.json，四组：
- match：一份规则文件（原样的文字）+ 几行列表行（path、title、source、url）→ 每行的条目字段（type、source、host）
  和归进哪条规则（core/organize_rules.row_entry、load、fold_of）；
- where：规范化过的条件 + 一个完整条目（带标签、日期）→ 命中没有（core/tag_organize._match，别名表是空的）；
- plan：模型给的一条指令 → 规范化的结果或出错原因（core/tag_organize.validate_plan）。手机第一版不收 merge，
  merge 那几条手机这边要报 OrganizePlan.mergeOnMac；
- member：综述的成员（core/fold_digest.members 的规则）：条目的类型是 tag_organize._entries 认的五种之一（随手记、简报、
  报告不算），按列表行归进这条规则（命中几条归第一条），路径按 NFC 写；
- reply：模型的整段回复 → reply、plans、超出上限的条数或出错原因（core/tag_organize.parse_reply）。
期望值是 Python 真实函数跑出来的：
- Python 测试：现跑一遍，跟表里的期望一样（core 改了规则没同步改手机时这里先失败）；
- Swift 测试：swiftc 把 OrganizeRules.swift 和探针编在一起，跑同一批输入，跟期望一样。没有 swiftc 时跳过。
重新生成期望（只改 expect，不改输入）：SPARK_REGEN_FOLD_CASES=1 python3 -m pytest tests/test_fold_match_parity.py -k python
"""

import json
import os
import shutil
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core import organize_rules, tag_organize  # noqa: E402

FIXTURE = os.path.join(ROOT, "tests", "fixtures", "fold_match_cases.json")
SWIFT = os.path.join(ROOT, "apps", "mobile-ios", "Spark", "OrganizeRules.swift")
MERGE_ON_MAC = "合并标签这一版只能在 Mac 上做"

HARNESS = r'''
import Foundation
let input = try! JSONSerialization.jsonObject(with: FileManager.default.contents(atPath: CommandLine.arguments[1])!) as! [String: Any]
var out: [String: Any] = [:]
out["match"] = (input["match"] as! [[String: Any]]).map { c -> [[String: Any]] in
    let rules = OrganizeRules.load((c["rules_text"] as! String).data(using: .utf8))
    return (c["rows"] as! [[String: Any]]).map { r in
        let e = OrganizeRules.rowEntry(path: r["path"] as! String, title: r["title"] as? String ?? "",
                                       source: r["source"] as? String ?? "", url: r["url"] as? String ?? "")
        let hit = OrganizeRules.foldOf(e, rules)
        return ["type": e.type, "source": e.source, "host": e.host,
                "fold": hit.map { ["id": $0.id, "name": $0.name] as Any } ?? NSNull()]
    }
}
out["member"] = (input["member"] as! [[String: Any]]).map { c -> [Any] in
    let rules = OrganizeRules.load((c["rules_text"] as! String).data(using: .utf8))
    return (c["rows"] as! [[String: Any]]).map { r -> Any in
        let e = OrganizeRules.rowEntry(path: r["path"] as! String, title: r["title"] as? String ?? "",
                                       source: r["source"] as? String ?? "", url: r["url"] as? String ?? "")
        return OrganizeRules.digestMember(row: e, entryType: r["entry_type"] as! String, rules: rules, ruleID: r["rule"] as! String) ?? NSNull()
    }
}
out["where"] = (input["where"] as! [[String: Any]]).map { c -> Bool in
    let e = c["entry"] as! [String: Any]
    let entry = OrganizeRules.Entry(path: e["path"] as! String, title: e["title"] as! String, source: e["source"] as! String,
                                    host: e["host"] as! String, type: e["type"] as! String, tags: e["tags"] as! [String],
                                    date: e["date"] as! String)
    return OrganizeRules.match(entry, c["where"] as! [String: Any])
}
out["plan"] = (input["plan"] as! [[String: Any]]).map { c -> [String: Any] in
    do { return ["ok": try OrganizePlan.validate(c["plan"] is NSNull ? nil : c["plan"])] }
    catch let e as OrganizeRules.Failure { return ["error": e.message] }
    catch { return ["error": "\(error)"] }
}
out["reply"] = (input["reply"] as! [[String: Any]]).map { c -> [String: Any] in
    do {
        let r = try OrganizePlan.parse(c["text"] as! String)
        return ["ok": ["reply": r.reply, "plans": r.plans, "dropped": r.dropped]]
    } catch let e as OrganizeRules.Failure { return ["error": e.message] }
    catch { return ["error": "\(error)"] }
}
FileManager.default.createFile(atPath: CommandLine.arguments[2], contents: try! JSONSerialization.data(withJSONObject: out))
'''


def _cases():
    with open(FIXTURE, encoding="utf-8") as f:
        return json.load(f)


CASES = _cases()


def _match_expect(case, tmp_root) -> list:
    sp = os.path.join(tmp_root, "Spark")
    os.makedirs(sp, exist_ok=True)
    with open(os.path.join(sp, organize_rules.NAME), "w", encoding="utf-8") as f:
        f.write(case["rules_text"])
    rules = organize_rules.load(tmp_root)
    out = []
    for r in case["rows"]:
        e = organize_rules.row_entry(r["path"], r.get("title", ""), r.get("source", ""), r.get("url", ""), r.get("paid", False))
        out.append({"type": e["type"], "source": e["source"], "host": e["host"], "fold": organize_rules.fold_of(e, rules)})
    return out


def _member_expect(case, tmp_root) -> list:
    """core/fold_digest.members 对一篇的判断：类型在 _entries 认的五种里、fold_of 归到这条，路径 NFC。"""
    from core import fold_digest
    sp = os.path.join(tmp_root, "Spark")
    os.makedirs(sp, exist_ok=True)
    with open(os.path.join(sp, organize_rules.NAME), "w", encoding="utf-8") as f:
        f.write(case["rules_text"])
    rules = organize_rules.load(tmp_root)
    out = []
    for r in case["rows"]:
        hit = organize_rules.fold_of(organize_rules.row_entry(r["path"], r.get("title", ""), r.get("source", ""), r.get("url", ""), r.get("paid", False)), rules)
        ok = r["entry_type"] in tag_organize.TYPES and hit is not None and hit["id"] == r["rule"]
        out.append(fold_digest.nfc(r["path"]) if ok else None)
    return out


def _plan_expect(plan) -> dict:
    try:
        return {"ok": tag_organize.validate_plan(plan)}
    except tag_organize.OrganizeError as e:
        return {"error": str(e)}


def _reply_expect(text) -> dict:
    try:
        reply, plans, dropped = tag_organize.parse_reply(text)
        return {"ok": {"reply": reply, "plans": plans, "dropped": dropped}}
    except tag_organize.OrganizeError as e:
        return {"error": str(e)}


def _phone_plan(case) -> dict:
    """手机这边该得到的：merge（Python 收）手机报 MERGE_ON_MAC，别的同 Python。"""
    if "phone_expect" in case:   # 手机现在的说法跟电脑不一样（条件列表里还没有 paid）：等手机端改好后删掉这一项
        return case["phone_expect"]
    p = case["plan"]
    if isinstance(p, dict) and p.get("action") == "merge" and "ok" in case["expect"]:
        return {"error": MERGE_ON_MAC}
    return case["expect"]


def test_用例够多():
    assert len(CASES["match"]) >= 3 and sum(len(c["rows"]) for c in CASES["match"]) >= 30
    assert len(CASES["where"]) >= 10 and len(CASES["plan"]) >= 40 and len(CASES["reply"]) >= 10
    assert CASES["member"] and any(CASES["member"][0]["expect"]) and None in CASES["member"][0]["expect"]
    for group in ("match", "member", "where", "plan", "reply"):
        names = [c["name"] for c in CASES[group]]
        assert len(set(names)) == len(names), group
    # 每种结果都要有：命中、没命中、坏规则跳过；指令过了、没过
    folds = [r["fold"] for c in CASES["match"] for r in c["expect"]]
    assert any(folds) and not all(folds)
    assert any("ok" in c["expect"] for c in CASES["plan"]) and any("error" in c["expect"] for c in CASES["plan"])


def test_python_和期望一致(tmp_path):
    regen = os.environ.get("SPARK_REGEN_FOLD_CASES")
    for i, c in enumerate(CASES["match"]):
        got = _match_expect(c, str(tmp_path / f"m{i}"))
        if regen:
            c["expect"] = got
        assert got == c["expect"], c["name"]
    for i, c in enumerate(CASES["member"]):
        got = _member_expect(c, str(tmp_path / f"n{i}"))
        if regen:
            c["expect"] = got
        assert got == c["expect"], c["name"]
    for c in CASES["where"]:
        got = tag_organize._match(c["entry"], c["where"], {})
        if regen:
            c["expect"] = got
        assert got == c["expect"], c["name"]
    for c in CASES["plan"]:
        got = _plan_expect(c["plan"])
        if regen:
            c["expect"] = got
        assert got == c["expect"], c["name"]
    for c in CASES["reply"]:
        got = _reply_expect(c["text"])
        if regen:
            c["expect"] = got
        assert got == c["expect"], c["name"]
    if regen:
        with open(FIXTURE, "w", encoding="utf-8") as f:
            json.dump(CASES, f, ensure_ascii=False, indent=1)
            f.write("\n")


def test_折叠规则文件里的条件原样匹配():
    """_valid 只要求条件规范化不出错，fold_of 用的是原样存下的条件：用例里要有「规范化后会命中、原样不命中」的。"""
    raw_only = [c for c in CASES["match"] if '"X.com"' in c["rules_text"] and '" Strate "' in c["rules_text"]]
    assert raw_only, "用例里要有大小写、首尾空白没规范化的规则"


@pytest.fixture(scope="module")
def swift_results(tmp_path_factory):
    if not shutil.which("swiftc"):
        pytest.skip("没有 swiftc")
    d = tmp_path_factory.mktemp("fold_match")
    (d / "main.swift").write_text(HARNESS, encoding="utf-8")
    exe = str(d / "probe")
    r = subprocess.run(["swiftc", "-o", exe, SWIFT, str(d / "main.swift")], capture_output=True, text=True, timeout=900)
    assert r.returncode == 0, r.stderr[-4000:]
    inputs = {"match": [{"rules_text": c["rules_text"], "rows": c["rows"]} for c in CASES["match"]],
              "member": [{"rules_text": c["rules_text"], "rows": c["rows"]} for c in CASES["member"]],
              "where": [{"where": c["where"], "entry": c["entry"]} for c in CASES["where"]],
              "plan": [{"plan": c["plan"]} for c in CASES["plan"]],
              "reply": [{"text": c["text"]} for c in CASES["reply"]]}
    (d / "in.json").write_text(json.dumps(inputs, ensure_ascii=False), encoding="utf-8")
    p = subprocess.run([exe, str(d / "in.json"), str(d / "out.json")], capture_output=True, text=True, timeout=300)
    assert p.returncode == 0, p.stderr[-4000:]
    with open(d / "out.json", encoding="utf-8") as f:
        return json.load(f)


def test_swift_条目和归组跟python一致(swift_results):
    bad = []
    for c, got in zip(CASES["match"], swift_results["match"]):
        # phone_expect：手机现在跟电脑不一样的用例写手机该得到的（paid 手机还不认，等手机端改好后删掉这一项）
        for row, w, g in zip(c["rows"], c.get("phone_expect", c["expect"]), got):
            if g != w:
                bad.append((c["name"], row["path"], row.get("url"), w, g))
    assert not bad, bad


def test_swift_综述成员跟python一致(swift_results):
    bad = [(c["name"], c["expect"], g) for c, g in zip(CASES["member"], swift_results["member"]) if g != c["expect"]]
    assert not bad, bad


def test_swift_条件匹配跟python一致(swift_results):
    # phone_skip：手机还不认的条件（paid），等手机端改好后删掉这一项
    bad = [c["name"] for c, g in zip(CASES["where"], swift_results["where"]) if g != c["expect"] and not c.get("phone_skip")]
    assert not bad, bad


def test_swift_指令校验跟python一致(swift_results):
    bad = [(c["name"], _phone_plan(c), g) for c, g in zip(CASES["plan"], swift_results["plan"]) if g != _phone_plan(c) and not c.get("phone_skip")]
    assert not bad, bad


def test_swift_回复解析跟python一致(swift_results):
    bad = [(c["name"], c["expect"], g) for c, g in zip(CASES["reply"], swift_results["reply"]) if g != c["expect"]]
    assert not bad, bad
