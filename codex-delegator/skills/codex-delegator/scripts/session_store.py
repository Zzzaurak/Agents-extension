"""Private bridge state and read-only discovery of native Codex conversations."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
import uuid
from collections import deque
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

MAX_SESSIONS_PER_CWD = 20
RECENT_RUNS = 50
RUN_MAX_AGE = 14 * 86400
MAX_NATIVE_SESSIONS = 30
MAX_ROLLOUT_SCAN = 2000


def utc_now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def codex_home():
    return Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")).expanduser().resolve()


def state_root():
    configured = os.environ.get("CODEX_DELEGATOR_STATE_DIR")
    base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")).expanduser()
    return (Path(configured).expanduser() if configured else base / "codex-delegator").resolve()


def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink():
        raise OSError(f"缓存目录不能是符号链接: {path}")
    path.chmod(0o700)


def private_open(path, *, binary=False):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        return os.fdopen(descriptor, "wb" if binary else "w", encoding=None if binary else "utf-8")
    except BaseException:
        os.close(descriptor)
        raise


def write_private(path, text):
    with private_open(path) as stream:
        stream.write(text)


def replace_private_json(path, data):
    temporary = path.with_name(f".{path.stem}.{uuid.uuid4().hex}.tmp")
    try:
        write_private(temporary, json.dumps(data, ensure_ascii=True, indent=2) + "\n")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def json_object(line):
    try:
        value = json.loads(line)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def read_index():
    path = state_root() / "sessions.json"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8") as stream:
            data = json.load(stream)
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict) or any(
        not isinstance(entries, list)
        or any(not isinstance(row, dict) or not isinstance(row.get("session_id"), str) for row in entries)
        for entries in data.values()
    ):
        raise ValueError("sessions.json 数据结构不合法")
    return data


def load_sessions_index(warnings):
    try:
        return read_index()
    except (OSError, ValueError, RecursionError) as exc:
        warnings.append(f"桥接会话索引不可读: {exc}")
        return {}


@contextmanager
def state_lock(name, *, blocking=True):
    root = state_root()
    private_dir(root)
    fd = os.open(root / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as handle:
        os.fchmod(handle.fileno(), 0o600)
        fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield


def record_session(cwd, entry, warnings):
    if not entry.get("session_id"):
        return
    with state_lock("sessions.lock"):
        path = state_root() / "sessions.json"
        try:
            index = read_index()
        except (ValueError, RecursionError) as exc:
            backup = path.with_name(f"{path.name}.corrupt.{time.time_ns()}")
            path.chmod(0o600)
            with path.open("rb") as original, private_open(backup, binary=True) as saved:
                shutil.copyfileobj(original, saved)
            warnings.append(f"会话索引损坏，已备份至 {backup}: {exc}")
            index = {}
        entries = index.get(str(cwd), [])
        session_id = entry["session_id"]
        existing = next((row for row in entries if row["session_id"] == session_id), {})
        first = {"created_at": utc_now_iso(), **existing, **entry}
        first["updated_at"] = utc_now_iso()
        index[str(cwd)] = [first, *(row for row in entries if row["session_id"] != session_id)][:MAX_SESSIONS_PER_CWD]
        replace_private_json(path, index)


def reserve_repair_round(cwd, request_id):
    key = hashlib.sha256(os.fsencode(cwd) + b"\0" + request_id.encode("utf-8")).hexdigest()
    with state_lock("repairs.lock"):
        path = state_root() / "repairs.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        if not isinstance(data, dict) or any(
            not isinstance(row, dict) or type(row.get("count")) is not int or not 1 <= row["count"] <= 2
            or type(row.get("updated")) not in (int, float) for row in data.values()
        ):
            raise ValueError("自动追改计数文件结构无效")
        now = time.time()
        attempts = {item: row for item, row in data.items() if row["updated"] >= now - 30 * 86400}
        count = attempts.get(key, {}).get("count", 0)
        if count >= 2:
            return None
        attempts[key] = {"count": count + 1, "updated": now}
        replace_private_json(path, attempts)
        return count + 1


@contextmanager
def run_directory(action, warnings):
    root = state_root()
    private_dir(root)
    runs = root / "runs"
    private_dir(runs)
    run_id = f"{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{action}-{uuid.uuid4().hex[:12]}"
    run_dir = runs / run_id
    # Publication and pruning share a lock, so a fresh run is always marked active before
    # another process can inspect it.
    with state_lock("runs.lock"):
        run_dir.mkdir(mode=0o700)
        run_dir.chmod(0o700)
        active = private_open(run_dir / ".active")
        try:
            fcntl.flock(active, fcntl.LOCK_EX)
            try:
                prune_runs(runs, warnings, now=time.time())
            except OSError as exc:
                warnings.append(f"清理旧运行日志失败: {exc}")
        except BaseException:
            active.close()
            raise
    with active:
        yield run_id, run_dir


def prune_runs(runs, warnings, *, now):
    dirs = sorted(
        (path for path in runs.iterdir() if re.fullmatch(r"\d{8}-\d{6}-(run|resume|review)-[a-f0-9]{8,12}", path.name)
         and not path.is_symlink() and path.is_dir()),
        key=lambda path: (path.stat().st_mtime, path.name), reverse=True,
    )
    for path in dirs[RECENT_RUNS:]:
        if path.stat().st_mtime >= now - RUN_MAX_AGE:
            continue
        try:
            lock = os.open(path / ".active", os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(lock, "rb") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                shutil.rmtree(path)
        except BlockingIOError:
            continue
        except FileNotFoundError:
            # Pre-upgrade runs have no lease. They are eligible only after the age gate.
            shutil.rmtree(path, ignore_errors=False)
        except OSError as exc:
            warnings.append(f"无法清理旧运行目录 {path.name}: {exc}")


def _names(home, warnings):
    names = {}
    try:
        with (home / "session_index.jsonl").open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                entry = json_object(line)
                session_id = entry.get("id") or entry.get("thread_id")
                if isinstance(session_id, str) and isinstance(entry.get("thread_name"), str):
                    names[session_id] = entry["thread_name"]
    except FileNotFoundError:
        return names
    except OSError as exc:
        warnings.append(f"原生会话名称索引不可读: {exc}")
    return names


def _timestamp(value):
    try:
        if isinstance(value, (float, int)):
            return value / 1000 if value >= 10**12 else value
        if isinstance(value, str):
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError):
        return 0
    return 0


def sort_sessions(entries):
    return sorted(entries, key=lambda row: _timestamp(row.get("updated_at")), reverse=True)


def _sqlite_sessions(home, cwd, git_root, session_id):
    dbs = [(int(match[1]), p) for p in home.glob("state_*.sqlite")
           if (match := re.fullmatch(r"state_(\d+)\.sqlite", p.name))]
    if not dbs:
        return None
    db = max(dbs, key=lambda entry: entry[0])[1]
    # A live WAL can be read without sidecar creation when both files already exist.
    # Otherwise immutable mode prevents SQLite from creating files in CODEX_HOME.
    wal_ready = all(db.with_name(db.name + suffix).is_file() for suffix in ("-wal", "-shm"))
    uri = db.absolute().as_uri() + ("?mode=ro" if wal_ready else "?mode=ro&immutable=1")
    with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as connection:
        connection.row_factory = sqlite3.Row
        cols = {row["name"] for row in connection.execute("PRAGMA table_info(threads)")}
        if not {"id", "cwd", "rollout_path", "archived"} <= cols:
            raise ValueError("threads 缺少用于只读查询的必要列")
        fields = ["id", "cwd", "rollout_path", "archived"]
        fields += [field for field in ("git_toplevel", "title", "name", "source", "git_branch", "created_at",
                                        "updated_at", "created_at_ms", "updated_at_ms") if field in cols]
        guards, values = ["archived = 0"], []
        if session_id:
            guards.append("id = ?")
            values.append(session_id)
        if cwd:
            project = str(git_root or cwd)
            prefix = project.replace("!", "!!").replace("%", "!%").replace("_", "!_").rstrip("/") + "/%"
            guards.append("(cwd IN (?, ?) OR cwd LIKE ? ESCAPE '!'" + (" OR git_toplevel = ?" if "git_toplevel" in cols else "") + ")")
            values.extend([str(cwd), project, prefix])
            if "git_toplevel" in cols:
                values.append(project)
        order = next((field for field in ("updated_at_ms", "updated_at", "created_at_ms", "created_at") if field in cols), "id")
        query = f"SELECT {', '.join(fields)} FROM threads WHERE {' AND '.join(guards)} ORDER BY {order} DESC LIMIT ?"
        rows = [dict(row) for row in connection.execute(query, [*values, MAX_NATIVE_SESSIONS])]
        if session_id and not rows and not connection.execute("SELECT 1 FROM threads WHERE id = ?", (session_id,)).fetchone():
            return None
        return rows


def _rollout_sessions(home, session_id, warnings):
    folder = home / "sessions"
    if not folder.is_dir():
        return []
    candidates = sorted(folder.rglob("rollout-*.jsonl"), key=lambda path: path.name, reverse=True)
    if session_id:
        matching = [path for path in candidates if session_id in path.name]
        candidates = [*matching, *(path for path in candidates if path not in matching)]
    rows = []
    for path in candidates[:MAX_ROLLOUT_SCAN]:
        try:
            safe = path.resolve()
            if not safe.is_relative_to(folder.resolve()) or not safe.is_file():
                continue
            with safe.open(encoding="utf-8", errors="replace") as stream:
                message = json_object(stream.readline(2_000_000))
            meta = message.get("payload")
            if message.get("type") != "session_meta" or not isinstance(meta, dict):
                continue
            thread_id = meta.get("id") or meta.get("session_id")
            if not isinstance(thread_id, str) or (session_id and thread_id != session_id):
                continue
            git = meta.get("git") if isinstance(meta.get("git"), dict) else {}
            rows.append({
                "id": thread_id, "cwd": meta.get("cwd"), "rollout_path": str(safe),
                "created_at": meta.get("timestamp"), "updated_at": safe.stat().st_mtime,
                "git_branch": git.get("branch"), "git_toplevel": meta.get("git_toplevel") or git.get("toplevel"),
                "source": meta.get("source"), "title": meta.get("thread_name"),
            })
            if session_id:
                break
        except OSError as exc:
            warnings.append(f"无法读取原生会话文件 {path.name}: {exc}")
    return rows


def _matches_project(row, cwd, git_root):
    if not cwd:
        return True
    project = git_root or cwd
    for key in ("cwd", "git_toplevel"):
        location = row.get(key)
        if not isinstance(location, str) or not Path(location).is_absolute():
            continue
        try:
            actual = Path(location).resolve()
            if actual in {cwd, project} or (git_root and actual.is_relative_to(git_root)):
                return True
        except (OSError, RuntimeError, ValueError):
            continue
    return False


def native_sessions(*, cwd=None, git_root=None, session_id=None, warnings):
    home = codex_home()
    names = _names(home, warnings)
    try:
        rows = _sqlite_sessions(home, cwd, git_root, session_id)
    except (sqlite3.Error, OSError, ValueError) as exc:
        warnings.append(f"原生 SQLite 会话索引不可用，改读 rollout: {exc}")
        rows = None
    if rows is None:
        rows = _rollout_sessions(home, session_id, warnings)
    results = []
    for row in rows:
        thread_id = row.get("id")
        if not isinstance(thread_id, str) or not _matches_project(row, cwd, git_root):
            continue
        raw_path = row.get("rollout_path")
        title = names.get(thread_id) or row.get("name") or row.get("title")
        results.append({
            "session_id": thread_id, "cwd": row.get("cwd"), "git_toplevel": row.get("git_toplevel"),
            "git_branch": row.get("git_branch"), "rollout_path": raw_path if isinstance(raw_path, str) else None,
            "title": title if isinstance(title, str) else None,
            "updated_at": row.get("updated_at_ms") or row.get("updated_at") or row.get("created_at"),
            "source": row.get("source"), "native": True,
        })
    return sort_sessions(results)[:MAX_NATIVE_SESSIONS]


def session_messages(session, limit):
    raw_path = session.get("rollout_path")
    home = codex_home()
    path = (home / raw_path).resolve() if isinstance(raw_path, str) else None
    if path is None or not path.is_relative_to(home) or not path.is_file():
        candidates = _rollout_sessions(home, session["session_id"], [])
        if not candidates:
            raise ValueError("找不到 CODEX_HOME 内的会话正文")
        path = Path(candidates[0]["rollout_path"])
    turns = deque(maxlen=limit)
    events = deque(maxlen=limit)
    responses = deque(maxlen=limit)
    with path.open(encoding="utf-8", errors="replace") as stream:
        meta = json_object(stream.readline(2_000_000))
        payload = meta.get("payload")
        if meta.get("type") != "session_meta" or not isinstance(payload, dict) or session["session_id"] not in (
            payload.get("id"), payload.get("session_id")
        ):
            raise ValueError("rollout 首行会话 ID 与请求不符")
        for line in stream:
            event = json_object(line)
            payload = event.get("payload")
            if not isinstance(payload, dict):
                continue
            kind = payload.get("type")
            if event.get("type") == "event_msg" and kind in ("user_message", "agent_message"):
                role = "user" if kind == "user_message" else "assistant"
                text = payload.get("message") or payload.get("text")
                if isinstance(text, str) and text.strip():
                    events.append({"role": role, "summary": text.strip()[:1800]})
                continue
            if event.get("type") == "event_msg" and kind == "item_completed":
                item = payload.get("item")
                if isinstance(item, dict):
                    item_type = item.get("type")
                    role = {"UserMessage": "user", "AgentMessage": "assistant",
                            "user_message": "user", "agent_message": "assistant"}.get(item_type) if isinstance(item_type, str) else None
                    content = item.get("content")
                    if role and isinstance(content, list):
                        text = " ".join(part["text"] for part in content if isinstance(part, dict)
                                        and isinstance(part.get("text"), str)).strip()
                        if text:
                            turns.append({"role": role, "summary": text[:1800]})
                continue
            if event.get("type") != "response_item" or kind != "message":
                continue
            role, content = payload.get("role"), payload.get("content")
            if role not in ("user", "assistant") or not isinstance(content, list):
                continue
            text = " ".join(part["text"] for part in content if isinstance(part, dict)
                            and isinstance(part.get("text"), str)).strip()
            if text and not text.startswith(("# AGENTS.md instructions", "<environment_context>", "<permissions instructions>")):
                responses.append({"role": role, "summary": text[:1800]})
    return list(turns or events or responses)
