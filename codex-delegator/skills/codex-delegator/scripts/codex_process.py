"""Streaming Codex process lifecycle and bounded JSONL diagnostics."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time

from session_store import json_object, private_open

MAX_EVENT_BYTES = 2_000_000
MAX_TEXT = 8000


class EventStats:
    def __init__(self):
        self.session_id = None
        self.effective_cwd = None
        self.event_count = 0
        self.malformed_line_count = 0
        self.commands = {}
        self.file_changes = set()
        self.last_message = ""
        self.errors = []
        self.failed = False
        self.completed = False

    def consume(self, line):
        if not line.strip():
            return
        event = json_object(line)
        if not event:
            self.malformed_line_count += 1
            return
        self.event_count += 1
        kind = event.get("type")
        if kind in ("thread.started", "session.started"):
            session_id = event.get("thread_id") or event.get("session_id")
            if isinstance(session_id, str) and session_id.strip():
                self.session_id = self.session_id or session_id
            cwd = event.get("cwd") or event.get("working_directory")
            if isinstance(cwd, str):
                self.effective_cwd = cwd
        elif kind in ("error", "turn.failed", "stream_error"):
            self.failed = True
            error = event.get("error") or event.get("message")
            if isinstance(error, dict):
                error = error.get("message")
            if len(self.errors) < 20:
                self.errors.append((error if isinstance(error, str) else str(kind))[:1000])
        elif kind == "turn.completed":
            self.completed = True

        item = event.get("item")
        if kind == "item.completed" and isinstance(item, dict):
            item_kind = item.get("type")
            item_id = item.get("id")
            key = item_id if isinstance(item_id, str) else f"event:{self.event_count}"
            if item_kind in ("command_execution", "command"):
                self.commands[key] = {
                    "id": key, "command": item.get("command"), "exit_code": item.get("exit_code"),
                    "cwd": item.get("cwd") or item.get("working_directory"),
                }
            elif item_kind in ("file_change", "patch"):
                self.file_changes.add(key)
            elif item_kind in ("agent_message", "assistant_message", "message"):
                self._message(item)
        elif kind in ("agent_message", "assistant_message", "message.completed"):
            self._message(event)

    def _message(self, item):
        text = item.get("text") or item.get("content") or item.get("message")
        if isinstance(text, list):
            text = "\n".join(part["text"] for part in text if isinstance(part, dict) and isinstance(part.get("text"), str))
        if isinstance(text, str) and text.strip():
            self.last_message = text.strip()

    def result(self):
        return {
            "session_id": self.session_id, "effective_cwd": self.effective_cwd,
            "event_count": self.event_count, "malformed_line_count": self.malformed_line_count,
            "command_event_count": len(self.commands), "file_change_event_count": len(self.file_changes),
            "commands": list(self.commands.values()), "last_agent_message": self.last_message,
            "errors": self.errors, "failed": self.failed, "completed": self.completed,
        }


def parse_codex_jsonl(stdout_text):
    stats = EventStats()
    for line in stdout_text.split("\n"):
        stats.consume(line)
    return stats.result()


def _signal_group(pid, signum):
    try:
        os.killpg(pid, signum)
    except ProcessLookupError:
        return


def _kill_group(process):
    _signal_group(process.pid, signal.SIGTERM)
    # The leader may exit while its children are still using stdout and stderr.
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline:
        process.poll()
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.02)
    _signal_group(process.pid, signal.SIGKILL)
    process.wait()


def run_streaming(argv, *, cwd, prompt, run_dir, timeout):
    started = time.monotonic()
    stats, problems = EventStats(), []
    stderr_tail = bytearray()

    def reader(pipe, destination, is_stdout):
        oversized = False
        write_failed = False
        try:
            with pipe:
                while chunk := pipe.readline(MAX_EVENT_BYTES):
                    if not write_failed:
                        try:
                            destination.write(chunk)
                            destination.flush()
                        except OSError as exc:
                            problems.append(f"运行日志写入失败: {exc}")
                            write_failed = True
                    if is_stdout:
                        if len(chunk) == MAX_EVENT_BYTES and not chunk.endswith(b"\n"):
                            if not oversized:
                                stats.malformed_line_count += 1
                            oversized = True
                        elif oversized:
                            oversized = False
                        else:
                            stats.consume(chunk)
                    else:
                        stderr_tail.extend(chunk[-MAX_TEXT:])
                        del stderr_tail[:-MAX_TEXT]
        except (OSError, ValueError) as exc:
            problems.append(f"子进程输出读取失败: {exc}")

    def writer(pipe):
        try:
            with pipe:
                pipe.write(prompt.encode("utf-8"))
        except BrokenPipeError:
            return
        except (OSError, UnicodeError) as exc:
            problems.append(f"提示词写入失败: {exc}")

    with private_open(run_dir / "events.jsonl", binary=True) as events, private_open(run_dir / "stderr.log", binary=True) as stderr:
        process = subprocess.Popen(
            argv, cwd=cwd, stdin=subprocess.PIPE if prompt is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        )
        threads = [
            threading.Thread(target=reader, args=(process.stdout, events, True), daemon=True),
            threading.Thread(target=reader, args=(process.stderr, stderr, False), daemon=True),
        ]
        if prompt is not None:
            threads.append(threading.Thread(target=writer, args=(process.stdin,), daemon=True))
        active_threads = []
        timed_out = False
        try:
            for thread in threads:
                thread.start()
                active_threads.append(thread)
            try:
                process.wait(timeout=max(0, timeout - (time.monotonic() - started)))
                for thread in active_threads:
                    thread.join(max(0, timeout - (time.monotonic() - started)))
                timed_out = any(thread.is_alive() for thread in active_threads)
            except subprocess.TimeoutExpired:
                timed_out = True
            if timed_out:
                _kill_group(process)
        except BaseException:
            _kill_group(process)
            raise
        finally:
            for thread in active_threads:
                thread.join(timeout=1)
    return {
        "exit_code": process.returncode, "elapsed_sec": round(time.monotonic() - started, 2),
        "timed_out": timed_out, "parsed_events": stats.result(),
        "stderr_tail": stderr_tail.decode("utf-8", errors="replace").strip(), "problems": problems,
    }
