"""/api/v1/tasks 提交时 params 的白名单和路径沙箱（D2 审查修正）。

规矩：
- 每类任务只收白名单里的键。多出来的键回 400 unknown_param，不交给服务函数。
  模型后端、API Key、API 地址（backend、api_key、api_base、model 等）不在白名单里：一律用电脑上的设置，
  客户端不能让服务端把 Key 发到别的地址。
- 指向磁盘的参数都是相对笔记库的路径，过 core/api_v1/sandbox.vault_path：
  绝对路径、..、点开头的段、符号链接逃出库，一律回 400 bad_path。
  - 目录类（summit、track、notes、notes_search 的 output_dir）：换成解开符号链接后的绝对路径再交给服务函数。
  - 笔记类（notes 的 notes、review 的 paths、notes_search 的 folder）：核对后原样交相对路径
    （服务函数按相对笔记库的路径认这些笔记）。
- 笔记库的根（notes 的 root）不收：固定是设置里的笔记库，相对路径才有意义。
没在白名单里的类型不会走到这里（tasks.SUBMIT_KINDS 先挡）。
"""

from __future__ import annotations

from typing import Any

from core.api_v1 import sandbox
from core.api_v1.errors import ApiError

# 普通字段：不指向磁盘，类型和取值由服务函数自己查（跟旧路由一样）
_PLAIN = {
    # 会议、节目链接（手机「处理链接」交的字段）。entries 里的条目由 meeting_run.start 查 id；
    # 标题会被清洗成文件夹名（core/filenames.sanitize_filename），不会带出路径
    "summit": {"entries", "summit_title", "content_type", "source_url", "do_summary", "do_speech_script",
               "skip_existing", "summary_length"},
    # 播客订阅更新：节目文件夹取订阅上记的，不收路径
    "podcast_update": {"sub_id", "entry_ids", "summary_length"},
    # 信息跟进：订阅文件夹取订阅上记的
    "track": {"selections", "summary_length", "brief"},
    "notes": {"topic", "focus", "source", "depth"},
    "notes_search": {"topic", "date_from", "sense", "senses"},
    "review": {"kind", "days", "months", "topic", "tag"},
}
# 目录参数：换成库内的绝对路径
_DIRS = {
    "summit": {"output_dir"},
    "track": {"output_dir"},
    "notes": {"output_dir"},
    "notes_search": {"output_dir"},
}
# 单个笔记路径参数：核对后原样交相对路径
_REL = {
    "notes_search": {"folder"},
}
# 笔记路径列表参数：每一项核对后原样交相对路径
_REL_LISTS = {
    "notes": {"notes"},
    "review": {"paths"},
}

MAX_LIST = 500


def allowed(kind: str) -> set[str]:
    return (_PLAIN.get(kind, set()) | _DIRS.get(kind, set()) | _REL.get(kind, set())
            | _REL_LISTS.get(kind, set()))


def path_keys(kind: str) -> dict[str, str]:
    """这类任务的路径参数 → 种类（dir / rel / rel_list）。测试用来逐个参数核对。"""
    out = {k: "dir" for k in _DIRS.get(kind, ())}
    out.update({k: "rel" for k in _REL.get(kind, ())})
    out.update({k: "rel_list" for k in _REL_LISTS.get(kind, ())})
    return out


def _bad_path(message: str) -> ApiError:
    return ApiError(400, "bad_path", message)


def check(kind: str, params: dict) -> dict:
    """核对 params，返回交给服务函数的那份（目录参数换成了绝对路径）。不合规抛 ApiError(400)。"""
    extra = sorted(set(params) - allowed(kind))
    if extra:
        raise ApiError(400, "unknown_param", f"这类任务不收这些参数：{'、'.join(extra)[:200]}")
    out: dict[str, Any] = dict(params)
    for key, sort in path_keys(kind).items():
        if key not in params:
            continue
        value = params[key]
        if sort == "dir":
            out[key] = sandbox.vault_path(value)
        elif sort == "rel":
            sandbox.vault_path(value)
        else:
            if not isinstance(value, list) or len(value) > MAX_LIST:
                raise _bad_path(f"{key} 应该是相对笔记库的路径列表，最多 {MAX_LIST} 项")
            for item in value:
                sandbox.vault_path(item)
    return out
