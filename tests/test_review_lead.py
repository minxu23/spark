"""复盘的时间范围（带年）和导语（core/review.py 的 zh_date / period_text / lead_*），
手机上同一套在 apps/mobile-ios/Spark/ReviewLead.swift（只依赖 Foundation，用 swiftc 单独编出来，同样的输入两边比）。"""

import json
import os
import shutil
import subprocess
from datetime import datetime

import pytest

from core import review

SWIFT_SRC = os.path.join(os.path.dirname(__file__), "..", "apps", "mobile-ios", "Spark", "ReviewLead.swift")

# (起, 止, 天数) → 期望的时间范围
PERIODS = [
    ((2026, 11, 22), (2026, 11, 29), 7, "2026年11月22日到11月29日（近 7 天）"),
    ((2026, 12, 28), (2027, 1, 4), 7, "2026年12月28日到2027年1月4日（近 7 天）"),
    ((2026, 1, 1), (2026, 1, 31), 30, "2026年1月1日到1月31日（近 30 天）"),
    ((2025, 11, 29), (2026, 11, 29), 366, "2025年11月29日到2026年11月29日（近 366 天）"),
]


def test_period_text_has_year_and_both_years_across_new_year():
    for lo, hi, days, want in PERIODS:
        assert review.period_text(datetime(*lo), datetime(*hi), days) == want


def test_zh_compact():
    assert review._zh_compact("20260301") == "2026年3月1日"
    assert review._zh_compact("") == "" and review._zh_compact("2026-03-01") == "" and review._zh_compact("20261340") == ""


P = "2026年11月22日到11月29日（近 7 天）"
W = "2026年11月29日"
# 各种导语的输入和期望
LEADS = {
    "reading": ([P, 63, 7], f"本复盘回顾 {P}的阅读：共读 63 篇，另有 7 篇新收录的内容未读。"),
    "reading0": ([P, 63, 0], f"本复盘回顾 {P}的阅读：共读 63 篇。"),
    "clips": ([P, 12], f"本复盘回顾 {P}收录的剪藏：共 12 篇。"),
    "tag": (["机器人", 9, W, "2026年3月1日", "2026年11月20日"],
            f"本综述的主题是「机器人」，依据 9 篇材料（发表于 2026年3月1日 至 2026年11月20日），写于 {W}。"),
    "tag_nodate": (["机器人", 9, W, "", ""], f"本综述的主题是「机器人」，依据 9 篇材料，写于 {W}。"),
    "topic": (["机器人", 5, "2026-03-01 到 2026-11-20", W],
              f"本复盘的主题是「机器人」，依据 5 篇材料（时间跨度 2026年3月1日 至 2026年11月20日），写于 {W}。"),
    "topic_odd": (["机器人", 5, "日期不详 到 2026-11-20", W],
                  f"本复盘的主题是「机器人」，依据 5 篇材料（时间跨度 日期不详 至 2026年11月20日），写于 {W}。"),
    "picked": ([3, W], f"本复盘针对选定的 3 篇内容，写于 {W}。"),
    "claims": (["机器人", "2026年5月30日", 12, 30, 8, W],
               f"本检验取 2026年5月30日以前关于「机器人」的 12 篇内容，摘出 8 条判断，对照此后的 30 篇逐条核对，写于 {W}。"),
    "claims_all": (["", "2026年5月30日", 12, 30, 8, W],
                   f"本检验取 2026年5月30日以前的 12 篇内容，摘出 8 条判断，对照此后的 30 篇逐条核对，写于 {W}。"),
}
PY_FN = {"reading": review.lead_reading, "reading0": review.lead_reading, "clips": review.lead_clips, "tag": review.lead_tag,
         "tag_nodate": review.lead_tag, "topic": review.lead_topic, "topic_odd": review.lead_topic, "picked": review.lead_picked,
         "claims": review.lead_claims, "claims_all": review.lead_claims}


def test_leads_python():
    for k, (args, want) in LEADS.items():
        assert PY_FN[k](*args) == want, k


MAIN = r'''import Foundation
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
var out: [String: Any] = [:]
out["periods"] = (input["periods"] as! [[Int]]).map { ReviewLead.period(lo: ($0[0], $0[1], $0[2]), hi: ($0[3], $0[4], $0[5]), days: $0[6]) }
out["compact"] = (input["compact"] as! [String]).map { ReviewLead.zhCompact($0) }
out["stamps"] = (input["stamps"] as! [[Int]]).map { ReviewLead.zhStamp(($0[0], $0[1], $0[2]), hour: $0[3], minute: $0[4]) }
let L = input["leads"] as! [String: [Any]]
out["reading"] = ReviewLead.reading(period: L["reading"]![0] as! String, readTotal: L["reading"]![1] as! Int, unreadTotal: L["reading"]![2] as! Int)
out["reading0"] = ReviewLead.reading(period: L["reading0"]![0] as! String, readTotal: L["reading0"]![1] as! Int, unreadTotal: L["reading0"]![2] as! Int)
out["clips"] = ReviewLead.clips(period: L["clips"]![0] as! String, count: L["clips"]![1] as! Int)
for k in ["tag", "tag_nodate"] {
    let a = L[k]!
    out[k] = ReviewLead.tag(a[0] as! String, count: a[1] as! Int, written: a[2] as! String, first: a[3] as! String, last: a[4] as! String)
}
for k in ["topic", "topic_odd"] {
    let a = L[k]!
    out[k] = ReviewLead.topic(a[0] as! String, count: a[1] as! Int, span: a[2] as! String, written: a[3] as! String)
}
out["picked"] = ReviewLead.picked(count: L["picked"]![0] as! Int, written: L["picked"]![1] as! String)
for k in ["claims", "claims_all"] {
    let a = L[k]!
    out[k] = ReviewLead.claims(a[0] as! String, cutoff: a[1] as! String, old: a[2] as! Int, new: a[3] as! Int, claims: a[4] as! Int, written: a[5] as! String)
}
print(String(data: try! JSONSerialization.data(withJSONObject: out), encoding: .utf8)!)
'''


@pytest.mark.skipif(not shutil.which("swiftc"), reason="没有 swiftc")
def test_leads_swift_match_python(tmp_path):
    (tmp_path / "main.swift").write_text(MAIN, encoding="utf-8")
    exe = tmp_path / "lead"
    r = subprocess.run(["swiftc", "-o", str(exe), SWIFT_SRC, str(tmp_path / "main.swift")], capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr
    compact = ["20260301", "", "2026-03-01", "20261340"]
    stamps = [[2026, 11, 29, 8, 5], [2026, 1, 3, 0, 0], [2027, 12, 31, 23, 59]]
    payload = {"periods": [[*lo, *hi, d] for lo, hi, d, _ in PERIODS], "compact": compact, "stamps": stamps,
               "leads": {k: v[0] for k, v in LEADS.items()}}
    run = subprocess.run([str(exe)], input=json.dumps(payload), capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    got = json.loads(run.stdout)
    assert got["periods"] == [want for *_, want in PERIODS]
    assert got["compact"] == [review._zh_compact(c) for c in compact]
    assert got["stamps"] == [review.zh_stamp(datetime(*s)) for s in stamps] == ["2026年11月29日 08:05", "2026年1月3日 00:00", "2027年12月31日 23:59"]
    for k, (_args, want) in LEADS.items():
        assert got[k] == want, k


def test_导语在阅读页折起来的元信息之外_列表之后():
    """阅读页只折元信息列表；导语是列表后面的一段，折不到它。搜索摘要的取法也不被它带偏。"""
    from apps.reader import server
    from core import search_index
    doc = ("# 选篇复盘\n\n- 生成时间：2026-11-29 08:30\n- 选了 2 篇：《a》《b》\n\n"
           "本复盘针对选定的 2 篇内容，写于 2026年11月29日。\n\n## 这几篇在讲什么\n\nx\n")
    _title, html_ = server.render_markdown(doc, "")
    folded = html_[html_.index("<details"):html_.index("</details>")]
    assert "写于 2026年11月29日" not in folded and "<p>本复盘针对选定的 2 篇内容，写于 2026年11月29日。</p>" in html_
    # 搜索摘要：复盘没有 tldr/引用块/「小结」一节，导语不会变成摘要（取法没变，仍是空）
    assert search_index.parse_doc("output/复盘/复盘_综合_a_202611290830.md", doc)["summary"] == ""
