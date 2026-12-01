"""手机进度卡片的进度条和「第几个订阅 · 第几条」（apps/mobile-ios/Spark/TaskProgress.swift）：用 swiftc 单独编出来跑。

检查好几个订阅时服务端给 part/parts（第几个订阅、一共几个），进度条算整个任务的；
没有 part/parts（老版服务端、别的任务）照原来只按 current/total 算。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from swift_probe import build, needs_swiftc  # noqa: E402

pytestmark = [needs_swiftc]

MAIN = r'''
import Foundation
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [[Int]]
let out = input.map { c -> [Any] in
    let f = TaskProgress.fraction(current: c[0], total: c[1], part: c[2], parts: c[3])
    return [f.map { ($0 * 1000).rounded() / 1000 } as Any? ?? NSNull(),
            TaskProgress.position(current: c[0], total: c[1], part: c[2], parts: c[3])]
}
print(String(data: try! JSONSerialization.data(withJSONObject: out), encoding: .utf8)!)
'''


def test_进度条和位置():
    probe = build("task_progress", ["Spark/TaskProgress.swift"], MAIN)
    cases = [
        # current, total, part, parts
        [1, 1, 1, 5],    # Huberman 第 1/1 条在做：整个任务还是 0
        [0, 0, 2, 5],    # Huberman 做完，开始检查第 2 个：1/5
        [1, 2, 3, 5],    # a16z 第 1/2 条在做：2/5
        [2, 2, 3, 5],    # a16z 第 2/2 条在做：(2 + 1/2)/5
        [0, 0, 5, 5],    # 最后一个
        [3, 2, 9, 5],    # 越界的照最大算
        [10, 18, 0, 0],  # 没有 part/parts：照原来，做完 9/18
        [0, 0, 0, 0],    # 什么都没有：不画进度条
        [2, 4, 1, 1],    # 只有一个订阅：同原来，也不说第几个订阅
    ]
    assert probe.run(cases) == [
        [0.0, "第 1/5 个订阅 · 第 1/1 条"],
        [0.2, "第 2/5 个订阅"],
        [0.4, "第 3/5 个订阅 · 第 1/2 条"],
        [0.5, "第 3/5 个订阅 · 第 2/2 条"],
        [0.8, "第 5/5 个订阅"],
        [0.9, "第 5/5 个订阅 · 第 2/2 条"],
        [0.5, "第 10/18 条"],
        [None, ""],
        [0.25, "第 2/4 条"],
    ]
