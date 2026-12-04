"""预检引擎与定向执行器用例。"""

from __future__ import annotations

import dataclasses
import io
import subprocess
import sys
from pathlib import Path

import pytest

from engkit import guard, preflight

_PY = f'"{sys.executable}"'
"""解释器命令（带引号，避免 Windows 路径被 shlex 拆分）。"""

PASS_CMD = f"{_PY} -c pass"
"""恒成功的执行器前缀。"""

SLOW_SCRIPT = "import time\nfor i in range(20):\n    print(i, flush=True)\n    time.sleep(0.3)\n"
"""持续输出的慢脚本（用于超时判定）。"""

SLOW_CMD = f'{_PY} -c "import time\nfor i in range(20):\n    print(i, flush=True)\n    time.sleep(0.3)"'
"""持续输出的慢命令（供执行器超时判定）。"""


@pytest.fixture(autouse=True)
def _ci(monkeypatch):
    """预检默认在 CI 环境下运行（跳过未包装拦截）。"""
    monkeypatch.setenv("CI", "1")


def test_jobs_args() -> None:
    """并行档位解析。"""
    assert preflight.jobs_args("auto") == ("-n", "auto")
    assert preflight.jobs_args("4") == ("-n", "4")
    assert preflight.jobs_args("off") == ()
    assert preflight.jobs_args("") == ()
    with pytest.raises(ValueError, match="取值非法"):
        preflight.jobs_args("abc")


def test_describe_jobs() -> None:
    """并行档位描述。"""
    assert "并行 -n auto" in preflight.describe_jobs("auto")
    assert preflight.describe_jobs("off") == "串行（--jobs off）"


def test_parallel_args_with_xdist(monkeypatch, cfg) -> None:
    """装了 pytest-xdist 时按档位给出并行参数。"""
    monkeypatch.setattr(preflight, "xdist_available", lambda config, cwd: True)
    assert preflight.parallel_args(cfg, "auto") == ("-n", "auto")
    assert preflight.parallel_args(cfg, "4") == ("-n", "4")
    assert preflight.parallel_args(cfg, "off") == ()


def test_parallel_args_passes_pytest_workdir(monkeypatch, cfg, tmp_path) -> None:
    """探测按 pytest 实际工作目录执行（避免仓根 `uv run` 误判未装 xdist）。"""
    seen: list[Path] = []

    def fake_probe(config, cwd):
        seen.append(cwd)
        return True

    monkeypatch.setattr(preflight, "xdist_available", fake_probe)
    assert preflight.parallel_args(cfg, "auto", tmp_path) == ("-n", "auto")
    assert seen == [tmp_path]


def test_parallel_args_degrades_without_xdist(monkeypatch, capsys, cfg) -> None:
    """未装 pytest-xdist 时显式降级为串行（打印原因，不静默失败）。"""
    monkeypatch.setattr(preflight, "xdist_available", lambda config, cwd: False)
    assert preflight.parallel_args(cfg, "auto") == ()
    assert "并行降级" in capsys.readouterr().out


def test_xdist_probe_uses_configured_interpreter(cfg) -> None:
    """探测走配置的解释器：可用即 True，解释器不存在即 False（不抛异常）。"""
    assert preflight.xdist_available(cfg) is True
    missing = dataclasses.replace(
        cfg, coverage=dataclasses.replace(cfg.coverage, interpreter="definitely-missing-interpreter")
    )
    assert preflight.xdist_available(missing) is False


def test_xdist_probe_timeout_degrades(monkeypatch, cfg) -> None:
    """探测超时按「不可用」处理（不阻塞预检）。"""

    def boom(*args, **kwargs):
        raise subprocess.TimeoutExpired("x", 1)

    monkeypatch.setattr(preflight.subprocess, "run", boom)
    assert preflight.xdist_available(cfg) is False


def test_run_selected_uses_config_base(monkeypatch, cfg) -> None:
    """未显式给基准时按仓配置的 `[preflight].since` 取变更（不静默零变更）。"""
    captured: dict[str, str] = {}

    def fake_read(root, **kwargs):
        captured.update(kwargs)
        return []

    monkeypatch.setattr(preflight.selection, "read_changed", fake_read)
    assert preflight.run_selected(cfg) == 0
    assert captured["changed_from"] == cfg.preflight.since


def test_expand(cfg) -> None:
    """占位符替换。"""
    cmd = preflight.expand(cfg, ("{python}", "-c", "print('{root}')", "{config}", "plain"))
    assert cmd[0] == sys.executable
    assert cmd[3] == str(cfg.path)
    assert cmd[4] == "plain"


def test_step_applies(cfg) -> None:
    """档位过滤。"""
    steps = {step.label: step for step in cfg.preflight.steps}
    assert preflight.step_applies(steps["静态：echo"], "scoped") is True
    assert preflight.step_applies(steps["快档专用"], "fast") is True
    assert preflight.step_applies(steps["快档专用"], "scoped") is False


def test_execute_success(tmp_path: Path) -> None:
    """命令执行成功并收集输出。"""
    failures: list[str] = []
    captured: list[str] = []
    budget = preflight.Budget(step_seconds=30, total_seconds=30)
    ok = preflight.execute("echo", [sys.executable, "-c", "print('hi')"], tmp_path, budget, failures, capture=captured)
    assert ok is True
    assert failures == []
    assert captured == ["hi"]


def test_execute_failure(tmp_path: Path) -> None:
    """命令失败计入失败项。"""
    failures: list[str] = []
    budget = preflight.Budget(step_seconds=30, total_seconds=30)
    assert preflight.execute("bad", [sys.executable, "-c", "raise SystemExit(2)"], tmp_path, budget, failures) is False
    assert failures == ["bad"]


def test_execute_optional_missing(tmp_path: Path) -> None:
    """可选步骤的命令缺失只跳过。"""
    failures: list[str] = []
    budget = preflight.Budget(step_seconds=30, total_seconds=30)
    assert preflight.execute("opt", ["definitely-missing-binary"], tmp_path, budget, failures, optional=True) is True
    assert failures == []
    assert preflight.execute("req", ["definitely-missing-binary"], tmp_path, budget, failures) is False
    assert failures


def test_execute_timeout(tmp_path: Path, capsys) -> None:
    """单步超时即中止并计入失败。"""
    failures: list[str] = []
    budget = preflight.Budget(step_seconds=30, total_seconds=30)
    ok = preflight.execute(
        "slow", [sys.executable, "-c", "import time; time.sleep(3)"], tmp_path, budget, failures, timeout=0.2
    )
    assert ok is False
    assert "单步超时" in failures[0]


def test_execute_budget_exhausted(tmp_path: Path) -> None:
    """总体预算耗尽即中止（不再执行后续步骤）。"""
    failures: list[str] = []
    budget = preflight.Budget(step_seconds=0.0, total_seconds=0.0)
    assert preflight.execute("x", [sys.executable, "-c", "pass"], tmp_path, budget, failures) is False
    assert budget.exhausted is True
    assert preflight.execute("y", [sys.executable, "-c", "pass"], tmp_path, budget, failures) is False


def test_self_test_selected(cfg) -> None:
    """自测按需判定（命中依赖 / 未命中）。"""
    entry = cfg.preflight.self_tests[0]
    assert preflight._self_test_selected(entry, ["scripts/tools/guard.py"]) is True
    assert preflight._self_test_selected(entry, ["scripts/tools/guard.py/x.py"]) is True
    assert preflight._self_test_selected(entry, ["docs/a.md"]) is False


def test_run_self_tests_force_all(cfg) -> None:
    """`--fast` / `--full` 档全跑。"""
    failures: list[str] = []
    budget = preflight.Budget(step_seconds=30, total_seconds=30)
    preflight.run_self_tests(cfg, budget, failures, force_all=True, mode="fast")
    assert failures == []


def test_run_self_tests_by_change(cfg, monkeypatch) -> None:
    """定向档按变更按需执行（命中 / 未命中）。"""
    failures: list[str] = []
    budget = preflight.Budget(step_seconds=30, total_seconds=30)
    monkeypatch.setattr(preflight, "_changes", lambda config: (["scripts/tools/guard.py"], True))
    preflight.run_self_tests(cfg, budget, failures, force_all=False, mode="scoped")
    assert failures == []
    monkeypatch.setattr(preflight, "_changes", lambda config: (["docs/a.md"], True))
    preflight.run_self_tests(cfg, budget, failures, force_all=False, mode="scoped")
    assert failures == []


def test_run_self_tests_unreliable(cfg, monkeypatch) -> None:
    """变更不可判定时全跑（不静默跳过）。"""
    failures: list[str] = []
    budget = preflight.Budget(step_seconds=30, total_seconds=30)
    monkeypatch.setattr(preflight, "_changes", lambda config: ([], False))
    preflight.run_self_tests(cfg, budget, failures, force_all=False, mode="scoped")
    assert failures == []


def test_gate_command(cfg) -> None:
    """门禁命令在配置的解释器里跑 engkit 自身，并固定落盘缺口明细。"""
    argv = preflight.gate_command(cfg, cfg.root / ".coverage", cfg.root / "r.json", ["pkg"], 100)
    assert argv[0] == "python"
    assert "engkit_main" in argv[-1]
    assert "--module" in argv[-1]
    assert "--gaps-out" in argv[-1]
    # 门禁子进程继承 pytest 工作目录（如 `backend`），必须显式带仓根配置，
    # 否则靠 cwd 探测会报「未找到 engkit.toml」（本地推送环实测）。
    assert f"'--config', {str(cfg.path)!r}" in argv[-1]


def test_run_pytest_once(tmp_path: Path) -> None:
    """单轮执行与超时。"""
    code, lines = preflight.run_pytest_once([sys.executable, "-c", "print('ok')"], tmp_path, None, None)
    assert code == 0
    assert lines == ["ok"]
    with pytest.raises(subprocess.TimeoutExpired):
        preflight.run_pytest_once([sys.executable, "-c", SLOW_SCRIPT], tmp_path, None, 0.2)


def test_metrics_summary() -> None:
    """度量行解析。"""
    lines = ["x", "[test-selection] picked=2/10 degraded=false rounds=1 cov=3 模块", "y"]
    assert preflight.metrics_summary(lines) == "picked=2/10（20.0%）degraded=false rounds=1 cov=3 模块"
    assert preflight.metrics_summary(["none"]) == ""
    assert "—" in preflight.metrics_summary(["[test-selection] picked=0/0 degraded=true rounds=1 cov=0 模块"])


def test_run_selected_invalid_jobs(cfg) -> None:
    """非法并行档位即退出 1。"""
    assert preflight.run_selected(cfg, changed=[], jobs="abc") == 1


def test_run_selected_no_tests(cfg) -> None:
    """无受影响测试时跳过 pytest。"""
    assert preflight.run_selected(cfg, changed=["docs/文档首页.md"]) == 0


def test_run_selected_bad_ref(cfg) -> None:
    """基准不可解析 ⇒ 退化全量并按退化集执行。"""
    code = preflight.run_selected(cfg, changed_from="no-such-ref", pytest_cmd=PASS_CMD, cov=False, allow_full=True)
    assert code == 0
    assert preflight.run_selected(cfg, changed_from="no-such-ref", pytest_cmd=PASS_CMD, cov=False) == 2


def test_run_selected_local_rejects_degraded(cfg, monkeypatch) -> None:
    """本地非授权调用若仍推导出退化全量 ⇒ 拒绝执行。"""
    degraded = preflight.selection.Selection(
        test_paths=tuple(),
        cov_modules=(),
        degraded=True,
        reason="全局配置 ⇒ 全量",
        picked=1,
        total=1,
        projects=(),
    )
    monkeypatch.setattr(preflight.selection, "build_selection", lambda *a, **k: degraded)
    assert preflight.run_selected(cfg, changed=["backend/pyproject.toml"]) == 2


def test_run_selected_no_backend(tmp_path: Path) -> None:
    """未配置后端即退出 1。"""
    from engkit.config import load

    repo = tmp_path / "r"
    repo.mkdir()
    (repo / "engkit.toml").write_text('[docs]\nroot = "docs"\n', encoding="utf-8")
    (repo / "docs").mkdir()
    assert preflight.run_selected(load(repo / "engkit.toml"), changed=[]) == 1


def test_run_selected_full_scope_falls_back_to_coverage_packages(cfg, monkeypatch, capsys) -> None:
    """全量档（无变更基准）门禁范围回落到仓登记覆盖包，否则基座包长期无门禁。"""
    seen: dict[str, tuple[str, ...]] = {}

    def gate(config, data_file, report, modules, fail_under):
        seen["modules"] = tuple(modules)
        return [sys.executable, "-c", "raise SystemExit(0)"]

    monkeypatch.setattr(preflight, "gate_command", gate)
    code = preflight.run_selected(cfg, changed=[], force_full=True, allow_full=True, pytest_cmd=PASS_CMD)
    assert code == 0
    assert seen["modules"] == ("pkg_a", "svc")
    assert "回落到仓登记覆盖包" in capsys.readouterr().out


def test_run_selected_changed_scope_not_widened(cfg, monkeypatch) -> None:
    """有变更时门禁范围仍按变更模块收敛（不因新兜底逻辑放大到全包）。"""
    seen: dict[str, tuple[str, ...]] = {}

    def gate(config, data_file, report, modules, fail_under):
        seen["modules"] = tuple(modules)
        return [sys.executable, "-c", "raise SystemExit(0)"]

    monkeypatch.setattr(preflight, "gate_command", gate)
    code = preflight.run_selected(cfg, changed=["backend/libs/pkg_a/src/pkg_a/util.py"], pytest_cmd=PASS_CMD)
    assert code == 0
    assert "svc" not in seen["modules"]


def test_run_selected_cov_pass(cfg, monkeypatch) -> None:
    """覆盖率门禁通过即返回 0。"""
    monkeypatch.setattr(preflight, "gate_command", lambda *args: [sys.executable, "-c", "raise SystemExit(0)"])
    code = preflight.run_selected(
        cfg,
        changed=["backend/libs/pkg_a/src/pkg_a/util.py"],
        pytest_cmd=PASS_CMD,
    )
    assert code == 0


def test_run_selected_gate_error(cfg, monkeypatch) -> None:
    """门禁环境错误即透传其退出码。"""
    monkeypatch.setattr(preflight, "gate_command", lambda *args: [sys.executable, "-c", "raise SystemExit(2)"])
    assert preflight.run_selected(cfg, changed=["backend/libs/pkg_a/src/pkg_a/util.py"], pytest_cmd=PASS_CMD) == 2


def test_run_selected_gate_fail_without_missing(cfg, monkeypatch) -> None:
    """覆盖率未达标但报告无缺行 ⇒ 退出 1。"""
    monkeypatch.setattr(preflight, "gate_command", lambda *args: [sys.executable, "-c", "raise SystemExit(1)"])
    monkeypatch.setattr(preflight.selection, "expand_from_coverage", lambda path, modules: [])
    assert preflight.run_selected(cfg, changed=["backend/libs/pkg_a/src/pkg_a/util.py"], pytest_cmd=PASS_CMD) == 1


def test_run_selected_expand_then_pass(cfg, monkeypatch) -> None:
    """扩圈增长后重跑并通过。"""
    calls = {"n": 0}

    def gate(*args):
        calls["n"] += 1
        code = 1 if calls["n"] == 1 else 0
        return [sys.executable, "-c", f"raise SystemExit({code})"]

    import dataclasses

    not_degraded = dataclasses.replace(cfg, base_ratio=1.0)
    monkeypatch.setattr(preflight, "gate_command", gate)
    monkeypatch.setattr(preflight.selection, "expand_from_coverage", lambda path, modules: ["pkg_a.util"])
    monkeypatch.setattr(
        preflight.selection, "tests_for_modules", lambda config, modules: ["libs/pkg_a/tests/boundary/test_boundary.py"]
    )
    code = preflight.run_selected(not_degraded, changed=["backend/libs/pkg_a/src/pkg_a/util.py"], pytest_cmd=PASS_CMD)
    assert code == 0
    assert calls["n"] == 2


def test_run_selected_degrade_full(cfg, monkeypatch) -> None:
    """扩圈无新增 ⇒ 退化工程级全量重跑；仍不达标即退出 1。"""
    import dataclasses

    monkeypatch.setattr(preflight, "gate_command", lambda *args: [sys.executable, "-c", "raise SystemExit(1)"])
    monkeypatch.setattr(preflight.selection, "expand_from_coverage", lambda path, modules: ["pkg_a.util"])
    monkeypatch.setattr(preflight.selection, "tests_for_modules", lambda config, modules: [])
    code = preflight.run_selected(
        dataclasses.replace(cfg, base_ratio=1.0),
        changed=["backend/libs/pkg_a/src/pkg_a/util.py"],
        pytest_cmd=PASS_CMD,
    )
    assert code == 1


def test_run_selected_rounds_exhausted(cfg, monkeypatch) -> None:
    """扩圈轮次用尽 ⇒ 退化工程级全量。"""
    import dataclasses

    monkeypatch.setattr(preflight, "gate_command", lambda *args: [sys.executable, "-c", "raise SystemExit(1)"])
    monkeypatch.setattr(preflight.selection, "expand_from_coverage", lambda path, modules: ["pkg_a.util"])
    monkeypatch.setattr(
        preflight.selection, "tests_for_modules", lambda config, modules: ["libs/pkg_a/tests/boundary/test_boundary.py"]
    )
    code = preflight.run_selected(
        dataclasses.replace(cfg, base_ratio=1.0),
        changed=["backend/libs/pkg_a/src/pkg_a/util.py"],
        pytest_cmd=PASS_CMD,
        max_rounds=0,
    )
    assert code == 1


def test_run_selected_pytest_failure(cfg) -> None:
    """测试失败即返回 1（13_09 起「跑完全部批再汇总」，不再透传单批退出码）。"""
    assert (
        preflight.run_selected(
            cfg,
            changed=["backend/libs/pkg_a/src/pkg_a/util.py"],
            pytest_cmd=f'{_PY} -c "raise SystemExit(5)"',
        )
        == 1
    )


def test_run_selected_passes_failure_detail_args(cfg, monkeypatch) -> None:
    """pytest 首轮即带 `-rf --tb=long`：失败摘要 + 完整 traceback 一次给全（不用重跑）。"""
    seen: dict[str, list[str]] = {}

    def fake_run(argv, workdir, env, limit):
        seen["argv"] = list(argv)
        return 0, []

    monkeypatch.setattr(preflight, "run_pytest_once", fake_run)
    code = preflight.run_selected(
        cfg,
        changed=["backend/libs/pkg_a/src/pkg_a/util.py"],
        pytest_cmd=PASS_CMD,
        cov=False,
    )
    assert code == 0
    argv = seen["argv"]
    assert "-rf" in argv
    assert argv[argv.index("-rf") + 1] == "--tb=long"


def test_mirror_writes_stream_and_log(tmp_path: Path) -> None:
    """`_Mirror` 把内容同时写到原流与日志句柄，并刷新两者。"""
    stream = io.StringIO()
    log_path = tmp_path / "last-run.log"
    with log_path.open("w", encoding="utf-8", newline="\n") as handle:
        mirror = preflight._Mirror(stream, handle)
        assert mirror.write("abc") == 3
        mirror.flush()
    assert stream.getvalue() == "abc"
    assert log_path.read_text(encoding="utf-8") == "abc"


def test_run_preflight_writes_full_log(cfg, monkeypatch, capsys) -> None:
    """预检完整输出（stdout + stderr）落盘，并在结尾打印日志绝对路径。"""

    def fake(config, **kwargs):
        print("[engkit] 标准输出")
        print("[engkit] 标准错误", file=sys.stderr)
        return 0

    monkeypatch.setattr(preflight, "_run_preflight", fake)
    code = preflight.run_preflight(cfg, mode="fast", jobs="off", no_cov=True, no_scope=True, from_push=True)
    assert code == 0
    log_path = cfg.root / cfg.preflight.gate.log_file
    text = log_path.read_text(encoding="utf-8")
    assert "[engkit] 标准输出" in text
    assert "[engkit] 标准错误" in text
    assert "完整运行日志" in capsys.readouterr().out


def test_run_preflight_without_log_file(cfg, monkeypatch) -> None:
    """`log_file` 为空串 ⇒ 不落盘，直接执行预检。"""
    gate = dataclasses.replace(cfg.preflight.gate, log_file="")
    config = dataclasses.replace(cfg, preflight=dataclasses.replace(cfg.preflight, gate=gate))
    monkeypatch.setattr(preflight, "_run_preflight", lambda *args, **kwargs: 0)
    assert preflight.run_preflight(config, mode="fast", jobs="off", no_cov=True, no_scope=True, from_push=True) == 0


def test_run_preflight_log_open_failure_falls_back(cfg, monkeypatch) -> None:
    """日志落点不可写（父路径是文件）⇒ 不落盘也不阻断预检，退出码原样透传。"""
    (cfg.root / "blocker").write_text("x", encoding="utf-8")
    gate = dataclasses.replace(cfg.preflight.gate, log_file="blocker/last-run.log")
    config = dataclasses.replace(cfg, preflight=dataclasses.replace(cfg.preflight, gate=gate))
    monkeypatch.setattr(preflight, "_run_preflight", lambda *args, **kwargs: 7)
    assert preflight.run_preflight(config, mode="fast", jobs="off", no_cov=True, no_scope=True, from_push=True) == 7


def test_run_selected_timeout(cfg) -> None:
    """单轮超时返回 124。"""
    code = preflight.run_selected(
        cfg,
        changed=["backend/libs/pkg_a/src/pkg_a/util.py"],
        pytest_cmd=SLOW_CMD,
        timeout=0.2,
    )
    assert code == preflight.TIMEOUT_CODE


def test_run_selected_full_retried(cfg, monkeypatch) -> None:
    """已退化全量后扩圈仍不收敛 ⇒ 直接退出 1（不再重复退化）。"""
    monkeypatch.setattr(preflight, "gate_command", lambda *args: [sys.executable, "-c", "raise SystemExit(1)"])
    monkeypatch.setattr(preflight.selection, "expand_from_coverage", lambda path, modules: ["pkg_a.util"])
    monkeypatch.setattr(preflight.selection, "tests_for_modules", lambda config, modules: [])
    code = preflight.run_selected(
        cfg,
        changed=["backend/libs/pkg_a/src/pkg_a/util.py"],
        pytest_cmd=PASS_CMD,
        force_full=True,
        allow_full=True,
    )
    assert code == 1
    assert (
        preflight.run_selected(
            cfg,
            changed=["backend/libs/pkg_a/src/pkg_a/util.py"],
            pytest_cmd=PASS_CMD,
            force_full=True,
        )
        == 2
    )


def test_run_scoped_step(cfg, monkeypatch) -> None:
    """定向段打印度量汇总并把失败计入失败项。"""
    budget = preflight.Budget(step_seconds=30, total_seconds=30)
    failures: list[str] = []

    def fake_run_selected(*args, **kwargs):
        print("[test-selection] picked=1/4 degraded=false rounds=1 cov=1 模块")
        return 0

    monkeypatch.setattr(preflight, "run_selected", fake_run_selected)
    preflight._run_scoped_step(
        cfg, budget, failures, jobs="auto", no_cov=False, changes=["backend/libs/pkg_a/src/pkg_a/util.py"]
    )
    assert failures == []


def test_run_scoped_step_failure(cfg, monkeypatch) -> None:
    """定向段失败登记失败项。"""
    budget = preflight.Budget(step_seconds=30, total_seconds=30)
    failures: list[str] = []
    monkeypatch.setattr(preflight, "run_selected", lambda *args, **kwargs: 3)
    preflight._run_scoped_step(
        cfg, budget, failures, jobs="auto", no_cov=True, changes=["backend/libs/pkg_a/src/pkg_a/core.py"]
    )
    assert failures


def test_run_scoped_step_no_tests(cfg) -> None:
    """无后端变更时跳过定向段。"""
    budget = preflight.Budget(step_seconds=30, total_seconds=30)
    failures: list[str] = []
    preflight._run_scoped_step(cfg, budget, failures, jobs="auto", no_cov=False, changes=["docs/a.md"])
    assert failures == []


def test_run_scoped_step_budget_exhausted(cfg) -> None:
    """预算耗尽即登记失败。"""
    budget = preflight.Budget(step_seconds=0.0, total_seconds=0.0)
    failures: list[str] = []
    preflight._run_scoped_step(
        cfg, budget, failures, jobs="auto", no_cov=False, changes=["backend/libs/pkg_a/src/pkg_a/util.py"]
    )
    assert budget.exhausted is True
    assert failures


def test_run_scoped_step_backend_error(tmp_path: Path) -> None:
    """未配置后端时定向段登记失败而不抛错。"""
    from engkit.config import load

    repo = tmp_path / "r"
    repo.mkdir()
    (repo / "engkit.toml").write_text('[docs]\nroot = "docs"\n', encoding="utf-8")
    (repo / "docs").mkdir()
    budget = preflight.Budget(step_seconds=30, total_seconds=30)
    failures: list[str] = []
    preflight._run_scoped_step(load(repo / "engkit.toml"), budget, failures, jobs="auto", no_cov=False, changes=[])
    assert failures


def test_run_full_and_project_tests(cfg, monkeypatch) -> None:
    """全量档：聚合全量 + 覆盖率门禁 + 逐工程范围。"""
    calls: list[str] = []

    def fake_execute(label, argv, cwd, budget, failures, **kwargs):
        calls.append(label)
        return True

    monkeypatch.setattr(preflight, "execute", fake_execute)
    budget = preflight.Budget(step_seconds=30, total_seconds=30)
    failures: list[str] = []
    preflight.run_full_tests(cfg, budget, failures, jobs="off", no_cov=False)
    preflight.run_full_tests(cfg, budget, failures, jobs="off", no_cov=True)
    preflight.run_project_tests(cfg, budget, failures, jobs="off")
    assert any("聚合全量" in item for item in calls)
    assert any("工程级范围" in item for item in calls)
    assert failures == []


def test_run_full_tests_local_skips(cfg, monkeypatch) -> None:
    """本地非 CI 不跑聚合全量。"""
    for name in guard.CI_ENVS:
        monkeypatch.delenv(name, raising=False)
    calls: list[str] = []
    monkeypatch.setattr(preflight, "execute", lambda label, *a, **k: calls.append(label) or True)
    budget = preflight.Budget(step_seconds=30, total_seconds=30)
    failures: list[str] = []
    preflight.run_full_tests(cfg, budget, failures, jobs="off", no_cov=False)
    assert calls == []
    assert failures == []


def test_run_project_tests_local_skips(cfg, monkeypatch) -> None:
    """本地非 CI 不跑工程级全量。"""
    for name in guard.CI_ENVS:
        monkeypatch.delenv(name, raising=False)
    calls: list[str] = []
    monkeypatch.setattr(preflight, "execute", lambda label, *a, **k: calls.append(label) or True)
    budget = preflight.Budget(step_seconds=30, total_seconds=30)
    failures: list[str] = []
    preflight.run_project_tests(cfg, budget, failures, jobs="off")
    assert calls == []
    assert failures == []


def test_run_project_tests_without_backend(tmp_path: Path, monkeypatch) -> None:
    """未配置后端时逐工程范围为空操作。"""
    from engkit.config import load

    repo = tmp_path / "r"
    repo.mkdir()
    (repo / "engkit.toml").write_text('[docs]\nroot = "docs"\n', encoding="utf-8")
    budget = preflight.Budget(step_seconds=30, total_seconds=30)
    failures: list[str] = []
    preflight.run_project_tests(load(repo / "engkit.toml"), budget, failures, jobs="off")
    assert failures == []


def test_self_test(cfg) -> None:
    """引擎自检通过。"""
    assert preflight.self_test(cfg) == 0


def test_self_test_failure(build_repo) -> None:
    """工程未登记即自检失败。"""
    from engkit.config import load

    root = build_repo(config='[docs]\nroot = "docs"\n[backend]\nroot = "backend"\n[preflight]\nsteps = []\n')
    assert preflight.self_test(load(root / "engkit.toml")) == 1


def test_run_preflight_local_rejected(monkeypatch, cfg, capsys) -> None:
    """本地手动调用预检一律拒绝（退出码 2，零步骤执行）。

    `is_ci()` 按 `CI_ENVS` 整张表判定（`GITLAB_CI` / `CI_JOB_ID` 等），只删 `CI` 在真实 CI 里仍判为
    CI 环境，故逐个清空——否则本用例只在本机能过、CI 必挂（2026-10-28 #1278 实测）。
    """
    for name in guard.CI_ENVS:
        monkeypatch.delenv(name, raising=False)
    assert preflight.run_preflight(cfg, mode="fast", jobs="off", no_cov=False, no_scope=False) == 2
    assert "推送的内部步骤" in capsys.readouterr().err


def test_run_preflight_invalid_jobs(cfg) -> None:
    """非法并行档位返回 1。"""
    assert preflight.run_preflight(cfg, mode="fast", jobs="abc", no_cov=False, no_scope=False, from_push=True) == 1


def test_run_preflight_fast(cfg) -> None:
    """快速档执行静态步骤与全跑自测。"""
    assert preflight.run_preflight(cfg, mode="fast", jobs="off", no_cov=True, no_scope=True, from_push=True) == 0


def test_run_preflight_budget_zero(cfg) -> None:
    """预算为零即中止并判失败。"""
    code = preflight.run_preflight(
        cfg,
        mode="fast",
        jobs="off",
        no_cov=True,
        no_scope=True,
        step_seconds=0.0,
        budget_seconds=0.0,
        from_push=True,
    )
    assert code == 1


def test_run_preflight_full_steps(cfg, monkeypatch) -> None:
    """全量档执行 full / scoped_tests / project_tests 三类步骤。"""
    from engkit.config import Step

    steps = (
        Step(label="定向", type="scoped_tests", preset="scoped"),
        Step(label="全量", type="full_tests", preset="full"),
        Step(label="逐工程", type="project_tests", preset="full"),
    )
    import dataclasses

    patched = dataclasses.replace(cfg, preflight=dataclasses.replace(cfg.preflight, steps=steps, self_tests=()))
    monkeypatch.setattr(preflight, "_run_scoped_step", lambda *args, **kwargs: None)
    monkeypatch.setattr(preflight, "run_full_tests", lambda *args, **kwargs: None)
    monkeypatch.setattr(preflight, "run_project_tests", lambda *args, **kwargs: None)
    assert (
        preflight.run_preflight(patched, mode="scoped", jobs="off", no_cov=False, no_scope=False, from_push=True) == 0
    )
    assert preflight.run_preflight(patched, mode="full", jobs="off", no_cov=False, no_scope=True, from_push=True) == 0


def test_tee(capsys) -> None:
    """输出同时进原流与缓冲。"""
    sink: list[str] = []
    import sys as system_sys

    tee = preflight.Tee(system_sys.stdout, sink)
    tee.write("a\nb")
    tee.flush()
    assert sink == ["a"]
    assert "a" in capsys.readouterr().out


def test_pack_paths_by_budget() -> None:
    """按字符预算分批：保序、不丢项、空清单返回空。"""
    paths = ["a.py", "bb.py", "ccc.py"]
    assert preflight.pack_paths(paths, 100) == [paths]
    assert preflight.pack_paths(paths, 6) == [["a.py"], ["bb.py"], ["ccc.py"]]
    assert preflight.pack_paths([], 6) == []


def test_collapse_to_dirs_folds_complete_directory(tmp_path: Path) -> None:
    """目录内测试文件全被选中 ⇒ 折叠为上层的目录目标。"""
    (tmp_path / "tests/a").mkdir(parents=True)
    (tmp_path / "tests/a/test_one.py").write_text("", encoding="utf-8")
    (tmp_path / "tests/a/test_two.py").write_text("", encoding="utf-8")
    paths = ["tests/a/test_one.py", "tests/a/test_two.py"]
    assert preflight.collapse_to_dirs(tmp_path, paths) == ["tests"]


def test_collapse_to_dirs_skips_target_that_guard_would_block(tmp_path: Path) -> None:
    """折叠目标会被全量守卫判成「全量」时不折叠（选测=100% 时提交环仍能跑起来）。"""
    (tmp_path / "services/msg/tests").mkdir(parents=True)
    paths: list[str] = []
    for index in range(3):
        name = f"test_{index}.py"
        (tmp_path / "services/msg/tests" / name).write_text("", encoding="utf-8")
        paths.append(f"services/msg/tests/{name}")

    assert preflight.collapse_to_dirs(tmp_path, paths, threshold=2) == paths
    assert preflight.collapse_to_dirs(tmp_path, paths, threshold=3) == ["services"]


def test_collapse_to_dirs_keeps_partial_directory(tmp_path: Path) -> None:
    """目录内有未选中的测试文件 ⇒ 不折叠（宁可多写路径，不多收用例）。"""
    (tmp_path / "tests/a").mkdir(parents=True)
    for name in ("test_one.py", "test_two.py", "test_extra.py"):
        (tmp_path / "tests/a" / name).write_text("", encoding="utf-8")
    paths = ["tests/a/test_one.py", "tests/a/test_two.py"]
    assert preflight.collapse_to_dirs(tmp_path, paths) == paths


def test_collapse_to_dirs_single_file_missing_dir_and_root(tmp_path: Path) -> None:
    """单文件 / 目录不存在 / 顶层文件 / 空清单都不折叠。"""
    (tmp_path / "tests/a").mkdir(parents=True)
    (tmp_path / "tests/a/test_only.py").write_text("", encoding="utf-8")
    assert preflight.collapse_to_dirs(tmp_path, ["tests/a/test_only.py"]) == ["tests/a/test_only.py"]
    ghost = ["ghost/test_x.py", "ghost/test_y.py"]
    assert preflight.collapse_to_dirs(tmp_path, ghost) == ghost
    assert preflight.collapse_to_dirs(tmp_path, ["top.py"]) == ["top.py"]
    assert preflight.collapse_to_dirs(tmp_path, []) == []


def test_collapse_to_dirs_skips_dependency_and_non_test_files(tmp_path: Path) -> None:
    """依赖目录与非测试命名文件不计入目录内集合（否则永远折叠不成）。"""
    (tmp_path / "tests/a").mkdir(parents=True)
    (tmp_path / "tests/.venv/x").mkdir(parents=True)
    (tmp_path / "tests/a/test_one.py").write_text("", encoding="utf-8")
    (tmp_path / "tests/a/test_two.py").write_text("", encoding="utf-8")
    (tmp_path / "tests/a/helper.py").write_text("", encoding="utf-8")
    (tmp_path / "tests/.venv/x/test_hidden.py").write_text("", encoding="utf-8")
    paths = ["tests/a/test_one.py", "tests/a/test_two.py"]
    assert preflight.collapse_to_dirs(tmp_path, paths) == ["tests"]


def test_run_selected_splits_long_argv(cfg, monkeypatch) -> None:
    """路径超预算 ⇒ 同一轮拆成多条命令逐批执行（结果与单条命令等价）。"""
    calls: list[list[str]] = []

    def fake_run(argv, cwd, env, timeout):
        calls.append(argv)
        return 0, []

    monkeypatch.setattr(preflight, "run_pytest_once", fake_run)
    monkeypatch.setattr(preflight, "collapse_to_dirs", lambda cwd, paths, *, threshold=None: list(paths))
    tiny = dataclasses.replace(cfg, pytest=dataclasses.replace(cfg.pytest, argv_budget=20))
    code = preflight.run_selected(
        tiny, changed=["backend/libs/pkg_a/src/pkg_a/util.py"], pytest_cmd=PASS_CMD, cov=False
    )
    assert code == 0
    assert len(calls) > 1
    assert all("-q" in argv for argv in calls)


def test_run_selected_logs_dir_collapse(cfg, monkeypatch, capsys) -> None:
    """折叠生效时打印「目录聚合」说明（便于复盘命令行为何变短）。"""
    monkeypatch.setattr(preflight, "run_pytest_once", lambda *args: (0, []))
    monkeypatch.setattr(preflight, "collapse_to_dirs", lambda cwd, paths, *, threshold=None: ["libs"])
    code = preflight.run_selected(cfg, changed=["backend/libs/pkg_a/src/pkg_a/util.py"], pytest_cmd=PASS_CMD, cov=False)
    assert code == 0
    assert "目录聚合" in capsys.readouterr().out


def test_run_selected_push_rejects_unresolvable_base(cfg, capsys) -> None:
    """推送环（offload_to_ci）遇基准不可解析的强制全量：拒绝并给出「全量交 CI」说明。"""
    code = preflight.run_selected(cfg, force_full=True, allow_full=False, offload_to_ci=True, pytest_cmd=PASS_CMD)
    assert code == 2
    assert "变更基准不可解析" in capsys.readouterr().err


def test_run_selected_push_rejects_degraded_selection(cfg, capsys) -> None:
    """推送环遇基准不可解析：拒绝本地推送（全量交 CI 但本地无覆盖证据）。"""
    code = preflight.run_selected(cfg, changed_from="no-such-ref", pytest_cmd=PASS_CMD, offload_to_ci=True)
    assert code == 2
    assert "拒绝本地推送" in capsys.readouterr().err


def test_run_selected_full_scope_without_backend_packages(tmp_path: Path) -> None:
    """全量档但仓里没有登记覆盖包：门禁不开启（cov_modules 保持为空，照常跑用例）。"""
    from engkit.config import load as load_cfg

    repo = tmp_path / "nb"
    repo.mkdir()
    (repo / "engkit.toml").write_text(
        '[docs]\nroot = "docs"\n\n[backend]\nroot = "backend"\ngroups = ["libs"]\n'
        'projects = ["libs/pkg_a"]\n\n[pytest]\ncwd = "backend"\n',
        encoding="utf-8",
    )
    (repo / "docs").mkdir()
    project = repo / "backend" / "libs" / "pkg_a"
    (project / "src" / "pkg_a").mkdir(parents=True)
    (project / "src" / "pkg_a" / "__init__.py").write_text("", encoding="utf-8")
    (project / "pyproject.toml").write_text('[project]\nname = "pkg_a"\nversion = "0.0.0"\n', encoding="utf-8")
    tests = project / "tests"
    tests.mkdir()
    (tests / "test_core.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    assert (
        preflight.run_selected(
            load_cfg(repo / "engkit.toml"), changed=[], force_full=True, allow_full=True, pytest_cmd=PASS_CMD
        )
        == 0
    )


def test_run_selected_push_reports_expand_offload(cfg, monkeypatch, capsys) -> None:
    """推送环扩圈无果：缺口模块交 CI 全量回归并本地判失败（不退化全量重跑）。"""
    selection_done = preflight.selection.Selection(
        test_paths=("backend/libs/pkg_a/tests/core/test_core.py",),
        cov_modules=("pkg_a",),
        degraded=False,
        reason="",
        picked=1,
        total=1,
        projects=("libs/pkg_a",),
    )
    monkeypatch.setattr(preflight.selection, "build_selection", lambda *a, **k: selection_done)
    monkeypatch.setattr(preflight, "gate_command", lambda *_a, **_k: [sys.executable, "-c", "raise SystemExit(1)"])
    monkeypatch.setattr(preflight.coverage, "cleanup", lambda _p: None)
    monkeypatch.setattr(preflight.selection, "expand_from_coverage", lambda *_a, **_k: ("pkg_a",))
    monkeypatch.setattr(preflight.selection, "tests_for_modules", lambda *_a, **_k: ())
    code = preflight.run_selected(
        cfg,
        changed=["backend/libs/pkg_a/src/pkg_a/util.py"],
        pytest_cmd=PASS_CMD,
        offload_to_ci=True,
    )
    assert code == 1
    assert "交 CI 全量回归" in capsys.readouterr().out


def test_scoped_step_reports_degrade_reason_and_offload(cfg, monkeypatch, capsys) -> None:
    """定向段：退化原因与「无可推导定向用例」都要显式打印（不静默跳过）。"""
    preview = preflight.selection.Selection(
        test_paths=(),
        cov_modules=(),
        degraded=True,
        reason="基础模块命中阈值 ⇒ 全量",
        picked=0,
        total=5,
        projects=("libs/pkg_a",),
        ci_offload=("pkg_a：本地选中 0/5，其余 5 个测试文件交 CI 全量回归",),
    )
    monkeypatch.setattr(preflight.selection, "build_selection", lambda *a, **k: preview)
    failures: list[str] = []
    budget = preflight.Budget(step_seconds=30, total_seconds=30)
    preflight._run_scoped_step(
        cfg, budget, failures, jobs="auto", no_cov=False, changes=["backend/libs/pkg_a/src/pkg_a/util.py"]
    )
    printed = capsys.readouterr().out
    assert "退化：基础模块命中阈值 ⇒ 全量" in printed
    assert "无可推导的本地定向用例" in printed
    assert failures == []
