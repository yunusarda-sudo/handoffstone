#!/usr/bin/env python3
"""Handoffstone M4: dependency-free, manual stdio MCP bridge (prototype).

Requires Handoffstone P0 reliability core. No database migration, services, or
agent calls. Configure HANDOFFSTONE_HOME and HANDOFFSTONE_ALLOWED_REPO_ROOT.
Do not enable against untrusted MCP clients: the server grants scoped read/write.
"""
from __future__ import annotations

import copy
import hashlib
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
from typing import Any

import handoffstone as hs

PROTOCOL = "2025-06-18"
SCOPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
MAX_LINE = 2 * 1024 * 1024
DECISION_FIELDS = {"title", "decision", "rationale", "alternatives", "status", "supersedes"}
ALTERNATIVE_FIELDS = {"option", "reason_rejected"}


def _server_version() -> str:
    try:
        return version("handoffstone")
    except PackageNotFoundError:
        return "0+source"


class ToolFault(Exception):
    def __init__(self, code: str, details: dict[str, Any] | None = None):
        self.code = code
        self.details = details or {}
        super().__init__(code)


def _required_core() -> None:
    # Old public main swallowed write/load failures; refusing it is deliberate.
    required = ("StoreWriteError", "StoreCorruptionError", "StoreUnavailableError",
                "UnsafeContentError", "InvalidScopeError", "VerificationError")
    if any(not hasattr(hs, name) for name in required):
        raise ToolFault("p0_reliability_core_required")
    store = os.environ.get("HANDOFFSTONE_HOME", "")
    root = os.environ.get("HANDOFFSTONE_ALLOWED_REPO_ROOT", "")
    if not store or not root or not Path(store).is_absolute() or not Path(root).is_absolute():
        raise ToolFault("explicit_store_and_allowed_repo_root_required")
    if Path(hs.HANDOFFSTONE_DIR).resolve() != Path(store).resolve():
        raise ToolFault("store_directory_mismatch")


def _scope(value: Any) -> str:
    if not isinstance(value, str) or not SCOPE_RE.fullmatch(value):
        raise ToolFault("invalid_project_scope")
    return value


def _git(path: Path, *args: str) -> str:
    try:
        cp = subprocess.run(["git", "-C", str(path), *args], capture_output=True,
                            text=True, timeout=5, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        raise ToolFault("git_unavailable") from None
    if cp.returncode:
        raise ToolFault("git_probe_failed")
    return cp.stdout.strip()


def _git_bytes(root: Path, *args: str) -> bytes:
    try:
        cp = subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                            timeout=10, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        raise ToolFault("git_unavailable") from None
    if cp.returncode:
        raise ToolFault("git_probe_failed")
    return cp.stdout


def _digest_part(digest, label: bytes, value: bytes) -> None:
    digest.update(len(label).to_bytes(4, "big"))
    digest.update(label)
    digest.update(len(value).to_bytes(8, "big"))
    digest.update(value)


def _untracked_identity(root: Path, relative_path: bytes, digest) -> None:
    """Hash an untracked path without following symlinks or opening special files."""
    full_path = os.path.join(os.fsencode(root), relative_path)
    try:
        before = os.lstat(full_path)
    except OSError:
        raise ToolFault("worktree_unstable") from None

    _digest_part(digest, b"untracked-path", relative_path)
    _digest_part(digest, b"untracked-mode", str(before.st_mode).encode("ascii"))
    if stat.S_ISLNK(before.st_mode):
        try:
            target = os.readlink(full_path)
            after = os.lstat(full_path)
        except OSError:
            raise ToolFault("worktree_unstable") from None
        if (before.st_dev, before.st_ino, before.st_ctime_ns) != (
                after.st_dev, after.st_ino, after.st_ctime_ns):
            raise ToolFault("worktree_unstable")
        _digest_part(digest, b"untracked-symlink", os.fsencode(target))
        return

    if not stat.S_ISREG(before.st_mode):
        # Include stable metadata, but never block opening a FIFO/device/socket.
        metadata = "{}:{}:{}:{}".format(
            before.st_size, before.st_rdev, before.st_mtime_ns, before.st_ctime_ns)
        _digest_part(digest, b"untracked-special", metadata.encode("ascii"))
        return

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(full_path, flags)
        content_hash = hashlib.sha256()
        size = 0
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(stream.fileno())
            if (not stat.S_ISREG(opened.st_mode)
                    or (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino)):
                raise ToolFault("worktree_unstable")
            while True:
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                content_hash.update(chunk)
            after = os.fstat(stream.fileno())
    except ToolFault:
        raise
    except OSError:
        raise ToolFault("worktree_unstable") from None
    if (opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns) != (
            after.st_size, after.st_mtime_ns, after.st_ctime_ns):
        raise ToolFault("worktree_unstable")
    _digest_part(digest, b"untracked-size", str(size).encode("ascii"))
    _digest_part(digest, b"untracked-content-sha256", content_hash.digest())


def _worktree_digest(root: Path, branch: str, head: str) -> str:
    """Bind resume state to refs, index, tracked diffs, and untracked contents."""
    digest = hashlib.sha256()
    _digest_part(digest, b"branch", branch.encode("utf-8", "surrogatepass"))
    _digest_part(digest, b"head", head.encode("ascii", "strict"))
    _digest_part(digest, b"status", _git_bytes(
        root, "status", "--porcelain=v1", "-z", "-uall", "--no-renames",
        "--ignore-submodules=none"))
    common_diff_args = ("--binary", "--no-ext-diff", "--no-textconv",
                        "--no-renames", "--submodule=diff")
    _digest_part(digest, b"index-diff", _git_bytes(
        root, "diff", "--cached", *common_diff_args, "HEAD", "--"))
    _digest_part(digest, b"worktree-diff", _git_bytes(
        root, "diff", *common_diff_args, "--"))
    untracked = _git_bytes(root, "ls-files", "--others", "--exclude-standard", "-z", "--")
    for relative_path in sorted(part for part in untracked.split(b"\0") if part):
        _untracked_identity(root, relative_path, digest)
    return digest.hexdigest()


def _repo(path: Any) -> dict:
    if not isinstance(path, str) or not path.strip():
        raise ToolFault("repo_path_required")
    allowed = Path(os.environ["HANDOFFSTONE_ALLOWED_REPO_ROOT"]).resolve(strict=True)
    candidate = Path(path).resolve(strict=False)
    if not candidate.is_relative_to(allowed):
        raise ToolFault("repo_outside_allowed_root")
    try:
        p = candidate.resolve(strict=True)
    except FileNotFoundError:
        raise ToolFault("repo_path_not_found") from None
    if not p.is_relative_to(allowed):
        raise ToolFault("repo_outside_allowed_root")
    root = Path(_git(p, "rev-parse", "--show-toplevel")).resolve(strict=True)
    if not root.is_relative_to(allowed):
        raise ToolFault("git_root_outside_allowed_root")
    branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD")
    if branch == "HEAD":
        raise ToolFault("repo_detached_head")
    head = _git(root, "rev-parse", "HEAD")
    dirty = _worktree_digest(root, branch, head)
    return {"root": str(root), "branch": branch, "head": head, "dirty_digest": dirty}


def _string(obj: dict, field: str, required: bool = True) -> str:
    v = obj.get(field, "")
    if not isinstance(v, str) or (required and not v.strip()):
        raise ToolFault("invalid_" + field)
    if len(v) > 30000:
        raise ToolFault("field_too_large")
    return v


def _guard_data(obj: Any, path: str = "") -> None:
    # Scan every string, including dict keys; P0 core must also enforce its
    # central secret rejection at persistence. Regex scans are not infallible.
    if isinstance(obj, str):
        rules = hs.detect_secret_rules(obj) if hasattr(hs, "detect_secret_rules") else []
        if rules:
            raise ToolFault("unsafe_content_rejected", {"rule": rules[0], "field": path or "<root>"})
        if hs.detect_secrets(obj):
            raise ToolFault("unsafe_content_rejected", {"rule": "secret", "field": path or "<root>"})
    elif isinstance(obj, dict):
        for k, v in obj.items():
            key_check_path = f"{path}.<key>" if path else "<key>"
            _guard_data(k, key_check_path)
            field_path = f"{path}.{k}" if path else str(k)
            _guard_data(v, field_path)
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            item_path = f"{path}[{i}]" if path else f"[{i}]"
            _guard_data(v, item_path)


def _evidence(items: Any, repo: dict) -> list:
    if not isinstance(items, list) or len(items) > 30:
        raise ToolFault("invalid_evidence")
    out = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            raise ToolFault("invalid_evidence")
        kind, loc = _string(item, "kind"), _string(item, "locator")
        if kind not in {"file", "commit", "test", "url", "memory", "conversation"}:
            raise ToolFault("invalid_evidence_kind")
        verified = _verify(kind, loc, repo)
        out.append(hs.EvidenceReference(
            id=str(item.get("id") or f"evidence-{i}"), kind=kind,
            locator=loc, description=_string(item, "description", False),
            verified=verified))
    return out


def _alternatives(items: Any) -> list:
    """Validate rejected options. Only fields the wire format keeps are accepted."""
    if not isinstance(items, list) or len(items) > 20:
        raise ToolFault("invalid_alternatives")
    out = []
    for item in items:
        if not isinstance(item, dict) or not set(item) <= ALTERNATIVE_FIELDS:
            raise ToolFault("invalid_alternatives")
        out.append({"option": _string(item, "option"),
                    "reason_rejected": _string(item, "reason_rejected", False)})
    return out


def _verify(kind: str, locator: str, repo: dict) -> bool:
    root = Path(repo["root"])
    if kind == "file":
        candidate = (root / locator).resolve()
        return candidate.is_relative_to(root) and candidate.is_file()
    if kind == "commit" and re.fullmatch(r"[a-fA-F0-9]{7,40}", locator):
        try:
            _git(root, "cat-file", "-e", locator + "^{commit}")
            return True
        except ToolFault:
            return False
    return False  # Never trust a client-supplied verified:true for tests/URLs.


def _refresh_evidence(records: list, repo: dict) -> list:
    safe = copy.deepcopy(records)
    for rec in safe:
        refs = getattr(rec, "evidence", [])
        checked = []
        for e in refs:
            e.verified = _verify(e.kind, e.locator, repo)
            checked.append(e.verified)
        if str(getattr(rec, "status", "")) in ("verified", "VerificationStatus.VERIFIED"):
            if not checked or not any(checked):
                rec.status = hs.VerificationStatus.UNVERIFIED
    return safe


def _load(scope: str) -> list:
    # Requires P0 load_records to distinguish corruption from no records.
    return hs.load_records(scope)


def _snapshot_state(cp: Any, scope: str):
    if cp is None:
        return None
    s = cp.snapshot
    if not isinstance(s, dict):
        raise ToolFault("malformed_checkpoint_snapshot")
    return hs.WorkingState(
        id="checkpoint-state-" + cp.id, kind=hs.RecordKind.WORKING_STATE,
        project_scope=scope, created_at=cp.created_at, created_by=cp.created_by,
        active_task=s.get("active_task", ""), next_action=s.get("next_action", ""),
        blockers=s.get("blockers", []), progress=s.get("progress", {}),
        state=s.get("state", "in_progress"),
        status=hs.VerificationStatus.UNVERIFIED)


def _assemble(args: dict):
    scope, repo = _scope(args.get("project_scope")), _repo(args.get("repo_path"))
    rows = _load(scope)
    checkpoints = [r for r in rows if r.kind == hs.RecordKind.CONTEXT_CHECKPOINT]
    if not checkpoints:
        return {"state": "empty" if not rows else "missing_checkpoint",
                "ready": False, "scope": scope, "context": None}, None
    cp = max(checkpoints, key=lambda r: (r.created_at, r.id))
    if not isinstance(cp.snapshot, dict):
        raise ToolFault("malformed_checkpoint_snapshot")
    previous = cp.snapshot.get("_handoffstone_repo")
    if not isinstance(previous, dict) or previous.get("root") != repo["root"]:
        return {"state": "project_mismatch", "ready": False,
                "scope": scope, "context": None}, None
    if previous.get("branch") != repo["branch"]:
        return {"state": "stale_branch", "ready": False,
                "scope": scope, "context": None}, None
    if previous.get("head") != repo["head"]:
        return {"state": "stale_head", "ready": False,
                "scope": scope, "context": None}, None
    recorded_digest = previous.get("dirty_digest")
    if recorded_digest and recorded_digest != repo["dirty_digest"]:
        return {"state": "worktree_changed", "ready": False,
                "scope": scope, "context": None, "dirty": True}, None
    decisions_all = _refresh_evidence(
        [r for r in rows if r.kind == hs.RecordKind.DECISION_RECORD], repo)
    active = [d for d in decisions_all if d.status != hs.VerificationStatus.SUPERSEDED
              and not getattr(d, "superseded_by", [])]
    constraints = _refresh_evidence(
        [r for r in rows if r.kind == hs.RecordKind.CONSTRAINT_RECORD], repo)
    context = hs.ContextPackage(
        decisions=active, constraints=constraints,
        supersession_history=hs.build_supersession_history(decisions_all),
        working_state=_snapshot_state(cp, scope),
        created_by="handoffstone-mcp")
    budget = args.get("max_tokens", 6000)
    if type(budget) is not int or not 500 <= budget <= 30000:
        raise ToolFault("invalid_token_budget")
    # The MCP result carries the canonical full dictionary, not the compact
    # wire encoding. Fit conservatively using the full representation.
    trimmed = hs.fit_package_to_budget(context, budget, wire="full")
    context_dict = trimmed.to_dict()
    serialized = json.dumps(context_dict, ensure_ascii=False)
    if len(serialized) // 4 > budget:
        return {"state": "budget_exceeded", "ready": False,
                "scope": scope, "context": None}, None
    return {"state": "ready", "ready": True, "scope": scope,
            "repo": repo, "checkpoint_id": cp.id,
            "snapshot": {k: v for k, v in cp.snapshot.items() if k != "_handoffstone_repo"},
            "included_decisions": len(trimmed.decisions),
            "omitted_decisions": len(active) - len(trimmed.decisions),
            "context": context_dict}, trimmed


def _atomic_write_records(scope: str, records: list) -> str:
    """All records of one tool call land in a single atomic store swap.

    Serializes through the core's own validation, writes and syncs a uniquely
    created private temp file, then atomically replaces the scope store. Errors
    before replace guarantee the old file remains; errors after replace report
    that new bytes are visible but directory durability is uncertain. This is
    single-writer only; there is no cross-process locking.
    """
    store_dir = Path(hs.HANDOFFSTONE_DIR).expanduser().resolve()
    path = hs.get_context_store_path(scope)
    payload = "".join(hs.record_to_json(r) + "\n" for r in records)
    if os.environ.get("MCP_FAIL_ATOMIC"):
        raise ToolFault("write_failed_atomic_no_partial")
    store_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    nofollow = getattr(os, "O_NOFOLLOW", None)
    nonblock = getattr(os, "O_NONBLOCK", 0)
    existing = b""
    try:
        fd = os.open(path, os.O_RDONLY | (nofollow or 0) | nonblock)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise OSError("store is not a regular file")
            existing = stream.read()
    except FileNotFoundError:
        pass
    except OSError:
        raise ToolFault("store_unavailable") from None

    tmp = None
    replaced = False
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.tmp-", dir=store_dir)
        tmp = Path(tmp_name)
        with os.fdopen(fd, "wb") as f:
            fchmod = getattr(os, "fchmod", None)
            if fchmod is not None:
                fchmod(f.fileno(), 0o600)
            f.write(existing)
            f.write(payload.encode("utf-8"))
            f.flush()
            if os.environ.get("MCP_FAIL_FILE_FSYNC"):
                raise OSError("synthetic file fsync failure")
            os.fsync(f.fileno())
        os.replace(tmp, path)
        replaced = True
        if os.environ.get("MCP_FAIL_DIR_FSYNC"):
            raise OSError("synthetic directory fsync failure")
        if os.name != "nt":
            dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | (nofollow or 0)
            dir_fd = os.open(store_dir, dir_flags)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    except OSError:
        if not replaced:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            raise ToolFault("write_failed_atomic_no_partial") from None
        raise ToolFault("write_applied_durability_uncertain") from None
    return str(path)


def _checkpoint(args: dict) -> dict:
    scope, repo = _scope(args.get("project_scope")), _repo(args.get("repo_path"))
    agent = _string(args, "agent")
    label = _string(args, "label")
    snap = args.get("snapshot")
    if not isinstance(snap, dict):
        raise ToolFault("snapshot_object_required")
    if "_handoffstone_repo" in snap:
        raise ToolFault("reserved_snapshot_field")
    for field in ("active_task", "next_action"):
        if field not in snap or not isinstance(snap[field], str):
            raise ToolFault("invalid_snapshot_" + field)
    evidence = _evidence(args.get("evidence", []), repo)
    decisions = args.get("decisions", [])
    if not isinstance(decisions, list) or len(decisions) > 20:
        raise ToolFault("invalid_decisions")
    for i, d in enumerate(decisions):
        # Models often emit nested JSON as strings; accept that once.
        if isinstance(d, str):
            try:
                d = json.loads(d)
            except (ValueError, TypeError):
                raise ToolFault("invalid_decisions") from None
        if not isinstance(d, dict):
            raise ToolFault("invalid_decisions")
        # Refuse fields we would not store: "written" must not hide lost data.
        if not set(d) <= DECISION_FIELDS:
            raise ToolFault("unknown_decision_field")
        decisions[i] = d
        _string(d, "title"); _string(d, "decision"); _string(d, "rationale")
        if d.get("status", "agent_inferred") not in {"agent_inferred", "user_asserted", "verified"}:
            raise ToolFault("invalid_verification_status")
        # A file or Git object existing is NOT proof it supports a claim.
        # This bridge cannot promote decisions to verified without an independent
        # content-aware verifier, so reject rather than launder trust.
        if d.get("status") == "verified":
            raise ToolFault("independent_verification_required")
        if not isinstance(d.get("supersedes", []), list):
            raise ToolFault("invalid_supersedes")
        d["alternatives"] = _alternatives(d.get("alternatives", []))
    # A scope already tied to another repository/branch cannot be reused.
    # Without this check a newer checkpoint could expose an older repo's decisions.
    rows = _load(scope)
    by_id = {r.id: r for r in rows}
    for existing in rows:
        if existing.kind == hs.RecordKind.CONTEXT_CHECKPOINT:
            bound = existing.snapshot.get("_handoffstone_repo") if isinstance(existing.snapshot, dict) else None
            if not isinstance(bound, dict) or bound.get("root") != repo["root"] or bound.get("branch") != repo["branch"]:
                raise ToolFault("scope_repo_conflict")
    # Validate and sanitize all inputs BEFORE the first write.
    _string(args, "parent_checkpoint", False)
    _guard_data(args)
    s = copy.deepcopy(snap)
    s["_handoffstone_repo"] = repo
    _guard_data(s)
    batch, new_ids = [], []
    try:
        for d in decisions:
            record = hs.create_record(
                hs.RecordKind.DECISION_RECORD,
                project_scope=scope, created_by=agent,
                title=d["title"], decision=d["decision"], rationale=d["rationale"],
                alternatives=d["alternatives"],
                evidence=evidence,
                status=hs.VerificationStatus(d.get("status", "agent_inferred")),
                supersedes=d.get("supersedes", []))
            batch.append(record)
            new_ids.append(record.id)
            # The superseded counterparts are updated inside the same batch.
            for old_id in d.get("supersedes", []):
                old = by_id.get(old_id)
                if old is None:
                    raise ToolFault("invalid_supersedes")
                if record.id not in old.superseded_by:
                    old.superseded_by.append(record.id)
                old.status = hs.VerificationStatus.SUPERSEDED
                # load_records keeps the latest version by created_at; bump so
                # the updated line wins deduplication, like the core does.
                import datetime as dt
                old.created_at = dt.datetime.now(dt.timezone.utc).isoformat()
                batch.append(old)
        batch.append(hs.create_record(
            hs.RecordKind.CONTEXT_CHECKPOINT,
            project_scope=scope, created_by=agent,
            label=label, snapshot=s,
            parent_checkpoint=args.get("parent_checkpoint", ""),
            evidence=evidence))
        _atomic_write_records(scope, batch)
    except ToolFault:
        raise
    except Exception as exc:
        raise ToolFault("write_failed_atomic_no_partial") from exc
    return {"written": True, "scope": scope, "checkpoint_id": batch[-1].id,
            "decision_ids": new_ids, "evidence_verified": sum(e.verified for e in evidence)}


def _resume(args: dict) -> dict:
    _guard_data(args)
    result, _ = _assemble(args)
    _guard_data(result)  # Do not leak legacy or externally inserted secrets.
    return result


def _handoff(args: dict) -> dict:
    _guard_data(args)
    source, target = _string(args, "source_agent"), _string(args, "target_agent")
    task_summary = _string(args, "task_summary")
    result, package = _assemble(args)
    if not result["ready"]:
        raise ToolFault("handoff_blocked_" + result["state"])
    _guard_data(result)  # Check outgoing memory before persisting a handoff.
    try:
        record = hs.create_handoff(
            project_scope=result["scope"], source_agent=source,
            target_agent=target, task_summary=task_summary, package=package)
    except Exception as exc:
        raise ToolFault("handoff_write_failed") from exc
    return {"written": True, "handoff_id": record.id,
            "scope": result["scope"], "checkpoint_id": result["checkpoint_id"]}


_REQUIRED_TEXT_SCHEMA = {"type": "string", "pattern": r"\S", "maxLength": 30000}
_DECISION_SCHEMA = {
    "type": "object", "description": "A decision to retain with its reasoning.",
    "properties": {
        "title": {**_REQUIRED_TEXT_SCHEMA, "description": "Short decision title."},
        "decision": {**_REQUIRED_TEXT_SCHEMA, "description": "The chosen action or approach."},
        "rationale": {**_REQUIRED_TEXT_SCHEMA, "description": "Why this choice was made."},
        "status": {"type": "string", "enum": ["agent_inferred", "user_asserted"],
                   "description": "Defaults to agent_inferred; verified requires an independent verifier."},
        "supersedes": {"type": "array", "items": {"type": "string"},
                       "description": "Existing decision IDs this decision replaces."},
        "alternatives": {"type": "array", "maxItems": 20,
                         "description": "Rejected alternatives and the reasons for rejecting them.",
                         "items": {"type": "object", "properties": {
                             "option": {**_REQUIRED_TEXT_SCHEMA, "description": "Rejected option."},
                             "reason_rejected": {"type": "string", "maxLength": 30000,
                                                 "description": "Why this option was rejected."}},
                             "required": ["option"], "additionalProperties": False}},
    },
    "required": ["title", "decision", "rationale"], "additionalProperties": False,
}

TOOLS = [
    {"name": "context_checkpoint", "description": "Store a Git-bound project checkpoint and optional decisions (writes).",
     "inputSchema": {"type": "object", "properties": {
         "project_scope": {"type": "string"}, "repo_path": {"type": "string"},
         "agent": {"type": "string"}, "label": {"type": "string"},
         "snapshot": {"type": "object", "description": "Current task state; custom keys are retained.",
                      "properties": {
                          "active_task": {"type": "string", "description": "Task currently in progress."},
                          "next_action": {"type": "string", "description": "Next action for the receiving agent."}},
                      "required": ["active_task", "next_action"], "additionalProperties": True},
         "evidence": {"type": "array", "maxItems": 30,
                      "description": "Evidence references; the server determines verification status.",
                      "items": {"type": "object", "properties": {
                          "kind": {"type": "string", "enum": ["file", "commit", "test", "url", "memory", "conversation"],
                                   "description": "Type of evidence reference."},
                          "locator": {**_REQUIRED_TEXT_SCHEMA, "description": "Location or identifier of the evidence."},
                          "description": {"type": "string", "maxLength": 30000,
                                          "description": "Optional explanation of the evidence."},
                          "id": {"description": "Optional reference ID; converted to a string, or generated if empty."}},
                          "required": ["kind", "locator"]}},
         "decisions": {"type": "array", "maxItems": 20, "description": "Decisions captured with this checkpoint.",
                       "items": {"anyOf": [_DECISION_SCHEMA, {
                           "type": "string", "description": "A JSON-encoded decision object with the same required fields and limits."}]}},
         "parent_checkpoint": {"type": "string"}},
         "required": ["project_scope", "repo_path", "agent", "label", "snapshot"],
         "additionalProperties": False}},
    {"name": "context_resume", "description": "Read matching Git-bound project context (read-only).",
     "inputSchema": {"type": "object", "properties": {
         "project_scope": {"type": "string"}, "repo_path": {"type": "string"},
         "max_tokens": {"type": "integer", "minimum": 500, "maximum": 30000}},
         "required": ["project_scope", "repo_path"], "additionalProperties": False}},
    {"name": "context_handoff", "description": "Persist a validated context package for a target agent (writes).",
     "inputSchema": {"type": "object", "properties": {
         "project_scope": {"type": "string"}, "repo_path": {"type": "string"},
         "source_agent": {"type": "string"}, "target_agent": {"type": "string"},
         "task_summary": {"type": "string"},
         "max_tokens": {"type": "integer", "minimum": 500, "maximum": 30000}},
         "required": ["project_scope", "repo_path", "source_agent", "target_agent", "task_summary"],
         "additionalProperties": False}},
]


def _reply(req: dict) -> dict | None:
    method = req.get("method")
    msg_id = req.get("id")
    if method is None:
        raise ToolFault("invalid_request")
    if msg_id is None:  # Notifications have no responses.
        return None
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {
            "protocolVersion": PROTOCOL, "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "handoffstone-mcp", "version": _server_version()}}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}
    if method != "tools/call":
        return {"jsonrpc": "2.0", "id": msg_id, "error": {
            "code": -32601, "message": "Method not found"}}
    params = req.get("params", {})
    if not isinstance(params, dict) or not isinstance(params.get("arguments", {}), dict):
        return {"jsonrpc": "2.0", "id": msg_id, "error": {
            "code": -32602, "message": "Invalid params"}}
    name, args = params.get("name"), params.get("arguments", {})
    implementations = {"context_checkpoint": _checkpoint,
                       "context_resume": _resume, "context_handoff": _handoff}
    try:
        if name not in implementations:
            raise ToolFault("unknown_tool")
        _required_core()
        schema = next(t["inputSchema"] for t in TOOLS if t["name"] == name)
        if not set(args) <= set(schema["properties"]):
            raise ToolFault("unknown_argument")
        result = implementations[name](args)
        _guard_data(result)
        out = {"result": result}
        failed = False
    except ToolFault as exc:
        out = {"error": {"code": exc.code, **exc.details}}
        failed = True
    except Exception as exc:
        # Stable error taxonomy; never print user text, credentials or tracebacks.
        mapping = {"StoreCorruptionError": "store_corrupt",
                   "StoreUnavailableError": "store_unavailable",
                   "StoreWriteError": "store_write_failed",
                   "UnsafeContentError": "unsafe_content_rejected",
                   "InvalidScopeError": "invalid_project_scope",
                   "VerificationError": "verification_failed"}
        out = {"error": {"code": mapping.get(type(exc).__name__, "internal_error")}}
        failed = True
    return {"jsonrpc": "2.0", "id": msg_id, "result": {
        "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}],
        "isError": failed}}


def main() -> None:
    # stdout is exclusively for JSON-RPC messages, never debug prints.
    for raw in sys.stdin.buffer:
        if len(raw) > MAX_LINE:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": None, "error": {
                "code": -32600, "message": "Request too large"}}, separators=(",", ":")) + "\n")
            sys.stdout.flush()
            continue
        try:
            req = json.loads(raw)
            if not isinstance(req, dict) or req.get("jsonrpc") != "2.0":
                reply = {"jsonrpc": "2.0", "id": None, "error": {
                    "code": -32600, "message": "Invalid Request"}}
            else:
                reply = _reply(req)
        except (UnicodeDecodeError, json.JSONDecodeError):
            reply = {"jsonrpc": "2.0", "id": None, "error": {
                "code": -32700, "message": "Parse error"}}
        except ToolFault:
            reply = {"jsonrpc": "2.0", "id": req.get("id") if isinstance(req, dict) else None,
                     "error": {"code": -32600, "message": "Invalid Request"}}
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False, separators=(",", ":")) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
