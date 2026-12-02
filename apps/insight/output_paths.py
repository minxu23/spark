"""Shared topic folders for imported materials and generated reports."""
import datetime as _dt
import os
import re

from core import output_layout


def topic_directory(output_dir: str, topic: str) -> str:
    topic = topic.strip()
    if not topic:
        raise ValueError('请填写分析主题，用于创建资料和报告文件夹')
    name = re.sub(r'[\x00-\x1f<>:"/\\|?*]', '_', topic).strip(' .')
    if not name:
        raise ValueError('分析主题中需要包含有效的文字')
    while len(name.encode('utf-8')) > 150:
        name = name[:-1]
    return os.path.join(os.path.abspath(os.path.expanduser(output_dir)), name)


def _has_report(folder: str) -> bool:
    """文件夹第一层有报告（点开头以外的 .md）。YouTube 资料在子文件夹里，不算。"""
    try:
        return any(e.name.endswith('.md') and not e.name.startswith('.') and e.is_file()
                   for e in os.scandir(folder))
    except OSError:
        return False


def report_directory(output_dir: str, topic: str, today=None) -> str:
    """报告和 YouTube 资料放进哪个文件夹（docs/output目录整理方案.md §5.2）。
    输出目录在迁移过的 Spark/报告/ 里（core/output_layout.in_new_reports）：
    - 同主题、还没有报告的「YYYYMMDD 主题」文件夹（先导入了资料）：用日期最近的那个；
    - 没有：新建「YYYYMMDD 主题」，日期取今天；重名（已经有别的报告）加「 2」「 3」。
    别的输出目录（老布局 output/、设置里改过的目录）照旧：topic_directory 的「主题」文件夹。"""
    if not output_layout.in_new_reports(output_dir):
        return topic_directory(output_dir, topic)
    if not topic.strip():
        raise ValueError('请填写分析主题，用于创建资料和报告文件夹')
    base = os.path.abspath(os.path.expanduser(output_dir))
    try:
        entries = [e for e in os.scandir(base) if not e.name.startswith('.')]
    except OSError:
        entries = []
    dirs = {e.name for e in entries if e.is_dir(follow_symlinks=False)}
    for _date, name in output_layout.topic_folders(dirs, topic):
        if not _has_report(os.path.join(base, name)):
            return os.path.join(base, name)
    name = output_layout.folder_name(today or _dt.date.today(), topic, taken=[e.name for e in entries])
    return os.path.join(base, name)
