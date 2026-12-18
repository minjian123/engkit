"""测试运行模型边界静态护栏（`engkit base test-system`）。

口径（15_07，2026-12-18 业主确认）：

- **S1 旧装配 / 旧夹具 / 旧排障开关残留**：旧进程内装配模型已在一次性切换中删除，全仓代码
  不得再出现旧装配符号、旧辅助模块导入或旧排障开关环境变量；**零豁免**。
- **S2 系统档替身与本地全局复位**：系统档服务进程（真实 HTTP、共享库、共享真实 Redis）不得用
  测试替身顶替产品内部 provider，也不得在 worker 内逐例清空全局缓存 / 注册表 / 拓扑。判据是
  **方法级**——方法体内发真实 HTTP（命中 `http_call_tokens`，如 `self.http` / `service_http`）
  时引用替身 / 复位符号即命中；局部单元 / 局部组件直调方法（不依靠 `self.http`）天然放行；
  系统档宿主 / 基座模块（`system_roots`）内除替身定义模块（`allow_files`）外一律禁止；测试
  模块顶层（函数外）引用同样命中。旧符号即使在 `allow_files` 内仍按 S1 拦截。

判定用 AST（不看注释与字符串字面量），环境变量名只在环境访问调用 / 下标处判定；扫描支持
`--files-from` 增量清单（与全量判据等价），不设存量基线（目标为零违规）。
"""

from __future__ import annotations

import ast
import sys
from dataclasses import replace
from pathlib import Path
from typing import NamedTuple

from ..config import Config, TestSystemRules
from ..console import out
from .rules import RulesError, read_text, require
from .scan_scope import STDIN_LIST

MIN_KEYS = ("scan_targets",)
"""未登记时报错给出的最小键指引。"""

S1 = "S1"
S2 = "S2"
"""规则码：S1 旧装配 / 旧夹具 / 旧排障开关残留；S2 系统档替身 / 本地全局复位。"""


class Hit(NamedTuple):
    """一处命中。

    Attributes:
        file: 相对仓库根的 POSIX 路径。
        code: 规则码（S1 / S2）。
        lineno: 行号（仅用于报告）。
        message: 问题描述。
    """

    file: str
    code: str
    lineno: int
    message: str


def _dotted(node: ast.AST) -> str:
    """拼属性 / 调用链文本（`self.http.get` / `service_http` / `os.environ`）。

    Args:
        node: AST 节点。

    Returns:
        str: 点分文本；无法识别的节点返回空串。
    """
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    if isinstance(node, ast.Call):
        base = _dotted(node.func)
        return f"{base}()" if base else ""
    return ""


def _is_test_file(rel_path: str, rule: TestSystemRules) -> bool:
    """相对路径是否属测试文件（路径含测试目录标记）。

    Args:
        rel_path: 相对仓库根的 POSIX 路径。
        rule: 规则段。

    Returns:
        bool: 测试文件返回 True。
    """
    padded = f"/{rel_path.lstrip('/')}"
    return any(marker in padded for marker in rule.test_markers)


def _is_system_module(rel_path: str, rule: TestSystemRules) -> bool:
    """相对路径是否属系统档宿主 / 基座模块。

    Args:
        rel_path: 相对仓库根的 POSIX 路径。
        rule: 规则段。

    Returns:
        bool: 系统档模块返回 True。
    """
    for root in rule.system_roots:
        normalized = root.strip("/")
        if rel_path == normalized or rel_path.startswith(f"{normalized}/"):
            return True
    return False


def _is_excluded(rel_path: str, rule: TestSystemRules) -> bool:
    """路径是否命中剪枝目录。

    Args:
        rel_path: 相对仓库根的 POSIX 路径。
        rule: 规则段。

    Returns:
        bool: 命中剪枝返回 True。
    """
    return bool(set(Path(rel_path).parts) & set(rule.exclude_parts))


def _is_test_only_skipped(rel_path: str, rule: TestSystemRules) -> bool:
    """是否命中「只扫测试文件」的目录且当前不是测试文件。

    Args:
        rel_path: 相对仓库根的 POSIX 路径。
        rule: 规则段。

    Returns:
        bool: 跳过返回 True。
    """
    if _is_test_file(rel_path, rule):
        return False
    for root in rule.skip_non_test_under:
        normalized = root.strip("/")
        if rel_path == normalized or rel_path.startswith(f"{normalized}/"):
            return True
    return False


def _in_scan_targets(rel_path: str, rule: TestSystemRules) -> bool:
    """路径是否落在扫描目标内。

    Args:
        rel_path: 相对仓库根的 POSIX 路径。
        rule: 规则段。

    Returns:
        bool: 命中扫描目标返回 True。
    """
    for target in rule.scan_targets:
        normalized = target.strip("/")
        if rel_path == normalized or rel_path.startswith(f"{normalized}/"):
            return True
    return False


def _iter_files(root: Path, rule: TestSystemRules, files_from: str) -> list[str]:
    """枚举待扫描文件（相对仓库根的 POSIX 路径）。

    Args:
        root: 仓库根。
        rule: 规则段。
        files_from: 变更清单文件（空串表示全量；`-` 表示标准输入）。

    Returns:
        list[str]: 相对路径清单。
    """
    if files_from:
        source = sys.stdin.read() if files_from == STDIN_LIST else read_text(Path(files_from))
        result: list[str] = []
        for raw in source.splitlines():
            path = raw.strip().replace("\\", "/")
            if not path or not path.endswith(".py"):
                continue
            if path in result or _is_excluded(path, rule) or _is_test_only_skipped(path, rule):
                continue
            if not _in_scan_targets(path, rule) or not (root / path).is_file():
                continue
            result.append(path)
        return result
    files: list[str] = []
    for target in rule.scan_targets:
        base = root / target
        if base.is_file():
            rel = base.relative_to(root).as_posix()
            if rel.endswith(".py") and not _is_excluded(rel, rule):
                files.append(rel)
            continue
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            rel = path.relative_to(root).as_posix()
            if _is_excluded(rel, rule) or _is_test_only_skipped(rel, rule):
                continue
            files.append(rel)
    return files


def _has_http_call(node: ast.AST, tokens: tuple[str, ...]) -> bool:
    """函数子树内是否发真实 HTTP 请求。

    Args:
        node: 函数节点。
        tokens: HTTP 调用特征清单。

    Returns:
        bool: 命中任一特征返回 True。
    """
    if not tokens:
        return False
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            dotted = _dotted(child.func)
            if any(token in dotted for token in tokens):
                return True
    return False


class _Scanner(ast.NodeVisitor):
    """单文件扫描器（AST）。"""

    def __init__(self, rel_path: str, rule: TestSystemRules) -> None:
        """初始化。

        Args:
            rel_path: 相对仓库根的 POSIX 路径。
            rule: 规则段。
        """
        self.rel_path = rel_path
        self.rule = rule
        self.hits: list[Hit] = []
        self._test_file = _is_test_file(rel_path, rule)
        self._system_file = _is_system_module(rel_path, rule)
        self._allowed = rel_path in rule.allow_files
        self._http_stack: list[bool] = []

    def _report(self, lineno: int, code: str, message: str) -> None:
        """记录命中。

        Args:
            lineno: 行号。
            code: 规则码。
            message: 描述。
        """
        self.hits.append(Hit(self.rel_path, code, lineno, message))

    def _check_identifier(self, name: str, lineno: int) -> None:
        """检查标识符 / 属性名。

        Args:
            name: 标识符或属性名。
            lineno: 行号。
        """
        if name in self.rule.banned_symbols:
            self._report(
                lineno,
                S1,
                f"S1 旧测试装配模型残留：`{name}`（旧进程内装配 / 旧夹具 / 旧开关已删除，"
                "系统档只经运行清单访问真实 HTTP 服务）",
            )
            return
        if name in self.rule.substitution_symbols:
            reason = self._substitution_violation()
            if reason:
                self._report(
                    lineno,
                    S2,
                    f"S2 系统档替身 / 本地全局复位：`{name}`（{reason}；"
                    "系统档只能用外部对端替身，局部替身仅限局部单元 / 组件直调用例）",
                )

    def _substitution_violation(self) -> str:
        """当前上下文是否禁止替身 / 复位符号。

        Returns:
            str: 违反原因；允许时返回空串。
        """
        if self._allowed:
            return ""
        if self._system_file:
            return "系统档宿主 / 基座模块"
        if self._test_file:
            if not self._http_stack:
                return "测试模块顶层"
            if self._http_stack[-1]:
                return "系统档 HTTP 方法"
        return ""

    def _check_env_name(self, value: object, lineno: int) -> None:
        """检查环境变量名是否属旧排障开关。

        Args:
            value: 常量取值。
            lineno: 行号。
        """
        if isinstance(value, str) and value in self.rule.banned_env_names:
            self._report(
                lineno,
                S1,
                f"S1 旧排障开关残留：环境变量 `{value}`（测试运行模型已统一，不得再经开关关闭 provider / 启用旧装配）",
            )

    def _check_import(self, path: str, lineno: int) -> bool:
        """检查导入路径是否属旧辅助模块。

        Args:
            path: 导入的点分路径。
            lineno: 行号。

        Returns:
            bool: 命中旧辅助模块返回 True。
        """
        for banned in self.rule.banned_imports:
            if path == banned or path.startswith(f"{banned}."):
                self._report(
                    lineno,
                    S1,
                    f"S1 旧测试装配模型残留：导入 `{path}`（旧辅助模块已删除，禁止回流）",
                )
                return True
        return False

    def visit_Import(self, node: ast.Import) -> None:
        """检查 `import x`。

        Args:
            node: 导入节点。
        """
        for alias in node.names:
            self._check_import(alias.name, node.lineno)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        """检查 `from x import y`。

        Args:
            node: 导入节点。
        """
        module = node.module or ""
        module_hit = self._check_import(module, node.lineno) if module else False
        if module_hit:
            return
        for alias in node.names:
            combined = f"{module}.{alias.name}" if module else alias.name
            self._check_import(combined, node.lineno)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        """遍历类体（不改变方法级 HTTP 上下文）。

        Args:
            node: 类节点。
        """
        self.generic_visit(node)

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        """遍历函数体并维护方法级 HTTP 上下文。

        Args:
            node: 函数节点。
        """
        local_http = _has_http_call(node, self.rule.http_call_tokens)
        parent = self._http_stack[-1] if self._http_stack else False
        self._http_stack.append(parent or local_http)
        self.generic_visit(node)
        self._http_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        """遍历同步函数。

        Args:
            node: 函数节点。
        """
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        """遍历异步函数。

        Args:
            node: 函数节点。
        """
        self._visit_function(node)

    def visit_Name(self, node: ast.Name) -> None:
        """检查名字引用 / 赋值目标。

        Args:
            node: 名字节点。
        """
        self._check_identifier(node.id, node.lineno)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        """检查属性名并继续遍历属性链。

        Args:
            node: 属性节点。
        """
        self._check_identifier(node.attr, node.lineno)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        """检查环境访问调用中的旧开关名。

        Args:
            node: 调用节点。
        """
        dotted = _dotted(node.func)
        if any(token in dotted for token in self.rule.env_access_tokens):
            for arg in node.args:
                if isinstance(arg, ast.Constant):
                    self._check_env_name(arg.value, node.lineno)
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        """检查环境下标访问中的旧开关名。

        Args:
            node: 下标节点。
        """
        dotted = _dotted(node.value)
        if any(token in dotted for token in self.rule.env_access_tokens) and isinstance(node.slice, ast.Constant):
            self._check_env_name(node.slice.value, node.lineno)
        self.generic_visit(node)


def scan_hits(rel_path: str, text: str, rule: TestSystemRules) -> list[Hit]:
    """扫描单个文件文本（结构化命中）。

    Args:
        rel_path: 相对仓库根的 POSIX 路径。
        text: 文件全文。
        rule: 规则段。

    Returns:
        list[Hit]: 命中清单。
    """
    needles: list[str] = []
    needles.extend(rule.banned_symbols)
    needles.extend(rule.banned_env_names)
    needles.extend(rule.substitution_symbols)
    needles.extend(imp.rsplit(".", 1)[-1] for imp in rule.banned_imports)
    if not any(needle and needle in text for needle in needles):
        return []
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    scanner = _Scanner(rel_path, rule)
    scanner.visit(tree)
    return scanner.hits


def scan_text(rel_path: str, text: str, rule: TestSystemRules) -> list[str]:
    """扫描单个文件文本（人读格式）。

    Args:
        rel_path: 相对仓库根的 POSIX 路径。
        text: 文件全文。
        rule: 规则段。

    Returns:
        list[str]: 问题清单（`路径:行号: 描述`）。
    """
    return [f"{hit.file}:{hit.lineno}: {hit.message}" for hit in scan_hits(rel_path, text, rule)]


def _probe_rule(rule: TestSystemRules) -> TestSystemRules:
    """构造自检用规则副本（固定探针符号，独立于各仓实际清单）。

    Args:
        rule: 原规则段。

    Returns:
        TestSystemRules: 探针规则。
    """
    return replace(
        rule,
        skip_non_test_under=(),
        system_roots=("backend/tests_support",),
        test_markers=("/tests/",),
        banned_symbols=("assembled_system",),
        banned_imports=("tests_support.app_state", "bms_core.testing.fixtures"),
        banned_env_names=("BMS_TEST_ASSEMBLED",),
        env_access_tokens=("environ", "getenv", "setenv", "delenv"),
        substitution_symbols=("FakeTenantSource", "install_fake_redis_client", "reset_permission_cache_store"),
        allow_files=("backend/tests_support/component_app.py",),
        http_call_tokens=("self.http", "service_http"),
    )


def self_test(rule: TestSystemRules) -> int:
    """内置判定向量自检。

    Args:
        rule: 规则段。

    Returns:
        int: 退出码（0 通过 / 1 失败）。
    """
    probe = _probe_rule(rule)
    test_file = "backend/services/demo/tests/test_demo.py"
    system_file = "backend/tests_support/case_providers.py"
    allow_file = "backend/tests_support/component_app.py"
    vectors: list[tuple[str, str, str, list[str]]] = [
        ("旧装配符号（调用）被拦", test_file, "def test_a():\n    assembled_system()\n", [S1]),
        ("旧装配符号（属性）被拦", test_file, "def test_a(self):\n    self.system.assembled_system = 1\n", [S1]),
        (
            "旧辅助模块导入（from import）被拦",
            test_file,
            "from tests_support import app_state\n",
            [S1],
        ),
        (
            "旧辅助模块导入（from 模块 import）被拦",
            test_file,
            "from bms_core.testing.fixtures import ensure_shared_db\n",
            [S1],
        ),
        (
            "旧开关环境变量（下标）被拦",
            test_file,
            'import os\n\ndef test_a():\n    os.environ["BMS_TEST_ASSEMBLED"] = "1"\n',
            [S1],
        ),
        (
            "旧开关环境变量（setenv 调用）被拦",
            test_file,
            'def test_a(monkeypatch):\n    monkeypatch.setenv("BMS_TEST_ASSEMBLED", "1")\n',
            [S1],
        ),
        ("纯字符串提到旧开关名不误判", test_file, 'NOTE = "BMS_TEST_ASSEMBLED"\n', []),
        ("其它环境变量不误判", test_file, 'import os\n\nX = os.environ["BMS_TEST_RUN_ID"]\n', []),
        (
            "系统档 HTTP 方法用替身被拦",
            test_file,
            "async def test_a(self):\n    await self.http.get('/x')\n    FakeTenantSource()\n",
            [S2],
        ),
        (
            "系统档 service_http 方法用替身被拦",
            test_file,
            "async def test_a(self):\n    async with service_http('txn') as c:\n        pass\n    FakeTenantSource()\n",
            [S2],
        ),
        (
            "局部组件方法用替身放行",
            test_file,
            "async def test_a(self):\n    return FakeTenantSource()\n",
            [],
        ),
        (
            "本地全局复位在系统档 HTTP 方法内被拦",
            test_file,
            "async def test_a(self):\n    self.http.post('/x')\n    reset_permission_cache_store()\n",
            [S2],
        ),
        (
            "本地全局复位在局部单元方法内放行",
            test_file,
            "def test_a():\n    reset_permission_cache_store()\n",
            [],
        ),
        ("测试模块顶层用替身被拦", test_file, "FAKE = FakeTenantSource()\n", [S2]),
        (
            "系统档宿主 / 基座模块用替身被拦",
            system_file,
            "def build():\n    install_fake_redis_client()\n",
            [S2],
        ),
        (
            "替身定义模块放行",
            allow_file,
            "def build():\n    return FakeTenantSource()\n",
            [],
        ),
        (
            "替身定义模块内旧装配符号仍硬禁",
            allow_file,
            "def build():\n    assembled_system()\n",
            [S1],
        ),
        ("语法错误不崩", test_file, "def (:\n", []),
    ]
    bad = 0
    for title, rel_path, text, expect in vectors:
        found = [hit.code for hit in scan_hits(rel_path, text, probe)]
        flag = "OK" if found == expect else "FAIL"
        bad += flag == "FAIL"
        out(f"  [{flag}] {title}：期望 {expect or '无命中'}，实得 {found or '无命中'}")
    out(f"\n[check_test_system self-test] {'通过' if not bad else '不通过'}：断言用例 {len(vectors)} 个")
    return 1 if bad else 0


def run(cfg: Config, *, as_self_test: bool = False, files_from: str = "") -> int:
    """执行测试运行模型边界静态护栏。

    Args:
        cfg: 仓配置。
        as_self_test: 是否只跑内置自检。
        files_from: 变更清单文件（空串表示全量）。

    Returns:
        int: 退出码（0 通过 / 1 有问题 / 2 规则缺失）。
    """
    try:
        rule = require(cfg.test_system_rules, "test_system", MIN_KEYS)
    except RulesError as exc:
        out(f"[check_test_system] {exc}")
        return 2
    if as_self_test:
        return self_test(rule)
    files = _iter_files(cfg.root, rule, files_from)
    hits = [hit for rel_path in files for hit in scan_hits(rel_path, read_text(cfg.root / rel_path), rule)]
    if hits:
        out(f"[check_test_system] 不通过：{len(hits)} 项（旧装配残留 / 系统档替身 / 本地全局复位）")
        for hit in hits:
            out(f"  - {hit.file}:{hit.lineno}: {hit.message}")
        return 1
    out(f"[check_test_system] 通过：{len(files)} 个文件无旧装配 / 系统档替身 / 本地全局复位引用")
    return 0
