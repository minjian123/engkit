"""通用测试宿主生命周期（`[test_system]`）：管理入口与测试段托管。

各仓在 `engkit.toml` 声明宿主命令与环境变量名；工具包不内置任何仓名或路径。
本模块负责：

- 运行标识（`run_id_env`，已有值复用，否则生成本轮标识）与运行清单路径（`manifest_env`）一次注入；
- 命令占位符替换（`{python}` / `{root}` / `{config}`）；
- 测试段级生命周期：启动宿主一次 → 运行批次 / 轮次 → 每轮覆盖率门禁前刷盘 → `finally` 必停；
- 已处于托管上下文时内层只复用与刷盘，不重复启停；
- 通用 `system-host start|status|stop|flush-coverage` 管理入口。

未配置 `[test_system]` 或 `enabled = false` 时全部操作为空操作，仓行为零变化。
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from . import coverage
from .config import Config, TestSystemConfig
from .console import error, out

__all__ = ("HostSession", "SystemHostError", "active_session", "managed_host", "run_action")


class SystemHostError(RuntimeError):
    """宿主命令失败（含退出码）。

    Attributes:
        code: 失败退出码。
    """

    def __init__(self, code: int, message: str) -> None:
        """构造异常。

        Args:
            code: 失败退出码。
            message: 诊断信息。
        """
        super().__init__(message)
        self.code = code


@dataclass
class HostSession:
    """一个测试段的宿主会话。

    Attributes:
        cfg: 仓配置。
        config: 宿主配置（未启用为 None）。
        active: 是否托管了真实宿主。
        started: 宿主是否已启动且尚未停止。
        stop_code: 停止命令退出码。
        env: 注入后的宿主 / 子进程环境。
    """

    cfg: Config
    config: TestSystemConfig | None = None
    active: bool = False
    started: bool = False
    stop_code: int = 0
    env: dict[str, str] = field(default_factory=dict)

    def flush(self) -> int:
        """刷新服务进程覆盖率分片（未托管或未配置时为 0）。

        Returns:
            int: 退出码（0 成功）。
        """
        if not self.active or self.config is None:
            return 0
        return self._run("flush-coverage", self.config.flush_cmd)

    def stop(self) -> int:
        """停止宿主（幂等；失败只打印诊断并记录退出码）。

        Returns:
            int: 退出码（0 成功或已停止 / 未托管）。
        """
        if not self.active or not self.started or self.config is None:
            return 0
        self.started = False
        code = self._run("stop", self.config.stop_cmd)
        self.stop_code = code
        return code

    def _run(self, action: str, command: tuple[str, ...], *, timeout: float | None = None) -> int:
        """执行宿主命令并回显输出。

        Args:
            action: 动作名（用于日志）。
            command: 命令模板。
            timeout: 超时秒数（None 不设限）。

        Returns:
            int: 退出码。
        """
        assert self.config is not None
        code, _lines = _run_command(self.cfg, self.config, action, command, self.env, timeout=timeout)
        if code != 0:
            error(f"[test_system] 宿主 {action} 失败（退出码 {code}）")
        return code


_ACTIVE: ContextVar[HostSession | None] = ContextVar("engkit_system_host", default=None)
"""当前进程已托管的宿主会话（用于嵌套调用复用）。"""


def active_config(cfg: Config) -> TestSystemConfig | None:
    """取生效的宿主配置（未配置或未启用返回 None）。

    Args:
        cfg: 仓配置。

    Returns:
        TestSystemConfig | None: 宿主配置。
    """
    config = cfg.test_system
    if config is None or not config.enabled:
        return None
    return config


def expand_command(cfg: Config, command: tuple[str, ...]) -> list[str]:
    """替换宿主命令中的占位符（`{python}` / `{root}` / `{config}`）。

    Args:
        cfg: 仓配置。
        command: 命令模板。

    Returns:
        list[str]: 替换后的命令。
    """
    mapping = {"{python}": sys.executable, "{root}": str(cfg.root), "{config}": str(cfg.path)}
    return [mapping.get(token, token) for token in command]


def resolve_cwd(cfg: Config, config: TestSystemConfig) -> Path:
    """宿主命令工作目录（`[test_system].cwd` 缺省取 `[pytest].cwd`）。

    Args:
        cfg: 仓配置。
        config: 宿主配置。

    Returns:
        Path: 工作目录绝对路径。
    """
    return cfg.root / (config.cwd or cfg.pytest.cwd)


def build_env(cfg: Config, config: TestSystemConfig) -> dict[str, str]:
    """构造宿主与测试子进程环境：注入运行标识与运行清单绝对路径。

    Args:
        cfg: 仓配置。
        config: 宿主配置。

    Returns:
        dict[str, str]: 环境变量字典。
    """
    env = dict(os.environ)
    run_id = env.get(config.run_id_env, "").strip()
    if not run_id:
        run_id = f"{time.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"
    manifest = (cfg.root / config.manifest_path).resolve()
    manifest.parent.mkdir(parents=True, exist_ok=True)
    env[config.run_id_env] = run_id
    env[config.manifest_env] = str(manifest)
    return env


def _run_command(
    cfg: Config,
    config: TestSystemConfig,
    action: str,
    command: tuple[str, ...],
    env: dict[str, str],
    *,
    timeout: float | None = None,
) -> tuple[int, list[str]]:
    """执行一条宿主命令并实时打印输出。

    Args:
        cfg: 仓配置。
        config: 宿主配置。
        action: 动作名。
        command: 命令模板。
        env: 子进程环境。
        timeout: 超时秒数（None 不设限）。

    Returns:
        tuple[int, list[str]]: （退出码, 输出行）。
    """
    argv = expand_command(cfg, command)
    cwd = resolve_cwd(cfg, config)
    out(f"[test_system] {action}：$ {' '.join(argv)}")
    try:
        completed = subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        error(f"[test_system] {action} 失败：命令不存在：{argv[0]}")
        return 127, []
    except subprocess.TimeoutExpired:
        seconds = 0.0 if timeout is None else timeout
        error(f"[test_system] {action} 超时（{seconds:.0f}s）")
        return 124, []
    lines = completed.stdout.splitlines() if completed.stdout else []
    for line in lines:
        print(line, flush=True)
    return completed.returncode, lines


def _restore_env(saved: dict[str, str | None]) -> None:
    """还原生命周期开始前注入的环境变量。

    Args:
        saved: 原环境变量值（None 表示原本不存在）。
    """
    for key, value in saved.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def _start_session(
    cfg: Config,
    config: TestSystemConfig,
    *,
    cleanup_coverage: bool,
    timeout: float | None,
    coverage_source: str | None,
) -> HostSession:
    """启动宿主并返回会话（失败抛 SystemHostError）。

    Args:
        cfg: 仓配置。
        config: 宿主配置。
        cleanup_coverage: 启动前是否清理 pytest 覆盖率分片。
        timeout: 启动超时秒数。
        coverage_source: 服务进程覆盖率采集范围（空 / None 不开启采集）。

    Returns:
        HostSession: 已启动会话。

    Raises:
        SystemHostError: 启动失败或退出码非 0。
    """
    if cleanup_coverage:
        coverage.cleanup((cfg.root / cfg.coverage.data_file).resolve())
    env = build_env(cfg, config)
    if coverage_source:
        env[cfg.coverage.data_env] = str((cfg.root / cfg.coverage.data_file).resolve())
        env[cfg.coverage.source_env] = coverage_source
    out("[test_system] 启动宿主（本轮唯一一次）")
    code, _lines = _run_command(cfg, config, "start", config.start_cmd, env, timeout=timeout)
    if code != 0:
        argv = " ".join(expand_command(cfg, config.start_cmd))
        raise SystemHostError(code, f"启动宿主失败（退出码 {code}）；命令：{argv}；清单：{env[config.manifest_env]}")
    session = HostSession(cfg=cfg, config=config, active=True, started=True, env=env)
    out(f"[test_system] 宿主已就绪（清单 {env[config.manifest_env]}）")
    return session


@contextmanager
def managed_host(
    cfg: Config,
    *,
    cleanup_coverage: bool = True,
    timeout: float | None = None,
    coverage_source: str | None = None,
) -> Generator[HostSession]:
    """托管一个测试段的宿主生命周期（启动一次 → 刷盘 → finally 停止）。

    Args:
        cfg: 仓配置。
        cleanup_coverage: 启动前是否清理 pytest 覆盖率分片。
        timeout: 启动命令超时秒数。
        coverage_source: 服务进程覆盖率采集范围（空 / None 不开启采集）。

    Yields:
        HostSession: 宿主会话（未配置时为未激活会话；嵌套时为已有会话）。

    Raises:
        SystemHostError: 启动失败或停止失败（停止失败不覆盖调用方原始异常）。
    """
    config = active_config(cfg)
    if config is None:
        yield HostSession(cfg=cfg)
        return
    current = _ACTIVE.get()
    if current is not None:
        out("[test_system] 复用已启动宿主（同一测试段，不再重复启动）")
        yield current
        return
    session = _start_session(
        cfg,
        config,
        cleanup_coverage=cleanup_coverage,
        timeout=timeout,
        coverage_source=coverage_source,
    )
    token = _ACTIVE.set(session)
    keys = [config.manifest_env, config.run_id_env]
    if coverage_source:
        keys.extend([cfg.coverage.data_env, cfg.coverage.source_env])
    saved = {key: os.environ.get(key) for key in keys}
    for key in keys:
        os.environ[key] = session.env[key]
    try:
        yield session
    except BaseException:
        _restore_env(saved)
        _ACTIVE.reset(token)
        session.stop()
        raise
    else:
        _restore_env(saved)
        _ACTIVE.reset(token)
        code = session.stop()
        if code != 0:
            raise SystemHostError(code, f"停止宿主失败（退出码 {code}）")


def active_session() -> HostSession | None:
    """取当前进程已托管的宿主会话（供预检内部步骤刷盘）。

    Returns:
        HostSession | None: 当前会话；未托管返回 None。
    """
    return _ACTIVE.get()


def run_action(cfg: Config, action: str) -> int:
    """通用 `system-host` 管理入口（CI 模板 / 人工运维调用）。

    Args:
        cfg: 仓配置。
        action: `start` / `status` / `stop` / `flush-coverage`。

    Returns:
        int: 命令退出码（未配置或未启用返回 2）。
    """
    config = cfg.test_system
    if config is None or not config.enabled:
        error("[system-host] 未配置或未启用 [test_system]")
        return 2
    commands = {
        "start": config.start_cmd,
        "status": config.status_cmd,
        "stop": config.stop_cmd,
        "flush-coverage": config.flush_cmd,
    }
    env = build_env(cfg, config)
    code, _lines = _run_command(cfg, config, action, commands[action], env)
    return code
