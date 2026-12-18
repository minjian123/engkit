"""预检引擎与定向执行器（`engkit preflight` / `engkit run-selected`）。

引擎只做调度：变更检测、档位过滤、预算护栏、步骤执行、自测按需、覆盖率门禁与扩圈、度量输出；
**具体校验命令一律来自仓配置**（`engkit.toml` 的 `[[preflight.steps]]`），包内不内置任何仓专属步骤。
"""

from __future__ import annotations

import contextlib
import dataclasses
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import checks, coverage, gitutil, guard, preflight_gate, selection, steps_reuse, system_host
from .config import Config, SelfTest, Step
from .console import error as host_error
from .console import finish, note, out, section

DEFAULT_JOBS = "auto"
"""缺省并行档位。"""

_OFF_VALUES = ("", "off", "none", "0")
"""串行取值。"""

_POSITIVE_INT = re.compile(r"[1-9]\d*")
"""正整数形态。"""

_METRICS_RE = re.compile(r"\[test-selection\] picked=(\d+)/(\d+) degraded=(true|false) rounds=(\d+) cov=(\d+) 模块")
"""执行器度量行（供预检汇总）。"""

TIMEOUT_CODE = 124
"""单轮超时退出码（与既有口径一致）。"""

PUSH_MAX_TOTAL_SECONDS = 600.0
"""单次 `engkit push` 全链路（预检 + git push）硬上限（秒）。

常量而非配置项：CLI 的 `--budget-seconds` / `--step-seconds` 一律被 `min(请求值, 600)` 封顶，
任何仓、任何档位都绕不过；CI 手动 `engkit preflight` 不受此限（CI 靠 runner / 分片横向扩）。
口径见《工程化工具包说明》§4.7。
"""

_PYTEST_ELAPSED_RE = re.compile(r"in ([\d.]+)s \(0:")
"""pytest 结论行的单轮耗时（供耗时汇总逐轮列出）。"""

_PYTEST_PASSED_RE = re.compile(r"(\d+) passed")
"""pytest 结论行的通过数。"""

_PYTEST_FAILED_RE = re.compile(r"(\d+) failed")
"""pytest 结论行的失败数。"""

_PYTEST_ERROR_RE = re.compile(r"(\d+) errors?")
"""pytest 结论行的错误数。"""

_LOCK_MARK = "database is locked"
"""SQLite 锁冲突标记（批级摘要按它计数，不改任何等待参数）。"""

_BATCH_SERVICE_TOP = 3
"""批级摘要里展示的服务构成个数。"""


DEFAULT_ARGV_BUDGET = 6000
"""单条 pytest 命令的路径参数字符预算。

Windows 命令行上限约 32767 字符：退化全量时把数百个测试路径拼进一条命令，会在启动子进程前
直接失败（`WinError 206 文件名或扩展名太长`），整轮预检崩掉。取 6000 留出解释器、插件与转义余量。
"""

_PYTEST_TEST_GLOBS = ("test_*.py", "*_test.py")
"""pytest 缺省 `python_files` 口径（目录聚合时用于核对目录内可收集文件）。"""

_SKIP_SCAN_DIRS = frozenset({".venv", "venv", "node_modules", "__pycache__", ".git", ".cache", ".pytest_cache"})
"""扫盘跳过的目录（依赖 / 缓存，与`norecursedirs`口径一致）。"""


@dataclass
class Budget:
    """预算护栏：单步 / 总体耗时双上限。

    Attributes:
        step_seconds: 单步耗时上限（秒）。
        total_seconds: 总体耗时上限（秒）。
        started: 起始时刻。
        exhausted: 总体预算是否已耗尽。
    """

    step_seconds: float
    total_seconds: float
    started: float = field(default_factory=time.monotonic)
    exhausted: bool = False
    timings: list[tuple[str, float, str]] = field(default_factory=list)
    test_rounds: list[float] = field(default_factory=list)
    ci_offload: tuple[str, ...] = ()

    def remaining(self) -> float:
        """总体剩余预算（秒；可为负）。"""
        return self.total_seconds - (time.monotonic() - self.started)

    def record(self, label: str, seconds: float, kind: str = "static") -> None:
        """记一步耗时（`kind` = `static` 静态与护栏 / `tests` 定向测试段）。

        Args:
            label: 步骤标签。
            seconds: 本步耗时（秒）。
            kind: 耗时归类。
        """
        self.timings.append((label, seconds, kind))


def cap_push_budget(step: float, total: float, *, from_push: bool) -> tuple[float, float]:
    """推送入口的预算封顶（CLI 不可越过 600s 硬上限）。

    Args:
        step: 请求的单步预算（秒）。
        total: 请求的总体预算（秒）。
        from_push: 是否由 `engkit push` 触发（CI 手动预检不封顶）。

    Returns:
        tuple[float, float]: （单步, 总体）实际生效预算。
    """
    if not from_push:
        return (step, total)
    return (min(step, PUSH_MAX_TOTAL_SECONDS), min(total, PUSH_MAX_TOTAL_SECONDS))


class Tee:
    """把输出同时写到原流与缓冲区（便于从子步骤输出里取度量行）。"""

    def __init__(self, stream: Any, sink: list[str]) -> None:
        """初始化。

        Args:
            stream: 原输出流。
            sink: 行缓冲（写入内容按行追加）。
        """
        self._stream = stream
        self._sink = sink
        self._buffer = ""

    def write(self, data: str) -> int:
        """写内容（原流实时透传，同时按行收集）。

        Args:
            data: 文本。

        Returns:
            int: 写入长度。
        """
        self._buffer += data
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            self._sink.append(line)
        return self._stream.write(data)

    def flush(self) -> None:
        """刷新原流。"""
        self._stream.flush()


class _Mirror:
    """把输出同时写到原流与日志句柄（stdout / stderr 共用同一句柄，保证行序不交错）。"""

    def __init__(self, stream: Any, handle: Any) -> None:
        """初始化。

        Args:
            stream: 原输出流（`sys.stdout` / `sys.stderr`）。
            handle: 已打开的日志文件句柄（UTF-8 / LF）。
        """
        self._stream = stream
        self._handle = handle

    def write(self, data: str) -> int:
        """写内容（原流实时透传，同时落盘）。

        Args:
            data: 文本。

        Returns:
            int: 写入长度。
        """
        self._stream.write(data)
        self._handle.write(data)
        return len(data)

    def flush(self) -> None:
        """刷新原流与日志句柄。"""
        self._stream.flush()
        self._handle.flush()


def jobs_args(value: str) -> tuple[str, ...]:
    """把并行档位取值转换为 pytest 参数。

    Args:
        value: `auto` / 正整数 / `off`（含 `none` / `0` / 空串）。

    Returns:
        tuple[str, ...]: pytest 并行参数（空元组表示串行）。

    Raises:
        ValueError: 取值非法。
    """
    normalized = value.strip().lower()
    if normalized in _OFF_VALUES:
        return ()
    if normalized == "auto":
        return ("-n", "auto")
    if _POSITIVE_INT.fullmatch(normalized):
        return ("-n", normalized)
    raise ValueError(f"--jobs 取值非法：{value!r}（合法：auto / 正整数 / off）")


def describe_jobs(value: str) -> str:
    """并行档位的可读描述。

    Args:
        value: 档位取值。

    Returns:
        str: 如 `并行 -n auto` / `串行（--jobs off）`。
    """
    args = jobs_args(value)
    return f"并行 {' '.join(args)}" if args else "串行（--jobs off）"


def xdist_available(cfg: Config, cwd: Path | None = None) -> bool:
    """**pytest 那个解释器**里是否装了 pytest-xdist（`-n` 参数由它提供）。

    说明：分发包名 `pytest-xdist`、可导入模块名 `xdist`；探测必须用真正跑 pytest 的解释器
    （各仓的包装脚本可能由系统 Python 启动、pytest 却跑在 `uv run` 的 venv 里，用本进程判定会误报）。
    还必须用**与 pytest 相同的工作目录**：`uv run` 在子目录 / 仓根会解析到不同环境，在仓根探测
    会把「backend 里装了 xdist」误判成未装。

    Args:
        cfg: 仓配置（解释器取 `[coverage].interpreter`，缺省用当前解释器）。
        cwd: 探测工作目录（缺省仓根；调用方应传 pytest 实际工作目录）。

    Returns:
        bool: 已安装返回 True。
    """
    # 配置值可能带 `uv run python` 这类前缀（按 shlex 拆分）；缺省直接用当前解释器（不能再走 shlex：
    # Windows 路径里的反斜杠会被当转义符吃掉）
    prefix = shlex.split(cfg.coverage.interpreter) if cfg.coverage.interpreter else [sys.executable]
    try:
        completed = subprocess.run(
            [*prefix, "-c", "import xdist"],
            cwd=cwd or cfg.root,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


def parallel_args(cfg: Config, value: str, cwd: Path | None = None) -> tuple[str, ...]:
    """并行参数；未装 pytest-xdist 时**显式降级**为串行（不静默、不整条预检失败）。

    各仓测试框架插件不一定齐备（新仓尤甚），引擎不假定 `-n` 一定可用：缺装即打印降级原因并串行。

    Args:
        cfg: 仓配置。
        value: 并行档位取值（`auto` / 正整数 / `off`）。
        cwd: 探测工作目录（缺省仓根；调用方传 pytest 实际工作目录）。

    Returns:
        tuple[str, ...]: pytest 并行参数（空元组表示串行）。

    Raises:
        ValueError: 取值非法。
    """
    args = jobs_args(value)
    if args and not xdist_available(cfg, cwd):
        note("并行降级：pytest 解释器未安装 pytest-xdist ⇒ 串行执行（装上即可恢复并行）")
        return ()
    return args


def expand(cfg: Config, cmd: tuple[str, ...]) -> list[str]:
    """替换命令中的占位符（`{python}` / `{root}` / `{config}`）。

    Args:
        cfg: 仓配置。
        cmd: 命令模板。

    Returns:
        list[str]: 替换后的命令。
    """
    mapping = {"{python}": sys.executable, "{root}": str(cfg.root), "{config}": str(cfg.path)}
    return [mapping.get(token, token) for token in cmd]


def step_applies(step: Step, mode: str) -> bool:
    """步骤是否在当前档位执行。

    全量档同时执行 `scoped` 步骤：本地 `push --full` 仍要跑定向用例（全量测试只由 CI 执行）。

    Args:
        step: 步骤。
        mode: 档位（`scoped` / `fast` / `full`）。

    Returns:
        bool: 适用返回 True。
    """
    if step.preset == "always":
        return True
    if mode == "full":
        return step.preset in ("full", "scoped")
    return step.preset == mode


def _resolve_cwd(cfg: Config, rel: str) -> Path:
    """把仓根相对目录解析为绝对路径。

    Args:
        cfg: 仓配置。
        rel: 相对路径（空串取预检缺省）。

    Returns:
        Path: 绝对路径。
    """
    return cfg.root / (rel or cfg.preflight.cwd)


def _execute_raw(
    label: str,
    argv: list[str],
    cwd: Path,
    budget: Budget,
    failures: list[str],
    *,
    timeout: float | None = None,
    env: dict[str, str] | None = None,
    capture: list[str] | None = None,
    optional: bool = False,
) -> bool:
    """执行一条命令（受预算护栏约束，逐行实时透传；耗时由 `execute` 统一记录）。

    Args:
        label: 步骤标签。
        argv: 命令与参数。
        cwd: 工作目录。
        budget: 预算护栏。
        failures: 失败收集列表。
        timeout: 本步显式超时（秒）。
        env: 子进程环境变量。
        capture: 传入列表时收集全部输出行。
        optional: 命令不存在时只打印跳过、不计失败。

    Returns:
        bool: 是否成功。
    """
    if budget.exhausted:
        return False
    remaining = budget.remaining()
    if remaining <= 0:
        out(f"\n[engkit] {label}\n  中止（总体预算 {budget.total_seconds:.0f}s 已耗尽；全量交 CI）")
        budget.exhausted = True
        failures.append(f"预算护栏（总体超时）：{label}")
        return False
    limit = min(timeout, remaining) if timeout is not None else min(budget.step_seconds, remaining)
    out(f"\n[engkit] {label}\n  $ {' '.join(argv)}")
    started = time.monotonic()
    try:
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
    except FileNotFoundError:
        if optional:
            note(f"跳过（未安装：{argv[0]}；{_elapsed(started)}）")
            return True
        failures.append(f"{label}（命令不存在：{argv[0]}）")
        note(f"失败（命令不存在：{argv[0]}；{_elapsed(started)}）")
        return False

    collected: list[str] = []
    reader = threading.Thread(target=_pump, args=(process, collected), daemon=True)
    reader.start()
    try:
        returncode = process.wait(timeout=limit)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
        reader.join(timeout=5)
        failures.append(f"预算护栏（单步超时 {limit:.0f}s）：{label}")
        note(f"超时中止（{limit:.0f}s；已耗时 {_elapsed(started)}）")
        return False
    reader.join()
    if capture is not None:
        capture.extend(collected)
    if returncode != 0:
        failures.append(label)
        note(f"失败（退出码 {returncode}；{_elapsed(started)}）")
        return False
    note(f"通过（{_elapsed(started)}）")
    return True


def execute(
    label: str,
    argv: list[str],
    cwd: Path,
    budget: Budget,
    failures: list[str],
    *,
    timeout: float | None = None,
    env: dict[str, str] | None = None,
    capture: list[str] | None = None,
    optional: bool = False,
) -> bool:
    """执行一条命令并把耗时记入预算（供结论段汇总慢点）。

    Args:
        label: 步骤标签。
        argv: 命令与参数。
        cwd: 工作目录。
        budget: 预算护栏。
        failures: 失败收集列表。
        timeout: 本步显式超时（秒）。
        env: 子进程环境变量。
        capture: 传入列表时收集全部输出行。
        optional: 命令不存在时只打印跳过、不计失败。

    Returns:
        bool: 是否成功。
    """
    started = time.monotonic()
    ok = _execute_raw(
        label,
        argv,
        cwd,
        budget,
        failures,
        timeout=timeout,
        env=env,
        capture=capture,
        optional=optional,
    )
    budget.record(label, time.monotonic() - started)
    return ok


def _elapsed(started: float) -> str:
    """把起点时刻换算成「已耗时」文本（步骤耗时可见，供定位推送环慢步骤）。

    Args:
        started: `time.monotonic()` 起点。

    Returns:
        str: 形如 `1.2s` 的耗时文本。
    """
    return f"{time.monotonic() - started:.1f}s"


def _run_reused(
    cfg: Config,
    label: str,
    argv: list[str],
    declared: tuple[str, ...],
    changed: list[str],
    cwd: Path,
    budget: Budget,
    failures: list[str],
    *,
    optional: bool = False,
) -> None:
    """执行一条命令步骤：先查复用，未命中才真跑（按结论写 / 删记录）。

    复用判定全部在 `steps_reuse`：此处只负责「命中即跳过、未命中即执行」的编排。
    任何复用侧异常都表现为「未命中」，即回退真跑（fail-open 到执行）。

    Args:
        cfg: 仓配置。
        label: 步骤标签。
        argv: 已展开占位符的命令。
        declared: 显式输入前缀（空表示按命令形态推断）。
        changed: 当次改动文件。
        cwd: 工作目录。
        budget: 预算护栏。
        failures: 失败收集列表。
        optional: 命令缺失时是否只跳过、不计失败。
    """
    key = steps_reuse.key_for(cfg, argv, declared, changed)
    if key is not None:
        hit = steps_reuse.lookup(cfg, key)
        if hit is not None:
            out(f"\n[engkit] {label}\n  复用（上次通过于 {hit.passed_at}，耗时 {hit.duration:.1f}s；命令与输入未变）")
            return
    started = time.monotonic()
    ok = execute(label, argv, cwd, budget, failures, optional=optional)
    if key is None:
        return
    if ok:
        steps_reuse.record(cfg, key, label, time.monotonic() - started)
    else:
        steps_reuse.forget(cfg, key)


def _execute_step(cfg: Config, step: Step, changed: list[str], budget: Budget, failures: list[str]) -> None:
    """执行一个 `command` 步骤（含范围收敛与结果复用）。

    Args:
        cfg: 仓配置。
        step: 步骤。
        changed: 当次改动文件。
        budget: 预算护栏。
        failures: 失败收集列表。
    """
    argv = _apply_scope(cfg, step, expand(cfg, step.cmd), changed)
    _run_reused(
        cfg,
        step.label,
        argv,
        step.inputs,
        changed,
        _resolve_cwd(cfg, step.cwd),
        budget,
        failures,
        optional=step.optional,
    )


def _apply_scope(cfg: Config, step: Step, argv: list[str], changed: list[str]) -> list[str]:
    """按步骤 `scope` 收敛检查范围。

    `changed-closure` 把命令中的仓根路径参数替换为「改动文件 + 反向依赖者」清单；
    任何退化（全局变更 / 闭包接近全仓 / 清单超命令行预算 / 闭包为空）都原样执行并打印原因。

    Args:
        cfg: 仓配置。
        step: 步骤。
        argv: 已展开占位符的命令。
        changed: 当次改动文件。

    Returns:
        list[str]: 实际执行的命令。
    """
    if step.scope != "changed-closure":
        return argv
    scope = selection.reverse_scope(cfg, changed)
    if scope.degraded:
        out(f"  静态范围退化：全仓（原因：{scope.reason}）")
        return argv
    if not scope.files:
        out("  静态范围退化：全仓（原因：闭包为空）")
        return argv
    joined = " ".join(scope.files)
    if len(joined) > DEFAULT_ARGV_BUDGET:
        out(f"  静态范围退化：全仓（原因：闭包清单 {len(joined)} 字符超出命令行预算 {DEFAULT_ARGV_BUDGET}）")
        return argv
    out(f"  静态范围：{len(scope.files)} 个文件（改动文件 + 反向依赖）")
    return _replace_root_path(cfg, argv, list(scope.files))


def _replace_root_path(cfg: Config, argv: list[str], files: list[str]) -> list[str]:
    """把命令里的仓根路径参数替换为文件清单（没有该参数时追加到末尾）。

    Args:
        cfg: 仓配置。
        argv: 命令。
        files: 文件清单。

    Returns:
        list[str]: 新命令。
    """
    root = str(cfg.root).rstrip("/")
    for index in range(len(argv) - 1, -1, -1):
        token = argv[index].rstrip("/")
        if token == "." or token == root:
            return [*argv[:index], *files, *argv[index + 1 :]]
    return [*argv, *files]


def _pump(process: subprocess.Popen[str], collected: list[str]) -> None:
    """逐行透传子进程输出并收集。

    Args:
        process: 子进程。
        collected: 收集列表。
    """
    assert process.stdout is not None
    for raw in process.stdout:
        line = raw.rstrip("\n")
        collected.append(line)
        print(line, flush=True)


def _changes(cfg: Config) -> tuple[list[str], bool]:
    """取本次变更与「基准可判定」标志。

    Args:
        cfg: 仓配置。

    Returns:
        tuple[list[str], bool]: （变更路径, 是否可判定）。
    """
    return gitutil.changes(cfg.root, cfg.preflight.since)


def _self_test_selected(entry: SelfTest, changes: list[str]) -> bool:
    """变更集是否触及该自测（脚本自身或任一依赖前缀）。

    Args:
        entry: 自测登记项。
        changes: 变更路径。

    Returns:
        bool: 执行返回 True。
    """
    for path in changes:
        for dep in entry.deps:
            if path == dep or path.startswith(dep if dep.endswith("/") else f"{dep}/"):
                return True
    return False


def run_self_tests(
    cfg: Config,
    budget: Budget,
    failures: list[str],
    *,
    force_all: bool,
    mode: str,
) -> None:
    """执行护栏自测（按需 / 全跑 / 变更不可判定时全跑）。

    Args:
        cfg: 仓配置。
        budget: 预算护栏。
        failures: 失败收集列表。
        force_all: 是否强制全跑（`--fast` / `--full` 档）。
        mode: 当前档位（用于输出说明）。
    """
    if not cfg.preflight.self_tests:
        return
    changes, reliable = _changes(cfg)
    if force_all:
        out(f"\n[engkit] 护栏自测：全跑（--{mode} 档保留全跑口径）")
    elif not reliable:
        out("\n[engkit] 护栏自测：变更不可判定 ⇒ 全跑（不静默跳过）")
    picked: list[SelfTest] = []
    for entry in cfg.preflight.self_tests:
        if not (force_all or not reliable or _self_test_selected(entry, changes)):
            out(f"\n[engkit] {entry.label}\n  跳过（变更未触及其依赖）")
            continue
        picked.append(dataclasses.replace(entry, cmd=tuple(expand(cfg, entry.cmd))))
    if not picked:
        return
    if cfg.preflight.checks_runner == "single":
        failures.extend(checks.run_batch(cfg, picked, changed=changes))
        return
    for entry in picked:
        _run_reused(cfg, entry.label, list(entry.cmd), entry.deps, changes, cfg.root, budget, failures)


def _coverage_env(cfg: Config, modules: list[str], cwd: Path) -> dict[str, str]:
    """构造覆盖率采集环境变量。

    Args:
        cfg: 仓配置。
        modules: 覆盖率目标模块（顶层包名去重）。
        cwd: pytest 工作目录。

    Returns:
        dict[str, str]: 子进程环境变量。
    """
    env = dict(os.environ)
    env[cfg.coverage.data_env] = str((cfg.root / cfg.coverage.data_file).resolve())
    env[cfg.coverage.source_env] = ",".join(sorted({module.split(".", 1)[0] for module in modules}))
    extra_paths = [str(cfg.root / item) for item in cfg.coverage.pythonpath]
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [*extra_paths, str(cwd), env.get("PYTHONPATH", "")]))
    return env


def gate_command(cfg: Config, data_file: Path, report: Path, modules: list[str], fail_under: float) -> list[str]:
    """构造覆盖率门禁命令（在配置的解释器里跑 engkit 自身，不要求预先安装）。

    Args:
        cfg: 仓配置。
        data_file: 采集数据文件基址。
        report: JSON 报告落点。
        modules: 门禁范围模块。
        fail_under: 门禁阈值。

    Returns:
        list[str]: 命令。
    """
    source_root = Path(__file__).resolve().parents[1].as_posix()
    args = [
        "coverage",
        # 显式传配置：门禁子进程继承 pytest 工作目录（如 `backend`），仓根配置不在该目录下，
        # 靠 cwd 探测会报「未找到 engkit.toml」。CI 从仓根跑不会踩到，本地推送环会。
        "--config",
        str(cfg.path),
        "--data-file",
        str(data_file),
        "--out",
        str(report),
        "--fail-under",
        str(fail_under),
    ]
    args.extend(["--gaps-out", str(data_file.parent / coverage.GAPS_TEXT_NAME)])
    for module in modules:
        args.extend(["--module", module])
    script = (
        "import sys; "
        f"sys.path.insert(0, {source_root!r}); "
        "from engkit.cli import main as engkit_main; "
        f"sys.exit(engkit_main({args!r}))"
    )
    interpreter = cfg.coverage.interpreter or cfg.pytest.cmd
    return [*shlex.split(interpreter), "-c", script]


def service_key(path: str) -> str:
    """推导测试目标所属的服务键（只影响装箱顺序，不改变跑哪些用例）。

    Args:
        path: 测试目标（相对 pytest 工作目录，posix 分隔）。

    Returns:
        str: `services/<名>/…` → `<名>`；`libs/<名>/…` → `libs-<名>`；其余 → `other`。
    """
    parts = path.split("/")
    if len(parts) > 1 and parts[0] == "services":
        return parts[1]
    if len(parts) > 1 and parts[0] == "libs":
        return f"libs-{parts[1]}"
    return "other"


def bucket_by_service(paths: list[str]) -> list[list[str]]:
    """按服务键分桶，桶按字符总量降序（等量按服务键升序，保证确定性）。

    Args:
        paths: 测试目标（相对 pytest 工作目录）。

    Returns:
        list[list[str]]: 各服务的目标（桶内保持输入顺序）；空输入返回空列表。
    """
    buckets: dict[str, list[str]] = {}
    for path in paths:
        buckets.setdefault(service_key(path), []).append(path)
    ordered = sorted(buckets.items(), key=lambda item: (-sum(len(path) + 1 for path in item[1]), item[0]))
    return [items for _key, items in ordered]


def _lightest_open_batch(sizes: list[int], sealed: list[bool]) -> int | None:
    """取当前字符量最小的非封口批（同量取序号小的，保证确定性）。

    Args:
        sizes: 各批已用字符数。
        sealed: 各批是否已封口（封口批不再接收新目标）。

    Returns:
        int | None: 批序号；无可用批返回 `None`。
    """
    best: int | None = None
    for index, size in enumerate(sizes):
        if sealed[index]:
            continue
        if best is None or size < sizes[best]:
            best = index
    return best


def _pack_round_robin(paths: list[str], budget: int) -> list[list[str]]:
    """按服务分桶轮转、逐桶取一个目标放进「当前字符最少」的批。

    轮转保证写密集服务不会整批聚堆（13_09 的末批写热点放大器）；单个目标自身超预算时
    独占一批并封口，避免把它与别的目标拼进同一条超长命令。

    Args:
        paths: 测试目标（相对 pytest 工作目录）。
        budget: 单批字符预算（含分隔空格）。

    Returns:
        list[list[str]]: 分批结果；空输入返回空列表。
    """
    buckets = bucket_by_service(paths)
    batches: list[list[str]] = []
    sizes: list[int] = []
    sealed: list[bool] = []
    while True:
        advanced = False
        for bucket in buckets:
            if not bucket:
                continue
            advanced = True
            path = bucket.pop(0)
            cost = len(path) + 1
            if cost > budget:
                batches.append([path])
                sizes.append(cost)
                sealed.append(True)
                continue
            target = _lightest_open_batch(sizes, sealed)
            if target is None or sizes[target] + cost > budget:
                batches.append([path])
                sizes.append(cost)
                sealed.append(False)
                continue
            batches[target].append(path)
            sizes[target] += cost
        if not advanced:
            break
    return batches


def pack_paths(paths: list[str], budget: int = DEFAULT_ARGV_BUDGET, *, round_robin: bool = False) -> list[list[str]]:
    """按字符预算把测试路径分批，保证单条命令不超命令行长度上限。

    Args:
        paths: 测试路径（相对 pytest 工作目录）。
        budget: 单批字符预算（含分隔空格）。
        round_robin: 是否按服务分桶轮转装箱（缺省关闭，保持顺序贪婪）。

    Returns:
        list[list[str]]: 分批结果（顺序贪婪保序；`paths` 为空返回空列表）。
    """
    if round_robin:
        return _pack_round_robin(paths, budget)
    batches: list[list[str]] = []
    current: list[str] = []
    size = 0
    for path in paths:
        cost = len(path) + 1
        if current and size + cost > budget:
            batches.append(current)
            current = []
            size = 0
        current.append(path)
        size += cost
    if current:
        batches.append(current)
    return batches


def _pack_service_batches(targets: list[str], budget: int) -> list[list[str]]:
    """按服务分桶后各自装箱：**绝不把两个服务的目标拼进同一批**。

    为什么必须按服务切：各服务的 `tests/__init__.py` 会让根级同名模块（`test_main.py` 等）在
    同一个 pytest 进程里互相遮蔽——后收集的那份会串到先导入的用例体上（2026-12-05 CI 实测：
    identity / notification 的探针用例实际跑的是 report 的用例体、断言取到 report 的响应体）。
    按服务切批等于给每个服务一个独立进程，与《测试规范》「服务套件分服务单独跑」一致。

    Args:
        targets: 目录折叠后的目标（相对 pytest 工作目录）。
        budget: 单批字符预算。

    Returns:
        list[list[str]]: 分批结果（桶按字符总量降序、桶内保序；目标集合与输入等价）。
    """
    batches: list[list[str]] = []
    for bucket in bucket_by_service(targets):
        batches.extend(pack_paths(bucket, budget))
    return batches


def batch_counts(lines: list[str]) -> tuple[int, int, int]:
    """从批输出里取（通过, 失败, 错误）计数（只看最后一条结论行）。

    Args:
        lines: 该批 pytest 输出行。

    Returns:
        tuple[int, int, int]: 计数；无结论行返回 `(0, 0, 0)`。
    """
    for line in reversed(lines):
        passed = _PYTEST_PASSED_RE.search(line)
        failed = _PYTEST_FAILED_RE.search(line)
        errors = _PYTEST_ERROR_RE.search(line)
        if passed is None and failed is None and errors is None:
            continue
        return (
            int(passed.group(1)) if passed else 0,
            int(failed.group(1)) if failed else 0,
            int(errors.group(1)) if errors else 0,
        )
    return (0, 0, 0)


def batch_services(batch: list[str]) -> str:
    """列出批内服务构成（按目标数降序，最多前三个）。

    Args:
        batch: 该批目标。

    Returns:
        str: 形如 `platform/notification/libs-core`；空批返回 `—`。
    """
    counts: dict[str, int] = {}
    for path in batch:
        key = service_key(path)
        counts[key] = counts.get(key, 0) + 1
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:_BATCH_SERVICE_TOP]
    return "/".join(key for key, _count in ordered) or "—"


def print_batch_summary(index: int, total: int, batch: list[str], lines: list[str], seconds: float) -> None:
    """打印批级摘要（目标数 / 服务构成 / 耗时 / 结果 / `database is locked` 次数）。

    Args:
        index: 批序号（从 1 起）。
        total: 本轮批数。
        batch: 该批目标。
        lines: 该批 pytest 输出行。
        seconds: 该批耗时（秒）。
    """
    passed, failed, errors = batch_counts(lines)
    locked = sum(1 for line in lines if _LOCK_MARK in line)
    out(
        f"[test-selection] 第 {index}/{total} 批完成：目标 {len(batch)} · 服务 {batch_services(batch)} · "
        f"{seconds:.1f}s · {passed} 通过 / {failed} 失败 / {errors} 错误 · database is locked {locked} 次"
    )


def _batch_labels(indexes: list[int]) -> str:
    """把批序号列表渲染成中文列举（空列表返回「无」）。

    Args:
        indexes: 批序号（升序）。

    Returns:
        str: 形如 `第 1、3 批`；空列表返回 `无`。
    """
    if not indexes:
        return "无"
    return "第 " + "、".join(str(index) for index in indexes) + " 批"


def _ancestor_dirs(rel: str) -> list[str]:
    """列出文件路径的全部祖先目录（不含文件名；从浅到深）。

    Args:
        rel: 相对路径（posix 分隔）。

    Returns:
        list[str]: 祖先目录。
    """
    parts = rel.split("/")[:-1]
    return ["/".join(parts[: index + 1]) for index in range(len(parts))]


def _scan_test_files(cwd: Path, directory: str) -> set[str]:
    """按 pytest 缺省收集口径列出目录下的测试文件。

    Args:
        cwd: pytest 工作目录（路径基准）。
        directory: 相对 `cwd` 的目录。

    Returns:
        set[str]: 相对 `cwd` 的测试文件路径；目录不存在返回空集。
    """
    root = cwd / directory
    if not root.is_dir():
        return set()
    found: set[str] = set()
    for path in root.rglob("*.py"):
        rel = path.relative_to(cwd).as_posix()
        if any(part in _SKIP_SCAN_DIRS for part in rel.split("/")):
            continue
        if not any(path.match(pattern) for pattern in _PYTEST_TEST_GLOBS):
            continue
        found.add(rel)
    return found


def collapse_to_dirs(cwd: Path, paths: list[str], *, threshold: int | None = None) -> list[str]:
    """把选中测试文件折叠为目录目标，缩短命令行。

    只做**保守**折叠：目录下按 pytest 缺省口径扫到的测试文件必须全部在选中集合内，且至少两个
    （否则没有收益）——宁可不折叠，也不能让目录参数多收集用例。

    另有一条**与全量守卫一致**的约束：折叠后的目标若会被守卫判成「全量」（目录内测试文件数超过
    `[guard].dir_test_threshold`），就不折叠，保持显式文件列表分批跑。

    > 为什么必须这样：选测命中率到 100% 时（改动落在被几乎所有用例 import 的枢纽模块），折叠会把
    > 一串合法文件收敛成 `pytest <服务目录>`，守卫按目录文件数立刻拒绝——**两套判据互相打架**，
    > 提交环永远跑不起来。这里让折叠尊重守卫口径，选测仍是定向运行，只是分批提交文件路径。

    Args:
        cwd: pytest 工作目录（路径基准）。
        paths: 选中测试文件（相对 `cwd`）。
        threshold: 目录判重阈值（`None` 表示不按守卫口径限制，仅用于历史调用）。

    Returns:
        list[str]: 折叠后的目标（目录 + 未覆盖的文件；顺序稳定）。
    """
    if not paths:
        return []
    selected = set(paths)
    candidates = sorted(
        {parent for path in paths for parent in _ancestor_dirs(path)},
        key=lambda item: (item.count("/"), item),
    )
    collapsed: list[str] = []
    covered: set[str] = set()
    for directory in candidates:
        if any(directory.startswith(f"{parent}/") for parent in collapsed):
            continue
        found = _scan_test_files(cwd, directory)
        if len(found) < 2 or not found <= selected:
            continue
        if threshold is not None and len(found) > threshold:
            continue
        collapsed.append(directory)
        covered |= found
    if not collapsed:
        return list(paths)
    return [*collapsed, *(path for path in paths if path not in covered)]


def run_pytest_once(
    argv: list[str], cwd: Path, env: dict[str, str] | None, timeout: float | None
) -> tuple[int, list[str]]:
    """执行一轮命令并实时透传输出。

    Args:
        argv: 命令。
        cwd: 工作目录。
        env: 环境变量。
        timeout: 超时（秒；None 不设限）。

    Returns:
        tuple[int, list[str]]: （退出码, 输出行）。

    Raises:
        subprocess.TimeoutExpired: 超过 `timeout`（子进程已被结束）。
    """
    started = time.monotonic()
    process = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    lines: list[str] = []
    assert process.stdout is not None
    for raw in process.stdout:
        line = raw.rstrip("\n")
        lines.append(line)
        print(line, flush=True)
        if timeout is not None and time.monotonic() - started > timeout:
            process.kill()
            process.wait()
            raise subprocess.TimeoutExpired(argv, timeout)
    return process.wait(), lines


def print_metrics(picked: int, total: int, degraded: bool, rounds: int, cov_modules: int) -> None:
    """打印统一度量行（供预检采集与复盘）。

    Args:
        picked: 选中测试文件数。
        total: 全部工程测试文件数。
        degraded: 是否退化。
        rounds: 执行轮次。
        cov_modules: 覆盖率目标模块数。
    """
    out(
        f"[test-selection] picked={picked}/{total} degraded={str(degraded).lower()} "
        f"rounds={rounds} cov={cov_modules} 模块"
    )


def metrics_summary(lines: list[str]) -> str:
    """从执行器输出里取最后一条度量行并转成汇总行。

    Args:
        lines: 执行器输出行。

    Returns:
        str: 汇总行正文；未取到返回空串。
    """
    for line in reversed(lines):
        match = _METRICS_RE.search(line)
        if match is None:
            continue
        picked, total, degraded, rounds, cov = match.groups()
        ratio = f"{int(picked) / int(total):.1%}" if int(total) else "—"
        return f"picked={picked}/{total}（{ratio}）degraded={degraded} rounds={rounds} cov={cov} 模块"
    return ""


def run_selected(
    cfg: Config,
    *,
    changed: list[str] | None = None,
    selection_result: selection.Selection | None = None,
    changed_from: str = "",
    changed_files: tuple[str, ...] = (),
    changed_file_list: str = "",
    force_full: bool = False,
    jobs: str = DEFAULT_JOBS,
    cov: bool = True,
    cov_fail_under: float | None = None,
    max_rounds: int | None = None,
    timeout: float = 0.0,
    pytest_cmd: str = "",
    pytest_cwd: str = "",
    pytest_args: tuple[str, ...] = (),
    report_path: str = "",
    depth: str = "",
    allow_full: bool = False,
    offload_to_ci: bool = False,
    budget_probe: Callable[[], float] | None = None,
) -> int:
    """推导 → 跑 pytest → 覆盖率判定 → 扩圈 → 退化 → 度量。

    Args:
        cfg: 仓配置。
        changed: 变更路径（已算出时直接给，避免二次 git diff）。
        selection_result: 已算出的选测结果（调用方先做过预览时透传，避免同一输入重复推导；
            须与 `changed` 同源）。
        changed_from: git 基准。
        changed_files: 显式变更文件。
        changed_file_list: 变更清单文件。
        force_full: 强制退化全量。
        jobs: 并行档位。
        cov: 是否开覆盖率门禁。
        cov_fail_under: 门禁阈值（缺省取配置）。
        max_rounds: 扩圈轮次上限（缺省取配置）。
        timeout: 单轮超时（秒；0 不设限）。
        pytest_cmd: 执行器前缀（缺省取配置）。
        pytest_cwd: 工作目录（相对仓根；缺省取配置）。
        pytest_args: 透传 pytest 参数。
        report_path: 覆盖率报告落点（相对仓根；缺省与数据文件同目录的 `report.json`）。
        depth: 依赖深度（空串取配置；预检固定传 `closure`）。
        allow_full: 是否允许退化 / 强制全量（仅 CI / 显式全量档传 True；开发环与推送环恒 False）。
        offload_to_ci: 分层归位模式（推送环传 True）：不退化全量，超出可推导影响面的部分
            显式登记「交 CI 全量回归」；扩圈无果判失败而不是全量重跑。
        budget_probe: 剩余预算探针（只在某批失败后调用：返回 ≤0 即停止后续批并登记「未跑批次」；
            不改变每批的超时时长，预算语义与数值一律不动）。

    Returns:
        int: pytest 退出码 / 覆盖率或推导异常 1 / 超时 124 / 本地要求全量 2；任一已跑批次失败
            且全部批次跑完时返回 1（一次给全失败清单，不早退）。
    """
    if force_full and not allow_full:
        if offload_to_ci:
            print(
                "[test-selection] 拒绝执行：变更基准不可解析 ⇒ 无法推导影响面"
                "（全量交 CI 但本地无覆盖证据）；请修正基准后重试。",
                file=sys.stderr,
            )
        else:
            print("[test-selection] 拒绝执行：本地不允许强制全量（全量测试只由 CI 执行）。", file=sys.stderr)
            print("  改完直接提交：提交前预检按改动面跑全，一次拿到完整失败清单", file=sys.stderr)
        return 2
    workdir = cfg.root / (pytest_cwd or cfg.pytest.cwd)
    try:
        parallel = parallel_args(cfg, jobs, workdir)
    except ValueError as error:
        print(f"[test-selection] {error}", file=sys.stderr)
        return 1
    out(f"[test-selection] {describe_jobs(jobs)}")
    if changed is None:
        try:
            changed = selection.read_changed(
                cfg.root,
                # 未显式给基准时按仓配置的 `[preflight].since`（否则会「零变更 ⇒ 静默跳过」）
                changed_from=changed_from or cfg.preflight.since,
                changed_files=changed_files,
                changed_file_list=changed_file_list,
            )
        except RuntimeError as error:
            if not allow_full:
                if offload_to_ci:
                    print(
                        f"[test-selection] {error}；变更基准不可解析 ⇒ 无法推导影响面"
                        "（全量交 CI 但本地无覆盖证据），拒绝本地推送。",
                        file=sys.stderr,
                    )
                else:
                    print(f"[test-selection] {error}；本地不允许退化全量（全量测试只由 CI 执行）。", file=sys.stderr)
                return 2
            out(f"[test-selection] {error} ⇒ 显式退化全量")
            changed = []
            force_full = True
    if selection_result is None:
        try:
            result = selection.build_selection(
                cfg, changed, force_full=force_full, depth=depth, allow_degrade=allow_full
            )
        except RuntimeError as error:
            print(f"[test-selection] {error}", file=sys.stderr)
            return 1
    else:
        result = selection_result
    if result.reason:
        out(f"[test-selection] 退化：{result.reason}")
    if not allow_full and not offload_to_ci and result.degraded and result.picked:
        print("[test-selection] 拒绝执行：本地不允许退化全量（全量测试只由 CI 执行）。", file=sys.stderr)
        return 2
    for item in result.notes:
        out(f"[test-selection] 说明：{item}")
    for item in result.ci_offload:
        out(f"[test-selection] 交 CI 全量回归：{item}")
    if result.total:
        out(
            f"[test-selection] 变更 {len(changed)} 个文件；选中 {result.picked}/{result.total} 测试文件"
            f"（{result.picked / result.total:.1%}）"
        )
    else:
        out(f"[test-selection] 变更 {len(changed)} 个文件；无后端测试文件")
    fail_under = cfg.coverage.fail_under if cov_fail_under is None else cov_fail_under
    if result.cov_modules:
        out(f"[test-selection] 覆盖率门禁（行 + 分支 {fail_under:g}%）：{'、'.join(result.cov_modules)}")
    if not result.test_paths:
        out("[test-selection] 无受影响后端测试 ⇒ 跳过 pytest")
        return 0

    test_paths = list(result.test_paths)
    cov_modules = list(result.cov_modules)
    if cov and not cov_modules and (force_full or result.degraded):
        # 全量档（CI 手工触发无变更基准 / 基准不可解析）没有变更文件可推导模块，
        # 门禁范围回落到仓登记的覆盖包清单——否则全量档既不采集也不判定，
        # 基座包会长期没有覆盖率门禁（2026-12-04 B6 实测：CI 手工触发下
        # `cov_modules` 恒空、`--cov-fail-under 100` 被忽略）。
        packages = list(cfg.backend.coverage_packages) if cfg.backend is not None else []
        if packages:
            cov_modules = packages
            out(f"[test-selection] 全量档：覆盖率门禁范围回落到仓登记覆盖包（{len(packages)} 个）")
    cov_enabled = cov and bool(cov_modules)
    data_file = (cfg.root / cfg.coverage.data_file).resolve()
    report = (cfg.root / report_path).resolve() if report_path else coverage.report_path(data_file)
    rounds = 0
    expanded = 0
    degraded = result.degraded
    full_retried = degraded
    limit = timeout if timeout > 0 else None
    rounds_limit = cfg.pytest.max_rounds if max_rounds is None else max_rounds
    command_prefix = pytest_cmd or cfg.pytest.cmd
    coverage_source = ",".join(sorted({module.split(".", 1)[0] for module in cov_modules})) if cov_enabled else None

    try:
        with system_host.managed_host(
            cfg,
            cleanup_coverage=cov_enabled,
            timeout=limit,
            coverage_source=coverage_source,
        ) as host:
            env = _coverage_env(cfg, cov_modules, workdir) if cov_enabled else dict(os.environ)
            if allow_full or offload_to_ci:
                # 内部标记：推送入口 / CI 的内部命令授权。分层归位下仍会定向选中 full_test_dirs 下的
                # 集成用例（折叠成目录时守卫会误判为全量）；本标记只放行内部命令，不打开任何退化分支。
                env[guard.FULL_AUTH_ENV] = "1"
            if cov_enabled:
                out(f"[test-selection] 覆盖率采集：{data_file}（source={env[cfg.coverage.source_env]}）")

            while True:
                rounds += 1
                if cov_enabled:
                    coverage.cleanup(data_file)
                targets = collapse_to_dirs(workdir, test_paths, threshold=cfg.guard.dir_test_threshold)
                batches = _pack_service_batches(targets, cfg.pytest.argv_budget)
                out(f"\n[test-selection] 第 {rounds} 轮：{len(test_paths)} 个测试文件（{len(batches)} 批）")
                if len(targets) != len(test_paths):
                    out(f"[test-selection] 目录聚合：{len(test_paths)} 个文件 → {len(targets)} 个目标")
                failed_batches: list[int] = []
                passed_batches: list[int] = []
                unrun_batches: list[int] = []
                failure_codes: dict[int, int] = {}
                for index, batch in enumerate(batches, start=1):
                    # `-rf --tb=long`：失败摘要 + 完整 traceback 一次给全，避免「先看失败、再带参数重跑」。
                    argv = [*shlex.split(command_prefix), "-q", "-rf", "--tb=long", *batch]
                    if cov_enabled and cfg.coverage.plugin:
                        argv.extend(["-p", cfg.coverage.plugin])
                    argv.extend(parallel)
                    argv.extend(pytest_args)
                    if len(batches) > 1:
                        out(f"[test-selection] 第 {index}/{len(batches)} 批：{len(batch)} 个目标")
                    out(f"  $ {' '.join(argv)}")
                    started = time.monotonic()
                    try:
                        code, lines = run_pytest_once(argv, workdir, env, limit)
                    except subprocess.TimeoutExpired:
                        out(f"[test-selection] 单批超时（{limit:.0f}s）⇒ 中止；长命令交 CI")
                        print_metrics(len(test_paths), result.total, degraded, rounds, len(cov_modules))
                        return TIMEOUT_CODE
                    print_batch_summary(index, len(batches), batch, lines, time.monotonic() - started)

                    if code == 0:
                        passed_batches.append(index)
                        continue
                    failed_batches.append(index)
                    failure_codes[index] = code
                    # 一批失败不早退：跑完全部批次再汇总，一次给全失败清单（13_09 T4）。
                    # 仅在「剩余预算已耗尽」时停后续批，并把它们登记为「未跑批次」。
                    if budget_probe is not None and budget_probe() <= 0:
                        unrun_batches = list(range(index + 1, len(batches) + 1))
                        out("[test-selection] 剩余预算已耗尽 ⇒ 停止后续批，未跑批次在汇总中列出")
                        break

                if failed_batches:
                    codes = "、".join(f"第 {index} 批退出码 {failure_codes[index]}" for index in failed_batches)
                    out("[test-selection] 分批汇总（失败明细已在各批完整输出）")
                    out(f"[test-selection] 失败批：{_batch_labels(failed_batches)}（{codes}）")
                    out(f"[test-selection] 通过批：{_batch_labels(passed_batches)}")
                    out(f"[test-selection] 未跑批：{_batch_labels(unrun_batches)}")
                    out("[test-selection] 有批次失败 ⇒ 不进入覆盖率判定与扩圈（数据不完整，先把失败一次改完）")
                    print_metrics(len(test_paths), result.total, degraded, rounds, len(cov_modules))
                    return 1
                if not cov_enabled:
                    print_metrics(len(test_paths), result.total, degraded, rounds, 0)
                    return 0

                if host.active:
                    flush_code = host.flush()
                    if flush_code != 0:
                        host_error(f"[test-selection] 宿主覆盖率刷盘失败（退出码 {flush_code}）⇒ 门禁失败")
                        print_metrics(len(test_paths), result.total, degraded, rounds, len(cov_modules))
                        return 1
                gate = subprocess.run(
                    gate_command(cfg, data_file, report, cov_modules, fail_under), cwd=workdir, check=False
                )
                if gate.returncode == 0:
                    print_metrics(len(test_paths), result.total, degraded, rounds, len(cov_modules))
                    return 0
                if gate.returncode != 1:
                    print_metrics(len(test_paths), result.total, degraded, rounds, len(cov_modules))
                    return gate.returncode

                missing = selection.expand_from_coverage(report, cov_modules)
                if not missing:
                    print_metrics(len(test_paths), result.total, degraded, rounds, len(cov_modules))
                    return 1
                merged: list[str] = list(test_paths)
                for rel in selection.tests_for_modules(cfg, missing):
                    if rel not in merged:
                        merged.append(rel)
                if len(merged) == len(test_paths) or expanded >= rounds_limit:
                    if full_retried:
                        print_metrics(len(test_paths), result.total, degraded, rounds, len(cov_modules))
                        return 1
                    reason = "扩圈无新增测试" if len(merged) == len(test_paths) else "扩圈轮次用尽"
                    if offload_to_ci:
                        out(
                            f"[test-selection] {reason} ⇒ 覆盖率缺口模块（{'、'.join(missing)}）交 CI 全量回归；"
                            "本地判失败（覆盖率门槛不降，不用全量重跑兜底）"
                        )
                        print_metrics(len(test_paths), result.total, degraded, rounds, len(cov_modules))
                        return 1
                    out(f"[test-selection] {reason} ⇒ 退化工程级全量重跑（覆盖率缺口模块：{'、'.join(missing)}）")
                    test_paths = selection.all_test_paths(cfg)
                    degraded = True
                    full_retried = True
                    continue
                expanded += 1
                out(
                    f"[test-selection] 扩圈第 {expanded} 轮：补 {len(merged) - len(test_paths)} 个测试文件"
                    f"（缺行模块 {len(missing)} 个）"
                )
                test_paths = merged
    except system_host.SystemHostError as exc:
        host_error(f"[test-selection] {exc}")
        print_metrics(len(test_paths), result.total, degraded, rounds, len(cov_modules))
        return 1


def _run_scoped_step(
    cfg: Config, budget: Budget, failures: list[str], *, jobs: str, no_cov: bool, changes: list[str]
) -> None:
    """定向测试段：选测 + 覆盖率门禁 + 扩圈（子步骤输出实时透传，结束后汇总度量）。

    Args:
        cfg: 仓配置。
        budget: 预算护栏。
        failures: 失败收集列表。
        jobs: 并行档位。
        no_cov: 是否跳过覆盖率门禁。
        changes: 变更路径。
    """
    section("定向：按 git 变更推导受影响范围")
    try:
        # 分层归位：推送环本地只跑可推导影响面，不退化全量（超出部分显式交 CI）。
        preview = selection.build_selection(cfg, changes, depth="closure", allow_degrade=False)
    except RuntimeError as error:
        failures.append(str(error))
        note(f"失败（{error}）")
        return
    if preview.reason:
        note(f"退化：{preview.reason}")
    for item in preview.notes:
        note(f"说明：{item}")
    budget.ci_offload = preview.ci_offload
    for item in preview.ci_offload:
        note(f"交 CI 全量回归：{item}")
    if not preview.test_paths:
        if preview.ci_offload:
            out("  无可推导的本地定向用例 ⇒ 跳过 pytest（超出部分交 CI，条目已逐条列明）")
        else:
            out("  无后端变更 ⇒ 跳过 pytest（静态与护栏段已执行；全量交 CI）")
        return
    ratio = preview.picked / preview.total if preview.total else 0.0
    out(f"  测试文件：{preview.picked}/{preview.total}（{ratio:.1%}）")
    limit = min(budget.step_seconds, budget.remaining())
    if limit <= 0:
        budget.exhausted = True
        failures.append("预算护栏（总体超时）：后端测试：定向")
        return
    sink: list[str] = []
    out("\n[engkit] 后端测试：定向（选测 + 覆盖率门禁 + 扩圈）")
    test_started = time.monotonic()

    def _remaining() -> float:
        """本步剩余预算（总预算余额 − 本步已耗；只在某批失败后由执行器探一次）。"""
        return budget.remaining() - (time.monotonic() - test_started)

    with contextlib.redirect_stdout(Tee(sys.stdout, sink)):
        code = run_selected(
            cfg,
            changed=changes,
            selection_result=preview,
            jobs=jobs,
            cov=not no_cov,
            timeout=limit,
            depth="closure",
            allow_full=False,
            offload_to_ci=True,
            budget_probe=_remaining,
        )
    budget.record("后端测试：定向（选测 + 覆盖率门禁 + 扩圈）", time.monotonic() - test_started, "tests")
    budget.test_rounds.extend(float(item) for item in _PYTEST_ELAPSED_RE.findall("\n".join(sink)))
    summary = metrics_summary(sink)
    if summary:
        out(f"[engkit] 选测度量：{summary}")
    if code != 0:
        failures.append("后端测试：定向（选测 + 覆盖率门禁 + 扩圈）")


def run_full_tests(cfg: Config, budget: Budget, failures: list[str], *, jobs: str, no_cov: bool) -> None:
    """全量测试段：聚合全量 + 覆盖率门禁。

    Args:
        cfg: 仓配置。
        budget: 预算护栏。
        failures: 失败收集列表。
        jobs: 并行档位。
        no_cov: 是否跳过覆盖率门禁。
    """
    if not guard.is_ci():
        out("\n[engkit] 全量测试：跳过（本地不跑全量，只由 CI 执行）")
        return
    workdir = cfg.root / cfg.pytest.cwd
    argv = [*shlex.split(cfg.pytest.cmd), "-q"]
    env = {**os.environ, guard.FULL_AUTH_ENV: "1"}
    if not no_cov:
        packages = list(cfg.backend.coverage_packages) if cfg.backend is not None else []
        coverage.cleanup((cfg.root / cfg.coverage.data_file).resolve())
        env = _coverage_env(cfg, packages, workdir)
        env[guard.FULL_AUTH_ENV] = "1"
        if cfg.coverage.plugin:
            argv.extend(["-p", cfg.coverage.plugin])
        out(f"\n[engkit] 覆盖率采集：{env[cfg.coverage.data_env]}（source={env[cfg.coverage.source_env]}）")
    argv.extend(parallel_args(cfg, jobs, workdir))
    execute("后端测试：聚合全量（--full）", argv, workdir, budget, failures, env=env)
    if no_cov:
        return
    data_file = (cfg.root / cfg.coverage.data_file).resolve()
    report = coverage.report_path(data_file)
    session = system_host.active_session()
    if session is not None:
        flush_code = session.flush()
        if flush_code != 0:
            host_error(f"[engkit] 宿主覆盖率刷盘失败（退出码 {flush_code}）⇒ 全量覆盖率门禁失败")
            failures.append("覆盖率：全量门禁（宿主刷盘失败）")
            return
    execute(
        "覆盖率：全量门禁（行 + 分支）",
        gate_command(cfg, data_file, report, [], cfg.coverage.fail_under),
        workdir,
        budget,
        failures,
    )


def run_project_tests(cfg: Config, budget: Budget, failures: list[str], *, jobs: str) -> None:
    """全量档逐工程级范围。

    Args:
        cfg: 仓配置。
        budget: 预算护栏。
        failures: 失败收集列表。
        jobs: 并行档位。
    """
    if cfg.backend is None:
        return
    if not guard.is_ci():
        out("\n[engkit] 工程级全量测试：跳过（本地不跑全量，只由 CI 执行）")
        return
    env = {**os.environ, guard.FULL_AUTH_ENV: "1"}
    for rel in cfg.backend.projects:
        workdir = cfg.root / cfg.backend.root / rel
        argv = [*shlex.split(cfg.pytest.cmd), "-q", *parallel_args(cfg, jobs, workdir)]
        execute(
            f"后端测试：工程级范围（{rel}）",
            argv,
            workdir,
            budget,
            failures,
            env=env,
        )


def self_test(cfg: Config) -> int:
    """自测：预算、并行档位、步骤声明与工程登记对账（不触网、不跑测试）。

    Args:
        cfg: 仓配置。

    Returns:
        int: 退出码（0 通过 / 1 失败）。
    """
    out("[self-test] engkit preflight 引擎自检")
    zero = Budget(step_seconds=0.0, total_seconds=0.0)
    checks: list[tuple[str, bool]] = [
        ("零预算即判耗尽", zero.remaining() <= 0),
        ("并行默认 auto 且 off 即串行", jobs_args("auto") == ("-n", "auto") and jobs_args("off") == ()),
        ("命令步骤均声明 cmd", all(step.cmd for step in cfg.preflight.steps if step.type == "command")),
        ("步骤声明非空", bool(cfg.preflight.steps)),
        ("定向档总体预算小于全量档", cfg.preflight.budget.scoped[1] < cfg.preflight.budget.full[1]),
    ]
    if cfg.backend is not None:
        missing = selection.unregistered_projects(selection.discover_projects(cfg), cfg)
        checks.append(("自动发现的工程全部登记", not missing))
        for item in missing:
            note(item)
    failures = [name for name, ok in checks if not ok]
    for name, ok in checks:
        out(f"  {'通过' if ok else '失败'}（{name}）")
    if failures:
        out(f"[self-test] 失败 {len(failures)} 项：{'、'.join(failures)}")
        return 1
    out("[self-test] 全部通过")
    return 0


def resolve_mode(*, full: bool) -> str:
    """解析预检档位（缺省快速档；显式申请全量档；定向档由推送入口按变更自动选择）。

    Args:
        full: 是否显式申请全量档（全量静态 + 定向用例；全量测试只由 CI 执行）。

    Returns:
        str: 档位（`fast` / `full`）。
    """
    return "full" if full else "fast"


def print_timing_summary(budget: Budget, started: float, *, from_push: bool) -> None:
    """结论段前输出耗时汇总与慢点诊断（把 `duration_seconds` 从审计文件提到日志）。

    Args:
        budget: 预算护栏（含逐步耗时与交 CI 条目）。
        started: 单次 push 全链路墙钟起点。
        from_push: 是否由推送入口触发（决定硬上限口径）。
    """
    total = time.monotonic() - started
    cap = PUSH_MAX_TOTAL_SECONDS if from_push else budget.total_seconds
    tests = [item for item in budget.timings if item[2] == "tests"]
    static = [item for item in budget.timings if item[2] == "static"]
    tests_sum = sum(item[1] for item in tests)
    static_sum = sum(item[1] for item in static)
    percent = f"{total / cap:.1%}" if cap > 0 else "—"
    tests_pct = f"{tests_sum / total:.1%}" if total > 0 else "—"
    out(f"\n[engkit] 耗时汇总：总耗时 {total:.1f}s / 上限 {cap:.0f}s（{percent}）")
    rounds = "、".join(f"第 {index} 轮 {value:.1f}s" for index, value in enumerate(budget.test_rounds, 1))
    out(f"  测试段：{tests_sum:.1f}s（占 {tests_pct}）{('　' + rounds) if rounds else '　逐轮明细未采集到'}")
    out(f"  静态与护栏步骤：合计 {static_sum:.1f}s（{len(static)} 项）")
    out("  最慢 5 步：" if budget.timings else "  最慢 5 步：无执行记录")
    slowest = sorted(budget.timings, key=lambda item: item[1], reverse=True)[:5]
    for index, (label, seconds, _kind) in enumerate(slowest, 1):
        out(f"    {index}. {seconds:.1f}s　{label}")
    if budget.ci_offload:
        out(f"  交 CI 全量回归：{len(budget.ci_offload)} 项")
        for item in budget.ci_offload:
            out(f"    - {item}")
    out(f"  审计：duration_seconds={total:.1f}")
    over = from_push and total >= PUSH_MAX_TOTAL_SECONDS
    if over or budget.exhausted:
        out(
            f"[engkit] 拒绝：单次 push 全链路超过 {PUSH_MAX_TOTAL_SECONDS:.0f}s 硬上限 —— 本次不推送"
            "（不放宽上限 / 不降覆盖率门槛 / 不自动重试）；慢点见上方最慢 5 步"
        )


def run_preflight(
    cfg: Config,
    *,
    mode: str,
    jobs: str,
    no_cov: bool,
    no_scope: bool,
    step_seconds: float | None = None,
    budget_seconds: float | None = None,
    from_push: bool = False,
    wall_started: float | None = None,
) -> int:
    """执行预检，并把**完整输出**（stdout + stderr，含每条子命令原始输出）落盘。

    日志落点取 `[preflight.gate].log_file`（缺省 `.cache/preflight/last-run.log`）：
    终端会滚动、被截断，只留尾巴；落盘后失败明细一次拿全，不需要「再跑一遍带日志」。

    Args:
        cfg: 仓配置。
        mode: 档位（`scoped` / `fast` / `full`）。
        jobs: 并行档位。
        no_cov: 是否跳过覆盖率门禁。
        no_scope: 是否跳过逐工程范围（仅全量档有意义）。
        step_seconds: 单步预算覆盖（推送入口受 600s 硬上限封顶）。
        budget_seconds: 总体预算覆盖（推送入口受 600s 硬上限封顶）。
        from_push: 是否由推送入口（`engkit push`）调用；本地手动调用一律拒绝。
        wall_started: 单次 push 全链路墙钟起点（由 `run_push` 传入，与预检预算同源）。

    Returns:
        int: 退出码（0 全通过 / 1 有失败项或被闸门拒绝 / 2 本地手动调用）。
    """
    relative = cfg.preflight.gate.log_file
    handle: Any = None
    log_path: Path | None = None
    if relative:
        log_path = cfg.root / relative
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            handle = log_path.open("w", encoding="utf-8", newline="\n")
        except OSError:
            handle = None
    if handle is None or log_path is None:
        return _run_preflight(
            cfg,
            mode=mode,
            jobs=jobs,
            no_cov=no_cov,
            no_scope=no_scope,
            step_seconds=step_seconds,
            budget_seconds=budget_seconds,
            from_push=from_push,
            wall_started=wall_started,
        )
    try:
        with (
            contextlib.redirect_stdout(_Mirror(sys.stdout, handle)),
            contextlib.redirect_stderr(_Mirror(sys.stderr, handle)),
        ):
            code = _run_preflight(
                cfg,
                mode=mode,
                jobs=jobs,
                no_cov=no_cov,
                no_scope=no_scope,
                step_seconds=step_seconds,
                budget_seconds=budget_seconds,
                from_push=from_push,
                wall_started=wall_started,
            )
            print(f"[engkit] 完整运行日志：{log_path.resolve()}（含全部步骤输出与 stderr）")
        return code
    finally:
        handle.close()


def _run_preflight(
    cfg: Config,
    *,
    mode: str,
    jobs: str,
    no_cov: bool,
    no_scope: bool,
    step_seconds: float | None = None,
    budget_seconds: float | None = None,
    from_push: bool = False,
    wall_started: float | None = None,
) -> int:
    """执行预检（把运行日志落盘由 `run_preflight` 负责）。

    Args:
        cfg: 仓配置。
        mode: 档位（`scoped` / `fast` / `full`）。
        jobs: 并行档位。
        no_cov: 是否跳过覆盖率门禁。
        no_scope: 是否跳过逐工程范围（仅全量档有意义）。
        step_seconds: 单步预算覆盖（推送入口受 600s 硬上限封顶）。
        budget_seconds: 总体预算覆盖（推送入口受 600s 硬上限封顶）。
        from_push: 是否由推送入口（`engkit push`）调用；本地手动调用一律拒绝。
        wall_started: 单次 push 全链路墙钟起点（由 `run_push` 传入，与预检预算同源）。

    Returns:
        int: 退出码（0 全通过 / 1 有失败项或被闸门拒绝 / 2 本地手动调用）。
    """
    if not from_push and not guard.is_ci():
        print(
            "[engkit] 预检是**推送的内部步骤**，本地不再单独执行（也不提供「只跑预检、不推送」的出口）。\n"
            "  准备推送：engkit push（预检通过后自动推送）\n"
            "  改完直接提交：提交前预检按改动面跑全（静态 + 护栏 + 定向用例 + 改动行覆盖率），一次拿到完整失败清单\n"
            "  CI 环境不受此限制。",
            file=sys.stderr,
        )
        return 2
    if from_push:
        # 推送入口要放行预检内部的重命令（pytest / ruff / pyright）：注入内部标记，子进程继承后守卫即放行。
        os.environ[guard.INTERNAL_ENV] = "1"
    try:
        jobs_args(jobs)
    except ValueError as error:
        print(f"[engkit] {error}")
        return 1
    decision = preflight_gate.evaluate(cfg)
    if decision.blocked:
        print(preflight_gate.guidance(decision), file=sys.stderr)
        preflight_gate.write(cfg, event=preflight_gate.EVENT_REJECTED, mode=mode, decision=decision)
        return 1
    started = wall_started if wall_started is not None else time.monotonic()
    scoped_budget, full_budget = cfg.preflight.budget.scoped, cfg.preflight.budget.full
    default_step, default_total = full_budget if mode == "full" else scoped_budget
    effective_step, effective_total = cap_push_budget(
        default_step if step_seconds is None else step_seconds,
        default_total if budget_seconds is None else budget_seconds,
        from_push=from_push,
    )
    budget = Budget(step_seconds=effective_step, total_seconds=effective_total, started=started)
    label = {
        "full": "全量静态 + 定向用例（显式 --full；全量测试只在 CI）",
        "fast": "快速（只静态）",
    }.get(mode, "定向（快路径；全量请显式 --full）")
    out(f"[engkit] 档位：{label}")
    if from_push:
        out(
            f"[engkit] 时长闸门：单次 push 全链路 ≤ {PUSH_MAX_TOTAL_SECONDS:.0f}s"
            "（预检 + git push，CLI 不可覆盖；超限拒绝且不执行 git push）"
        )
    out(
        f"[engkit] 预算护栏：单步 {budget.step_seconds:.0f}s / 总体 {budget.total_seconds:.0f}s"
        "（超时即中止，全量交 CI）"
    )
    out(f"[engkit] {describe_jobs(jobs)}")
    failures: list[str] = []
    changes, _ = _changes(cfg)
    if cfg.preflight.reuse:
        out(
            f"[engkit] 步骤结果复用：开启（记录 {cfg.preflight.reuse_file}；"
            f"过期 {cfg.preflight.reuse_ttl_days} 天；命中即跳过，未命中 / 异常一律真跑）"
        )
    else:
        out("[engkit] 步骤结果复用：关闭（全部真跑）")
    host_stack = contextlib.ExitStack()
    host_session: system_host.HostSession | None = None
    host_failed = False
    packages = list(cfg.backend.coverage_packages) if cfg.backend is not None else []
    coverage_source = "" if no_cov else ",".join(sorted({module.split(".", 1)[0] for module in packages}))

    def _host_ready() -> bool:
        """首个测试类型步骤前启动一次宿主；失败则跳过后续测试步骤。"""
        nonlocal host_session, host_failed
        if host_failed:
            return False
        if host_session is None:
            try:
                host_session = host_stack.enter_context(
                    system_host.managed_host(
                        cfg,
                        cleanup_coverage=not no_cov,
                        timeout=max(1.0, budget.remaining()),
                        coverage_source=coverage_source,
                    )
                )
            except system_host.SystemHostError as exc:
                host_error(f"[engkit] 测试宿主启动失败：{exc}")
                failures.append("测试宿主：启动失败")
                host_failed = True
                return False
        return True

    try:
        for step in cfg.preflight.steps:
            if not step_applies(step, mode):
                continue
            if from_push and budget.remaining() <= 0:
                budget.exhausted = True
                failures.append(f"推送时长闸门：单次 push 超过 {PUSH_MAX_TOTAL_SECONDS:.0f}s 硬上限")
                break
            if step.type == "scoped_tests":
                if mode == "full" and guard.is_ci():
                    # CI 全量档只跑全量用例，避免与定向档重复
                    continue
                if not _host_ready():
                    continue
                _run_scoped_step(cfg, budget, failures, jobs=jobs, no_cov=no_cov, changes=changes)
                continue
            if step.type == "full_tests":
                if not _host_ready():
                    continue
                run_full_tests(cfg, budget, failures, jobs=jobs, no_cov=no_cov)
                continue
            if step.type == "project_tests":
                if no_scope or not _host_ready():
                    continue
                run_project_tests(cfg, budget, failures, jobs=jobs)
                continue
            _execute_step(cfg, step, changes, budget, failures)
    finally:
        try:
            host_stack.close()
        except system_host.SystemHostError as exc:
            host_error(f"[engkit] 测试宿主停止失败：{exc}")
            failures.append("测试宿主：停止失败")
    if not budget.exhausted:
        run_self_tests(cfg, budget, failures, force_all=mode in ("fast", "full"), mode=mode)
    if budget.exhausted:
        out("\n[engkit] 提示：预算 / 时长闸门已中止剩余步骤 —— 本次不推送；全量与集成交 CI（按需手工触发流水线）。")
    print_timing_summary(budget, started, from_push=from_push)
    code = finish("preflight", failures)
    duration = time.monotonic() - started
    preflight_gate.write(
        cfg,
        event=preflight_gate.EVENT_RUN,
        mode=mode,
        decision=decision,
        duration_seconds=duration,
        exit_code=code,
    )
    return code
