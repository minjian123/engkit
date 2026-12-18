"""测试运行模型边界护栏用例：只补 `self_test` 够不到的分支。

判定向量由 `test_system.self_test()` 唯一覆盖，本文件覆盖：文件枚举与增量清单、AST 边界分支、
规则缺失退 2、输出与退出码、配置解析与非法键。

Kiwi 用例号 2557（15_07 测试运行模型边界静态护栏）。
"""

from __future__ import annotations

import ast
import io
import sys
import textwrap
from dataclasses import replace
from pathlib import Path

import pytest
from base_fixtures import config, write

from engkit.base import test_system
from engkit.config import ConfigError, parse

pytestmark = pytest.mark.kiwi_id(2557)

BAD_TEST = "def test_a():\n    assembled_system()\n"
GOOD_TEST = "def test_ok():\n    return 1\n"


def test_dotted_variants() -> None:
    """点分文本：名字 / 属性 / 调用 / 空基址 / 常量。"""
    exprs = {
        "x": "x",
        "a.b": "a.b",
        "f()": "f()",
        "(1).real": "real",
        "1": "",
        "(lambda: 1)()": "",
    }
    for source, expected in exprs.items():
        node = ast.parse(source).body[0].value  # type: ignore[attr-defined]
        assert test_system._dotted(node) == expected


def test_scan_helpers_and_path_predicates(tmp_path: Path) -> None:
    """路径分类与剪枝判定分支。"""
    rule = config(tmp_path).test_system_rules
    assert rule is not None
    assert test_system._is_test_file("backend/svc/tests/test_a.py", rule)
    assert test_system._is_test_file("src/tests/helper.py", rule)
    assert not test_system._is_test_file("backend/tests_support/tenant_source.py", rule)
    assert test_system._is_system_module("support", rule)
    assert test_system._is_system_module("support/a.py", rule)
    assert not test_system._is_system_module("supportx/a.py", rule)
    assert test_system._is_excluded("src/__pycache__/a.py", rule)
    assert not test_system._is_excluded("src/a.py", rule)
    assert test_system._is_test_only_skipped("svc/a.py", rule)
    assert test_system._is_test_only_skipped("svc", rule)
    assert not test_system._is_test_only_skipped("svc/tests/test_a.py", rule)
    assert not test_system._is_test_only_skipped("src/a.py", rule)
    assert test_system._in_scan_targets("src/a.py", rule)
    assert test_system._in_scan_targets("svc", rule)
    assert not test_system._in_scan_targets("other/a.py", rule)


def test_iter_files_full_and_incremental(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """全量枚举：目录 / 单文件目标 / 剪枝 / 测试目录过滤；增量清单支持 Windows 路径与去重。"""
    write(
        tmp_path,
        {
            "src/tests/test_bad.py": BAD_TEST,
            "src/tests/test_ok.py": GOOD_TEST,
            "src/tests/__pycache__/test_skip.py": BAD_TEST,
            "src/tests/__pycache__/direct.py": GOOD_TEST,
            "svc/a.py": BAD_TEST,
            "svc/tests/test_ok.py": GOOD_TEST,
            "support/a.py": GOOD_TEST,
            "standalone.py": GOOD_TEST,
            "root.py": GOOD_TEST,
        },
    )
    raw = textwrap.dedent(
        """
        [docs]
        root = "docs"

        [rules.test_system]
        scan_targets = ["src", "svc", "support", "root.py", "src/tests/__pycache__/direct.py", "missing_dir"]
        skip_non_test_under = ["svc"]
        system_roots = ["support"]
        banned_symbols = ["assembled_system"]
        """
    )
    cfg = parse(__import__("tomllib").loads(raw), tmp_path / "engkit.toml")
    rule = cfg.test_system_rules
    assert rule is not None
    assert test_system._iter_files(tmp_path, rule, "") == [
        "src/tests/test_bad.py",
        "src/tests/test_ok.py",
        "svc/tests/test_ok.py",
        "support/a.py",
        "root.py",
    ]

    assert test_system.run(cfg) == 1
    out = capsys.readouterr().out
    assert "不通过：1 项" in out
    assert "test_bad.py" in out

    changed = tmp_path / "changed.txt"
    changed.write_text(
        "src\\tests\\test_ok.py\nmissing.py\nsvc/a.py\nsrc/tests/__pycache__/test_skip.py\nroot.py\nroot.py\nnote.txt\n",
        encoding="utf-8",
    )
    assert test_system._iter_files(tmp_path, rule, str(changed)) == ["src/tests/test_ok.py", "root.py"]
    assert test_system.run(cfg, files_from=str(changed)) == 0
    assert "通过：" in capsys.readouterr().out

    monkeypatch.setattr(sys, "stdin", io.StringIO("src/tests/test_bad.py\n"))
    assert test_system._iter_files(tmp_path, rule, "-") == ["src/tests/test_bad.py"]


def test_run_clean_self_test_and_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """全量通过输出计数；自检通过与失败出口；未登记规则退 2。"""
    write(tmp_path, {"src/tests/test_ok.py": GOOD_TEST})
    cfg = config(tmp_path)
    assert test_system.run(cfg) == 0
    assert "无旧装配" in capsys.readouterr().out
    assert test_system.run(cfg, as_self_test=True) == 0
    assert "通过" in capsys.readouterr().out

    original = test_system.scan_hits
    try:
        test_system.scan_hits = lambda rel_path, text, rule: []  # type: ignore[assignment]
        assert test_system.self_test(cfg.test_system_rules) == 1  # type: ignore[arg-type]
    finally:
        test_system.scan_hits = original
    assert "不通过" in capsys.readouterr().out

    raw = {"docs": {"root": "docs"}}
    empty = parse(raw, tmp_path / "engkit.toml")
    assert test_system.run(empty) == 2
    assert "test_system" in capsys.readouterr().out


def test_scan_branches(tmp_path: Path) -> None:
    """AST 分支：旧导入 / 环境访问 / 顶层与嵌套函数 / 非测试非系统文件 / 无符号早退。"""
    cfg = config(tmp_path)
    rule = cfg.test_system_rules
    assert rule is not None
    test_file = "backend/svc/tests/test_x.py"
    system_file = "support/a.py"
    plain_file = "backend/plain.py"

    assert test_system.scan_text(test_file, GOOD_TEST, rule) == []
    assert test_system.scan_hits(test_file, "assembled_system(\n", rule) == []

    note = 'NOTE = "assembled_system"\n'
    extra_import = note + "import tests_support.app_state.extra\n"
    assert [h.code for h in test_system.scan_hits(test_file, extra_import, rule)] == ["S1"]
    assert test_system.scan_hits(test_file, note + "from . import x\n", rule) == []
    from_import = note + "from tests_support import app_state\n"
    assert [h.code for h in test_system.scan_hits(test_file, from_import, rule)] == ["S1"]
    assert test_system.scan_hits(test_file, note + "import os\nos.getenv(name)\n", rule) == []
    assert test_system.scan_hits(test_file, note + "import os\nos.environ[key]\n", rule) == []
    assert [
        h.code for h in test_system.scan_hits(test_file, note + 'import os\nos.environ["BMS_TEST_ASSEMBLED"]\n', rule)
    ] == ["S1"]
    assert [
        h.code for h in test_system.scan_hits(test_file, note + 'import os\nos.getenv("BMS_TEST_ASSEMBLED")\n', rule)
    ] == ["S1"]
    assert test_system.scan_hits(test_file, note + "import os\nos.environ[123]\n", rule) == []
    assert test_system.scan_hits(test_file, note + "import os\nos.getenv(123)\n", rule) == []
    assert test_system.scan_hits(test_file, note + 'data = {}\ndata["k"] = 1\n', rule) == []

    nested = (
        "class _C:\n"
        "    async def test_a(self):\n"
        "        await self.http.get('/x')\n"
        "        async def _helper():\n"
        "            FakeTenantSource()\n"
    )
    assert [h.code for h in test_system.scan_hits(test_file, nested, rule)] == ["S2"]

    # 非测试、非系统模块：替身不判；旧装配符号仍硬禁
    assert test_system.scan_hits(plain_file, "FakeTenantSource()\n", rule) == []
    assert [h.code for h in test_system.scan_hits(plain_file, "assembled_system()\n", rule)] == ["S1"]
    # 系统模块内替身被拦
    assert [h.code for h in test_system.scan_hits(system_file, "FakeTenantSource()\n", rule)] == ["S2"]
    # 允许模块内替身放行、旧装配符号仍硬禁
    allow_file = rule.allow_files[0]
    assert test_system.scan_hits(allow_file, "FakeTenantSource()\n", rule) == []
    assert [h.code for h in test_system.scan_hits(allow_file, "assembled_system()\n", rule)] == ["S1"]

    # 空符号短路的 and 分支
    empty_rule = replace(rule, banned_symbols=("",), banned_imports=(), banned_env_names=(), substitution_symbols=())
    assert test_system.scan_hits(test_file, "x = 1\n", empty_rule) == []

    # HTTP 特征为空时视为非系统档方法
    no_http = replace(rule, http_call_tokens=())
    no_http_text = "async def test_a(self):\n    self.http.get('/x')\n    FakeTenantSource()\n"
    assert test_system.scan_hits(test_file, no_http_text, no_http) == []


def test_parse_rules_and_invalid_key(tmp_path: Path) -> None:
    """规则解析：完整配置字段与非法键报错。"""
    cfg = config(tmp_path)
    rule = cfg.test_system_rules
    assert rule is not None
    assert rule.scan_targets == ("src", "svc")
    assert rule.skip_non_test_under == ("svc",)
    assert rule.system_roots == ("support",)
    assert rule.test_markers == ("/tests/",)
    assert rule.banned_symbols == ("assembled_system",)
    assert rule.banned_imports == ("tests_support.app_state",)
    assert rule.banned_env_names == ("BMS_TEST_ASSEMBLED",)
    assert rule.env_access_tokens == ("environ", "getenv", "setenv", "delenv")
    assert rule.substitution_symbols == ("FakeTenantSource",)
    assert rule.allow_files == ("support/component_app.py",)
    assert rule.http_call_tokens == ("self.http", "service_http")
    assert rule.exclude_parts == ("__pycache__", ".venv")

    raw = {"docs": {"root": "docs"}, "rules": {"test_system": {"scan_targets": ["src"], "bad": 1}}}
    with pytest.raises(ConfigError, match=r"rules\.test_system"):
        parse(raw, tmp_path / "engkit.toml")
