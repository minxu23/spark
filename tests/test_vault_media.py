"""C1：搬走的名字在原处还能拿到，且是同一个对象；两种 blob sha 结果一致。"""
import subprocess

from core import cable_sync, errors, remote_tasks, vault_media


def test_reexports_are_same_objects():
    assert remote_tasks.TaskError is errors.TaskError
    assert remote_tasks.Busy is errors.Busy
    for name in ("NameMatcher", "name_forms", "vault_docs", "_image_referenced", "blob_sha", "is_extra", "search_text"):
        assert getattr(remote_tasks, name) is getattr(vault_media, name)
    assert cable_sync.blob_sha is vault_media.blob_sha_file


def test_blob_sha_bytes_and_file_agree_with_git(tmp_path):
    data = "你好\n".encode() * 3
    p = tmp_path / "a.bin"
    p.write_bytes(data)
    git = subprocess.run(["git", "hash-object", str(p)], capture_output=True, text=True, check=True).stdout.strip()
    assert vault_media.blob_sha(data) == vault_media.blob_sha_file(str(p)) == git
