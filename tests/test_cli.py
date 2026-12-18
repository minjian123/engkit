"""命令行入口用例。"""

from __future__ import annotations

import argparse
import dataclasses
import io
import subprocess
from pathlib import Path

import pytest

from engkit import cli


@pytest.fixture(autouse=True)
def _no_ci(monkeypatch):
    """默认非 CI、未包装（便于验证拦截路径）。"""
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITLAB_CI", raising=False)
    monkeypatch.delenv("ENGKIT_INTERNAL_COMMAND", raising=False)
    monkeypatch.delenv("ENGKIT_ALLOW_UNWRAPPED", raising=False)
    monkeypatch.delenv("ENGKIT_FULL_TESTS_AUTHORIZED", raising=False)
    monkeypatch.delenv("ENGKIT_CONFIG", raising=False)
    monkeypatch.setattr("engkit.guard._checked", False)


def test_links_ok(repo: Path, capsys) -> None:
    """链接校验通过。"""
    assert cli.main(["links", "--root", str(repo)]) == 0
    assert "链接自洽" in capsys.readouterr().out


def test_links_broken(build_repo, capsys) -> None:
    """存在断链即返回 1（并列前若干条）。"""
    root = build_repo(files={"docs/坏.md": "# 坏\n\n[a](无.md)\n"})
    assert cli.main(["links", "--root", str(root)]) == 1
    assert "[断链]" in capsys.readouterr().err


def test_links_quiet_missing_docs(build_repo, capsys) -> None:
    """文档根缺失返回 2（静默模式不列明细）。"""
    root = build_repo(config='[docs]\nroot = "缺失"\n')
    assert cli.main(["links", "--root", str(root), "--quiet"]) == 2
    assert "未找到文档根目录" in capsys.readouterr().err


def test_docs_scope_ok(repo: Path, capsys) -> None:
    """口径检查通过。"""
    assert cli.main(["docs-scope", "--root", str(repo)]) == 0
    assert "违规 0 处" in capsys.readouterr().out


def test_docs_scope_violation(build_repo, capsys) -> None:
    """存在违规即返回 1。"""
    root = build_repo(files={"docs/项目/X/任务/01/02.md": "# x\n\n本任务 4h\n"})
    assert cli.main(["docs-scope", "--root", str(root)]) == 1
    captured = capsys.readouterr()
    assert "违规 1 处" in captured.out
    assert "工时与排期字样不得出现在过程文档" in captured.err


def test_docs_scope_self_test(repo: Path, capsys) -> None:
    """内置判定向量全通过。"""
    assert cli.main(["docs-scope", "--root", str(repo), "--self-test"]) == 0
    assert "全部通过" in capsys.readouterr().out


def test_docs_scope_self_test_mismatch(repo: Path, capsys) -> None:
    """白名单判定与预期不符即失败。"""
    import dataclasses

    from engkit import cli as cli_module

    def fake_whitelisted(rel, cfg):
        return True

    original = cli_module.docs_scope.is_whitelisted
    cli_module.docs_scope.is_whitelisted = fake_whitelisted
    try:
        cfg = cli_module._load(_namespace(repo))
        assert cli_module._scope_self_test(cfg) == 1
    finally:
        cli_module.docs_scope.is_whitelisted = original
    del dataclasses


def _namespace(repo: Path):
    """构造最小参数命名空间。

    Args:
        repo: 仓库根。

    Returns:
        object: 命名空间。
    """
    import argparse

    return argparse.Namespace(root=str(repo), config="")


def test_docs_scope_missing_root(build_repo, capsys) -> None:
    """文档根缺失返回 2。"""
    root = build_repo(config='[docs]\nroot = "缺失"\n')
    assert cli.main(["docs-scope", "--root", str(root)]) == 2
    assert "未找到文档根目录" in capsys.readouterr().err


def test_selection_json(repo: Path, capsys) -> None:
    """后端选测 JSON 输出。"""
    code = cli.main(["selection", "--root", str(repo), "--changed-file", "backend/libs/pkg_a/src/pkg_a/util.py"])
    assert code == 0
    assert '"cov_modules"' in capsys.readouterr().out


def test_selection_formats(repo: Path, capsys) -> None:
    """其余输出格式。"""
    base = ["selection", "--root", str(repo), "--changed-file", "backend/libs/pkg_a/src/pkg_a/util.py"]
    assert cli.main([*base, "--format", "pytest-args"]) == 0
    assert "libs/pkg_a/tests" in capsys.readouterr().out
    assert cli.main([*base, "--format", "cov-args"]) == 0
    assert "--cov=pkg_a.util" in capsys.readouterr().out
    assert cli.main([*base, "--format", "projects"]) == 0
    assert capsys.readouterr().out.strip() == "pkg_a svc"


def test_selection_frontend(repo: Path, capsys) -> None:
    """前端包推导（packages / json）。"""
    base = ["selection", "--root", str(repo), "--scope", "frontend", "--changed-file", "frontend/packages/core/a.ts"]
    assert cli.main([*base, "--format", "packages"]) == 0
    assert capsys.readouterr().out.strip() == "@mini/core @mini/desktop"
    assert cli.main(base) == 0
    assert '"packages"' in capsys.readouterr().out


def test_selection_changed_services(repo: Path, capsys) -> None:
    """直接变更的服务名。"""
    code = cli.main(
        [
            "selection",
            "--root",
            str(repo),
            "--changed-file",
            "backend/services/svc/src/svc/app.py",
            "--format",
            "changed-services",
        ]
    )
    assert code == 0
    assert "svc" in capsys.readouterr().out


def test_selection_bad_ref(repo: Path, capsys) -> None:
    """基准不可解析返回 1。"""
    assert cli.main(["selection", "--root", str(repo), "--changed-from", "nope"]) == 1
    assert "变更基准不可解析" in capsys.readouterr().err


def test_selection_without_backend(tmp_path: Path, capsys) -> None:
    """未配置后端时后端推导返回 1。"""
    root = tmp_path / "r"
    root.mkdir()
    (root / "engkit.toml").write_text('[docs]\nroot = "docs"\n', encoding="utf-8")
    (root / "docs").mkdir()
    assert cli.main(["selection", "--root", str(root), "--changed-file", "x.py"]) == 1
    capsys.readouterr()
    assert cli.main(["selection", "--root", str(root), "--changed-file", "x.py", "--format", "changed-services"]) == 0


def test_run_selected_command(build_repo, capsys) -> None:
    """定向执行器：无受影响测试即 0。

    临时仓自带 git、基准取 `HEAD`：`[[preflight].since]` 缺省 `origin/main` 会在
    `.cache/` 临时目录里解析到**外层 engkit 仓**，把本地未推送提交当成本次变更
    （实测选中无关测试后因 PATH 上的 `python` 无 pytest 而假失败）。
    """
    from conftest import BASE_CONFIG, init_git

    repo = build_repo(config=BASE_CONFIG.replace("[preflight]", '[preflight]\nsince = "HEAD"'))
    init_git(repo)
    assert cli.main(["run-selected", "--root", str(repo), "--changed-file", "docs/文档首页.md"]) == 0
    assert "跳过 pytest" in capsys.readouterr().out


def test_run_selected_force_full_local_rejected(repo: Path, capsys) -> None:
    """本地非 CI 不接受 `--force-full`。"""
    assert cli.main(["run-selected", "--root", str(repo), "--force-full"]) == 2
    assert "全量测试只由 CI 执行" in capsys.readouterr().err


def test_coverage_command(tmp_path: Path, capsys) -> None:
    """覆盖率门禁：无数据返回 1。"""
    code = cli.main(["coverage", "--data-file", str(tmp_path / ".coverage"), "--out", str(tmp_path / "r.json")])
    assert code == 1
    assert "未采集到覆盖率数据" in capsys.readouterr().err


def test_read_files_from_file_and_stdin(tmp_path: Path, monkeypatch) -> None:
    """文件清单读取：忽略空行与 `#` 注释，`-` 走标准输入。"""
    listing = tmp_path / "files.txt"
    listing.write_text("# 注释\n\nsrc/a.py\n  src/b.py  \n", encoding="utf-8")
    assert cli._read_files_from(str(listing)) == ("src/a.py", "src/b.py")
    monkeypatch.setattr("sys.stdin", io.StringIO("src/c.py\n# x\n\n"))
    assert cli._read_files_from("-") == ("src/c.py",)


def test_coverage_reads_pending_modules_from_config(build_repo, monkeypatch, capsys) -> None:
    """模块级门禁按仓配置读取待补清单并透传给判定（与改动行口径共用同一份清单）。"""
    from conftest import BASE_CONFIG

    config = BASE_CONFIG.replace("[coverage]", '[coverage]\npending_modules = "pending.json"')
    root = build_repo(config=config, files={"pending.json": '{"entries": [{"module": "pkg.gap"}]}'})
    seen: dict[str, tuple[str, ...]] = {}

    def fake_check(data_file, out, modules=(), **kwargs):
        seen["pending"] = tuple(kwargs.get("pending") or ())
        return 0

    monkeypatch.setattr(cli.coverage, "check", fake_check)
    argv = ["coverage", "--root", str(root), "--data-file", "d", "--out", "o"]
    assert cli.main(argv) == 0
    assert seen["pending"] == ("pkg.gap",)


def test_coverage_merges_unit_excludes_into_pending(build_repo, monkeypatch) -> None:
    """`[backend].unit_coverage_excludes`（集成档专属模块）并入豁免清单，只说明不阻断。"""
    from conftest import BASE_CONFIG

    config = BASE_CONFIG.replace(
        "[backend]",
        '[backend]\nunit_coverage_excludes = ["libs.pkg.gap", "libs.pkg.migrate"]',
    )
    root = build_repo(config=config)
    seen: dict[str, tuple[str, ...]] = {}

    def fake_check(data_file, out, modules=(), **kwargs):
        seen["pending"] = tuple(kwargs.get("pending") or ())
        return 0

    monkeypatch.setattr(cli.coverage, "check", fake_check)
    assert cli.main(["coverage", "--root", str(root), "--data-file", "d", "--out", "o"]) == 0
    assert seen["pending"] == ("libs.pkg.gap", "libs.pkg.migrate")


def test_coverage_warns_dangling_registrations(build_repo, monkeypatch, capsys) -> None:
    """悬空登记（清单模块已无源文件）打印告警，不改变门禁结论。"""
    from conftest import BASE_CONFIG

    config = BASE_CONFIG.replace(
        "[backend]",
        '[backend]\nunit_coverage_excludes = ["pkg_a.gone", "pkg_a.util"]',
    )
    root = build_repo(config=config)

    def fake_check(data_file, out, modules=(), **kwargs):
        return 0

    monkeypatch.setattr(cli.coverage, "check", fake_check)
    assert cli.main(["coverage", "--root", str(root), "--data-file", "d", "--out", "o"]) == 0
    err = capsys.readouterr().err
    assert "登记悬空" in err
    assert "pkg_a.gone" in err
    assert "pkg_a.util" not in err


def test_coverage_no_dangling_warning(build_repo, monkeypatch, capsys) -> None:
    """清单条目都还有源文件时不打印悬空告警。"""
    from conftest import BASE_CONFIG

    config = BASE_CONFIG.replace("[backend]", '[backend]\nunit_coverage_excludes = ["pkg_a.util"]')
    root = build_repo(config=config)
    monkeypatch.setattr(cli.coverage, "check", lambda *args, **kwargs: 0)
    assert cli.main(["coverage", "--root", str(root), "--data-file", "d", "--out", "o"]) == 0
    assert "登记悬空" not in capsys.readouterr().err


def test_coverage_changed_warns_dangling(build_repo, monkeypatch, capsys) -> None:
    """改动行门禁同样读待补清单：悬空条目打印告警。"""
    from conftest import BASE_CONFIG

    config = BASE_CONFIG.replace("[coverage]", '[coverage]\npending_modules = "pending.json"')
    root = build_repo(config=config, files={"pending.json": '{"entries": [{"module": "pkg_a.gone"}]}'})
    monkeypatch.setattr(cli.coverage, "check_changed", lambda *args, **kwargs: 0)
    monkeypatch.setattr("sys.stdin", io.StringIO("backend/libs/pkg_a/src/pkg_a/util.py\n"))
    assert cli.main(["coverage-changed", "--root", str(root), "--data-file", "d", "--out", "o"]) == 0
    assert "登记悬空" in capsys.readouterr().err


def test_coverage_files_from_missing_file(tmp_path: Path, capsys) -> None:
    """清单文件不可读即返回 2（不静默按空清单放行）。"""
    code = cli.main(
        [
            "coverage",
            "--data-file",
            str(tmp_path / ".coverage"),
            "--out",
            str(tmp_path / "r.json"),
            "--files-from",
            str(tmp_path / "absent.txt"),
        ]
    )
    assert code == 2
    assert "读取文件清单失败" in capsys.readouterr().err


def test_coverage_files_from_git_unreliable(tmp_path: Path, monkeypatch, capsys) -> None:
    """取不到 git 变更即返回 2（基准不可用时不得当成「无改动」放行）。"""
    monkeypatch.setattr(cli.gitutil, "changes", lambda root, since: ([], False))
    code = cli.main(
        [
            "coverage",
            "--data-file",
            str(tmp_path / ".coverage"),
            "--out",
            str(tmp_path / "r.json"),
            "--files-from-git",
            "HEAD",
        ]
    )
    assert code == 2
    assert "取不到 git 变更" in capsys.readouterr().err


def test_coverage_files_from_git_merges_listing(git_repo: Path, tmp_path: Path, monkeypatch) -> None:
    """批量清单：`--files-from` 与 `--files-from-git` 合并后交给门禁（含未跟踪文件）。"""
    seen: dict[str, tuple[str, ...]] = {}

    def fake_check(data_file, out, modules=(), **kwargs):
        seen["paths"] = tuple(kwargs.get("paths") or ())
        seen["modules"] = tuple(modules)
        return 0

    monkeypatch.setattr(cli.coverage, "check", fake_check)
    module = git_repo / "src" / "pkg" / "new.py"
    module.parent.mkdir(parents=True)
    module.write_text("X = 1\n", encoding="utf-8")
    listing = tmp_path / "files.txt"
    listing.write_text("docs/a.md\nsrc/pkg/new.py\n", encoding="utf-8")
    code = cli.main(
        [
            "coverage",
            "--root",
            str(git_repo),
            "--data-file",
            str(git_repo / ".coverage"),
            "--out",
            str(git_repo / "r.json"),
            "--files-from",
            str(listing),
            "--files-from-git",
            "HEAD",
            "--gaps-out",
            str(tmp_path / "gaps.txt"),
        ]
    )
    assert code == 0
    assert seen["paths"][0] == "docs/a.md"
    assert seen["paths"].count("src/pkg/new.py") == 2
    assert seen["modules"] == ()


def test_preflight_self_test(repo: Path, capsys) -> None:
    """预检引擎自检。"""
    assert cli.main(["preflight", "--root", str(repo), "--self-test"]) == 0
    assert "全部通过" in capsys.readouterr().out


def test_preflight_blocked(repo: Path, capsys) -> None:
    """本地手动调用预检一律拒绝（推送的内部步骤）。"""
    assert cli.main(["preflight", "--root", str(repo), "--fast"]) == 2
    assert "推送的内部步骤" in capsys.readouterr().err


def test_push_command(git_repo: Path, tmp_path: Path, capsys) -> None:
    """`push`：远端已同步时直接返回 0（`--check` 入口已移除，无「只验不推」出口）。"""
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=git_repo, check=True)
    subprocess.run(["git", "push", "-q", "-u", "origin", "HEAD"], cwd=git_repo, check=True)

    assert cli.main(["push", "--root", str(git_repo), "--jobs", "auto"]) == 0
    assert "没有待推送的提交" in capsys.readouterr().out


def test_preflight_ci(repo: Path, monkeypatch, capsys) -> None:
    """CI 环境放行并执行快速档。"""
    monkeypatch.setenv("CI", "1")
    assert cli.main(["preflight", "--root", str(repo), "--fast", "--jobs", "off"]) == 0
    assert "档位：快速" in capsys.readouterr().out


def test_guard_check(repo: Path, monkeypatch, capsys) -> None:
    """拦截判定：放行 / 拦截 / 缺命令。"""
    assert cli.main(["guard", "check", "--root", str(repo), "--", "pytest"]) == 1
    assert "重命令守卫" in capsys.readouterr().err
    monkeypatch.setenv("CI", "1")
    assert cli.main(["guard", "check", "--root", str(repo), "--", "pytest"]) == 0
    assert "放行" in capsys.readouterr().out
    assert cli.main(["guard", "check", "--root", str(repo)]) == 2


def test_guard_hooks(repo: Path, tmp_path: Path, capsys) -> None:
    """钩子安装 / 校验 / 卸载。"""
    venv = repo / ".venv"
    (venv / "Lib" / "site-packages").mkdir(parents=True)
    assert cli.main(["guard", "install-hook", "--root", str(repo)]) == 0
    assert "已安装" in capsys.readouterr().out
    assert cli.main(["guard", "check-hook", "--root", str(repo)]) == 0
    assert "正常" in capsys.readouterr().out
    assert cli.main(["guard", "remove-hook", "--root", str(repo)]) == 0
    assert "已卸载" in capsys.readouterr().out


def test_guard_hook_missing_venv(repo: Path, capsys) -> None:
    """找不到 site-packages 即返回 1。"""
    assert cli.main(["guard", "install-hook", "--root", str(repo)]) == 1
    assert "未找到 venv" in capsys.readouterr().err


def test_kiwi_dry_run(repo: Path, tmp_path: Path, capsys) -> None:
    """用例登记 dry-run 不连远端。"""
    cases = tmp_path / "cases.toml"
    cases.write_text('[[case]]\nsummary = "s"\ncategory = "c"\n', encoding="utf-8")
    assert cli.main(["kiwi", "register", "--root", str(repo), "--cases", str(cases), "--dry-run"]) == 0
    assert "待登记 1 条" in capsys.readouterr().out


def test_config_error(tmp_path: Path, capsys) -> None:
    """配置缺失返回 2。"""
    assert cli.main(["links", "--root", str(tmp_path)]) == 2
    assert "未找到 engkit.toml" in capsys.readouterr().err


def test_version(capsys) -> None:
    """`--version` 打印版本。"""
    with pytest.raises(SystemExit):
        cli.main(["--version"])
    assert cli.VERSION in capsys.readouterr().out


def test_run_changed_dispatch(repo: Path, monkeypatch) -> None:
    """`run-changed` 转发参数（含并行档、超时与开关）。"""
    seen: dict[str, object] = {}

    def fake(cfg, **kwargs):
        seen.update(kwargs)
        return 0

    monkeypatch.setattr(cli.devloop, "run_changed", fake)
    code = cli.main(
        [
            "run-changed",
            "--root",
            str(repo),
            "--changed-file",
            "a.py",
            "--jobs",
            "2",
            "--timeout",
            "5",
            "--no-lint",
            "--no-frontend",
        ]
    )
    assert code == 0
    assert seen["changed_files"] == ("a.py",)
    assert seen["jobs"] == "2"
    assert seen["timeout"] == 5.0
    assert seen["lint"] is False
    assert seen["frontend"] is False


def test_selection_depth_option(repo: Path, monkeypatch) -> None:
    """`selection --depth` 透传给选测。"""
    seen: dict[str, object] = {}

    def fake(cfg, changed, **kwargs):
        seen.update(kwargs)
        return cli.selection.Selection()

    monkeypatch.setattr(cli.selection, "build_selection", fake)
    assert cli.main(["selection", "--root", str(repo), "--depth", "direct", "--changed-file", "a.py"]) == 0
    assert seen["depth"] == "direct"


def test_base_product_literals_cli(repo: Path, capsys) -> None:
    """`base product-literals` 走 CLI 分派：命中退 1，自检退 0。"""
    toml = repo / "engkit.toml"
    toml.write_text(
        toml.read_text(encoding="utf-8")
        + '\n[rules.product_literals]\ndeny_globs = ["backend/**/*.py"]\nliterals = ["alpha"]\n',
        encoding="utf-8",
    )
    target = repo / "backend/services/svc/src/svc/tag.py"
    target.write_text('X = "alpha"\n', encoding="utf-8")
    assert cli.main(["base", "product-literals", "--root", str(repo)]) == 1
    assert "check_product_literals" in capsys.readouterr().out
    assert cli.main(["base", "product-literals", "--root", str(repo), "--self-test"]) == 0


def test_docs_scope_files_from(build_repo, capsys) -> None:
    """口径检查增量：只判清单内文档；清单不可读退 2。"""
    root = build_repo(files={"docs/项目/X/任务/01/02.md": "# x\n\n本任务 4h\n"})
    listed = root / "changed.txt"
    listed.write_text("docs/项目/X/任务/01/02.md\n", encoding="utf-8")
    assert cli.main(["docs-scope", "--root", str(root), "--files-from", str(listed)]) == 1
    captured = capsys.readouterr()
    assert "增量模式" in captured.out
    assert "违规 1 处" in captured.out

    listed.write_text("README.md\n", encoding="utf-8")
    assert cli.main(["docs-scope", "--root", str(root), "--files-from", str(listed)]) == 0
    assert cli.main(["docs-scope", "--root", str(root), "--files-from", str(root / "missing.txt")]) == 2


def test_coverage_changed_cli(repo: Path, monkeypatch, capsys) -> None:
    """`coverage-changed` 分派：清单从标准输入读、`--clean` 先清旧数据、待补清单透传。"""
    seen: dict[str, object] = {}
    cleaned: list[Path] = []

    def fake_check_changed(root, data_file, out, files, *, quiet=False, pending=()):
        seen.update(root=root, data_file=data_file, out=out, files=files, quiet=quiet, pending=pending)
        return 0

    monkeypatch.setattr(cli.coverage, "check_changed", fake_check_changed)
    monkeypatch.setattr(cli.coverage, "cleanup", cleaned.append)
    monkeypatch.setattr("sys.stdin", io.StringIO("a.py\n\n b.py \n"))
    argv = ["coverage-changed", "--root", str(repo), "--data-file", "d", "--out", "o", "--clean"]
    assert cli.main(argv) == 0
    assert seen["files"] == ("a.py", "b.py")
    assert seen["quiet"] is False
    assert seen["pending"] == ()
    assert cleaned


def test_coverage_changed_cli_reports_runtime_error(repo: Path, monkeypatch, capsys) -> None:
    """判定抛 `RuntimeError`（缺 coverage 等）时退 2 并给出原因。"""

    def boom(*args, **kwargs):
        raise RuntimeError("缺少 coverage")

    monkeypatch.setattr(cli.coverage, "check_changed", boom)
    monkeypatch.setattr("sys.stdin", io.StringIO("a.py\n"))
    assert cli.main(["coverage-changed", "--root", str(repo), "--data-file", "d", "--out", "o"]) == 2
    assert "缺少 coverage" in capsys.readouterr().err


def test_base_snowflake_and_test_db_isolation_dispatch(repo: Path, monkeypatch) -> None:
    """`base` 的雪花 / 库隔离 / 前提 / 运行模型边界校验器分派（参数透传）。"""
    from engkit.base import snowflake_ids, test_db_isolation, test_premises, test_system

    seen: dict[str, object] = {}
    monkeypatch.setattr(snowflake_ids, "run", lambda cfg, **kw: seen.update(snowflake=kw) or 0)
    monkeypatch.setattr(test_db_isolation, "run", lambda cfg, **kw: seen.update(db=kw) or 0)
    monkeypatch.setattr(test_premises, "run", lambda cfg, **kw: seen.update(premises=kw) or 0)
    monkeypatch.setattr(test_system, "run", lambda cfg, **kw: seen.update(system=kw) or 0)
    assert cli.main(["base", "snowflake-ids", "--root", str(repo), "--self-test"]) == 0
    assert cli.main(["base", "test-db-isolation", "--root", str(repo), "--self-test", "--list-own-db"]) == 0
    assert cli.main(["base", "test-premises", "--root", str(repo), "--self-test", "--list-own-db"]) == 0
    assert cli.main(["base", "test-system", "--root", str(repo), "--self-test", "--files-from", "list.txt"]) == 0
    assert seen["snowflake"] == {"as_self_test": True, "files_from": ""}
    assert seen["db"] == {"as_self_test": True, "files_from": "", "list_own_db": True, "update_baseline": False}
    assert seen["premises"] == {
        "as_self_test": True,
        "files_from": "",
        "list_own_db": True,
        "update_baseline": False,
    }
    assert seen["system"] == {"as_self_test": True, "files_from": "list.txt"}


def test_package_version_lazy_and_unknown_attribute() -> None:
    """包顶层按需暴露 `VERSION`（不在导入期拉入 cli），未知属性抛 `AttributeError`。"""
    import engkit

    assert engkit.VERSION == cli.VERSION
    with pytest.raises(AttributeError):
        _ = engkit.not_exist


def test_resolve_jobs_single_source(cfg) -> None:
    """并行档位单源：命令行显式值优先，未指定取仓配置，配置为空回落引擎缺省。"""
    configured = dataclasses.replace(cfg, pytest=dataclasses.replace(cfg.pytest, jobs="6"))
    assert cli._resolve_jobs(argparse.Namespace(jobs=None), configured) == "6"
    assert cli._resolve_jobs(argparse.Namespace(jobs="2"), configured) == "2"

    unset = dataclasses.replace(cfg, pytest=dataclasses.replace(cfg.pytest, jobs=""))
    assert cli._resolve_jobs(argparse.Namespace(jobs=None), unset) == "auto"


def test_base_frontend_base_dispatch(repo: Path, capsys) -> None:
    """`base frontend-base` 分派到前端基类校验（自检即绿）。"""
    assert cli.main(["base", "frontend-base", "--root", str(repo), "--self-test"]) == 0


def test_base_test_structure_dispatch(build_repo, capsys) -> None:
    """`base test-structure` 分派到用例结构护栏（规则齐备时自检即绿）。"""
    from conftest import BASE_CONFIG

    root = build_repo(
        config=BASE_CONFIG
        + "\n[rules.test_structure]\n"
        + 'scan_targets = ["backend"]\n'
        + 'case_module = "backend/case.py"\n'
        + 'driver_file = "backend/plugin.py"\n'
        + 'middle_layer = ["backend/middle.py"]\n'
        + 'service_roots = ["backend/services"]\n'
    )
    assert cli.main(["base", "test-structure", "--root", str(root), "--self-test"]) == 0
