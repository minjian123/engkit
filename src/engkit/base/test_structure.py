"""测试结构静态护栏（`engkit base test-structure`）。

为什么要有它：测试基类体系（《测试规范》14.4 / 《测试基类体系说明》）的价值在「结构可审计」，
但结构没人查就会退回「裸函数 + 自造夹具」——这类违规**跑得通、覆盖率也够**，只有结构判定能拦。

规则（AST 判定，不导入被测文件）：

- **S1 裸函数用例**：`test_*.py` 里不得有模块级 `test_*` 函数，用例必须是基类方法。
- **S2 夹具边界**：`test_*.py` 与 `conftest.py` 都不得声明 pytest 夹具
  （`pytest.fixture` / `pytest_asyncio.fixture`）——业务资源（库 / 应用 / 身份 / 参数）一律由基类持有，
  `conftest.py` 只允许放钩子（`pytest_configure` 等），否则等于把夹具入口又开回来。
- **S3 生命周期唯一**：`asyncSetUp` / `asyncTearDown` 只允许在 `case_module` 定义一份。
- **S4 继承链接入**：`test_*.py` 中每个 `Test*` 类必须沿本模块继承链落到能力层或服务中间层的类。
- **S5 服务不直连能力层**：`service_roots` 下的用例只能经服务中间层派生，不得直接继承能力层。
- **S6 驱动唯一**：全仓只有一个驱动夹具（`driver_name`），且落在 `driver_file`。

增量模式（`--files-from`）只判 S1 / S2 / S4 / S5（文件局部判据）；S3 / S6 是全局判据，
增量模式下显式跳过（与 `base` 的全局判据同口径），由推送环与 CI 的全量档兜底。
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import NamedTuple

from ..config import Config, TestStructureRules
from ..console import out
from .rules import RulesError, read_text, require
from .scan_scope import STDIN_LIST

MIN_KEYS = ("scan_targets", "case_module", "driver_file")
"""未登记时报错给出的最小键指引。"""

S1 = "S1"
S2 = "S2"
S3 = "S3"
S4 = "S4"
S5 = "S5"
S6 = "S6"
"""规则码。"""


class Hit(NamedTuple):
    """一处命中。

    Attributes:
        file: 相对仓库根的 POSIX 路径。
        code: 规则码（S1-S6）。
        lineno: 行号（仅用于报告）。
        message: 问题描述。
    """

    file: str
    code: str
    lineno: int
    message: str


def _decorator_name(node: ast.expr) -> str:
    """取装饰器的点分名（`pytest.fixture(...)` → `pytest.fixture`）。

    Args:
        node: 装饰器表达式。

    Returns:
        str: 点分名；取不到返回空串。
    """
    target = node.func if isinstance(node, ast.Call) else node
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        parts: list[str] = [target.attr]
        current: ast.expr = target.value
        while isinstance(current, ast.Attribute):
            parts.append(current.attr)
            current = current.value
        if isinstance(current, ast.Name):
            parts.append(current.id)
        return ".".join(reversed(parts))
    return ""


def _base_name(node: ast.expr) -> str:
    """取基类表达式的名字（只取最后一段，够用于继承链回溯）。

    Args:
        node: 基类表达式。

    Returns:
        str: 类名；非 `Name` / `Attribute` 返回空串。
    """
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _class_map(tree: ast.Module) -> dict[str, tuple[str, ...]]:
    """本模块「类名 → 直接基类名」映射。

    Args:
        tree: 模块 AST。

    Returns:
        dict[str, tuple[str, ...]]: 映射（保插入序）。
    """
    mapping: dict[str, tuple[str, ...]] = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            mapping[node.name] = tuple(name for name in (_base_name(base) for base in node.bases) if name)
    return mapping


def _reaches(name: str, local: dict[str, tuple[str, ...]], known: frozenset[str]) -> bool:
    """类名沿本模块继承链是否最终落到 `known` 中的某个类（含自身）。

    Args:
        name: 起始类名。
        local: 本模块的继承映射。
        known: 允许的根类名集合。

    Returns:
        bool: 能落到已知根类为 True。
    """
    seen: set[str] = set()
    pending: list[str] = [name]
    while pending:
        current = pending.pop()
        if current in known:
            return True
        if current in seen:
            continue
        seen.add(current)
        pending.extend(local.get(current, ()))
    return False


def _module_tests(tree: ast.Module) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """模块级（非类内）`test_*` 函数节点。"""
    return [
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")
    ]


def _fixture_decorated(tree: ast.Module, names: tuple[str, ...]) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """声明了 pytest 夹具的函数节点。"""
    hits: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
            _decorator_name(item) in names for item in node.decorator_list
        ):
            hits.append(node)
    return hits


def _lifecycle_defs(tree: ast.Module, names: tuple[str, ...]) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """定义了生命周期钩子的函数节点。"""
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names
    ]


def _driver_defs(tree: ast.Module, name: str) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """定义了驱动夹具的函数节点。"""
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
    ]


def _is_service(rel_path: str, rule: TestStructureRules) -> bool:
    """相对路径是否属于服务侧测试根。"""
    return any(
        rel_path == root.rstrip("/") or rel_path.startswith(f"{root.rstrip('/')}/") for root in rule.service_roots
    )


def scan_test_file(rel_path: str, tree: ast.Module, rule: TestStructureRules, known: frozenset[str]) -> list[Hit]:
    """扫描一个用例文件的 S1 / S2 / S4 / S5。

    Args:
        rel_path: 相对仓库根的 POSIX 路径。
        tree: 模块 AST。
        rule: 规则段。
        known: 允许的根类名（能力层 + 服务中间层）。

    Returns:
        list[Hit]: 命中清单。
    """
    hits: list[Hit] = []
    for node in _module_tests(tree):
        hits.append(
            Hit(rel_path, S1, node.lineno, "S1 裸函数用例：用例必须是继承 Case 的类方法（模块级 test_* 函数不允许）")
        )
    for node in _fixture_decorated(tree, rule.fixture_decorators):
        hits.append(
            Hit(rel_path, S2, node.lineno, f"S2 用例文件自带夹具：{node.name}()（业务资源归基类，夹具只递内建工具）")
        )
    local = _class_map(tree)
    for node in tree.body:
        if not isinstance(node, ast.ClassDef) or not node.name.startswith(rule.test_class_prefix):
            continue
        if not _reaches(node.name, local, known):
            hits.append(
                Hit(
                    rel_path,
                    S4,
                    node.lineno,
                    f"S4 未接入继承链：{node.name} 的基类不在能力层 / 服务中间层内（见《测试基类体系说明》）",
                )
            )
            continue
        if _is_service(rel_path, rule):
            direct = [name for name in (_base_name(base) for base in node.bases) if name in rule.capability_bases]
            if direct:
                hits.append(
                    Hit(
                        rel_path,
                        S5,
                        node.lineno,
                        f"S5 服务用例直连能力层：{node.name}({', '.join(direct)})（必须经服务中间层派生）",
                    )
                )
    return hits


def scan_conftest(rel_path: str, tree: ast.Module, rule: TestStructureRules) -> list[Hit]:
    """扫描一个 `conftest.py` 的 S2（不得声明夹具）。

    Args:
        rel_path: 相对仓库根的 POSIX 路径。
        tree: 模块 AST。
        rule: 规则段。

    Returns:
        list[Hit]: 命中清单。
    """
    hits: list[Hit] = []
    for node in _fixture_decorated(tree, rule.fixture_decorators):
        hits.append(
            Hit(
                rel_path,
                S2,
                node.lineno,
                f"S2 conftest 不得声明夹具：{node.name}()（资源归基类，入口只留钩子）",
            )
        )
    return hits


def scan_global_file(rel_path: str, tree: ast.Module, rule: TestStructureRules) -> list[Hit]:
    """扫描一个文件的 S3 / S6（全局唯一性）。

    Args:
        rel_path: 相对仓库根的 POSIX 路径。
        tree: 模块 AST。
        rule: 规则段。

    Returns:
        list[Hit]: 命中清单。
    """
    hits: list[Hit] = []
    if rel_path != rule.case_module:
        for node in _lifecycle_defs(tree, rule.lifecycle_names):
            hits.append(
                Hit(
                    rel_path,
                    S3,
                    node.lineno,
                    f"S3 重复生命周期：{node.name}() 只允许在 {rule.case_module} 定义一份",
                )
            )
    if rel_path != rule.driver_file:
        for node in _driver_defs(tree, rule.driver_name):
            hits.append(
                Hit(
                    rel_path,
                    S6,
                    node.lineno,
                    f"S6 重复驱动：{rule.driver_name}() 只允许在 {rule.driver_file} 定义一份",
                )
            )
    return hits


def scan_file(rel_path: str, text: str, rule: TestStructureRules, known: frozenset[str]) -> list[Hit]:
    """扫描单个文件（用例文件判 S1/S2/S4/S5，全局判 S3/S6）。

    Args:
        rel_path: 相对仓库根的 POSIX 路径。
        text: 文件全文。
        rule: 规则段。
        known: 允许的根类名（能力层 + 服务中间层）。

    Returns:
        list[Hit]: 命中清单（语法错误返回空，交由静态检查步骤报出）。
    """
    try:
        tree = ast.parse(text, filename=rel_path)
    except SyntaxError:
        return []
    hits: list[Hit] = []
    name = Path(rel_path).name
    if name == rule.conftest_name:
        hits.extend(scan_conftest(rel_path, tree, rule))
    elif name.startswith(rule.test_prefix):
        hits.extend(scan_test_file(rel_path, tree, rule, known))
    hits.extend(scan_global_file(rel_path, tree, rule))
    return hits


def _known_bases(root: Path, rule: TestStructureRules) -> frozenset[str]:
    """取允许的根类名：能力层 + 服务中间层文件里定义的类。

    Args:
        root: 仓库根。
        rule: 规则段。

    Returns:
        frozenset[str]: 根类名集合。
    """
    names: set[str] = set(rule.case_bases)
    for relative in rule.middle_layer:
        middle = root / relative
        if not middle.is_file():
            continue
        try:
            tree = ast.parse(middle.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        names.update(node.name for node in tree.body if isinstance(node, ast.ClassDef))
    return frozenset(names)


def _iter_files(root: Path, rule: TestStructureRules, files_from: str) -> list[str]:
    """枚举待扫描文件（相对仓根 POSIX 路径）。

    Args:
        root: 仓库根。
        rule: 规则段。
        files_from: 变更清单文件（空串表示全量）。

    Returns:
        list[str]: 相对路径清单。
    """
    if files_from:
        source = sys.stdin.read() if files_from == STDIN_LIST else read_text(Path(files_from))
        return [
            line.strip().replace("\\", "/")
            for line in source.splitlines()
            if line.strip().endswith(".py") and (root / line.strip().replace("\\", "/")).is_file()
        ]
    files: list[str] = []
    excluded = set(rule.exclude_parts)
    for target in rule.scan_targets:
        base = root / target
        if not base.exists():
            continue
        for path in sorted(base.rglob("*.py")):
            relative = path.relative_to(root)
            if excluded & set(relative.parts) or any(part.startswith(".") for part in relative.parts):
                continue
            files.append(relative.as_posix())
    return files


def self_test(rule: TestStructureRules) -> int:
    """自检：合规 / 各类违规向量。

    Args:
        rule: 规则段。

    Returns:
        int: 退出码（0 通过 / 1 失败）。
    """
    known = frozenset(rule.case_bases) | frozenset({"PlatformCase"})
    vectors: list[tuple[str, str, int]] = [
        (
            "合规（类继承能力层）",
            "from x import UnitCase\n\n\nclass TestA(UnitCase):\n    async def test_x(self):\n        pass\n",
            0,
        ),
        ("合规（继承服务中间层）", "from x import PlatformCase\n\n\nclass TestA(PlatformCase):\n    pass\n", 0),
        ("裸函数用例", "def test_a():\n    pass\n", 1),
        ("用例文件自带夹具", "import pytest\n\n\n@pytest.fixture\ndef probe():\n    return 1\n", 1),
        ("未接入继承链", "class TestA:\n    pass\n", 1),
        (
            "本模块内间接继承",
            "from x import UnitCase\n\n\nclass _Base(UnitCase):\n    pass\n\n\nclass TestA(_Base):\n    pass\n",
            0,
        ),
    ]
    bad = 0
    for title, text, expect in vectors:
        hits = scan_test_file("backend/tests/test_demo.py", ast.parse(text), rule, known)
        found = [hit for hit in hits if hit.code in {S1, S2, S4, S5}]
        flag = "OK" if len(found) == expect else "FAIL"
        bad += flag == "FAIL"
        out(f"  [{flag}] {title}：期望 {expect} 项，实得 {len(found)} 项")
    service = "from x import UnitCase\n\n\nclass TestA(UnitCase):\n    pass\n"
    service_rule = TestStructureRules(
        scan_targets=rule.scan_targets,
        case_module=rule.case_module,
        driver_file=rule.driver_file,
        capability_bases=rule.capability_bases,
        service_roots=("backend/services",),
    )
    hits = scan_test_file("backend/services/platform/tests/test_demo.py", ast.parse(service), service_rule, known)
    flag = "OK" if [hit.code for hit in hits] == [S5] else "FAIL"
    bad += flag == "FAIL"
    out(f"  [{flag}] 服务用例直连能力层：期望 [S5]，实得 {[hit.code for hit in hits]}")

    lifecycle = "class Case:\n    async def asyncSetUp(self):\n        pass\n"
    hits = scan_global_file("backend/other.py", ast.parse(lifecycle), rule)
    flag = "OK" if [hit.code for hit in hits] == [S3] else "FAIL"
    bad += flag == "FAIL"
    out(f"  [{flag}] 重复生命周期：期望 [S3]，实得 {[hit.code for hit in hits]}")

    hits = scan_global_file(rule.case_module, ast.parse(lifecycle), rule)
    flag = "OK" if not hits else "FAIL"
    bad += flag == "FAIL"
    out(f"  [{flag}] 落点文件放行：期望 []，实得 {[hit.code for hit in hits]}")

    driver = "def case_lifecycle():\n    pass\n"
    hits = scan_global_file("backend/other.py", ast.parse(driver), rule)
    flag = "OK" if [hit.code for hit in hits] == [S6] else "FAIL"
    bad += flag == "FAIL"
    out(f"  [{flag}] 重复驱动：期望 [S6]，实得 {[hit.code for hit in hits]}")

    out(f"\n[check_test_structure self-test] {'通过' if not bad else '不通过'}：断言用例 {len(vectors) + 4} 个")
    return 1 if bad else 0


def run(cfg: Config, *, as_self_test: bool = False, files_from: str = "") -> int:
    """执行测试结构静态护栏。

    Args:
        cfg: 仓配置。
        as_self_test: 是否只跑内置自检。
        files_from: 变更清单文件（空串表示全量）。

    Returns:
        int: 退出码（0 通过 / 1 有问题 / 2 规则缺失）。
    """
    try:
        rule = require(cfg.test_structure_rules, "test_structure", MIN_KEYS)
    except RulesError as exc:
        out(f"[check_test_structure] {exc}")
        return 2
    if as_self_test:
        return self_test(rule)
    known = _known_bases(cfg.root, rule)
    files = _iter_files(cfg.root, rule, files_from)
    hits = [hit for rel_path in files for hit in scan_file(rel_path, read_text(cfg.root / rel_path), rule, known)]
    incremental = bool(files_from)
    if incremental:
        hits = [hit for hit in hits if hit.code not in {S3, S6}]
    if hits:
        out(f"[check_test_structure] 不通过：{len(hits)} 项（扫描 {len(files)} 个文件）")
        for hit in hits:
            out(f"  - {hit.file}:{hit.lineno}: {hit.message}")
        return 1
    scope = "文件局部判据（增量）" if incremental else "全部规则"
    out(f"[check_test_structure] 通过：{len(files)} 个文件、{scope}无结构违规")
    return 0
