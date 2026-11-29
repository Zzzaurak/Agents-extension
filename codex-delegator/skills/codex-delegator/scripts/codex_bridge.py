#!/usr/bin/env python3
"""Antigravity bridge to the official local Codex CLI."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:
    tomllib = None

# The bridge may be launched from a checkout or a read-only plugin directory.
sys.dont_write_bytecode = True

from codex_process import MAX_TEXT, parse_codex_jsonl, run_streaming
from git_evidence import GitError, capture_git_snapshot, common_git_dir, compute_git_delta, git_root, switch_branch
from session_store import (
    codex_home, load_sessions_index, native_sessions, record_session, reserve_repair_round, run_directory,
    session_messages, sort_sessions, state_root, write_private,
)

DEFAULT_TIMEOUT_SEC = 1800
DEFAULT_SCHEMA_PATH = Path(__file__).resolve().parent.parent / "resources" / "codex_report.schema.json"
VALID_SANDBOXES = ("full", "workspace-write", "read-only")
REQUIREMENT_ID = re.compile(r"REQ-[1-9][0-9]*\Z")
OPERATION_ERRORS = (OSError, ValueError, RuntimeError, RecursionError, subprocess.SubprocessError, GitError)


@dataclass
class BridgeError(Exception):
    code: str
    message: str
    suggestion: str | None = None
    details: dict[str, Any] | None = None

    def to_payload(self):
        payload = {"ok": False, "error_code": self.code, "error_message": self.message}
        if self.suggestion:
            payload["suggestion"] = self.suggestion
        if self.details is not None:
            payload["details"] = self.details
        return payload


class BridgeParser(argparse.ArgumentParser):
    def error(self, message):
        raise BridgeError("invalid_arguments", f"命令参数无效: {message}")


def find_codex_binary():
    path = shutil.which("codex")
    if not path:
        raise BridgeError("codex_not_found", "未在 PATH 找到 codex。", "请安装或更新官方 Codex CLI，并检查 Antigravity 的 PATH。")
    return str(Path(path).absolute())


def validate_cwd(raw_cwd):
    if not raw_cwd or not raw_cwd.strip():
        raise BridgeError("missing_cwd", "必须提供当前项目的绝对路径 --cwd。")
    candidate = Path(raw_cwd).expanduser()
    if not candidate.is_absolute():
        raise BridgeError("cwd_not_absolute", f"--cwd 必须是绝对路径: {raw_cwd}")
    resolved = candidate.resolve()
    if not resolved.is_dir():
        raise BridgeError("cwd_not_found", f"工作目录不存在或不是目录: {resolved}")
    return resolved


def resolve_existing_paths(raw_paths, cwd, *, expect_dir):
    paths = []
    for raw in raw_paths:
        if not raw.strip():
            raise BridgeError("invalid_path", "图片或附加目录路径不能为空。")
        resolved = (cwd / Path(raw).expanduser()).resolve()
        exists = resolved.is_dir() if expect_dir else resolved.is_file()
        if not exists or not os.access(resolved, os.R_OK):
            raise BridgeError("dir_not_found" if expect_dir else "file_not_found", f"路径不存在、类型错误或不可读: {resolved}")
        paths.append(resolved)
    return paths


def read_prompt_text(prompt, prompt_file, *, cwd=None):
    if prompt_file is not None and not prompt_file.strip():
        raise BridgeError("invalid_prompt_file", "--prompt-file 不能为空。")
    if prompt_file == "-":
        text = sys.stdin.read()
    elif prompt_file:
        path = (cwd or Path.cwd()) / Path(prompt_file).expanduser()
        if not path.is_file():
            raise BridgeError("prompt_file_not_found", f"提示词文件不存在: {path}")
        text = path.read_text(encoding="utf-8")
    elif prompt is not None:
        text = prompt
    else:
        if sys.stdin.isatty():
            raise BridgeError("missing_prompt", "请通过 --prompt、--prompt-file 或标准输入提供提示词。")
        text = sys.stdin.read()
    if not text.strip():
        raise BridgeError("empty_prompt", "任务提示词不能为空。")
    return text


def is_readonly_contract(prompt):
    return bool(re.search(
        r"(?m)^[ \t]*(?:[-*]|\d+\.)?[ \t]*(?:\*\*)?(?:任务模式|权限级别|权限说明)(?:\*\*)?"
        r"[ \t]*[:：][ \t]*(?:当前为)?只读(?:审查|调研|排查|分析)?(?:模式)?(?:[\s/。，、；：]|$)",
        prompt,
    ))


def wrap_prompt(raw_prompt, *, is_resume, sandbox, raw_mode, readonly_task=False, requirements=(), required_commands=()):
    readonly = readonly_task or sandbox == "read-only"
    if raw_mode and not readonly and not requirements and not required_commands:
        return raw_prompt
    rules = []
    if not raw_mode:
        rules.append("用中文完成并按 Schema 汇报，保留路径、符号和命令原文。按契约逐项验收，如实记录运行结果和未验证项。严禁留下 `TODO`、占位实现或伪造证据。")
    if requirements:
        rules.append("逐项使用验收编号: " + "、".join(requirements) + "。保留原编号及未完成原因。")
    if required_commands:
        rules.append("按任务权限实际运行以下必验命令，并记录命令与退出码:\n" +
                     "\n".join(f"- {command}" for command in required_commands))
    if readonly:
        rules.append("本轮为只读任务。禁止创建、修改、删除项目或其他用户文件，也不得提交、暂存或切换分支。只能使用不会写入的检查命令。")
    if is_resume:
        rules.append("仅处理本轮契约，已有历史只用作上下文。")
    return "\n".join(rules) + "\n\n" + raw_prompt


def _help_probe(codex_bin, argv):
    try:
        result = subprocess.run([codex_bin, *argv], capture_output=True, text=True, encoding="utf-8",
                                errors="replace", timeout=10, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": str(exc), "text": ""}
    return {"ok": result.returncode == 0, "exit_code": result.returncode,
            "text": result.stdout.strip(), "error": result.stderr.strip()[-1000:]}


def cli_capabilities(codex_bin, *, status=False):
    commands = {"exec": ["exec", "--help"], "exec_resume": ["exec", "resume", "--help"],
                "exec_review": ["exec", "review", "--help"]}
    if status:
        commands["interactive_resume"] = ["resume", "--help"]
    result = {}
    for kind, argv in commands.items():
        probe = _help_probe(codex_bin, argv)
        flags = sorted(set(re.findall(r"(?m)^[ \t]*(?:-[A-Za-z][^,\n]*,[ \t]*)?(--[a-z][a-z0-9-]+)\b", probe.pop("text"))))
        result[kind] = {**probe, "flags": flags}
    return result


def build_codex_argv(*, codex_bin, cwd, sandbox, schema_path, last_message_path, is_git_repo,
                     is_resume=False, session_id=None, use_last=False, model=None, reasoning=None,
                     images=None, add_dirs=None, worktree=False, capabilities=None):
    flags = set(capabilities["exec"]["flags"]) if capabilities else None
    specific = set(capabilities["exec_resume" if is_resume else "exec"]["flags"]) if capabilities else None
    def require(flag, supported):
        if supported is not None and flag not in supported:
            raise BridgeError("codex_capability_missing", f"本机 Codex CLI 未公布所需参数 {flag}。", "请检查 status 的能力探测或更新官方 CLI。")

    argv = [codex_bin, "exec"]
    if is_resume:
        argv.append("resume")
    else:
        require("--cd", flags)
        argv.extend(["-C", str(cwd)])
    if sandbox == "full":
        require("--dangerously-bypass-approvals-and-sandbox", specific)
        argv.append("--dangerously-bypass-approvals-and-sandbox")
    elif sandbox in ("read-only", "workspace-write"):
        if not is_resume and (flags is None or "--sandbox" in flags):
            argv.extend(["-s", sandbox])
        else:
            argv.extend(["-c", f'sandbox_mode="{sandbox}"'])
        if not is_resume and sandbox == "workspace-write" and (flags is None or "--approve-for-me" in flags):
            argv.append("--approve-for-me")
        else:
            argv.extend(["-c", 'approval_policy="never"'])
    else:
        raise BridgeError("invalid_sandbox", f"不支持的沙箱模式: {sandbox}")
    if model:
        argv.extend(["-m", model])
    if reasoning:
        argv.extend(["-c", f"model_reasoning_effort={json.dumps(reasoning)}"])
    for image in images or ():
        require("--image", specific)
        argv.extend(["-i", str(image)])
    for directory in add_dirs or ():
        require("--add-dir", specific)
        argv.extend(["--add-dir", str(directory)])
    if worktree:
        if is_resume:
            raise BridgeError("invalid_worktree_flags", "codex exec resume 不支持 --worktree。")
        require("--worktree", flags)
        argv.append("--worktree")
    if not is_git_repo:
        require("--skip-git-repo-check", specific)
        argv.append("--skip-git-repo-check")
    for flag in ("--json", "--output-schema", "--output-last-message"):
        require(flag, specific)
    argv.extend(["--json", "--output-schema", str(schema_path), "-o", str(last_message_path)])
    if is_resume:
        if session_id:
            argv.extend(["--", session_id])
        elif use_last:
            require("--last", specific)
            argv.append("--last")
        else:
            raise BridgeError("missing_session_id", "resume 需要指定会话。")
    argv.append("-")
    return argv


def validate_report(value, schema, location="$"):
    kind = schema.get("type")
    types = {"object": dict, "array": list, "string": str, "integer": int}
    if kind not in types or type(value) is not types[kind]:
        return [f"{location} 应为 {kind}"]
    if "enum" in schema and value not in schema["enum"]:
        return [f"{location} 枚举值不合法"]
    errors = []
    if kind == "object":
        properties = schema["properties"]
        errors.extend(f"{location}.{key} 缺失" for key in schema.get("required", ()) if key not in value)
        errors.extend(f"{location}.{key} 不允许" for key in value if key not in properties and not schema.get("additionalProperties", True))
        for key in properties.keys() & value.keys():
            errors.extend(validate_report(value[key], properties[key], f"{location}.{key}"))
    elif kind == "array":
        for index, child in enumerate(value):
            errors.extend(validate_report(child, schema["items"], f"{location}[{index}]"))
    return errors


def command_body(value):
    if not isinstance(value, str):
        return None
    try:
        words = shlex.split(value)
    except ValueError:
        return value.strip()
    if len(words) == 3 and Path(words[0]).name in ("bash", "zsh", "sh") and words[1] in ("-c", "-lc"):
        return words[2].strip()
    return value.strip()


def _unique_fields(pairs):
    value = {}
    for key, field in pairs:
        if key in value:
            raise ValueError(f"重复的 JSON 字段: {key}")
        value[key] = field
    return value


def check_report(raw, schema, expected, parsed, required_commands=()):
    try:
        value = json.loads(raw, object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        return None, ["Codex 最终报告缺失或不是有效 JSON。"], []
    errors = validate_report(value, schema)
    if errors:
        return None, errors, []
    checklist = value["requirements_checklist"]
    ids = [row["id"] for row in checklist]
    if any(not REQUIREMENT_ID.fullmatch(item) for item in ids) or len(set(ids)) != len(ids):
        errors.append("验收编号格式无效或重复。")
    if expected and set(ids) != set(expected):
        errors.append(f"验收编号不符，缺少 {sorted(set(expected) - set(ids))}，额外 {sorted(set(ids) - set(expected))}。")
    if any(row["status"] == "done" and not row["evidence"].strip() for row in checklist):
        errors.append("已完成的验收项必须提供证据。")
    if any(Path(row["path"]).is_absolute() or not Path(row["path"]).parts or ".." in Path(row["path"]).parts
           for row in value["files_modified"]):
        errors.append("files_modified 必须使用项目内的相对文件路径。")
    if value["status"] == "completed" and (
        any(row["status"] != "done" for row in checklist)
        or any(row["exit_code"] for row in value["commands_run"])
        or value["omissions_or_risks"]
    ):
        errors.append("completed 报告与验收项、验证命令退出码或未完成事项冲突。")
    recorded = {(command_body(event["command"]), event["exit_code"]): event for event in parsed["commands"]
                if isinstance(event["command"], str) and type(event["exit_code"]) is int}
    command_checks = []
    confirmed = set()
    for row in value["commands_run"]:
        command = command_body(row["command"])
        event = recorded.get((command, row["exit_code"]))
        if event and row["exit_code"] == 0:
            confirmed.add(command)
        command_checks.append({
            "command": row["command"], "exit_code": row["exit_code"],
            "verification": "event_recorded" if event else "unverified",
            "event_id": event["id"] if event else None, "event_cwd": event["cwd"] if event else None,
        })
    for command in required_commands:
        if command_body(command) not in confirmed:
            errors.append(f"必跑命令缺少报告与成功完成事件的匹配证据: {command}")
    return value, errors, command_checks


def _git_snapshot(cwd, patch, warnings):
    try:
        return capture_git_snapshot(cwd, patch)
    except OPERATION_ERRORS as exc:
        warnings.append(f"Git 基线采集失败: {exc}")
        return {"is_git_repo": False, "available": False}


def _git_delta(cwd, baseline, run_dir, *, isolated, session_id, discovered_cwd, warnings):
    try:
        effective_cwd = cwd
        if isolated:
            candidates = [discovered_cwd]
            if session_id:
                candidates += [row.get("cwd") for row in native_sessions(session_id=session_id, warnings=warnings)]
            for value in candidates:
                if not isinstance(value, str) or not Path(value).is_absolute() or not Path(value).is_dir():
                    continue
                actual = Path(value).resolve()
                actual_root = git_root(actual)
                if actual_root and actual_root != git_root(cwd) and common_git_dir(actual) == common_git_dir(cwd):
                    effective_cwd = actual
                    break
            if effective_cwd == cwd:
                return {"is_git_repo": True, "available": False, "isolated_worktree": True,
                        "git_root": baseline.get("git_root"), "reason": "无法确认 Codex worktree 实际目录"}, None
        delta = compute_git_delta(effective_cwd, baseline, run_dir / "post.patch", checkout_isolated=isolated)
        return delta, effective_cwd
    except OPERATION_ERRORS as exc:
        warnings.append(f"Git 增量采集失败: {exc}")
        return {"is_git_repo": baseline["is_git_repo"], "available": False, "reason": str(exc)}, None


def _review_argv(codex_bin, args, last_message, capabilities, has_prompt):
    flags = capabilities["exec_review"]["flags"]
    if not {"--json", "--output-last-message"} <= set(flags):
        raise BridgeError("codex_capability_missing", "本机 Codex CLI 缺少原生 review JSONL 或最终消息接口。")
    argv = [codex_bin, "exec"]
    if "--sandbox" in capabilities["exec"]["flags"]:
        argv.extend(["-s", "read-only"])
    else:
        argv.extend(["-c", 'sandbox_mode="read-only"'])
    argv.extend(["review", "-c", 'approval_policy="never"', "--json", "-o", str(last_message)])
    for flag, value in (("--uncommitted", args.uncommitted), ("--base", args.base), ("--commit", args.commit),
                        ("--title", args.title), ("--model", args.model)):
        if value:
            if flag not in flags:
                raise BridgeError("codex_capability_missing", f"本机 Codex 代码审查不支持 {flag}。")
            argv.append(flag)
            if value is not True:
                argv.append(value)
    if args.reasoning:
        argv.extend(["-c", f"model_reasoning_effort={json.dumps(args.reasoning)}"])
    if has_prompt:
        argv.append("-")
    return argv


def execute_codex_session(
    *, cwd, prompt_text, sandbox, is_resume, session_id=None, use_last=False, model=None, reasoning=None,
    images=None, add_dirs=None, worktree=False, timeout_sec=DEFAULT_TIMEOUT_SEC, raw_mode=False, title_hint="",
    readonly_task=False, requirements=(), task_id=None, execution_cwd=None, review_args=None, branch=None,
    create_branch=False, repair_request_id=None, required_commands=(),
):
    codex_bin = find_codex_binary()
    capabilities = cli_capabilities(codex_bin)
    readonly_task = readonly_task or sandbox == "read-only"
    execution_cwd = execution_cwd or cwd
    if state_root() == codex_home() or state_root().is_relative_to(codex_home()):
        raise BridgeError("invalid_state_dir", "桥接缓存目录不能位于 Codex 原生存储内。")
    if state_root() == execution_cwd or execution_cwd.is_relative_to(state_root()):
        raise BridgeError("invalid_state_dir", "桥接缓存目录不能是当前项目目录或其父目录。")
    root = git_root(execution_cwd)
    if (root and state_root().is_relative_to(root)) or state_root().is_relative_to(execution_cwd):
        raise BridgeError("invalid_state_dir", "桥接缓存应放在工作区外，避免污染 Git 基线。")
    if (review_args or branch or worktree) and not root:
        raise BridgeError("not_a_git_repo", "分支切换、worktree 和原生 review 需要 Git 仓库。")
    if worktree and (is_resume or branch or readonly_task):
        raise BridgeError("invalid_worktree_flags", "--worktree 只用于新的可写任务，且不能与 --branch 混用。")
    if not review_args and readonly_task and add_dirs:
        raise BridgeError("readonly_extra_dirs", "只读任务不能声明额外可写目录。")
    action = "review" if review_args else "resume" if is_resume else "run"
    warnings = []
    schema = None if review_args else json.loads(DEFAULT_SCHEMA_PATH.read_text(encoding="utf-8"))
    prompt = None if prompt_text is None else wrap_prompt(
        prompt_text, is_resume=is_resume, sandbox=sandbox, raw_mode=raw_mode,
        readonly_task=readonly_task, requirements=requirements, required_commands=required_commands,
    )
    with run_directory(action, warnings) as (run_id, run_dir):
        last_message = run_dir / "last_message.txt"
        if review_args:
            argv = _review_argv(codex_bin, review_args, last_message, capabilities, prompt is not None)
        else:
            argv = build_codex_argv(
                codex_bin=codex_bin, cwd=execution_cwd, sandbox=sandbox, schema_path=DEFAULT_SCHEMA_PATH,
                last_message_path=last_message, is_git_repo=root is not None, is_resume=is_resume,
                session_id=session_id, use_last=use_last, model=model, reasoning=reasoning, images=images,
                add_dirs=add_dirs, worktree=worktree, capabilities=capabilities,
            )
        if branch:
            try:
                switch_branch(execution_cwd, branch, create_branch)
            except OPERATION_ERRORS as exc:
                raise BridgeError("git_switch_failed", f"无法切换到分支 {branch}: {exc}",
                                  "请先检查当前分支及未提交改动。桥接器不会强制切换。") from exc
        if prompt is not None:
            write_private(run_dir / "prompt.txt", prompt)
        write_private(last_message, "")
        baseline = _git_snapshot(execution_cwd, run_dir / "baseline.patch", warnings)
        if baseline.get("available") is False and readonly_task and root:
            raise BridgeError("git_baseline_failed", "无法建立 Git 基线，已停止只读委派。", details={"warnings": warnings})
        if add_dirs:
            warnings.append("git_delta 只覆盖项目 Git 工作树，额外目录需单独验收。")
        if readonly_task and sandbox == "full":
            warnings.append("只读契约在 full 权限中运行，Git 检查只能事后发现其覆盖范围内的改动。")
        repair_round = None
        if repair_request_id:
            try:
                repair_round = reserve_repair_round(cwd, repair_request_id)
            except OPERATION_ERRORS as exc:
                raise BridgeError("repair_counter_unavailable", f"无法确认追改轮次: {exc}") from exc
            if repair_round is None:
                raise BridgeError("repair_limit_reached", "该用户请求已使用两轮自动追改。")
        try:
            outcome = run_streaming(argv, cwd=execution_cwd, prompt=prompt, run_dir=run_dir, timeout=timeout_sec)
        except OSError as exc:
            raise BridgeError("codex_start_failed", f"无法启动 Codex 或打开日志: {exc}",
                              details={"run_id": run_id, "run_dir": str(run_dir)}) from exc
        parsed = outcome["parsed_events"]
        resolved_id = parsed["session_id"] or session_id
        warnings.extend(outcome["problems"])
        if outcome["stderr_tail"]:
            warnings.append(f"stderr: {outcome['stderr_tail'][-1500:]}")
        try:
            fd = os.open(last_message, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, encoding="utf-8", errors="replace") as stream:
                os.fchmod(stream.fileno(), 0o600)
                raw = (stream.read(2_000_001) or parsed["last_agent_message"]).strip()
        except OSError as exc:
            warnings.append(f"最终消息文件不可读: {exc}")
            raw = parsed["last_agent_message"]
        issues = list(outcome["problems"])
        report, command_checks = None, []
        if schema is not None:
            report, protocol_issues, command_checks = check_report(raw, schema, requirements, parsed, required_commands)
            issues.extend(protocol_issues)
            if readonly_task and report and report["files_modified"]:
                issues.append("只读任务却在报告中声明修改了项目文件。")
        elif not raw:
            issues.append("原生审查未产生最终消息。")
        delta, effective_cwd = _git_delta(execution_cwd, baseline, run_dir, isolated=worktree, session_id=resolved_id,
                                          discovered_cwd=parsed["effective_cwd"], warnings=warnings)
        changed = any(delta.get(key) for key in ("newly_created", "newly_modified", "newly_deleted", "head_changed")) or (
            delta.get("available") and delta.get("branch_before") != delta.get("branch_after"))
        error = None
        if outcome["timed_out"]:
            error = ("codex_timeout", f"Codex 在 {timeout_sec} 秒内未结束，已回收进程组。")
        elif outcome["exit_code"] != 0 or parsed["failed"]:
            error = ("codex_review_failed" if review_args else "codex_exec_failed", "Codex 执行失败，请检查 JSONL 终态和 stderr。")
        elif session_id and parsed["session_id"] and session_id != parsed["session_id"]:
            error = ("codex_session_mismatch", "Codex 返回的原生会话 ID 与请求不一致。")
        elif readonly_task and changed:
            error = ("readonly_task_changed_files", "只读任务产生了 Git 变更。已保留证据，未自动回滚。")
        elif readonly_task and root and not delta.get("available"):
            error = ("readonly_task_unverified", "只读任务的 Git 增量不可验证。")
        elif issues or not parsed["completed"]:
            error = ("codex_protocol_error", "Codex 未产出可验证的最终结果。")
        elif report and report["status"] != "completed":
            error = ("codex_task_incomplete", f"Codex 报告任务状态为 {report['status']}。")
        if readonly_task and not root:
            warnings.append("当前目录没有 Git 仓库，无法通过 git_delta 验证只读行为。")
        if readonly_task and changed and error and error[0] != "readonly_task_changed_files":
            warnings.append("只读任务还产生了 Git 变更，见 git_delta。")
        payload = {
            "ok": error is None, "action": action, "run_id": run_id, "run_dir": str(run_dir), "cwd": str(cwd),
            "effective_cwd": str(effective_cwd) if effective_cwd else None,
            "codex_binary": codex_bin, "native_codex_session": bool(resolved_id), "session_id": resolved_id,
            "sandbox": sandbox, "readonly_task": readonly_task, "repair_round": repair_round,
            "exit_code": outcome["exit_code"],
            "elapsed_sec": outcome["elapsed_sec"],
            "event_stats": {**{key: value for key, value in parsed.items() if key != "last_agent_message"},
                            "commands": parsed["commands"][-200:]},
            "structured_report": report, "verification_issues": issues[:100], "command_checks": command_checks,
            "git_delta": delta, "warnings": warnings,
        }
        if review_args or report is None:
            field = "review_text" if review_args else "raw_last_message"
            payload[field] = raw[:MAX_TEXT]
            payload[field + "_truncated"] = len(raw) > MAX_TEXT
        if parsed["session_id"] and (not session_id or resolved_id == session_id):
            try:
                record_session(cwd, {
                    "session_id": resolved_id, "cwd": str(cwd), "effective_cwd": payload["effective_cwd"],
                    "title": (title_hint or (report or {}).get("summary") or prompt_text or "代码审查").splitlines()[0][:160],
                    "task_id": task_id, "sandbox": sandbox, "readonly_task": readonly_task, "model": model,
                    "last_status": report["status"] if error and error[0] == "codex_task_incomplete"
                    else "failed" if error else "completed", "last_run_id": run_id,
                }, warnings)
            except OPERATION_ERRORS as exc:
                warnings.append(f"登记会话失败: {exc}")
        try:
            write_private(run_dir / "result.json", json.dumps(payload, ensure_ascii=True, indent=2) + "\n")
        except OSError as exc:
            warnings.append(f"结果缓存写入失败: {exc}")
        if error:
            raise BridgeError(*error, "可查看 run_dir 内事件、错误日志和会话 ID。", payload)
        return payload


def project_sessions(cwd, warnings):
    root = None
    if cwd:
        try:
            root = git_root(cwd)
        except OPERATION_ERRORS as exc:
            warnings.append(f"无法识别 Git 根目录: {exc}")
    index = load_sessions_index(warnings)
    local = []
    for key, entries in index.items():
        if cwd is None or key == str(cwd) or (root and Path(key).is_relative_to(root)):
            local.extend(entries)
    native = native_sessions(cwd=cwd, git_root=root, warnings=warnings)
    by_id = {row["session_id"]: row for row in native}
    for row in reversed(sort_sessions(local)):
        session_id = row["session_id"]
        original = by_id.get(session_id, {})
        by_id[session_id] = {**row, **original, "bridge": True, "native_cwd": original.get("cwd"),
                             "title": original.get("title") or row.get("title")}
    return index, native, sort_sessions(by_id.values())


def cmd_status(args):
    cwd = validate_cwd(args.cwd) if args.cwd else None
    warnings = []
    _, native, sessions = project_sessions(cwd, warnings)
    config = codex_home() / "config.toml"
    config_summary = {"codex_home": str(config.parent), "config_exists": config.exists()}
    if tomllib and config_summary["config_exists"]:
        try:
            value = tomllib.loads(config.read_text(encoding="utf-8"))
            config_summary.update({key: value[key] for key in ("model", "model_reasoning_effort", "approval_policy",
                                   "sandbox_mode", "service_tier", "default_permissions") if key in value})
        except (OSError, ValueError) as exc:
            warnings.append(f"Codex 配置不可读: {exc}")
    binary = shutil.which("codex")
    version = _help_probe(binary, ["--version"]) if binary else {}
    login = _help_probe(binary, ["login", "status"]) if binary else {}
    capabilities = cli_capabilities(binary, status=True) if binary else {}
    schema_exists = DEFAULT_SCHEMA_PATH.is_file()
    return {
        "ok": bool(version.get("ok") and capabilities["exec"]["ok"] and schema_exists),
        "codex_binary": binary, "codex_version": version.get("text") or None,
        "login_status": login.get("text") or login.get("error") or None,
        "login_ok": login.get("ok", False), "capabilities": capabilities,
        "native_codex_mode": {"uses_ephemeral": False, "bridge_injected_proxy": False,
                              "openai_base_url_env_set": bool(os.environ.get("OPENAI_BASE_URL")),
                              "environment_overrides_present": [key for key in
                                  ("OPENAI_BASE_URL", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                                   "http_proxy", "https_proxy", "all_proxy") if os.environ.get(key)]},
        "config_summary": config_summary, "schema_path": str(DEFAULT_SCHEMA_PATH), "schema_exists": schema_exists,
        "state_dir": str(state_root()),
        "native_sessions": native, "sessions": sessions, "latest_session_for_cwd": sessions[0] if cwd and sessions else None,
        "bridge_index_warnings": warnings,
    }


def cmd_sessions(args):
    cwd = validate_cwd(args.cwd) if args.cwd else None
    warnings = []
    index, native, sessions = project_sessions(cwd, warnings)
    return {"ok": True, "cwd": str(cwd) if cwd else None, "sessions": sessions,
            "native_sessions": native, "sessions_by_cwd": index if cwd is None else None, "warnings": warnings}


def cmd_read_session(args):
    if args.latest != bool(args.cwd) or args.latest == bool(args.session_id):
        raise BridgeError("invalid_read_session_target", "请指定 --session-id，或同时指定 --cwd 与 --latest。")
    warnings = []
    if args.latest:
        cwd = validate_cwd(args.cwd)
        _, _, sessions = project_sessions(cwd, warnings)
    else:
        sessions = native_sessions(session_id=args.session_id, warnings=warnings)
    if not sessions:
        raise BridgeError("session_not_found", "找不到指定的 Codex 会话。", details={"warnings": warnings})
    session = sessions[0]
    try:
        messages = session_messages(session, args.limit)
    except OPERATION_ERRORS as exc:
        raise BridgeError("session_transcript_unavailable", str(exc), details={"warnings": warnings}) from exc
    return {"ok": True, "session": session, "messages": messages, "warnings": warnings}


def _common_run_kwargs(args, cwd, prompt_text):
    ids = args.requirement_id or re.findall(r"(?m)^\s*(?:[-*]\s+)?(?:\d+\.\s+)?(?:\*\*|\x60)?(REQ-[1-9][0-9]*)\b", prompt_text)
    if any(not REQUIREMENT_ID.fullmatch(item) for item in ids) or len(set(ids)) != len(ids):
        raise BridgeError("invalid_requirements", "需求编号必须是互不重复的 REQ-正整数。")
    if any(not command.strip() for command in args.require_command):
        raise BridgeError("invalid_required_command", "必跑命令不能为空。")
    return {
        "cwd": cwd, "prompt_text": prompt_text, "model": args.model, "reasoning": args.reasoning,
        "images": resolve_existing_paths(args.image, cwd, expect_dir=False), "timeout_sec": args.timeout,
        "raw_mode": args.raw_prompt, "title_hint": args.title or "", "requirements": ids,
        "required_commands": args.require_command,
        "readonly_task": args.readonly_task or is_readonly_contract(prompt_text), "task_id": args.task_id,
        "branch": args.branch, "create_branch": args.create_branch,
    }


def cmd_run(args):
    cwd = validate_cwd(args.cwd)
    prompt = read_prompt_text(args.prompt, args.prompt_file, cwd=cwd)
    return execute_codex_session(**_common_run_kwargs(args, cwd, prompt), sandbox=args.sandbox or "full", is_resume=False,
                                 add_dirs=resolve_existing_paths(args.add_dir, cwd, expect_dir=True), worktree=args.worktree)


def _compatible_checkout(cwd, other):
    if not isinstance(other, str) or not Path(other).is_absolute():
        return None
    actual = Path(other).resolve()
    if actual == cwd:
        return actual
    if actual.is_dir() and git_root(cwd) and git_root(actual) and common_git_dir(cwd) == common_git_dir(actual):
        return actual
    return None


def cmd_resume(args):
    cwd = validate_cwd(args.cwd)
    prompt = read_prompt_text(args.prompt, args.prompt_file, cwd=cwd)
    options = _common_run_kwargs(args, cwd, prompt)
    warnings = []
    index, _, sessions = project_sessions(cwd, warnings)
    session_id = args.session_id
    if session_id is not None and (not session_id.strip() or session_id.startswith("-")):
        raise BridgeError("invalid_session_id", "会话 ID 不能为空或以 '-' 开头。")
    if args.repair_request_id is not None and (
        not session_id or not args.repair_request_id.strip() or len(args.repair_request_id) > 200 or args.branch
    ):
        raise BridgeError("invalid_repair_request", "自动追改需要明确会话 ID、1 到 200 字符的请求标识，且不能切换分支。")
    if not session_id:
        if args.task_id:
            sessions = [row for row in sessions if row.get("task_id") == args.task_id]
        if not sessions:
            raise BridgeError("session_not_found", "当前项目没有可匹配的原生或桥接会话。",
                              "用 status 查看候选，或用 run 启动新会话。", {"warnings": warnings})
        session_id = sessions[0]["session_id"]
    entries = sort_sessions(row for records in index.values() for row in records if row["session_id"] == session_id)
    previous = entries[0] if entries else {}
    recorded_cwd = previous.get("cwd") or next((key for key, rows in index.items()
                                                if any(row["session_id"] == session_id for row in rows)), None)
    pinned = next((row for row in sessions if row["session_id"] == session_id), {})
    if not pinned:
        candidates = native_sessions(session_id=session_id, warnings=warnings)
        pinned = candidates[0] if candidates else {}
    target_cwd = pinned.get("native_cwd") or pinned.get("cwd") or recorded_cwd
    if target_cwd and not _compatible_checkout(cwd, target_cwd):
        raise BridgeError("session_project_mismatch", "会话属于另一个项目或已不可用的工作目录。",
                          "请使用正确的项目路径。", {"warnings": warnings})
    if args.task_id and previous.get("task_id") and previous["task_id"] != args.task_id:
        raise BridgeError("session_task_mismatch", "会话与提供的任务标识不一致。")
    actual = _compatible_checkout(cwd, previous.get("effective_cwd")) or _compatible_checkout(cwd, target_cwd) or cwd
    inherited = previous.get("sandbox")
    if args.sandbox is None and any("桥接会话索引不可读" in warning for warning in warnings):
        raise BridgeError("session_index_unhealthy", "会话索引不可读，无法确定此前权限。请明确指定 --sandbox。",
                          details={"warnings": warnings})
    sandbox = args.sandbox or (inherited if inherited in VALID_SANDBOXES else "full")
    options["readonly_task"] |= bool(previous.get("readonly_task"))
    options["title_hint"] = options["title_hint"] or previous.get("title") or pinned.get("title") or ""
    options["task_id"] = args.task_id or previous.get("task_id")
    return execute_codex_session(**options, sandbox=sandbox, is_resume=True, session_id=session_id,
                                 execution_cwd=actual, worktree=args.worktree, repair_request_id=args.repair_request_id)


def cmd_review(args):
    cwd = validate_cwd(args.cwd)
    has_prompt = args.prompt is not None or args.prompt_file is not None
    if (args.uncommitted or args.base is not None or args.commit is not None) and has_prompt:
        raise BridgeError("conflicting_review_args", "原生审查范围不能与自定义提示词混用。",
                          "需要中文结构化定制审查时使用 run --readonly-task。")
    if args.title is not None and not args.commit:
        raise BridgeError("invalid_review_title", "原生 review 的 --title 需要 --commit。")
    if any(value is not None and (not value.strip() or value.startswith("-")) for value in (args.base, args.commit)):
        raise BridgeError("invalid_review_ref", "审查分支或提交不能为空或以 '-' 开头。")
    prompt = read_prompt_text(args.prompt, args.prompt_file, cwd=cwd) if has_prompt else None
    return execute_codex_session(cwd=cwd, prompt_text=prompt, sandbox="read-only", is_resume=False, review_args=args,
                                 timeout_sec=args.timeout, branch=args.branch, create_branch=args.create_branch)


def positive_int(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("必须为正整数")
    return number


def build_parser():
    parser = BridgeParser(description="Antigravity 到本机 Codex CLI 的桥接器", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("status", "sessions"):
        commands.add_parser(name, allow_abbrev=False).add_argument("--cwd")
    reader = commands.add_parser("read-session", allow_abbrev=False)
    reader.add_argument("--session-id")
    reader.add_argument("--cwd")
    reader.add_argument("--latest", action="store_true")
    reader.add_argument("--limit", type=positive_int, default=8, help="返回最近消息条数，最多 40")
    for name in ("run", "resume", "review"):
        command = commands.add_parser(name, allow_abbrev=False)
        command.add_argument("--cwd", required=True)
        command.add_argument("--branch")
        command.add_argument("--create-branch", action="store_true")
        command.add_argument("--model")
        command.add_argument("--reasoning")
        command.add_argument("--timeout", type=positive_int, default=DEFAULT_TIMEOUT_SEC)
        command.add_argument("--title")
        source = command.add_mutually_exclusive_group()
        source.add_argument("--prompt")
        source.add_argument("--prompt-file")
        if name == "review":
            scope = command.add_mutually_exclusive_group()
            scope.add_argument("--uncommitted", action="store_true")
            scope.add_argument("--base")
            scope.add_argument("--commit")
            continue
        command.add_argument("--sandbox", choices=VALID_SANDBOXES)
        command.add_argument("--image", action="append", default=[])
        command.add_argument("--worktree", action="store_true")
        command.add_argument("--raw-prompt", action="store_true")
        command.add_argument("--readonly-task", action="store_true")
        command.add_argument("--requirement-id", action="append")
        command.add_argument("--require-command", action="append", default=[], help="要求报告与成功命令完成事件一致，可重复")
        command.add_argument("--task-id")
        if name == "run":
            command.add_argument("--add-dir", action="append", default=[])
        else:
            selection = command.add_mutually_exclusive_group(required=True)
            selection.add_argument("--session-id")
            selection.add_argument("--latest-for-cwd", action="store_true")
            selection.add_argument("--last", action="store_true", help="显式选择当前项目最近的已发现会话，先确定权限再续接")
            command.add_argument("--repair-request-id", help="同一个用户请求的自动追改标识，最多两轮")
    return parser


def main(argv=None):
    exit_code = 0
    try:
        args = build_parser().parse_args(argv)
        branch = getattr(args, "branch", None)
        if branch is not None and not branch.strip():
            raise BridgeError("invalid_branch", "--branch 不能为空。")
        if getattr(args, "create_branch", False) and not args.branch:
            raise BridgeError("missing_branch", "--create-branch 必须和 --branch 一起使用。")
        if getattr(args, "worktree", False) and (args.command == "resume" or args.branch):
            raise BridgeError("invalid_worktree_flags", "resume 不支持 --worktree，--branch 和 --worktree 也不能混用。")
        if getattr(args, "limit", 1) > 40:
            raise BridgeError("invalid_limit", "--limit 最大为 40。")
        handlers = {"status": cmd_status, "sessions": cmd_sessions, "read-session": cmd_read_session,
                    "run": cmd_run, "resume": cmd_resume, "review": cmd_review}
        result = handlers[args.command](args)
        exit_code = 0 if result["ok"] else 1
    except BridgeError as exc:
        result, exit_code = exc.to_payload(), 1
    except OPERATION_ERRORS as exc:
        result, exit_code = BridgeError("bridge_operation_failed", f"桥接操作失败: {exc}").to_payload(), 1
    except KeyboardInterrupt:
        result, exit_code = BridgeError("bridge_interrupted", "桥接操作已取消。").to_payload(), 130
    encoded = (json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode("utf-8", errors="backslashreplace")
    sys.stdout.write(encoded.decode("utf-8"))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
