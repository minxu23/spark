"""
用数据线（或同一局域网里配对过的 iPhone）跟手机客户端同步，不经过 GitHub。

电脑 → 手机：笔记库里的 Spark/ 和 output/（不含点开头的隐藏文件夹和 logs/，跟 GitHub 同步一样），
直接拷进手机 App 自己的那份笔记库（App 容器里的 Library/Application Support/vault），
同时附一份文件清单 .spark-cable.json：每个文件的 git blob sha，和 GitHub 上同一个文件的
sha 一样，所以手机之后再从 GitHub 同步时，这些文件都算已经下载过。
手机 → 电脑：手机上添加的任务先放在发件箱（App Group 容器里的 outbox/，主 App 和分享扩展
都往里写），同步时拉回来，按 core/remote_tasks 同一套校验和接口在后台跑（收不收的判断在 core/sync_apply）；结果写进
.spark-cable-tasks.json，下次同步带回手机。
手机本地收录的论文 PDF 原件（选文件、从别的 App 分享进来的）放在 App Group 容器的 pdfs/ 下，
只在整个同步时拉（receive_pdfs），校验过才写进 Spark/论文/attachments/。论文 PDF 不进 GitHub（core/github_sync.EXCLUDE），只走数据线。
手机收剪藏时下到的图片（电脑上之后按原地址不一定下得到）放在 App Group 容器的 outbox-attachments/<库内路径> 下，
整个同步时拉（_fetch_attachments / _apply_attachments），校验过才写进 Spark/剪藏/attachments/。
设备入口开着、证书已经生成时，整个同步最后再推一份连接信息（令牌、证书指纹、端口、候选地址）进 App Group 的
Library/Caches/Spark/server-link/（push_server_link），手机存进钥匙串后删掉。这份不进笔记库，也不在拉回的文件夹里；
放在 Caches 下，不进 iCloud 备份和本机备份。

电脑上的 Spark 开着时，用数据线插上手机就自动同步一次，一直插着每 10 分钟再同步一次（auto_tick）；
同一 Wi-Fi 下的手机要在设置页手动点。

传输用 Xcode 自带的 devicectl（真机，只拷有变化的文件）；模拟器直接写它在本机的容器目录，
方便开发时测。手机上的 App 得是从 Xcode 装的开发版，devicectl 才能读写它的容器。

模拟器（iOS 模拟器、鸿蒙模拟器）默认不认：不列出来，也不同步。模拟器里是测试数据，混进真实笔记库就清不干净了
（2026-11-23 一次手动同步就这样把模拟器的测试剪藏和阅读记录带进了笔记库）。开发时要测，
启动 Spark 前设环境变量 SPARK_CABLE_SIMULATORS=1（值去掉首尾空白后等于 1 才算开，true、01 都不算）。
"""

from __future__ import annotations

import contextlib
import hashlib
import ipaddress
import json
import os
import re
import shutil
import uuid
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from typing import Any, Callable, Optional

from core import atomic
from core import clips
from core import readlog
from core import remote_tasks
from core import search_index
from core import sync_lock
from core import settings as core_settings
from core import sources
from core import vault
from core import vault_media

BUNDLE_ID = "com.minxu.spark"
GROUP_ID = "group.com.minxu.spark"
DEST = "Library/Application Support/vault"     # App 容器里手机那份笔记库
OUTBOX = "Library/Spark/outbox"                # App Group 容器里的发件箱
PDF_OUTBOX = "Library/Spark/pdfs"              # App Group 容器里待交的论文 PDF 原件（手机端 PDFOutbox.swift）
ATT_OUTBOX = "Library/Spark/outbox-attachments"   # App Group 容器里待交的剪藏图片：下面按库内路径放（Spark/剪藏/attachments/<名>）
ATT_MAX_COUNT = 100                            # 一次同步最多收几份剪藏图片，多的记 failed（手机下次再交）
ATT_MAX_TOTAL = 50 * 1024 * 1024               # 一次同步共收多少字节，多的记 failed
ATT_MAX_FILE = 20 * 1024 * 1024                # 单个图片上限，超过的拒收
READLOG_COPY = ".spark-readlog.jsonl"            # 带给手机的电脑阅读记录（放在手机那份笔记库根目录）
READLOG = "Library/Spark/readlog"              # App Group 容器里手机的阅读记录（复盘用，见 core/readlog.py）
# 真机上 devicectl 只让读 App Group 的 Library/。旧版 App 放在容器根目录（outbox、readlog），模拟器上还能拉到
LEGACY_DIRS = {OUTBOX: "outbox", READLOG: "readlog"}
PREFS = "prefs.json"                           # 同在 readlog/ 下：手机的阅读设置（几台设备之间同步）
TASK_RELEASE = "task-release.json"             # 同在 readlog/ 下：手机说哪些任务的结果它用不着了（TaskBook.tidy）
PREFS_COPY = ".spark-prefs.json"               # 带给手机的：各设备里最后改的那份阅读设置
SUBS_COPY = ".spark-subscriptions.json"        # 带给手机的：订阅列表，手机自己检查信息跟进（FeedRunner.swift）
MANIFEST = ".spark-cable.json"
# 设备入口的连接信息（E1）：令牌、证书指纹、端口、候选地址。推进 App Group 容器的这个文件夹，
# 手机读完存进钥匙串就删（ServerLink.swift）。不放进手机那份笔记库（DEST），也不在拉回的文件夹里
# （OUTBOX、READLOG、PDF_OUTBOX），所以不会被拉回电脑、不会进笔记库、不会被 GitHub 推送。
# 放在 Library/Caches/ 下：iOS 不把 Caches 放进 iCloud 备份和本机备份，手机删掉之前也不会进备份
SERVER_LINK_DIR = "Library/Caches/Spark/server-link"
SERVER_LINK_FILE = "server.json"
SERVER_LINK_VERSION = 1
SERVER_LINK_MAX_HOSTS = 6                      # 候选地址最多几个：手机一个个试，每个最多等 3 秒
RESULTS = ".spark-cable-tasks.json"
SYNC_DIRS = (vault.SPARK_DIRNAME, vault.REPORTS_DIRNAME)
SKIP_DIRS = {".cache", "logs"}
SKIP_SUFFIXES = (".log", ".tmp", ".partial")
CMD_TIMEOUT = 60 * 60
BUSY_RETRY_SECONDS = 120
PROGRESS_PUSH_SECONDS = 30      # 任务跑着时多久把进度推给手机一次
PUSH_WAIT_SECONDS = 30          # 任务结束时最多等进度推送这么久
# 做完的任务，任务内容只留这几项：正文（存笔记的全文）已经在笔记库里，记录里不再留一份
DONE_TASK_KEEP = ("type", "path", "key")
# 带回手机、显示在进度卡片上的字段。part/parts：检查好几个订阅时做到第几个、一共几个（别的任务没有）
PROGRESS_KEYS = ("title", "state", "text", "updated_at", "started_at", "current", "total", "step", "item", "subject",
                 "part", "parts")
AUTO_POLL_SECONDS = 20          # 多久看一次有没有插着数据线的手机
AUTO_RESYNC_SECONDS = 10 * 60   # 一直插着：隔这么久整个同步一次（笔记库拷到手机）
SYNC_AFTER_TASKS_TRIES = 30     # 任务做完要整个同步一次：正在同步别的就等一会儿再试，最多试这么多次
SYNC_AFTER_TASKS_WAIT = 10
AUTO_CHECK_SECONDS = 60         # 一直插着：隔这么久看一眼手机发件箱，手机上新加的任务、剪藏、复盘不用等 10 分钟

class CableError(RuntimeError):
    pass


SIMULATORS_ENV = "SPARK_CABLE_SIMULATORS"
SIMULATOR_REFUSED = f"模拟器默认不同步（里面是测试数据）。开发时要测，设环境变量 {SIMULATORS_ENV}=1 再启动 Spark"


def simulators_allowed() -> bool:
    """开发开关：环境变量 SPARK_CABLE_SIMULATORS 的值去掉首尾空白后等于 1，才列出、同步模拟器。
    "true"、"01"、"0"、空串都不算开。每次现读，不缓存。"""
    return os.environ.get(SIMULATORS_ENV, "").strip() == "1"


def is_loopback_udid(udid: object) -> bool:
    """鸿蒙设备的 udid 是不是指向本机（鸿蒙模拟器）：「主机:端口」里的主机是 localhost（不分大小写），
    或者落在 127.0.0.0/8 里（127.0.0.2、缩写的 127.1 都算）。只给鸿蒙用：hdc 的序列号才会是这种形式。
    192.168.x.x:5555 这类无线调试的真机、普通序列号都不算。"""
    text = str(udid or "").strip()
    host, sep, _port = text.rpartition(":")
    if not sep or not host:
        return False
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if host.lower() == "localhost":
        return True
    try:
        # inet_aton 认 127.1 这种缩写；只接受纯数字和点，免得把别的写法也当成地址
        if not re.fullmatch(r"[0-9.]+", host):
            return ipaddress.ip_address(host).is_loopback
        return socket.inet_aton(host)[0] == 127
    except (OSError, ValueError):
        return False


def is_simulator(device: Optional[dict]) -> bool:
    """是不是模拟器：transport 写着 simulator，或者是 udid 指向本机的鸿蒙设备（鸿蒙模拟器，见 is_loopback_udid），
    不管 transport 写的是什么。列设备、同步前的检查、读写模拟器容器都用这一个判断。
    iOS 设备只看 transport，不按 udid 算。"""
    d = device or {}
    if d.get("transport") == "simulator":
        return True
    return d.get("platform") == "HarmonyOS" and is_loopback_udid(d.get("udid"))


def _refuse_simulator(device: Optional[dict]) -> None:
    """第二道闸：设备信息可能是调用方直接传进来的，不经过 list_devices，这里再拦一次。"""
    if is_simulator(device) and not simulators_allowed():
        raise CableError(SIMULATOR_REFUSED)


def _spark_home() -> str:
    """跟设置文件放一起；测试用 SPARK_SETTINGS_FILE 指到临时目录时它也跟着走。"""
    return os.path.dirname(core_settings.settings_path())


def _run(cmd: list[str], timeout: float = CMD_TIMEOUT) -> subprocess.CompletedProcess:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as e:
        raise CableError("找不到 xcrun：要先装 Xcode") from e
    except subprocess.TimeoutExpired as e:
        raise CableError(f"{cmd[1] if len(cmd) > 1 else cmd[0]} 超过 {int(timeout // 60)} 分钟没完成") from e
    return p


# ---------------------------------------------------------------- 设备

def _ios_devices() -> list[dict]:
    """能同步的 iPhone、iPad：配对过、现在连着（数据线或同一局域网）的真机；开发开关打开时还有开着的模拟器。"""
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "devices.json")
        p = _run(["xcrun", "devicectl", "list", "devices", "--json-output", out], timeout=60)
        if p.returncode != 0 or not os.path.exists(out):
            raise CableError(f"列不出设备：{(p.stderr or p.stdout).strip()[-300:]}")
        with open(out, encoding="utf-8") as f:
            raw = json.load(f)
    devices = []
    for d in (raw.get("result") or {}).get("devices") or []:
        hw, props, conn = d.get("hardwareProperties") or {}, d.get("deviceProperties") or {}, d.get("connectionProperties") or {}
        if hw.get("platform") != "iOS" or hw.get("deviceType") not in (None, "iPhone", "iPad"):
            continue
        simulated = hw.get("reality") == "simulated"
        if simulated:
            if not simulators_allowed() or props.get("bootState") != "booted":
                continue
            transport = "simulator"
        else:
            transport = conn.get("transportType") or ""
            if conn.get("pairingState") != "paired" or transport not in ("wired", "localNetwork"):
                continue
        devices.append({
            "id": d.get("identifier") or hw.get("udid"),
            "udid": hw.get("udid") or d.get("identifier"),
            "name": props.get("name") or hw.get("marketingName") or "iPhone",
            "model": hw.get("marketingName") or "",
            "transport": transport,       # wired 数据线 / localNetwork 局域网 / simulator 模拟器
        })
    order = {"wired": 0, "localNetwork": 1, "simulator": 2}
    return sorted(devices, key=lambda x: order.get(x["transport"], 9))


def list_devices() -> list[dict]:
    from core import taihe_sync
    problem = None
    try:
        devices = _ios_devices()
    except CableError as error:
        devices, problem = [], error
    harmony = taihe_sync.list_devices()
    if problem and not harmony:
        raise problem
    return devices + harmony


class Transport:
    """把文件夹推到手机 / 从手机拉回来。真机走 devicectl，模拟器直接写容器目录。"""

    def __init__(self, device: dict):
        self.device = device

    def _sim_container(self, group: bool) -> str:
        _refuse_simulator(self.device)   # 推、拉模拟器都经过这里
        p = _run(["xcrun", "simctl", "get_app_container", self.device["udid"], BUNDLE_ID,
                  GROUP_ID if group else "data"], timeout=60)
        if p.returncode != 0:
            raise CableError("模拟器上没装 Spark 手机客户端")
        return p.stdout.strip()

    def push(self, local_dir: str, dest: str) -> None:
        """local_dir 里的内容拷到 App 容器的 dest 下（已有的同名文件覆盖，不删多出来的）。"""
        if self.device["transport"] == "simulator":
            target = os.path.join(self._sim_container(False), dest)
            os.makedirs(target, exist_ok=True)
            shutil.copytree(local_dir, target, dirs_exist_ok=True, copy_function=shutil.copy2)
            return
        p = _run(["xcrun", "devicectl", "device", "copy", "to", "--device", self.device["id"],
                  "--source", local_dir, "--destination", dest,
                  "--domain-type", "appDataContainer", "--domain-identifier", BUNDLE_ID])
        if p.returncode != 0:
            msg = (p.stderr or p.stdout).strip()
            if "appDataContainer" in msg or "bundle" in msg.lower():
                raise CableError("手机上没有从 Xcode 装的 Spark 开发版，拷不进去")
            raise CableError(f"拷到手机失败：{msg[-300:]}")

    def push_group(self, local_dir: str, dest: str) -> None:
        """local_dir 里的内容拷到 App Group 容器的 dest 下（已有的同名文件覆盖）。
        真机上 devicectl 只让读写 App Group 的 Library/，dest 要在 Library/ 下。"""
        if not dest.startswith("Library/"):
            raise CableError(f"App Group 里只能写 Library/ 下：{dest}")
        if self.device["transport"] == "simulator":
            target = os.path.join(self._sim_container(True), *dest.split("/"))
            os.makedirs(target, exist_ok=True)
            shutil.copytree(local_dir, target, dirs_exist_ok=True, copy_function=shutil.copy2)
            return
        p = _run(["xcrun", "devicectl", "device", "copy", "to", "--device", self.device["id"],
                  "--source", local_dir, "--destination", dest,
                  "--domain-type", "appGroupDataContainer", "--domain-identifier", GROUP_ID])
        if p.returncode != 0:
            raise CableError(f"拷到手机的 App Group 失败：{(p.stderr or p.stdout).strip()[-300:]}")

    def pull_outbox(self, local_dir: str) -> None:
        """手机发件箱（App Group 容器里的 outbox/）拉到 local_dir。没有发件箱就什么都不拉。"""
        self.pull_group_dir(OUTBOX, local_dir)

    def list_group_files(self, name: str) -> list[str]:
        """App Group 容器里一个文件夹（如 Library/Spark/pdfs）下直接的文件名，不含子文件夹。文件夹不存在给空列表。
        真机用 devicectl device info files 列上一级（Library/Spark），从表格里取以「<文件夹名>/」开头、不是目录的行的第一列。
        devicectl 也能 --json-output，但没在真机上看过它列文件时的 JSON 结构，先用核对过的表格。列不出来抛 CableError。"""
        parent, _sep, leaf = name.rpartition("/")
        if self.device["transport"] == "simulator":
            folder = os.path.join(self._sim_container(True), *name.split("/"))
            if not os.path.isdir(folder):
                return []
            return sorted(n for n in os.listdir(folder) if os.path.isfile(os.path.join(folder, n)))
        p = _run(["xcrun", "devicectl", "device", "info", "files", "--device", self.device["id"],
                  "--domain-type", "appGroupDataContainer", "--domain-identifier", GROUP_ID,
                  "--subdirectory", parent], timeout=120)
        out = p.stderr + p.stdout
        if p.returncode != 0:
            if "7000" in out and "outside the directories" not in out:
                return []      # 上一级文件夹都还没有（旧版 App）
            raise CableError(f"列手机上的 {name}/ 失败：{(p.stderr or p.stdout).strip()[-300:]}")
        return parse_file_list(p.stdout, leaf)

    def list_group_tree(self, name: str) -> list[str]:
        """App Group 容器里一个文件夹下所有文件的相对路径（含子文件夹里的，用 / 分隔）。文件夹不存在给空列表。
        真机同 list_group_files：列上一级，取以「<文件夹名>/」开头、不是目录的行（devicectl 的表格把整棵树都列出来）。
        真机上子文件夹里的行是否照这样列：未验证。列不出来抛 CableError。"""
        parent, _sep, leaf = name.rpartition("/")
        if self.device["transport"] == "simulator":
            folder = os.path.join(self._sim_container(True), *name.split("/"))
            out = []
            for dirpath, _dirs, files in os.walk(folder):
                rel = os.path.relpath(dirpath, folder)
                out += [n if rel == "." else f"{rel.replace(os.sep, '/')}/{n}" for n in files]
            return sorted(out)
        p = _run(["xcrun", "devicectl", "device", "info", "files", "--device", self.device["id"],
                  "--domain-type", "appGroupDataContainer", "--domain-identifier", GROUP_ID,
                  "--subdirectory", parent], timeout=120)
        out = p.stderr + p.stdout
        if p.returncode != 0:
            if "7000" in out and "outside the directories" not in out:
                return []
            raise CableError(f"列手机上的 {name}/ 失败：{(p.stderr or p.stdout).strip()[-300:]}")
        return parse_file_list(p.stdout, leaf, deep=True)

    def pull_group_file(self, name: str, local_path: str) -> None:
        """App Group 容器里的一个文件拉到 local_path。拉不成抛 CableError。"""
        if self.device["transport"] == "simulator":
            src = os.path.join(self._sim_container(True), *name.split("/"))
            if os.path.islink(src) or not os.path.isfile(src):
                raise CableError(f"手机上没有 {name}")
            shutil.copyfile(src, local_path)
            return
        p = _run(["xcrun", "devicectl", "device", "copy", "from", "--device", self.device["id"],
                  "--source", name, "--destination", local_path,
                  "--domain-type", "appGroupDataContainer", "--domain-identifier", GROUP_ID])
        if p.returncode != 0:
            raise CableError(f"拉手机上的 {name} 失败：{(p.stderr or p.stdout).strip()[-300:]}")
        # 万一 devicectl 把目标当成文件夹、把文件放在里面：挪出来
        inner = os.path.join(local_path, os.path.basename(name))
        if os.path.isdir(local_path) and os.path.isfile(inner):
            tmp = local_path + ".pulled"
            os.replace(inner, tmp)
            os.rmdir(local_path)
            os.replace(tmp, local_path)
        if not os.path.isfile(local_path):
            raise CableError(f"拉手机上的 {name} 后本机没有这个文件")

    def pull_group_dir(self, name: str, local_dir: str) -> None:
        """App Group 容器里的一个文件夹（发件箱、阅读记录）拉到 local_dir。不存在就什么都不拉。"""
        if self.device["transport"] == "simulator":
            for n in (name, LEGACY_DIRS.get(name)):
                src = os.path.join(self._sim_container(True), *(n or "").split("/")) if n else ""
                if src and os.path.isdir(src):
                    shutil.copytree(src, local_dir, dirs_exist_ok=True)
            return
        p = _run(["xcrun", "devicectl", "device", "copy", "from", "--device", self.device["id"],
                  "--source", name, "--destination", local_dir,
                  "--domain-type", "appGroupDataContainer", "--domain-identifier", GROUP_ID])
        out = p.stderr + p.stdout
        # 7000：文件夹不存在，正常。但读不了（不在允许的目录里）也报 7000，那是路径放错了，要说出来
        if p.returncode != 0 and ("7000" not in out or "outside the directories" in out):
            raise CableError(f"读手机上的 {name}/ 失败：{(p.stderr or p.stdout).strip()[-300:]}")


def parse_file_list(table: str, folder: str, deep: bool = False) -> list[str]:
    """devicectl device info files 的表格输出里，「<folder>/<名字>」这样、不是目录（URL Resources 列含 Directory）的行的名字。
    每行第一列是相对 --subdirectory 的路径；名字里有空格的不要。deep=False 时再深一层的也不要（要的文件名都是 16 位 hex 加 .pdf）；
    deep=True 给整棵树（剪藏图片按库内路径放在子文件夹里），名字里带 /。"""
    names = []
    for line in table.splitlines():
        parts = line.split()
        if not parts or not parts[0].startswith(folder + "/") or "Directory" in line:
            continue
        name = parts[0][len(folder) + 1:]
        if name and (deep or "/" not in name):
            names.append(name)
    return sorted(set(names))


# ---------------------------------------------------------------- 打包

def _fold(name: str) -> str:
    """比较文件名用的写法：NFC 规范化再转小写。macOS 的 APFS 不分大小写、也不分 NFC/NFD，
    .EDITS.JSON 和 .edits.json 是同一个文件，跳过规则要按同一个文件认。"""
    import unicodedata
    return unicodedata.normalize("NFC", name).lower()


def _skip(name: str) -> bool:
    # .edits.json：剪藏收下的手机修改记录，只有电脑自己用；.bad-：挪开的坏记录（core/clips.py）
    # 不分大小写（_fold）：/api/v1/ 下载时客户端可以换个大小写写同一个文件
    name = _fold(name)
    return name in (".ds_store", ".edits.json") or name.endswith(SKIP_SUFFIXES) or ".bad-" in name


def deleted_versions(root: str, files: dict) -> dict[str, list[str]]:
    """带给手机的墓碑：{路径: [删掉的各版内容的 SHA-256]}，只放还有墓碑、这次清单里也没有的路径（数量很小）。
    手机上新建、在别的设备上删掉的一篇，手机自己一直等不到「电脑上有了」：手机上那份的指纹在这里，就认定是同一份、
    已经删了（Vault.elsewhereDeleted）。旧版手机不认这一项，照旧。"""
    out: dict[str, list[str]] = {}
    for rel, entries in [kv for folder in clips.CLIP_DIRS for kv in clips.load_edits(root, folder).items()]:
        if rel in files:
            continue
        shas = sorted({h for e in entries if isinstance(e.get("deleted"), list) for h in e["deleted"] if isinstance(h, str)})
        if shas:
            out[rel] = shas
    return out


blob_sha = vault_media.blob_sha_file   # 搬到 core/vault_media.py，这里转出


# 点开头、但要同步给手机的文件夹：.fold-digests（Spark/.fold-digests/<规则 id>.json，折叠组综述，core/fold_digest）
SYNC_DOT_DIRS = {".fold-digests"}


def _skip_dir(name: str, parent: str = "") -> bool:
    # 点开头的文件夹（.cache、整理时留的备份）都不同步；.manifest.json 这类点开头的文件照常同步。不分大小写（同 _skip）。
    # 例外：parent（相对笔记库的上一级）是 Spark 时，SYNC_DOT_DIRS 里的文件夹照常同步（同 api_v1/sandbox、github_sync）
    if _fold(name) in SYNC_DOT_DIRS and _fold(parent) == _fold(vault.SPARK_DIRNAME):
        return False
    return _fold(name) in SKIP_DIRS or name.startswith(".")


def sync_files(root: str):
    """要同步给手机的文件：(相对路径, 完整路径, os.stat 结果)。数据线打包（stage）和 /api/v1/sync/tree 共用这一份规则：
    只要 SYNC_DIRS 下的；跳过 _skip_dir 的文件夹和 _skip 的文件。"""
    for top in SYNC_DIRS:
        base = os.path.join(root, top)
        if not os.path.isdir(base):
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            parent = os.path.relpath(dirpath, root).replace(os.sep, "/")
            dirnames[:] = [d for d in dirnames if not _skip_dir(d, parent)]
            for name in filenames:
                if _skip(name):
                    continue
                src = os.path.join(dirpath, name)
                try:
                    st = os.stat(src)
                except FileNotFoundError:   # 列出来以后刚被移走（或是断了的符号链接）：不算
                    continue
                yield os.path.relpath(src, root).replace(os.sep, "/"), src, st


def is_synced_path(rel: str) -> bool:
    """一个相对路径在不在 sync_files 的范围里（只看写法，不碰磁盘）。/api/v1/ 下载单个文件时用。
    每段按 _fold 比（不分大小写、NFC/NFD）：宁可多拒。文件夹名是不是磁盘上的写法，由调用方另外核对
    （core/api_v1/sync._readable）。"""
    parts = rel.split("/") if isinstance(rel, str) else []
    if len(parts) < 2 or _fold(parts[0]) not in {_fold(d) for d in SYNC_DIRS} or any(not p for p in parts):
        return False
    return not any(_skip_dir(p, "/".join(parts[:i + 1])) for i, p in enumerate(parts[1:-1])) \
        and not _skip(parts[-1]) and parts[-1] not in (".", "..")


def sha_cached(rel: str, src: str, st: os.stat_result, sha_cache: dict) -> str:
    """文件的 blob sha，按 (大小, 修改时刻, inode) 用缓存。
    带上 inode：整篇重写（原子替换）总是新的 inode，修改时间照旧、大小碰巧一样（tools/migrate_times.py
    只换链接里的日期）也会重算指纹。"""
    key = f"{st.st_size}:{st.st_mtime_ns}:{st.st_ino}"
    cached = sha_cache.get(rel)
    sha = cached[1] if cached and cached[0] == key else blob_sha(src)
    sha_cache[rel] = [key, sha]
    return sha


SIDECARS = frozenset({RESULTS, MANIFEST, SUBS_COPY, READLOG_COPY, PREFS_COPY})   # sync_device 每次重新写进 staging 的文件


def _prune_empty_dirs(staging: str) -> None:
    """staging 里删空了的文件夹也删掉（staging 本身留着）。笔记库搬家（分层）以后旧位置的文件都删了，
    空文件夹留着会原样推到手机上，书架上冒出一堆空的老文件夹。从最深的往上删，删不掉（又放进了文件）就算了。"""
    for dirpath, _dirs, _files in os.walk(staging, topdown=False):
        if os.path.normpath(dirpath) == os.path.normpath(staging):
            continue
        try:
            os.rmdir(dirpath)
        except OSError:   # 不空、或者已经没有了
            pass


def stage(root: str, staging: str, sha_cache: dict, removed: Optional[dict] = None) -> dict[str, list]:
    """把要同步的文件硬链接到 staging（同一个盘上不占空间，修改时间也跟原文件一样，
    devicectl 据此跳过没变的），返回 {相对路径: [sha, 大小]}。staging 里多出来的旧文件删掉。
    removed 给了就把删掉的旧文件记进去：{相对路径: blob sha}（sha 算法同清单 files）。见 record_removed。"""
    files: dict[str, list] = {}
    keep: set[str] = set()
    for rel, src, st in sync_files(root):
        sha = sha_cached(rel, src, st, sha_cache)
        files[rel] = [sha, st.st_size]
        keep.add(rel)
        dst = os.path.join(staging, rel)
        try:
            dst_st = os.stat(dst)
            if dst_st.st_ino == st.st_ino:
                continue
            os.remove(dst)
        except FileNotFoundError:
            pass
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        try:
            os.link(src, dst)
        except OSError:
            shutil.copy2(src, dst)
    for dirpath, _dirs, filenames in os.walk(staging):
        for name in filenames:
            rel = os.path.relpath(os.path.join(dirpath, name), staging).replace(os.sep, "/")
            if rel not in keep and rel != RESULTS:   # 清单不放在这里：笔记库拷完了再单独推（见 sync_device）
                full = os.path.join(dirpath, name)
                if removed is not None and rel not in SIDECARS:   # 边车文件每次删了又重写，不算被删
                    try:
                        removed[rel] = blob_sha(full)
                    except OSError:
                        pass
                os.remove(full)
    _prune_empty_dirs(staging)
    for k in [k for k in sha_cache if k not in keep]:
        del sha_cache[k]
    return files


REMOVED_FILE = "cable-removed.json"
REMOVED_KEEP_SECONDS = 60 * 86400   # 删掉的旧路径记 60 天


def _load_removed(path: str) -> dict:
    """读 cable-removed.json 里的 removed 表。读不出来、格式不对都当空表，只记一行 warning，不挡同步。"""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        table = data["removed"]
        if not isinstance(table, dict):
            raise ValueError("removed 不是对象")
        return {p: e for p, e in table.items()
                if isinstance(p, str) and isinstance(e, dict) and isinstance(e.get("sha"), str)
                and isinstance(e.get("at"), (int, float)) and not isinstance(e.get("at"), bool)}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"[cable] warning: {REMOVED_FILE} 读不出来，当作空表：{error}", file=sys.stderr)
        return {}


def record_removed(home: str, newly_removed: dict, files: dict, now: Optional[float] = None) -> dict[str, str]:
    """记下这次从 staging 删掉的旧路径，返回清单要带的 removed：{路径: blob sha}，只含没过期的。
    存在 SPARK_HOME/cable-removed.json：{"version":1,"removed":{路径: {"sha": "...", "at": 秒级时间戳}}}。
    保留 REMOVED_KEEP_SECONDS；过期的每次写入时清掉。路径又出现在 files 里（文件回来了）就从表里去掉。
    手机只靠清单对比删除，错过旧清单的手机（App 没开着）靠这张表也能删旧路径。now 供测试注入。"""
    now = time.time() if now is None else now
    path = os.path.join(home, REMOVED_FILE)
    table = _load_removed(path)
    before = json.dumps(table, sort_keys=True)
    for rel, sha in newly_removed.items():
        table[rel] = {"sha": sha, "at": int(now)}
    table = {p: e for p, e in table.items() if p not in files and now - e["at"] <= REMOVED_KEEP_SECONDS}
    if json.dumps(table, sort_keys=True) != before:
        try:
            atomic.write_json(path, {"version": 1, "removed": table})
        except OSError as error:
            print(f"[cable] warning: {REMOVED_FILE} 写不进去：{error}", file=sys.stderr)
    return {p: e["sha"] for p, e in table.items()}


# ---------------------------------------------------------------- 手机发来的任务

class TaskBook:
    """手机发件箱里的任务：收到过哪些、各自什么状态。存在 ~/.spark/cable-tasks.json。

    记录怎么变小（tidy）：
    - 做完（done）的任务，任务内容只留 DONE_TASK_KEEP 那几项。没成功的整份留着：那是没进笔记库的内容。
    - 整条记录只在三件事都成立时收掉：交这个任务的那台手机在 task-release.json 里说它用不着了；
      记录是 done 或 failed；这次拉回来的发件箱里没有它。只看这三样，不看时间、不看条数。
      手机还要拿结果确认自己的修改到了电脑（PendingEdits.reconcile），所以得手机自己说放手。
      收掉的只留一个记号（state: released，几十个字节）：不再带回手机，但这个 id 以后再出现在发件箱里
      （比如手机从旧备份恢复）不会被当成新任务再跑一遍。
      旧记录没记是哪台手机交的（加 device 之前收的）：哪台手机说放手都收，其余两条照旧。
      这些都是 11 月的旧任务，手机早已对账完；不收的话每次同步都带回手机，手机上删了又冒出来。
      旧版 App 不写 task-release.json：它交的记录一直留着（已经去掉正文）。"""

    def __init__(self):
        self.path = os.path.join(_spark_home(), "cable-tasks.json")
        self.lock = threading.Lock()
        try:
            with open(self.path, encoding="utf-8") as f:
                self.tasks: dict[str, dict] = json.load(f)
        except (OSError, ValueError):
            self.tasks = {}
        # 最近一次整个同步收手机论文 PDF 的结果：{库内路径: {state, text}}，带回手机（receive_pdfs）。
        # 不存盘：手机没确认前每次同步都会再交一遍，下一次同步重新算
        self.pdfs: dict[str, dict] = {}
        self.pdf_error = ""     # 这次没拉成手机的 pdfs/：原因带回手机
        # 同上，手机交来的剪藏图片：{库内路径: {state: done/rejected/failed, text}}。每次同步重新算，不存盘
        self.attachments: dict[str, dict] = {}
        self.attachment_error = ""
        # 还记着「正在跑」的是上次 Spark 退出时断掉的：重新排队，已经做完的那些条会跳过
        for t in self.tasks.values():
            if t.get("state") == "running":
                t.update(state="waiting", text="Spark 重启过，下次同步时接着跑")

    def save(self) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        atomic.write_json(self.path, self.tasks, indent=2)

    def receive(self, folder: str, device: str = "") -> int:
        """读拉回来的发件箱，新任务记成「等电脑接手」，不合规的直接记失败。返回新收到几个。"""
        return self.receive_seen(folder, device)[0]

    def receive_seen(self, folder: str, device: str = "") -> tuple[int, set[str]]:
        """同 receive，再返回这次发件箱里有哪些任务 id（按文件名和文件内容两样认：读不出来的文件也算在）。
        device：交任务的那台手机（_device_key），记在新收的记录上。"""
        new = 0
        items = []
        seen: set[str] = set()
        for name in os.listdir(folder) if os.path.isdir(folder) else []:
            if not name.endswith(".json"):
                continue
            stem = name[:-len(".json")]
            seen.add(stem[:-len(".sync")] if stem.endswith(".sync") else stem)
            try:
                with open(os.path.join(folder, name), encoding="utf-8") as f:
                    item = json.load(f)
            except (OSError, ValueError):
                continue
            if isinstance(item, dict):
                items.append(item)
                seen.add(str(item.get("id") or "")[:64])
        # 按手机上改的先后收（edited_at，没有再按放进发件箱的时间），不按文件名（文件名是随机的 UUID）
        for item in sorted(items, key=_item_order):
            tid = str(item.get("id") or "")[:64]
            if not tid or not tid.replace("-", "").isalnum():
                continue
            with self.lock:
                if tid in self.tasks:
                    continue
                entry = {"title": str(item.get("title") or "")[:200], "received_at": time.time(),
                         "updated_at": time.time(), "created_at": str(item.get("created_at") or "")[:40]}
                if device:
                    entry["device"] = device
                try:
                    entry["task"] = remote_tasks.parse_task(item.get("task"))
                    entry.update(state="waiting", text="等电脑接手")
                except remote_tasks.TaskError as e:
                    # gone：写的是搬家时进了废纸篓的文件夹（别名表的 trashed），跟 api_v1 一样回 gone
                    entry.update(state="failed", text=f"任务内容有问题：{e}", kind="gone" if e.kind == "gone" else "rejected")
                self.tasks[tid] = entry
                new += 1
        if new:
            with self.lock:
                self.save()
        return new, seen

    def update(self, tid: str, state: str, text: str, **extra) -> None:
        with self.lock:
            self.tasks[tid].update(state=state, text=text, updated_at=time.time(), **extra)
            if state == "done":
                _slim(self.tasks[tid])
            self.save()

    def tidy(self, released: list[str], device: str, in_outbox: set[str]) -> int:
        """做完的任务去掉正文；手机说用不着了的记录收成一个记号（条件见类说明）。返回收了几条。
        released：这台手机 task-release.json 里列的任务 id；device：这台手机；in_outbox：这次拉回来的发件箱里有的 id。"""
        with self.lock:
            changed = False
            for t in self.tasks.values():
                if t.get("state") == "done" and _slim(t):
                    changed = True
            drop = [tid for tid in released
                    if device and tid not in in_outbox and tid in self.tasks
                    # 没记是哪台手机交的（加 device 之前的旧记录）：哪台手机说放手都收，不然永远带回手机、删了又冒出来
                    and self.tasks[tid].get("device") in (device, None)
                    and self.tasks[tid].get("state") in ("done", "failed")]
            for tid in drop:
                self.tasks[tid] = {"state": "released", "device": device, "updated_at": time.time()}
            if changed or drop:
                self.save()
            return len(drop)

    def results(self) -> dict:
        """带回手机的：每个任务的状态和说明（不带任务参数）。"""
        with self.lock:
            return {"generated_at": time.time(), "tasks": {
                # type：手机分得清哪些是要电脑做的任务、哪些只是把手机上做好的内容同步过来；
                # applied_sha：存进笔记库的那一版的 blob sha，手机拿它认出自己的修改到了（电脑可能接回了时间行，跟手机那份不一样）
                tid: {k: t.get(k) for k in PROGRESS_KEYS} | {"type": (t.get("task") or {}).get("type")}
                | ({"applied_sha": t["applied_sha"]} if t.get("applied_sha") else {})
                # kind：失败的是哪种（conflict 两边都改过 / gone 电脑上没有了 / rejected 电脑收不了），手机按它说清楚
                | ({"kind": t.get("kind") or "rejected"} if t.get("state") == "failed" else {})
                for tid, t in self.tasks.items() if t.get("state") != "released"}} \
                | ({"pdfs": dict(self.pdfs)} if self.pdfs else {}) \
                | ({"pdf_error": self.pdf_error} if self.pdf_error else {}) \
                | ({"attachments": dict(self.attachments)} if self.attachments else {}) \
                | ({"attachment_error": self.attachment_error} if self.attachment_error else {})

    def waiting(self) -> list[str]:
        """等着的任务，按手机上改的先后（同一篇的修改、删除不会颠倒）。"""
        with self.lock:
            rows = [(tid, t) for tid, t in self.tasks.items() if t.get("state") == "waiting"]
        return [tid for tid, _t in sorted(rows, key=lambda r: _entry_order(r[0], r[1]))]


def _slim(entry: dict) -> bool:
    """任务内容只留 DONE_TASK_KEEP 那几项。返回改了没有。"""
    task = entry.get("task")
    if not isinstance(task, dict) or all(k in DONE_TASK_KEEP for k in task):
        return False
    entry["task"] = {k: task[k] for k in DONE_TASK_KEEP if k in task}
    return True


def _device_key(device: Optional[dict]) -> str:
    """记在任务记录上的「哪台手机」：udid（重新配对也不变），没有再用 id。"""
    return str((device or {}).get("udid") or (device or {}).get("id") or "")


def _read_release(folder: str) -> list[str]:
    """拉回来的 readlog/ 里手机写的 task-release.json：{"version": 1, "released": [任务 id]}。没有、格式不对给空列表。"""
    try:
        with open(os.path.join(folder, TASK_RELEASE), encoding="utf-8") as f:
            obj = json.load(f)
    except (OSError, ValueError):
        return []
    ids = obj.get("released") if isinstance(obj, dict) and obj.get("version") == 1 else None
    return [x for x in ids if isinstance(x, str)] if isinstance(ids, list) else []


def _created_ms(created: str) -> int:
    try:
        return int(datetime.fromisoformat(str(created).replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return 0


def _item_order(item: dict) -> tuple:
    task = item.get("task") if isinstance(item.get("task"), dict) else {}
    at = task.get("edited_at") if isinstance(task.get("edited_at"), int) else _created_ms(item.get("created_at") or "")
    return (at, str(item.get("created_at") or ""), str(item.get("id") or ""))


def _entry_order(tid: str, t: dict) -> tuple:
    task = t.get("task") or {}
    at = task.get("edited_at") if isinstance(task.get("edited_at"), int) else _created_ms(t.get("created_at") or "")
    return (at or int(float(t.get("received_at") or 0) * 1000), t.get("created_at") or "", tid)


class _LocalProgress:
    """remote_tasks.Runner 要的进度对象：写进任务记录，不写 GitHub。
    跑的过程中隔 PROGRESS_PUSH_SECONDS 把进度推给手机（还连着的话），手机上能看到跑到第几条了。"""

    def __init__(self, book: TaskBook, tid: str, push: Optional[Callable[[], None]] = None):
        self.book, self.tid, self.push = book, tid, push
        self.comment_id = 0
        self._pushed = 0.0
        self._pushing = threading.Lock()
        self._thread: Optional[threading.Thread] = None

    def update(self, text: str, *, force: bool = False, **extra) -> None:
        self.book.update(self.tid, "running", text, **{k: v for k, v in extra.items() if k in PROGRESS_KEYS})
        now = time.time()
        if self.push is None or now - self._pushed < PROGRESS_PUSH_SECONDS or not self._pushing.acquire(blocking=False):
            return
        self._pushed = now

        def run() -> None:
            try:
                self.push()
            finally:
                self._pushing.release()

        self._thread = threading.Thread(target=run, daemon=True, name="spark-cable-progress")
        self._thread.start()

    def settle(self) -> None:
        """等还在路上的进度推送走完，结束时那次推送才是最后一次。手机断了就不等了。"""
        if self._thread:
            self._thread.join(timeout=PUSH_WAIT_SECONDS)


def _merge_readlog(folder: str) -> int:
    """拉回来的手机阅读记录（一行一条 JSON）并进电脑这边的阅读记录，返回新增几条。"""
    events = []
    for name in os.listdir(folder) if os.path.isdir(folder) else []:
        if name.endswith(".jsonl"):
            with open(os.path.join(folder, name), encoding="utf-8", errors="replace") as f:
                events.extend(readlog_events(f))
    return readlog.merge(events)


def readlog_events(lines) -> list:
    """手机阅读记录的一行一条 JSON → 记录列表。解不开的行跳过；字段由 readlog.merge 再挑。
    数据线（_merge_readlog）和 /api/v1/sync/readlog 共用。"""
    events = []
    for line in lines:
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    return events


def export_subscriptions(root: str) -> list[dict]:
    """给手机的订阅列表：文件夹换成相对笔记库的路径，笔记库外面的留空（手机上写不到那里）。"""
    from core import subscriptions_store as store
    root = os.path.realpath(root)
    out = []
    for s in store.list_all():
        folder = os.path.realpath(s.get("folder") or "")
        inside = bool(s.get("folder")) and os.path.commonpath([folder, root]) == root
        out.append({k: s.get(k) for k in ("id", "name", "url", "kind", "source_type", "category")}
                   | {"skip_shorts": bool(s.get("skip_shorts"))}
                   | {"folder": os.path.relpath(folder, root).replace(os.sep, "/") if inside else "",
                      "ignored_ids": list(s.get("ignored_ids") or [])})
    return out


def _keep_prefs(folder: str) -> bool:
    """手机的阅读设置（{"prefs": {...}, "at": 秒}）比电脑存着的新就换上，返回换了没有。
    电脑只是转手：iPhone 上改的，下次接 iPad 时带过去（手机端见 apps/mobile-ios/Spark/DeviceSync.swift）。"""
    try:
        with open(os.path.join(folder, PREFS), encoding="utf-8") as f:
            new = json.load(f)
    except (OSError, ValueError):
        return False
    return keep_prefs(new)


PREFS_MAX_CHARS = 4096
_PREFS_LOCK = threading.Lock()


def _prefs_path() -> str:
    return os.path.join(_spark_home(), "device-prefs.json")


def keep_prefs(new) -> bool:
    """阅读设置谁后改用谁的：{"prefs": {...}, "at": 秒} 比电脑存着的新（at 更大）就换上，返回换了没有。
    格式不对、太长（JSON 超过 PREFS_MAX_CHARS 字）不收。数据线（_keep_prefs）和 /api/v1/sync/prefs 共用这一条规则。"""
    try:
        at = float(new["at"])
    except (ValueError, KeyError, TypeError):
        return False
    if not isinstance(new.get("prefs"), dict) or len(json.dumps(new)) > PREFS_MAX_CHARS or at != at:
        return False
    path = _prefs_path()
    with _PREFS_LOCK:
        try:
            with open(path, encoding="utf-8") as f:
                if float(json.load(f).get("at", 0)) >= at:
                    return False
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        os.makedirs(os.path.dirname(path), exist_ok=True)
        atomic.write_json(path, {"prefs": new["prefs"], "at": at})
    return True


def load_prefs() -> Optional[dict]:
    """电脑存着的那份阅读设置（各设备里最后改的）：{"prefs": {...}, "at": 秒}。没有、坏了给 None。"""
    try:
        with open(_prefs_path(), encoding="utf-8") as f:
            obj = json.load(f)
        if isinstance(obj, dict) and isinstance(obj.get("prefs"), dict):
            return {"prefs": obj["prefs"], "at": float(obj.get("at", 0))}
    except (OSError, ValueError, TypeError):
        pass
    return None


# ---------------------------------------------------------------- 手机本地收录的论文 PDF

class PdfRejected(ValueError):
    pass


def _sha256_file(path: str) -> tuple[str, bytes]:
    """(整份内容的 SHA-256, 开头 5 个字节)。一块一块读，50MB 的文件也不整份进内存。"""
    h = hashlib.sha256()
    head = b""
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            if len(head) < 5:
                head = (head + chunk)[:5]
            h.update(chunk)
    return h.hexdigest(), head


def _existing(full: str) -> str:
    """电脑上目标位置现在是什么：none 没有 / file 普通文件 / other 符号链接、文件夹之类。"""
    if not os.path.lexists(full):
        return "none"
    return "file" if os.path.isfile(full) and not os.path.islink(full) else "other"


def _pdf_target(root: str, key: str) -> str:
    """key 在笔记库里的位置。路径不合规、attachments/ 指到笔记库外面都抛 PdfRejected。不建文件夹。"""
    if not clips.pdf_path_ok(key):
        raise PdfRejected("路径不对：只收 Spark/论文/attachments/ 下 16 位小写十六进制加 .pdf 的文件")
    full = os.path.join(root, *key.split("/"))
    real_root = os.path.realpath(root)
    # realpath 对还不存在的部分照字面接上，建文件夹之前就能看出有没有经符号链接指到外面
    if os.path.commonpath([os.path.realpath(os.path.dirname(full)), real_root]) != real_root:
        raise PdfRejected("attachments/ 指到了笔记库外面，不写")
    return full


def receive_pdf(root: str, key: str, src: str) -> str:
    """收下手机交来的一份论文 PDF 原件 src，放到笔记库的 key（Spark/论文/attachments/<16 位 hex>.pdf）。
    校验：路径合规（clips.pdf_path_ok）、不经符号链接指到笔记库外面、是普通文件、不超过 sources.PDF_MAX_BYTES、
    以 %PDF- 开头、内容 SHA-256 前 16 位等于文件名（本地 PDF 按内容命名，同手机 Paper.pdfName(data:)、电脑 papers.pdf_name）。
    电脑上已有同名的普通文件：文件名就是内容哈希，同名即已有，算收下，不重写也不覆盖。同名的不是普通文件：报错，不动它。
    不合规抛 PdfRejected，什么都不写。返回给人看的一句话。"""
    full = _pdf_target(root, key)
    if os.path.islink(src) or not os.path.isfile(src):
        raise PdfRejected("不是普通文件")
    size = os.path.getsize(src)
    if size > sources.PDF_MAX_BYTES:
        raise PdfRejected(f"超过 {sources.PDF_MAX_BYTES // (1024 * 1024)}MB 上限")
    digest, head = _sha256_file(src)
    if head != b"%PDF-":
        raise PdfRejected("内容不是 PDF（开头不是 %PDF-）")
    name = key.rsplit("/", 1)[1][:-len(".pdf")]
    if digest[:16] != name:
        raise PdfRejected("内容跟文件名对不上（SHA-256 前 16 位不同），可能没传完")
    have = _existing(full)
    if have == "file":
        return "电脑上已经有了"
    if have == "other":
        raise PdfRejected("电脑上同名的不是普通文件，没动它")
    os.makedirs(os.path.dirname(full), exist_ok=True)
    if atomic.copy_new(src, full):
        return "收下了"
    if _existing(full) == "file":   # 拷的过程中别人先放上了同名文件：同名即已有
        return "电脑上已经有了"
    raise PdfRejected("电脑上同名的不是普通文件，没动它")


def receive_pdfs(tr, book: TaskBook, root: str) -> tuple[int, int]:
    """整个同步时收手机 App Group 容器 pdfs/ 里待交的论文 PDF，结果记进 book.pdfs 带回手机。
    先列文件名：路径不合规的记失败、不拉；电脑上已有同名普通文件的直接记收下、不拉（文件名就是内容哈希）；
    剩下的一份一份拉回来校验、收下（receive_pdf）。手机按清单里出现了这个文件才放手（Vault.keepGenerated → PDFOutbox），
    没收下的下次同步再来。列目录出错：这次一份都不拉，原因记进 pdf_error，同步照常往下走。
    拉某一份出错只记那一份。返回 (收下几份, 没收下几份)。
    分两步：_fetch_pdfs 从手机拉到临时目录（不拿同步锁），_apply_pdfs 写进笔记库（sync_device 拿着同步锁调）。
    这里两步连着调、不拿锁。只给测试用，生产代码别调：写笔记库不拿同步锁。"""
    with tempfile.TemporaryDirectory() as tmp:
        plan = _fetch_pdfs(tr, book, root, tmp)
        return _apply_pdfs(plan, book, root)


def _fetch_pdfs(tr, book: TaskBook, root: str, tmp: str) -> Optional[list[tuple[str, str, str]]]:
    """receive_pdfs 的第一步：列手机上的 pdfs/、把要收的拉进 tmp。只读笔记库（看路径、看同名文件在不在），不写。
    在同步锁外调：拉文件是 USB / Wi-Fi 传输，可能很慢。
    要收的全部先拉进 tmp，再一起交给 _apply_pdfs 写进笔记库：tmp 里会同时放着 N 份 PDF，大约 N × 50 MB。
    50 MB 是 sources.PDF_MAX_BYTES，到 receive_pdf 才查；拉的时候不查大小，超过的也会先拉进来。
    返回 [(库内路径, 结果, 值)]，按文件名排好：结果是 have（电脑上已有）/ pulled（值是拉回来的临时文件）/
    failed（值是带回手机的说明）。返回 None：不碰 book.pdfs（传输层不支持），或者列目录出错（已记进 book）。"""
    if not (hasattr(tr, "list_group_files") and hasattr(tr, "pull_group_file")):
        return None
    _STATE["phase"] = "看手机上待交的论文 PDF"
    try:
        listed = tr.list_group_files(PDF_OUTBOX)
    except CableError as e:
        book.pdfs, book.pdf_error = {}, f"没列出手机上的论文 PDF：{e}"
        return None
    # 点开头的是手机正在拷的临时文件（.<名字>.partial），不算
    names = sorted(n for n in set(listed) if n and not n.startswith("."))
    plan: list[tuple[str, str, str]] = []
    for i, name in enumerate(names, 1):
        key = f"{clips.PAPERS_DIR}/attachments/{name}"
        try:
            full = _pdf_target(root, key)
            have = _existing(full)
            if have == "file":
                plan.append((key, "have", ""))
                continue
            if have == "other":
                raise PdfRejected("电脑上同名的不是普通文件，没动它")
            _STATE["phase"] = f"收手机上的论文 PDF（{i}/{len(names)}）"
            src = os.path.join(tmp, name)
            tr.pull_group_file(f"{PDF_OUTBOX}/{name}", src)
            plan.append((key, "pulled", src))
        except PdfRejected as e:
            plan.append((key, "failed", f"没收下：{e}"))
        except CableError as e:
            plan.append((key, "failed", f"没拉成：{e}"))
        except OSError as e:
            plan.append((key, "failed", f"没收下：写文件出错：{e}"))
    return plan


def _apply_pdfs(plan: Optional[list[tuple[str, str, str]]], book: TaskBook, root: str) -> tuple[int, int]:
    """receive_pdfs 的第二步：把拉回来的 PDF 校验后写进笔记库（receive_pdf 在这里重新查路径和同名文件），
    结果记进 book.pdfs。sync_device 拿着同步锁调。plan 是 None 时什么都不做，返回 (0, 0)。"""
    if plan is None:
        return 0, 0
    out: dict[str, dict] = {}
    ok = bad = 0
    for key, kind, value in plan:
        if kind == "failed":
            out[key] = {"state": "failed", "text": value}
            bad += 1
            continue
        if kind == "have":
            # 拉的那一步看到电脑上已有；拿到锁以后再看一眼。这期间被移走了：这次没拉，记没拉成，手机下次再交
            if _existing(os.path.join(root, *key.split("/"))) == "file":
                out[key] = {"state": "done", "text": "电脑上已经有了"}
                ok += 1
            else:
                out[key] = {"state": "failed", "text": "没拉成：电脑上的同名文件刚被移走，下次同步再收"}
                bad += 1
            continue
        try:
            try:
                out[key] = {"state": "done", "text": receive_pdf(root, key, value)}
                ok += 1
            finally:
                if os.path.lexists(value):
                    os.remove(value)      # 拉回来的临时副本，收下的已经拷进笔记库了
        except PdfRejected as e:
            out[key] = {"state": "failed", "text": f"没收下：{e}"}
            bad += 1
        except OSError as e:
            out[key] = {"state": "failed", "text": f"没收下：写文件出错：{e}"}
            bad += 1
    book.pdfs, book.pdf_error = out, ""
    return ok, bad


# ---------------------------------------------------------------- 手机收剪藏时下到的图片

class AttachmentRejected(ValueError):
    """明确拒收：手机删副本，不重交。只用于图片本身或路径写法不对、或电脑上删过这张图。"""


class AttachmentFailed(ValueError):
    """这次没收成：说的是电脑当时的状态（没有剪藏引用、attachments/ 不对），手机留着，下次再交。"""


_RE_ATT_KEY = re.compile(rf"^{re.escape(clips.CLIPS_DIR)}/attachments/[0-9a-f]{{16}}\.(?:jpg|png|gif|webp)\Z")
_ATT_MAGIC = {"jpg": lambda h: h[:3] == b"\xff\xd8\xff", "png": lambda h: h[:4] == b"\x89PNG",
              "gif": lambda h: h[:4] == b"GIF8", "webp": lambda h: h[:4] == b"RIFF" and h[8:12] == b"WEBP"}
BAD_IMAGES_DIR = "cable-bad-images"            # SPARK_HOME 下：被手机的好图换掉的电脑上的坏图


def _att_target(root: str, key: str) -> str:
    """key 在笔记库里的位置。路径写法不对抛 AttachmentRejected；attachments/ 指到笔记库外面抛 AttachmentFailed。不建文件夹。"""
    if not isinstance(key, str) or not _RE_ATT_KEY.match(key):
        raise AttachmentRejected("路径不对：只收 Spark/剪藏/attachments/ 下 16 位小写十六进制加 jpg/png/gif/webp 的文件")
    full = os.path.join(root, *key.split("/"))
    real_root = os.path.realpath(root)
    if os.path.commonpath([os.path.realpath(os.path.dirname(full)), real_root]) != real_root:
        raise AttachmentFailed("电脑上 attachments/ 指到了笔记库外面，不写")
    return full


def _att_good(path: str, ext: str) -> bool:
    """这个文件是不是一张好图：普通文件、大于 0 字节、文件头跟扩展名一致。"""
    try:
        if os.path.islink(path) or not os.path.isfile(path) or os.path.getsize(path) == 0:
            return False
        with open(path, "rb") as f:
            return _ATT_MAGIC[ext](f.read(12))
    except OSError:
        return False


def _clip_image_refs(root: str) -> set[str]:
    """Spark/剪藏/*.md 正文里引用的 attachments/<名>。读不出来的文章跳过。"""
    folder = os.path.join(root, *clips.CLIPS_DIR.split("/"))
    refs: set[str] = set()
    try:
        names = os.listdir(folder)
    except OSError:
        return refs
    for n in names:
        path = os.path.join(folder, n)
        if not n.endswith(".md") or os.path.islink(path) or not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                refs.update(clips._RE_ATTACHMENT_REF.findall(f.read()))
        except OSError:
            continue
    return refs


def _removed_paths(now: Optional[float] = None) -> set[str]:
    """电脑清单 removed 里还没过期的路径（Mac 上删过的）。"""
    now = time.time() if now is None else now
    table = _load_removed(os.path.join(_spark_home(), REMOVED_FILE))
    return {p for p, e in table.items() if now - e["at"] <= REMOVED_KEEP_SECONDS}


def _att_precheck(root: str, key: str, refs: set[str], removed: set[str]) -> str:
    """不看手机那份内容能做的检查。返回：
    have：电脑上已有同名的好图（不覆盖）；want：电脑上没有，要收；replace：电脑上有同名的坏图（空的、文件头不对，比如防盗链的 HTML 页），
    要看手机这份好不好，好就换。
    抛 AttachmentRejected：路径写法不对、在 removed 里。抛 AttachmentFailed：attachments/ 指到库外、同名的不是普通文件、没有剪藏引用。"""
    full = _att_target(root, key)
    have = _existing(full)
    if have == "other":
        raise AttachmentFailed("电脑上同名的不是普通文件，没动它")
    if have == "file" and _att_good(full, key.rsplit(".", 1)[1]):
        return "have"
    if key in removed:
        raise AttachmentRejected("这张图在电脑上删过，不收")
    if key[len(clips.CLIPS_DIR) + 1:] not in refs:
        raise AttachmentFailed("电脑上没有剪藏引用这张图，等剪藏同步过来再收")
    return "replace" if have == "file" else "want"


def _move_bad_image(full: str) -> None:
    """电脑上的坏图移到 SPARK_HOME/cable-bad-images/<时间戳>_<原名>，不删。"""
    folder = os.path.join(_spark_home(), BAD_IMAGES_DIR)
    os.makedirs(folder, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = os.path.join(folder, f"{stamp}_{os.path.basename(full)}")
    n = 1
    while os.path.lexists(dest):
        n += 1
        dest = os.path.join(folder, f"{stamp}-{n}_{os.path.basename(full)}")
    shutil.move(full, dest)


def receive_attachment(root: str, key: str, src: str, refs: Optional[set[str]] = None,
                       removed: Optional[set[str]] = None) -> str:
    """收下手机交来的一张剪藏图片 src，放到笔记库的 key（Spark/剪藏/attachments/<16 位 hex>.<扩展名>）。
    校验：路径合规、不经符号链接指到笔记库外面、是普通文件、大于 0 字节且不超过 ATT_MAX_FILE、文件头跟扩展名对得上、
    电脑上至少一篇 Spark/剪藏/*.md 引用它、电脑清单 removed 里没有它。文件名是原图地址的 sha1，不是内容哈希，所以不比内容。
    电脑上已有同名的好图：算收下，不覆盖。电脑上同名的是坏图：手机这份好就换（坏图先移到 cable-bad-images/，新文件写临时文件后 os.replace）。
    手机这份不合规抛 AttachmentRejected；电脑状态不允许抛 AttachmentFailed；什么都不写。返回给人看的一句话。"""
    refs = _clip_image_refs(root) if refs is None else refs
    removed = _removed_paths() if removed is None else removed
    state = _att_precheck(root, key, refs, removed)
    if state == "have":
        return "电脑上已经有了"
    full = _att_target(root, key)
    ext = key.rsplit(".", 1)[1]
    if os.path.islink(src) or not os.path.isfile(src):
        raise AttachmentRejected("不是普通文件")
    size = os.path.getsize(src)
    if size == 0:
        raise AttachmentRejected("文件是空的")
    if size > ATT_MAX_FILE:
        raise AttachmentRejected(f"超过 {ATT_MAX_FILE // (1024 * 1024)}MB 上限")
    if not _att_good(src, ext):
        raise AttachmentRejected("内容跟扩展名对不上（文件头不是这种图片）")
    os.makedirs(os.path.dirname(full), exist_ok=True)
    if state == "want":
        if atomic.copy_new(src, full):
            return "收下了"
        if _existing(full) == "file" and _att_good(full, ext):   # 拷的过程中别人先放上了同名好图
            return "电脑上已经有了"
        raise AttachmentFailed("电脑上同名文件刚出现，下次同步再看")
    # replace：先把新文件写成同目录的临时文件，再移走坏图、os.replace 放上去
    tmp = f"{full}.{uuid.uuid4().hex}.tmp"
    try:
        with open(src, "rb") as fin, open(tmp, "xb") as fout:
            shutil.copyfileobj(fin, fout)
            fout.flush()
            os.fsync(fout.fileno())
        if _existing(full) == "file" and not _att_good(full, ext):
            _move_bad_image(full)
        elif _existing(full) != "none":
            raise AttachmentFailed("电脑上同名文件刚变了，下次同步再看")
        os.replace(tmp, full)
    finally:
        if os.path.lexists(tmp):
            os.remove(tmp)
    return "换掉了电脑上的坏图"


def receive_attachments(tr, book: TaskBook, root: str) -> tuple[int, int]:
    """整个同步时收手机 App Group 容器 outbox-attachments/ 下待交的剪藏图片，结果记进 book.attachments 带回手机。
    只给测试用，生产代码别调：写笔记库不拿同步锁。返回 (收下几份, 没收下几份)。"""
    with tempfile.TemporaryDirectory() as tmp:
        plan = _fetch_attachments(tr, book, root, tmp)
        return _apply_attachments(plan, book, root)


def _fetch_attachments(tr, book: TaskBook, root: str, tmp: str) -> Optional[list[tuple[str, str, str]]]:
    """第一步：列手机上的 outbox-attachments/（含子文件夹）、把要收的拉进 tmp。只读笔记库，不写。在同步锁外调。
    点开头的文件（.<名>.partial，手机正在拷）跳过，不进回执。手机没有待交的图：不扫剪藏。
    路径写法不对、在 removed 里：记 rejected，不拉。没有剪藏引用、attachments/ 不对、同名不是普通文件：记 failed，不拉。
    电脑上已有同名好图：记 have，不拉。
    拉取次数最多 ATT_MAX_COUNT 次（拉失败的也算），拉回来的共 ATT_MAX_TOTAL 字节。到了上限，后面要拉的直接记 failed，不再拉。
    返回 [(库内路径, 结果, 值)]：结果是 have / pulled（值是临时文件）/ rejected / failed（值是说明）。
    返回 None：不碰 book.attachments（传输层不支持），或列目录出错（已记进 book）。"""
    if not (hasattr(tr, "list_group_tree") and hasattr(tr, "pull_group_file")):
        return None
    _STATE["phase"] = "看手机上待交的剪藏图片"
    try:
        listed = tr.list_group_tree(ATT_OUTBOX)
    except CableError as e:
        book.attachments, book.attachment_error = {}, f"没列出手机上的剪藏图片：{e}"
        return None
    names = sorted(n for n in set(listed) if n and not n.rsplit("/", 1)[-1].startswith("."))
    if not names:
        return []
    refs, removed = _clip_image_refs(root), _removed_paths()
    plan: list[tuple[str, str, str]] = []
    pulls = total = 0
    full = False       # 拉回来的已经到了 ATT_MAX_TOTAL
    for i, key in enumerate(names, 1):
        try:
            if _att_precheck(root, key, refs, removed) == "have":
                plan.append((key, "have", ""))
                continue
            if pulls >= ATT_MAX_COUNT:
                plan.append((key, "failed", f"这次已经拉了 {ATT_MAX_COUNT} 份，下次同步再交"))
                continue
            if full:
                plan.append((key, "failed", f"这次已经收了 {ATT_MAX_TOTAL // (1024 * 1024)}MB，下次同步再交"))
                continue
            _STATE["phase"] = f"收手机上的剪藏图片（{i}/{len(names)}）"
            pulls += 1
            src = os.path.join(tmp, f"{i}.img")
            tr.pull_group_file(f"{ATT_OUTBOX}/{key}", src)
            size = os.path.getsize(src)
            if size > ATT_MAX_FILE:
                os.remove(src)
                raise AttachmentRejected(f"超过 {ATT_MAX_FILE // (1024 * 1024)}MB 上限")
            if total + size > ATT_MAX_TOTAL:
                os.remove(src)
                full = True
                plan.append((key, "failed", f"这次已经收了 {ATT_MAX_TOTAL // (1024 * 1024)}MB，下次同步再交"))
                continue
            total += size
            full = total >= ATT_MAX_TOTAL
            plan.append((key, "pulled", src))
        except AttachmentRejected as e:
            plan.append((key, "rejected", f"没收下：{e}"))
        except AttachmentFailed as e:
            plan.append((key, "failed", f"没收下：{e}"))
        except CableError as e:
            plan.append((key, "failed", f"没拉成：{e}"))
        except OSError as e:
            plan.append((key, "failed", f"没收下：写文件出错：{e}"))
    return plan


def _apply_attachments(plan: Optional[list[tuple[str, str, str]]], book: TaskBook, root: str) -> tuple[int, int]:
    """第二步：校验后写进笔记库（receive_attachment 在这里重新查路径、引用、removed、同名文件），
    结果记进 book.attachments。sync_device 拿着同步锁调。plan 是 None 时什么都不做，返回 (0, 0)。"""
    if plan is None:
        return 0, 0
    out: dict[str, dict] = {}
    ok = bad = 0
    pulled = any(kind == "pulled" for _k, kind, _v in plan)
    refs = _clip_image_refs(root) if pulled else set()
    removed = _removed_paths() if pulled else set()
    for key, kind, value in plan:
        if kind in ("failed", "rejected"):
            out[key] = {"state": kind, "text": value}
            bad += 1
            continue
        if kind == "have":
            full = os.path.join(root, *key.split("/"))
            if _existing(full) == "file" and _att_good(full, key.rsplit(".", 1)[1]):
                out[key] = {"state": "done", "text": "电脑上已经有了"}
                ok += 1
            else:
                out[key] = {"state": "failed", "text": "没拉成：电脑上的同名文件刚被移走，下次同步再收"}
                bad += 1
            continue
        try:
            try:
                out[key] = {"state": "done", "text": receive_attachment(root, key, value, refs, removed)}
                ok += 1
            finally:
                if os.path.lexists(value):
                    os.remove(value)
        except AttachmentRejected as e:
            out[key] = {"state": "rejected", "text": f"没收下：{e}"}
            bad += 1
        except AttachmentFailed as e:
            out[key] = {"state": "failed", "text": f"没收下：{e}"}
            bad += 1
        except OSError as e:
            out[key] = {"state": "failed", "text": f"没收下：写文件出错：{e}"}
            bad += 1
    book.attachments, book.attachment_error = out, ""
    return ok, bad


# ---------------------------------------------------------------- 设备入口的连接信息（E1）

# 每种情况给日志的一句话。都不含令牌
SERVER_LINK_NOTES = {
    "off": "设备入口没开，没给手机发连接信息",
    "no_cert": "设备入口的证书还没生成（开了设备入口要重启 Spark），没给手机发连接信息",
    "no_token": "设备入口的令牌还没生成（开了设备入口要重启 Spark），没给手机发连接信息",
    "bad_cert": "设备入口的证书读不出来，没给手机发连接信息",
    "bad_port": "环境变量 SPARK_DEVICE_PORT 不是整数，没给手机发连接信息",
}
_LINK_NOTE: dict = {"last": ""}


def _note_link(msg: str) -> None:
    """连接信息的日志：跟上一句一样就不再记（插着数据线每 10 分钟同步一次，不刷屏）。"""
    if msg and msg != _LINK_NOTE["last"]:
        print(msg, file=sys.stderr)
    _LINK_NOTE["last"] = msg


def parse_ifconfig(text: str) -> list[tuple[str, str]]:
    """ifconfig 的输出 → [(网卡名, IPv4 地址)]，按出现的先后。"""
    out: list[tuple[str, str]] = []
    iface = ""
    for line in text.splitlines():
        m = re.match(r"^([A-Za-z0-9_.-]+):\s", line)
        if m:
            iface = m.group(1)
            continue
        m = re.match(r"^\s+inet\s+(\d{1,3}(?:\.\d{1,3}){3})\b", line)
        if m and iface:
            out.append((iface, m.group(1)))
    return out


def lan_ipv4(pairs: list[tuple[str, str]]) -> list[str]:
    """从 (网卡名, IPv4) 里挑手机能连的局域网地址：只要 is_lan_address 为真的，去掉本机回环（127/8）
    和 VPN 隧道（utun*，Tailscale 的 100.64/10 本来也会被 is_lan_address 拒掉）。
    有线、Wi-Fi（en*）排前面，链路本地（169.254/16）排最后。去重，最多 SERVER_LINK_MAX_HOSTS 个。"""
    from core.api_v1.device import is_lan_address

    picked = []
    for iface, ip in pairs:
        if not is_lan_address(ip) or ip.startswith("127.") or iface.startswith(("lo", "utun")):
            continue
        picked.append((0 if iface.startswith("en") else 1, 1 if ip.startswith("169.254.") else 0, ip))
    seen: set[str] = set()
    out = []
    for _a, _b, ip in sorted(picked, key=lambda x: (x[1], x[0])):
        if ip not in seen:
            seen.add(ip)
            out.append(ip)
    return out[:SERVER_LINK_MAX_HOSTS]


def _local_hostname() -> str:
    """本机的 Bonjour 名（scutil --get LocalHostName），拿不到用 gethostname 的第一段。只留字母、数字、连字符。"""
    name = ""
    if sys.platform == "darwin":
        try:
            p = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True, text=True, timeout=5)
            name = p.stdout.strip() if p.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            name = ""
    if not name:
        name = socket.gethostname().split(".")[0]
    return name if re.fullmatch(r"[A-Za-z0-9-]{1,63}", name or "") else ""


def _ifconfig_text() -> str:
    try:
        p = subprocess.run(["/sbin/ifconfig"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    return p.stdout if p.returncode == 0 else ""


def link_hosts() -> list[str]:
    """给手机的候选地址：先 <本机名>.local（换了 IP 也能找到），再当前的局域网 IPv4。"""
    name = _local_hostname()
    hosts = ([f"{name}.local"] if name else []) + lan_ipv4(parse_ifconfig(_ifconfig_text()))
    return hosts[:SERVER_LINK_MAX_HOSTS]


def server_link() -> tuple[Optional[dict], str]:
    """要发给手机的连接信息。设备入口开了、证书和令牌都已经生成才有；只读，不生成令牌和证书。
    返回 (内容, 情况)：情况是 ok，或 SERVER_LINK_NOTES 的键。内容里有令牌：不许打日志、不许写进笔记库。"""
    from core.api_v1 import credentials
    from core.api_v1 import device as device_entry
    from core.api_v1.app import FORMAT_VERSION

    if not device_entry.enabled():
        return None, "off"
    if not credentials.certificate_ready():
        return None, "no_cert"
    token = credentials.existing_token()
    if not token:
        return None, "no_token"
    try:
        fp = credentials.fingerprint()
    except (OSError, ValueError):
        return None, "bad_cert"
    try:
        port = device_entry.port()
    except ValueError:
        return None, "bad_port"
    return {"version": SERVER_LINK_VERSION, "format_version": FORMAT_VERSION, "token": token,
            "fingerprint": fp, "port": port, "hosts": link_hosts(),
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds")}, "ok"


def push_server_link(tr) -> str:
    """把连接信息推进手机 App Group 的 SERVER_LINK_DIR。返回情况：sent / off / no_cert / no_token / bad_cert /
    bad_port / failed / unsupported（传输层不支持写 App Group）。
    设备入口没开时不推，手机上旧的那份不动，只记一行日志。出错不往外抛：数据线同步照常算成功。
    本地临时文件 0600，放在 0700 的临时文件夹里，推完就删。日志里没有令牌。"""
    push = getattr(tr, "push_group", None)
    if push is None:
        return "unsupported"
    try:
        payload, state = server_link()
    except Exception as e:  # noqa: BLE001  读设置、读证书出意外也不能让同步失败
        _note_link(f"准备连接信息时出错（{type(e).__name__}），没给手机发连接信息")
        return "failed"
    if payload is None:
        _note_link(SERVER_LINK_NOTES[state])
        return state
    token = payload["token"]
    try:
        with tempfile.TemporaryDirectory(prefix="spark-link-") as tmp:   # mkdtemp：0700
            path = os.path.join(tmp, SERVER_LINK_FILE)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                os.fchmod(f.fileno(), 0o600)
                json.dump(payload, f, ensure_ascii=False)
            push(tmp, SERVER_LINK_DIR)
    except (CableError, OSError) as e:
        # devicectl 的报错只带路径；万一带了令牌也换掉
        _note_link(f"给手机发连接信息失败：{str(e).replace(token, '***')[-300:]}")
        return "failed"
    _note_link(f"已给手机发设备入口的连接信息（端口 {payload['port']}，{len(payload['hosts'])} 个候选地址）")
    return "sent"


# ---------------------------------------------------------------- 一次同步

_STATE: dict = {"running": False, "phase": "", "last": {}, "worker": False, "checked": {}, "quick": False}
_LOCK = threading.Lock()
# 跑手机发来的任务时交给 remote_tasks.Runner 的服务函数入口（core/services/direct.DIRECT）。
# 是 None（没 configure，比如测试里）时不起后台线程跑任务。
_CALL: dict = {"fn": None}


def configure(services: Any) -> None:
    """spark.py 启动时把服务函数入口（core/services/direct.DIRECT）交进来，跑手机发来的任务用。"""
    _CALL["fn"] = services


_BOOK: dict = {"book": None}


def _book() -> TaskBook:
    """全进程一份：后台跑任务和新一次同步收任务改的是同一份记录，不会互相覆盖。"""
    with _LOCK:
        b = _BOOK["book"]
        if b is None or b.path != os.path.join(_spark_home(), "cable-tasks.json"):
            b = _BOOK["book"] = TaskBook()
        return b


def _vault_guard(root: str) -> Callable[[], Any]:
    """读写笔记库那几步用的同步锁（core/sync_lock）。返回一个每次调用给一个新 with 的函数。"""
    return lambda: sync_lock.hold(root, "cable")


def _pull(tr, book: TaskBook, device: Optional[dict] = None,
          guard: Optional[Callable[[], Any]] = None) -> tuple[int, int, int]:
    """读手机发件箱和阅读记录；手机上生成好的复盘、剪藏（type: save）马上存进笔记库；最后收拾任务记录（TaskBook.tidy）。
    返回 (收到几个任务, 几条阅读记录, 存下几篇)。
    同步锁（guard）：从手机拉发件箱、阅读记录在锁外（只写临时目录和 ~/.spark 下的任务记录、阅读记录、阅读设置，
    不读写笔记库）；_save_now 每件存进笔记库时拿锁，下图在锁外。不传 guard 时不拿锁。"""
    _STATE["phase"] = "读手机上添加的任务和阅读记录"
    key = _device_key(device)
    with tempfile.TemporaryDirectory() as tmp:
        tr.pull_outbox(tmp)
        received, in_outbox = book.receive_seen(tmp, key)
    reads = 0
    released: list[str] = []
    if hasattr(tr, "pull_group_dir"):
        with tempfile.TemporaryDirectory() as tmp:
            tr.pull_group_dir(READLOG, tmp)
            reads = _merge_readlog(tmp)
            _keep_prefs(tmp)
            released = _read_release(tmp)
    saved = _save_now(book, guard)
    book.tidy(released, key, in_outbox)
    return received, reads, saved


def check_device(device: dict, *, transport: Optional[Transport] = None) -> dict:
    """只看一眼手机（阻塞，一两秒）：读发件箱和阅读记录、存下手机生成好的内容、开始跑手机加的任务。
    不往手机拷笔记库，那是整个同步（sync_device）的事。鸿蒙手机没有发件箱，走整个同步。"""
    _refuse_simulator(device)
    if device.get("platform") == "HarmonyOS":
        return sync_device(device, transport=transport)
    tr = transport or Transport(device)
    book = _book()
    received, reads, saved = _pull(tr, book, device, _vault_guard(vault.vault_root()))
    if saved:
        # 就地存下了手机的修改：马上把结果推回去，手机发件箱里那件能清掉（不用等下一次整个同步）
        _push_results(device, book, tr)
    if received or saved:
        _start_worker(device)
    return {"ok": True, "device": device.get("name"), "device_id": device.get("id"), "quick": True,
            "reads_received": reads, "tasks_received": received, "tasks_waiting": len(book.waiting()),
            "saved": saved}


def sync_device(device: dict, *, transport: Optional[Transport] = None) -> dict:
    """跟一台手机同步一次（阻塞）：拉发件箱 → 打包 → 推过去。"""
    _refuse_simulator(device)
    if device.get("platform") == "HarmonyOS":
        from core import taihe_sync
        try:
            with sync_lock.hold(vault.vault_root(), "taihe"):
                return taihe_sync.sync_device(device, transport=transport)
        except taihe_sync.SyncError as error:
            raise CableError(str(error)) from error
    tr = transport or Transport(device)
    root = vault.vault_root()
    if not any(os.path.isdir(os.path.join(root, d)) for d in SYNC_DIRS):
        raise CableError(f"笔记库里没有 {' / '.join(SYNC_DIRS)}：{root}")
    home = _spark_home()
    book = _book()
    guard = _vault_guard(root)
    received, reads, saved = _pull(tr, book, device, guard)
    with tempfile.TemporaryDirectory() as pdf_tmp:
        # 从手机拉 PDF 在同步锁外（USB / Wi-Fi 传输）；写进笔记库和打包在锁里
        pdf_plan = _fetch_pdfs(tr, book, root, pdf_tmp)
        att_tmp = os.path.join(pdf_tmp, "attachments")
        os.makedirs(att_tmp)
        att_plan = _fetch_attachments(tr, book, root, att_tmp)
        with guard():
            # 放在打包之前：这次收下的 PDF 进这次的清单，手机同一趟就能放手
            pdfs_ok, pdfs_bad = _apply_pdfs(pdf_plan, book, root)
            atts_ok, atts_bad = _apply_attachments(att_plan, book, root)

            _STATE["phase"] = "整理要同步的文件"
            staging = os.path.join(home, "cable-staging", "vault")
            os.makedirs(staging, exist_ok=True)
            cache_path = os.path.join(home, "cable-sha-cache.json")
            try:
                with open(cache_path, encoding="utf-8") as f:
                    sha_cache = json.load(f)
            except (OSError, ValueError):
                sha_cache = {}
            gone: dict[str, str] = {}
            files = stage(root, staging, sha_cache, gone)
            removed = record_removed(home, gone, files)
            atomic.write_json(cache_path, sha_cache)
            now = datetime.now().astimezone().isoformat(timespec="seconds")   # 2026-11-02T10:05:00+08:00，手机端按 ISO 8601 读
            # removed（手机端照这个读）：{相对路径: blob sha}，sha 算法同 files[路径][0]。电脑上改名、搬家后删掉的旧路径，
            # 保留 60 天；路径又出现在 files 里就不放。手机一律移进手机回收站，不做永久删除：blob sha 相同标「电脑上已删除或改名」，
            # 不同（手机上改过、已交给电脑）标「别的设备上删掉的」，用户可以放回。手机上还没交的改动不动。
            # 旧版手机不认这个字段，照旧只靠 files 对比。
            manifest = {"version": 1, "generated_at": now, "device": device.get("name"), "files": files,
                        "deleted": deleted_versions(root, files), "removed": removed}
            atomic.write_json(os.path.join(staging, RESULTS), book.results())
            atomic.write_json(os.path.join(staging, SUBS_COPY), {"subscriptions": export_subscriptions(root)})
            # 电脑上的阅读记录（含之前收到的手机记录）带给手机：手机上自己做阅读复盘时用
            try:
                shutil.copyfile(readlog.log_path(), os.path.join(staging, READLOG_COPY))
            except OSError:
                pass
            try:
                shutil.copyfile(os.path.join(home, "device-prefs.json"), os.path.join(staging, PREFS_COPY))
            except OSError:
                pass

    _STATE["phase"] = f"拷到「{device.get('name')}」"
    with _PUSH_LOCK:   # 跟只推任务结果的那次排队：旧的结果文件不会晚于新的落到手机上
        tr.push(staging, DEST)
        # 清单最后单独推：手机看到新清单时，这一批文件已经全拷进去了。手机开着的时候也会隔一会儿看一眼清单
        # （Vault.importCableIfChanged），不能让它在拷到一半时照新清单记「已下载」、删文件
        with tempfile.TemporaryDirectory() as tmp:
            atomic.write_json(os.path.join(tmp, MANIFEST), manifest)
            tr.push(tmp, DEST)
    # 设备入口的连接信息（E1）：推进 App Group，不进笔记库。出错只记日志，不影响这次同步
    _STATE["phase"] = f"给「{device.get('name')}」发电脑服务端的连接信息"
    server_link_state = push_server_link(tr)
    _start_worker(device)
    return {"ok": True, "device": device.get("name"), "device_id": device.get("id"), "files": len(files),
            "server_link": server_link_state, "reads_received": reads,
            "bytes": sum(s for _sha, s in files.values()), "tasks_received": received,
            "tasks_waiting": len(book.waiting()), "saved": saved, "pdfs_received": pdfs_ok, "pdfs_failed": pdfs_bad,
            "attachments_received": atts_ok, "attachments_failed": atts_bad}


def _save_one(task: dict, guard: Callable[[], Any]) -> str:
    """_save_now 里的一件：写笔记库的那一步拿着 guard（同步锁），联网下图不拿。
    save：文档在锁里写，带的图记下来（remote_tasks.images_later），放开锁以后再下，
    下好的图每张写进笔记库时再短暂拿一次锁（remote_tasks._images_after_save 的 write_guard）。
    images：整件不在锁里；查文章在不在、记来源表、每张图写盘时短暂拿锁（remote_tasks.save_images 的 write_guard）。
    一件做完（含下图）才做下一件，先后跟原来一样：后面的 purge_images、delete 看到的是前一件下好图之后的笔记库。"""
    kind = task["type"]
    if kind == "images":
        return remote_tasks.save_images(task, write_guard=guard)
    if kind in ("save", "track_item"):   # 信息文章带的图同剪藏：放开锁以后再下
        with guard(), remote_tasks.images_later() as later:
            text = remote_tasks.save_file(task) if kind == "save" else remote_tasks.save_track_item(task)
        for pending in later:
            text += remote_tasks._images_after_save(pending, write_guard=guard)
        return text
    fn = {"delete": remote_tasks.delete_file, "purge_images": remote_tasks.purge_images,
          "episode_item": remote_tasks.save_episode_item}[kind]
    with guard():
        return fn(task)


def _save_now(book: TaskBook, guard: Optional[Callable[[], Any]] = None) -> int:
    """发件箱里「存进笔记库」「删掉复盘」的任务不用排队，同步时就地做。返回做了几个。
    guard：写笔记库时拿的同步锁（见 _save_one）；不传时不拿锁。"""
    guard = guard or contextlib.nullcontext
    n = 0
    # 实际写了什么（remote_tasks.vault_kinds）：做完这一轮按种类各发一次「笔记库变了」（core/vault_events）。
    # 失败的那件写到一半的也算进去（比如文档写好了、记账出错）：多排一次同步不要紧
    with remote_tasks.vault_kinds() as kinds:
        # 按手机上做的先后（只决定先做哪件；收不收看内容，见 sync_apply.same_version / contained）
        for tid in book.waiting():
            task = book.tasks[tid].get("task") or {}
            if task.get("type") not in ("save", "delete", "purge_images", "images", "track_item", "episode_item"):
                continue
            try:
                text = _save_one(task, guard)
                book.update(tid, "done", f"完成：{text}", **({"applied_sha": task["_applied_sha"]} if task.get("_applied_sha") else {}))
                n += 1
            except remote_tasks.TaskError as e:
                book.update(tid, "failed", f"没成功：{e}", kind=e.kind)
            except OSError as e:
                book.update(tid, "failed", f"没成功：写文件出错：{e}", kind="rejected")
            except clips.JournalError as e:   # 写文件之前就读不了记录（写之后的已经在 remote_tasks 里接住）：这件失败，同步照常
                book.update(tid, "failed", f"没成功：{e}", kind="rejected")
    if n:
        search_index.mark_dirty()   # 同步收进 / 删掉了文件：下一次搜索时全文索引在后台刷新
    # 新建：同步、补标签、重算推荐；删掉：同步、重算推荐；只是改了：只同步（vault_events.ACTIONS）
    remote_tasks.notify_written("cable_save", kinds)
    return n


def _start_worker(device: dict) -> None:
    """后台把等着的手机任务一个个跑完；跑完一个，如果手机还连着就把结果推回去。"""
    if _CALL["fn"] is None:
        return
    with _LOCK:
        if _STATE["worker"]:
            return
        _STATE["worker"] = True

    produced = {"any": False}

    def work() -> None:
        try:
            book = _book()
            while True:
                pending = book.waiting()
                if not pending:
                    return
                for tid in pending:
                    task = book.tasks[tid]["task"]
                    book.update(tid, "running", "电脑开始处理", started_at=time.time(), current=0, total=0,
                                step="", item="", subject="")
                    progress = _LocalProgress(book, tid, lambda: _push_results(device, book))
                    try:
                        text = remote_tasks.Runner(_CALL["fn"], progress).run(task)
                        book.update(tid, "done", f"完成：{text}",
                                    **({"applied_sha": task["_applied_sha"]} if task.get("_applied_sha") else {}))
                        produced["any"] = True
                    except remote_tasks.Busy:
                        book.update(tid, "waiting", "电脑上正在跑别的任务，等它结束再开始")
                        time.sleep(BUSY_RETRY_SECONDS)
                    except remote_tasks.TaskError as e:
                        book.update(tid, "failed", f"没成功：{e}", kind=e.kind)
                    except Exception as e:  # noqa: BLE001
                        book.update(tid, "failed", f"没成功：意外错误：{e}")
                    progress.settle()
                    _push_results(device, book)
        finally:
            with _LOCK:
                _STATE["worker"] = False
            if produced["any"]:
                _sync_after_tasks(device)

    threading.Thread(target=work, daemon=True, name="spark-cable-tasks").start()


def _sync_after_tasks(device: dict) -> None:
    """电脑做完手机交来的任务（处理链接、检查订阅、报告、复盘）后，马上整个同步一次，把写出来的文件送到手机。
    只推任务结果的话，手机上显示「完成」却打不开：插着线要等下一个 AUTO_RESYNC_SECONDS，Wi-Fi 连着的要等手动同步。
    正在同步别的就等一会儿再试；手机断开了就算了，下次同步再带过去。"""
    dev_id = device.get("id") or ""
    for _ in range(SYNC_AFTER_TASKS_TRIES):
        reason = start(dev_id)          # 不传 device：先确认手机还连着
        if reason == "":
            if device.get("transport") == "wired":
                _AUTO["last"][dev_id] = time.time()   # 刚整个同步过，自动同步不用马上再来一次
            return
        if not reason.startswith("正在同步"):
            return
        time.sleep(SYNC_AFTER_TASKS_WAIT)


_PUSH_LOCK = threading.Lock()


def _push_results(device: dict, book: TaskBook, tr: Optional["Transport"] = None) -> None:
    """只推任务结果那一个文件，一次推一个，不然手机可能读到写了一半的文件；手机断开了就算了，下次同步再带回去。"""
    if is_simulator(device) and not simulators_allowed():
        return          # 模拟器默认不认：连 simctl 都不调（Transport._sim_container 那里也会拦）
    with _PUSH_LOCK:
        try:
            with tempfile.TemporaryDirectory() as tmp:
                atomic.write_json(os.path.join(tmp, RESULTS), book.results())
                (tr or Transport(device)).push(tmp, DEST)
        except (CableError, OSError):
            pass


def start(device_id: str, *, device: Optional[dict] = None, auto: bool = False, quick: bool = False) -> str:
    """在后台同步一次。返回不能开始的原因，能开始返回空串。auto：插上数据线自动开始的。
    quick：只看一眼手机发件箱（check_device），不拷笔记库。"""
    with _LOCK:
        if _STATE["running"]:
            return "正在同步，等这一次结束"
    if device is None:
        try:
            device = next((d for d in list_devices() if d["id"] == device_id), None)
        except CableError as e:
            return str(e)
    if not device:
        return "这台设备现在没连着（插上数据线，或者跟电脑在同一个 Wi-Fi 下并解锁）"
    try:
        _refuse_simulator(device)
    except CableError as e:
        return str(e)
    with _LOCK:
        if _STATE["running"]:
            return "正在同步，等这一次结束"
        _STATE["running"] = True
        _STATE["quick"] = quick
        _STATE["device"] = device.get("id") or device_id
        _STATE["phase"] = "开始"

    def run() -> None:
        try:
            result = check_device(device) if quick else sync_device(device)
        except CableError as e:
            result = {"ok": False, "device": device.get("name"), "error": str(e)}
        except Exception as e:  # noqa: BLE001
            result = {"ok": False, "device": device.get("name"), "error": f"意外错误：{e}"}
        result["finished_at"] = time.time()
        result["auto"] = auto
        result.setdefault("device_id", device.get("id") or device_id)   # 出错时也带上，Mac 上「再看一次」才点得了
        if quick:
            result["quick"] = True
        with _LOCK:
            # 「上次看手机」两种都算；「上次同步」只记整个同步，不被每分钟的看一眼冲掉
            _STATE.update(running=False, phase="", quick=False, device="", checked=result)
            if not result.get("quick"):
                _STATE["last"] = result

    threading.Thread(target=run, daemon=True, name="spark-cable-sync").start()
    return ""


def status() -> dict:
    with _LOCK:
        out = {"running": _STATE["running"], "phase": _STATE["phase"], "last": dict(_STATE["last"]),
               "checked": dict(_STATE["checked"]), "quick": _STATE["quick"],
               "device_id": _STATE.get("device", "") if _STATE["running"] else "",
               "tasks_running": _STATE["worker"], "auto": _AUTO["on"]}
    try:   # 剪藏的迁移记录坏过、还没处理：同步状态里说出来
        from core import clips
        problems = clips.journal_problems(vault.vault_root())
    except OSError:
        problems = []
    if problems:
        out["warning"] = "；".join(problems)
    if out["tasks_running"]:
        book = _book()
        with book.lock:
            out["tasks_now"] = [{k: t.get(k) for k in PROGRESS_KEYS} for t in book.tasks.values()
                                if t.get("state") == "running"]
            out["tasks_left"] = sum(1 for t in book.tasks.values() if t.get("state") == "waiting")
    return out


# ---------------------------------------------------------------- 插上就同步

_AUTO: dict = {"on": False, "last": {}, "checked": {}}


def auto_tick(devices: Optional[list[dict]] = None, now: Optional[float] = None) -> list[str]:
    """用数据线连着的手机：刚插上、或者上次自动同步过了 AUTO_RESYNC_SECONDS，就整个同步一次；
    中间每 AUTO_CHECK_SECONDS 只看一眼发件箱（一两秒），手机上新加的东西一分钟内就到电脑。
    只管数据线：同一 Wi-Fi 下的手机一锁屏就掉、一解锁又冒出来，跟着它同步太频繁，要同步去设置页点。
    返回这一轮开始整个同步的设备名。"""
    now = time.time() if now is None else now
    if devices is None:
        try:
            devices = list_devices()
        except CableError:
            return []
    wired = {d["id"]: d for d in devices if d.get("transport") == "wired"}
    last: dict = _AUTO["last"]
    checked: dict = _AUTO.setdefault("checked", {})
    for book in (last, checked):
        for gone in [i for i in book if i not in wired]:
            del book[gone]      # 拔掉了：下次插上马上同步
    started = []
    for dev_id, d in wired.items():
        if dev_id in last and now - last[dev_id] < AUTO_RESYNC_SECONDS:
            if now - max(last[dev_id], checked.get(dev_id, 0)) >= AUTO_CHECK_SECONDS \
                    and start(dev_id, device=d, auto=True, quick=True) == "":
                checked[dev_id] = now
            continue
        if start(dev_id, device=d, auto=True) == "":
            last[dev_id] = now
            started.append(d.get("name") or dev_id)
        # 正在同步别的：不记时间，下一轮再试
    return started


def start_auto() -> None:
    """spark.py 启动时调：后台每 AUTO_POLL_SECONDS 秒看一眼，插上数据线的手机自动同步。"""
    with _LOCK:
        if _AUTO["on"]:
            return
        _AUTO["on"] = True

    def loop() -> None:
        while True:
            try:
                auto_tick()
            except Exception:  # noqa: BLE001  看设备出错不能让这个线程死掉
                pass
            time.sleep(AUTO_POLL_SECONDS)

    threading.Thread(target=loop, daemon=True, name="spark-cable-auto").start()
