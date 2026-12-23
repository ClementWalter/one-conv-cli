#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "pytest==9.1.1",
#     "pytest-xdist==3.8.0",
#     "click==8.3.3",
#     "curl_cffi==0.13.0",
#     "pycryptodome==3.23.0",
#     "mcp==2.2.0",
#     "websockets==17.2",
#     "numpy==2.5.4",
# ]
#
# [tool.uv]
# exclude-newer = "2026-10-27T00:00:00Z"
# ///
"""`one-conv live check`: diffs tested in a shared checkout, against real git repositories."""

import json
import os
import subprocess
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from one_conv.live import check, router, slots
from one_conv.live.cli import build_live_group


def git(cwd, *args) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("ONE_CONV_CHECKOUTS", str(tmp_path / "checkouts"))
    monkeypatch.delenv(slots.INSIDE_ENV, raising=False)
    monkeypatch.setattr(router, "whoami", lambda *a, **kw: None)
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "t")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "t@t")


@pytest.fixture
def work(tmp_path, monkeypatch):
    """A repository with two files and a hook that must never run, as the current folder."""
    root = tmp_path / "work"
    root.mkdir()
    git(root, "init", "-b", "main")
    (root / "a.txt").write_text("a\n")
    (root / "b.txt").write_text("b\n")
    (root / ".gitignore").write_text("out/\n")
    git(root, "add", ".")
    git(root, "commit", "-m", "base")
    for hook in ("pre-commit", "post-commit", "post-checkout"):
        path = root / ".git" / "hooks" / hook
        path.write_text(f"#!/bin/sh\ntouch {tmp_path}/hook-ran\n")
        path.chmod(0o755)
    monkeypatch.chdir(root)
    return root


@pytest.fixture
def run(work):
    """Runs `live check`; `--json` output comes back parsed."""
    def invoke(*args):
        return CliRunner().invoke(build_live_group(["one-conv"]), ["check", *args])
    return invoke


@pytest.fixture
def report(run):
    return lambda *args: json.loads(run("--json", *args).stdout)


@pytest.fixture
def mate(work, tmp_path, report, monkeypatch):
    """A change to b.txt made in another worktree, with a local commit under it."""
    other = tmp_path / "mate"
    git(work, "-c", "core.hooksPath=/dev/null", "worktree", "add", "-b", "mate", str(other))
    (other / "c.txt").write_text("c\n")
    git(other, "add", ".")
    git(other, "-c", "core.hooksPath=/dev/null", "commit", "-m", "local")
    (other / "b.txt").write_text("mate\n")
    monkeypatch.chdir(other)
    found = report("--", "true")["change"]
    monkeypatch.chdir(work)
    return found


def test_check_tests_uncommitted_work(work, run):
    (work / "a.txt").write_text("edited\n")
    assert run("--", "grep", "-q", "edited", "a.txt").exit_code == 0


def test_check_tests_new_files(work, run):
    (work / "new.txt").write_text("new\n")
    assert run("--", "test", "-f", "new.txt").exit_code == 0


def test_check_tests_deletions(work, run):
    (work / "a.txt").unlink()
    assert run("--", "test", "!", "-e", "a.txt").exit_code == 0


def test_check_exits_with_the_commands_code(run):
    assert run("--", "sh", "-c", "exit 9").exit_code == 9


def test_failed_check_shows_the_commands_output(run):
    assert "boom" in run("--", "sh", "-c", "echo boom; exit 1").output


def test_check_leaves_the_working_tree_alone(work, run):
    (work / "a.txt").write_text("edited\n")
    before = git(work, "status", "--porcelain"), git(work, "rev-parse", "HEAD")
    run("--", "sh", "-c", "echo x > a.txt")
    assert (git(work, "status", "--porcelain"), git(work, "rev-parse", "HEAD")) == before


def test_check_runs_no_hook(work, run, tmp_path):
    (work / "a.txt").write_text("edited\n")
    run("--", "true")
    assert not (tmp_path / "hook-ran").exists()


def test_check_runs_in_the_callers_subfolder(work, run, monkeypatch):
    (work / "sub").mkdir()
    (work / "sub" / "here.txt").write_text("x")
    monkeypatch.chdir(work / "sub")
    assert run("--", "test", "-f", "here.txt").exit_code == 0


def test_check_leaves_secrets_out(work, run):
    (work / ".env").write_text("KEY=1")
    assert "left out .env" in run("--", "true").stderr


def test_check_leaves_nested_worktrees_out(work, run):
    git(work, "-c", "core.hooksPath=/dev/null", "worktree", "add", "nested")
    assert run("--", "test", "!", "-e", "nested").exit_code == 0


def test_same_files_get_the_same_id(work, report):
    (work / "a.txt").write_text("edited\n")
    assert report("--", "true")["change"] == report("--again", "--", "true")["change"]


def test_a_pass_is_not_tested_again(work, run, tmp_path):
    for _ in range(2):
        run("--", "sh", "-c", f"echo x >> {tmp_path}/runs")
    assert (tmp_path / "runs").read_text() == "x\n"


def test_again_tests_anew(work, run, tmp_path):
    run("--", "sh", "-c", f"echo x >> {tmp_path}/runs")
    run("--again", "--", "sh", "-c", f"echo x >> {tmp_path}/runs")
    assert (tmp_path / "runs").read_text() == "x\nx\n"


def test_a_failure_is_tested_again(work, run, tmp_path):
    for _ in range(2):
        run("--", "sh", "-c", f"echo x >> {tmp_path}/runs; exit 1")
    assert (tmp_path / "runs").read_text() == "x\nx\n"


def test_an_edit_is_tested_again(work, report):
    report("--", "true")
    (work / "a.txt").write_text("edited\n")
    assert report("--", "true")["reused"] is False


def test_an_old_pass_is_tested_again(work, report, monkeypatch):
    report("--", "true")
    monkeypatch.setattr(check, "REUSE_SECONDS", -1)
    assert report("--", "true")["reused"] is False


def test_another_version_of_the_tool_is_tested_again(work, report, tmp_path, monkeypatch):
    report("--", "true")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "true").write_text("#!/bin/sh\n")
    (tmp_path / "bin" / "true").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}/bin:{os.environ['PATH']}")
    assert report("--", "true")["reused"] is False


def test_ignored_build_output_stays_warm(work, run):
    run("--", "sh", "-c", "mkdir -p out && touch out/built")
    (work / "a.txt").write_text("edited\n")
    assert run("--", "test", "-f", "out/built").exit_code == 0


def test_leftovers_do_not_reach_the_next_check(work, run):
    run("--", "sh", "-c", "touch stray.txt; echo dirty > a.txt")
    assert run("--", "sh", "-c", "test ! -e stray.txt && grep -q '^a$' a.txt").exit_code == 0


def test_rewritten_files_are_reported(report):
    assert report("--", "sh", "-c", "echo formatted > a.txt")["rewrote"] == ["a.txt"]


def test_mates_change_reads_from_this_worktree(mate, work):
    assert git(work, "diff", "--name-only", f"HEAD...{mate}") == "b.txt\nc.txt"


def test_combine_merges_a_mates_change(mate, run):
    assert run("--with", mate, "--", "sh", "-c", "grep -q mate b.txt && test -f c.txt").exit_code == 0


def test_combine_merges_several_changes(mate, work, report, run):
    (work / "a.txt").write_text("mine\n")
    mine = report("--", "true")["change"]
    assert run("--with", mate, "--with", mine, "--", "sh", "-c", "grep -q mate b.txt && grep -q mine a.txt").exit_code == 0


def test_combine_leaves_uncommitted_work_out(mate, work, run):
    (work / "a.txt").write_text("mine\n")
    assert run("--with", mate, "--", "grep", "-q", "mine", "a.txt").exit_code == 1


def test_combine_names_conflicting_files(mate, work, report, run):
    (work / "b.txt").write_text("mine\n")
    mine = report("--", "true")["change"]
    assert "in b.txt" in run("--with", mate, "--with", mine, "--", "true").output


def test_combined_change_lands_with_a_squash_merge(mate, work, report):
    combined = report("--with", mate, "--", "true")["change"]
    git(work, "merge", "--squash", combined)
    assert git(work, "diff", "--cached", "--name-only") == "b.txt\nc.txt"


def test_unknown_change_is_refused(run):
    assert "no commit 'nope'" in run("--with", "nope", "--", "true").output


def test_onto_without_changes_is_refused(run):
    assert "--onto needs --with" in run("--onto", "main", "--", "true").output


def test_check_outside_a_repository_is_refused(run, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert "not in a git repository" in run("--", "true").output


def test_check_inside_a_slot_is_refused(run, monkeypatch):
    monkeypatch.setenv(slots.INSIDE_ENV, "1")
    assert "already runs inside" in run("--", "true").output


def test_submodules_are_checked_out(work, run, tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "protocol.file.allow")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "always")
    library = tmp_path / "library"
    library.mkdir()
    git(library, "init", "-b", "main")
    (library / "lib.txt").write_text("lib")
    git(library, "add", ".")
    git(library, "commit", "-m", "lib")
    git(work, "submodule", "add", str(library), "external")
    assert run("--", "test", "-f", "external/lib.txt").exit_code == 0


def test_change_survives_garbage_collection(work, report):
    (work / "a.txt").write_text("edited\n")
    change = report("--", "true")["change"]
    git(work, "gc", "--prune=now", "--quiet")
    assert git(work, "cat-file", "-t", change) == "commit"


def test_prune_drops_old_changes(work, report):
    report("--", "true")
    check.prune(time.time() + check.KEEP_SECONDS + 1)
    assert git(work, "for-each-ref", check.REFS) == ""


def test_prune_deletes_old_logs(report):
    log = report("--", "true")["log"]
    check.prune(time.time() + check.KEEP_SECONDS + 1)
    assert not Path(log).exists()


def test_prune_deletes_unused_checkouts(report):
    report("--", "true")
    check.prune(time.time() + check.KEEP_CHECKOUT_SECONDS + 1)
    assert [path for path in check.checkouts().glob("*/*") if path.is_dir()] == []


def test_check_works_after_its_checkout_was_pruned(report, run):
    report("--", "true")
    check.prune(time.time() + check.KEEP_CHECKOUT_SECONDS + 1)
    assert run("--again", "--", "true").exit_code == 0


def test_checks_lists_results(work, run):
    run("--", "sh", "-c", "exit 4")
    assert "FAILED (exit 4)" in CliRunner().invoke(build_live_group(["one-conv"]), ["checks"]).output


def test_checks_json_carries_the_queue(run):
    assert json.loads(CliRunner().invoke(build_live_group(["one-conv"]), ["checks", "--json"]).stdout)["queue"] == []


def test_checks_at_once_get_their_own_checkouts(work):
    repo = check.repo_at(str(work))
    with check._claim(repo) as first, check._claim(repo) as second:
        assert (first, second) == (0, 1)


def test_checkout_is_reused_once_free(work):
    repo = check.repo_at(str(work))
    with check._claim(repo):
        pass
    with check._claim(repo) as number:
        assert number == 0
