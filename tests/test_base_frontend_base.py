"""前端基类体系校验（`engkit base frontend-base`）：解析 / 索引 / 五项校验 / 入口三态。

为什么单独成文件：`src/engkit/base/frontend_base.py` 是唯一「按 TS 源码面判继承链」的校验器，
此前零用例（base-gate 整模块 0%）；它把清单、实现契约、平台源码面三份输入拼成一条判定链，
任一处解析口径漂移都会让产品仓的基类体系静默放过。
"""

from __future__ import annotations

import tempfile
import textwrap
from collections.abc import Iterator
from pathlib import Path

import pytest

from engkit.base import frontend_base as fb
from engkit.config import Config
from tests.base_fixtures import config as make_config
from tests.base_fixtures import write

EXTRA = """
[rules.frontend_base]
manifest = "docs/前端基类清单.md"
chain_doc = "docs/前端基类实现契约.md"
source_dirs = ["frontend/src"]
base_source_dirs = ["vendor/base"]
root_bases_marker = "体系根清单"
"""

MANIFEST = """\
| 类名 | 层 | 父类 | 代码位置 | 职责 | 状态 |
| --- | --- | --- | --- | --- | --- |
| `ProbeTable` | 组件基类 | `BaseTable` | `frontend/src/ProbeTable.ts` | 演示 | 已交付 |
"""

CHAIN_DOC = """\
**体系根清单（允许直接继承）**：

- `BaseObject`
- `BaseComponent`

**本仓继承链**：

- `ProbeTable` → `BaseTable`
"""

PLATFORM_TS = """\
export class BaseObject {}
export class BaseComponent extends BaseObject {}
export class BaseDataState extends BaseComponent {}
export class BaseTable extends BaseDataState {}
"""

PRODUCT_TS = """\
export class ProbeTable extends BaseTable {}
"""

SKELETON: dict[str, str] = {
    "docs/前端基类清单.md": MANIFEST,
    "docs/前端基类实现契约.md": CHAIN_DOC,
    "vendor/base/core.ts": PLATFORM_TS,
    "frontend/src/ProbeTable.ts": PRODUCT_TS,
}


@pytest.fixture(name="tmp_path")
def tmp_repo_root() -> Iterator[Path]:
    """独立临时仓根：**不能落在 pytest 的 `.cache/` 下**（该目录名在校验器的排除清单里，
    否则源码面恒为空、全部用例退化成「清单类不存在」）。
    """
    with tempfile.TemporaryDirectory(prefix="engkit-fe-") as name:
        yield Path(name)


def build(
    tmp_path: Path,
    files: dict[str, str] | None = None,
    remove: tuple[str, ...] = (),
) -> Config:
    """造一个含前端基类规则的迷你仓。

    Args:
        tmp_path: 临时目录。
        files: 追加 / 覆盖的文件（相对路径 → 内容）。
        remove: 从骨架里删掉的文件（相对路径）。

    Returns:
        Config: 配置。
    """
    merged = dict(SKELETON)
    merged.update(files or {})
    for rel in remove:
        merged.pop(rel, None)
    write(tmp_path, merged)
    return make_config(tmp_path, EXTRA)


class TestParsers:
    """四个纯解析器（清单表格 / 契约链 / 体系根小节 / TS 类）。"""

    def test_strip_ticks_variants(self) -> None:
        """带反引号取内部标识；不带则原样去空白。"""
        assert fb.strip_ticks("`BaseTable`") == "BaseTable"
        assert fb.strip_ticks("  BaseTable  ") == "BaseTable"

    def test_parse_manifest_skips_noise(self) -> None:
        """非表格行、列数不足、表头、分隔行、空父类 / 空位置一律跳过。"""
        text = "\n".join(
            (
                "说明文字",
                "| 只有两列 | 层 |",
                "| 类名 | 层 | 父类 | 代码位置 |",
                "| --- | --- | --- | --- |",
                "| `Empty` | 层 |  | `a.ts` |",
                "| `NoLoc` | 层 | `BaseTable` |  |",
                "| `Ok` | 层 | `BaseTable` | `src/ok.ts` |",
            )
        )
        parsed = fb.parse_manifest(text)
        assert parsed == {"Ok": ("BaseTable", "src/ok.ts")}

    def test_parse_chain_items_two_arrows(self) -> None:
        """`→` 与 `->` 两种箭头都识别。"""
        assert fb.parse_chain_items("- `A` → `B`\n- `C` -> `D`") == [("A", "B"), ("C", "D")]

    def test_parse_root_bases_variants(self) -> None:
        """小节内取反引号项；小节前的强调 / 引用行跳过，遇后续小节即止。"""
        text = "\n".join(
            (
                "# 契约",
                "**体系根清单（允许直接继承）**：",
                "",
                "- `BaseObject`",
                "- 无标识项",
                "- `BaseComponent`",
                "- `BaseObject`",
                "正文行",
                "## 下一节",
            )
        )
        assert fb.parse_root_bases(text, "体系根清单") == ("BaseObject", "BaseComponent")
        assert fb.parse_root_bases(text, "不存在的小节") == ()
        # 小节一直排到文末（循环自然走完、没有 break）也要给出结果
        assert fb.parse_root_bases("体系根清单\n\n- `BaseObject`\n- `BaseComponent`", "体系根清单") == (
            "BaseObject",
            "BaseComponent",
        )

    def test_parse_root_bases_stops_at_heading(self) -> None:
        """小节尚未取到条目时遇标题不终止，取到条目后遇标题即终止。"""
        text = "\n".join(("## 体系根清单", "> 引用行", "- `BaseObject`", "## 其他", "- `Later`"))
        assert fb.parse_root_bases(text, "体系根清单") == ("BaseObject",)


class TestIndex:
    """源码面扫描与类索引。"""

    def test_iter_ts_files_filters(self, tmp_path: Path) -> None:
        """缺目录跳过、`.d.ts` 跳过、排除目录跳过、结果排序。"""
        write(
            tmp_path,
            {
                "frontend/src/a.ts": "export class A {}",
                "frontend/src/b.d.ts": "export class B {}",
                "frontend/src/node_modules/c.ts": "export class C {}",
            },
        )
        found = fb.iter_ts_files(tmp_path, ("frontend/src", "frontend/none"))
        assert [path.name for path in found] == ["a.ts"]

    def test_index_classes_relative_path(self, tmp_path: Path) -> None:
        """同文件多个类都入索引，路径为仓根相对 posix 形态。"""
        path = tmp_path / "frontend" / "src" / "m.ts"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("export class A extends B {}\nabstract class C<X> extends D<X> {}\n", encoding="utf-8")
        index = fb.index_classes(tmp_path, [path])
        assert index == {
            "A": [("B", "frontend/src/m.ts")],
            "C": [("D", "frontend/src/m.ts")],
        }

    def test_reaches_root_three_short_circuits(self) -> None:
        """命中体系根即真；成环即假；无父类条目即假。"""
        index = {
            "A": [("B", "a.ts")],
            "B": [("BaseObject", "b.ts")],
            "Loop1": [("Loop2", "l1.ts")],
            "Loop2": [("Loop1", "l2.ts")],
        }
        roots = frozenset({"BaseObject"})
        assert fb._reaches_root("A", index, roots, frozenset()) is True
        assert fb._reaches_root("BaseObject", index, roots, frozenset()) is True
        assert fb._reaches_root("Loop1", index, roots, frozenset()) is False
        assert fb._reaches_root("Orphan", index, roots, frozenset()) is False


class TestCollect:
    """五项校验的命中与默认通过。"""

    def test_clean_repo_passes(self, tmp_path: Path) -> None:
        """清单 / 链 / 未登记 / 体系根四项自洽即无问题。"""
        cfg = build(tmp_path)
        rule = cfg.frontend_base_rules
        assert rule is not None
        outcome, lines = fb.collect(cfg, rule)
        assert outcome.problems == []
        assert outcome.checked == 1
        assert lines[0].startswith("1. 清单 ↔ 源码对账")
        assert lines[4].endswith("存在")

    def test_full_report_covers_every_problem_kind(self, tmp_path: Path) -> None:
        """一次造齐：清单缺类 / 父类不符 / 位置不符 / 自造根系 / 链缺失 / 链不符 / 链未登记 / 未登记基类。"""
        cfg = build(
            tmp_path,
            {
                "docs/前端基类清单.md": "\n".join(
                    (
                        "| 类名 | 层 | 父类 | 代码位置 | 职责 | 状态 |",
                        "| --- | --- | --- | --- | --- | --- |",
                        "| `Ghost` | 层 | `BaseTable` | `frontend/src/ghost.ts` | x | y |",
                        "| `ProbeTable` | 层 | `BaseChart` | `frontend/src/ProbeTable.ts` | x | y |",
                        "| `Mismatch` | 层 | `BaseTable` | `frontend/src/ProbeTable.ts` | x | y |",
                        "| `SelfRoot` | 层 | `BaseObject` | `frontend/src/SelfRoot.ts` | x | y |",
                        "| `ProbeChain` | 层 | `BaseTable` | `frontend/src/ProbeChain.ts` | x | y |",
                    )
                ),
                "docs/前端基类实现契约.md": "\n".join(
                    (
                        "**体系根清单**：",
                        "",
                        "- `BaseObject`",
                        "- `BaseComponent`",
                        "",
                        "**本仓继承链**：",
                        "",
                        "- `ProbeTable` → `BaseChart`",
                        "- `ProbeChain` → `BaseOther`",
                        "- `Orphan` → `BaseTable`",
                    )
                ),
                "frontend/src/Mismatch.ts": "export class Mismatch extends BaseTable {}\n",
                "frontend/src/SelfRoot.ts": "export class SelfRoot extends BaseObject {}\n",
                "frontend/src/ProbeChain.ts": "export class ProbeChain extends OtherRoot {}\n",
                "frontend/src/Unregistered.ts": "export class Unregistered extends BaseTable {}\n",
                "frontend/src/Plain.ts": "export class Plain extends LocalThing {}\n",
            },
        )
        rule = cfg.frontend_base_rules
        assert rule is not None
        outcome, _ = fb.collect(cfg, rule)
        joined = "\n".join(outcome.problems)
        assert "Ghost 在源码面中不存在" in joined
        assert "ProbeTable 的父类应为 BaseChart" in joined
        assert "Mismatch 的代码位置应为 frontend/src/ProbeTable.ts" in joined
        assert "SelfRoot 直接继承总基类" in joined
        assert "ProbeChain 的父类链无法到达体系根" in joined
        assert "ProbeChain 的父类为 BaseOther，清单为 BaseTable" in joined
        assert "缺 SelfRoot 的继承链条目" in joined
        assert "Orphan 的链未登记到清单" in joined
        assert "Unregistered 继承平台基类 BaseTable，但清单未登记" in joined
        assert "Plain" not in joined

    def test_scope_filters_unregistered_scan(self, tmp_path: Path) -> None:
        """增量模式只判清单内文件的未登记基类，并追加一行说明。"""
        cfg = build(
            tmp_path,
            {"frontend/src/Unregistered.ts": "export class Unregistered extends BaseTable {}\n"},
        )
        rule = cfg.frontend_base_rules
        assert rule is not None
        outcome, lines = fb.collect(cfg, rule, scope={"frontend/src/ProbeTable.ts"})
        assert outcome.problems == []
        assert lines[-1].startswith("（增量模式")

    def test_missing_root_section_reports(self, tmp_path: Path) -> None:
        """实现契约缺体系根小节时判缺失，且第 5 行显示「缺失」。"""
        cfg = build(tmp_path, {"docs/前端基类实现契约.md": "- `ProbeTable` → `BaseTable`\n"})
        rule = cfg.frontend_base_rules
        assert rule is not None
        outcome, lines = fb.collect(cfg, rule)
        assert "缺「体系根清单」小节或小节为空" in "\n".join(outcome.problems)
        assert lines[4].endswith("缺失")


class TestEntry:
    """入口三态：自检 / 规则与登记源缺失 / 通过与否。"""

    def test_self_test_ok(self) -> None:
        """内置纯函数自检通过。"""
        assert fb.self_test() == 0
        assert fb.run(make_config(Path("."), EXTRA), as_self_test=True) == 0

    def test_self_test_reports_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """自检内部断言失败时返回 1 并打印失败标签（守住自检不是空转）。"""
        monkeypatch.setattr(fb, "parse_chain_items", lambda _text: [])
        assert fb.self_test() == 1

    def test_run_without_rules(self, tmp_path: Path) -> None:
        """未登记 `[rules.frontend_base]` 返 2。"""
        cfg = make_config(tmp_path, "")
        assert fb.run(cfg, as_self_test=False) == 2

    def test_run_missing_manifest_file(self, tmp_path: Path) -> None:
        """清单文件缺失返 2。"""
        cfg = build(tmp_path, remove=("docs/前端基类清单.md",))
        assert fb.run(cfg, as_self_test=False) == 2

    def test_run_missing_chain_doc_file(self, tmp_path: Path) -> None:
        """实现契约文件缺失返 2。"""
        cfg = build(tmp_path, remove=("docs/前端基类实现契约.md",))
        assert fb.run(cfg, as_self_test=False) == 2

    def test_run_passes_and_fails(self, tmp_path: Path) -> None:
        """自洽通过返 0；有问题返 1 并逐条打印。"""
        assert fb.run(build(tmp_path), as_self_test=False) == 0
        broken = build(
            tmp_path,
            {"frontend/src/Unregistered.ts": "export class Unregistered extends BaseTable {}\n"},
        )
        assert fb.run(broken, as_self_test=False) == 1

    def test_run_incremental(self, tmp_path: Path) -> None:
        """增量模式：清单可读则按清单裁剪，不可读返 2。"""
        cfg = build(
            tmp_path,
            {"frontend/src/Unregistered.ts": "export class Unregistered extends BaseTable {}\n"},
        )
        listing = tmp_path / "changed.txt"
        listing.write_text("frontend/src/ProbeTable.ts\n", encoding="utf-8")
        assert fb.run(cfg, as_self_test=False, files_from=str(listing)) == 0
        assert fb.run(cfg, as_self_test=False, files_from=str(tmp_path / "missing.txt")) == 2


def test_manifest_sample_matches_parser() -> None:
    """夹具清单与解析器口径一致（防止用例自身漂移）。"""
    assert fb.parse_manifest(textwrap.dedent(MANIFEST)) == {"ProbeTable": ("BaseTable", "frontend/src/ProbeTable.ts")}
