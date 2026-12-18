"""通用测试宿主生命周期（`[test_system]`）与预检 / CLI 接线自测。"""

from __future__ import annotations

import dataclasses
import os
import sys
from pathlib import Path

import pytest

from engkit import cli, preflight, system_host
from engkit.config import ConfigError, Step, load, parse
from engkit.config import TestSystemConfig as SystemHostConfig

HOST_SECTION = """

[test_system]
enabled = true
cwd = "backend"
manifest_path = ".cache/test/system_host/runtime.json"
start_cmd = ["{python}", "fake_host.py", "start"]
status_cmd = ["{python}", "fake_host.py", "status"]
stop_cmd = ["{python}", "fake_host.py", "stop"]
flush_cmd = ["{python}", "fake_host.py", "flush"]
manifest_env = "MINI_MANIFEST"
run_id_env = "MINI_RUN_ID"
"""

FAKE_HOST = """import os
import sys
from pathlib import Path

action = sys.argv[1]
log = Path(__file__).with_name("calls.log")
with log.open("a", encoding="utf-8") as handle:
    handle.write("|".join([action, os.environ.get("MINI_MANIFEST", ""), os.environ.get("MINI_RUN_ID", "")]) + "\\n")
if os.environ.get("MINI_QUIET", "") != "1":
    print("OUT-" + action, flush=True)
if os.environ.get("MINI_FAIL", "") == action:
    sys.exit(7)
"""

PASS_CMD = f'"{sys.executable}" -c pass'


def _enable_host(repo: Path):
    """给迷你仓库追加 `[test_system]` 并写入假宿主脚本。"""
    path = repo / "engkit.toml"
    path.write_text(path.read_text(encoding="utf-8") + HOST_SECTION, encoding="utf-8")
    (repo / "backend" / "fake_host.py").write_text(FAKE_HOST, encoding="utf-8")
    return load(path)


def _calls(repo: Path) -> list[str]:
    """读取假宿主调用日志（每行首列即动作名）。"""
    log = repo / "backend" / "calls.log"
    if not log.is_file():
        return []
    return [line.split("|", 1)[0] for line in log.read_text(encoding="utf-8").splitlines()]


def test_parse_test_system_config(tmp_path: Path) -> None:
    """`[test_system]` 解析：启用必填、缺省运行字段、禁用可空。"""
    raw = {
        "docs": {"root": "docs"},
        "test_system": {
            "enabled": True,
            "cwd": "backend",
            "start_cmd": ["start"],
            "status_cmd": ["status"],
            "stop_cmd": ["stop"],
            "flush_cmd": ["flush"],
            "manifest_env": "M_MANIFEST",
            "run_id_env": "M_RUN_ID",
        },
    }
    cfg = parse(raw, tmp_path / "engkit.toml")
    assert cfg.test_system is not None
    assert cfg.test_system.enabled is True
    assert cfg.test_system.cwd == "backend"
    assert cfg.test_system.manifest_path == ".cache/test/system_host/runtime.json"
    assert cfg.test_system.start_cmd == ("start",)

    disabled = parse(
        {"docs": {"root": "docs"}, "test_system": {"enabled": False}},
        tmp_path / "engkit.toml",
    )
    assert disabled.test_system == SystemHostConfig(enabled=False)

    with pytest.raises(ConfigError, match="缺少必需键"):
        parse(
            {"docs": {"root": "docs"}, "test_system": {"enabled": True, "start_cmd": ["start"]}},
            tmp_path / "engkit.toml",
        )
    with pytest.raises(ConfigError, match="test_system"):
        parse({"docs": {"root": "docs"}, "test_system": {"bad": 1}}, tmp_path / "engkit.toml")


def test_active_config_and_expand(cfg, repo: Path) -> None:
    """未配置 / 未启用 / 启用三态、工作目录与占位符替换。"""
    assert system_host.active_config(cfg) is None
    host_cfg = _enable_host(repo)
    assert system_host.active_config(host_cfg) is not None
    disabled = dataclasses.replace(
        host_cfg,
        test_system=dataclasses.replace(host_cfg.test_system, enabled=False),  # type: ignore[arg-type]
    )
    assert system_host.active_config(disabled) is None
    config = host_cfg.test_system
    assert config is not None
    assert system_host.resolve_cwd(host_cfg, config) == host_cfg.root / "backend"
    no_cwd = dataclasses.replace(config, cwd="")
    assert system_host.resolve_cwd(host_cfg, no_cwd) == host_cfg.root / host_cfg.pytest.cwd
    expanded = system_host.expand_command(host_cfg, ("{python}", "{root}", "{config}", "plain"))
    assert expanded == [sys.executable, str(host_cfg.root), str(host_cfg.path), "plain"]


def test_build_env_run_id_and_manifest(cfg, repo: Path, monkeypatch) -> None:
    """运行标识已有值复用、缺省生成；运行清单路径绝对化并建目录。"""
    host_cfg = _enable_host(repo)
    config = host_cfg.test_system
    assert config is not None
    monkeypatch.setenv("MINI_RUN_ID", "fixed-run")
    env = system_host.build_env(host_cfg, config)
    assert env["MINI_RUN_ID"] == "fixed-run"
    assert env["MINI_MANIFEST"] == str((repo / ".cache/test/system_host/runtime.json").resolve())
    assert Path(env["MINI_MANIFEST"]).parent.is_dir()
    monkeypatch.delenv("MINI_RUN_ID")
    generated = system_host.build_env(cfg, config)
    assert generated["MINI_RUN_ID"]


def test_run_action_paths(cfg, repo: Path, monkeypatch, capsys) -> None:
    """管理入口：未配置 / 未启用退 2；成功 / 非零 / 无输出 / 命令缺失 / 超时。"""
    assert system_host.run_action(cfg, "start") == 2
    host_cfg = _enable_host(repo)
    disabled = dataclasses.replace(
        host_cfg,
        test_system=dataclasses.replace(host_cfg.test_system, enabled=False),  # type: ignore[arg-type]
    )
    assert system_host.run_action(disabled, "start") == 2
    assert system_host.run_action(host_cfg, "start") == 0
    assert "OUT-start" in capsys.readouterr().out

    monkeypatch.setenv("MINI_QUIET", "1")
    assert system_host.run_action(host_cfg, "status") == 0
    monkeypatch.setenv("MINI_FAIL", "flush")
    assert system_host.run_action(host_cfg, "flush-coverage") == 7
    monkeypatch.delenv("MINI_FAIL")

    config = host_cfg.test_system
    assert config is not None
    missing = dataclasses.replace(config, status_cmd=("definitely-missing-binary",))
    assert system_host.run_action(dataclasses.replace(host_cfg, test_system=missing), "status") == 127
    slow = dataclasses.replace(
        config,
        status_cmd=(sys.executable, "-c", "import time; time.sleep(2)"),
    )
    slow_cfg = dataclasses.replace(host_cfg, test_system=slow)
    assert system_host._run_command(slow_cfg, slow, "status", slow.status_cmd, {}, timeout=0.05)[0] == 124


def test_session_methods_and_start_failure(cfg, repo: Path, monkeypatch) -> None:
    """未激活会话空操作；启动失败抛错；停止失败记录退出码且幂等。"""
    inactive = system_host.HostSession(cfg=cfg)
    assert inactive.flush() == 0
    assert inactive.stop() == 0
    host_cfg = _enable_host(repo)
    config = host_cfg.test_system
    assert config is not None
    monkeypatch.setenv("MINI_FAIL", "start")
    with pytest.raises(system_host.SystemHostError) as exc:
        system_host._start_session(host_cfg, config, cleanup_coverage=False, timeout=None, coverage_source=None)
    assert exc.value.code == 7
    monkeypatch.delenv("MINI_FAIL")

    cleaned: list[Path] = []
    monkeypatch.setattr(system_host.coverage, "cleanup", lambda path: cleaned.append(path))
    monkeypatch.setenv("MINI_FAIL", "stop")
    session = system_host._start_session(host_cfg, config, cleanup_coverage=True, timeout=None, coverage_source=None)
    assert cleaned == [(host_cfg.root / host_cfg.coverage.data_file).resolve()]
    assert session.active and session.started
    assert session.stop() == 7
    assert session.stop_code == 7
    assert session.stop() == 0


def test_managed_host_reuse_and_restore(cfg, repo: Path, monkeypatch, capsys) -> None:
    """托管生命周期：一次启停、内层复用、刷盘、环境恢复（原无 / 原有两态）。"""
    host_cfg = _enable_host(repo)
    monkeypatch.delenv("MINI_MANIFEST", raising=False)
    monkeypatch.setenv("MINI_RUN_ID", "fixed-run")
    with system_host.managed_host(host_cfg) as outer:
        assert outer.active
        assert system_host.active_session() is outer
        assert "MINI_MANIFEST" in os.environ
        with system_host.managed_host(host_cfg) as inner:
            assert inner is outer
        assert outer.flush() == 0
    assert "MINI_MANIFEST" not in os.environ
    assert os.environ["MINI_RUN_ID"] == "fixed-run"
    assert _calls(repo).count("start") == 1
    assert _calls(repo).count("stop") == 1
    assert "复用已启动宿主" in capsys.readouterr().out

    monkeypatch.setenv("MINI_MANIFEST", "old-manifest")
    with system_host.managed_host(host_cfg):
        assert os.environ["MINI_MANIFEST"] != "old-manifest"
    assert os.environ["MINI_MANIFEST"] == "old-manifest"


def test_managed_host_inactive_and_cleanup_flag(cfg, repo: Path, monkeypatch) -> None:
    """未配置时空操作；`cleanup_coverage=False` 不清理 pytest 分片。"""
    with system_host.managed_host(cfg) as session:
        assert session.active is False
        assert system_host.active_session() is None
    host_cfg = _enable_host(repo)
    cleaned: list[Path] = []
    monkeypatch.setattr(system_host.coverage, "cleanup", lambda path: cleaned.append(path))
    with system_host.managed_host(host_cfg, cleanup_coverage=False):
        pass
    assert cleaned == []
    with system_host.managed_host(host_cfg):
        pass
    assert cleaned == [(host_cfg.root / host_cfg.coverage.data_file).resolve()]
    for key in (host_cfg.coverage.data_env, host_cfg.coverage.source_env):
        assert key not in os.environ
    with system_host.managed_host(host_cfg, coverage_source="pkg") as session:
        assert session.env[host_cfg.coverage.source_env] == "pkg"
        assert session.env[host_cfg.coverage.data_env] == str((host_cfg.root / host_cfg.coverage.data_file).resolve())
        assert os.environ[host_cfg.coverage.source_env] == "pkg"
    assert host_cfg.coverage.data_env not in os.environ
    assert host_cfg.coverage.source_env not in os.environ


def test_managed_host_stop_failure_and_body_exception(cfg, repo: Path, monkeypatch, capsys) -> None:
    """停止失败不覆盖调用方异常；正常结束停止失败抛错。"""
    host_cfg = _enable_host(repo)
    monkeypatch.setenv("MINI_FAIL", "stop")
    with pytest.raises(ValueError, match="boom"), system_host.managed_host(host_cfg):
        raise ValueError("boom")
    assert "失败" in capsys.readouterr().err
    with pytest.raises(system_host.SystemHostError) as exc, system_host.managed_host(host_cfg):
        pass
    assert exc.value.code == 7


def test_cli_system_host_dispatch(repo: Path, monkeypatch) -> None:
    """CLI `system-host` 分派动作并透传退出码。"""
    seen: dict[str, object] = {}

    def fake_run(config, action):
        seen["action"] = action
        return 5

    monkeypatch.setattr(cli.system_host, "run_action", fake_run)
    assert cli.main(["system-host", "--root", str(repo), "flush-coverage"]) == 5
    assert seen["action"] == "flush-coverage"


def test_run_selected_host_lifecycle_and_flush_before_gate(repo: Path, monkeypatch) -> None:
    """多批 / 扩圈轮次只启一次宿主；每轮门禁前刷盘、finally 停止。"""
    host_cfg = _enable_host(repo)
    log = repo / "backend" / "calls.log"
    seen: dict[str, object] = {}

    def fake_run(argv, workdir, env, limit):
        seen["env_manifest"] = env.get("MINI_MANIFEST")
        seen["env_run"] = env.get("MINI_RUN_ID")
        return 0, ["1 passed in 0.10s"]

    monkeypatch.setattr(preflight, "run_pytest_once", fake_run)
    monkeypatch.setattr(preflight, "xdist_available", lambda config, cwd=None: True)
    gate_calls = {"n": 0}

    def gate_command(*args):
        gate_calls["n"] += 1
        code = 1 if gate_calls["n"] == 1 else 0
        script = (
            "import sys; from pathlib import Path; "
            f"Path({str(log)!r}).open('a', encoding='utf-8').write('gate\\n'); sys.exit({code})"
        )
        return [sys.executable, "-c", script]

    monkeypatch.setattr(preflight, "gate_command", gate_command)
    monkeypatch.setattr(preflight.selection, "expand_from_coverage", lambda path, modules: ["pkg_a.util"])
    monkeypatch.setattr(
        preflight.selection,
        "tests_for_modules",
        lambda config, modules: ["libs/pkg_a/tests/boundary/test_boundary.py"],
    )
    patched = dataclasses.replace(host_cfg, base_ratio=1.0)
    code = preflight.run_selected(
        patched,
        changed=["backend/libs/pkg_a/src/pkg_a/util.py"],
        pytest_cmd=PASS_CMD,
    )
    assert code == 0
    assert seen["env_manifest"] == str((repo / ".cache/test/system_host/runtime.json").resolve())
    assert seen["env_run"]
    calls = _calls(repo)
    assert calls.count("start") == 1
    assert calls.count("stop") == 1
    assert calls.count("flush") == 2
    assert calls == ["start", "flush", "gate", "flush", "gate", "stop"]


def test_run_selected_host_failures(repo: Path, monkeypatch, capsys) -> None:
    """宿主启动失败不跑 pytest；刷盘失败门禁失败且不调用门禁。"""
    host_cfg = _enable_host(repo)
    pytest_calls: list[int] = []
    monkeypatch.setattr(preflight, "run_pytest_once", lambda *args: pytest_calls.append(1) or (0, []))
    monkeypatch.setenv("MINI_FAIL", "start")
    code = preflight.run_selected(
        host_cfg,
        changed=["backend/libs/pkg_a/src/pkg_a/util.py"],
        pytest_cmd=PASS_CMD,
    )
    assert code == 1
    assert pytest_calls == []
    assert "启动宿主失败" in capsys.readouterr().err

    monkeypatch.delenv("MINI_FAIL")
    monkeypatch.setenv("MINI_FAIL", "flush")
    gate_called: list[int] = []

    def gate(*args):
        gate_called.append(1)
        return [sys.executable, "-c", "pass"]

    monkeypatch.setattr(preflight, "gate_command", gate)
    code = preflight.run_selected(
        host_cfg,
        changed=["backend/libs/pkg_a/src/pkg_a/util.py"],
        pytest_cmd=PASS_CMD,
    )
    assert code == 1
    assert pytest_calls
    assert gate_called == []
    assert "宿主覆盖率刷盘失败" in capsys.readouterr().err


def test_preflight_test_segment_host_lifecycle(repo: Path, monkeypatch, capsys) -> None:
    """预检全部测试类型步骤共享一次启停；启动 / 停止失败分别登记失败并跳过测试步骤。"""
    monkeypatch.setenv("CI", "1")
    host_cfg = _enable_host(repo)
    steps = (
        Step(label="定向", type="scoped_tests", preset="scoped"),
        Step(label="全量", type="full_tests", preset="full"),
        Step(label="逐工程", type="project_tests", preset="full"),
    )
    base = dataclasses.replace(
        host_cfg,
        preflight=dataclasses.replace(host_cfg.preflight, steps=steps, self_tests=()),
    )
    seen: list[str] = []
    monkeypatch.setattr(preflight, "_run_scoped_step", lambda *a, **k: seen.append("scoped"))
    monkeypatch.setattr(preflight, "run_full_tests", lambda *a, **k: seen.append("full"))
    monkeypatch.setattr(preflight, "run_project_tests", lambda *a, **k: seen.append("project"))
    assert preflight.run_preflight(base, mode="scoped", jobs="off", no_cov=False, no_scope=False, from_push=True) == 0
    assert seen == ["scoped"]
    calls = _calls(repo)
    assert calls.count("start") == 1
    assert calls.count("stop") == 1

    seen.clear()
    (repo / "backend" / "calls.log").unlink()
    assert preflight.run_preflight(base, mode="full", jobs="off", no_cov=False, no_scope=False, from_push=True) == 0
    assert seen == ["full", "project"]
    calls = _calls(repo)
    assert calls.count("start") == 1
    assert calls.count("stop") == 1

    seen.clear()
    (repo / "backend" / "calls.log").unlink()
    monkeypatch.setenv("MINI_FAIL", "start")
    assert preflight.run_preflight(base, mode="full", jobs="off", no_cov=False, no_scope=False, from_push=True) == 1
    assert seen == []
    assert "测试宿主启动失败" in capsys.readouterr().err
    assert preflight.run_preflight(base, mode="scoped", jobs="off", no_cov=False, no_scope=False, from_push=True) == 1
    assert seen == []
    assert "测试宿主启动失败" in capsys.readouterr().err

    monkeypatch.setenv("MINI_FAIL", "stop")
    assert preflight.run_preflight(base, mode="scoped", jobs="off", no_cov=False, no_scope=False, from_push=True) == 1
    assert "测试宿主停止失败" in capsys.readouterr().err


def test_run_full_tests_flush_before_gate(repo: Path, monkeypatch) -> None:
    """全量测试段在覆盖率门禁前调用当前宿主刷盘；刷盘失败记失败并跳过门禁。"""
    monkeypatch.setenv("CI", "1")
    host_cfg = _enable_host(repo)
    monkeypatch.setattr(preflight, "execute", lambda *a, **k: True)
    budget = preflight.Budget(step_seconds=30, total_seconds=30)
    failures: list[str] = []
    with system_host.managed_host(host_cfg):
        preflight.run_full_tests(host_cfg, budget, failures, jobs="off", no_cov=False)
    assert failures == []
    assert _calls(repo).count("flush") == 1

    monkeypatch.setenv("MINI_FAIL", "flush")
    failures = []
    with system_host.managed_host(host_cfg):
        preflight.run_full_tests(host_cfg, budget, failures, jobs="off", no_cov=False)
    assert failures == ["覆盖率：全量门禁（宿主刷盘失败）"]
