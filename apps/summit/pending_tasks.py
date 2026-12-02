"""持久保存会议续跑计划；实际完成情况仍以产物 manifest 为准，不保存密钥。

文件放在哪由 core/paths 定（名字 "pending_meetings"）：迁移前是仓库里的 apps/summit2md/.state/pending_meetings.json，
迁移后（tools/migrate_state.py）是 $SPARK_HOME/state/pending_meetings.json。每次读改写开头定一次位置，
拿着 paths.state_lock("pending_meetings")，迁移工具搬家时就不会有人往旧位置写。
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from core import atomic, paths
from core import manifest as core_manifest
from core import vault as core_vault
from core import vault_moves
from . import pipeline, recording_groups

# 测试用：设成一个路径就只用它（不看 core/paths 的新旧位置，也不拿跨进程锁）。平时是 None。
STATE_PATH = None
_LOCK = threading.RLock()
# 本线程已经拿着跨进程锁时记下用的文件：嵌套调用 _locked 不再开新的 flock（每次开新 fd，同一线程也会卡死）
_HELD = threading.local()


def state_path():
    """这一次该读写的续跑计划文件。"""
    return Path(STATE_PATH) if STATE_PATH else Path(paths.resolve('pending_meetings'))


@contextmanager
def _locked(state_path=None):
    """拿锁并定好这一次读改写用哪个文件。state_path 是调用方指定的（任务开始时记下的测试路径）。"""
    with _LOCK:
        if state_path or STATE_PATH:
            yield Path(state_path or STATE_PATH)
            return
        held = getattr(_HELD, 'path', None)
        if held is not None:
            yield held
            return
        with paths.state_lock('pending_meetings'):
            _HELD.path = Path(paths.resolve('pending_meetings'))
            try:
                yield _HELD.path
            finally:
                _HELD.path = None


def _read(state_path):
    try:
        return json.loads(Path(state_path).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}


def _write(records, state_path):
    Path(state_path).parent.mkdir(parents=True, exist_ok=True)
    atomic.write_json(str(state_path), records, indent=2)


def key(path):
    return hashlib.sha256(os.path.realpath(path).encode()).hexdigest()[:24]


def remember(path, config, entries):
    if config.get('content_type') != 'summit':
        return
    with _locked() as state_path:
        records = _read(state_path)
        previous = records.get(key(path), {})
        merged = {e['id']: e for e in previous.get('entries', [])}
        merged.update({e['id']: e for e in entries})
        records[key(path)] = dict(path=os.path.realpath(path), config=config,
                                  entries=list(merged.values()), updated_at=time.time(), interrupted=True)
        _write(records, state_path)


def finish(path, job, state_path=None):
    with _locked(state_path) as state_path:
        records = _read(state_path)
        record = records.get(key(path))
        if record is None:
            return
        record['interrupted'] = bool(job.get('error') or (job.get('result') or {}).get('stopped'))
        record['overall_failed'] = any(('大会总结生成失败' in line or '节目总结生成失败' in line) for line in job.get('log', []))
        record['updated_at'] = time.time()
        _write(records, state_path)


def describe(record):
    path = record['path']
    manifest = core_manifest.load(path)
    saved = manifest.get('entries') or {}
    config = record.get('config')
    if manifest.get('content_type') == 'series':
        return None
    requested = {e['id']: e for e in record.get('entries', [])}
    # 之前分批处理过的失败项也一起列出；未曾要求生成的小结/整理稿不算漏项。
    entries = {k: v.get('entry') for k, v in saved.items() if v.get('entry')}
    entries.update(requested)
    # 等转写的交给转写批次：不算未完成，重试时也不带上（决定 12）
    entries = {k: v for k, v in entries.items() if not core_manifest.awaiting_transcription(saved.get(k))}
    pending, reasons = [], set()
    for eid, entry in entries.items():
        old = saved.get(eid)
        opts = config or {}
        kind, _, summary, speech = pipeline._entry_plan(
            entry, old, path, do_summary=bool(opts.get('do_summary') and eid in requested),
            do_speech_script=bool(opts.get('do_speech_script') and eid in requested), skip_existing=True,
            speech_lang_mode=opts.get("speech_lang_mode", "bilingual"))
        if not old or not old.get('ok') or kind != 'skip':
            pending.append(entry)
            reasons.add('议题小结' if summary else '整理稿' if speech else '议题内容')
    overall = manifest.get('overall_summary') or ''
    overall_needed = bool(pipeline._is_failed_overall_summary(overall) or record.get('overall_failed'))
    if config and config.get('do_overall_summary', config.get('do_summary')):
        if (record.get('interrupted') or not overall) and len(entries) > 1:
            overall_needed = True
    if overall_needed:
        reasons.add('大会总结')
    if not pending and not overall_needed:
        return None
    return dict(id=key(path), title=(config or {}).get('summit_title') or os.path.basename(path),
                path=path, config=config, entries=list(entries.values()), pending_entries=pending,
                overall_needed=overall_needed, pending_count=len(pending), reasons=sorted(reasons),
                updated_at=record.get('updated_at', 0))


def list_pending(root):
    with _locked() as state_path:
        records = _read(state_path)
    # 兼容此前没有续跑记录的会议；只读扫描，不修改笔记库。
    root = Path(root)
    if root.is_dir():
        for manifest in recording_groups.manifest_paths(root):
            path = str(manifest.parent.resolve())
            if key(path) not in records:
                records[key(path)] = dict(path=path, updated_at=manifest.stat().st_mtime)
    items = []
    moves = vault_moves.load()
    vault_root = core_vault.vault_root() if not vault_moves.is_empty(moves) else ""
    for record in list(records.values()):
        if not os.path.isdir(record['path']):
            # 笔记库搬过家（分层）、迁移工具没改到的旧记录：按别名表找新位置。新位置已经有自己的记录就不重复列
            moved = vault_moves.resolve_abs(record['path'], vault_root, moves) if vault_root else record['path']
            if moved == record['path'] or not os.path.isdir(moved) or key(moved) in records:
                continue
            record = dict(record, path=moved)
        try:
            item = describe(record)
        except (OSError, ValueError, KeyError, TypeError, core_manifest.ManifestCorrupt):
            continue
        if item:
            items.append(item)
    return sorted(items, key=lambda x: x['updated_at'], reverse=True)


def regroup(root, children, *, dry_run=False):
    """Carry requested work into its new physical folder, including unprocessed talks."""
    root = Path(root).resolve()
    with _locked() as state_path:
        records = _read(state_path)
        affected = {k:r for k,r in records.items() if Path(r['path']).resolve().is_relative_to(root)}
        if not affected:
            return
        owner = {}
        for name,child in children.items():
            for entry in child['group']['entries']:
                owner.setdefault(entry['id'], (name,child))
        rebuilt = {}
        for record in sorted(affected.values(),key=lambda r:r.get('updated_at',0)):
            for entry in record.get('entries',[]):
                if entry['id'] not in owner:
                    raise ValueError('待完成清单仍有未归类议题，原清单已保留')
                name,child = owner[entry['id']]
                path = str(root/name)
                current = rebuilt.setdefault(key(path), {**record,'path':path,'entries':[]})
                if entry['id'] not in {e['id'] for e in current['entries']}:
                    current['entries'].append({**entry,'collection':child['manifest']['collection']})
                context = child['manifest']['collection']
                current['config'] = {**(record.get('config') or {}),
                    'summit_title':recording_groups.canonical_title('',context), 'content_type':'summit',
                    'source_url':child['manifest']['source_url'], 'collection':context,
                    'output_dir':str(root.parent), 'do_overall_summary':False}
                current['overall_failed'] = False  # Hierarchical summaries are retried in the guide.
        if dry_run:
            return
        for k in affected:
            records.pop(k)
        records.update(rebuilt)
        _write(records,state_path)
