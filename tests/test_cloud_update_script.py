"""gcp/update.sh：只上线 origin/main 里的提交；预览不调外部命令；不在 main 里的提交被拒。"""
import os
import pathlib
import shutil
import subprocess

import pytest

from tests.test_cloud_deploy_scripts import SCRIPTS_DIR, _bash, _config, _fake_env, _calls

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _git(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@example.invalid", GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def _repo(tmp_path):
    """工作仓库（带脚本）加一个本地的裸 origin。返回（仓库，main 上的提交，只在本地的提交）。"""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True,
                   env=dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null"))
    work = tmp_path / "work"
    (work / "cloud" / "deploy").mkdir(parents=True)
    shutil.copytree(SCRIPTS_DIR, work / "cloud" / "deploy" / "scripts")
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True,
                   env=dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null"))
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "上线用的提交")
    _git(work, "remote", "add", "origin", str(origin))
    _git(work, "push", "-q", "origin", "main")
    on_main = _git(work, "rev-parse", "HEAD")
    (work / "local.txt").write_text("x", encoding="utf-8")
    _git(work, "add", "local.txt")
    _git(work, "commit", "-q", "-m", "只在本地")
    return work, on_main, _git(work, "rev-parse", "HEAD")


def _run_update(work, tmp_path, args):
    env, log, _, _ = _fake_env(tmp_path)
    env["SPARK_RELEASE_DIR"] = str(tmp_path / "rel")
    env.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
    cfg = _config(tmp_path, SPARK_SSH_TARGET="admin@spark-host")
    r = subprocess.run([_bash(), str(work / "cloud/deploy/scripts/gcp/update.sh"), "--config", str(cfg), *args],
                       env=env, capture_output=True, text=True, timeout=60, cwd=str(env["HOME"]))
    return r, log


def test_preview_uses_origin_main_and_runs_nothing(tmp_path):
    work, on_main, _ = _repo(tmp_path)
    r, log = _run_update(work, tmp_path, [])
    assert r.returncode == 0, r.stdout + r.stderr
    assert on_main[:12] in r.stdout
    assert "以上只是预览" in r.stdout
    assert _calls(log) == []
    assert not (tmp_path / "rel").exists()


def test_refuses_commit_not_on_origin_main(tmp_path):
    work, _, local_only = _repo(tmp_path)
    r, log = _run_update(work, tmp_path, [local_only])
    assert r.returncode != 0
    assert "不在 origin/main 里" in r.stderr
    assert _calls(log) == []


def test_rejects_unknown_option_and_two_commits(tmp_path):
    work, on_main, _ = _repo(tmp_path)
    assert _run_update(work, tmp_path, ["--bogus"])[0].returncode != 0
    assert _run_update(work, tmp_path, [on_main, on_main])[0].returncode != 0
