"""手机端添加任务页的按钮规则（apps/mobile-ios/Spark/TaskButtons.swift）：用 swiftc 单独编出来跑。

已配对且手机上也能做：给「在手机上做」和「交给电脑」两个；没配对：跟配对前一样。
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from swift_probe import build, needs_swiftc  # noqa: E402

pytestmark = [needs_swiftc]

MAIN = r'''
import Foundation
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [[Any]]
let out = input.map { c -> [String] in
    TaskButtons.choices(paired: c[0] as! Bool, canRunHere: c[1] as! Bool, hasGitHub: c[2] as! Bool).map { TaskButtons.title($0) }
}
print(String(data: try! JSONSerialization.data(withJSONObject: out), encoding: .utf8)!)
'''


def test_按钮规则():
    probe = build("task_buttons", ["Spark/TaskButtons.swift"], MAIN)
    cases = [
        # paired, canRunHere, hasGitHub
        [True, True, False], [True, True, True],      # 已配对、手机能做：两个
        [False, True, False], [False, True, True],    # 没配对、手机能做：只有手机
        [True, False, False], [True, False, True],    # 已配对、手机做不了：只有交给电脑
        [False, False, True],                          # 没配对、连了 GitHub：交给电脑
        [False, False, False],                         # 什么都没有：发件箱
    ]
    phone, comp, box = "在手机上做", "交给电脑", "放进发件箱"
    assert probe.run(cases) == [
        [phone, comp], [phone, comp],
        [phone], [phone],
        [comp], [comp],
        [comp],
        [box],
    ]
