#!/usr/bin/env python3
"""Bridge and installer regression tests in isolated temporary directories."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL = REPO_ROOT / "codex-delegator/skills/codex-delegator"
BRIDGE = SKILL / "scripts/codex_bridge.py"
SCHEMA = json.loads((SKILL / "resources/codex_report.schema.json").read_text())
NODE_INSTALLER = REPO_ROOT / "bin/agents-extension.js"
sys.path.insert(0, str(BRIDGE.parent))
import codex_bridge as bridge
from git_evidence import capture_git_snapshot, compute_git_delta
from session_store import RUN_MAX_AGE, run_directory

REPORT = {
    "status": "completed",
    "summary": "已完成验收",
    "requirements_checklist": [{"id": "REQ-1", "item": "主流程", "status": "done", "evidence": "见 target.txt"}],
    "files_modified": [],
    "edge_cases_and_wiring": [],
    "commands_run": [{"command": "printf ok", "exit_code": 0, "result_summary": "已输出"}],
    "omissions_or_risks": [],
}

FAKE_CODEX = r"""
import json, os, signal, subprocess, sys, time
from pathlib import Path

args = sys.argv[1:]
flags = ["--cd", "--sandbox", "--model", "--approve-for-me", "--dangerously-bypass-approvals-and-sandbox",
         "--worktree", "--json", "--output-schema", "--output-last-message", "--skip-git-repo-check",
         "--add-dir", "--image", "--last", "--uncommitted", "--base", "--commit", "--title",
         "--include-non-interactive"]
if "--help" in args:
    print("\n".join("  " + flag for flag in flags))
    sys.exit(0)
if "--version" in args:
    print("codex-cli fixture")
    sys.exit(0)
if args == ["login", "status"]:
    print("Logged in")
    sys.exit(0)
session_id = os.environ.get("TEST_CODEX_ID", "fixture-session")
prompt = sys.stdin.read()
cwd = Path.cwd()
if "--worktree" in args:
    cwd = Path(os.environ["TEST_CODEX_WORKTREE"])
    subprocess.run(["git", "worktree", "add", "--detach", str(cwd)], check=True, capture_output=True)
if os.environ.get("TEST_CODEX_INVOCATION"):
    Path(os.environ["TEST_CODEX_INVOCATION"]).write_text(json.dumps({"args": args, "cwd": str(cwd), "prompt": prompt}))
def emit(kind, **fields):
    print(json.dumps({"type": kind, **fields}), flush=True)
emit("thread.started", thread_id=session_id, cwd=str(cwd))
emit("item.started", item={"id":"cmd", "type":"command_execution"})
emit("item.updated", item={"id":"cmd", "type":"command_execution"})
for _ in range(2):
    emit("item.completed", item={"id":"cmd", "type":"command_execution", "command":"printf ok", "exit_code":0})
    emit("item.completed", item={"id":"patch", "type":"file_change"})
print("stderr 已收到", file=sys.stderr, flush=True)
if os.environ.get("TEST_CODEX_TIMEOUT"):
    child = subprocess.Popen([sys.executable, "-c",
        "import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(20)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    Path(os.environ["TEST_CODEX_TIMEOUT"]).write_text(str(child.pid))
    time.sleep(20)
if os.environ.get("TEST_CODEX_EDIT"):
    (cwd / "target.txt").write_text("意外修改", encoding="utf-8")
if os.environ.get("TEST_CODEX_BREAK_GIT"):
    (cwd / ".git").rename(Path(os.environ["TEST_CODEX_BREAK_GIT"]))
report = os.environ.get("TEST_CODEX_REPORT")
if report:
    Path(args[args.index("-o") + 1]).write_text(report, encoding="utf-8")
if os.environ.get("TEST_CODEX_FAILED"):
    emit("turn.failed", error={"message":"fixture turn failure"})
elif not os.environ.get("TEST_CODEX_NO_TERMINAL"):
    emit("turn.completed")
sys.exit(int(os.environ.get("TEST_CODEX_EXIT", "0")))
"""


class TempProject(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="agents-extension-test-")
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name).resolve()
        self.repo = self.tmp / "项目"
        self.repo.mkdir()
        self.codex_home = self.tmp / "native # store"
        self.codex_home.mkdir()
        self.state = self.tmp / "bridge-state"
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        fake = self.bin / "codex"
        fake.write_text(f"#!{sys.executable}\n" + textwrap.dedent(FAKE_CODEX), encoding="utf-8")
        fake.chmod(0o700)
        self.env = {
            **os.environ, "CODEX_HOME": str(self.codex_home), "CODEX_DELEGATOR_STATE_DIR": str(self.state),
            "PATH": str(self.bin) + os.pathsep + os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1",
            "TEST_CODEX_REPORT": json.dumps(REPORT, ensure_ascii=False),
        }
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Test User")
        self.git("config", "user.email", "test@example.com")
        self.write("target.txt", "基线")
        self.write("rename.txt", "will be moved")
        self.git("add", ".")
        self.git("commit", "-m", "initial")

    def git(self, *arguments, cwd=None, check=True):
        return subprocess.run(["git", *arguments], cwd=cwd or self.repo, capture_output=True, text=True, check=check)

    def write(self, name, contents):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding="utf-8")
        return path

    def bridge_command(self, command, *args):
        return [sys.executable, "-B", str(BRIDGE), command, *args]

    def call(self, command, *args, env=None, prompt=None):
        result = subprocess.run(self.bridge_command(command, *args), env={**self.env, **(env or {})},
                                cwd=self.tmp, input=prompt, capture_output=True, text=True, timeout=25)
        self.assertTrue(result.stdout, result.stderr)
        return result.returncode, json.loads(result.stdout)

    @property
    def scope(self):
        return ("--cwd", str(self.repo))

    def run_task(self, *args, env=None):
        return self.call("run", *self.scope, "--prompt", "- REQ-1 审查入口", *args, env=env)

    def rollout(self, session_id, cwd=None, *, nested="2026/01/01"):
        path = self.codex_home / "sessions" / nested / f"rollout-2026-01-01-{session_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        messages = [
            {"type": "session_meta", "payload": {"id": session_id, "cwd": str(cwd or self.repo)}},
            {"type": "event_msg", "payload": {"type": "user_message", "message": "用户原话"}},
            {"type": "event_msg", "payload": {"type": "agent_message", "message": "GPT 最近回复"}},
        ]
        path.write_text("\n".join(map(json.dumps, messages)) + "\n", encoding="utf-8")
        return path

    def sqlite_row(self, db_version, session_id, path, *, archived=0, cwd=None, project=None, updated=10):
        with sqlite3.connect(self.codex_home / f"state_{db_version}.sqlite") as db:
            db.execute("CREATE TABLE IF NOT EXISTS threads (id TEXT, cwd TEXT, git_toplevel TEXT, archived INTEGER, "
                       "rollout_path TEXT, title TEXT, updated_at INTEGER)")
            db.execute("INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (session_id, str(cwd or self.repo), str(project) if project else None,
                        archived, str(path), "数据库标题", updated))


class NativeSessionsTests(TempProject):
    def test_sqlite_version_project_root_archived_index_and_read_session(self):
        rollout = self.rollout("native-new")
        self.sqlite_row(9, "native-old-db", rollout)
        self.sqlite_row(10, "native-new", rollout, cwd=self.tmp / "different-worktree", project=self.repo)
        self.sqlite_row(10, "archived", rollout, archived=1, updated=20)
        self.sqlite_row(10, "other-directory", rollout, cwd=self.tmp / "another-project")
        (self.codex_home / "session_index.jsonl").write_text(
            'not json\n{"id":"native-new","thread_name":"合并后的名称"}\n', encoding="utf-8")
        before = {p.relative_to(self.codex_home): p.stat().st_mtime_ns for p in self.codex_home.rglob("*")}
        code, status = self.call("status", *self.scope)
        self.assertEqual(code, 0, status)
        self.assertEqual(status["codex_version"], "codex-cli fixture")
        self.assertTrue(status["login_ok"])
        self.assertFalse(status["native_codex_mode"]["bridge_injected_proxy"])
        self.assertIn("--include-non-interactive", status["capabilities"]["interactive_resume"]["flags"])
        self.assertEqual([row["session_id"] for row in status["native_sessions"]], ["native-new"])
        self.assertEqual(status["native_sessions"][0]["title"], "合并后的名称")
        code, result = self.call("read-session", *self.scope, "--latest", "--limit", "1")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["messages"], [{"role": "assistant", "summary": "GPT 最近回复"}])
        code, archived = self.call("read-session", "--session-id", "archived")
        self.assertEqual(code, 1, archived)
        self.assertEqual(archived["error_code"], "session_not_found")
        after = {p.relative_to(self.codex_home): p.stat().st_mtime_ns for p in self.codex_home.rglob("*")}
        self.assertEqual(before, after)
        self.assertFalse(self.state.exists())

    def test_rollout_fallback_on_schema_change(self):
        self.rollout("native-fallback")
        (self.codex_home / "state_42.sqlite").write_bytes(b"malformed")
        code, sessions = self.call("sessions", *self.scope)
        self.assertEqual(code, 0, sessions)
        self.assertEqual([row["session_id"] for row in sessions["sessions"]], ["native-fallback"])
        self.assertTrue(any("SQLite" in warning for warning in sessions["warnings"]))
        code, thread = self.call("read-session", "--session-id", "native-fallback")
        self.assertEqual(code, 0, thread)
        self.assertEqual([row["role"] for row in thread["messages"]], ["user", "assistant"])
        code, resumed = self.call("resume", *self.scope, "--latest-for-cwd", "--prompt", "续聊",
                                  env={"TEST_CODEX_ID": "native-fallback"})
        self.assertEqual(code, 0, resumed)
        self.assertEqual(resumed["sandbox"], "full")
        self.assertEqual(resumed["session_id"], "native-fallback")

    def test_cannot_resume_no_match_or_other_project(self):
        self.rollout("wrong", cwd=self.tmp)
        for selector in ("--latest-for-cwd", "--last"):
            code, result = self.call("resume", *self.scope, selector, "--prompt", "续聊")
            self.assertEqual(code, 1)
            self.assertEqual(result["error_code"], "session_not_found")
        code, result = self.call("resume", *self.scope, "--session-id", "wrong", "--prompt", "续聊")
        self.assertEqual(code, 1)
        self.assertEqual(result["error_code"], "session_project_mismatch")


class GitEvidenceTests(TempProject):
    def test_repo_subdirectory_index_rename_recreated_and_unicode(self):
        subdir = self.repo / "子目录"
        subdir.mkdir()
        self.write("target.txt", "index-before")
        self.git("add", "target.txt")
        self.write("target.txt", "worktree")
        before = capture_git_snapshot(subdir, self.tmp / "before.patch")
        self.assertEqual(before["git_root"], str(self.repo))
        self.assertEqual(before["cwd_rel_to_git_root"], "子目录")
        self.write("target.txt", "index-after")
        self.git("add", "target.txt")
        self.write("target.txt", "worktree")
        rename = "子目录/新名字\t行\n.txt"
        self.git("mv", "rename.txt", rename)
        delta = compute_git_delta(subdir, before, self.tmp / "after.patch")
        self.assertIn("target.txt", delta["newly_modified"])
        self.assertIn("rename.txt", delta["newly_deleted"])
        self.assertIn(rename, delta["newly_created"])
        self.assertEqual(delta["renames_and_copies"][0]["source_path"], "rename.txt")
        self.assertEqual(delta["renames_and_copies"][0]["path"], rename)
        self.git("rm", "-f", "target.txt")
        self.write("target.txt", "recreated")
        recreated = compute_git_delta(subdir, before, self.tmp / "recreated.patch")
        self.assertIn("target.txt", recreated["newly_modified"])
        self.assertNotIn("target.txt", recreated["newly_deleted"])

    def test_submodule_dirty_to_dirty_and_committed_changes(self):
        child = self.tmp / "module-source"
        child.mkdir()
        self.git("init", "-b", "main", cwd=child)
        (child / "child.txt").write_text("clean")
        self.git("add", ".", cwd=child)
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "module", cwd=child)
        self.git("-c", "protocol.file.allow=always", "submodule", "add", str(child), "module")
        self.git("commit", "-m", "add module")
        self.write("module/child.txt", "dirty-before")
        before = capture_git_snapshot(self.repo)
        self.write("module/child.txt", "dirty-after")
        self.write("committed.txt", "new commit")
        self.git("add", "committed.txt")
        self.git("commit", "-m", "add file")
        delta = compute_git_delta(self.repo, before, self.tmp / "post.patch")
        self.assertTrue(delta["head_changed"])
        self.assertIn("module", delta["newly_modified"])
        self.assertIn("committed.txt", delta["newly_created"])
        self.assertEqual(delta["committed_changes"][0]["path"], "committed.txt")

    def test_branch_switch_and_failure_preserve_user_edits(self):
        code, created = self.run_task("--branch", "feature", "--create-branch")
        self.assertEqual(code, 0, created)
        self.assertEqual(created["git_delta"]["branch_before"], "feature")
        self.write("target.txt", "in feature")
        self.git("commit", "-am", "feature edits")
        self.write("target.txt", "uncommitted")
        code, failure = self.run_task("--branch", "main")
        self.assertEqual(code, 1, failure)
        self.assertEqual(failure["error_code"], "git_switch_failed")
        self.assertEqual((self.repo / "target.txt").read_text(), "uncommitted")
        self.assertEqual(self.git("branch", "--show-current").stdout.strip(), "feature")
        code, bad = self.run_task("--branch", "")
        self.assertEqual(code, 1, bad)
        self.assertEqual(bad["error_code"], "invalid_branch")
        code, bad = self.run_task("--branch", "main", "--worktree")
        self.assertEqual(code, 1, bad)
        self.assertEqual(bad["error_code"], "invalid_worktree_flags")
        code, bad = self.call("resume", *self.scope, "--session-id", "fixture-session", "--worktree", "--prompt", "继续")
        self.assertEqual(code, 1, bad)
        self.assertEqual(bad["error_code"], "invalid_worktree_flags")

    def test_explicit_worktree_delta_uses_actual_checkout(self):
        worktree = self.tmp / "isolated"
        code, result = self.run_task("--worktree", env={"TEST_CODEX_WORKTREE": str(worktree), "TEST_CODEX_EDIT": "1"})
        self.assertEqual(code, 0, result)
        self.assertEqual(result["effective_cwd"], str(worktree))
        self.assertTrue(result["git_delta"]["isolated_worktree"])
        self.assertIn("target.txt", result["git_delta"]["newly_modified"])
        self.assertEqual((self.repo / "target.txt").read_text(), "基线")
        code, resumed = self.call("resume", *self.scope, "--session-id", "fixture-session", "--prompt", "继续")
        self.assertEqual(code, 0, resumed)
        self.assertEqual(resumed["effective_cwd"], str(worktree))


class ExecutionTests(TempProject):
    def test_stdin_schema_and_jsonl_evidence(self):
        invocation = self.tmp / "invocation.json"
        code, value = self.call("run", *self.scope, "--prompt-file", "-", "--title", "稳定标题",
                                prompt="- REQ-1 检查中文", env={"TEST_CODEX_INVOCATION": str(invocation)})
        self.assertEqual(code, 0, value)
        invocation = json.loads(invocation.read_text())
        argv = invocation["args"]
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", argv)
        self.assertNotIn("--ephemeral", argv)
        self.assertEqual(argv[-1], "-")
        self.assertIn("检查中文", invocation["prompt"])
        self.assertEqual(value["event_stats"]["command_event_count"], 1)
        self.assertEqual(value["event_stats"]["file_change_event_count"], 1)
        self.assertEqual(value["command_checks"][0]["verification"], "event_recorded")
        self.assertEqual(value["command_checks"][0]["event_id"], "cmd")
        self.assertEqual(json.loads((self.state / "sessions.json").read_text())[str(self.repo)][0]["title"], "稳定标题")

    def test_missing_report_invalid_schema_and_real_failures(self):
        invalid_cases = (
            ("", "codex_protocol_error"),
            ("{}", "codex_protocol_error"),
            (json.dumps({**REPORT, "commands_run": [{"command": "echo", "exit_code": True, "result_summary": "运行"}]}),
             "codex_protocol_error"),
            (json.dumps({**REPORT, "requirements_checklist": []}), "codex_protocol_error"),
            (json.dumps({**REPORT, "requirements_checklist": [REPORT["requirements_checklist"][0]] * 2}),
             "codex_protocol_error"),
            (json.dumps({**REPORT, "status": "hyped"}), "codex_protocol_error"),
            (json.dumps({**REPORT, "status": "blocked"}), "codex_task_incomplete"),
        )
        for raw, error in invalid_cases:
            with self.subTest(raw=raw):
                code, value = self.run_task(env={"TEST_CODEX_REPORT": raw})
                self.assertEqual(code, 1, value)
                self.assertEqual(value["error_code"], error)
                self.assertEqual(value["details"]["exit_code"], 0)
        for env, expected, exit_code in (
            ({"TEST_CODEX_FAILED": "1"}, "codex_exec_failed", 0),
            ({"TEST_CODEX_NO_TERMINAL": "1"}, "codex_protocol_error", 0),
            ({"TEST_CODEX_EXIT": "9"}, "codex_exec_failed", 9),
        ):
            code, value = self.run_task(env=env)
            self.assertEqual(code, 1, value)
            self.assertEqual(value["error_code"], expected)
            self.assertEqual(value["details"]["exit_code"], exit_code)
            self.assertEqual(value["details"]["session_id"], "fixture-session")

    def test_resume_inherits_sandbox_and_readonly_detects_file_change(self):
        for sandbox in ("read-only", "workspace-write"):
            session_id = "session-" + sandbox
            env = {"TEST_CODEX_ID": session_id}
            code, result = self.run_task("--sandbox", sandbox, env=env)
            self.assertEqual(code, 0, result)
            code, resumed = self.call("resume", *self.scope, "--session-id", session_id, "--prompt", "继续", env=env)
            self.assertEqual(code, 0, resumed)
            self.assertEqual(resumed["sandbox"], sandbox)
        invocation = self.tmp / "readonly-invocation.json"
        code, changed = self.run_task("--readonly-task", "--raw-prompt", env={
            "TEST_CODEX_EDIT": "1", "TEST_CODEX_INVOCATION": str(invocation),
        })
        self.assertEqual(code, 1, changed)
        self.assertEqual(changed["error_code"], "readonly_task_changed_files")
        self.assertEqual(changed["details"]["sandbox"], "full")
        self.assertIn("禁止创建", json.loads(invocation.read_text())["prompt"])
        self.assertEqual(changed["details"]["git_delta"]["newly_modified"], ["target.txt"])

    def test_required_command_needs_successful_execution_event(self):
        code, success = self.run_task("--require-command", "printf ok")
        self.assertEqual(code, 0, success)
        fabricated = {**REPORT, "commands_run": [{"command": "pytest", "exit_code": 0, "result_summary": "自述通过"}]}
        code, failure = self.run_task("--require-command", "pytest", env={"TEST_CODEX_REPORT": json.dumps(fabricated)})
        self.assertEqual(code, 1, failure)
        self.assertEqual(failure["error_code"], "codex_protocol_error")
        self.assertEqual(failure["details"]["command_checks"][0]["verification"], "unverified")
        self.assertIn("pytest", failure["details"]["verification_issues"][0])
        self.assertEqual(bridge.command_body("/bin/zsh -lc 'printf ok'"), "printf ok")

    def test_postprocessing_keeps_session_and_real_exit_code(self):
        code, value = self.run_task(env={"TEST_CODEX_EXIT": "11", "TEST_CODEX_BREAK_GIT": str(self.tmp / "moved.git")})
        self.assertEqual(code, 1, value)
        self.assertEqual(value["error_code"], "codex_exec_failed")
        self.assertEqual(value["details"]["exit_code"], 11)
        self.assertEqual(value["details"]["session_id"], "fixture-session")
        self.assertFalse(value["details"]["git_delta"]["available"])

    def test_repair_rounds_are_persisted_per_request(self):
        code, initial = self.run_task("--readonly-task")
        self.assertEqual(code, 0, initial)
        args = (*self.scope, "--session-id", "fixture-session", "--prompt", "继续核验", "--repair-request-id")
        for round_number in (1, 2):
            code, value = self.call("resume", *args, "request-1")
            self.assertEqual(code, 0, value)
            self.assertEqual(value["repair_round"], round_number)
            self.assertTrue(value["readonly_task"])
        code, blocked = self.call("resume", *args, "request-1")
        self.assertEqual(code, 1, blocked)
        self.assertEqual(blocked["error_code"], "repair_limit_reached")
        code, later = self.call("resume", *args, "request-2")
        self.assertEqual(code, 0, later)
        self.assertEqual(later["repair_round"], 1)

    def test_readonly_contract_and_review_validation(self):
        code, value = self.call("run", *self.scope, "--prompt", "任务模式：只读\n- REQ-1 审查",
                                env={"TEST_CODEX_EDIT": "1"})
        self.assertEqual(code, 1, value)
        self.assertEqual(value["error_code"], "readonly_task_changed_files")
        code, value = self.call("review", *self.scope, "--uncommitted", "--prompt", "用中文审查")
        self.assertEqual(value["error_code"], "conflicting_review_args")
        self.assertEqual(code, 1)
        code, value = self.call("review", *self.scope, "--uncommitted", "--base", "main")
        self.assertEqual(code, 1)
        self.assertEqual(value["error_code"], "invalid_arguments")
        code, value = self.call("review", *self.scope, "--uncommitted", env={"TEST_CODEX_REPORT": "已审查"})
        self.assertEqual(code, 0, value)
        self.assertEqual(value["review_text"], "已审查")
        self.assertEqual(value["sandbox"], "read-only")

    def test_timeout_captures_live_output_and_kills_process_group(self):
        child_path = self.tmp / "child-pid"
        argv = self.bridge_command("run", *self.scope, "--timeout", "2", "--prompt", "等待")
        with subprocess.Popen(argv, env={**self.env, "TEST_CODEX_TIMEOUT": str(child_path)}, cwd=self.tmp,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
            deadline = time.monotonic() + 1.6
            while time.monotonic() < deadline:
                if child_path.exists() and list((self.state / "runs").glob("*/events.jsonl")):
                    break
                time.sleep(0.02)
            self.assertTrue(child_path.exists())
            path = next((self.state / "runs").glob("*/events.jsonl"))
            self.assertIn("thread.started", path.read_text())
            self.assertIsNone(process.poll())
            stdout, stderr = process.communicate(timeout=8)
        self.assertEqual(process.returncode, 1, stderr)
        timeout = json.loads(stdout)
        self.assertEqual(timeout["error_code"], "codex_timeout")
        self.assertEqual(timeout["details"]["session_id"], "fixture-session")
        self.assertGreater(timeout["details"]["event_stats"]["event_count"], 1)
        self.assertIn("stderr 已收到", (path.parent / "stderr.log").read_text())
        pid = child_path.read_text().strip()
        ps = subprocess.run(["ps", "-o", "stat=", "-p", pid], capture_output=True, text=True, check=False)
        self.assertTrue(not ps.stdout.strip() or ps.stdout.lstrip().startswith("Z"), ps.stdout)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)


class StateTests(TempProject):
    def test_simultaneous_processes_and_corrupt_index_recovery(self):
        procs = [
            subprocess.Popen(self.bridge_command("run", *self.scope, "--prompt", "并发执行"),
                             env={**self.env, "TEST_CODEX_ID": f"parallel-{i}"},
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for i in range(5)
        ]
        for proc in procs:
            stdout, stderr = proc.communicate(timeout=15)
            self.assertEqual(proc.returncode, 0, stdout + stderr)
        index = self.state / "sessions.json"
        self.assertEqual(len(json.loads(index.read_text())[str(self.repo)]), 5)
        self.assertEqual(stat.S_IMODE(index.stat().st_mode), 0o600)
        index.write_text("{corrupt")
        code, result = self.call("sessions", *self.scope)
        self.assertEqual(code, 0, result)
        self.assertTrue(result["warnings"])
        self.assertEqual(index.read_text(), "{corrupt")
        code, blocked = self.call("resume", *self.scope, "--session-id", "parallel-1", "--prompt", "继续")
        self.assertEqual(code, 1, blocked)
        self.assertEqual(blocked["error_code"], "session_index_unhealthy")
        code, recovered = self.run_task()
        self.assertEqual(code, 0, recovered)
        backups = list(self.state.glob("sessions.json.corrupt.*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), "{corrupt")

    def test_pruning_respects_newest_age_and_active_lock(self):
        now = time.time()
        warnings = []
        with mock.patch.dict(os.environ, {"CODEX_DELEGATOR_STATE_DIR": str(self.state)}, clear=False):
            with run_directory("run", warnings) as (_, active):
                runs = active.parent
                old = now - RUN_MAX_AGE - 3600
                os.utime(active, (old - 30, old - 30))
                stale = []
                for index in range(52):
                    directory = runs / f"20100101-000000-run-{index:08x}"
                    directory.mkdir()
                    os.utime(directory, (old + index, old + index))
                    stale.append(directory)
                recent = runs / "20100101-000000-run-aaaaaaaa"
                recent.mkdir()
                with run_directory("resume", warnings):
                    self.assertTrue(active.exists())
                    self.assertTrue(recent.exists())
                    self.assertFalse(stale[0].exists())
                    self.assertTrue(stale[-1].exists())
                    self.assertEqual(warnings, [])


class PureTests(unittest.TestCase):
    def test_strict_schema_all_properties_and_unique_requirement_id(self):
        def walk(node):
            if node["type"] == "object":
                self.assertFalse(node["additionalProperties"])
                self.assertEqual(set(node["required"]), set(node["properties"]))
                for child in node["properties"].values():
                    walk(child)
            elif node["type"] == "array":
                walk(node["items"])
        walk(SCHEMA)
        self.assertEqual(bridge.validate_report(REPORT, SCHEMA), [])
        without_id = {**REPORT, "requirements_checklist": [{"item": "需求", "status": "done", "evidence": "证据"}]}
        self.assertIn("$.requirements_checklist[0].id 缺失", bridge.validate_report(without_id, SCHEMA))

    def test_argument_and_prompt_validation(self):
        for path, code in (("relative/path", "cwd_not_absolute"), (None, "missing_cwd")):
            with self.assertRaises(bridge.BridgeError) as error:
                bridge.validate_cwd(path)
            self.assertEqual(error.exception.code, code)
        self.assertEqual(bridge.wrap_prompt("raw", is_resume=False, sandbox="full", raw_mode=True), "raw")
        self.assertIn("中文", bridge.wrap_prompt("原文", is_resume=False, sandbox="full", raw_mode=False))
        self.assertTrue(bridge.is_readonly_contract("1. **权限说明**：当前为只读审查/调研模式。"))
        with self.assertRaises(bridge.BridgeError):
            bridge.read_prompt_text(None, "")
        with self.assertRaises(bridge.BridgeError):
            bridge.build_parser().parse_args(["run", "--cwd", "/", "--timeout", "0"])

    def test_jsonl_ignores_nested_incorrect_id_and_partial_commands(self):
        parts = [
            {"type": "item.started", "item": {"type": "command_execution", "session_id": "unrelated"}},
            {"type": "thread.started", "thread_id": "actual"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "最终内容"}},
        ]
        value = bridge.parse_codex_jsonl("broken\n" + "\n".join(map(json.dumps, parts)))
        self.assertEqual(value["session_id"], "actual")
        self.assertEqual(value["malformed_line_count"], 1)
        self.assertEqual(value["command_event_count"], 0)
        self.assertEqual(value["last_agent_message"], "最终内容")


class InstallerTests(unittest.TestCase):
    def setUp(self):
        owner = tempfile.TemporaryDirectory(prefix="agents-extension-installer-")
        self.addCleanup(owner.cleanup)
        self.tmp = Path(owner.name).resolve()
        self.antigravity = self.tmp / "配置 有空格"
        self.native = self.tmp / "native"
        self.market = self.tmp / "market"
        self.cache = self.tmp / "bridge-cache"
        self.target = self.antigravity / "plugins/codex-delegator"

    def node(self, *args, env=None, installer=NODE_INSTALLER):
        return subprocess.run(["node", str(installer), *args, "--antigravity-home", str(self.antigravity),
                               "--codex-home", str(self.native), "--marketplace-root", str(self.market)],
                              env={**os.environ, "CODEX_DELEGATOR_STATE_DIR": str(self.cache), **(env or {})},
                              text=True, capture_output=True, timeout=15)

    def test_install_update_and_uninstall_keep_caches(self):
        preview = self.node("install", "codex-delegator", "--dry-run")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertNotIn("Installed:", preview.stdout)
        self.assertFalse(self.antigravity.exists())
        for _ in range(2):
            installed = self.node("install", "all")
            self.assertEqual(installed.returncode, 0, installed.stderr)
            self.assertTrue((self.target / "skills/codex-delegator/scripts/session_store.py").is_file())
        self.cache.mkdir()
        (self.native / "sessions").mkdir()
        uninstall = self.node("uninstall", "all")
        self.assertEqual(uninstall.returncode, 0, uninstall.stderr)
        self.assertFalse(self.target.exists())
        self.assertEqual(json.loads((self.market / "marketplace.json").read_text())["plugins"], [])
        self.assertTrue(self.cache.is_dir())
        self.assertTrue((self.native / "sessions").is_dir())

    def test_empty_unknown_and_alias_overlap_rejected(self):
        for args, phrase in ((("install", "all", "--bogus"), "Unknown option"),
                             (("install", "all", "phantom"), "Unknown item"),
                             (("install", "codex-delegator", "--antigravity-home="), "non-empty path"),
                             (("uninstall",), "requires all")):
            with self.subTest(args=args):
                result = self.node(*args)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(phrase, result.stderr)
        plugins = self.antigravity / "plugins"
        plugins.mkdir(parents=True)
        self.target.symlink_to(REPO_ROOT / "codex-delegator", target_is_directory=True)
        result = self.node("install", "codex-delegator")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertTrue(self.target.is_symlink())

    def test_rollback_on_failed_publish_keeps_previous_install_and_catalog(self):
        self.assertEqual(self.node("install", "all").returncode, 0)
        marker = self.target / "previous-only.txt"
        marker.write_text("previous version")
        marketplace = self.market / "marketplace.json"
        before = marketplace.read_bytes()
        fault = self.tmp / "injected-rename-failure.cjs"
        fault.write_text(textwrap.dedent("""
            const fs = require("node:fs");
            const path = require("node:path");
            const rename = fs.renameSync;
            fs.renameSync = (from, to) => {
              if (path.basename(from) === "next" && to.endsWith("marketplace.json")) {
                throw new Error("simulated failure publishing staged catalog");
              }
              return rename(from, to);
            };
        """))
        result = self.node("install", "all", env={"NODE_OPTIONS": f"--require={fault}"})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("simulated failure", result.stderr)
        self.assertEqual(marker.read_text(), "previous version")
        self.assertEqual(marketplace.read_bytes(), before)
        self.assertFalse(list(self.tmp.rglob("*.agents-extension-lock")))
        self.assertFalse(list(self.tmp.rglob(".agents-extension-*")))


if __name__ == "__main__":
    unittest.main()
