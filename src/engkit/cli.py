"""命令行入口：`engkit <子命令>`。

子命令：`links` / `docs-scope` / `selection` / `run-selected` / `run-changed` / `coverage` /
`preflight` / `push` / `guard` / `checks` / `system-host` / `eol` / `kiwi`。各仓的既有入口脚本只做转发，
参数与退出码保持不变。
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from pathlib import Path

from . import (
    checks,
    coverage,
    devloop,
    docs_links,
    docs_scope,
    eol,
    gitutil,
    guard,
    kiwi,
    preflight,
    push,
    selection,
    system_host,
)
from .base import scan_scope
from .config import CONFIG_NAME, Config, ConfigError, load_for
from .console import configure_stdio, error, out
from .version import VERSION


def _build_parser() -> argparse.ArgumentParser:
    """构造参数解析器。

    Returns:
        argparse.ArgumentParser: 解析器。
    """
    parser = argparse.ArgumentParser(prog="engkit", description="跨仓工程化工具包")
    parser.add_argument("--version", action="version", version=f"engkit {VERSION}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", default="", help="仓库根（缺省为当前目录）")
    common.add_argument("--config", default="", help=f"配置路径（缺省按仓根查找 {CONFIG_NAME}）")

    links = subparsers.add_parser("links", parents=[common], help="文档链接与锚点校验")
    links.add_argument("--quiet", action="store_true", help="只打印结论行")

    scope = subparsers.add_parser("docs-scope", parents=[common], help="文档口径护栏（工时与排期字样禁止）")
    scope.add_argument("--self-test", action="store_true", help="只跑内置判定向量")
    scope.add_argument(
        "--files-from",
        default="",
        help="只判清单内文档（一行一个相对仓根路径；增量模式，判据为文件局部故与全量等价）",
    )

    choose = subparsers.add_parser("selection", parents=[common], help="变更 → 受影响测试 / 前端包")
    choose.add_argument("--scope", default="backend", choices=("backend", "frontend"), help="推导范围")
    choose.add_argument("--changed-from", default="", help="对比基准（git 引用）")
    choose.add_argument("--changed-file", action="append", default=[], help="显式变更文件（可重复）")
    choose.add_argument("--changed-file-list", default="", help="变更清单文件（一行一个）")
    choose.add_argument("--force-full", action="store_true", help="强制退化全量")
    choose.add_argument(
        "--format",
        default="json",
        choices=("json", "pytest-args", "cov-args", "projects", "packages", "changed-services"),
        help="输出格式",
    )
    choose.add_argument("--base-threshold", type=int, default=None, help="基础模块绝对阈值")
    choose.add_argument("--base-ratio", type=float, default=None, help="基础模块占比阈值")
    choose.add_argument("--depth", default="", choices=("", "closure", "direct"), help="依赖深度（空串取配置）")

    selected = subparsers.add_parser("run-selected", parents=[common], help="定向执行器（选测 + 覆盖率 + 扩圈）")
    selected.add_argument("--changed-from", default="", help="对比基准")
    selected.add_argument("--changed-file", action="append", default=[], help="显式变更文件（可重复）")
    selected.add_argument("--changed-file-list", default="", help="变更清单文件")
    selected.add_argument("--force-full", action="store_true", help="强制退化全量（仅 CI 可用）")
    selected.add_argument("--pytest-cmd", default="", help="执行器前缀（缺省取配置）")
    selected.add_argument("--pytest-cwd", default="", help="工作目录（缺省取配置）")
    selected.add_argument("--pytest-arg", action="append", default=[], help="透传 pytest 参数")
    selected.add_argument("--jobs", default=None, help="并行档位：auto / 正整数 / off（缺省取配置 [pytest].jobs）")
    selected.add_argument("--cov", dest="cov", action="store_true", default=True, help="开启覆盖率门禁（缺省开）")
    selected.add_argument("--no-cov", dest="cov", action="store_false", help="跳过覆盖率门禁")
    selected.add_argument("--cov-fail-under", type=float, default=None, help="门禁阈值（缺省取配置）")
    selected.add_argument("--max-rounds", type=int, default=None, help="扩圈轮次上限（缺省取配置）")
    selected.add_argument("--cov-json", default="", help="覆盖率报告落点")
    selected.add_argument("--timeout", type=float, default=0.0, help="单轮超时（秒；0 不设限）")
    selected.add_argument("--depth", default="", choices=("", "closure", "direct"), help="依赖深度（空串取配置）")

    changed = subparsers.add_parser("run-changed", parents=[common], help="开发环：只跑改动相关内容")
    changed.add_argument("--changed-from", default="", help="对比基准（缺省取配置）")
    changed.add_argument("--changed-file", action="append", default=[], help="显式变更文件（可重复）")
    changed.add_argument("--changed-file-list", default="", help="变更清单文件")
    changed.add_argument("--no-steps", action="store_true", help="跳过 `[[devloop.steps]]` 附加步骤")
    changed.add_argument("--jobs", default=None, help="并行档位：auto / 正整数 / off（缺省取配置 [pytest].jobs）")
    changed.add_argument("--timeout", type=float, default=0.0, help="后端单轮超时（秒；0 不设限）")
    changed.add_argument("--no-lint", action="store_true", help="跳过改动文件 ruff")
    changed.add_argument("--no-frontend", action="store_true", help="跳过前端受影响包")

    gate = subparsers.add_parser("coverage", parents=[common], help="覆盖率门禁（合并并行采集数据）")
    gate.add_argument("--data-file", required=True, help="覆盖率数据文件基址")
    gate.add_argument("--out", required=True, help="JSON 报告落点")
    gate.add_argument("--module", action="append", default=[], help="门禁范围模块（可重复）")
    gate.add_argument(
        "--files-from",
        default="",
        help="文件清单（仓根相对，一行一个；`-` 表示标准输入）；按文件精确匹配，与 --module 取并集",
    )
    gate.add_argument("--gaps-out", default="", help="缺口明细落点（人读文本；同目录另写 gaps.json）")
    gate.add_argument(
        "--files-from-git",
        default="",
        help="从 git 变更取文件清单（基准引用，如 HEAD / origin/main；含未跟踪文件）",
    )
    gate.add_argument("--fail-under", type=float, default=100.0, help="门禁阈值")
    gate.add_argument("--quiet", action="store_true", help="不打印度量行")
    gate.add_argument("--clean", action="store_true", help="判定前先清理旧采集文件")

    gate_changed = subparsers.add_parser(
        "coverage-changed",
        parents=[common],
        help="改动行覆盖率门禁（只判本次 diff 触达的可执行行；清单从标准输入读）",
    )
    gate_changed.add_argument("--data-file", required=True, help="覆盖率数据文件基址")
    gate_changed.add_argument("--out", required=True, help="JSON 报告落点")
    gate_changed.add_argument("--clean", action="store_true", help="判定前先清理旧采集文件")
    gate_changed.add_argument("--quiet", action="store_true", help="不打印度量行")

    pre = subparsers.add_parser("preflight", parents=[common], help="预检引擎（仅 CI 可手动调用；本地走 push）")
    mode = pre.add_mutually_exclusive_group()
    mode.add_argument("--fast", action="store_true", help="快速档（只静态 + 护栏，无参即本档）")
    mode.add_argument("--full", action="store_true", help="全量静态 + 定向用例（全量测试仅 CI）")
    pre.add_argument("--no-scope", action="store_true", help="全量档跳过逐工程范围")
    pre.add_argument("--no-cov", action="store_true", help="跳过覆盖率门禁")
    pre.add_argument("--jobs", default=None, help="并行档位（缺省取配置 [pytest].jobs）")
    pre.add_argument("--budget-seconds", type=float, default=None, help="总体预算（秒）")
    pre.add_argument("--step-seconds", type=float, default=None, help="单步预算（秒）")
    pre.add_argument("--self-test", action="store_true", help="只跑引擎自检")

    push = subparsers.add_parser("push", parents=[common], help="推送入口：预检通过后自动推送")
    push.add_argument("--full", action="store_true", help="全量静态 + 定向用例（缺省按变更自动选档；全量测试只在 CI）")
    push.add_argument("--remote", default="", help="远端名（缺省取配置）")
    push.add_argument("--branch", default="", help="目标分支（缺省取配置或当前分支）")
    push.add_argument("--jobs", default=None, help="并行档位（off / 0 等串行取值一律拒绝；缺省取配置 [pytest].jobs）")
    push.add_argument(
        "--budget-seconds",
        type=float,
        default=None,
        help="总体预算（秒）；受 600s 推送硬上限封顶，不可越界",
    )
    push.add_argument("--step-seconds", type=float, default=None, help="单步预算（秒）；同样受封顶")

    hook = subparsers.add_parser("guard", parents=[common], help="重命令拦截")
    actions = hook.add_subparsers(dest="action", required=True)
    check = actions.add_parser("check", parents=[common], help="判定一次调用是否拦截")
    check.add_argument("argv", nargs=argparse.REMAINDER, help="`--` 之后的命令")
    for name, text in (
        ("install-hook", "安装 .pth 启动钩子"),
        ("check-hook", "校验 .pth 启动钩子"),
        ("remove-hook", "卸载 .pth 启动钩子"),
    ):
        action = actions.add_parser(name, parents=[common], help=text)
        action.add_argument("--venv", default="", help="虚拟环境目录（缺省取配置）")

    eol_parser = subparsers.add_parser("eol", parents=[common], help="行尾护栏（工作树 CRLF 检查）")
    eol_parser.add_argument("--quiet", action="store_true", help="只打印结论行")
    eol_parser.add_argument("--fix", action="store_true", help="就地修正为 LF（写回工作树）")
    eol_parser.add_argument("--fix-staged", action="store_true", help="只修正已暂存文件并重新暂存（提交钩子用）")
    eol_parser.add_argument("--strict", action="store_true", help="工作树 CRLF 按失败处理（缺省仅告警）")

    checks_parser = subparsers.add_parser("checks", parents=[common], help="护栏检查（单进程 runner）")
    checks_parser.add_argument("--only", action="append", default=[], help="只跑这些标签（可重复）")

    host_parser = subparsers.add_parser(
        "system-host", parents=[common], help="通用测试宿主管理入口（读 [test_system]）"
    )
    host_parser.add_argument(
        "action",
        choices=("start", "status", "stop", "flush-coverage"),
        help="宿主动作（执行配置中对应命令）",
    )

    kiwi_parser = subparsers.add_parser("kiwi", parents=[common], help="Kiwi TCMS 用例登记与回读")
    kiwi_actions = kiwi_parser.add_subparsers(dest="action", required=True)
    register = kiwi_actions.add_parser("register", parents=[common], help="批量登记用例")
    register.add_argument("--cases", required=True, help="用例清单（TOML）")
    register.add_argument("--dry-run", action="store_true", help="只打印将执行的脚本")
    register.add_argument("--author", default="admin", help="用例作者账号")
    listing = kiwi_actions.add_parser("list", parents=[common], help="回读最近用例")
    listing.add_argument("--limit", type=int, default=10, help="条数")
    kiwi_actions.add_parser("ping", parents=[common], help="探测远端可达")

    base_parser = subparsers.add_parser("base", parents=[common], help="基座校验器（规则取自 [rules.*]）")
    base_actions = base_parser.add_subparsers(dest="checker", required=True)
    base_named = (
        ("base", "基座完整性（清单 / 跨层 / 命名 / 设计登记）"),
        ("backend-base", "后端基类体系（继承链 / 全量基类继承 / 错误码 / 迁移链）"),
        ("frontend-base", "前端基类体系（继承链 / 清单 / 体系根）"),
        ("service-boundaries", "服务边界与跨库访问（服务维 + 域级）"),
        ("bare-collections", "集合声明白名单"),
        ("snowflake-ids", "雪花 ID（模型列 / 契约字段）静态护栏"),
        ("test-db-isolation", "测试库隔离（自建库 / 裸 int ID / 清理他人数据）静态护栏"),
        ("test-premises", "测试状态前提（空库前提 / 逐例重装 / 独占库分类 / 全局状态锁）静态护栏"),
        ("test-system", "测试运行模型边界（旧装配 / 系统档替身 / 本地全局复位）静态护栏"),
        ("test-structure", "测试结构（继承链 / 夹具边界 / 生命周期与驱动唯一）静态护栏"),
        ("system-fields", "系统字段（form_key / data_source_key）"),
        ("prototype-review", "界面「实现 ↔ 原型」对照"),
        ("env-example", "环境变量模板键位"),
        ("docs-status", "需求 / 任务 / 计划一致性"),
        ("boundary-metrics", "服务边界与跨库访问度量采集"),
        ("product-literals", "产品字面量护栏（平台仓禁入面禁产品标识）"),
    )
    for name, text in base_named:
        action = base_actions.add_parser(name, parents=[common], help=text)
        if name in (
            "base",
            "backend-base",
            "frontend-base",
            "service-boundaries",
            "bare-collections",
            "snowflake-ids",
            "test-db-isolation",
            "test-premises",
            "test-system",
            "test-structure",
            "system-fields",
            "prototype-review",
            "env-example",
            "product-literals",
        ):
            action.add_argument("--self-test", action="store_true", help="只跑内置判定向量")
        if name in (
            "backend-base",
            "service-boundaries",
            "bare-collections",
            "product-literals",
            "test-db-isolation",
            "test-premises",
        ):
            action.add_argument("--update-baseline", action="store_true", help="按当前扫描结果重写基线")
        if name in ("service-boundaries", "bare-collections", "product-literals"):
            action.add_argument("--json", action="store_true", help="以 JSON 输出结果")
        if name in (
            "base",
            "backend-base",
            "frontend-base",
            "system-fields",
            "env-example",
            "bare-collections",
            "snowflake-ids",
            "test-db-isolation",
            "test-premises",
            "test-system",
            "test-structure",
            "product-literals",
        ):
            action.add_argument(
                "--files-from",
                default="",
                help=(
                    "只扫清单内文件（一行一个相对仓根路径；增量模式，规则为文件局部故与全量等价）；"
                    "`base` 的全局判据（清单一致 / 设计登记 / 命名形态）在增量模式下不判"
                ),
            )
        if name == "test-db-isolation":
            action.add_argument(
                "--list-own-db",
                action="store_true",
                help="只导出 own_db 白名单清单（文件 / 用例 / 理由）",
            )
        if name == "test-premises":
            action.add_argument(
                "--list-own-db",
                action="store_true",
                help="只导出 own_db 台账（文件 / 作用域 / scope / 理由）",
            )
        if name == "service-boundaries":
            action.add_argument("--no-cache", action="store_true", help="不用表声明索引缓存（现扫全量）")
            action.add_argument(
                "--files-from",
                default="",
                help=(
                    "只对清单内文件跑逐文件判据（一行一个相对仓根路径）；全局判据恒全量，"
                    "触碰布局 / 基线 / 例外 / 归属登记或清单内文件已删除时自动升为全量"
                ),
            )
        if name == "product-literals":
            action.add_argument("--baseline-ref", default="", help="基线只减不增断言的比较基准（缺省取配置）")
        if name == "bare-collections":
            action.add_argument("--report", action="store_true", help="只打印统计报告")
        if name == "prototype-review":
            action.add_argument("--changed", nargs="?", const="", default=None, help="比较基准（缺省取配置）")
            action.add_argument("--task", default="", help="只核对单个任务目录")
        if name == "docs-status":
            action.add_argument("--stage", default="", help="阶段目录名（缺省取配置）")
            action.add_argument("--all", action="store_true", help="核对全部阶段")
            action.add_argument("--strict", action="store_true", help="软提示同样阻断")
            action.add_argument(
                "--files-from",
                default="",
                help="只核对清单命中的阶段（一行一个相对仓根路径；阶段内三向对账仍需整段核）",
            )
        if name == "boundary-metrics":
            action.add_argument("--metrics-url", default="", help="运行期指标端点（可选）")
            action.add_argument("--out", default="", help="结果写为 JSON")
            action.add_argument("--fail-on-violation", action="store_true", help="静态越界非零时退码 1")
            action.add_argument(
                "--files-from",
                default="",
                help="只采清单内文件（一行一个相对仓根路径；增量模式，全局判据仍全量）",
            )

    return parser


def _root(args: argparse.Namespace) -> Path:
    """解析仓库根。

    Args:
        args: 解析结果。

    Returns:
        Path: 仓库根绝对路径。
    """
    return Path(args.root or ".").resolve()


def _load(args: argparse.Namespace) -> Config:
    """加载配置。

    Args:
        args: 解析结果。

    Returns:
        Config: 配置对象。
    """
    return load_for(_root(args), getattr(args, "config", ""))


def _resolve_jobs(args: argparse.Namespace, cfg: Config) -> str:
    """解析并行档位：命令行显式值 > 仓配置 > 引擎缺省。

    档位单源（计划表 #55）：本地预检与 CI 都从 `[pytest].jobs` 取值，避免两侧各写一个数字后漂移。
    命令行仍保留 `--jobs` 以便单次排障覆盖，但**不再作为缺省来源**。

    Args:
        args: 解析结果（`jobs` 为 None 表示命令行未显式指定）。
        cfg: 仓配置。

    Returns:
        str: 档位取值（`auto` / 正整数 / `off`）。
    """
    explicit = getattr(args, "jobs", None)
    if explicit:
        return str(explicit)
    return cfg.pytest.jobs or preflight.DEFAULT_JOBS


def _cmd_links(args: argparse.Namespace) -> int:
    """执行链接校验。

    Args:
        args: 解析结果。

    Returns:
        int: 退出码。
    """
    try:
        report = docs_links.check(_load(args))
    except FileNotFoundError as exc:
        error(f"[links] {exc}")
        return 2
    if not args.quiet:
        for item in report.findings[:50]:
            error(f"[{item.kind}] {item.file}:{item.line} -> {item.target}")
    out(f"链接自洽：断链 {report.broken} 处，失效锚点 {report.anchors} 处（扫描根：{_root(args)}）")
    return 1 if report.findings else 0


def _cmd_docs_scope(args: argparse.Namespace) -> int:
    """执行文档口径检查。

    Args:
        args: 解析结果。

    Returns:
        int: 退出码。
    """
    cfg = _load(args)
    if args.self_test:
        return _scope_self_test(cfg)
    files: list[Path] | None = None
    if args.files_from:
        listed = scan_scope.read_file_list(Path(str(args.files_from)))
        if listed is None:
            return 2
        files = scan_scope.select_files(cfg.root, listed)
        out(f"[docs-scope] 增量模式：只判清单内 {len(files)} 个文件")
    try:
        report = docs_scope.check(cfg, files)
    except FileNotFoundError as exc:
        error(f"[docs-scope] {exc}")
        return 2
    for item in report.findings:
        error(f"{item.file}:{item.line}: [{item.label}] {item.snippet}")
    out(f"[docs-scope] 检查 {report.files} 份文档：违规 {len(report.findings)} 处")
    if report.findings:
        error("工时与排期字样不得出现在过程文档；详见《计划文档规范》「进度唯一落点与边界」节")
        return 1
    return 0


def _scope_self_test(cfg: Config) -> int:
    """文档口径护栏的内置判定向量。

    Args:
        cfg: 仓配置。

    Returns:
        int: 退出码（0 通过 / 1 失败）。
    """
    samples: tuple[tuple[str, bool], ...] = (
        ("本任务 4h 交付", True),
        ("合计 34.5h", True),
        ("工时台账已回写", True),
        ("剩余排期见计划", True),
        ("甘特图见计划", True),
        ("工期偏差 20%", True),
        ("本任务交付会话管理三端点，用例 Kiwi 2195", False),
        ("M1 门禁达成", False),
        ("按域交付", False),
        ("恢复：RTO ≤4h、RPO ≤1h", False),
        ("版本 3.14 与 1.5 倍", False),
        ("见《计划文档规范》「进度唯一落点与边界」节 <!-- docs-scope:allow:引用规范原文 -->", False),
    )
    failures: list[str] = []
    for text, expected in samples:
        actual = bool(docs_scope.scan_text(text, cfg))
        if actual != expected:
            failures.append(f"{text!r}：实际 {actual}，期望 {expected}")
    whitelist_samples: list[tuple[str, bool]] = [
        (f"{prefix}自测样例.md", True) for prefix in cfg.docs.scope.whitelist_dirs
    ]
    whitelist_samples.extend((path, True) for path in cfg.docs.scope.whitelist_files)
    whitelist_samples.append(("自测/未声明目录/样例.md", False))
    for rel, expected in whitelist_samples:
        actual = docs_scope.is_whitelisted(rel, cfg)
        if actual != expected:
            failures.append(f"{rel!r}：白名单判定 {actual}，期望 {expected}")
    if failures:
        out("[docs-scope --self-test] 失败：")
        for item in failures:
            out(f"  - {item}")
        return 1
    out("[docs-scope --self-test] 全部通过")
    return 0


def _cmd_selection(args: argparse.Namespace) -> int:
    """推导选测结果并打印。

    Args:
        args: 解析结果。

    Returns:
        int: 退出码。
    """
    cfg = _load(args)
    try:
        changed = selection.read_changed(
            cfg.root,
            # 未显式给基准时按仓配置的 `[preflight].since`（与预检 / 执行器同一口径）
            changed_from=args.changed_from or cfg.preflight.since,
            changed_files=tuple(args.changed_file),
            changed_file_list=args.changed_file_list,
        )
    except RuntimeError as exc:
        error(f"[test-selection] {exc}（确需全量请交 CI；--force-full 仅用于推导）")
        return 1
    if args.format == "changed-services":
        services = (
            [] if cfg.backend is None else gitutil.changed_services(changed, cfg.backend.root, cfg.backend.groups)
        )
        out(" ".join(services))
        return 0
    if args.scope == "frontend":
        result = selection.build_frontend_selection(cfg, changed, force_full=args.force_full, depth=args.depth)
        out(_format_frontend(result, args.format))
        return 0
    try:
        picked = selection.build_selection(
            cfg,
            changed,
            base_threshold=args.base_threshold,
            base_ratio=args.base_ratio,
            force_full=args.force_full,
            depth=args.depth,
        )
    except RuntimeError as exc:
        error(f"[test-selection] {exc}")
        return 1
    out(_format_backend(picked, args.format))
    return 0


def _format_backend(result: selection.Selection, fmt: str) -> str:
    """按格式输出后端选测结果。

    Args:
        result: 选测结果。
        fmt: 输出格式。

    Returns:
        str: 输出文本。
    """
    if fmt == "pytest-args":
        return " ".join(result.test_paths)
    if fmt == "cov-args":
        return " ".join(f"--cov={module}" for module in result.cov_modules)
    if fmt == "projects":
        return " ".join(metric.name for metric in result.projects)
    payload = {
        "test_paths": list(result.test_paths),
        "cov_modules": list(result.cov_modules),
        "degraded": result.degraded,
        "reason": result.reason,
        "picked": result.picked,
        "total": result.total,
        "projects": {
            metric.name: {"picked": metric.picked, "total": metric.total, "degraded": metric.degraded}
            for metric in result.projects
        },
        "notes": list(result.notes),
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _format_frontend(result: selection.FrontendSelection, fmt: str) -> str:
    """按格式输出前端选测结果。

    Args:
        result: 前端选测结果。
        fmt: 输出格式。

    Returns:
        str: 输出文本。
    """
    if fmt == "packages":
        return " ".join(result.packages)
    payload = {
        "packages": list(result.packages),
        "degraded": result.degraded,
        "reason": result.reason,
        "notes": list(result.notes),
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _cmd_run_selected(args: argparse.Namespace) -> int:
    """执行定向测试。

    Args:
        args: 解析结果。

    Returns:
        int: 退出码。
    """
    cfg = _load(args)
    if args.force_full and not guard.is_ci():
        error("[test-selection] 拒绝执行：本地不允许强制全量（全量测试只由 CI 执行）。")
        error("  改完直接提交：提交前预检按改动面跑全（静态 + 护栏 + 定向用例 + 改动行覆盖率），一次拿到完整失败清单")
        return 2
    return preflight.run_selected(
        cfg,
        changed_from=args.changed_from,
        changed_files=tuple(args.changed_file),
        changed_file_list=args.changed_file_list,
        force_full=args.force_full,
        jobs=_resolve_jobs(args, cfg),
        cov=args.cov,
        cov_fail_under=args.cov_fail_under,
        max_rounds=args.max_rounds,
        timeout=args.timeout,
        pytest_cmd=args.pytest_cmd,
        pytest_cwd=args.pytest_cwd,
        pytest_args=tuple(args.pytest_arg),
        report_path=args.cov_json,
        depth=args.depth,
        allow_full=guard.is_ci(),
    )


def _cmd_run_changed(args: argparse.Namespace) -> int:
    """执行开发环（只跑改动相关内容）。

    Args:
        args: 解析结果。

    Returns:
        int: 退出码。
    """
    cfg = _load(args)
    return devloop.run_changed(
        cfg,
        changed_from=args.changed_from,
        changed_files=tuple(args.changed_file),
        changed_file_list=args.changed_file_list,
        jobs=_resolve_jobs(args, cfg),
        timeout=args.timeout,
        lint=not args.no_lint,
        frontend=not args.no_frontend,
        steps=not args.no_steps,
    )


def _read_files_from(source: str) -> tuple[str, ...]:
    """读取文件清单（`-` 表示标准输入；忽略空行与 `#` 注释）。

    Args:
        source: 清单文件路径或 `-`。

    Returns:
        tuple[str, ...]: 仓根相对路径。

    Raises:
        OSError: 清单文件不可读。
    """
    text = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
    return tuple(line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#"))


def _warn_dangling(cfg: Config, modules: tuple[str, ...]) -> None:
    """打印豁免 / 待补清单里的悬空登记（只告警不阻断）。

    Args:
        cfg: 仓配置。
        modules: 清单模块名。
    """
    dangling = selection.dangling_modules(cfg, modules)
    if dangling:
        error(f"[coverage] 登记悬空：{'、'.join(dangling)}（模块已无源文件，请从豁免 / 待补清单清理；只告警不阻断）")


def _cmd_coverage(args: argparse.Namespace) -> int:
    """执行覆盖率门禁。

    Args:
        args: 解析结果。

    Returns:
        int: 退出码。
    """
    data_file = Path(args.data_file).resolve()
    if args.clean:
        coverage.cleanup(data_file)
    paths: tuple[str, ...] | None = None
    if args.files_from:
        try:
            paths = _read_files_from(args.files_from)
        except OSError as exc:
            error(f"[coverage] 读取文件清单失败：{exc}")
            return 2
    if args.files_from_git:
        collected, reliable = gitutil.changes(Path(args.root).resolve(), args.files_from_git)
        if not reliable:
            error(f"[coverage] 取不到 git 变更（基准 {args.files_from_git!r} 不可用）")
            return 2
        paths = (*(paths or ()), *collected)
    cfg = _load(args)
    pending_path = Path(cfg.root) / cfg.coverage.pending_modules if cfg.coverage.pending_modules else None
    # 模块级 / 全量口径同样读待补清单：否则「改动行豁免、包级必红」两套结论互相打架
    # （2026-12-04 B6 实测：平台服务子流水线会因已登记的 4 条缺口整体失败）。
    pending = coverage.read_pending_modules(pending_path) if pending_path is not None else ()
    # 单元档判不了的模块（集成档 / 方言档专属）同样按豁免处理：全量档把整个包判 100% 时，
    # 达梦方言 / 迁移守卫 / 种子 CLI 一类路径结构上到不了（2026-12-05 CI 实测：基座包 20 个
    # 模块 1930 行缺口，9 个服务包全 100%）。它们由集成档判定，这里只说明不阻断。
    if cfg.backend is not None and cfg.backend.unit_coverage_excludes:
        pending = (*pending, *cfg.backend.unit_coverage_excludes)
    _warn_dangling(cfg, pending)
    try:
        return coverage.check(
            data_file,
            Path(args.out).resolve(),
            tuple(args.module),
            fail_under=args.fail_under,
            quiet=args.quiet,
            paths=paths,
            gaps_out=Path(args.gaps_out).resolve() if args.gaps_out else None,
            pending=pending,
        )
    except RuntimeError as exc:
        error(f"[coverage] {exc}")
        return 2


def _cmd_coverage_changed(args: argparse.Namespace) -> int:
    """执行改动行覆盖率门禁（清单从标准输入读）。

    Args:
        args: 解析结果。

    Returns:
        int: 退出码。
    """
    data_file = Path(args.data_file).resolve()
    if args.clean:
        coverage.cleanup(data_file)
    files = tuple(line.strip() for line in sys.stdin.read().splitlines() if line.strip())
    cfg = _load(args)
    pending_path = Path(cfg.root) / cfg.coverage.pending_modules if cfg.coverage.pending_modules else None
    pending = coverage.read_pending_modules(pending_path) if pending_path is not None else ()
    _warn_dangling(cfg, pending)
    try:
        return coverage.check_changed(
            Path(args.root).resolve(),
            data_file,
            Path(args.out).resolve(),
            files,
            quiet=args.quiet,
            pending=pending,
        )
    except RuntimeError as exc:
        error(f"[coverage-changed] {exc}")
        return 2


def _cmd_system_host(args: argparse.Namespace) -> int:
    """执行通用测试宿主管理动作。

    Args:
        args: 解析结果。

    Returns:
        int: 命令退出码。
    """
    return system_host.run_action(_load(args), str(args.action))


def _cmd_preflight(args: argparse.Namespace) -> int:
    """执行预检引擎（仅 CI 可手动调用；本地一律拒绝，改走 `engkit push`）。

    Args:
        args: 解析结果。

    Returns:
        int: 退出码。
    """
    cfg = _load(args)
    if args.self_test:
        return preflight.self_test(cfg)
    mode = preflight.resolve_mode(full=args.full)
    return preflight.run_preflight(
        cfg,
        mode=mode,
        jobs=_resolve_jobs(args, cfg),
        no_cov=args.no_cov,
        no_scope=args.no_scope,
        step_seconds=args.step_seconds,
        budget_seconds=args.budget_seconds,
    )


def _cmd_push(args: argparse.Namespace) -> int:
    """执行推送入口（预检通过后自动推送）。

    Args:
        args: 解析结果。

    Returns:
        int: 退出码。
    """
    cfg = _load(args)
    return push.run_push(
        cfg,
        full=args.full,
        remote=args.remote,
        branch=args.branch,
        jobs=_resolve_jobs(args, cfg),
        step_seconds=args.step_seconds,
        budget_seconds=args.budget_seconds,
    )


def _cmd_guard(args: argparse.Namespace) -> int:
    """执行重命令拦截相关动作。

    Args:
        args: 解析结果。

    Returns:
        int: 退出码。
    """
    cfg = _load(args)
    if args.action == "check":
        argv = list(args.argv)
        if argv and argv[0] == "--":
            argv = argv[1:]
        if not argv:
            error("[guard] 缺少命令：用法 `engkit guard check -- <命令...>`")
            return 2
        kind = guard.should_block(argv, cfg.guard)
        if kind:
            error(guard.heavy_guidance(kind))
            return 1
        out("[guard] 放行")
        return 0
    venv = Path(args.venv) if args.venv else cfg.root / ".venv"
    found = guard.site_packages(venv)
    if found is None:
        error(f"[guard] 未找到 venv 的 site-packages：{venv}")
        return 1
    source_root = Path(__file__).resolve().parents[1]
    if args.action == "install-hook":
        target = guard.install_hook(found, source_root)
        out(f"[guard] 已安装：{target}")
        return 0
    if args.action == "check-hook":
        return guard.check_hook(found, source_root)
    return guard.remove_hook(found)


def _cmd_checks(args: argparse.Namespace) -> int:
    """执行护栏检查（单进程 runner；命令占位符在此展开）。

    Args:
        args: 解析结果。

    Returns:
        int: 退出码（0 全通过 / 1 有失败）。
    """
    cfg = _load(args)
    entries = [
        dataclasses.replace(entry, cmd=tuple(preflight.expand(cfg, entry.cmd))) for entry in cfg.preflight.self_tests
    ]
    if not entries:
        out("[checks] 未登记任何检查（`[[preflight.self_tests]]` 为空）")
        return 0
    failures = checks.run_batch(cfg, entries, only=tuple(str(item) for item in args.only))
    return 1 if failures else 0


def _cmd_eol(args: argparse.Namespace) -> int:
    """执行行尾检查（可选就地修正）。

    Args:
        args: 解析结果。

    Returns:
        int: 退出码。
    """
    cfg = _load(args)
    if args.fix_staged:
        fixed = eol.fix_staged(cfg.root, cfg.eol)
        if fixed:
            out(f"[eol] 已把 {len(fixed)} 个暂存文件改回 LF 并重新暂存")
    report = eol.check(cfg.root, cfg.eol)
    if report.skipped:
        out(f"[eol] {report.skipped}")
        return 0
    if report.ineffective:
        error(
            f"[eol] 护栏失效：仓内 {report.files} 个文件均判不出期望行尾"
            "——仓根缺 `.gitattributes` 或未声明 `* text=auto eol=lf`"
        )
        error("补上 `.gitattributes`（`* text=auto eol=lf` + `*.sh text eol=lf` + `*.bat text eol=crlf`）后重跑")
        return 2
    if args.fix and report.findings:
        fixed = eol.normalize(cfg.root, report)
        out(f"[eol] 已把 {len(fixed)} 个文件改回 LF")
        return 0
    out(f"[eol] 检查 {report.files} 个文件：行尾违规 {len(report.findings)} 个")
    if not args.quiet:
        for item in report.findings[:50]:
            error(f"{item.file}: 工作树为 {item.actual}，按 .gitattributes 应为 {item.expected}")
        if len(report.findings) > 50:
            error(f"...（其余 {len(report.findings) - 50} 个从略）")
    if report.findings:
        if not args.quiet:
            if args.strict:
                error("--strict：行尾违规按失败处理；改用 LF 保存或执行 engkit eol --fix")
            else:
                error(
                    "告警（不阻断）：入库内容已由 .gitattributes 归一为 LF；要工作树字节也干净就执行 engkit eol --fix"
                )
        return 1 if args.strict else 0
    return 0


def _cmd_kiwi(args: argparse.Namespace) -> int:
    """执行用例登记相关动作。

    Args:
        args: 解析结果。

    Returns:
        int: 退出码。
    """
    cfg = _load(args)
    if args.action == "register":
        return kiwi.register(cfg, Path(args.cases), dry_run=args.dry_run, author=args.author)
    if args.action == "list":
        return kiwi.list_cases(cfg, limit=args.limit)
    return kiwi.ping(cfg)


def _cmd_base(args: argparse.Namespace) -> int:
    """执行基座校验器（规则取自仓配置 `[rules.*]`）。

    Args:
        args: 解析结果。

    Returns:
        int: 退出码。
    """
    cfg = _load(args)
    name = args.checker
    if name == "base":
        from .base import base_docs

        return base_docs.run(cfg, as_self_test=bool(args.self_test), files_from=str(args.files_from))
    if name == "backend-base":
        from .base import backend_base

        return backend_base.run(
            cfg,
            as_self_test=bool(args.self_test),
            update_baseline=bool(args.update_baseline),
            files_from=str(args.files_from),
        )
    if name == "frontend-base":
        from .base import frontend_base

        return frontend_base.run(
            cfg,
            as_self_test=bool(args.self_test),
            files_from=str(args.files_from),
        )
    if name == "service-boundaries":
        from .base import service_boundaries

        return service_boundaries.run(
            cfg,
            json_output=bool(args.json),
            update_baseline=bool(args.update_baseline),
            as_self_test=bool(args.self_test),
            files_from=str(args.files_from),
            cache=not args.no_cache,
        )
    if name == "boundary-metrics":
        from .base import metrics

        return metrics.run(
            cfg,
            metrics_url=str(args.metrics_url),
            out_path=str(args.out),
            fail_on_violation=bool(args.fail_on_violation),
            files_from=str(args.files_from),
        )
    if name == "bare-collections":
        from .base import bare_collections

        return bare_collections.run(
            cfg,
            json_output=bool(args.json),
            report_mode=bool(args.report),
            update_baseline=bool(args.update_baseline),
            as_self_test=bool(args.self_test),
            files_from=str(args.files_from),
        )
    if name == "system-fields":
        from .base import system_fields

        return system_fields.run(cfg, as_self_test=bool(args.self_test), files_from=str(args.files_from))
    if name == "snowflake-ids":
        from .base import snowflake_ids

        return snowflake_ids.run(
            cfg,
            as_self_test=bool(args.self_test),
            files_from=str(args.files_from),
        )
    if name == "test-db-isolation":
        from .base import test_db_isolation

        return test_db_isolation.run(
            cfg,
            as_self_test=bool(args.self_test),
            files_from=str(args.files_from),
            list_own_db=bool(args.list_own_db),
            update_baseline=bool(args.update_baseline),
        )
    if name == "test-premises":
        from .base import test_premises

        return test_premises.run(
            cfg,
            as_self_test=bool(args.self_test),
            files_from=str(args.files_from),
            list_own_db=bool(args.list_own_db),
            update_baseline=bool(args.update_baseline),
        )
    if name == "test-system":
        from .base import test_system

        return test_system.run(
            cfg,
            as_self_test=bool(args.self_test),
            files_from=str(args.files_from),
        )
    if name == "test-structure":
        from .base import test_structure

        return test_structure.run(
            cfg,
            as_self_test=bool(args.self_test),
            files_from=str(args.files_from),
        )
    if name == "prototype-review":
        from .base import prototype_review

        rule = cfg.prototype_rules
        fallback = rule.base if rule is not None else ""
        changed = "" if args.changed is None else (str(args.changed) or fallback)
        return prototype_review.run(cfg, changed=changed, task=str(args.task), as_self_test=bool(args.self_test))
    if name == "env-example":
        from .base import env_example

        return env_example.run(cfg, as_self_test=bool(args.self_test), files_from=str(args.files_from))
    if name == "product-literals":
        from .base import product_literals

        return product_literals.run(
            cfg,
            json_output=bool(args.json),
            update_baseline=bool(args.update_baseline),
            baseline_ref=str(args.baseline_ref),
            as_self_test=bool(args.self_test),
            files_from=str(args.files_from),
        )
    from .base import docs_status

    return docs_status.run(
        cfg,
        stage=str(args.stage),
        all_stages=bool(args.all),
        strict=bool(args.strict),
        files_from=str(args.files_from),
    )


_HANDLERS = {
    "base": _cmd_base,
    "links": _cmd_links,
    "docs-scope": _cmd_docs_scope,
    "selection": _cmd_selection,
    "run-selected": _cmd_run_selected,
    "run-changed": _cmd_run_changed,
    "coverage": _cmd_coverage,
    "coverage-changed": _cmd_coverage_changed,
    "preflight": _cmd_preflight,
    "push": _cmd_push,
    "guard": _cmd_guard,
    "eol": _cmd_eol,
    "checks": _cmd_checks,
    "system-host": _cmd_system_host,
    "kiwi": _cmd_kiwi,
}
"""子命令 → 处理函数。"""


def main(argv: list[str] | None = None) -> int:
    """命令行入口。

    Args:
        argv: 参数（缺省取 `sys.argv[1:]`）。

    Returns:
        int: 退出码。
    """
    configure_stdio()
    args = _build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    try:
        return _HANDLERS[args.command](args)
    except ConfigError as exc:
        error(f"[engkit] {exc}")
        return 2


if __name__ == "__main__":  # pragma: no cover - 模块直接执行
    raise SystemExit(main())
