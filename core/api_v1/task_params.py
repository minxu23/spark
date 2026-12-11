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
没在白名单里的类型不会走到这里（tasks.SUBMIT_KINDS、tasks.REMOTE_KINDS 先挡）。

E3 加的手机组合任务（字段同手机交给 GitHub Issue 的 spark-task，见 core/remote_tasks.parse_task）：
- link 的 dest.folder、report 的 scope 是 Spark/ 下的文件夹（spark_folder）：一段名字（老版手机），或者两段、
  第一段是 会议/播客/信息（老名 信息跟进）这几层（笔记库分层，core/layout），比如「播客/Dwarkesh」。
  按「Spark/<写法>」过 sandbox.vault_path，原样交写法（parse_task 再过别名表、查文件夹在不在）。
  dest 是对象，只收 kind、folder 两个键。
- image_cleanup 的 clean、keep、delegate 是笔记库里的图片路径列表（delegate 还可以是 "all"），每一项过 sandbox.vault_path，
  最多 MAX_CLEANUP_LIST 项（同 core/cleanup._check_rels）。
- transcribe 不收参数。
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
    # E3：手机组合任务（core/services/remote_run）
    "link": {"url", "dest", "summary_length"},
    "check": {"subscriptions", "max_new", "summary_length"},
    "report": {"topic"},
    "image_cleanup": {"action", "key", "scan_id", "certain", "merge"},
    "transcribe": set(),
    # 智能体整理（core/organize_remote）：plan 由 tag_organize.validate_plan 查，paths 是相对 Spark/ 的路径，
    # 只用来跟按条件重新筛出的条目对照（不在里面的不动），不当磁盘路径打开
    "organize_plan": {"op_id", "plan", "said", "paths"},
    "organize_undo": {"op_id"},
    "agent_name": {"name"},
    # 备注（core/remarks_remote）：target 是 {kind, folder, id} 或 {kind, rel}，由 remarks 自己按相对路径查，不当磁盘路径
    "remark_set": {"op_id", "target", "note", "base_note"},
    # 智能体的新操作（core/agent_remote）：plan 由注册表里那个操作校验
    "agent_op": {"op_id", "plan", "shas"},
    "fold_digest": {"digest"},
    # 保险箱（core/vault_remote）：密文、明文包、保险箱头都是内容不是路径；rel、item.path 由 vault_remote 自己按相对路径查
    "vault_put": {"op_id", "file_id", "rel", "blob", "hashes", "vault_sha256"},
    "vault_take": {"op_id", "file_id", "item", "enc_sha256"},
    "vault_init": {"op_id", "vault_json"},
    "vault_rekey": {"op_id", "old_sha256", "vault_json"},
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
    "image_cleanup": {"clean", "keep", "delegate"},
}
# Spark/ 下一层文件夹的名字：按 Spark/<名字> 核对后原样交名字
_SPARK_FOLDERS = {
    "report": {"scope"},
}
# link 的 dest 只收这两个键；folder 是 Spark/ 下一层文件夹的名字
_DEST_KEYS = {"kind", "folder"}

MAX_LIST = 500
MAX_CLEANUP_LIST = 5000


def allowed(kind: str) -> set[str]:
    return (_PLAIN.get(kind, set()) | _DIRS.get(kind, set()) | _REL.get(kind, set())
            | _REL_LISTS.get(kind, set()) | _SPARK_FOLDERS.get(kind, set()))


def path_keys(kind: str) -> dict[str, str]:
    """这类任务的路径参数 → 种类（dir / rel / rel_list / spark_folder）。测试用来逐个参数核对。
    link 的 dest.folder 写成 "dest.folder"。"""
    out = {k: "dir" for k in _DIRS.get(kind, ())}
    out.update({k: "rel" for k in _REL.get(kind, ())})
    out.update({k: "rel_list" for k in _REL_LISTS.get(kind, ())})
    out.update({k: "spark_folder" for k in _SPARK_FOLDERS.get(kind, ())})
    if kind == "link":
        out["dest.folder"] = "spark_folder"
    return out


def _spark_folder(key: str, value: Any) -> None:
    """Spark/ 下的文件夹：一段名字，或者「会议/X」「播客/Y」「信息/Z」两段，按 Spark/<写法> 过沙箱。
    空串和 None 不查（表示没选）。"""
    if value in (None, ""):
        return
    from core import layout
    parts = value.split("/") if isinstance(value, str) else []
    if not parts or len(parts) > 2 or (len(parts) == 2 and parts[0] not in (*layout.CONTAINERS, *layout.TRACK_DIRNAMES)):
        raise _bad_path(f"{key} 应该是 Spark/ 下一层文件夹的名字，或者「播客/节目」「会议/会议名」")
    from core import vault
    sandbox.vault_path(f"{vault.SPARK_DIRNAME}/{value}")


def _check_dest(dest: Any) -> None:
    if dest is None:
        return
    if not isinstance(dest, dict):
        raise ApiError(400, "invalid_request", "dest 应该是对象：{\"kind\": ..., \"folder\": ...}")
    extra = sorted(set(dest) - _DEST_KEYS)
    if extra:
        raise ApiError(400, "unknown_param", f"dest 不收这些参数：{'、'.join(extra)[:200]}")
    _spark_folder("dest.folder", dest.get("folder"))


def _bad_path(message: str) -> ApiError:
    return ApiError(400, "bad_path", message)


def check(kind: str, params: dict) -> dict:
    """核对 params，返回交给服务函数的那份（目录参数换成了绝对路径）。不合规抛 ApiError(400)。"""
    extra = sorted(set(params) - allowed(kind))
    if extra:
        raise ApiError(400, "unknown_param", f"这类任务不收这些参数：{'、'.join(extra)[:200]}")
    out: dict[str, Any] = dict(params)
    if kind == "link":
        _check_dest(params.get("dest"))
    limit = MAX_CLEANUP_LIST if kind == "image_cleanup" else MAX_LIST
    for key, sort in path_keys(kind).items():
        if key not in params:
            continue
        value = params[key]
        if sort == "dir":
            out[key] = sandbox.vault_path(value)
        elif sort == "rel":
            sandbox.vault_path(value)
        elif sort == "spark_folder":
            _spark_folder(key, value)
        else:
            if kind == "image_cleanup" and (value in (None, "") or (key == "delegate" and value == "all")):
                continue
            if not isinstance(value, list) or len(value) > limit:
                raise _bad_path(f"{key} 应该是相对笔记库的路径列表，最多 {limit} 项")
            for item in value:
                sandbox.vault_path(item)
    return out
