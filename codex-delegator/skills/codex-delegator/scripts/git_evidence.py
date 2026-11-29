"""Read Git state relative to its checkout root and compare both index and worktree."""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
from pathlib import Path

from session_store import private_open


class GitError(Exception):
    pass


def run_git(cwd, args):
    return subprocess.run(
        ["git", *args], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env={**os.environ, "LC_ALL": "C", "GIT_OPTIONAL_LOCKS": "0"}, timeout=30, check=False,
    )


def git_output(cwd, *args):
    proc = run_git(cwd, list(args))
    if proc.returncode:
        raise GitError(f"git {' '.join(args)}: {os.fsdecode(proc.stderr).strip()}")
    return proc.stdout


def git_root(cwd):
    proc = run_git(cwd, ["rev-parse", "--show-toplevel"])
    if not proc.returncode:
        return Path(os.fsdecode(proc.stdout.removesuffix(b"\n"))).resolve()
    stderr = os.fsdecode(proc.stderr).strip()
    if "not a git repository" in stderr:
        return None
    raise GitError(f"git rev-parse --show-toplevel: {stderr}")


def common_git_dir(cwd):
    return Path(os.fsdecode(git_output(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir").removesuffix(b"\n"))).resolve()


def switch_branch(cwd, branch, create):
    if not branch or branch.startswith("-") or "@{" in branch:
        raise GitError("分支名不能为空、不能以 '-' 开头，也不能使用 reflog 表达式")
    git_output(cwd, "check-ref-format", "--branch", branch)
    args = ["switch", "-c", branch] if create else ["switch", "--no-guess", branch]
    git_output(cwd, *args)


def hash_worktree_entry(cwd, rel_path):
    target = cwd / rel_path
    try:
        mode = target.lstat().st_mode
        if stat.S_ISLNK(mode):
            return f"SYMLINK:{os.readlink(target)}"
        if stat.S_ISDIR(mode):
            return "DIR"
        if not stat.S_ISREG(mode):
            return f"SPECIAL:{stat.S_IFMT(mode)}"
        digest = hashlib.sha256()
        with target.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return f"{bool(mode & 0o111)}:{digest.hexdigest()}"
    except FileNotFoundError:
        return "MISSING"


def _status(root, *, submodules):
    return git_output(root, "-c", "status.renames=copies", "status", "--porcelain=v2", "-z",
                      "--untracked-files=all", f"--ignore-submodules={submodules}")


def _submodule_state(path):
    if not (path / ".git").exists():
        return None
    head = git_output(path, "rev-parse", "HEAD").strip()
    raw = _status(path, submodules="none")
    digest = hashlib.sha256(head + b"\0" + raw)
    for name, entry in _parse_status(path, raw).items():
        digest.update(os.fsencode(name) + b"\0" + os.fsencode(entry["hash"]) + b"\0")
        if entry.get("submodule_state"):
            digest.update(entry["submodule_state"].encode())
    return digest.hexdigest()


def _parse_status(root, raw):
    records = iter(raw.split(b"\0"))
    entries = {}
    for record in records:
        if not record:
            continue
        kind = record[:1]
        source = score = None
        if kind == b"1":
            _, xy, sub, mhead, mindex, mwork, hhead, hindex, name = record.split(b" ", 8)
        elif kind == b"2":
            _, xy, sub, mhead, mindex, mwork, hhead, hindex, score, name = record.split(b" ", 9)
            source = os.fsdecode(next(records, b""))
        elif kind == b"u":
            _, xy, sub, mhead, mindex, mstage3, mwork, hhead, hindex, hstage3, name = record.split(b" ", 10)
            hindex = b"/".join((hhead, hindex, hstage3))
            mindex = b"/".join((mhead, mindex, mstage3))
        elif kind == b"?":
            name = record[2:]
            if os.fsdecode(name) in entries:
                entries[os.fsdecode(name)]["recreated"] = True
                continue
            xy, sub, mhead, mindex, mwork, hhead, hindex = b"??", b"N...", b"000000", b"000000", b"", b"", b""
        else:
            raise GitError(f"无法识别 Git porcelain v2 记录类型: {kind!r}")
        name = os.fsdecode(name)
        digest = hash_worktree_entry(root, name)
        entry = {
            "xy": xy.decode(), "hash": digest, "head_mode": mhead.decode(), "index_mode": mindex.decode(),
            "worktree_mode": mwork.decode(), "index_oid": hindex.decode(),
            "head_oid": hhead.decode(), "submodule": sub.decode(), "source_path": source,
            "similarity": score.decode() if score else None,
        }
        if sub.startswith(b"S") and digest == "DIR":
            entry["submodule_state"] = _submodule_state(root / name)
        entries[name] = entry
    return entries


def capture_git_snapshot(cwd, patch_out=None):
    root = git_root(cwd)
    if root is None:
        return {"is_git_repo": False}
    head_proc = run_git(root, ["rev-parse", "--verify", "--quiet", "HEAD"])
    if head_proc.returncode not in (0, 1):
        raise GitError(os.fsdecode(head_proc.stderr).strip())
    head = head_proc.stdout.decode().strip() if head_proc.returncode == 0 else None
    branch_proc = run_git(root, ["symbolic-ref", "--quiet", "--short", "HEAD"])
    if branch_proc.returncode not in (0, 1):
        raise GitError(os.fsdecode(branch_proc.stderr).strip())
    branch = os.fsdecode(branch_proc.stdout).strip() or None
    files = _parse_status(root, _status(root, submodules="none"))
    if patch_out:
        with private_open(patch_out, binary=True) as stream:
            options = ["--no-ext-diff", "--no-textconv", "--binary", "--no-color", "--ignore-submodules=none"]
            if head:
                stream.write(git_output(root, "diff", *options, head, "--"))
            else:
                stream.write(git_output(root, "diff", *options, "--cached", "--"))
                stream.write(git_output(root, "diff", *options, "--"))
    return {
        "is_git_repo": True, "git_root": str(root), "cwd_rel_to_git_root": str(cwd.relative_to(root)),
        "branch": branch, "head": head, "files": files, "patch_file": str(patch_out) if patch_out else None,
    }


def _committed_changes(root, before, after):
    if not after or before == after:
        return []
    args = ["diff-tree", "--no-commit-id", "--name-status", "-z", "-r", "-M", "-C"]
    if before:
        args.extend([before, after])
    else:
        args.extend(["--root", after])
    chunks = iter(git_output(root, *args, "--").split(b"\0"))
    changes = []
    for kind in chunks:
        if not kind:
            break
        code = kind.decode()
        first = os.fsdecode(next(chunks))
        second = os.fsdecode(next(chunks)) if code[0] in "RC" else None
        changes.append({"status": code, "source_path": first if second else None, "path": second or first})
    return changes


def compute_git_delta(cwd, baseline, post_patch_out, *, checkout_isolated=False):
    post = capture_git_snapshot(cwd, post_patch_out)
    if not baseline.get("is_git_repo") or not post.get("is_git_repo"):
        return {"is_git_repo": bool(post.get("is_git_repo")), "available": False,
                "reason": "采集前后均需可用的 Git 仓库"}
    root = Path(post["git_root"])
    old_files = {} if checkout_isolated else baseline["files"]
    new_files = post["files"]
    commits = _committed_changes(root, baseline["head"], post["head"])
    committed_by_path = {change["path"]: change for change in commits}
    renames = [
        {"status": entry["similarity"], "source_path": entry["source_path"], "path": name}
        for name, entry in new_files.items()
        if entry["source_path"] and old_files.get(name) != entry
    ]
    renames += [change for change in commits if change["source_path"]]
    removed_sources = {change["source_path"] for change in renames if change["status"].startswith("R")}
    created, modified, deleted, untouched = [], [], [], []
    paths = set(old_files) | set(new_files) | set(committed_by_path) | removed_sources
    for name in sorted(paths):
        before, after, change = old_files.get(name), new_files.get(name), committed_by_path.get(name)
        if before == after and not change and name not in removed_sources:
            untouched.append(name)
            continue
        current_hash = after["hash"] if after else hash_worktree_entry(root, name)
        if current_hash == "MISSING":
            deleted.append(name)
        elif before is None and (name in committed_by_path and change["status"][0] in "ARC"
                                 or after is not None and (after["xy"] == "??" or after["xy"][0] in "ARC")):
            created.append(name)
        else:
            modified.append(name)
    diffstat = git_output(root, "diff", "--no-ext-diff", "--stat", *(["HEAD"] if post["head"] else []), "--")
    return {
        "is_git_repo": True, "available": True, "git_root": str(root),
        "cwd_rel_to_git_root": post["cwd_rel_to_git_root"],
        "source_git_root": baseline["git_root"], "isolated_worktree": checkout_isolated,
        "branch_before": baseline["branch"], "branch_after": post["branch"],
        "head_before": baseline["head"], "head_after": post["head"], "head_changed": baseline["head"] != post["head"],
        "newly_created": created, "newly_modified": modified, "newly_deleted": deleted,
        "preexisting_dirty_untouched": untouched, "renames_and_copies": renames, "committed_changes": commits,
        "diff_stat": os.fsdecode(diffstat).strip(),
        "baseline_patch_file": baseline["patch_file"], "post_patch_file": post["patch_file"],
    }
