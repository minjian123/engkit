"""测试结构护栏（`engkit base test-structure`）用例。

覆盖判定的全部分支：六条规则的正反向量、继承链回溯（含环）、文件枚举（全量 / 增量）、
规则缺失与自检入口。被测对象是纯静态扫描，全部用内联源码文本，不落临时仓。
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from engkit.base import test_structure
from engkit.base.test_structure import TestStructureRules as StructureRules

RULE = StructureRules(
    scan_targets=("backend",),
    case_module="backend/case.py",
    driver_file="backend/plugin.py",
    middle_layer=("backend/middle.py",),
    service_roots=("backend/services",),
)
"""缺省规则（与 bms 的 engkit.toml 同形）。"""

KNOWN = frozenset({"Case", "UnitCase", "DbCase", "ApiCase", "FlowCase", "PlatformCase"})
"""允许的根类名（能力层 + 服务中间层）。"""


def _decorator(text: str) -> ast.expr:
    """取示例源码首个函数的第一个装饰器（显式断言节点类型，避免宽类型直取）。"""
    node = ast.parse(text).body[0]
    assert isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    return node.decorator_list[0]


def _bases(text: str) -> list[ast.expr]:
    """取示例源码首个类的基类清单。"""
    node = ast.parse(text).body[0]
    assert isinstance(node, ast.ClassDef)
    return list(node.bases)


def _hits(text: str, *, rel: str = "backend/tests/test_demo.py", rule: StructureRules = RULE) -> list[str]:
    """扫描一段源码，返回规则码列表。"""
    return [hit.code for hit in test_structure.scan_test_file(rel, ast.parse(text), rule, KNOWN)]


def test_decorator_and_base_names() -> None:
    """装饰器 / 基类名解析：点分链、裸名、取不到时为空串。"""
    assert test_structure._decorator_name(_decorator("@pytest.fixture\ndef f(): pass")) == "pytest.fixture"
    assert test_structure._decorator_name(_decorator("@pytest.fixture()\ndef f(): pass")) == "pytest.fixture"
    assert test_structure._decorator_name(_decorator("@fixture\ndef f(): pass")) == "fixture"
    assert test_structure._decorator_name(_decorator("@ns.mark.x\ndef f(): pass")) == "ns.mark.x"
    # 两段（`a.b`）：循环体不执行的路径
    assert test_structure._decorator_name(_decorator("@pytest.mark\ndef f(): pass")) == "pytest.mark"
    assert test_structure._decorator_name(_decorator("@(lambda f: f)\ndef f(): pass")) == ""
    assert test_structure._decorator_name(_decorator("@factory()[0]\ndef f(): pass")) == ""
    # 根不是 Name（`factory().mark`）：点分链取不到前缀
    assert test_structure._decorator_name(_decorator("@factory().mark\ndef f(): pass")) == "mark"

    bases = _bases("class A(ns.Base, Plain, factory()): pass")
    assert test_structure._base_name(bases[0]) == "Base"
    assert test_structure._base_name(bases[1]) == "Plain"
    assert test_structure._base_name(bases[2]) == ""


def test_reaches_handles_cycle() -> None:
    """继承链回溯：环形继承不死循环；未知基类判 False。"""
    local = {"A": ("B",), "B": ("A",)}
    assert test_structure._reaches("A", local, KNOWN) is False
    assert test_structure._reaches("A", {"A": ("B",), "B": ("UnitCase",)}, KNOWN) is True


def test_s1_bare_function() -> None:
    """S1：模块级 `test_*` 函数（含 async）即违规；类方法不算。"""
    assert _hits("def test_a():\n    pass\n") == ["S1"]
    assert _hits("async def test_a():\n    pass\n") == ["S1"]
    assert _hits("class TestA(UnitCase):\n    async def test_a(self):\n        pass\n") == []


def test_s2_fixture_in_case_file() -> None:
    """S2：用例文件里声明夹具（同步 / 异步装饰器）即违规。"""
    assert _hits("import pytest\n\n@pytest.fixture\ndef probe():\n    return 1\n") == ["S2"]
    assert _hits("import pytest_asyncio\n\n@pytest_asyncio.fixture\nasync def probe():\n    return 1\n") == ["S2"]


def test_s4_and_s5_inheritance() -> None:
    """S4：未接入继承链；S5：服务用例直连能力层（基座用例直连不算）。"""
    assert _hits("class TestA:\n    pass\n") == ["S4"]
    assert _hits("class TestA(UnitCase):\n    pass\n") == []
    assert _hits("class TestA(PlatformCase):\n    pass\n") == []
    assert _hits("class _Mid(UnitCase):\n    pass\n\n\nclass TestA(_Mid):\n    pass\n") == []
    assert _hits("class TestA(UnitCase):\n    pass\n", rel="backend/services/platform/tests/test_a.py") == ["S5"]
    assert _hits("class TestA(PlatformCase):\n    pass\n", rel="backend/services/platform/tests/test_a.py") == []


def test_s3_lifecycle_must_live_in_case_module() -> None:
    """S3：生命周期钩子出现在落点之外即违规；落点文件放行。"""
    text = (
        "class Case:\n    async def asyncSetUp(self):\n        pass\n    async def asyncTearDown(self):\n        pass\n"
    )
    hits = test_structure.scan_global_file("backend/other.py", ast.parse(text), RULE)
    assert [hit.code for hit in hits] == ["S3", "S3"]
    assert test_structure.scan_global_file(RULE.case_module, ast.parse(text), RULE) == []


def test_s6_driver_must_live_in_driver_file() -> None:
    """S6：驱动夹具出现在落点之外即违规；落点文件放行。"""
    text = "def case_lifecycle():\n    pass\n"
    hits = test_structure.scan_global_file("backend/other.py", ast.parse(text), RULE)
    assert [hit.code for hit in hits] == ["S6"]
    assert test_structure.scan_global_file(RULE.driver_file, ast.parse(text), RULE) == []


def test_scan_file_applies_test_rules_only_to_test_files() -> None:
    """`scan_file`：只用例文件判 S1/S2/S4/S5；conftest 与非用例文件不判；语法错误返回空。"""
    text = "def test_a():\n    pass\n"
    assert [hit.code for hit in test_structure.scan_file("backend/tests/test_a.py", text, RULE, KNOWN)] == ["S1"]
    assert test_structure.scan_file("backend/tests/conftest.py", text, RULE, KNOWN) == []
    assert test_structure.scan_file("backend/support.py", text, RULE, KNOWN) == []
    assert test_structure.scan_file("backend/tests/test_broken.py", "def (:\n", RULE, KNOWN) == []


def test_scan_file_flags_conftest_fixtures() -> None:
    """`conftest.py` 走专用判定：声明夹具即 S2；只放钩子则放行。"""
    with_fixture = "import pytest\n\n\n@pytest.fixture\ndef probe():\n    return 1\n"
    assert [hit.code for hit in test_structure.scan_file("backend/tests/conftest.py", with_fixture, RULE, KNOWN)] == [
        "S2"
    ]

    hooks_only = "def pytest_configure(config):\n    pass\n"
    assert test_structure.scan_file("backend/tests/conftest.py", hooks_only, RULE, KNOWN) == []


def test_known_bases_reads_middle_layer(tmp_path: Path) -> None:
    """允许的根类名 = 能力层 + 服务中间层文件里的类；文件缺失 / 不可解析时只留能力层。"""
    assert test_structure._known_bases(tmp_path, RULE) == frozenset(rule_name for rule_name in RULE.case_bases)

    middle = tmp_path / "backend" / "middle.py"
    middle.parent.mkdir(parents=True)
    middle.write_text("class PlatformCase(UnitCase):\n    pass\n", encoding="utf-8")
    assert "PlatformCase" in test_structure._known_bases(tmp_path, RULE)

    middle.write_text("class (:\n", encoding="utf-8")
    assert test_structure._known_bases(tmp_path, RULE) == frozenset(rule_name for rule_name in RULE.case_bases)


def test_known_bases_reads_multiple_middle_layers(tmp_path: Path) -> None:
    """中间层支持多文件：两处定义的类都算允许的根（第 78 批 bms 分兩簇落文件）。"""
    (tmp_path / "backend").mkdir(parents=True)
    first = tmp_path / "backend" / "cases.py"
    second = tmp_path / "backend" / "service_cases.py"
    first.write_text("class PlatformCase(UnitCase):\n    pass\n", encoding="utf-8")
    second.write_text("class FileCase(ApiCase):\n    pass\n", encoding="utf-8")
    rule = StructureRules(
        scan_targets=("backend",),
        case_module="backend/case.py",
        driver_file="backend/plugin.py",
        middle_layer=("backend/cases.py", "backend/service_cases.py"),
        service_roots=("backend/services",),
    )

    names = test_structure._known_bases(tmp_path, rule)

    assert {"PlatformCase", "FileCase"} <= names


def test_iter_files_full_and_incremental(tmp_path: Path) -> None:
    """文件枚举：全量跳过缓存与点目录；增量按清单只留存在的 `.py`。"""
    (tmp_path / "backend" / "pkg").mkdir(parents=True)
    (tmp_path / "backend" / "pkg" / "a.py").write_text("", encoding="utf-8")
    (tmp_path / "backend" / "__pycache__").mkdir()
    (tmp_path / "backend" / "__pycache__" / "b.py").write_text("", encoding="utf-8")
    (tmp_path / "backend" / ".hidden").mkdir()
    (tmp_path / "backend" / ".hidden" / "c.py").write_text("", encoding="utf-8")
    rule = StructureRules(
        scan_targets=("backend", "missing_dir"), case_module="backend/case.py", driver_file="backend/plugin.py"
    )

    assert test_structure._iter_files(tmp_path, rule, "") == ["backend/pkg/a.py"]

    listing = tmp_path / "changed.txt"
    listing.write_text("backend/pkg/a.py\nbackend/ghost.py\nbackend/pkg/a.md\n", encoding="utf-8")
    assert test_structure._iter_files(tmp_path, rule, str(listing)) == ["backend/pkg/a.py"]


def test_self_test_passes() -> None:
    """内建判定向量全绿（自检本身即回归网）。"""
    assert test_structure.self_test(RULE) == 0


def _config(root: Path, rule: StructureRules | None) -> Any:
    """造一个最小 `Config` 替身（只用到 root 与规则段）。"""
    return SimpleNamespace(root=root, test_structure_rules=rule)


def test_run_reports_missing_rules(tmp_path: Path) -> None:
    """规则未登记：退出码 2（不是「零违规通过」）。"""
    assert test_structure.run(_config(tmp_path, None)) == 2


def test_run_self_test_entry(tmp_path: Path) -> None:
    """自检入口：透传自检结论。"""
    assert test_structure.run(_config(tmp_path, RULE), as_self_test=True) == 0


def test_run_passes_on_clean_tree(tmp_path: Path) -> None:
    """全量：无违规即 0，并报扫描文件数。"""
    tests = tmp_path / "backend" / "tests"
    tests.mkdir(parents=True)
    (tests / "test_ok.py").write_text("class TestA(UnitCase):\n    pass\n", encoding="utf-8")

    assert test_structure.run(_config(tmp_path, RULE)) == 0


def test_run_fails_and_lists_violations(tmp_path: Path) -> None:
    """全量：违规即 1，并逐条列出文件与行号。"""
    tests = tmp_path / "backend" / "tests"
    tests.mkdir(parents=True)
    (tests / "test_bad.py").write_text("def test_a():\n    pass\n", encoding="utf-8")

    assert test_structure.run(_config(tmp_path, RULE)) == 1


def test_run_incremental_skips_global_rules(tmp_path: Path) -> None:
    """增量：只判文件局部规则（S3/S6 是全局判据，留给全量档）。"""
    (tmp_path / "backend").mkdir()
    case = tmp_path / "backend" / "other.py"
    case.write_text("def case_lifecycle():\n    pass\n", encoding="utf-8")
    listing = tmp_path / "changed.txt"
    listing.write_text("backend/other.py\n", encoding="utf-8")

    assert test_structure.run(_config(tmp_path, RULE), files_from=str(listing)) == 0
    assert test_structure.run(_config(tmp_path, RULE)) == 1
