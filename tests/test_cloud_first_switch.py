"""首次切换只跳过未安装的 worker，停止失败时不改发布链接。"""

import os
import pathlib
import subprocess

from tests.test_cloud_deploy_scripts import _bash, _calls, _fake_host, _release_with_units


def _fail_worker_stop(env):
    systemctl = pathlib.Path(env["PATH"].split(":")[0]) / "systemctl"
    systemctl.write_text(
        '#!/bin/sh\n'
        'printf "systemctl %s\\n" "$*" >> "$FAKE_LOG"\n'
        'if [ "$1" = stop ] && [ "$2" = spark-worker.service ]; then\n'
        '  echo "worker stop failed" >&2\n'
        '  exit 17\n'
        'fi\n'
        'exit 0\n',
        encoding="utf-8",
    )


def test_first_switch_without_worker_unit_does_not_stop_it(tmp_path):
    script, env, base, log = _fake_host(tmp_path)
    target = "b" * 12
    _release_with_units(base, target, with_console=True)
    (base / "app").unlink()
    unit = tmp_path / "host" / "etc" / "systemd" / "system" / "spark-worker.service"
    assert not unit.exists()
    _fail_worker_stop(env)

    result = subprocess.run(
        [_bash(), str(script), "switch", target, "--apply"],
        env=env, capture_output=True, text=True, timeout=60, cwd=env["HOME"],
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "systemctl stop spark-worker.service" not in _calls(log)
    assert "worker 的单元还没装过，不用停" in result.stdout
    assert os.readlink(base / "app") == f"releases/{target}"
    assert not os.path.lexists(base / "app.prev")
    assert any(
        call.startswith("install ") and call.endswith("/systemd/system/spark-worker.service")
        for call in _calls(log)
    )


def test_existing_worker_stop_failure_keeps_app_link(tmp_path):
    script, env, base, log = _fake_host(tmp_path)
    target = "b" * 12
    _release_with_units(base, target, with_console=True)
    unit = tmp_path / "host" / "etc" / "systemd" / "system" / "spark-worker.service"
    unit.write_text("# 已安装的 worker 单元\n", encoding="utf-8")
    previous_app = os.readlink(base / "app")
    _fail_worker_stop(env)

    result = subprocess.run(
        [_bash(), str(script), "switch", target, "--after-snapshot", "--apply"],
        env=env, capture_output=True, text=True, timeout=60, cwd=env["HOME"],
    )

    assert result.returncode == 17, result.stdout + result.stderr
    assert "worker stop failed" in result.stderr
    assert "systemctl stop spark-worker.service" in _calls(log)
    assert os.readlink(base / "app") == previous_app
    assert not os.path.lexists(base / "app.prev")
    assert not any(call.startswith("install ") for call in _calls(log))
