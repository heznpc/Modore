#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Scree, Modore's session-and-residue audit module: judge what AI agents leave behind.

Like the rock debris that piles up at the foot of a slope, local agent session
stores, worktrees, and state directories accumulate under every run. Scree
maps and judges that debris field deterministically.

Answers, deterministically and without any LLM: which tools (Claude Code, Codex,
Gemini CLI, VS Code forks) worked in the same workspace or repository, when, and
how much of each store belongs to workspaces that no longer exist.

Privacy contract (metadata-only output):
- parses at most the leading JSONL lines of each session file in memory;
  message/content fields inside those lines are decoded but discarded — only
  the whitelisted metadata keys below are ever retained or emitted;
- nested subagent transcripts are never opened at all (stat() only);
- writes nothing; all output goes to stdout.

Judgment limits (preview-grade evidence, not deletion authorization):
- an "orphan" workspace may in fact have been moved, renamed, or unmounted;
- "rebuildable" trusts local remote-tracking refs, which can lag the live
  remote; any destructive consumer must revalidate before acting.

Content-reading commands (the deliberate exceptions to the no-content
contract above). Every one of them runs only when a person asks — never
on the app's own initiative, never during a scan — and every one masks by
default:
- `scree.py preserve <source>` writes a masked Markdown export of one
  transcript, the same shape as hydroject's `export`;
- `scree.py title <source>` returns one masked line: the first user
  request that says what the session was about, for display beside a
  deletion decision. It is the smallest content read and the only
  one whose output is retained anywhere, so it is capped to one short
  line and is never an input to a safety judgement.
- `scree.py titles` returns the same one masked line for many named
  sessions in one pass, because a screen showing thirty rows should not
  pay thirty process spawns for their labels. A batch of explicit
  targets is still not a bulk read of the disk: nothing is discovered
  here, and the caller names every source.
- `scree.py search <query>` looks for a phrase across every session and
  returns masked snippets with the coverage the answer rests on. The one
  exception that is not scoped to named sessions -- it cannot be, since
  finding which session matters is the question -- so it is scoped by the
  query instead: it runs only on an explicit search and no verdict reads it.
  `--use-index` reuses a private content-derived local trigram index and source
  fingerprints. It stores no full transcripts, snippets or queries. Without
  that flag, no search data is retained.
- `scree.py evidence <query>` answers "how was this handled before" from
  four separate sources -- what was said, provider tool invocations and
  their correlated outcomes, Modore cleanup receipts, and free-space
  observations. They are returned in four lists and never summed: a
  mention is not an invocation, a requested call is not a completed one,
  and no arrow is drawn between a cleanup receipt and later free space.
- `scree.py bind <workspace> --deep` reads transcript bodies to find
  file-access evidence, and emits only whether such evidence exists.
- `scree.py inspect <source>` returns one session's conversation for
  display -- masked, per-turn capped, recent-window only. The viewer the
  display commands imply: judgment stays metadata-only, but the owner can
  always look at what the machine already holds. Never an input to any
  verdict.
- `scree.py inspect-many --sources <json>` applies the same display contract
  to the explicitly named physical fragments of one logical Codex task. It
  verifies their provider identity and removes replayed event IDs.
Raw backup commands are a separate, explicit exception: `backup` copies one
named Claude Code/Codex transcript or one Claude Desktop conversation unit and
its owned sidecars byte-for-byte only with --include-sensitive. `backup-verify` hashes an explicitly named
archive; `backup-restore` writes it to a NEW directory, never over live state.
These commands do not mask or encrypt the archive, contact a model, delete a
source, or grant permission to reclaim anything. No audit invokes them.
Everything above this line in the module never calls any of them.
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import errno
import fcntl
import hashlib
import importlib.util
import io
import json
import math
import os
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import time
import unicodedata
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping, Optional
from urllib.parse import unquote, urlparse

# ``json.JSONDecodeError`` is only one ValueError shape from json.loads.
# Python's integer conversion guard and deeply nested provider data raise
# ValueError/RecursionError instead; every local-data parser must treat those
# as damaged input rather than aborting an entire inspect/search/backup run.
JSON_PARSE_ERRORS = (ValueError, UnicodeDecodeError, RecursionError)
JSON_FILE_ERRORS = (OSError, ValueError, UnicodeDecodeError, RecursionError)


def _is_utf8_text(value: str) -> bool:
    """Whether provider text is a Unicode scalar sequence usable on the wire."""
    try:
        value.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False

# The only keys ever copied out of a session line. Everything else is dropped
# unread so prompts, code, and command content can never reach the output.
CLAUDE_META_KEYS = ("cwd", "gitBranch", "sessionId")
CODEX_META_KEYS = ("id", "cwd")
CLAUDE_SCAN_LINES = 25
MAX_LINE_BYTES = 65536
SESSION_DISCOVERY_MAX_ENTRIES = 50000
SESSION_DISCOVERY_MAX_DEPTH = 16
SESSION_METADATA_MAX_BYTES = 4 * 1024 * 1024
GEMINI_CHAT_METADATA_PREFIX_BYTES = 64 * 1024
SESSION_CONTENT_MAX_BYTES = 32 * 1024 * 1024
SEARCH_PROBE_MAX_BYTES = 32 * 1024 * 1024
SEARCH_IO_CHUNK_BYTES = 64 * 1024

# Claude Desktop's Code surface is a separate store from Claude Code.  One
# conversation is a metadata JSON beside a same-named directory; the hundreds
# of JSONL files below that directory are its transcript, audit trail, queues,
# and subagents, not hundreds of conversations.  Keep the path spelling in one
# place so listing, inspection, search, and original backup cannot drift.
CLAUDE_DESKTOP_LOCAL_SESSIONS = (
    "Library", "Application Support", "Claude", "local-agent-mode-sessions",
)
CLAUDE_DESKTOP_PROVIDER = "claude-desktop"
CLAUDE_DESKTOP_TOOL = "Claude Desktop"
# These provider-owned namespaces sit beside conversation metadata, not below
# a local_* conversation unit. Their plugin/cache depth says nothing about
# whether every conversation was discovered. Keep the exclusions positional:
# an unknown namespace elsewhere still receives the usual bounded scan.
CLAUDE_DESKTOP_ORG_AUXILIARY_DIRECTORIES = frozenset({
    "cowork_plugins", "rpm", "backups", "debug", ".claude.json.lock",
})
CLAUDE_DESKTOP_METADATA_MAX_BYTES = 4 * 1024 * 1024
CLAUDE_DESKTOP_METADATA_TOTAL_BYTES = 64 * 1024 * 1024
CLAUDE_DESKTOP_METADATA_MAX_FILES = 4096
CLAUDE_DESKTOP_SELECTED_FOLDERS_MAX = 64
CLAUDE_DESKTOP_LOCATION_MAX_CHARS = 4096
CLAUDE_DESKTOP_ID_MAX_CHARS = 256
CLAUDE_DESKTOP_TITLE_MAX_CHARS = 4096
# Desktop stores Unix epoch milliseconds. Values outside this deliberately
# generous range are damaged metadata, not dates: Python can serialize an
# arbitrary-size integer that Foundation's JSON parser cannot represent.
CLAUDE_DESKTOP_TIMESTAMP_MAX_MS = 4_102_444_800_000  # 2100-01-01 UTC
CLAUDE_DESKTOP_NAMESPACE_MAX_ENTRIES = 50000
CLAUDE_DESKTOP_PRIMARY_SCAN_MAX_ENTRIES = 50000
CLAUDE_DESKTOP_BIND_MAX_FILES = 50000
CLAUDE_DESKTOP_WORKSPACE_PROBE_SECONDS = 0.50
CLAUDE_DESKTOP_WORKSPACE_PROBE_MAX_BYTES = 4 * 1024 * 1024
WORKSPACE_PATHS_STORE = "Workspace paths"

# Retention judgment thresholds (observation-based estimates, never vendor claims).
RETENTION_MIN_SESSIONS = 5      # below this a window cannot be inferred honestly
ROLLING_WINDOW_DAYS = (20, 45)  # oldest-session age in this band suggests auto-cleanup
EXPIRY_SOON_DAYS = 7            # sessions this close to the inferred window are flagged
STALLED_STORE_DAYS = 21         # no new session for this long → store no longer written

# Stable provider ids for the fork labels, so a display name change in
# `VSCODE_FORKS` cannot silently invalidate manifests already on disk.
VSCODE_PROVIDER_IDS = {
    "VS Code": "vscode",
    "Kiro": "kiro",
    "Cursor": "cursor",
    "Windsurf": "windsurf",
    "Antigravity": "antigravity",
}

VSCODE_FORKS = (
    ("VS Code", "Code"),
    ("Kiro", "Kiro"),
    ("Cursor", "Cursor"),
    ("Windsurf", "Windsurf"),
    ("Antigravity", "Antigravity"),
)


def _read_json_line(handle) -> Optional[dict]:
    line = handle.readline(MAX_LINE_BYTES)
    if not line:
        return None
    try:
        parsed = json.loads(line)
    # Python's JSON integer conversion can raise ValueError for an attacker-
    # sized numeric literal. Deeply nested input can similarly raise
    # RecursionError. A damaged record must never abort the whole local index.
    except JSON_PARSE_ERRORS:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def normalize_repo_url(url: str) -> str:
    """Reduce https/ssh remote forms to a stable host/owner/name key."""
    cleaned = url.strip()
    cleaned = re.sub(r"\.git/?$", "", cleaned)
    scheme = re.match(r"^[a-z+]+://(?:[^/@]*@)?(?P<host>[^/:]+)(?::\d+)?/(?P<path>.+)$", cleaned)
    if scheme:
        return f"{scheme.group('host')}/{scheme.group('path')}"
    ssh = re.match(r"^(?:[^@]+@)?(?P<host>[^:/]+):(?P<path>.+)$", cleaned)
    if ssh:
        return f"{ssh.group('host')}/{ssh.group('path')}"
    return cleaned


def _canon_workspace(path: str) -> str:
    return path.rstrip("/") or "/"


def _uri_to_path(uri: str) -> Optional[str]:
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return None
    return _canon_workspace(unquote(parsed.path))


def _record(tool: str, kind: str, source: Path, workspace: Optional[str], *,
            repo_url: Optional[str] = None, branch: Optional[str] = None,
            provider: Optional[str] = None,
            session_id: Optional[str] = None,
            weight: int = 1,
            source_info: Optional[os.stat_result] = None) -> dict:
    source_stat = source_info or source.lstat()
    record = {
        "tool": tool,
        "kind": kind,
        "source": str(source),
        "workspace": _canon_workspace(workspace) if workspace else None,
        "repo_url": normalize_repo_url(repo_url) if repo_url else None,
        "branch": branch,
        "size_bytes": source_stat.st_size,
        "last_active": source_stat.st_mtime,
        "weight": weight,
    }
    if provider is not None:
        record["provider"] = provider
    if session_id is not None:
        record["session_id"] = session_id
    return record


@dataclass(frozen=True)
class _DiscoveredRegularFile:
    path: Path
    info: os.stat_result


def _incomplete_store_status(root: Path, store: str, *, count: int = 0) -> dict:
    """Classify a store root without following a hostile replacement."""
    try:
        root_info = root.lstat()
    except FileNotFoundError:
        status = "missing"
        unrecognized = 0
    except OSError:
        status = "unreadable"
        unrecognized = 0
    else:
        status = "unrecognized" if not stat.S_ISDIR(root_info.st_mode) else "unreadable"
        unrecognized = 1 if status == "unrecognized" else 0
    return {"store": store, "status": status, "count": count,
            "unrecognized": unrecognized}


def _discover_regular_files_nofollow(
        root: Path, store: str, suffix: str, *,
        maximum_entries: int = SESSION_DISCOVERY_MAX_ENTRIES,
        maximum_depth: int = SESSION_DISCOVERY_MAX_DEPTH,
        ) -> tuple[list[_DiscoveredRegularFile], dict]:
    """Walk one provider namespace without crossing links or special files.

    A symlinked directory can hide an arbitrary second namespace and a FIFO
    with a transcript suffix can block forever when opened. Both are rejected
    from descriptor-relative metadata discovery and make coverage incomplete.
    """
    try:
        root_descriptor = _open_directory_nofollow(root)
    except (FileNotFoundError, NotADirectoryError, OSError, ValueError):
        return ([], _incomplete_store_status(root, store))

    try:
        if os.fstat(root_descriptor).st_uid != os.getuid():
            os.close(root_descriptor)
            return ([], {"store": store, "status": "unrecognized",
                         "count": 0, "unrecognized": 1})
    except OSError:
        os.close(root_descriptor)
        return ([], {"store": store, "status": "unreadable",
                     "count": 0, "unrecognized": 0})

    files: list[_DiscoveredRegularFile] = []
    # Keep only bounded relative names and the identity observed for each
    # component.  Keeping an open child descriptor for every queued sibling
    # makes a wide provider namespace consume one FD per directory and can
    # exhaust the process limit before the walk reaches those children.
    # Reopening from the pinned root at pop time keeps only the pinned root,
    # the current component, and the next component live at once.
    stack: list[
        tuple[tuple[str, ...], tuple[tuple[int, int], ...], int]
    ] = [((), (), 0)]
    entries_seen = 0
    unrecognized = 0
    unreadable = False
    truncated = False
    try:
        while stack:
            relative, expected_identities, depth = stack.pop()
            descriptor = -1
            try:
                try:
                    descriptor = os.dup(root_descriptor)
                except OSError:
                    unreadable = True
                    break
                reopen_failed = False
                for component, expected_identity in zip(
                        relative, expected_identities):
                    child = -1
                    try:
                        child = os.open(
                            component,
                            os.O_RDONLY | os.O_DIRECTORY
                            | os.O_NOFOLLOW | os.O_CLOEXEC,
                            dir_fd=descriptor,
                        )
                        opened = os.fstat(child)
                        current = os.stat(
                            component, dir_fd=descriptor,
                            follow_symlinks=False)
                        if (not stat.S_ISDIR(opened.st_mode)
                                or opened.st_uid != os.getuid()
                                or _stat_identity(opened)
                                != expected_identity
                                or _stat_identity(opened)
                                != _stat_identity(current)):
                            unrecognized += 1
                            reopen_failed = True
                            break
                        os.close(descriptor)
                        descriptor = child
                        child = -1
                    except OSError:
                        unreadable = True
                        reopen_failed = True
                        break
                    finally:
                        if child >= 0:
                            os.close(child)
                if reopen_failed:
                    continue
                try:
                    with os.scandir(descriptor) as iterator:
                        for entry in iterator:
                            if entries_seen >= maximum_entries:
                                truncated = True
                                break
                            entries_seen += 1
                            name = entry.name
                            try:
                                info = os.stat(
                                    name, dir_fd=descriptor,
                                    follow_symlinks=False)
                            except OSError:
                                unreadable = True
                                continue
                            mode = info.st_mode
                            if stat.S_ISLNK(mode):
                                # A linked directory may contain arbitrarily
                                # many sessions; ignoring it while claiming
                                # completeness is a false negative even if its
                                # own name has no transcript suffix.
                                unrecognized += 1
                                continue
                            if stat.S_ISDIR(mode):
                                if depth >= maximum_depth:
                                    truncated = True
                                    continue
                                child = -1
                                try:
                                    child = os.open(
                                        name,
                                        os.O_RDONLY | os.O_DIRECTORY
                                        | os.O_NOFOLLOW | os.O_CLOEXEC,
                                        dir_fd=descriptor,
                                    )
                                    opened = os.fstat(child)
                                    current = os.stat(
                                        name, dir_fd=descriptor,
                                        follow_symlinks=False)
                                    if (not stat.S_ISDIR(opened.st_mode)
                                            or opened.st_uid != os.getuid()
                                            or _stat_identity(opened)
                                            != _stat_identity(current)):
                                        unrecognized += 1
                                        os.close(child)
                                        child = -1
                                        continue
                                    stack.append((
                                        (*relative, name),
                                        (*expected_identities,
                                         _stat_identity(opened)),
                                        depth + 1,
                                    ))
                                except OSError:
                                    unreadable = True
                                finally:
                                    if child >= 0:
                                        os.close(child)
                                continue
                            if not name.endswith(suffix):
                                continue
                            if (not stat.S_ISREG(mode)
                                    or info.st_uid != os.getuid()
                                    or info.st_nlink != 1):
                                unrecognized += 1
                                continue
                            files.append(_DiscoveredRegularFile(
                                root.joinpath(*relative, name), info))
                except OSError:
                    unreadable = True
                    continue
            finally:
                if descriptor >= 0:
                    os.close(descriptor)
            if truncated:
                break
    finally:
        os.close(root_descriptor)

    status = (
        "truncated" if truncated else
        "unreadable" if unreadable else
        "unrecognized" if unrecognized else
        "ok"
    )
    return (sorted(files, key=lambda item: str(item.path)), {
        "store": store,
        "status": status,
        "count": len(files),
        "unrecognized": unrecognized,
    })


def _open_regular_nofollow(
        path: Path, *, allowed_uids: Optional[set[int]] = None,
        ) -> tuple[Optional[int], Optional[os.stat_result], str]:
    """Pin one regular leaf through a no-follow parent descriptor."""
    owners = {os.getuid()} if allowed_uids is None else allowed_uids
    parent_descriptor = -1
    descriptor = -1
    try:
        parent_descriptor = _open_directory_nofollow(path.parent)
        descriptor = os.open(
            path.name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            dir_fd=parent_descriptor,
        )
        opened = os.fstat(descriptor)
        named = os.stat(
            path.name, dir_fd=parent_descriptor, follow_symlinks=False)
        if (not stat.S_ISREG(opened.st_mode)
                or opened.st_uid not in owners
                or opened.st_nlink != 1
                or _stat_identity(opened) != _stat_identity(named)):
            os.close(descriptor)
            descriptor = -1
            return (None, None, "unrecognized")
        result = descriptor
        descriptor = -1
        return (result, opened, "ok")
    except FileNotFoundError:
        return (None, None, "missing")
    except PermissionError:
        return (None, None, "unreadable")
    except (OSError, ValueError):
        return (None, None, "unrecognized")
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if parent_descriptor >= 0:
            os.close(parent_descriptor)


def _read_regular_bytes_nofollow(
        path: Path, maximum_bytes: int, *, prefix: bool = False,
        allowed_uids: Optional[set[int]] = None,
        ) -> tuple[Optional[bytes], Optional[os.stat_result], str]:
    descriptor, before, status = _open_regular_nofollow(
        path, allowed_uids=allowed_uids)
    if descriptor is None or before is None:
        return (None, None, status)
    try:
        if not prefix and before.st_size > maximum_bytes:
            return (None, before, "truncated")
        with os.fdopen(os.dup(descriptor), "rb") as handle:
            raw = handle.read(maximum_bytes if prefix else maximum_bytes + 1)
        after = os.fstat(descriptor)
        if _stat_signature(before) != _stat_signature(after):
            return (None, after, "unrecognized")
        if not prefix and len(raw) > maximum_bytes:
            return (None, after, "truncated")
        return (raw, after, "ok")
    except OSError:
        return (None, before, "unreadable")
    finally:
        os.close(descriptor)


def _claude_desktop_root(home: Path) -> Path:
    return home.joinpath(*CLAUDE_DESKTOP_LOCAL_SESSIONS)


@dataclass(frozen=True)
class _ClaudeDesktopMetadataSnapshot:
    path: Path
    raw: bytes
    metadata_info: os.stat_result
    unit_info: os.stat_result


def _claude_desktop_metadata_scan(
        home: Path) -> tuple[list[_ClaudeDesktopMetadataSnapshot], dict]:
    """Read bounded Desktop metadata through one no-follow descriptor walk."""
    original_home = home.expanduser().absolute()
    store = {
        "store": CLAUDE_DESKTOP_TOOL,
        "status": "ok",
        "count": 0,
        "unrecognized": 0,
    }
    directory_flags = (
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)

    descriptor = -1
    try:
        # Resolve only the caller-supplied home spelling. macOS commonly
        # presents the same home through aliases such as /var -> /private/var;
        # every store component below the canonical home remains no-follow.
        canonical_home = original_home.resolve(strict=True)
        descriptor = _open_directory_nofollow(canonical_home)
        home_info = os.fstat(descriptor)
        if home_info.st_uid != os.getuid():
            raise OSError("home directory is not owned by current user")
        home_device = home_info.st_dev
    except FileNotFoundError:
        if descriptor >= 0:
            os.close(descriptor)
        store["status"] = "missing"
        return ([], store)
    except OSError:
        if descriptor >= 0:
            os.close(descriptor)
        store["status"] = "unreadable"
        return ([], store)

    root = _claude_desktop_root(canonical_home)
    # Open the fixed store root one component at a time. No later operation
    # reopens any namespace path, so swapping a parent for a symlink cannot
    # redirect discovery or metadata reads.
    try:
        for component in CLAUDE_DESKTOP_LOCAL_SESSIONS:
            child = -1
            try:
                child = os.open(
                    component, directory_flags, dir_fd=descriptor)
                child_info = os.fstat(child)
                named_child = os.stat(
                    component, dir_fd=descriptor,
                    follow_symlinks=False)
                if (not stat.S_ISDIR(child_info.st_mode)
                        or child_info.st_uid != os.getuid()
                        or child_info.st_dev != home_device
                        or _stat_identity(child_info)
                        != _stat_identity(named_child)):
                    os.close(child)
                    store["status"] = "unrecognized"
                    store["unrecognized"] = 1
                    os.close(descriptor)
                    return ([], store)
            except FileNotFoundError:
                if child >= 0:
                    os.close(child)
                store["status"] = "missing"
                os.close(descriptor)
                return ([], store)
            except OSError:
                if child >= 0:
                    os.close(child)
                try:
                    named = os.stat(
                        component, dir_fd=descriptor,
                        follow_symlinks=False)
                except OSError:
                    store["status"] = "unreadable"
                else:
                    store["status"] = (
                        "unrecognized"
                        if stat.S_ISLNK(named.st_mode)
                        else "unreadable"
                    )
                    if store["status"] == "unrecognized":
                        store["unrecognized"] = 1
                os.close(descriptor)
                return ([], store)
            os.close(descriptor)
            descriptor = child
    except BaseException:
        os.close(descriptor)
        raise

    snapshots: list[_ClaudeDesktopMetadataSnapshot] = []
    unreadable = False
    truncated = False
    unrecognized = int(store["unrecognized"])
    attempted_bytes = 0
    candidates_seen = 0
    entries_seen = 0
    budget_exhausted = False
    metadata_unit_paths: set[tuple[str, ...]] = set()
    conversation_unit_paths: set[tuple[str, ...]] = set()
    directory_signatures: dict[tuple[str, ...], tuple[int, int, int, int, int, int, int]] = {
        (): _stat_signature(os.fstat(descriptor)),
    }

    def read_candidate(
            parent_descriptor: int, relative_parts: tuple[str, ...],
            name: str, remaining_bytes: int
            ) -> tuple[Optional[_ClaudeDesktopMetadataSnapshot], str, int]:
        path = root.joinpath(*relative_parts, name)
        try:
            file_descriptor = os.open(
                name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=parent_descriptor,
            )
        except FileNotFoundError:
            return (None, "unrecognized", 0)
        except OSError:
            try:
                named = os.stat(
                    name, dir_fd=parent_descriptor,
                    follow_symlinks=False)
            except OSError:
                return (None, "unreadable", 0)
            return (None, "unrecognized"
                    if stat.S_ISLNK(named.st_mode) else "unreadable", 0)
        try:
            before = os.fstat(file_descriptor)
            if (not stat.S_ISREG(before.st_mode)
                    or before.st_uid != os.getuid()
                    or before.st_dev != home_device
                    or before.st_nlink != 1
                    or before.st_size > CLAUDE_DESKTOP_METADATA_MAX_BYTES):
                return (None, "unrecognized", 0)
            if before.st_size > remaining_bytes:
                return (None, "truncated", 0)
            with os.fdopen(os.dup(file_descriptor), "rb") as handle:
                raw = handle.read(CLAUDE_DESKTOP_METADATA_MAX_BYTES + 1)
            after = os.fstat(file_descriptor)
            try:
                named = os.stat(
                    name, dir_fd=parent_descriptor,
                    follow_symlinks=False)
            except OSError:
                return (None, "unrecognized", len(raw))
            if (len(raw) > CLAUDE_DESKTOP_METADATA_MAX_BYTES
                    or _stat_signature(before) != _stat_signature(after)
                    or _stat_signature(after) != _stat_signature(named)):
                return (None, "unrecognized", len(raw))
        finally:
            os.close(file_descriptor)

        unit_name = Path(name).stem
        try:
            unit_descriptor = os.open(
                unit_name, directory_flags, dir_fd=parent_descriptor)
        except FileNotFoundError:
            return (None, "unrecognized", len(raw))
        except OSError:
            try:
                named_unit = os.stat(
                    unit_name, dir_fd=parent_descriptor,
                    follow_symlinks=False)
            except OSError:
                return (None, "unreadable", len(raw))
            return (None, "unrecognized"
                    if stat.S_ISLNK(named_unit.st_mode) else "unreadable",
                    len(raw))
        try:
            unit_info = os.fstat(unit_descriptor)
            named_unit = os.stat(
                unit_name, dir_fd=parent_descriptor,
                follow_symlinks=False)
            if (not stat.S_ISDIR(unit_info.st_mode)
                    or unit_info.st_uid != os.getuid()
                    or unit_info.st_dev != home_device
                    or _stat_identity(unit_info) != _stat_identity(named_unit)):
                return (None, "unrecognized", len(raw))
        except OSError:
            return (None, "unreadable", len(raw))
        finally:
            os.close(unit_descriptor)
        return (
            _ClaudeDesktopMetadataSnapshot(
                path, raw, after, unit_info),
            "ok",
            len(raw),
        )

    def scan_directory(
            current_descriptor: int, relative_parts: tuple[str, ...],
            depth: int) -> None:
        nonlocal attempted_bytes, budget_exhausted, candidates_seen
        nonlocal entries_seen, truncated, unreadable, unrecognized
        try:
            entries_context = os.scandir(current_descriptor)
        except OSError:
            unreadable = True
            return
        with entries_context as entries:
            # Output is sorted after the walk. Streaming here keeps a corrupt
            # namespace from materialising all entries, and immediate recursion
            # holds only one descriptor per depth rather than per sibling.
            for entry in entries:
                entries_seen += 1
                if entries_seen > CLAUDE_DESKTOP_NAMESPACE_MAX_ENTRIES:
                    truncated = True
                    budget_exhausted = True
                    return
                if budget_exhausted:
                    return
                name = entry.name
                path_parts = (*relative_parts, name)
                try:
                    if name.startswith("local_"):
                        if name.endswith(".json"):
                            metadata_unit_paths.add(
                                (*relative_parts, Path(name).stem))
                            candidates_seen += 1
                            if (candidates_seen
                                    > CLAUDE_DESKTOP_METADATA_MAX_FILES):
                                truncated = True
                                budget_exhausted = True
                                return
                            snapshot, status, bytes_read = read_candidate(
                                current_descriptor, relative_parts, name,
                                CLAUDE_DESKTOP_METADATA_TOTAL_BYTES
                                - attempted_bytes)
                            attempted_bytes += bytes_read
                            if status == "truncated":
                                truncated = True
                                budget_exhausted = True
                                return
                            if status == "ok" and snapshot is not None:
                                snapshots.append(snapshot)
                            elif status == "unreadable":
                                unreadable = True
                            else:
                                unrecognized += 1
                        elif entry.is_dir(follow_symlinks=False):
                            # Same-named local_* directories are conversation
                            # bodies, never metadata namespaces. Record them so
                            # an orphaned body cannot disappear as a complete
                            # zero-session scan after its metadata is deleted.
                            conversation_unit_paths.add(path_parts)
                        else:
                            unrecognized += 1
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if ((not relative_parts and name == "skills-plugin")
                                or (len(relative_parts) == 2
                                    and name in
                                    CLAUDE_DESKTOP_ORG_AUXILIARY_DIRECTORIES)):
                            continue
                        if depth >= 3:
                            truncated = True
                            continue
                        child_descriptor = -1
                        try:
                            child_descriptor = os.open(
                                name, directory_flags,
                                dir_fd=current_descriptor)
                            child_info = os.fstat(child_descriptor)
                            named_child = os.stat(
                                name, dir_fd=current_descriptor,
                                follow_symlinks=False)
                            if (_stat_identity(child_info)
                                    != _stat_identity(named_child)
                                    or child_info.st_dev != home_device):
                                unreadable = True
                                continue
                            directory_signatures[path_parts] = _stat_signature(
                                child_info)
                            scan_directory(
                                child_descriptor, path_parts, depth + 1)
                        except OSError:
                            unreadable = True
                        finally:
                            if child_descriptor >= 0:
                                os.close(child_descriptor)
                    elif entry.is_symlink():
                        unrecognized += 1
                except OSError:
                    unreadable = True

    def namespace_is_stable() -> bool:
        """Revalidate every scanned namespace, unit, file, and visible root."""
        for relative_parts, expected in directory_signatures.items():
            current = os.dup(descriptor)
            try:
                for component in relative_parts:
                    child = -1
                    try:
                        child = os.open(
                            component, directory_flags, dir_fd=current)
                        opened = os.fstat(child)
                        named = os.stat(
                            component, dir_fd=current,
                            follow_symlinks=False)
                    except BaseException:
                        if child >= 0:
                            os.close(child)
                        raise
                    os.close(current)
                    current = child
                    if (not stat.S_ISDIR(opened.st_mode)
                            or opened.st_dev != home_device
                            or _stat_identity(opened)
                            != _stat_identity(named)):
                        return False
                if _stat_signature(os.fstat(current)) != expected:
                    return False
            finally:
                os.close(current)

        # A metadata file can be rewritten in place without changing its
        # parent directory's mtime.  Directory-only revalidation would then
        # publish a stale workspace while claiming complete coverage.  Reopen
        # every metadata/unit pair below the pinned store fd and require the
        # same identities and full signatures that produced the snapshot.
        for snapshot in snapshots:
            try:
                relative = snapshot.path.relative_to(root)
            except ValueError:
                return False
            current = os.dup(descriptor)
            metadata_descriptor = -1
            unit_descriptor = -1
            try:
                for component in relative.parts[:-1]:
                    child = -1
                    try:
                        child = os.open(
                            component, directory_flags, dir_fd=current)
                        opened = os.fstat(child)
                        named = os.stat(
                            component, dir_fd=current,
                            follow_symlinks=False)
                    except BaseException:
                        if child >= 0:
                            os.close(child)
                        raise
                    os.close(current)
                    current = child
                    if (not stat.S_ISDIR(opened.st_mode)
                            or opened.st_dev != home_device
                            or _stat_identity(opened)
                            != _stat_identity(named)):
                        return False
                metadata_descriptor = os.open(
                    relative.name,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                    | os.O_CLOEXEC,
                    dir_fd=current,
                )
                metadata_opened = os.fstat(metadata_descriptor)
                metadata_named = os.stat(
                    relative.name, dir_fd=current,
                    follow_symlinks=False)
                if (not stat.S_ISREG(metadata_opened.st_mode)
                        or metadata_opened.st_dev != home_device
                        or metadata_opened.st_nlink != 1
                        or _stat_signature(metadata_opened)
                        != _stat_signature(snapshot.metadata_info)
                        or _stat_signature(metadata_named)
                        != _stat_signature(snapshot.metadata_info)):
                    return False
                unit_descriptor = os.open(
                    relative.stem, directory_flags, dir_fd=current)
                unit_opened = os.fstat(unit_descriptor)
                unit_named = os.stat(
                    relative.stem, dir_fd=current,
                    follow_symlinks=False)
                if (not stat.S_ISDIR(unit_opened.st_mode)
                        or unit_opened.st_dev != home_device
                        or _stat_signature(unit_opened)
                        != _stat_signature(snapshot.unit_info)
                        or _stat_identity(unit_named)
                        != _stat_identity(snapshot.unit_info)):
                    return False
            finally:
                for opened_descriptor in (
                        unit_descriptor, metadata_descriptor, current):
                    if opened_descriptor >= 0:
                        os.close(opened_descriptor)

        visible = _open_directory_nofollow(canonical_home)
        try:
            for component in CLAUDE_DESKTOP_LOCAL_SESSIONS:
                child = -1
                try:
                    child = os.open(
                        component, directory_flags, dir_fd=visible)
                    opened = os.fstat(child)
                    named = os.stat(
                        component, dir_fd=visible,
                        follow_symlinks=False)
                except BaseException:
                    if child >= 0:
                        os.close(child)
                    raise
                os.close(visible)
                visible = child
                if (not stat.S_ISDIR(opened.st_mode)
                        or opened.st_dev != home_device
                        or _stat_identity(opened) != _stat_identity(named)):
                    return False
            return (_stat_signature(os.fstat(visible))
                    == directory_signatures[()])
        finally:
            os.close(visible)

    try:
        scan_directory(descriptor, (), 0)
        try:
            stable = namespace_is_stable()
        except OSError:
            stable = False
            unreadable = True
        if not stable:
            truncated = True
            snapshots.clear()
    finally:
        os.close(descriptor)

    unrecognized += len(conversation_unit_paths - metadata_unit_paths)
    store["unrecognized"] = unrecognized
    store["status"] = (
        "unreadable" if unreadable else
        "truncated" if truncated else
        "unrecognized" if unrecognized else
        "ok"
    )
    return (sorted(snapshots, key=lambda item: str(item.path)), store)


def _claude_desktop_metadata_files(home: Path) -> list[Path]:
    """Compatibility view for callers that need candidates but no coverage."""
    return [snapshot.path
            for snapshot in _claude_desktop_metadata_scan(home)[0]]


def _claude_desktop_metadata_for_path(path: Path) -> Optional[Path]:
    """The conversation metadata owning ``path``, without opening anything.

    A UI normally passes the top-level ``local_<id>.json``.  Accepting a path
    inside the matching directory as well keeps identity stable for callers
    that already hold the primary transcript: its id is still ``local_<id>``,
    never the especially collision-prone ``audit`` filename.
    """
    candidates = []
    if path.name.startswith("local_") and path.suffix == ".json":
        candidates.append(path)
    for parent in path.parents:
        if parent.name.startswith("local_"):
            candidates.append(parent.with_suffix(".json"))
    for metadata in candidates:
        if not any(parent.name == "local-agent-mode-sessions"
                   for parent in metadata.parents):
            continue
        if metadata.name.startswith("local_"):
            return metadata
    return None


def _claude_desktop_layout(
        path: Path, home: Optional[Path] = None
        ) -> tuple[Optional[Path], Optional[str], Optional[Path], str]:
    """Canonical home, store-relative metadata name, and canonical path."""
    metadata = _claude_desktop_metadata_for_path(path.expanduser().absolute())
    if metadata is None:
        return (None, None, None, "not-desktop")
    fixed = CLAUDE_DESKTOP_LOCAL_SESSIONS
    absolute = metadata.expanduser().absolute()
    relative: Optional[Path] = None
    canonical_home: Optional[Path] = None
    if home is not None:
        original_home = home.expanduser().absolute()
        try:
            canonical_home = original_home.resolve(strict=True)
        except OSError:
            return (None, None, None, "unreadable")
        for base in (original_home, canonical_home):
            try:
                candidate = absolute.relative_to(base)
            except ValueError:
                continue
            if candidate.parts[:len(fixed)] == fixed:
                relative = candidate
                break
    else:
        parts = absolute.parts
        for position in range(0, len(parts) - len(fixed) + 1):
            if tuple(parts[position:position + len(fixed)]) != fixed:
                continue
            home_parts = parts[:position]
            if not home_parts:
                continue
            try:
                canonical_home = Path(*home_parts).resolve(strict=True)
            except OSError:
                return (None, None, None, "unreadable")
            relative = Path(*parts[position:])
            break
    if canonical_home is None or relative is None:
        return (None, None, None, "unrecognized")
    if (relative.parts[:len(fixed)] != fixed
            or len(relative.parts) <= len(fixed)
            or relative.name != metadata.name):
        return (None, None, None, "unrecognized")
    relative_text = relative.as_posix()
    return (
        canonical_home,
        relative_text,
        canonical_home / relative,
        "ok",
    )


def _read_claude_desktop_metadata(
        path: Path, home: Optional[Path] = None) -> tuple[Optional[dict], str]:
    """Read the dedicated metadata object, returning no unfiltered fields.

    Callers copy only the explicit whitelist below.  The source object also
    contains account email, prompts, and remote MCP configuration; returning a
    status separately prevents a malformed object from being mistaken for an
    empty conversation.
    """
    canonical_home, relative, metadata, layout_status = (
        _claude_desktop_layout(path, home))
    if layout_status != "ok" or canonical_home is None or relative is None \
            or metadata is None:
        return (None, layout_status)
    home_descriptor = -1
    parent_descriptor = -1
    descriptor = -1
    try:
        home_descriptor = _open_directory_nofollow(canonical_home)
        home_info = os.fstat(home_descriptor)
        if home_info.st_uid != os.getuid():
            return (None, "unrecognized")
        parent_descriptor = os.dup(home_descriptor)
        for component in Path(relative).parts[:-1]:
            child = -1
            try:
                child = os.open(
                    component,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=parent_descriptor,
                )
                opened = os.fstat(child)
                named = os.stat(
                    component, dir_fd=parent_descriptor,
                    follow_symlinks=False)
                if (not stat.S_ISDIR(opened.st_mode)
                        or opened.st_dev != home_info.st_dev
                        or _stat_identity(opened) != _stat_identity(named)):
                    os.close(child)
                    child = -1
                    return (None, "unrecognized")
            except BaseException:
                if child >= 0:
                    os.close(child)
                raise
            os.close(parent_descriptor)
            parent_descriptor = child
            child = -1
        descriptor = os.open(
            Path(relative).name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            dir_fd=parent_descriptor,
        )
        before = os.fstat(descriptor)
        if (not stat.S_ISREG(before.st_mode)
                or before.st_uid != os.getuid()
                or before.st_dev != home_info.st_dev
                or before.st_nlink != 1
                or before.st_size > CLAUDE_DESKTOP_METADATA_MAX_BYTES):
            return (None, "unrecognized")
        with os.fdopen(os.dup(descriptor), "rb") as handle:
            if (not stat.S_ISREG(before.st_mode)
                    or before.st_size > CLAUDE_DESKTOP_METADATA_MAX_BYTES):
                return (None, "unrecognized")
            raw = handle.read(CLAUDE_DESKTOP_METADATA_MAX_BYTES + 1)
        after = os.fstat(descriptor)
        current = os.stat(
            Path(relative).name, dir_fd=parent_descriptor,
            follow_symlinks=False)
    except FileNotFoundError:
        return (None, "missing")
    except OSError:
        return (None, "unreadable")
    finally:
        for opened_descriptor in (descriptor, parent_descriptor, home_descriptor):
            if opened_descriptor >= 0:
                try:
                    os.close(opened_descriptor)
                except OSError:
                    pass
    if (len(raw) > CLAUDE_DESKTOP_METADATA_MAX_BYTES
            or _stat_signature(before) != _stat_signature(after)
            or _stat_signature(after) != _stat_signature(current)):
        return (None, "unrecognized")
    payload = _parse_claude_desktop_metadata(raw, metadata.stem)
    return ((payload, "ok") if payload is not None
            else (None, "unrecognized"))


def _open_claude_desktop_primary(
        path: Path, home: Optional[Path] = None
        ) -> tuple[Optional[int], Optional[Path], str]:
    """Open the primary transcript through the pinned home directory."""
    canonical_home, relative, metadata, status = _claude_desktop_layout(
        path, home)
    if status != "ok" or canonical_home is None or relative is None \
            or metadata is None:
        return (None, None, status)
    home_descriptor = -1
    parent_descriptor = -1
    metadata_descriptor = -1
    unit_descriptor = -1
    primary_descriptor = -1
    try:
        home_descriptor = _open_directory_nofollow(canonical_home)
        home_info = os.fstat(home_descriptor)
        if home_info.st_uid != os.getuid():
            return (None, None, "unrecognized")
        parent_descriptor = os.dup(home_descriptor)
        relative_path = Path(relative)
        for component in relative_path.parts[:-1]:
            child = -1
            try:
                child = os.open(
                    component,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=parent_descriptor,
                )
                opened = os.fstat(child)
                named = os.stat(
                    component, dir_fd=parent_descriptor,
                    follow_symlinks=False)
                if (not stat.S_ISDIR(opened.st_mode)
                        or opened.st_dev != home_info.st_dev
                        or _stat_identity(opened) != _stat_identity(named)):
                    os.close(child)
                    child = -1
                    return (None, None, "unrecognized")
            except BaseException:
                if child >= 0:
                    os.close(child)
                raise
            os.close(parent_descriptor)
            parent_descriptor = child
            child = -1

        metadata_descriptor = os.open(
            relative_path.name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            dir_fd=parent_descriptor,
        )
        metadata_before = os.fstat(metadata_descriptor)
        if (not stat.S_ISREG(metadata_before.st_mode)
                or metadata_before.st_uid != os.getuid()
                or metadata_before.st_dev != home_info.st_dev
                or metadata_before.st_nlink != 1
                or metadata_before.st_size
                > CLAUDE_DESKTOP_METADATA_MAX_BYTES):
            return (None, None, "unrecognized")
        with os.fdopen(os.dup(metadata_descriptor), "rb") as handle:
            raw = handle.read(CLAUDE_DESKTOP_METADATA_MAX_BYTES + 1)
        metadata_after = os.fstat(metadata_descriptor)
        metadata_named = os.stat(
            relative_path.name, dir_fd=parent_descriptor,
            follow_symlinks=False)
        if (len(raw) > CLAUDE_DESKTOP_METADATA_MAX_BYTES
                or _stat_signature(metadata_before)
                != _stat_signature(metadata_after)
                or _stat_signature(metadata_after)
                != _stat_signature(metadata_named)):
            return (None, None, "unrecognized")
        payload = _parse_claude_desktop_metadata(raw, metadata.stem)
        if payload is None:
            return (None, None, "unrecognized")
        cli_session_id = payload["cliSessionId"]
        if re.fullmatch(r"[A-Za-z0-9_-]+", cli_session_id) is None:
            return (None, None, "unrecognized")
        unit_name = relative_path.stem
        unit_descriptor = os.open(
            unit_name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=parent_descriptor,
        )
        unit_info = os.fstat(unit_descriptor)
        named_unit = os.stat(
            unit_name, dir_fd=parent_descriptor,
            follow_symlinks=False)
        if (not stat.S_ISDIR(unit_info.st_mode)
                or unit_info.st_uid != os.getuid()
                or unit_info.st_dev != home_info.st_dev
                or _stat_identity(unit_info) != _stat_identity(named_unit)):
            return (None, None, "unrecognized")

        entries_seen = 0
        primary_relative: Optional[Path] = None
        wanted_name = f"{cli_session_id}.jsonl"

        def scan_unit(current_descriptor: int, unit_parts: tuple[str, ...],
                      depth: int) -> bool:
            """Locate the unique primary with at most one fd per depth."""
            nonlocal entries_seen, primary_descriptor, primary_relative
            with os.scandir(current_descriptor) as entries:
                for entry in entries:
                    entries_seen += 1
                    if entries_seen > CLAUDE_DESKTOP_PRIMARY_SCAN_MAX_ENTRIES:
                        return False
                    name = entry.name
                    if entry.is_dir(follow_symlinks=False):
                        if depth >= BACKUP_MAX_DEPTH:
                            return False
                        child = -1
                        try:
                            child = os.open(
                                name,
                                os.O_RDONLY | os.O_DIRECTORY
                                | os.O_NOFOLLOW | os.O_CLOEXEC,
                                dir_fd=current_descriptor,
                            )
                            child_info = os.fstat(child)
                            named_child = os.stat(
                                name, dir_fd=current_descriptor,
                                follow_symlinks=False)
                            if (not stat.S_ISDIR(child_info.st_mode)
                                    or child_info.st_dev != home_info.st_dev
                                    or _stat_identity(child_info)
                                    != _stat_identity(named_child)):
                                return False
                            if not scan_unit(
                                    child, (*unit_parts, name), depth + 1):
                                return False
                        finally:
                            if child >= 0:
                                os.close(child)
                        continue
                    if name != wanted_name:
                        continue
                    candidate = -1
                    try:
                        candidate = os.open(
                            name,
                            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                            | os.O_CLOEXEC,
                            dir_fd=current_descriptor,
                        )
                        opened = os.fstat(candidate)
                        named = os.stat(
                            name, dir_fd=current_descriptor,
                            follow_symlinks=False)
                        if (not stat.S_ISREG(opened.st_mode)
                                or opened.st_uid != os.getuid()
                                or opened.st_dev != home_info.st_dev
                                or opened.st_nlink != 1
                                or _stat_signature(opened)
                                != _stat_signature(named)):
                            return False
                        if primary_descriptor >= 0:
                            return False
                        primary_descriptor = candidate
                        candidate = -1
                        primary_relative = Path(*unit_parts, name)
                    finally:
                        if candidate >= 0:
                            os.close(candidate)
            return True

        if not scan_unit(unit_descriptor, (), 0):
            return (None, None, "unrecognized")
        if primary_descriptor < 0 or primary_relative is None:
            return (None, None, "missing")
        metadata_final = os.fstat(metadata_descriptor)
        metadata_named_final = os.stat(
            relative_path.name, dir_fd=parent_descriptor,
            follow_symlinks=False)
        unit_named_final = os.stat(
            unit_name, dir_fd=parent_descriptor,
            follow_symlinks=False)
        if (_stat_signature(metadata_final)
                != _stat_signature(metadata_after)
                or _stat_signature(metadata_named_final)
                != _stat_signature(metadata_after)
                or not stat.S_ISDIR(unit_named_final.st_mode)
                or _stat_identity(unit_named_final)
                != _stat_identity(unit_info)):
            return (None, None, "unrecognized")
        result_descriptor = primary_descriptor
        primary_descriptor = -1
        return (
            result_descriptor,
            canonical_home / relative_path.with_suffix("") / primary_relative,
            "ok",
        )
    except FileNotFoundError:
        return (None, None, "missing")
    except (OSError, ValueError):
        return (None, None, "unreadable")
    finally:
        for opened_descriptor in (
                primary_descriptor, unit_descriptor, metadata_descriptor,
                parent_descriptor, home_descriptor):
            if opened_descriptor >= 0:
                try:
                    os.close(opened_descriptor)
                except OSError:
                    pass


def _parse_claude_desktop_metadata(raw: bytes, session_id: str) -> Optional[dict]:
    """Validate the stable Desktop conversation-unit identity shape.

    This pure parser is shared by the live store reader and ZIP verification.
    A backup is not complete merely because it contains a file named
    ``local_*.json``; the metadata must identify the unit and the one primary
    transcript that a person can actually resume.
    """
    if len(raw) > CLAUDE_DESKTOP_METADATA_MAX_BYTES:
        return None
    try:
        payload = json.loads(raw.decode("utf-8-sig"))
    # json.loads raises ValueError (including JSONDecodeError) when a numeric
    # literal exceeds Python's conversion guard, before the schema check below.
    except JSON_PARSE_ERRORS:
        return None
    if not isinstance(payload, dict):
        return None
    # A dedicated schema check is what keeps an arbitrary local_*.json plus a
    # directory from becoming an indexed conversation.  Extra fields are
    # expected and ignored; these identity/time/location fields are the stable
    # shape observed across every current unit.
    cli_session_id = payload.get("cliSessionId")
    cwd = payload.get("cwd")
    selected = payload.get("userSelectedFolders")
    title = payload.get("title")
    if (payload.get("sessionId") != session_id
            or len(session_id) > CLAUDE_DESKTOP_ID_MAX_CHARS
            or not _is_utf8_text(session_id)
            or re.fullmatch(r"local_[A-Za-z0-9_-]+", session_id) is None
            or not isinstance(cli_session_id, str)
            or not cli_session_id
            or len(cli_session_id) > CLAUDE_DESKTOP_ID_MAX_CHARS
            or not _is_utf8_text(cli_session_id)
            or re.fullmatch(r"[A-Za-z0-9_-]+", cli_session_id) is None
            or not isinstance(cwd, str)
            or not cwd
            or len(cwd) > CLAUDE_DESKTOP_LOCATION_MAX_CHARS
            or not _is_utf8_text(cwd)
            or type(payload.get("createdAt")) is not int
            or type(payload.get("lastActivityAt")) is not int
            or not 0 <= payload["createdAt"] <= CLAUDE_DESKTOP_TIMESTAMP_MAX_MS
            or not 0 <= payload["lastActivityAt"] <= CLAUDE_DESKTOP_TIMESTAMP_MAX_MS
            or not isinstance(selected, list)
            or len(selected) > CLAUDE_DESKTOP_SELECTED_FOLDERS_MAX
            or not all(isinstance(value, str)
                       and 0 < len(value) <= CLAUDE_DESKTOP_LOCATION_MAX_CHARS
                       and _is_utf8_text(value)
                       for value in selected)
            or (title is not None
                and (not isinstance(title, str)
                     or len(title) > CLAUDE_DESKTOP_TITLE_MAX_CHARS
                     or not _is_utf8_text(title)))):
        return None
    return payload


def _claude_desktop_primary_transcript(
        path: Path, home: Optional[Path] = None) -> tuple[Optional[Path], str]:
    """Resolve one Desktop conversation to its one person-visible JSONL.

    ``audit.jsonl``, subagent transcripts, queues, and every output remain
    sidecars.  The metadata's ``cliSessionId`` names the primary transcript;
    matching by that identity is what turns 423 JSONL files into the 94 actual
    conversations observed on this machine.
    """
    descriptor, primary, status = _open_claude_desktop_primary(path, home)
    if descriptor is not None:
        os.close(descriptor)
    return (primary, status)


def _safe_location(value: Any) -> Optional[dict]:
    """A path-shaped metadata value reduced to a bounded basename.

    The descriptor itself never stats an arbitrary provider path: a selected
    folder can be a sleeping network mount or a TCC-protected path. Existence
    remains unknown here; the one Work representative is checked separately in
    a timeout-isolated child process.
    """
    if (not isinstance(value, str) or not value or "\x00" in value
            or len(value) > CLAUDE_DESKTOP_LOCATION_MAX_CHARS):
        return None
    path = Path(value)
    return {"basename": path.name or path.anchor or "/", "exists": None}


def _desktop_epoch(value: Any, fallback: float) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # Claude Desktop records milliseconds since epoch.
        try:
            result = float(value) / 1000.0
            if not math.isfinite(result):
                return fallback
            # build_sessions formats this value with localtime. Validate here
            # so one corrupted metadata integer cannot abort the whole index.
            time.localtime(result)
            return result
        except (OverflowError, OSError, ValueError):
            return fallback
    return fallback


def _collect_claude_desktop_sessions_with_coverage(
        home: Path) -> tuple[list[dict], dict]:
    """Return Desktop conversations plus explicit discovery completeness."""
    records: list[dict] = []
    metadata_snapshots, store = _claude_desktop_metadata_scan(home)
    unreadable = store["status"] == "unreadable"
    truncated = store["status"] == "truncated"
    unrecognized = int(store["unrecognized"])
    parsed_snapshots: list[tuple[_ClaudeDesktopMetadataSnapshot, dict]] = []
    workspace_locations: list[str] = []
    for snapshot in metadata_snapshots:
        payload = _parse_claude_desktop_metadata(
            snapshot.raw, snapshot.path.stem)
        if payload is None:
            unrecognized += 1
            continue
        parsed_snapshots.append((snapshot, payload))
        cwd, selected_folders, _ = _desktop_binding_locations(payload)
        workspace_locations.extend(selected_folders or (() if cwd is None else (cwd,)))

    location_status, probe_complete = _desktop_location_statuses_isolated(
        workspace_locations)
    if not probe_complete:
        truncated = True

    for snapshot, payload in parsed_snapshots:
        metadata = snapshot.path
        metadata_info = snapshot.metadata_info
        unit_info = snapshot.unit_info
        fallback = max(metadata_info.st_mtime, unit_info.st_mtime)
        cwd = _safe_location(payload.get("cwd"))
        selected = [location for value in payload.get("userSelectedFolders", [])
                    for location in [_safe_location(value)] if location]
        workspace, workspace_exists = _desktop_index_workspace(
            payload, location_status)
        last_activity = _desktop_epoch(payload.get("lastActivityAt"), fallback)
        session_id = payload.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            session_id = metadata.stem
        title = payload.get("title") if isinstance(payload.get("title"), str) else None
        records.append({
            "kind": "session",
            "tool": CLAUDE_DESKTOP_TOOL,
            "provider": CLAUDE_DESKTOP_PROVIDER,
            "session_id": session_id,
            # The metadata JSON is the stable conversation-unit handle.  The
            # primary JSONL is an implementation detail resolved only by an
            # explicit content read.
            "source": str(metadata),
            # One representative provider-selected folder lets Work group the
            # conversation with its project. Other selected folders remain
            # binder-only so one conversation is never duplicated across Work
            # projects. The display descriptors below remain basename-only.
            "workspace": workspace,
            "workspace_exists": workspace_exists,
            # Listing must never recurse through a 2 GB sandbox. The exact
            # owned-unit byte count is produced by the explicit backup receipt;
            # this metadata byte count is intentionally marked incomplete.
            "size_bytes": metadata_info.st_size,
            "size_complete": False,
            "last_active": last_activity,
            "repo_url": None,
            "branch": None,
            "weight": 1,
            "desktop_metadata": {
                "title": mask_text(title, home) if title is not None else None,
                "createdAt": payload.get("createdAt")
                             if type(payload.get("createdAt")) is int else None,
                "lastActivityAt": payload.get("lastActivityAt")
                                  if type(payload.get("lastActivityAt")) is int else None,
                "cwd": cwd,
                "userSelectedFolders": selected,
            },
        })
    store.update({
        "status": (
            "unreadable" if unreadable else
            "truncated" if truncated else
            "unrecognized" if unrecognized else
            store["status"]
        ),
        "count": len(records),
        "unrecognized": unrecognized,
    })
    return (records, store)


def collect_claude_desktop_sessions(home: Path) -> list[dict]:
    """One whitelisted metadata record per Claude Desktop Code conversation."""
    return _collect_claude_desktop_sessions_with_coverage(home)[0]


def collect_codex(home: Path) -> tuple[list[dict], dict]:
    records: list[dict] = []
    unrecognized = 0
    roots = [home / ".codex" / "sessions", home / ".codex" / "archived_sessions"]
    seen_root = False
    root_statuses: list[str] = []
    for root in roots:
        discovered, discovery = _discover_regular_files_nofollow(
            root, "Codex", ".jsonl")
        if discovery["status"] == "missing":
            continue
        seen_root = True
        root_statuses.append(discovery["status"])
        unrecognized += int(discovery.get("unrecognized", 0))
        for candidate in discovered:
            path = candidate.path
            descriptor, opened, status = _open_regular_nofollow(path)
            if descriptor is None or opened is None:
                unrecognized += 1
                continue
            try:
                with os.fdopen(os.dup(descriptor), "rb") as handle:
                    first = _read_json_line(handle)
                after = os.fstat(descriptor)
            except OSError:
                unrecognized += 1
                continue
            finally:
                os.close(descriptor)
            if (_stat_signature(opened) != _stat_signature(after)
                    or _stat_identity(opened)
                    != _stat_identity(candidate.info)):
                unrecognized += 1
                continue
            payload = (first or {}).get("payload")
            if (first or {}).get("type") != "session_meta" or not isinstance(payload, dict):
                unrecognized += 1
                continue
            git = payload.get("git") if isinstance(payload.get("git"), dict) else {}
            # `id` is this task's identity. `session_id` is the root lineage
            # and is inherited by spawned subagents, so preferring it would
            # collapse every child task into the parent's conversation.
            session_id = payload.get("id") or payload.get("session_id")
            if not isinstance(session_id, str) or not session_id.strip():
                session_id = None
            elif len(session_id) > 256 or any(
                    ord(character) < 32 for character in session_id):
                session_id = None
            records.append(_record(
                "Codex", "session", path, payload.get("cwd"),
                repo_url=git.get("repository_url"), branch=git.get("branch"),
                provider="codex", session_id=session_id,
                source_info=opened))
    status_value = "missing"
    if seen_root:
        status_value = (
            "truncated" if "truncated" in root_statuses else
            "unreadable" if "unreadable" in root_statuses else
            "unrecognized" if "unrecognized" in root_statuses or unrecognized else
            "ok"
        )
    status = {"store": "Codex", "status": status_value,
              "count": len(records), "unrecognized": unrecognized}
    return records, status


# Claude derives a project directory name from the session's cwd by replacing
# every non-alphanumeric character -- not only the separators -- with a hyphen,
# then capping the result. '.', '_', spaces and every non-ASCII character all
# collapse to the same '-', so the encoding is lossy and cannot be inverted by
# string surgery.
CLAUDE_BUCKET_CAP = 200
_CLAUDE_BUCKET_UNSAFE = re.compile(r"[^a-zA-Z0-9]")
# Directories examined while resolving one bucket name. A bucket that needs
# more than this is left unresolved rather than resolved slowly.
_CLAUDE_BUCKET_BUDGET = 4096


def _encode_claude_project_dir(path: str) -> str:
    """The name Claude would file a session at this cwd under."""
    return _CLAUDE_BUCKET_UNSAFE.sub("-", path)[:CLAUDE_BUCKET_CAP]


def _decode_claude_project_dir(
        name: str, *, allow_directory_listing: bool = True) -> Optional[str]:
    """Resolve '-Users-ren-my-proj' back to the directory it was encoded from.

    Segmenting the name on hyphens and testing each candidate for existence is
    not enough, because a path component made only of non-alphanumeric
    characters encodes to hyphens and nothing else: a home directory and a
    two-character subdirectory of it differ by three hyphens and nothing more.
    And `Path(x) / ""` is `x`, so an
    empty segment tested as a directory reports that it exists and the walk
    stops early -- returning an *ancestor* of the real path, confidently and
    silently, exactly where the name is hardest to read. The ancestor is
    usually another live workspace, so every session and nested transcript
    filed under the bucket is misattributed to it.

    A component that encodes to itself -- every plain ASCII one -- is still
    tried by name, which costs one stat() and covers the ordinary case. Only
    when no name at a level matches is that one directory enumerated and its
    children matched on their encoded form, the way the app resolves it. A
    bucket that resolves to more than one directory is ambiguous by
    construction and is left unresolved: scree reports an unresolved workspace
    as unresolved, and that is the honest answer here.

    Automatic app indexing passes ``allow_directory_listing=False``. That
    preserves exact ASCII path resolution without opening arbitrary folders
    below ``/`` in the GUI's TCC context. The full ambiguity resolver remains
    available to explicit callers and its isolated contract tests.
    """
    if not name.startswith("-"):
        return None
    truncated = len(name) >= CLAUDE_BUCKET_CAP
    budget = {"nodes": 4096, "listings": 64}

    def spend(kind: str) -> bool:
        budget[kind] -= 1
        return budget[kind] >= 0

    def enumerate_matches(current: Path, rest: str) -> list[Path]:
        if not allow_directory_listing:
            return []
        if not spend("listings"):
            return []
        try:
            children = sorted(c for c in current.iterdir() if c.is_dir())
        except OSError:
            return []
        found: list[Path] = []
        for child in children:
            if not spend("nodes"):
                return found[:2]
            token = _encode_claude_project_dir(child.name)
            if rest == token or (truncated and token.startswith(rest)):
                found.append(child)
            elif rest.startswith(f"{token}-"):
                found.extend(resolve(child, rest[len(token) + 1:]))
            if len(found) > 1:
                return found[:2]
        return found

    def resolve(current: Path, rest: str) -> list[Path]:
        if not rest:
            return [current]
        found: list[Path] = []
        for cut in [i for i, ch in enumerate(rest) if ch == "-"] + [len(rest)]:
            head = rest[:cut]
            if not head or not spend("nodes"):
                continue
            child = current / head
            if not child.is_dir():
                continue
            found.extend(resolve(child, rest[cut + 1:]))
            if len(found) > 1:
                return found[:2]
        # Every name at this level failed, so the component here encodes to
        # something other than itself. Widen to this directory only.
        return found or enumerate_matches(current, rest)

    matches = resolve(Path("/"), name[1:])
    if len(matches) != 1:
        return None
    resolved = str(matches[0])
    # The walk may take a symlinked route ('/var' -> '/private/var'); only a
    # path that re-encodes to this bucket can be the one it names.
    return resolved if _encode_claude_project_dir(resolved) == name else None


def collect_claude(home: Path) -> tuple[list[dict], dict]:
    records: list[dict] = []
    root = home / ".claude" / "projects"
    discovered, discovery = _discover_regular_files_nofollow(
        root, "Claude", ".jsonl")
    if discovery["status"] == "missing":
        return records, discovery

    by_project: dict[str, list[_DiscoveredRegularFile]] = {}
    for candidate in discovered:
        try:
            relative = candidate.path.relative_to(root)
        except ValueError:
            discovery["unrecognized"] += 1
            continue
        if len(relative.parts) < 2:
            discovery["unrecognized"] += 1
            continue
        by_project.setdefault(relative.parts[0], []).append(candidate)

    unresolved = 0
    sessions = 0
    subtranscripts = 0
    for project_name, project_files in sorted(by_project.items()):
        project_dir = root / project_name
        # The transcript's own cwd is stronger evidence than Claude's lossy
        # bucket name and avoids filesystem-wide reverse lookup. Read every
        # top-level session first, then use a no-directory-listing fallback
        # only when the bucket contains no explicit cwd at all.
        pending_sessions: list[
            tuple[Path, Optional[str], Optional[str], set[str], os.stat_result]
        ] = []
        top_level = [candidate for candidate in project_files
                     if candidate.path.parent == project_dir]
        for candidate in sorted(top_level, key=lambda item: str(item.path)):
            path = candidate.path
            workspace = None
            branch = None
            identifiers = {path.stem}
            verified_info: Optional[os.stat_result] = None
            descriptor, before, open_status = _open_regular_nofollow(path)
            if descriptor is not None and before is not None:
                try:
                    with os.fdopen(os.dup(descriptor), "rb") as handle:
                        for _ in range(CLAUDE_SCAN_LINES):
                            line = _read_json_line(handle)
                            if line is None:
                                break
                            if isinstance(line.get("sessionId"), str) and line["sessionId"]:
                                identifiers.add(line["sessionId"])
                            if not workspace and isinstance(line.get("cwd"), str):
                                workspace = line["cwd"]
                                branch = line.get("gitBranch") \
                                    if isinstance(line.get("gitBranch"), str) else None
                                break
                    after = os.fstat(descriptor)
                    if (_stat_signature(before) != _stat_signature(after)
                            or _stat_identity(before)
                            != _stat_identity(candidate.info)):
                        workspace = None
                        branch = None
                        discovery["unrecognized"] += 1
                    else:
                        verified_info = after
                except OSError:
                    discovery["unrecognized"] += 1
                finally:
                    os.close(descriptor)
            else:
                if open_status == "unreadable":
                    # Discovery already pinned a current-owner, one-link
                    # regular leaf. Keep that session in the index so search
                    # can count the content failure instead of silently
                    # shrinking its denominator.
                    verified_info = candidate.info
                    if discovery["status"] == "ok":
                        discovery["status"] = "unreadable"
                else:
                    discovery["unrecognized"] += 1
            if verified_info is not None:
                pending_sessions.append(
                    (path, workspace, branch, identifiers, verified_info))

        # Never borrow one session's cwd for a different session that did not
        # record one. Distinct non-ASCII paths can share the same lossy bucket;
        # an explicit cwd proves only that session's location. A bucket-derived
        # fallback is admissible only when the bucket has no explicit cwd and
        # the restricted decoder independently identifies one exact path.
        fallback = None
        if pending_sessions and not any(
                workspace for _, workspace, _, _, _ in pending_sessions):
            fallback = _decode_claude_project_dir(
                project_dir.name, allow_directory_listing=False)

        owner_workspaces: dict[str, set[str]] = {}
        for path, workspace, branch, identifiers, source_info in pending_sessions:
            workspace = workspace or fallback
            if not workspace:
                unresolved += 1
            else:
                for identifier in identifiers:
                    owner_workspaces.setdefault(identifier, set()).add(workspace)
            records.append(_record(
                "Claude", "session", path, workspace, branch=branch,
                source_info=source_info))
            sessions += 1

        # Nested files are per-session subagent/workflow transcripts. Walk
        # without following links and attribute each subtree by its owning
        # session id. One lossy bucket may legitimately contain sessions from
        # different cwd values, so a bucket-wide first-cwd aggregate is unsafe.
        nested_by_workspace: dict[str, list[os.stat_result]] = {}
        observed_nested = 0
        for nested_candidate in project_files:
            nested = nested_candidate.path
            if nested.parent == project_dir:
                continue
            nested_descriptor, nested_info, _ = _open_regular_nofollow(nested)
            if nested_descriptor is None or nested_info is None:
                discovery["unrecognized"] += 1
                continue
            os.close(nested_descriptor)
            if _stat_identity(nested_info) != _stat_identity(
                    nested_candidate.info):
                discovery["unrecognized"] += 1
                continue
            try:
                owner = nested.relative_to(project_dir).parts[0]
            except (ValueError, IndexError):
                continue
            candidates = owner_workspaces.get(owner, set())
            owner_workspace = fallback or (
                next(iter(candidates)) if len(candidates) == 1 else None
            )
            observed_nested += 1
            if owner_workspace:
                nested_by_workspace.setdefault(owner_workspace, []).append(
                    nested_info)

        subtranscripts += observed_nested
        for workspace, nested_info in sorted(nested_by_workspace.items()):
            records.append({
                "tool": "Claude",
                "kind": "subtranscripts",
                "workspace": _canon_workspace(workspace),
                "repo_url": None,
                "branch": None,
                "size_bytes": sum(info.st_size for info in nested_info),
                "last_active": max(info.st_mtime for info in nested_info),
                "weight": 0,
            })
    unsafe = int(discovery.get("unrecognized", 0))
    status = discovery["status"]
    if status == "ok" and unsafe:
        status = "unrecognized"
    return records, {"store": "Claude", "status": status, "count": sessions,
                     "unrecognized": unsafe,
                     "unresolved_workspaces": unresolved,
                     "subtranscripts": subtranscripts}


def collect_vscode_forks(home: Path) -> tuple[list[dict], list[dict]]:
    records: list[dict] = []
    statuses: list[dict] = []
    for tool, dir_name in VSCODE_FORKS:
        root = home / "Library" / "Application Support" / dir_name / "User" / "workspaceStorage"
        discovered, discovery = _discover_regular_files_nofollow(
            root, tool, "workspace.json")
        if discovery["status"] == "missing":
            statuses.append(discovery)
            continue
        count = 0
        unrecognized = int(discovery.get("unrecognized", 0))
        for candidate in discovered:
            meta_path = candidate.path
            if meta_path.name != "workspace.json":
                continue
            raw, current, read_status = _read_regular_bytes_nofollow(
                meta_path, SESSION_METADATA_MAX_BYTES)
            if raw is None or current is None:
                unrecognized += 1
                if read_status == "truncated":
                    discovery["status"] = "truncated"
                continue
            try:
                meta = json.loads(raw.decode("utf-8-sig"))
            except JSON_FILE_ERRORS:
                unrecognized += 1
                continue
            if not isinstance(meta, dict):
                unrecognized += 1
                continue
            target = meta.get("folder") or meta.get("workspace")
            workspace = _uri_to_path(target) if isinstance(target, str) else None
            if not workspace:
                unrecognized += 1
                continue
            parent_descriptor = -1
            try:
                parent_descriptor = _open_directory_nofollow(meta_path.parent)
                parent_info = os.fstat(parent_descriptor)
                if parent_info.st_uid != os.getuid():
                    raise ValueError("workspace state directory owner changed")
            except (OSError, ValueError):
                unrecognized += 1
                continue
            finally:
                if parent_descriptor >= 0:
                    os.close(parent_descriptor)
            records.append(_record(
                tool, "workspace_state", meta_path.parent, workspace,
                source_info=parent_info))
            count += 1
        status = discovery["status"]
        if status == "ok" and unrecognized:
            status = "unrecognized"
        statuses.append({"store": tool, "status": status, "count": count,
                         "unrecognized": unrecognized})
    return records, statuses


def _gemini_registry(
        home: Path) -> tuple[Optional[dict], Optional[os.stat_result], dict]:
    registry = home / ".gemini" / "projects.json"
    raw, info, read_status = _read_regular_bytes_nofollow(
        registry, SESSION_METADATA_MAX_BYTES)
    if raw is None or info is None:
        status = "missing" if read_status == "missing" else (
            "truncated" if read_status == "truncated" else "unrecognized")
        return (None, info, {"store": "Gemini", "status": status,
                            "count": 0,
                            "unrecognized": 0 if status == "missing" else 1})
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except JSON_FILE_ERRORS:
        return (None, info, {"store": "Gemini", "status": "unrecognized",
                            "count": 0, "unrecognized": 1})
    if not isinstance(data, dict) or not isinstance(data.get("projects"), dict):
        return (None, info, {"store": "Gemini", "status": "unrecognized",
                            "count": 0, "unrecognized": 1})
    if len(data["projects"]) > SESSION_DISCOVERY_MAX_ENTRIES:
        return (None, info, {"store": "Gemini", "status": "truncated",
                            "count": 0, "unrecognized": 0})
    return (data, info, {"store": "Gemini", "status": "ok",
                        "count": len(data["projects"]), "unrecognized": 0})


def collect_gemini(home: Path) -> tuple[list[dict], dict]:
    registry = home / ".gemini" / "projects.json"
    data, info, registry_status = _gemini_registry(home)
    if data is None or info is None:
        return [], registry_status
    projects = data["projects"]
    records = [_record(
        "Gemini", "project_state", registry, workspace, source_info=info)
               for workspace in sorted(projects)]
    return records, {"store": "Gemini", "status": "ok", "count": len(records), "unrecognized": 0}


WORKTREE_ANCESTOR_PROBE_LIMIT = 16
WORKTREE_GIT_BUDGET_SECONDS = 8.0
WORKTREE_GIT_COMMAND_TIMEOUT_SECONDS = 0.75
WORKTREE_DISCOVERY_ISOLATION_SECONDS = 10.0
WORKTREE_DISCOVERY_MAX_OUTPUT_BYTES = 8 * 1024 * 1024
WORKTREE_VOLUME_ROOT = Path("/Volumes")
_WORKTREE_GIT_ERROR = None
_WORKTREE_PROGRESS = None


def _git(args: list[str], cwd: Path, *,
         timeout: float = WORKTREE_GIT_COMMAND_TIMEOUT_SECONDS) -> Optional[str]:
    global _WORKTREE_GIT_ERROR
    _WORKTREE_GIT_ERROR = None
    try:
        cwd_fd = _open_directory_nofollow(cwd)
    except (OSError, ValueError) as error:
        _WORKTREE_GIT_ERROR = _worktree_error_reason(error)
        return None
    try:
        before = os.fstat(cwd_fd)
        before_identity = (before.st_dev, before.st_ino)
        # subprocess does not accept a directory fd as cwd on macOS, and
        # /dev/fd/N cannot be chdir'd there. This CLI is single-threaded, so its
        # child can safely fchdir to the inherited, no-follow-opened descriptor
        # immediately before exec. The git process never traverses cwd's path.
        def chdir_to_verified_directory() -> None:
            os.fchdir(cwd_fd)

        proc = subprocess.run(
            ["/usr/bin/git", "--no-optional-locks",
             "-c", "core.fsmonitor=false", *args],
            pass_fds=(cwd_fd,),
            preexec_fn=chdir_to_verified_directory,
            capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as error:
        _WORKTREE_GIT_ERROR = _worktree_error_reason(error)
        return None
    finally:
        os.close(cwd_fd)
    try:
        current_fd = _open_directory_nofollow(cwd)
        try:
            current = os.fstat(current_fd)
        finally:
            os.close(current_fd)
    except (OSError, ValueError) as error:
        _WORKTREE_GIT_ERROR = _worktree_error_reason(error)
        return None
    if (current.st_dev, current.st_ino) != before_identity:
        _WORKTREE_GIT_ERROR = "path_changed"
        return None
    if proc.returncode != 0:
        message = proc.stderr.lower()
        if "not a git repository" in message:
            _WORKTREE_GIT_ERROR = "invalid_git_checkout"
        elif "permission denied" in message or "operation not permitted" in message:
            _WORKTREE_GIT_ERROR = "permission_denied"
        elif "dubious ownership" in message:
            _WORKTREE_GIT_ERROR = "ownership_rejected"
        elif "bad revision" in message or "unknown revision" in message:
            _WORKTREE_GIT_ERROR = "revision_unavailable"
        else:
            _WORKTREE_GIT_ERROR = "git_exit_" + str(proc.returncode)
        return None
    return proc.stdout


def _lexical_abspath(value: str) -> Path:
    """Normalize spelling only; never resolve symlinks or touch the disk."""
    return Path(os.path.abspath(os.path.normpath(value)))


def _physical_macos_root_alias(path: Path) -> Path:
    """Map only macOS's fixed root aliases before a no-follow descriptor walk.

    `/var` and `/tmp` are root-owned system aliases to `/private/...`. Treating
    their first component like a provider-controlled symlink makes normal
    NSTemporaryDirectory paths unreadable. No other component is resolved, so
    a symlink inside a home or provider store remains rejected by O_NOFOLLOW.
    """
    normalized = _lexical_abspath(str(path))
    if sys.platform != "darwin":
        return normalized
    spelling = str(normalized)
    for alias in ("/var", "/tmp"):
        if spelling == alias or spelling.startswith(alias + os.sep):
            return Path("/private" + spelling)
    return normalized


def _worktree_containers_from_records(
        records: list[dict]) -> tuple[list[Path], int, bool, dict[Path, set[Path]]]:
    """Build exact container probes from recorded workspaces only.

    The old implementation walked every directory below ``~/IdeaProjects``
    and ``~/Documents`` to depth five. Besides being outside the metadata
    scope claimed by the report, one slow or TCC-blocked directory could keep
    the GUI spinner alive for minutes. A session already records its cwd, so
    probe that path and at most 15 of its ancestors for the exact
    ``.claude/worktrees`` suffix. A cwd already inside
    ``<repo>/.claude/worktrees/<name>`` names its container lexically and needs
    no ancestor search.
    """
    workspaces: dict[str, Path] = {}
    for record in records:
        raw = record.get("workspace")
        if not isinstance(raw, str) or not raw.strip():
            continue
        workspace = _lexical_abspath(raw)
        workspaces.setdefault(str(workspace), workspace)

    candidates: dict[str, Path] = {}
    metadata_children: dict[Path, set[Path]] = {}
    probe_truncated = False
    for workspace in sorted(workspaces.values(), key=str):
        parts = workspace.parts
        lexical_containers: list[Path] = []
        for index in range(len(parts) - 2):
            if (parts[index] == ".claude" and parts[index + 1] == "worktrees"
                    and index + 2 < len(parts)):
                lexical_containers.append(Path(*parts[:index + 2]))
                container = Path(*parts[:index + 2])
                child = Path(*parts[:index + 3])
                metadata_children.setdefault(container, set()).add(child)
        if lexical_containers:
            for container in lexical_containers:
                candidates.setdefault(str(container), container)
            continue

        current = workspace
        reached_root = False
        for _ in range(WORKTREE_ANCESTOR_PROBE_LIMIT):
            candidate = current / ".claude" / "worktrees"
            candidates.setdefault(str(candidate), candidate)
            parent = current.parent
            if parent == current:
                reached_root = True
                break
            current = parent
        if not reached_root:
            probe_truncated = True
    return (sorted(candidates.values(), key=str), len(workspaces), probe_truncated,
            metadata_children)


def _open_directory_nofollow(path: Path) -> int:
    """Open every lexical path component without crossing a symlink."""
    normalized = _physical_macos_root_alias(path)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(os.sep, flags)
    try:
        for component in normalized.parts[1:]:
            next_fd = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_or_create_owned_output_parent(path: Path) -> tuple[int, Path]:
    """Open/create an export parent without following any path component."""
    normalized = _physical_macos_root_alias(path)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = os.open(os.sep, flags)
    try:
        for component in normalized.parts[1:]:
            child = -1
            try:
                try:
                    child = os.open(component, flags, dir_fd=descriptor)
                except FileNotFoundError:
                    try:
                        os.mkdir(component, 0o700, dir_fd=descriptor)
                    except FileExistsError:
                        pass
                    child = os.open(component, flags, dir_fd=descriptor)
                opened = os.fstat(child)
                named = os.stat(
                    component, dir_fd=descriptor,
                    follow_symlinks=False)
                if (not stat.S_ISDIR(opened.st_mode)
                        or _stat_identity(opened) != _stat_identity(named)):
                    raise ValueError("export directory changed while opening")
            except BaseException:
                if child >= 0:
                    os.close(child)
                raise
            os.close(descriptor)
            descriptor = child
        parent_info = os.fstat(descriptor)
        if parent_info.st_uid != os.geteuid():
            raise PermissionError("export directory is not owned by the current user")
        return (descriptor, normalized)
    except BaseException:
        os.close(descriptor)
        raise


def _wire_text(value: str) -> str:
    """Replace non-scalar surrogate code points at the output boundary.

    JSON permits lone surrogate escapes, but the resulting Python string cannot
    be encoded as UTF-8. One damaged provider record must not turn an entire
    JSON API (or a Markdown export) into an empty response. Preserve every
    valid character and make only those invalid scalar values explicit.
    """
    try:
        value.encode("utf-8")
        return value
    except UnicodeEncodeError:
        return "".join(
            "\N{REPLACEMENT CHARACTER}" if 0xD800 <= ord(character) <= 0xDFFF
            else character
            for character in value
        )


def _print_wire(value: str) -> None:
    print(_wire_text(value))


def _filesystem_name_units(value: str) -> int:
    """Return APFS/HFS+'s UTF-16 code-unit count for one filename."""
    return len(value.encode("utf-16-le")) // 2


def _truncate_name_to_units(value: str, maximum: int) -> str:
    """Take a Unicode-scalar prefix within a macOS filename budget."""
    if maximum <= 0:
        return ""
    result: list[str] = []
    used = 0
    for character in value:
        units = _filesystem_name_units(character)
        if used + units > maximum:
            break
        result.append(character)
        used += units
    return "".join(result)


def _write_preserve_output(destination: Path, text: str) -> Path:
    """Create one private export without replacing any existing name."""
    requested = _lexical_abspath(str(destination))
    requested_name = _validated_leaf_name(requested.name)
    parent_descriptor, parent = _open_or_create_owned_output_parent(
        requested.parent)
    parent_identity = _stat_identity(os.fstat(parent_descriptor))
    descriptor = -1
    created_name: Optional[str] = None
    created_identity: Optional[tuple[int, int]] = None
    try:
        suffix = "".join(Path(requested_name).suffixes)
        stem = (requested_name[:-len(suffix)] if suffix
                else requested_name)
        try:
            name_max = int(os.fpathconf(parent_descriptor, "PC_NAME_MAX"))
        except (OSError, ValueError):
            name_max = 255
        for attempt in range(65):
            if attempt == 0:
                candidate = requested_name
            else:
                random_tail = "-" + os.urandom(16).hex()
                suffix_units = _filesystem_name_units(suffix)
                tail_units = _filesystem_name_units(random_tail)
                # Keep the requested extension when it fits, and shorten only
                # the stem by filesystem bytes. A valid NAME_MAX-sized first
                # choice must still have a valid create-only collision sibling.
                collision_suffix = (
                    suffix if suffix_units + tail_units <= name_max else "")
                budget = (name_max - tail_units
                          - _filesystem_name_units(collision_suffix))
                collision_stem = _truncate_name_to_units(stem, budget)
                candidate = collision_stem + random_tail + collision_suffix
            _validated_leaf_name(candidate)
            try:
                descriptor = os.open(
                    candidate,
                    os.O_RDWR | os.O_CREAT | os.O_EXCL
                    | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o600,
                    dir_fd=parent_descriptor,
                )
            except FileExistsError:
                continue
            created_name = candidate
            break
        if descriptor < 0 or created_name is None:
            raise ValueError("could not allocate a private export filename")
        created = os.fstat(descriptor)
        created_identity = _stat_identity(created)
        if (not stat.S_ISREG(created.st_mode)
                or created.st_nlink != 1
                or created.st_uid != os.geteuid()):
            raise ValueError("export output is not a private regular file")
        os.fchmod(descriptor, 0o600)
        encoded = _wire_text(text).encode("utf-8")
        expected_digest = hashlib.sha256(encoded).hexdigest()
        with os.fdopen(os.dup(descriptor), "wb") as handle:
            handle.write(encoded)
            handle.flush()
        os.fsync(descriptor)
        # Resolve the name before reading the held inode back. A same-user
        # process can open our 0600 file, and previously a mutation triggered
        # at this namespace check still received a success receipt.
        named_after = os.stat(
            created_name, dir_fd=parent_descriptor,
            follow_symlinks=False)
        before_read = os.fstat(descriptor)
        os.lseek(descriptor, 0, os.SEEK_SET)
        digest = hashlib.sha256()
        actual_size = 0
        with os.fdopen(os.dup(descriptor), "rb") as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                actual_size += len(chunk)
                digest.update(chunk)
        after_read = os.fstat(descriptor)
        named_final = os.stat(
            created_name, dir_fd=parent_descriptor,
            follow_symlinks=False)
        opened_final = os.fstat(descriptor)
        if (not stat.S_ISREG(named_after.st_mode)
                or not stat.S_ISREG(named_final.st_mode)
                or named_final.st_nlink != 1
                or named_final.st_uid != os.geteuid()
                or stat.S_IMODE(named_final.st_mode) != 0o600
                or stat.S_IMODE(opened_final.st_mode) != 0o600
                or actual_size != len(encoded)
                or digest.hexdigest() != expected_digest
                or _content_signature(before_read)
                != _content_signature(after_read)
                or _stat_signature(after_read) != _stat_signature(opened_final)
                or _stat_signature(named_final) != _stat_signature(opened_final)
                or _stat_identity(opened_final) != created_identity
                or _stat_identity(named_after) != created_identity):
            raise ValueError("export output changed during creation")
        visible_parent = _open_directory_nofollow(parent)
        try:
            if _stat_identity(os.fstat(visible_parent)) != parent_identity:
                raise ValueError("export directory changed during creation")
        finally:
            os.close(visible_parent)
        named_return = os.stat(
            created_name, dir_fd=parent_descriptor,
            follow_symlinks=False)
        opened_return = os.fstat(descriptor)
        if (_stat_signature(named_return) != _stat_signature(opened_return)
                or _stat_signature(opened_return)
                != _stat_signature(opened_final)):
            raise ValueError("export output changed during creation")
        return parent / created_name
    except BaseException:
        if created_name is not None and created_identity is not None:
            try:
                named = os.stat(
                    created_name, dir_fd=parent_descriptor,
                    follow_symlinks=False)
                if (_stat_identity(named) == created_identity
                        and stat.S_ISREG(named.st_mode)):
                    os.unlink(created_name, dir_fd=parent_descriptor)
            except OSError:
                pass
        raise
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        os.close(parent_descriptor)


def _existing_worktree_containers(
        candidates: list[Path]) -> tuple[list[Path], int, dict[Path, Path]]:
    """Accept real directories and collapse lexical aliases by opened inode."""
    containers: list[Path] = []
    unreadable = 0
    aliases: dict[Path, Path] = {}
    by_identity: dict[tuple[int, int], Path] = {}
    for candidate in candidates:
        try:
            fd = _open_directory_nofollow(candidate)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            unreadable += 1
            continue
        try:
            info = os.fstat(fd)
        finally:
            os.close(fd)
        identity = (info.st_dev, info.st_ino)
        representative = by_identity.get(identity)
        if representative is None:
            representative = candidate
            by_identity[identity] = representative
            containers.append(representative)
        aliases[candidate] = representative
    return containers, unreadable, aliases


def _remap_metadata_children(
        children: dict[Path, set[Path]], aliases: dict[Path, Path]
        ) -> dict[Path, set[Path]]:
    remapped: dict[Path, set[Path]] = {}
    for container, paths in children.items():
        representative = aliases.get(container, container)
        for child in paths:
            remapped.setdefault(representative, set()).add(representative / child.name)
    return remapped


def _container_aliases_by_representative(
        aliases: dict[Path, Path]) -> dict[Path, set[Path]]:
    result: dict[Path, set[Path]] = {}
    for alias, representative in aliases.items():
        result.setdefault(representative, set()).add(alias)
    return result


def _relative_below_aliases(path: str, parents: set[Path]) -> Optional[str]:
    for parent in sorted(parents, key=str):
        if _path_is_below(path, parent):
            return os.path.relpath(path, str(parent))
    return None


def _has_worktree_registry_nofollow(repo: Path) -> bool:
    """An exact .git directory OR linked-worktree file is an inventory anchor."""
    try:
        repo_fd = _open_directory_nofollow(repo)
    except (OSError, ValueError):
        return False
    try:
        info = os.stat(".git", dir_fd=repo_fd, follow_symlinks=False)
        return stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)
    except (OSError, ValueError):
        return False
    finally:
        os.close(repo_fd)


def _worktree_error_reason(error: BaseException) -> str:
    if isinstance(error, subprocess.TimeoutExpired):
        return "command_timeout"
    if isinstance(error, PermissionError):
        return "permission_denied"
    if isinstance(error, FileNotFoundError):
        return "path_missing"
    return "io_error"


def _worktree_path_state(path: Path) -> str:
    try:
        fd = _open_directory_nofollow(path)
        os.close(fd)
        return "present"
    except FileNotFoundError:
        if _path_is_below(str(path), WORKTREE_VOLUME_ROOT):
            relative = path.relative_to(WORKTREE_VOLUME_ROOT)
            volume = WORKTREE_VOLUME_ROOT / relative.parts[0]
            if not os.path.ismount(volume):
                return "volume_unavailable"
        return "path_missing"
    except (OSError, ValueError) as error:
        return _worktree_error_reason(error)


@dataclass
class _WorktreeGitBudget:
    """One monotonic ceiling shared by every git query in a report."""

    deadline: float
    exhausted: bool = False
    errors: list[dict] = field(default_factory=list)

    @classmethod
    def start(cls) -> "_WorktreeGitBudget":
        return cls(time.monotonic() + max(0.0, WORKTREE_GIT_BUDGET_SECONDS))

    def run(self, args: list[str], cwd: Path) -> Optional[str]:
        global _WORKTREE_GIT_ERROR
        _WORKTREE_GIT_ERROR = None
        remaining = self.deadline - time.monotonic()
        if self.exhausted or remaining <= 0.001:
            self.exhausted = True
            self.errors.append({"path": str(cwd), "operation": args[0], "reason": "budget_exhausted"})
            return None
        output = _git(
            args, cwd,
            timeout=min(WORKTREE_GIT_COMMAND_TIMEOUT_SECONDS, remaining),
        )
        if output is None:
            self.errors.append({"path": str(cwd), "operation": args[0],
                                "reason": _WORKTREE_GIT_ERROR or "git_failed"})
        if time.monotonic() >= self.deadline:
            # The completed command's output is still valid, but no later
            # command may extend the report beyond the shared budget.
            self.exhausted = True
        return output


def _normalized_git_path(value: str) -> str:
    """Git porcelain paths are compared lexically; never call resolve()."""
    return str(_lexical_abspath(value))


def _path_is_below(path: str, parent: Path) -> bool:
    parent_text = str(parent)
    try:
        return os.path.commonpath((path, parent_text)) == parent_text and path != parent_text
    except ValueError:
        return False


def _direct_worktree_children(container: Path) -> tuple[list[Path], bool]:
    """List one descriptor-bound directory level and reject symlink children."""
    try:
        fd = _open_directory_nofollow(container)
    except (OSError, ValueError):
        return [], False
    try:
        with os.scandir(fd) as entries:
            children = []
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        children.append(container / entry.name)
                except OSError:
                    continue
    except (OSError, ValueError):
        return [], False
    finally:
        os.close(fd)
    return sorted(children, key=str), True


def _worktree_verdict(dirty: Optional[bool], unpushed: Optional[int]) -> str:
    """protected fires on any positive evidence even with one signal unknown
    (a confirmed risk doesn't need the other check to also succeed).
    rebuildable requires BOTH confirmed clean/pushed -- not protected is not
    the same as confirmed safe. Previously "not protected" fell straight
    through to rebuildable, so a git command failing partway through (e.g.
    status succeeds, rev-list against remotes fails) produced rebuildable
    instead of unreadable."""
    if dirty or (unpushed or 0) > 0:
        return "protected"
    if dirty is None or unpushed is None:
        return "unreadable"
    return "rebuildable"


def _worktree_item_identity(item: dict) -> tuple:
    path = Path(item["path"])
    try:
        fd = _open_directory_nofollow(path)
        try:
            info = os.fstat(fd)
        finally:
            os.close(fd)
    except (OSError, ValueError):
        # Missing/unreadable paths have no proof of identity. Preserve exact
        # spellings: a case-sensitive APFS/external volume may hold both.
        return ("path", str(path), bool(item.get("stray_checkout")))
    return ("inode", info.st_dev, info.st_ino, bool(item.get("stray_checkout")))


def _dedupe_worktree_items(items: list[dict]) -> list[dict]:
    """One row per opened directory, even when metadata casing differs."""
    by_identity: dict[tuple, dict] = {}
    verdict_rank = {"rebuildable": 0, "unreadable": 1, "protected": 2}
    for item in items:
        key = _worktree_item_identity(item)
        existing = by_identity.get(key)
        if existing is None:
            by_identity[key] = item
            continue
        if verdict_rank.get(item["verdict"], 1) > verdict_rank.get(existing["verdict"], 1):
            representative, other = item, existing
        else:
            representative, other = existing, item
        merged = dict(representative)
        registrations = (representative.get("registered"), other.get("registered"))
        merged["registered"] = (True if True in registrations
                                else None if None in registrations else False)
        if merged["verdict"] != "rebuildable":
            merged.pop("requires_revalidation", None)
        by_identity[key] = merged
    return list(by_identity.values())


def _dedupe_registered_missing(entries: list[dict]) -> list[dict]:
    seen: set[tuple[str, str]] = set()
    result: list[dict] = []
    for entry in entries:
        key = (entry["repo"], entry["path"])
        if key not in seen:
            seen.add(key)
            result.append(entry)
    return result


def _worktree_registry(porcelain: str) -> list[dict]:
    """NUL framing preserves paths with spaces, quotes and newlines."""
    entries = []
    for block in porcelain.split("\0\0"):
        entry = {}
        for line in block.split("\0"):
            key, _, value = line.partition(" ")
            if key:
                entry[key] = value
        if "worktree" in entry:
            entries.append(entry)
    return entries


def _worktree_item(path: Path, repo: Path, registered: Optional[bool],
                   budget: _WorktreeGitBudget, records: list[dict], **extra) -> dict:
    start = len(budget.errors)
    state = _worktree_path_state(path)
    if state == "present" and not _has_worktree_registry_nofollow(path):
        state = "not_git_checkout"
    status = budget.run(["status", "--porcelain", "-z", "--untracked-files=all"], path) if state == "present" else None
    unpushed_raw = budget.run(["rev-list", "--count", "HEAD", "--not", "--remotes"], path) if state == "present" else None
    ignored = budget.run(["ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z"], path) if state == "present" else None
    branch = budget.run(["rev-parse", "--abbrev-ref", "HEAD"], path) if state == "present" else None
    commit = budget.run(["log", "-1", "--format=%ct"], path) if state == "present" else None
    dirty = bool(status) if status is not None else None
    unpushed = int(unpushed_raw.strip()) if unpushed_raw and unpushed_raw.strip().isdigit() else None
    ignored_paths = [value for value in (ignored or "").split("\0") if value]
    verdict = _worktree_verdict(dirty, unpushed)
    if ignored_paths or extra.get("locked"):
        verdict = "protected"
    elif ignored is None and verdict == "rebuildable":
        verdict = "unreadable"
    references = sum(1 for record in records if isinstance(record.get("workspace"), str)
                     and (str(_lexical_abspath(record["workspace"])) == str(path)
                          or _path_is_below(str(_lexical_abspath(record["workspace"])), path)))
    errors = budget.errors[start:]
    if state != "present":
        errors = [{"path": str(path), "operation": "open", "reason": state}]
    item = {
        "path": str(path), "repo": str(repo), "registered": registered,
        "branch": branch.strip() if branch else None,
        "dirty": dirty, "unpushed_commits": unpushed,
        "ignored_entries": len(ignored_paths) if ignored is not None else None,
        "ignored_samples": ignored_paths[:5],
        "last_commit": time.strftime("%Y-%m-%d", time.localtime(int(commit.strip()))) if commit and commit.strip().isdigit() else None,
        "verdict": verdict, "evidence": "preview", "path_state": state,
        "errors": errors, "session_references": references,
        "live_usage": "unverified", "cleanup_allowed": False,
        "remote_evidence": "local_tracking_refs_only", **extra,
    }
    if verdict == "rebuildable":
        item["requires_revalidation"] = True
    return item


def _worktree_branches(repo: Path, entries: list[dict], budget: _WorktreeGitBudget,
                       *, registry_readable: bool) -> list[dict]:
    raw = budget.run(["for-each-ref", "--format=%(refname)%00%(symref)", "refs/heads", "refs/remotes"], repo)
    if raw is None:
        return []
    refs = dict(line.split("\0", 1) for line in raw.splitlines() if "\0" in line)
    default = refs.get("refs/remotes/origin/HEAD")
    base = default if default and default in refs else next(
        (ref for ref in ("refs/remotes/origin/main", "refs/remotes/origin/master") if ref in refs), None)
    merged_raw = budget.run(["for-each-ref", "--format=%(refname)", "--merged=" + base, "refs/heads"], repo) if base else None
    merged = set(merged_raw.splitlines()) if merged_raw is not None else None
    checked_out = {entry.get("branch"): entry["worktree"] for entry in entries if entry.get("branch")}
    return [{
        "repo": str(repo), "branch": ref.removeprefix("refs/heads/"),
        "checked_out_path": checked_out.get(ref), "merge_base": base,
        "checkout_state": "registered" if ref in checked_out else "unregistered" if registry_readable else "unknown",
        "merge_state": "ancestor_confirmed" if merged is not None and ref in merged else "not_ancestor_merge_unknown" if merged is not None else "unknown",
        "cleanup_allowed": False,
    } for ref in refs if ref.startswith("refs/heads/")]


def collect_worktrees(home: Path, records: Optional[list[dict]] = None) -> dict:
    """Bounded, read-only evidence. No row authorizes branch/anchor deletion."""
    del home
    records = records or []
    candidates, observed, probe_truncated, metadata = _worktree_containers_from_records(records)
    containers, discovery_unreadable, aliases = _existing_worktree_containers(candidates)
    metadata = _remap_metadata_children(metadata, aliases)
    anchors = {aliases.get(candidate, candidate).parent.parent for candidate in candidates
               if _has_worktree_registry_nofollow(candidate.parent.parent)}
    # Conventional orphan directories remain visible even without a Git anchor.
    anchors.update(container.parent.parent for container in set(containers) | set(metadata))
    budget = _WorktreeGitBudget.start()
    result = {"items": [], "registered_missing": [], "branches": [], "errors": [],
              "scope": "session-metadata", "global_complete": False,
              "observed_workspaces": observed, "unreadable": discovery_unreadable,
              "truncated": probe_truncated, "worker_leaked": False,
              "reclaimed_bytes": None, "branch_count": 0}

    def checkpoint():
        result["truncated"] = probe_truncated or budget.exhausted
        result["errors"] = list(budget.errors)
        result["branch_count"] = len(result["branches"])
        if _WORKTREE_PROGRESS:
            _WORKTREE_PROGRESS(result)

    seen_repos = set()
    for anchor in sorted(anchors, key=str):
        raw = budget.run(["worktree", "list", "--porcelain", "-z"], anchor)
        entries = _worktree_registry(raw) if raw is not None else []
        repo = Path(entries[0]["worktree"]) if entries else anchor
        identity = _worktree_item_identity({"path": str(repo)})
        if identity in seen_repos:
            continue
        seen_repos.add(identity)
        known = {Path(entry["worktree"]): entry for entry in entries[1:]}
        if raw is None and _has_worktree_registry_nofollow(anchor):
            # A failed registry must not erase the exact Git anchor named by metadata.
            known[anchor] = {}
        primary = entries[0] if entries else {}
        primary_branch = primary.get("branch", "").removeprefix("refs/heads/")
        if primary_branch and primary_branch not in ("main", "master"):
            known[repo] = {**primary, "stray_checkout": True}
        for container in set(containers) | set(metadata):
            if container.parent.parent not in (anchor, repo):
                continue
            children, _ = _direct_worktree_children(container) if container in containers else ([], False)
            for child in set(children) | metadata.get(container, set()):
                known.setdefault(child, {})
        # Publish discovered identities before the first potentially slow status query.
        placeholders = [{"path": str(path), "repo": str(repo), "registered": True if entry else None,
                         "verdict": "unreadable", "last_commit": None, "evidence": "preview",
                         "errors": [{"operation": "inspect", "reason": "not_scanned"}],
                         "cleanup_allowed": False, "live_usage": "unverified"}
                        for path, entry in sorted(known.items(), key=lambda pair: str(pair[0]))]
        first = len(result["items"])
        result["items"].extend(placeholders)
        checkpoint()
        result["branches"].extend(_worktree_branches(repo, entries, budget, registry_readable=raw is not None))
        checkpoint()
        for offset, (path, entry) in enumerate(sorted(known.items(), key=lambda pair: str(pair[0]))):
            registered = True if entry else False if raw is not None else None
            item = _worktree_item(path, repo, registered, budget, records,
                                  stray_checkout=bool(entry.get("stray_checkout")),
                                  checked_out=bool(entry), locked="locked" in entry,
                                  prunable="prunable" in entry)
            result["items"][first + offset] = item
            if registered and item["path_state"] == "path_missing":
                result["registered_missing"].append({"repo": str(repo), "path": str(path)})
            checkpoint()
    result["items"] = _dedupe_worktree_items(result["items"])
    result["registered_missing"] = _dedupe_registered_missing(result["registered_missing"])
    result["unreadable"] += sum(1 for item in result["items"] if item["verdict"] == "unreadable" or item.get("registered") is None)
    result["unreadable"] += len({(e["path"], e["operation"]) for e in budget.errors})
    checkpoint()
    return result


def _metadata_worktree_fallback(records: list[dict]) -> dict:
    """No-I/O answer used when the isolated discovery cannot finish."""
    _, observed_workspaces, _, metadata_children = _worktree_containers_from_records(records)
    known: dict[str, tuple[Path, Path]] = {}
    for container, children in metadata_children.items():
        for child in children:
            known.setdefault(str(child), (container, child))
    items = [{
        "path": str(child),
        "repo": str(container.parent.parent),
        "branch": None,
        "registered": None,
        "dirty": None,
        "unpushed_commits": None,
        "last_commit": None,
        "verdict": "unreadable",
        "evidence": "preview",
        "cleanup_allowed": False, "live_usage": "unverified",
        "errors": [{"operation": "inspect", "reason": "not_scanned"}],
    } for container, child in sorted(known.values(), key=lambda pair: str(pair[1]))]
    return {
        "items": items,
        "registered_missing": [],
        "scope": "session-metadata",
        "global_complete": False,
        "observed_workspaces": observed_workspaces,
        # One discovery failure plus every metadata-known row whose state could
        # not be read. No filesystem call is made while constructing this.
        "unreadable": len(items) + 1,
        "truncated": True,
        "worker_leaked": False,
    }


def _signal_worktree_worker(
        pid: int, signal_number: int, *, process_group: bool = False) -> None:
    try:
        if process_group:
            os.killpg(pid, signal_number)
        else:
            os.kill(pid, signal_number)
    except OSError:
        pass


def _waitpid_until(pid: int, deadline: float) -> tuple[bool, Optional[int]]:
    while True:
        try:
            waited, status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return True, None
        if waited == pid:
            return True, status
        if time.monotonic() >= deadline:
            return False, None
        time.sleep(0.01)


def _worktree_group_exists(pid: int) -> bool:
    try:
        os.killpg(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _pid_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _process_descendants(pid: int) -> Optional[list[int]]:
    """Bounded process-tree snapshot used only for an internal timeout.

    Isolated workers intentionally remain in the app's root process group so
    a root SIGKILL reaches every generation.  For the narrower internal
    timeout, enumerate children by PID instead of moving them into a private
    group that the app could no longer cancel.
    """
    try:
        result = subprocess.run(
            ["/bin/ps", "-axo", "pid=,ppid="], capture_output=True,
            text=True, timeout=0.20, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    lines = result.stdout.splitlines()
    if len(lines) > 100_000:
        return None
    children: dict[int, list[int]] = {}
    try:
        for line in lines:
            child_text, parent_text = line.split()
            child = int(child_text)
            parent = int(parent_text)
            children.setdefault(parent, []).append(child)
    except (ValueError, IndexError):
        return None
    found: list[int] = []
    pending = [pid]
    seen = {pid}
    while pending:
        parent = pending.pop()
        for child in children.get(parent, ()):
            if child in seen:
                continue
            if len(found) >= 4096:
                # A truncated tree cannot support a truthful "all reaped"
                # result. The caller still kills every PID already observed.
                return None
            seen.add(child)
            found.append(child)
            pending.append(child)
    return found


def _terminate_worktree_worker(pid: int, *, process_group: bool = False) -> bool:
    """Kill an isolated worker tree; return true only with bounded proof."""
    if process_group:
        # Retained for callers that already own a private group. App-level
        # cancellation instead keeps workers in the report's root group so a
        # root SIGKILL reaches every generation.
        _signal_worktree_worker(
            pid, signal.SIGTERM, process_group=True)
        deadline = time.monotonic() + 0.20
        stopped = False
        while time.monotonic() < deadline:
            if not stopped:
                stopped, _ = _waitpid_until(pid, time.monotonic())
            if stopped and not _worktree_group_exists(pid):
                return True
            time.sleep(0.01)
        _signal_worktree_worker(
            pid, signal.SIGKILL, process_group=True)
        stopped, _ = _waitpid_until(pid, time.monotonic() + 0.20)
        deadline = time.monotonic() + 0.20
        while _worktree_group_exists(pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        return stopped and not _worktree_group_exists(pid)

    # Freeze the direct worker before taking a process-tree snapshot. Without
    # this stop, it can fork between `ps` and SIGTERM and the new child is
    # immediately reparented when the worker exits, making it undiscoverable.
    _signal_worktree_worker(pid, signal.SIGSTOP)
    worker_stopped = False
    worker_reaped = False
    stop_deadline = time.monotonic() + 0.20
    while time.monotonic() < stop_deadline:
        try:
            waited, wait_status = os.waitpid(
                pid, os.WNOHANG | os.WUNTRACED)
        except ChildProcessError:
            worker_reaped = True
            break
        if waited == pid:
            if os.WIFSTOPPED(wait_status):
                worker_stopped = True
            else:
                worker_reaped = True
            break
        time.sleep(0.005)

    known: list[int] = []
    known_set: set[int] = set()
    previous: Optional[set[int]] = None
    stable = False
    snapshot_ok = worker_stopped
    if worker_stopped:
        # Descendants do not receive their parent's SIGSTOP. Freeze each
        # observed generation and rescan until two consecutive snapshots agree.
        # A child that forks just after one snapshot is found by the next pass.
        for _ in range(8):
            descendants = _process_descendants(pid)
            if descendants is None:
                snapshot_ok = False
                break
            current = set(descendants)
            for child in descendants:
                if child not in known_set:
                    known.append(child)
                    known_set.add(child)
                _signal_worktree_worker(child, signal.SIGSTOP)
            if previous is not None and current == previous:
                stable = True
                break
            previous = current
            time.sleep(0.01)

    # This is already a hard-timeout/error path. Kill the frozen tree without
    # resuming it; SIGTERM+SIGCONT would reopen the very fork window we closed.
    for child in reversed(known):
        _signal_worktree_worker(child, signal.SIGKILL)
    if not worker_reaped:
        _signal_worktree_worker(pid, signal.SIGKILL)
        worker_reaped, _ = _waitpid_until(
            pid, time.monotonic() + 0.20)

    deadline = time.monotonic() + 0.20
    while (any(_pid_exists(child) for child in known)
           and time.monotonic() < deadline):
        time.sleep(0.01)
    descendants_gone = all(not _pid_exists(child) for child in known)
    # Failure to stop, snapshot, or stabilize is deliberately incomplete even
    # if every PID we happened to observe is gone: unobserved children cannot
    # be claimed reaped.
    return (worker_reaped and descendants_gone and snapshot_ok and stable)


def _prepare_isolated_reader(
        read_descriptor: int, write_descriptor: int, pid: int,
        ) -> bool:
    """Finish parent-side pipe setup or tear down every acquired resource.

    Fork succeeds before the parent makes the reader nonblocking. A failure in
    that small setup window closes both pipe ends and runs bounded tree cleanup.
    Callers treat ``False`` as incomplete; cleanup itself reports success only
    when its stopped snapshots prove that every observed generation is gone.
    """
    try:
        os.close(write_descriptor)
        write_descriptor = -1
        os.set_blocking(read_descriptor, False)
        return True
    except BaseException as setup_error:
        for descriptor in (read_descriptor, write_descriptor):
            if descriptor < 0:
                continue
            try:
                os.close(descriptor)
            except OSError:
                pass
        try:
            _terminate_worktree_worker(pid)
        except BaseException:
            # Cleanup failure is represented by the caller's incomplete
            # result; never mask the original setup failure with another one.
            pass
        if isinstance(setup_error, Exception):
            return False
        raise


def collect_worktrees_isolated(
        home: Path, records: list[dict], *,
        timeout_seconds: float = WORKTREE_DISCOVERY_ISOLATION_SECONDS) -> dict:
    """Run every potentially blocking worktree filesystem read in a child.

    macOS GUI/TCC context can leave even one exact ``openat`` blocked despite
    the same path returning instantly in a shell. A process boundary is the
    only hard timeout around such a syscall. The child and every git process
    it starts deliberately remain in the report's existing process group, so
    Modore's root-group SIGTERM/SIGKILL always reaches every generation.
    Internal timeout cleanup uses a bounded PID-tree snapshot instead.
    """
    fallback = _metadata_worktree_fallback(records)
    setup_signal_mask = None
    setup_sigterm_blocked = False
    read_fd = -1
    write_fd = -1
    try:
        read_fd, write_fd = os.pipe()
        # Close the only cancellation gap before creating the worker.  A
        # SIGTERM delivered after fork but before ``forward_sigterm`` was
        # installed used to kill only this parent, leaving the worker and its
        # git descendant behind. The child inherits the blocked mask and stays
        # in the caller's root process group, then restores the mask before it
        # performs any discovery. The parent restores its mask only after the
        # forwarding handler is live, so a pending termination is delivered
        # through that handler as well as the shared root process group.
        if hasattr(signal, "pthread_sigmask"):
            try:
                setup_signal_mask = signal.pthread_sigmask(
                    signal.SIG_BLOCK, {signal.SIGTERM})
                setup_sigterm_blocked = True
            except (OSError, ValueError):
                # The normal app CLI supports pthread masks. A constrained
                # embedding still gets the pre-existing timeout cleanup and
                # must not leak the pipe merely because masking is unavailable.
                setup_signal_mask = None
        try:
            pid = os.fork()
        except OSError:
            os.close(read_fd)
            os.close(write_fd)
            if setup_sigterm_blocked:
                signal.pthread_sigmask(
                    signal.SIG_SETMASK, setup_signal_mask)
            raise
    except OSError:
        return fallback

    if pid == 0:
        try:
            if setup_sigterm_blocked:
                signal.pthread_sigmask(
                    signal.SIG_SETMASK, setup_signal_mask)
                setup_sigterm_blocked = False
            os.close(read_fd)
            def send_frame(value):
                payload = (json.dumps(value, ensure_ascii=False) + "\n").encode("utf-8")
                offset = 0
                while offset < len(payload):
                    offset += os.write(write_fd, payload[offset:])

            sent_items = {}
            sent_metadata = {}

            def progress(value):
                changed = []
                for item in value["items"]:
                    if sent_items.get(item["path"]) != item:
                        changed.append(item)
                        sent_items[item["path"]] = dict(item)
                metadata = {}
                for key, entry in value.items():
                    if key != "items" and sent_metadata.get(key) != entry:
                        metadata[key] = entry
                        sent_metadata[key] = list(entry) if isinstance(entry, list) else entry
                send_frame({"progress": {**metadata, "items": changed}})

            global _WORKTREE_PROGRESS
            _WORKTREE_PROGRESS = progress
            result = collect_worktrees(home, records)
            send_frame({"result": result})
        except BaseException:
            pass
        finally:
            try:
                os.close(write_fd)
            except OSError:
                pass
        os._exit(0)

    process_group = False
    previous_sigterm = None
    sigterm_installed = False

    def forward_sigterm(signal_number, frame):
        _signal_worktree_worker(
            pid, signal_number, process_group=process_group)
        if callable(previous_sigterm):
            previous_sigterm(signal_number, frame)
        elif previous_sigterm == signal.SIG_IGN:
            return
        else:
            raise SystemExit(128 + signal_number)

    try:
        if not _prepare_isolated_reader(read_fd, write_fd, pid):
            read_fd = write_fd = -1
            return fallback
        write_fd = -1
        pending = b""
        completed_result = None
        total_bytes = 0
        eof = False
        child_status: Optional[int] = None
        deadline = time.monotonic() + max(0.01, timeout_seconds)
        try:
            previous_sigterm = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGTERM, forward_sigterm)
            sigterm_installed = True
        except (OSError, ValueError):
            # signal handlers are main-thread only. The normal CLI path is the
            # main thread; a library caller still gets internal group cleanup.
            pass
    except BaseException:
        _terminate_worktree_worker(pid, process_group=process_group)
        if read_fd >= 0:
            os.close(read_fd)
            read_fd = -1
        if write_fd >= 0:
            os.close(write_fd)
            write_fd = -1
        raise
    finally:
        if setup_sigterm_blocked:
            signal.pthread_sigmask(signal.SIG_SETMASK, setup_signal_mask)
            setup_sigterm_blocked = False
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                fallback["worker_leaked"] = not _terminate_worktree_worker(
                    pid, process_group=process_group)
                fallback["stop_reason"] = "worker_timeout"
                fallback["unreadable"] = max(1, sum(item.get("verdict") == "unreadable" for item in fallback["items"]))
                return fallback
            ready, _, _ = select.select([read_fd], [], [], min(0.05, remaining))
            if ready:
                try:
                    chunk = os.read(read_fd, 65536)
                except BlockingIOError:
                    chunk = None
                if chunk is None:
                    pass
                elif chunk:
                    total_bytes += len(chunk)
                    if total_bytes > WORKTREE_DISCOVERY_MAX_OUTPUT_BYTES:
                        fallback["worker_leaked"] = not (
                            _terminate_worktree_worker(
                                pid, process_group=process_group))
                        fallback["stop_reason"] = "output_limit"
                        return fallback
                    pending += chunk
                    while b"\n" in pending:
                        frame, pending = pending.split(b"\n", 1)
                        try:
                            message = json.loads(frame.decode("utf-8"))
                        except (ValueError, UnicodeDecodeError):
                            continue
                        if isinstance(message.get("progress"), dict):
                            progress = message["progress"]
                            items = {item["path"]: item for item in fallback["items"]}
                            items.update({item["path"]: item for item in progress.get("items", [])})
                            fallback.update(progress)
                            fallback["items"] = list(items.values())
                            fallback["truncated"] = True
                        if isinstance(message.get("result"), dict):
                            completed_result = message["result"]
                else:
                    eof = True
            if child_status is None:
                try:
                    waited, status = os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    waited, status = pid, 0
                if waited == pid:
                    child_status = status
            if eof and child_status is not None:
                break
    except BaseException:
        _terminate_worktree_worker(pid, process_group=process_group)
        raise
    finally:
        if sigterm_installed:
            signal.signal(signal.SIGTERM, previous_sigterm)
        if read_fd >= 0:
            os.close(read_fd)

    if child_status is None or not os.WIFEXITED(child_status):
        return fallback
    result = completed_result
    if result is None:
        fallback["stop_reason"] = "worker_failed"
    required = {
        "items": list,
        "registered_missing": list,
        "scope": str,
        "global_complete": bool,
        "observed_workspaces": int,
        "unreadable": int,
        "truncated": bool,
        "worker_leaked": bool,
    }
    if (not isinstance(result, dict)
            or any(not isinstance(result.get(key), expected)
                   for key, expected in required.items())):
        return fallback
    return result


def _lineage_probe_locations(records: list[dict]) -> list[str]:
    workspaces = sorted({
        item["workspace"] for item in records
        if isinstance(item.get("workspace"), str) and item["workspace"]
    })
    return workspaces + [os.path.join(workspace, ".git")
                         for workspace in workspaces]


def build_lineage(
        records: list[dict],
        location_status: Optional[dict[str, Optional[bool]]] = None,
        ) -> dict:
    """Universal facts about every work path seen in session records: does it
    still exist, and is it a git repo. Session records are often the only
    surviving trace of vanished work, so this is the map of what the sessions
    remember versus what the disk still holds.

    Case-insensitive filesystems (macOS default) let the same path be recorded
    under several casings; variants are grouped by casefold, reported once with
    their spellings, and never double-counted. Metadata only: path strings,
    existence, and a `.git` presence check — no session content involved.
    """
    by_key: dict[str, set[str]] = {}
    for item in records:
        workspace = item.get("workspace")
        if workspace:
            by_key.setdefault(workspace.casefold(), set()).add(workspace)
    if location_status is None:
        location_status, _ = _workspace_location_statuses_isolated(
            _lineage_probe_locations(records))
    paths: list[dict] = []
    alive_git = alive_plain = vanished = unknown = ghosts = 0
    for key in sorted(by_key):
        variants = sorted(by_key[key])
        workspace_states = [location_status.get(value) for value in variants]
        exists: Optional[bool] = (
            True if any(value is True for value in workspace_states)
            else None if any(value is None for value in workspace_states)
            else False
        )
        git_states = [
            location_status.get(os.path.join(value, ".git"))
            for value in variants
        ]
        has_git: Optional[bool] = (
            False if exists is False
            else None if exists is None
            else True if any(value is True for value in git_states)
            else None if any(value is None for value in git_states)
            else False
        )
        entry: dict = {"path": variants[0], "exists": exists, "has_git": has_git}
        if len(variants) > 1:
            entry["case_variants"] = variants
            ghosts += 1
        paths.append(entry)
        if exists is None:
            unknown += 1
        elif not exists:
            vanished += 1
        elif has_git:
            alive_git += 1
        else:
            alive_plain += 1
    return {"paths": paths,
            "summary": {"total": len(paths), "alive_git": alive_git,
                        "alive_plain": alive_plain, "vanished": vanished,
                        "unknown": unknown, "case_ghosts": ghosts}}


# Enterprise MDM policy path (macOS). Modore's own collectors are already
# macOS-only (see collect_vscode_forks's ~/Library/Application Support use),
# so this is the one real path scree needs -- Linux/Windows equivalents exist
# for Claude Code itself but never apply to a scree invocation.
MANAGED_SETTINGS_PATH = Path("/Library/Application Support/ClaudeCode/managed-settings.json")
CLAUDE_SETTINGS_MAX_BYTES = 256 * 1024


def _cleanup_period_days_from(
        path: Path, *, allowed_uids: Optional[set[int]] = None,
        ) -> Optional[int]:
    raw, _, status = _read_regular_bytes_nofollow(
        path, CLAUDE_SETTINGS_MAX_BYTES, allowed_uids=allowed_uids)
    if raw is None or status != "ok":
        return None
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except JSON_FILE_ERRORS:
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("cleanupPeriodDays")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value <= 0:
        return None
    return int(value)


def read_claude_cleanup_period_days(home: Path) -> Optional[int]:
    """The one authoritative retention signal scree ever reads: Claude Code's
    own `cleanupPeriodDays` setting. Read-only, config-only — never message
    content, so this stays inside the metadata-only contract.

    A guess from file ages cannot tell "old sessions are about to be deleted"
    apart from "old sessions exist and nothing deletes them" — both look
    identical on disk. A user who deliberately set retention days ago and then
    sees scree call live sessions "D-day" has caught scree contradicting a
    fact it could have just read.

    Checked in Claude Code's own precedence order: an enterprise-managed
    policy overrides every other scope and can't be overridden by the user,
    so it is checked first and short-circuits the rest; `settings.local.json`
    then overrides `settings.json`, both under the user's home. (Project-level
    `.claude/settings.json` sits between those two in Claude Code's real
    precedence, but scree audits every workspace under `home` in one pass —
    there is no single "current project" to read a project-level file from,
    so that tier is intentionally not read here.) Any failure (missing file,
    bad JSON, missing/non-numeric key) falls through to the next tier, and
    ultimately to the observed-age heuristic, silently — this is a
    preference, not a requirement.
    """
    managed = _cleanup_period_days_from(
        MANAGED_SETTINGS_PATH, allowed_uids={0, os.getuid()})
    if managed is not None:
        return managed
    claude_dir = home / ".claude"
    for name in ("settings.local.json", "settings.json"):
        value = _cleanup_period_days_from(claude_dir / name)
        if value is not None:
            return value
    return None


# A configured window this long is retention in practice, not a number to
# compare session ages against — flagging "expires in 36,466 days" would be a
# technically-true but useless and alarming thing to print.
EFFECTIVELY_INDEFINITE_DAYS = 3650


# The Claude desktop app keeps the list of conversations it shows beside the
# transcripts rather than inside them: one `local_<id>.json` per listed
# conversation, and a `deleted_<id>` tombstone per conversation the owner
# removed. Deleting in the app rewrites only that index -- the transcript is
# never touched -- so a tombstone is the one record on disk of the owner
# having decided a conversation was finished with.
CLAUDE_DESKTOP_INDEX = ("Library", "Application Support", "Claude", "claude-code-sessions")
_TOMBSTONE_PREFIX = "deleted_"
CLAUDE_DESKTOP_TOMBSTONE_MAX_ENTRIES = 10000
CLAUDE_DESKTOP_TOMBSTONE_MAX_DEPTH = 4
CLAUDE_DESKTOP_TOMBSTONE_ID_MAX_CHARS = 200
_TOMBSTONE_ID_RE = re.compile(
    rf"[A-Za-z0-9_-]{{1,{CLAUDE_DESKTOP_TOMBSTONE_ID_MAX_CHARS}}}")


def collect_claude_desktop_deletions(home: Path) -> set[str]:
    """Ids the desktop app was told to delete, from tombstone filenames alone.

    The tombstone body is a delete timestamp and is never opened, so this stays
    inside the metadata-only contract -- it reads a directory listing, nothing
    more. One delete writes two or three tombstones (the app's own session id,
    the transcript id, sometimes a third), but an id naming no transcript
    simply never matches one, so no pairing rule is needed here.
    """
    root = home.joinpath(*CLAUDE_DESKTOP_INDEX)
    discovered, _ = _discover_regular_files_nofollow(
        root, CLAUDE_DESKTOP_TOOL, "",
        maximum_entries=CLAUDE_DESKTOP_TOMBSTONE_MAX_ENTRIES,
        maximum_depth=CLAUDE_DESKTOP_TOMBSTONE_MAX_DEPTH,
    )
    deleted: set[str] = set()
    for candidate in discovered:
        name = candidate.path.name
        if not name.startswith(_TOMBSTONE_PREFIX):
            continue
        session_id = name[len(_TOMBSTONE_PREFIX):]
        if _TOMBSTONE_ID_RE.fullmatch(session_id) is not None:
            deleted.add(session_id)
    return deleted


def build_retention(
        records: list[dict], now_ts: float, home: Optional[Path] = None,
        location_status: Optional[dict[str, Optional[bool]]] = None,
        ) -> dict:
    """Per-store retention judgment.

    Prefers a real, read configuration value over a guess wherever scree knows
    where to look (today: Claude Code's own `cleanupPeriodDays`). Every other
    store is still judged from session-file age distribution alone: a store
    whose oldest surviving session sits in the rolling band is judged
    "rolling" and its observed oldest age becomes the estimated window; sessions
    within EXPIRY_SOON_DAYS of that window are flagged, split by whether their
    workspace still exists (a living story about to lose its transcript versus
    an orphan whose loss likely goes unnoticed).

    A third state sits underneath both: a conversation the owner already
    deleted in the desktop app. Deleting there removes the app's index entry
    and leaves the transcript untouched, so the session reads here as any other
    live one and the forecast urges rescuing something its owner threw away.
    Tombstoned sessions are marked `owner_deleted` and sorted below the rest,
    so the urgency at the top of the list is only ever about work still wanted.
    """
    configured_days: dict[str, int] = {}
    if home is not None:
        claude_configured = read_claude_cleanup_period_days(home)
        if claude_configured is not None:
            configured_days["Claude"] = claude_configured
    owner_deleted = collect_claude_desktop_deletions(home) if home is not None else set()
    stores: list[dict] = []
    expiring: list[dict] = []

    def flag_expiring(tool: str, sessions: list[dict], ages: list[float], window: float) -> None:
        for session, age in zip(sessions, ages):
            days_left = round(window - age)
            if days_left <= EXPIRY_SOON_DAYS:
                workspace = session["workspace"]
                source = session.get("source")
                expiring.append({
                    "tool": tool,
                    "workspace": workspace,
                    "source": source,
                    "days_left": days_left,
                    "size_bytes": session["size_bytes"],
                    "story_alive": (
                        location_status.get(workspace)
                        if workspace and location_status is not None
                        else None if not workspace
                        else _workspace_location_statuses_isolated(
                            [workspace])[0].get(workspace)
                    ),
                    "owner_deleted": bool(source) and Path(source).stem in owner_deleted,
                })

    by_tool: dict[str, list[dict]] = {}
    for item in records:
        if item["kind"] == "session":
            by_tool.setdefault(item["tool"], []).append(item)
    for tool in sorted(by_tool):
        sessions = by_tool[tool]
        ages = [(now_ts - s["last_active"]) / 86400 for s in sessions]
        oldest = max(ages)
        newest = min(ages)
        entry = {"store": tool, "sessions": len(sessions),
                 "oldest_days": round(oldest), "stalled": newest > STALLED_STORE_DAYS}
        configured = configured_days.get(tool)
        if configured is not None:
            # A real setting always outranks a guess, even a low-confidence one.
            entry["mode"] = "configured"
            entry["configured_days"] = configured
            if configured < EFFECTIVELY_INDEFINITE_DAYS:
                flag_expiring(tool, sessions, ages, configured)
        elif len(sessions) < RETENTION_MIN_SESSIONS:
            entry["mode"] = "insufficient"
        elif ROLLING_WINDOW_DAYS[0] <= oldest <= ROLLING_WINDOW_DAYS[1]:
            entry["mode"] = "rolling"
            entry["window_days"] = round(oldest)
            flag_expiring(tool, sessions, ages, oldest)
        else:
            entry["mode"] = "long"
        stores.append(entry)
    expiring.sort(key=lambda e: (e["owner_deleted"], e["days_left"], -e["size_bytes"]))
    return {"stores": stores, "expiring": expiring}


def collect_all(home: Path) -> tuple[list[dict], list[dict]]:
    """Every store, walked once: `(records, statuses)`.

    One definition of "all the stores", so a provider added here reaches
    the judgment and the browser together. They previously each listed
    the collectors themselves, which is how Gemini ended up visible to
    one and invisible to the other.

    Note what this does *not* do: `report` and `sessions` are still
    separate commands and so still separate processes. Measured on this
    machine that costs about 0.4s of a 5.6s report -- the report's time
    is git and worktree inspection, not this traversal -- so collapsing
    them into one invocation would buy little and couple two answers
    that are wanted at different moments.
    """
    codex_records, codex_status = collect_codex(home)
    claude_records, claude_status = collect_claude(home)
    desktop_records, desktop_status = (
        _collect_claude_desktop_sessions_with_coverage(home))
    fork_records, fork_statuses = collect_vscode_forks(home)
    gemini_records, gemini_status = collect_gemini(home)
    return (
        codex_records + claude_records + desktop_records
        + fork_records + gemini_records,
        [codex_status, claude_status, desktop_status, gemini_status]
        + fork_statuses,
    )


def _top_level_json_string_from_prefix(
        raw: bytes, key: str, *, incomplete_prefix: bool,
        ) -> tuple[Optional[str], str]:
    """Read one top-level string member without decoding a JSON body.

    A regex cannot distinguish a top-level metadata key from the same spelling
    inside a message or tool payload. This bounded scanner tracks container
    depth, delegates quoted-string escapes to JSONDecoder, and stops as soon as
    the requested leading member is complete.
    """
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return (None, "truncated" if incomplete_prefix else "unrecognized")
    decoder = json.JSONDecoder()
    length = len(text)

    def skip_space(position: int) -> int:
        while position < length and text[position] in " \t\r\n":
            position += 1
        return position

    position = skip_space(0)
    if position >= length:
        return (None, "truncated" if incomplete_prefix else "unrecognized")
    if text[position] != "{":
        return (None, "unrecognized")
    depth = 1
    position += 1
    while position < length:
        position = skip_space(position)
        if position >= length:
            break
        character = text[position]
        if character == '"':
            try:
                token, end = decoder.raw_decode(text, position)
            except JSON_PARSE_ERRORS:
                return (None, "truncated" if incomplete_prefix
                        else "unrecognized")
            after_token = skip_space(end)
            if (depth == 1 and isinstance(token, str)
                    and after_token < length
                    and text[after_token] == ":"):
                value_start = skip_space(after_token + 1)
                if token == key:
                    try:
                        value, _ = decoder.raw_decode(text, value_start)
                    except JSON_PARSE_ERRORS:
                        return (None, "truncated" if incomplete_prefix
                                else "unrecognized")
                    return ((value, "ok") if isinstance(value, str)
                            else (None, "unrecognized"))
            position = end
            continue
        if character in "{[":
            depth += 1
        elif character in "}]":
            depth -= 1
            if depth == 0:
                return (None, "ok")
            if depth < 0:
                return (None, "unrecognized")
        position += 1
    return (None, "truncated" if incomplete_prefix else "unrecognized")


def _gemini_project_hash_from_prefix(path: Path) -> tuple[Optional[str], str]:
    raw, info, status = _read_regular_bytes_nofollow(
        path, GEMINI_CHAT_METADATA_PREFIX_BYTES, prefix=True)
    if raw is None or info is None:
        return (None, status)
    return _top_level_json_string_from_prefix(
        raw, "projectHash", incomplete_prefix=info.st_size > len(raw))


def _collect_gemini_chats_with_coverage(home: Path) -> tuple[list[dict], dict]:
    """Gemini's actual conversations, for the session browser.

    `collect_gemini` deliberately reports the registry -- one
    `project_state` record per registered project, which is what the
    retention and lineage judgment wants. The conversations themselves
    live in `~/.gemini/tmp/*/chats/*.json` and were invisible to every
    listing, so a screen that named Gemini in its subtitle offered no way
    to reach a single Gemini chat.

    Workspace identity is `sha256(absolute path)`, recorded per chat as
    `projectHash`; `projects.json` supplies the paths to hash back. Every
    chat in one directory shares a workspace, so at most eight bounded
    metadata prefixes per directory are read rather than all conversation
    bodies. A directory whose hash is not in the registry
    keeps an empty workspace rather than a guessed one: the directory
    name resembles the workspace's last component, but resembling is not
    knowing, and this list is read by someone deciding what to delete.
    """
    chat_root = home / ".gemini" / "tmp"
    discovered, discovery = _discover_regular_files_nofollow(
        chat_root, "Gemini", ".json", maximum_depth=3)
    if discovery["status"] == "missing":
        return ([], discovery)

    known: dict[str, str] = {}
    payload, _, registry_status = _gemini_registry(home)
    if payload is not None:
        project_map = payload["projects"]
        for path in project_map:
            if isinstance(path, str):
                known[hashlib.sha256(path.encode("utf-8")).hexdigest()] = path

    records: list[dict] = []
    by_chat_directory: dict[tuple[str, str], list[_DiscoveredRegularFile]] = {}
    for candidate in discovered:
        try:
            relative = candidate.path.relative_to(chat_root)
        except ValueError:
            discovery["unrecognized"] += 1
            continue
        if len(relative.parts) == 2 and relative.parts[1] == "logs.json":
            # Gemini CLI's per-project event log is not a saved chat. Only
            # this known sibling of chats/ is excluded; unknown JSON leaves
            # and malformed files inside chats/ still affect coverage.
            continue
        if len(relative.parts) != 3 or relative.parts[1] != "chats":
            # A JSON leaf elsewhere below tmp is a provider layout this build
            # does not understand. It may be a chat, so omission cannot be
            # reported as complete discovery.
            discovery["unrecognized"] += 1
            continue
        by_chat_directory.setdefault(
            (relative.parts[0], relative.parts[1]), []).append(candidate)

    unsafe = int(discovery.get("unrecognized", 0))
    metadata_truncated = False
    for _, chat_candidates in sorted(by_chat_directory.items()):
        chats = sorted(chat_candidates, key=lambda item: str(item.path))
        if not chats:
            continue
        workspace = ""
        # projectHash is top-level leading metadata in current Gemini files.
        # Probe a bounded prefix of at most eight candidates; never decode the
        # conversation body merely to populate a listing row.
        for probe in chats[:8]:
            project_hash, probe_status = _gemini_project_hash_from_prefix(
                probe.path)
            if probe_status == "truncated":
                metadata_truncated = True
            elif probe_status not in ("ok", "missing"):
                unsafe += 1
            if project_hash:
                workspace = known.get(project_hash, "")
                break
        for chat in chats:
            descriptor, current, status = _open_regular_nofollow(chat.path)
            if descriptor is None or current is None:
                unsafe += 1
                continue
            os.close(descriptor)
            if _stat_identity(current) != _stat_identity(chat.info):
                unsafe += 1
                continue
            records.append({
                "kind": "session",
                "tool": "Gemini",
                "source": str(chat.path),
                "workspace": workspace,
                "size_bytes": current.st_size,
                "last_active": current.st_mtime,
            })
    status = discovery["status"]
    if status == "ok" and registry_status["status"] not in ("ok", "missing"):
        status = registry_status["status"]
    if status == "ok" and metadata_truncated:
        status = "truncated"
    if status == "ok" and unsafe:
        status = "unrecognized"
    return (records, {
        "store": "Gemini",
        "status": status,
        "count": len(records),
        "unrecognized": unsafe + int(registry_status.get("unrecognized", 0)),
    })


def collect_gemini_chats(home: Path) -> list[dict]:
    return _collect_gemini_chats_with_coverage(home)[0]


SESSIONS_DEFAULT_LIMIT = 0
SESSION_INDEX_ISOLATION_MAX_BYTES = 64 * 1024 * 1024
CODEX_SESSION_ID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _group_logical_sessions(records: list[dict]) -> list[dict]:
    """Collapse provider fragments without losing their physical sources.

    Codex may continue one task in several rollout JSONL files.  A file is an
    artifact; the provider session id is the conversation identity.  Records
    without a trustworthy provider identity deliberately remain separate.
    """
    grouped: list[dict] = []
    positions: dict[tuple[str, str, str], int] = {}
    for original in records:
        item = dict(original)
        source = item.get("source")
        if item.get("kind") == "session" and isinstance(source, str) and source:
            item["_artifacts"] = [{
                "source": source,
                "size_bytes": int(item.get("size_bytes") or 0),
                "last_active": float(item.get("last_active") or 0),
            }]
        session_id = item.get("session_id")
        provider = item.get("provider")
        if (item.get("kind") != "session"
                or not isinstance(session_id, str) or not session_id
                or not isinstance(provider, str) or not provider):
            grouped.append(item)
            continue
        key = (str(item.get("tool") or ""), provider, session_id)
        existing_position = positions.get(key)
        if existing_position is None:
            positions[key] = len(grouped)
            grouped.append(item)
            continue
        existing = grouped[existing_position]
        artifacts = existing.get("_artifacts", []) + item.get("_artifacts", [])
        newest = item if float(item.get("last_active") or 0) > float(
            existing.get("last_active") or 0) else existing
        merged = dict(newest)
        merged["_artifacts"] = sorted(
            artifacts,
            key=lambda artifact: (
                -float(artifact["last_active"]), artifact["source"]),
        )
        merged["size_bytes"] = sum(
            int(artifact["size_bytes"]) for artifact in artifacts)
        merged["last_active"] = max(
            float(artifact["last_active"]) for artifact in artifacts)
        grouped[existing_position] = merged
    return grouped


def _current_codex_id(environ: Mapping[str, str]) -> tuple[Optional[str], str]:
    values = [
        value.strip()
        for name in ("CODEX_THREAD_ID", "CODEX_SESSION_ID")
        for value in [environ.get(name, "")]
        if value.strip()
    ]
    if not values:
        return (None, "codex-context-unavailable")
    if len(set(values)) != 1:
        return (None, "codex-context-conflict")
    session_id = values[0]
    if CODEX_SESSION_ID_RE.fullmatch(session_id) is None:
        return (None, "codex-context-invalid")
    return (session_id, "ok")


def _current_codex_candidates(
        home: Path, session_id: str,
        ) -> tuple[list[_DiscoveredRegularFile], bool]:
    """Find filename candidates without opening every transcript body."""
    found: list[_DiscoveredRegularFile] = []
    complete = True
    for root in (home / ".codex" / "sessions",
                 home / ".codex" / "archived_sessions"):
        discovered, coverage = _discover_regular_files_nofollow(
            root, "Codex current", ".jsonl")
        if (coverage.get("status") not in ("ok", "missing")
                or int(coverage.get("unrecognized", 0)) != 0):
            complete = False
        found.extend(candidate for candidate in discovered
                     if session_id in candidate.path.name)
    return (found, complete)


def build_current_session(home: Path, *,
                          environ: Optional[Mapping[str, str]] = None) -> dict:
    """Resolve the calling Codex task from process context, metadata-only."""
    session_id, context_status = _current_codex_id(
        os.environ if environ is None else environ)
    if session_id is None:
        return {"found": False, "reason": context_status,
                "provider": "codex", "metadataOnly": True}

    records: list[dict] = []
    rejected = 0
    candidates, discovery_complete = _current_codex_candidates(
        home, session_id)
    for candidate in candidates:
        descriptor, opened, _ = _open_regular_nofollow(candidate.path)
        if descriptor is None or opened is None:
            rejected += 1
            continue
        try:
            with os.fdopen(os.dup(descriptor), "rb") as handle:
                first = _read_json_line(handle)
            after = os.fstat(descriptor)
        except OSError:
            rejected += 1
            continue
        finally:
            os.close(descriptor)
        payload = (first or {}).get("payload")
        candidate_id = ((payload.get("id") or payload.get("session_id"))
                        if isinstance(payload, dict) else None)
        if ((first or {}).get("type") != "session_meta"
                or candidate_id != session_id
                or _stat_signature(opened) != _stat_signature(after)
                or _stat_identity(opened) != _stat_identity(candidate.info)):
            rejected += 1
            continue
        git = payload.get("git") if isinstance(payload.get("git"), dict) else {}
        records.append(_record(
            "Codex", "session", candidate.path, payload.get("cwd"),
            repo_url=git.get("repository_url"), branch=git.get("branch"),
            provider="codex", session_id=session_id, source_info=opened))

    logical = _group_logical_sessions(records)
    if not logical:
        reason = ("session-artifacts-not-found" if discovery_complete
                  else "session-artifact-discovery-incomplete")
        return {"found": False, "reason": reason,
                "provider": "codex", "sessionId": session_id,
                "rejectedCandidates": rejected, "metadataOnly": True}
    item = logical[0]
    artifacts = item["_artifacts"]
    return {
        "found": True,
        "provider": "codex",
        "tool": "Codex",
        "sessionId": session_id,
        "source": item["source"],
        "artifactSources": [artifact["source"] for artifact in artifacts],
        "segmentCount": len(artifacts),
        "sizeBytes": item["size_bytes"],
        "workspace": item.get("workspace") or "",
        "lastActive": time.strftime(
            "%Y-%m-%d %H:%M", time.localtime(item["last_active"])),
        "lastActiveEpoch": item["last_active"],
        "rejectedCandidates": rejected,
        "artifactCoverageComplete": discovery_complete and rejected == 0,
        "metadataOnly": True,
    }


def build_sessions(home: Path, *, limit: int = SESSIONS_DEFAULT_LIMIT) -> dict:
    """Every session this build can see, as metadata, most recent first.

    The index a browser needs, and nothing more. `report` groups sessions
    by workspace to answer "what is piling up"; a person looking for one
    conversation they had last Tuesday is asking a different question,
    and answering it by scrolling a grouped summary is why that screen
    had no way to find anything.

    Metadata only, deliberately: this is a listing, so it runs over every
    store on the machine, and a listing that opened thousands of
    transcripts to describe them would be a content read of the whole
    disk on every refresh. Bodies are read one at a time, by name,
    through `inspect` -- when someone asks for that one.
    """
    # `collect_gemini` reports the registry, which is what retention and
    # lineage want; the browser wants the chats, which live elsewhere. So
    # the shared walk supplies everything except Gemini, whose registry
    # records are dropped in favour of the conversations themselves.
    shared, store_coverage = collect_all(home)
    records = [item for item in shared if item["tool"] != "Gemini"]
    gemini_chats, gemini_chat_coverage = (
        _collect_gemini_chats_with_coverage(home))
    records += gemini_chats
    artifact_total = sum(
        1 for item in records
        if item.get("kind") in ("session", "workspace_state")
        and item.get("source"))
    records = _group_logical_sessions(records)
    # Provider-controlled workspace strings may name a sleeping network mount
    # or an automount endpoint. Never let an index/search call perform an
    # unbounded stat in the main process. Desktop records already carry the
    # result of the same isolated probe from their metadata collector; probe
    # the remaining unique locations once here.
    workspace_locations = [
        workspace
        for item in records
        for workspace in [item.get("workspace")]
        if (isinstance(workspace, str) and workspace
            and "workspace_exists" not in item)
    ]
    workspace_status, workspace_probe_complete = (
        _workspace_location_statuses_isolated(workspace_locations))
    sessions = []
    for item in records:
        # Editor workspace state is listed alongside agent transcripts.
        # Modore's boundary is durable local state that outlived whatever
        # made it, not conversations specifically -- and a browser that
        # hid the VS Code entry would hide something a person retiring a
        # folder is about to lose. Whether an entry has a readable
        # conversation is a separate question, answered by its store.
        if item.get("kind") not in ("session", "workspace_state"):
            continue
        if not item.get("source"):
            continue
        workspace = item.get("workspace") or ""
        workspace_exists = (
            item["workspace_exists"]
            if "workspace_exists" in item
            else workspace_status.get(workspace) if workspace else None
        )
        session = {
            "tool": item["tool"],
            "source": item["source"],
            "workspace": workspace,
            # Stated, not implied by an empty string: a session whose
            # workspace is gone and one that never recorded a workspace
            # are different things to a person deciding what to keep.
            "workspaceExists": workspace_exists,
            # Editors keep per-workspace state, not a transcript; saying
            # "대화" for both overstates what a `workspace.json` is.
            "kind": item["kind"],
            "sizeBytes": item["size_bytes"],
            "lastActive": time.strftime(
                "%Y-%m-%d %H:%M", time.localtime(item["last_active"])),
            "lastActiveEpoch": item["last_active"],
        }
        if item["kind"] == "session":
            artifacts = item.get("_artifacts") or [{
                "source": item["source"],
                "size_bytes": item["size_bytes"],
                "last_active": item["last_active"],
            }]
            session.update({
                "artifactSources": [
                    artifact["source"] for artifact in artifacts],
                "segmentCount": len(artifacts),
            })
            if item.get("session_id"):
                session["sessionId"] = item["session_id"]
            if item.get("provider"):
                session["provider"] = item["provider"]
        if item.get("provider") == CLAUDE_DESKTOP_PROVIDER:
            # Dedicated metadata files contain many private fields.  Only this
            # whitelist crosses the index boundary; no catch-all copy or
            # dictionary merge may be introduced here.
            session.update({
                "provider": CLAUDE_DESKTOP_PROVIDER,
                "sessionId": item["session_id"],
                "sizeComplete": item["size_complete"],
                **item["desktop_metadata"],
            })
        sessions.append(session)
    sessions.sort(key=lambda s: (-s["lastActiveEpoch"], s["source"]))
    # `total` is the count before the cap, so a caller can say what it is
    # not showing rather than presenting a truncated list as the whole.
    coverage_stores = [
        {
            "store": entry["store"],
            "status": entry["status"],
            "count": entry["count"],
            "unrecognized": entry.get("unrecognized", 0),
        }
        for entry in store_coverage if entry["store"] != "Gemini"
    ]
    coverage_stores.append(gemini_chat_coverage)
    unresolved_workspaces = sum(
        value is None for value in workspace_status.values())
    coverage_stores.append({
        "store": WORKSPACE_PATHS_STORE,
        "status": "ok" if workspace_probe_complete else "truncated",
        "count": len(workspace_status) - unresolved_workspaces,
        "unrecognized": unresolved_workspaces,
    })
    complete = all(
        entry["status"] in ("ok", "missing")
        and entry["unrecognized"] == 0
        for entry in coverage_stores
    )
    return {
        "total": len(sessions),
        "artifactTotal": artifact_total,
        "sessions": sessions[:limit] if limit > 0 else sessions,
        "coverage": {"complete": complete, "stores": coverage_stores,
                     "workerLeaked": False},
    }


def _build_sessions_isolated(home: Path, deadline: float) -> dict:
    """Run all provider discovery under the caller's remaining wall clock."""
    fallback = {
        "total": 0,
        "sessions": [],
        "coverage": {
            "complete": False,
            "workerLeaked": False,
            "stores": [{
                "store": "Session discovery", "status": "truncated",
                "count": 0, "unrecognized": 1,
            }],
        },
    }
    if time.monotonic() >= deadline:
        return fallback
    try:
        read_descriptor, write_descriptor = os.pipe()
        pid = os.fork()
    except OSError:
        for descriptor in (locals().get("read_descriptor", -1),
                           locals().get("write_descriptor", -1)):
            if descriptor >= 0:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
        return fallback
    if pid == 0:
        try:
            os.close(read_descriptor)
            payload = json.dumps(
                build_sessions(home, limit=0), ensure_ascii=False,
                separators=(",", ":")).encode("utf-8")
            if len(payload) <= SESSION_INDEX_ISOLATION_MAX_BYTES:
                offset = 0
                while offset < len(payload):
                    offset += os.write(write_descriptor, payload[offset:])
        except BaseException:
            pass
        finally:
            try:
                os.close(write_descriptor)
            except OSError:
                pass
        os._exit(0)

    if not _prepare_isolated_reader(
            read_descriptor, write_descriptor, pid):
        return fallback
    chunks: list[bytes] = []
    total = 0
    eof = False
    child_status: Optional[int] = None
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                fallback["coverage"]["workerLeaked"] = not (
                    _terminate_worktree_worker(pid))
                return fallback
            ready = select.select(
                [read_descriptor], [], [], min(0.05, remaining))[0]
            if ready:
                try:
                    chunk = os.read(read_descriptor, 65536)
                except BlockingIOError:
                    chunk = None
                if chunk:
                    total += len(chunk)
                    if total > SESSION_INDEX_ISOLATION_MAX_BYTES:
                        fallback["coverage"]["workerLeaked"] = not (
                            _terminate_worktree_worker(pid))
                        return fallback
                    chunks.append(chunk)
                elif chunk == b"":
                    eof = True
            if child_status is None:
                try:
                    waited, status = os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    waited, status = pid, 0
                if waited == pid:
                    child_status = status
            if eof and child_status is not None:
                break
    except BaseException:
        _terminate_worktree_worker(pid)
        raise
    finally:
        os.close(read_descriptor)
    if child_status is None or not os.WIFEXITED(child_status):
        return fallback
    try:
        result = json.loads(b"".join(chunks).decode("utf-8"))
    except JSON_PARSE_ERRORS:
        return fallback
    if (not isinstance(result, dict)
            or type(result.get("total")) is not int
            or not isinstance(result.get("sessions"), list)
            or not isinstance(result.get("coverage"), dict)):
        return fallback
    return result


def build_scree(home: Path) -> dict:
    records, stores = collect_all(home)
    location_status, location_complete = (
        _workspace_location_statuses_isolated(
            _lineage_probe_locations(records)))
    unresolved_locations = sum(
        value is None for value in location_status.values())
    stores = [*stores, {
        "store": WORKSPACE_PATHS_STORE,
        "status": "ok" if location_complete else "truncated",
        "count": len(location_status) - unresolved_locations,
        "unrecognized": unresolved_locations,
    }]

    # Keyed by casefold, same as build_lineage: a case-insensitive filesystem
    # (macOS default) lets Codex/Claude/Gemini/VS Code each record the same
    # real directory under a different casing (confirmed on real project
    # data, not hypothetical), so an exact-string key would silently split
    # one workspace into unrelated groups depending on which tool logged it.
    workspace_to_repo: dict[str, str] = {}
    for item in records:
        if item["workspace"] and item["repo_url"]:
            workspace_to_repo.setdefault(item["workspace"].casefold(), item["repo_url"])

    groups: dict[str, dict] = {}
    unresolved_count = 0
    for item in records:
        workspace = item["workspace"]
        if not workspace:
            unresolved_count += 1
            continue
        repo = workspace_to_repo.get(workspace.casefold())
        key = repo if repo else f"ws:{workspace.casefold()}"
        group = groups.setdefault(key, {
            "key": key,
            "grouped_by": "repo" if repo else "workspace",
            "workspaces": set(),
            "tools": {},
            "sessions": 0,
            "size_bytes": 0,
            "last_active": 0.0,
        })
        group["workspaces"].add(workspace)
        weight = item.get("weight", 1)
        if weight:
            group["tools"][item["tool"]] = group["tools"].get(item["tool"], 0) + weight
        group["sessions"] += weight
        group["size_bytes"] += item["size_bytes"]
        group["last_active"] = max(group["last_active"], item["last_active"])

    finished = []
    for group in groups.values():
        workspaces = sorted(group.pop("workspaces"))
        workspace_states = [location_status.get(workspace)
                            for workspace in workspaces]
        orphan: Optional[bool] = (
            False if any(value is True for value in workspace_states)
            else None if any(value is None for value in workspace_states)
            else True
        )
        if group["grouped_by"] != "repo":
            # The join key above is casefolded for matching; the key exposed
            # to consumers must stay a real, displayable casing instead of
            # the lowercased join string.
            group["key"] = f"ws:{workspaces[0]}"
        entry = {
            **group,
            "workspaces": workspaces,
            "worktrees": [w for w in workspaces if "/worktrees/" in w],
            "orphan": orphan,
            "cross_tool": len(group["tools"]) > 1,
            "last_active": time.strftime("%Y-%m-%d %H:%M", time.localtime(group["last_active"])),
        }
        if entry["orphan"] is True:
            # The only fact checked is path absence; a moved/renamed/unmounted
            # workspace looks identical, so consumers get the basis explicitly.
            entry["orphan_basis"] = "path_missing"
        finished.append(entry)
    finished.sort(key=lambda g: (g["last_active"], g["key"]), reverse=True)
    return {
        "contract": ("metadata-only output; whitelisted keys; deterministic join; "
                     "leading lines parsed in memory, content never retained"),
        "stores": stores,
        "groups": finished,
        "unresolved_sessions": unresolved_count,
        "lineage": build_lineage(records, location_status),
        "retention": build_retention(
            records, time.time(), home, location_status),
        "worktrees": collect_worktrees_isolated(home, records),
    }


# --- Session binding (the second deliberate exception to the no-content
# contract, alongside `preserve`) -------------------------------------------
#
# `report` answers "how much debris, and whose", and its metadata-only
# contract is what makes it safe to run on a whim. Binding answers a
# different question -- "which conversations would be stranded if this
# workspace were deleted" -- and that answer has to be right, because a
# consumer acts destructively on it. So binding is its own command:
# invoked for one named workspace, never during a report, and emitting
# evidence *types* and session ids rather than anything said in them.

# Safety valve, not a scan depth. A content scan that stops early has not
# established absence, so tripping this is recorded and downgrades the
# run's coverage rather than passing silently as a completed look.
BINDER_SCAN_CEILING_BYTES = 512 * 1024 * 1024


def _binding_confidence(evidence: list[str]) -> str:
    """Confidence follows the strongest evidence present, not a count.

    `remote-url` is the only signal the provider itself recorded about
    repository identity, and the only one that survives the workspace
    being moved or deleted -- so it outranks any amount of weaker
    corroboration. File access alone stays `low` on its own: reading a
    path proves a visit, not ownership.
    """
    if "remote-url" in evidence:
        return "high"
    if "working-directory" in evidence or "selected-folder" in evidence:
        return "medium"
    return "low"


def _under(path: str, root: str) -> bool:
    """True when `path` is `root` or lives inside it.

    Prefix matching rather than equality so a repo's own worktrees --
    `<repo>/.claude/worktrees/*`, each a separate session store slug --
    bind to the repo being retired. Retiring the repo strands those
    conversations exactly as much as it strands the top-level ones.

    Case-folded because macOS filesystems are case-insensitive by default
    and providers record whatever casing the user typed: `build_lineage`
    already found the same workspace written several ways on this machine
    and folds them together. A case-sensitive binder misses exactly those
    recordings, and a miss here reads as "no conversation was held in
    this workspace".
    """
    root = _canon_workspace(root).casefold()
    path = path.casefold()
    if root == "/":
        return path.startswith("/")
    return path == root or path.startswith(root + "/")


@dataclass(frozen=True)
class _ClaudeDesktopBindingCandidate:
    source: Path
    session_id: str
    cwd: Optional[str]
    selected_folders: tuple[str, ...]
    subtranscripts: tuple[Path, ...]
    artifact_root: Path
    size: int


@dataclass(frozen=True)
class _ClaudeDesktopBindingState:
    metadata_snapshots: tuple[_ClaudeDesktopMetadataSnapshot, ...]
    coverage: dict
    artifact_snapshots: tuple[tuple[str, tuple], ...]
    complete: bool


def _desktop_binding_location(value: Any) -> Optional[str]:
    """Validate one provider path lexically, without touching that path."""
    if (not isinstance(value, str) or not value or "\x00" in value
            or len(value) > CLAUDE_DESKTOP_LOCATION_MAX_CHARS):
        return None
    path = PurePosixPath(value)
    if not path.is_absolute():
        return None
    # normpath is lexical.  In particular this never resolves a symlink,
    # probes a sleeping network mount, expands another user's home, or asks
    # TCC for access to the provider-supplied location.
    normalized = os.path.normpath(value)
    if not PurePosixPath(normalized).is_absolute():
        return None
    return _canon_workspace(normalized)


def _desktop_binding_locations(
        payload: dict,
        ) -> tuple[Optional[str], tuple[str, ...], bool]:
    """Classify Desktop workspace fields without opening provider paths."""
    complete = True
    cwd = _desktop_binding_location(payload.get("cwd"))
    if cwd is None:
        complete = False
    selected: list[str] = []
    for value in payload.get("userSelectedFolders", []):
        location = _desktop_binding_location(value)
        if location is None:
            complete = False
            continue
        selected.append(location)
    return (cwd, tuple(dict.fromkeys(selected)), complete)


def _workspace_location_statuses_isolated(
        locations: list[str],
        ) -> tuple[dict[str, Optional[bool]], bool]:
    """Probe provider paths behind one hard process timeout.

    A selected folder can be a dead network mount or TCC-protected location.
    Opening it in the index process would let one provider value hang every
    sessions/search/evidence refresh. The child emits only one integer status
    per lexical location; no path is copied back through the pipe.
    """
    unique = list(dict.fromkeys(locations))
    if not unique:
        return ({}, True)
    try:
        read_descriptor, write_descriptor = os.pipe()
        try:
            pid = os.fork()
        except OSError:
            os.close(read_descriptor)
            os.close(write_descriptor)
            raise
    except OSError:
        return ({location: None for location in unique}, False)

    if pid == 0:
        try:
            os.close(read_descriptor)
            for index, location in enumerate(unique):
                try:
                    info = os.stat(location)
                except (FileNotFoundError, NotADirectoryError):
                    status = 0
                except (OSError, ValueError):
                    status = -1
                else:
                    status = 1 if stat.S_ISDIR(info.st_mode) else 0
                # Emit each result immediately. If a later provider path is a
                # dead network mount, statuses already established for local
                # paths remain usable instead of being discarded with the
                # timed-out child.
                payload = f"{index}:{status}\n".encode("ascii")
                offset = 0
                while offset < len(payload):
                    offset += os.write(write_descriptor, payload[offset:])
        except BaseException:
            pass
        finally:
            try:
                os.close(write_descriptor)
            except OSError:
                pass
        os._exit(0)

    if not _prepare_isolated_reader(
            read_descriptor, write_descriptor, pid):
        return ({location: None for location in unique}, False)
    chunks: list[bytes] = []
    total = 0
    eof = False
    child_status: Optional[int] = None
    timed_out = False
    deadline = time.monotonic() + CLAUDE_DESKTOP_WORKSPACE_PROBE_SECONDS
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate_worktree_worker(pid)
                timed_out = True
                break
            ready, _, _ = select.select(
                [read_descriptor], [], [], min(0.05, remaining))
            if ready:
                try:
                    chunk = os.read(read_descriptor, 65536)
                except BlockingIOError:
                    chunk = None
                if chunk:
                    total += len(chunk)
                    if total > CLAUDE_DESKTOP_WORKSPACE_PROBE_MAX_BYTES:
                        _terminate_worktree_worker(pid)
                        timed_out = True
                        break
                    chunks.append(chunk)
                elif chunk == b"":
                    eof = True
            if child_status is None:
                try:
                    waited, wait_status = os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    waited, wait_status = pid, 0
                if waited == pid:
                    child_status = wait_status
            if eof and child_status is not None:
                break
    except BaseException:
        _terminate_worktree_worker(pid)
        raise
    finally:
        os.close(read_descriptor)

    statuses: dict[int, int] = {}
    malformed = False
    try:
        text = b"".join(chunks).decode("ascii")
        for line in text.splitlines():
            index_text, status_text = line.split(":", 1)
            index = int(index_text)
            value = int(status_text)
            if (index < 0 or index >= len(unique) or value not in (-1, 0, 1)
                    or index in statuses):
                malformed = True
                break
            statuses[index] = value
    except (ValueError, UnicodeDecodeError):
        malformed = True
    exited = (child_status is not None and os.WIFEXITED(child_status))
    if malformed:
        return ({location: None for location in unique}, False)
    result = {
        location: (
            None if index not in statuses or statuses[index] == -1
            else statuses[index] == 1
        )
        for index, location in enumerate(unique)
    }
    complete = (not timed_out and exited and len(statuses) == len(unique)
                and all(value is not None for value in result.values()))
    return (result, complete)


def _desktop_location_statuses_isolated(
        locations: list[str],
        ) -> tuple[dict[str, Optional[bool]], bool]:
    """Compatibility name for the Desktop collector's shared path probe."""
    return _workspace_location_statuses_isolated(locations)


def _desktop_index_workspace(
        payload: dict,
        location_status: dict[str, Optional[bool]],
        ) -> tuple[str, Optional[bool]]:
    """Choose one Work group while keeping every other folder binder-only.

    ``userSelectedFolders`` is ordered by the provider. Prefer its first
    currently existing canonical directory. If every selected folder is now
    missing, retain the first as a useful lost-workspace identity. Only a unit
    with no selected folders falls back to ``cwd``; Desktop's cwd can be its
    own sandbox, so it must not displace an explicit project selection.
    """
    cwd, selected, _ = _desktop_binding_locations(payload)
    if selected:
        for location in selected:
            if location_status.get(location) is True:
                return (location, True)
        if any(location_status.get(location) is None for location in selected):
            return ("", None)
        return (selected[0], False)
    if cwd is not None:
        exists = location_status.get(cwd)
        return ((cwd, exists) if exists is not None else ("", None))
    return ("", None)


def _claude_desktop_binding_scan(
        home: Path,
        ) -> tuple[
            list[_ClaudeDesktopBindingCandidate], bool,
            _ClaudeDesktopBindingState,
        ]:
    """Read Desktop workspace metadata once for single or batch binding.

    Raw ``cwd`` and ``userSelectedFolders`` values stay inside this function.
    The wire result carries only the caller-named workspace, the provider's
    session id, and the evidence type.
    """
    snapshots, store = _claude_desktop_metadata_scan(home)
    complete = (
        store["status"] in ("ok", "missing")
        and int(store.get("unrecognized", 0)) == 0
    )
    candidates: list[_ClaudeDesktopBindingCandidate] = []
    artifact_snapshots: list[tuple[str, tuple]] = []
    enumerated_files = 0
    home_descriptor = -1
    try:
        canonical_home = home.expanduser().absolute().resolve(strict=True)
        home_descriptor = _open_directory_nofollow(canonical_home)
    except FileNotFoundError:
        canonical_home = home.expanduser().absolute()
        if snapshots:
            complete = False
    except OSError:
        canonical_home = home.expanduser().absolute()
        complete = False

    try:
        for snapshot in snapshots:
            payload = _parse_claude_desktop_metadata(
                snapshot.raw, snapshot.path.stem)
            if payload is None or home_descriptor < 0:
                complete = False
                continue
            cwd, selected_folders, locations_complete = (
                _desktop_binding_locations(payload))
            if not locations_complete:
                # A relative or otherwise unclassifiable provider location
                # cannot establish absence for any repo.
                complete = False

            try:
                source_relative = snapshot.path.relative_to(
                    canonical_home).as_posix()
                first = _backup_inventory(
                    home_descriptor, source_relative)
                second = _backup_inventory(
                    home_descriptor, source_relative)
                source_entry = first.entries.get(source_relative)
                unit_relative = PurePosixPath(source_relative).with_suffix("")
                unit_signature = first.directories.get(str(unit_relative))
                if (source_entry is None
                        or source_entry.signature
                        != _stat_signature(snapshot.metadata_info)
                        or unit_signature
                        != _stat_identity(snapshot.unit_info)
                        or first.snapshot() != second.snapshot()):
                    raise ValueError(
                        "Desktop conversation changed during binding")
            except (OSError, ValueError):
                complete = False
                continue

            enumerated_files += len(first.entries)
            if enumerated_files > CLAUDE_DESKTOP_BIND_MAX_FILES:
                complete = False
                break
            artifact_snapshots.append(
                (source_relative, first.snapshot()))
            regular_unit_files = tuple(
                canonical_home / entry.relative
                for entry in first.entries.values()
                if entry.kind == "file"
                and entry.relative != source_relative
                and unit_relative in PurePosixPath(entry.relative).parents
            )
            size = source_entry.size + sum(
                first.entries[path.relative_to(canonical_home).as_posix()].size
                for path in regular_unit_files)
            candidates.append(_ClaudeDesktopBindingCandidate(
                source=snapshot.path,
                session_id=payload["sessionId"],
                cwd=cwd,
                selected_folders=selected_folders,
                subtranscripts=regular_unit_files,
                artifact_root=canonical_home / unit_relative,
                size=size,
            ))
    finally:
        if home_descriptor >= 0:
            os.close(home_descriptor)

    state = _ClaudeDesktopBindingState(
        metadata_snapshots=tuple(snapshots),
        coverage=dict(store),
        artifact_snapshots=tuple(artifact_snapshots),
        complete=complete,
    )
    return (candidates, complete, state)


def _bind_claude_desktop_candidates(
        candidates: list[_ClaudeDesktopBindingCandidate],
        workspace: str) -> list[dict]:
    bindings: list[dict] = []
    for candidate in candidates:
        evidence: list[str] = []
        if candidate.cwd is not None and _under(candidate.cwd, workspace):
            evidence.append("working-directory")
        # A selected folder is an access root, so both relationships matter:
        # selecting `/work` can strand a conversation that accessed
        # `/work/repo`, while selecting `/work/repo/subdir` also belongs to
        # the repo being retired.
        if any(_under(selected, workspace) or _under(workspace, selected)
               for selected in candidate.selected_folders):
            evidence.append("selected-folder")
        if not evidence:
            continue
        bindings.append({
            "provider": CLAUDE_DESKTOP_PROVIDER,
            "sessionId": candidate.session_id,
            "source": str(candidate.source),
            "subtranscripts": [str(path) for path in candidate.subtranscripts],
            "artifactRoot": str(candidate.artifact_root),
            "evidence": evidence,
            "confidence": _binding_confidence(evidence),
            "sizeBytes": candidate.size,
        })
    return bindings


def bind_claude_desktop(
        home: Path, workspace: str) -> tuple[list[dict], bool]:
    candidates, complete, _ = _claude_desktop_binding_scan(home)
    return (_bind_claude_desktop_candidates(candidates, workspace), complete)


def _claude_subtranscripts(
        project_dir: Path, session_id: str,
        ) -> tuple[list[_DiscoveredRegularFile], bool]:
    """Subagent/workflow transcripts for one session.

    Kept separate from the top-level file because the provider's cleanup
    deletes the parent and leaves these behind: on this machine 181 such
    orphans exist. A bundle that copied only the parent would preserve
    the smaller half of the record.
    """
    nested = project_dir / session_id
    discovered, coverage = _discover_regular_files_nofollow(
        nested, "Claude", ".jsonl")
    return (discovered, coverage["status"] in ("ok", "missing")
            and int(coverage.get("unrecognized", 0)) == 0)


def _scans_for_paths(source: Path, root: str,
                     ceiling: Optional[int] = None, *,
                     source_info: Optional[os.stat_result] = None,
                     ) -> tuple[bool, bool]:
    """Single-workspace form, kept for callers with one question."""
    matched, complete = _scan_for_any_path(
        source, [root], ceiling=ceiling, source_info=source_info)
    return (bool(matched), complete)


def _scan_for_any_path(source: Path, roots: list[str],
                       ceiling: Optional[int] = None, *,
                       source_info: Optional[os.stat_result] = None,
                       ) -> tuple[set[str], bool]:
    """Deep scan: does this transcript mention any path inside `root`?

    Returns `(found, complete)`. Reads content and emits neither -- the
    caller learns only that `file-access` evidence exists, which is why
    this returns a boolean rather than the matches.

    `complete` is the half that matters for the gate. A scan that stopped
    before the end has not established absence, and a repo path can appear
    anywhere in a transcript: the tool call that touched it may be the
    last line of a fifty-megabyte session. Reporting a truncated look as a
    finished one is how a workspace with bindings comes back empty.

    Chunks overlap by the needle length so a path split across a chunk
    boundary is still matched -- without that, a scan is silently
    incomplete even when it reads every byte.
    """
    # Read the module constant at call time rather than binding it as a
    # default: a default is captured at definition and cannot be lowered
    # by a test, which would leave the truncation path unexercised.
    ceiling = BINDER_SCAN_CEILING_BYTES if ceiling is None else ceiling
    # Folded for the same reason `_under` is: the transcript records the
    # casing the user typed, which need not match the casing on disk.
    #
    # Every workspace at once. One pass per candidate re-reads the same
    # stores for each repo on the list -- measured here at 14.5s per repo
    # across 53 candidates, thirteen minutes spent re-reading the same six
    # gigabytes.
    needles = {root: _canon_workspace(root).casefold() for root in roots}
    if not needles:
        return (set(), True)
    overlap = max(len(n) for n in needles.values()) - 1
    found: set[str] = set()
    descriptor, before, _ = _open_regular_nofollow(source)
    if descriptor is None or before is None:
        return (found, False)
    if (source_info is not None
            and _stat_identity(before) != _stat_identity(source_info)):
        os.close(descriptor)
        return (found, False)
    try:
        with os.fdopen(
                os.dup(descriptor), "r", encoding="utf-8",
                errors="replace") as handle:
            read = 0
            carry = ""
            while True:
                chunk = handle.read(1 << 20)
                if not chunk:
                    complete = True
                    break
                read += len(chunk)
                window = carry + chunk.casefold()
                for root, needle in needles.items():
                    if root not in found and needle in window:
                        found.add(root)
                if len(found) == len(needles):
                    # Nothing left to look for in this file.
                    complete = True
                    break
                carry = window[-overlap:] if overlap else ""
                if read >= ceiling:
                    complete = False
                    break
        after = os.fstat(descriptor)
        if _stat_signature(before) != _stat_signature(after):
            return (found, False)
        return (found, complete)
    except OSError:
        return (found, False)
    finally:
        os.close(descriptor)


def bind_codex(home: Path, workspace: str, repo_url: Optional[str], *,
               deep: bool = False) -> tuple[list[dict], bool]:
    """Codex bindings start nearly free: the repository URL is already in
    the rollout's own `session_meta` header, which `collect_codex` reads
    and then discards into a group count.

    The header is not the whole story, though, and `complete` means every
    byte of every candidate transcript was read. A rollout that started
    somewhere else and later edited files in this repo names it nowhere
    in its first line -- so under `deep` the ones the header did not
    match get the same content scan Claude's do. Without that, Codex
    could be declared fully read on the strength of one line per file."""
    wanted = normalize_repo_url(repo_url) if repo_url else None
    out: list[dict] = []
    complete = True
    for root in (home / ".codex" / "sessions", home / ".codex" / "archived_sessions"):
        discovered, discovery = _discover_regular_files_nofollow(
            root, "Codex", ".jsonl")
        if discovery["status"] == "missing":
            continue
        if (discovery["status"] != "ok"
                or int(discovery.get("unrecognized", 0)) != 0):
            complete = False
        for candidate in discovered:
            path = candidate.path
            descriptor, opened, _ = _open_regular_nofollow(path)
            if descriptor is None or opened is None:
                complete = False
                continue
            try:
                with os.fdopen(os.dup(descriptor), "rb") as handle:
                    first = _read_json_line(handle)
                after = os.fstat(descriptor)
            except OSError:
                # A rollout that could not be opened was not examined. It
                # may name this workspace; nobody knows. Skipping it and
                # still reporting a completed look is how "no sessions"
                # gets asserted about a store that was never read.
                complete = False
                continue
            finally:
                os.close(descriptor)
            if (_stat_signature(opened) != _stat_signature(after)
                    or _stat_identity(opened)
                    != _stat_identity(candidate.info)):
                complete = False
                continue
            payload = (first or {}).get("payload")
            if (first or {}).get("type") != "session_meta" or not isinstance(payload, dict):
                # Same reasoning: a rollout whose header this build cannot
                # recognise is an unexamined candidate, not an absent one.
                complete = False
                continue
            git = payload.get("git") if isinstance(payload.get("git"), dict) else {}
            evidence: list[str] = []
            recorded = git.get("repository_url")
            if wanted and recorded and normalize_repo_url(recorded) == wanted:
                evidence.append("remote-url")
            cwd = payload.get("cwd")
            if isinstance(cwd, str) and _under(_canon_workspace(cwd), workspace):
                evidence.append("working-directory")
            if not evidence and deep:
                # Only the rollouts the header did not match: one that is
                # already bound gains nothing from being read again.
                found, scanned_fully = _scans_for_paths(
                    path, workspace, source_info=candidate.info)
                if not scanned_fully:
                    complete = False
                if found:
                    evidence.append("file-access")
            if not evidence:
                continue
            session_id = payload.get("id") or path.stem
            out.append({
                "provider": "codex",
                "sessionId": str(session_id),
                "source": str(path),
                "subtranscripts": [],
                "evidence": evidence,
                "confidence": _binding_confidence(evidence),
                "sizeBytes": opened.st_size,
            })
    return (out, complete)


def bind_vscode_forks(home: Path, workspace: str) -> tuple[list[dict], bool]:
    """VS Code and its forks record the folder a window was opened on, as
    a `file://` URI in each workspace-storage entry.

    What they store is editor state -- open tabs, an AI panel's history,
    per-workspace settings -- not a transcript, so a binding here says
    "this tool held state about this workspace", which is still work that
    a delete strands. Being unable to read one of these entries makes the
    scan incomplete for the same reason it does everywhere else: an entry
    that was not examined is not an entry that was absent.
    """
    out: list[dict] = []
    complete = True
    for tool, dir_name in VSCODE_FORKS:
        root = home / "Library" / "Application Support" / dir_name / "User" / "workspaceStorage"
        discovered, discovery = _discover_regular_files_nofollow(
            root, tool, "")
        if discovery["status"] == "missing":
            continue
        if (discovery["status"] != "ok"
                or int(discovery.get("unrecognized", 0)) != 0):
            complete = False
        by_entry: dict[str, list[_DiscoveredRegularFile]] = {}
        metadata: list[_DiscoveredRegularFile] = []
        for candidate in discovered:
            try:
                relative = candidate.path.relative_to(root)
            except ValueError:
                complete = False
                continue
            if not relative.parts:
                complete = False
                continue
            by_entry.setdefault(relative.parts[0], []).append(candidate)
            if len(relative.parts) == 2 and relative.name == "workspace.json":
                metadata.append(candidate)
        for candidate in sorted(metadata, key=lambda item: str(item.path)):
            meta_path = candidate.path
            raw, current, _ = _read_regular_bytes_nofollow(
                meta_path, SESSION_METADATA_MAX_BYTES)
            if raw is None or current is None:
                complete = False
                continue
            if _stat_identity(current) != _stat_identity(candidate.info):
                complete = False
                continue
            try:
                meta = json.loads(raw.decode("utf-8-sig"))
            except JSON_FILE_ERRORS:
                complete = False
                continue
            if not isinstance(meta, dict):
                complete = False
                continue
            target = meta.get("folder") or meta.get("workspace")
            recorded = _uri_to_path(target) if isinstance(target, str) else None
            if not recorded:
                complete = False
                continue
            if not _under(recorded, workspace):
                continue
            entry = meta_path.parent
            entry_files = by_entry.get(entry.name, [])
            size = sum(item.info.st_size for item in entry_files)
            out.append({
                "provider": VSCODE_PROVIDER_IDS[tool],
                "sessionId": entry.name,
                "source": str(meta_path),
                "subtranscripts": sorted(
                    str(item.path) for item in entry_files
                    if item.path != meta_path),
                # The entry directory, not `workspace.json` minus its
                # extension. An editor keeps `chat/` and `panels/` beside
                # the manifest, and letting the sealer guess flattens
                # them into digest-prefixed basenames.
                "artifactRoot": str(entry),
                "evidence": ["working-directory"],
                "confidence": "medium",
                "sizeBytes": size,
            })
    return (out, complete)


def bind_gemini(home: Path, workspace: str, *, deep: bool) -> tuple[list[dict], bool]:
    """Gemini records the workspace as `sha256(absolute path)` in every
    session file, which is an exact identity rather than a prefix guess --
    verified against this machine's own store before relying on it.

    The hash is over the path string, so it cannot answer "is this under
    the repo". `projects.json` supplies the registered paths and the ones
    inside the workspace are hashed too, which is what makes a repo's
    subdirectories and worktrees bind to the repo being retired.

    Case folding cannot help here: the hash is of the exact bytes the
    provider recorded. A workspace registered under different casing
    hashes differently and is invisible to this binder, which is why a
    content scan still runs when `deep` is set.
    """
    chat_root = home / ".gemini" / "tmp"
    discovered, discovery = _discover_regular_files_nofollow(
        chat_root, "Gemini", ".json", maximum_depth=3)
    if discovery["status"] == "missing":
        return ([], True)
    complete = (discovery["status"] == "ok"
                and int(discovery.get("unrecognized", 0)) == 0)
    chats: list[_DiscoveredRegularFile] = []
    for candidate in discovered:
        try:
            relative = candidate.path.relative_to(chat_root)
        except ValueError:
            complete = False
            continue
        if len(relative.parts) != 3 or relative.parts[1] != "chats":
            complete = False
            continue
        chats.append(candidate)
    if not chats:
        return ([], complete)

    wanted: dict[str, str] = {}

    def remember(path: str) -> None:
        wanted[hashlib.sha256(path.encode("utf-8")).hexdigest()] = path

    remember(workspace)
    # Without the registry the only hash we can compute is the workspace's
    # own, so a session held in a subdirectory or worktree is
    # unmatchable -- its `projectHash` is over a path we cannot enumerate.
    # A content scan does not rescue it either: transcripts routinely name
    # files relatively, so reading every byte and finding nothing proves
    # nothing here. Sessions exist and their workspace identity cannot be
    # reconstructed, which is the definition of an incomplete look.
    projects, _, registry_status = _gemini_registry(home)
    if projects is None:
        complete = False
        project_map: dict = {}
    else:
        project_map = projects["projects"]
    if registry_status["status"] not in ("ok", "missing"):
        complete = False
    if projects is not None:
        for path in project_map:
            if isinstance(path, str) and _under(_canon_workspace(path), workspace):
                remember(_canon_workspace(path))

    out: list[dict] = []
    for candidate in chats:
        path = candidate.path
        raw, current, _ = _read_regular_bytes_nofollow(
            path, SESSION_CONTENT_MAX_BYTES)
        if raw is None or current is None:
            complete = False
            continue
        if _stat_identity(current) != _stat_identity(candidate.info):
            complete = False
            continue
        try:
            payload = json.loads(raw.decode("utf-8-sig"))
        except JSON_FILE_ERRORS:
            complete = False
            continue
        if not isinstance(payload, dict):
            complete = False
            continue
        evidence: list[str] = []
        if payload.get("projectHash") in wanted:
            evidence.append("working-directory")
        elif deep:
            found, scanned_fully = _scans_for_paths(
                path, workspace, source_info=candidate.info)
            if not scanned_fully:
                complete = False
            if found:
                evidence.append("file-access")
        if not evidence:
            continue
        session_id = payload.get("sessionId") or path.stem
        out.append({
            "provider": "gemini",
            "sessionId": str(session_id),
            "source": str(path),
            "subtranscripts": [],
            "evidence": evidence,
            "confidence": _binding_confidence(evidence),
            "sizeBytes": current.st_size,
        })
    return (out, complete)


def bind_claude(home: Path, workspace: str, *, deep: bool) -> tuple[list[dict], bool]:
    """Claude records `gitBranch` but never a remote URL, so no Claude
    session can ever reach `high` confidence from provider metadata
    alone. That asymmetry is why binding is per-provider rather than one
    generic scanner: the Codex path reads one line, this one may have to
    read the file."""
    root = home / ".claude" / "projects"
    discovered, discovery = _discover_regular_files_nofollow(
        root, "Claude", ".jsonl")
    if discovery["status"] == "missing":
        return ([], True)
    out: list[dict] = []
    complete = (discovery["status"] == "ok"
                and int(discovery.get("unrecognized", 0)) == 0)
    for candidate in discovered:
        path = candidate.path
        try:
            relative = path.relative_to(root)
        except ValueError:
            complete = False
            continue
        # Nested JSONLs are subagent/workflow artifacts owned by their
        # top-level session, not additional primary-session candidates.
        if len(relative.parts) != 2:
            continue
        project_dir = path.parent
        descriptor, opened, _ = _open_regular_nofollow(path)
        if descriptor is None or opened is None:
            complete = False
            continue
        cwd = None
        try:
            with os.fdopen(os.dup(descriptor), "rb") as handle:
                for _ in range(CLAUDE_SCAN_LINES):
                    line = _read_json_line(handle)
                    if line is None:
                        break
                    if isinstance(line.get("cwd"), str):
                        cwd = _canon_workspace(line["cwd"])
                        break
            after = os.fstat(descriptor)
        except OSError:
            # The metadata pre-read failed, so this transcript was
            # never examined at all -- weaker than a scan that ran and
            # found nothing.
            complete = False
            continue
        finally:
            os.close(descriptor)
        if (_stat_signature(opened) != _stat_signature(after)
                or _stat_identity(opened)
                != _stat_identity(candidate.info)):
            complete = False
            continue
        evidence: list[str] = []
        if cwd and _under(cwd, workspace):
            evidence.append("working-directory")
        elif deep:
            # Only when the cheap signal missed. A session already
            # bound by its cwd gains nothing from also having read
            # files there, and scanning it would be pure cost.
            found, scanned_fully = _scans_for_paths(
                path, workspace, source_info=candidate.info)
            if not scanned_fully:
                complete = False
            if found:
                evidence.append("file-access")
        if not evidence:
            continue
        session_id = path.stem
        subs, subs_complete = _claude_subtranscripts(
            project_dir, session_id)
        if not subs_complete:
            complete = False
        out.append({
            "provider": "claude",
            "sessionId": session_id,
            "source": str(path),
            "subtranscripts": [str(item.path) for item in subs],
            "evidence": evidence,
            "confidence": _binding_confidence(evidence),
            "sizeBytes": opened.st_size + sum(
                item.info.st_size for item in subs),
        })
    return (out, complete)


# Session stores this module knows how to *find* (see the `collect_*`
# functions) paired with whether it can also *bind* them to a workspace.
# A store present on disk with no binder is the loudest kind of
# incompleteness: the scan never looked there at all, so "no sessions"
# would be a claim about two stores made on behalf of five.
BINDABLE_STORES = {
    "Claude", CLAUDE_DESKTOP_TOOL, "Codex", "Gemini",
} | set(VSCODE_PROVIDER_IDS)
KNOWN_STORE_ROOTS = {
    "Claude": (".claude/projects",),
    CLAUDE_DESKTOP_TOOL: ("/".join(CLAUDE_DESKTOP_LOCAL_SESSIONS),),
    "Codex": (".codex/sessions", ".codex/archived_sessions"),
    "Gemini": (".gemini/tmp",),
}


def unbound_stores_present(home: Path) -> list[str]:
    """Stores that exist on this machine but have no binder.

    VS Code forks live under Application Support and are enumerated by
    `collect_vscode_forks`; they are checked through the same table so a
    future binder only has to be added in one place.
    """
    present: list[str] = []

    def may_exist(root: Path) -> bool:
        # Binding coverage is a safety claim.  Never follow a store-root
        # symlink merely to decide whether that claim is complete, and never
        # turn an unreadable or malformed root into "absent".  Any named
        # object (or an access failure while looking for it) means the store
        # still needs a binder before coverage can be complete.
        try:
            root.lstat()
        except FileNotFoundError:
            return False
        except OSError:
            return True
        return True

    for store, roots in KNOWN_STORE_ROOTS.items():
        if store in BINDABLE_STORES:
            continue
        if any(may_exist(home / root) for root in roots):
            present.append(store)
    support = home / "Library" / "Application Support"
    for label, folder in VSCODE_FORKS:
        if label in BINDABLE_STORES:
            continue
        if may_exist(support / folder):
            present.append(label)
    return sorted(set(present))


def build_bindings_many(home: Path, targets: list[dict], *, deep: bool = False) -> dict:
    """`build_bindings` for several workspaces, reading each store once.

    Modore asks about every archive candidate on the screen, and a
    shallow pass never establishes completeness -- so every candidate
    needs a deep look, and doing that one repo at a time re-reads the
    whole session store per repo. Measured on this machine that is 14.5s
    across 53 candidates: thirteen minutes to answer a question the
    stores could have answered in one pass.

    Each `target` is `{"workspace": str, "repoUrl": str | None}`. The
    result maps workspace to the same shape `build_bindings` returns, so
    a caller can move between the two without reshaping anything.
    """
    workspaces = [_canon_workspace(t["workspace"]) for t in targets]
    repo_urls = {_canon_workspace(t["workspace"]): t.get("repoUrl") for t in targets}
    if not workspaces:
        return {"results": {}}

    per_workspace: dict[str, list[dict]] = {w: [] for w in workspaces}
    claude_complete = codex_complete = gemini_complete = forks_complete = True
    desktop_candidates, desktop_complete, desktop_state = (
        _claude_desktop_binding_scan(home))

    for workspace in workspaces:
        # The cheap, per-workspace parts stay per-workspace: they are
        # metadata comparisons, not file reads, and the shared cost is
        # entirely in the content scan below.
        claude, ok = bind_claude(home, workspace, deep=False)
        claude_complete = claude_complete and ok
        codex, ok = bind_codex(home, workspace, repo_urls[workspace], deep=False)
        codex_complete = codex_complete and ok
        gemini, ok = bind_gemini(home, workspace, deep=False)
        gemini_complete = gemini_complete and ok
        forks, ok = bind_vscode_forks(home, workspace)
        forks_complete = forks_complete and ok
        desktop = _bind_claude_desktop_candidates(
            desktop_candidates, workspace)
        per_workspace[workspace] = claude + desktop + codex + gemini + forks

    if deep:
        bound_sources = {w: {b["source"] for b in per_workspace[w]} for w in workspaces}
        deep_candidates, deep_complete = _deep_scan_candidates(home)
        claude_complete = claude_complete and deep_complete["claude"]
        codex_complete = codex_complete and deep_complete["codex"]
        gemini_complete = gemini_complete and deep_complete["gemini"]
        for provider, candidate in deep_candidates:
            path = candidate.path
            # `str`, not `Path`: `bound_sources` holds the same strings the
            # binders emit, and comparing the two types silently never
            # matches -- which rescans every already-bound file and adds a
            # second, differently-identified binding for it.
            source = str(path)
            unbound = [w for w in workspaces if source not in bound_sources[w]]
            if not unbound:
                continue
            matched, scanned_fully = _scan_for_any_path(
                path, unbound, source_info=candidate.info)
            if not scanned_fully:
                if provider == "claude":
                    claude_complete = False
                elif provider == "codex":
                    codex_complete = False
                else:
                    gemini_complete = False
            for workspace in matched:
                per_workspace[workspace].append(
                    _file_access_binding(
                        provider, path, source_info=candidate.info)
                )

    unbound_stores = unbound_stores_present(home)
    scanned_fully = (
        claude_complete and desktop_complete and codex_complete
        and gemini_complete and forks_complete and not unbound_stores)
    fingerprint = store_fingerprint(home, desktop_state=desktop_state)
    results = {}
    for workspace in workspaces:
        bindings = sorted(per_workspace[workspace],
                          key=lambda b: (b["provider"], b["sessionId"]))
        results[workspace] = _binding_result(
            workspace, repo_urls[workspace], deep, bindings, fingerprint,
            claude_complete, desktop_complete, codex_complete,
            gemini_complete, forks_complete, unbound_stores, scanned_fully,
        )
    return {"results": results}


def _deep_scan_candidates(
        home: Path,
        ) -> tuple[list[tuple[str, _DiscoveredRegularFile]], dict[str, bool]]:
    """Every bounded regular file a content scan may consider.

    Discovery status travels with the list. A FIFO, symlink, over-depth
    namespace, or unreadable directory is omitted from content reads but must
    still make that provider's coverage incomplete.
    """
    candidates: list[tuple[str, _DiscoveredRegularFile]] = []
    complete = {"claude": True, "codex": True, "gemini": True}

    claude_root = home / ".claude" / "projects"
    discovered, coverage = _discover_regular_files_nofollow(
        claude_root, "Claude", ".jsonl")
    complete["claude"] = (
        coverage["status"] in ("ok", "missing")
        and int(coverage.get("unrecognized", 0)) == 0)
    for candidate in discovered:
        try:
            relative = candidate.path.relative_to(claude_root)
        except ValueError:
            complete["claude"] = False
            continue
        if len(relative.parts) == 2:
            candidates.append(("claude", candidate))

    for root in (home / ".codex" / "sessions",
                 home / ".codex" / "archived_sessions"):
        discovered, coverage = _discover_regular_files_nofollow(
            root, "Codex", ".jsonl")
        if (coverage["status"] not in ("ok", "missing")
                or int(coverage.get("unrecognized", 0)) != 0):
            complete["codex"] = False
        candidates.extend(("codex", candidate) for candidate in discovered)

    gemini_root = home / ".gemini" / "tmp"
    discovered, coverage = _discover_regular_files_nofollow(
        gemini_root, "Gemini", ".json", maximum_depth=3)
    complete["gemini"] = (
        coverage["status"] in ("ok", "missing")
        and int(coverage.get("unrecognized", 0)) == 0)
    for candidate in discovered:
        try:
            relative = candidate.path.relative_to(gemini_root)
        except ValueError:
            complete["gemini"] = False
            continue
        if len(relative.parts) != 3 or relative.parts[1] != "chats":
            complete["gemini"] = False
            continue
        candidates.append(("gemini", candidate))

    candidates.sort(key=lambda item: (item[0], str(item[1].path)))
    return (candidates, complete)


def _file_access_session_id(
        provider: str, path: Path, home: Optional[Path] = None, *,
        source_info: Optional[os.stat_result] = None) -> str:
    """The id each store's own binder would have used.

    Falling back to the filename would give the same session two
    different identities depending on which evidence found it, and the
    manifest would then record a session the provider cannot be asked
    about.
    """
    if provider == CLAUDE_DESKTOP_PROVIDER:
        metadata = _claude_desktop_metadata_for_path(path)
        payload, status = _read_claude_desktop_metadata(
            metadata or path, home)
        if status == "ok" and payload is not None:
            session_id = payload.get("sessionId")
            if isinstance(session_id, str) and session_id:
                return session_id
        # Never let ``audit.jsonl`` collapse every Desktop conversation to
        # the same id even if its metadata was temporarily unreadable.
        if metadata is not None:
            return metadata.stem
    if provider == "claude":
        return path.stem
    if provider == "gemini":
        raw, current, _ = _read_regular_bytes_nofollow(
            path, SESSION_CONTENT_MAX_BYTES)
        if (raw is not None and current is not None
                and (source_info is None or _stat_identity(current)
                     == _stat_identity(source_info))):
            try:
                payload = json.loads(raw.decode("utf-8-sig"))
            except JSON_FILE_ERRORS:
                payload = None
            if isinstance(payload, dict) and payload.get("sessionId"):
                return str(payload["sessionId"])
    else:
        descriptor, current, _ = _open_regular_nofollow(path)
        if descriptor is not None and current is not None:
            try:
                if (source_info is None or _stat_identity(current)
                        == _stat_identity(source_info)):
                    with os.fdopen(os.dup(descriptor), "rb") as handle:
                        first = _read_json_line(handle)
                    payload = (first or {}).get("payload")
                    if isinstance(payload, dict) and payload.get("id"):
                        return str(payload["id"])
            except OSError:
                pass
            finally:
                os.close(descriptor)
    return path.stem


def _file_access_binding(
        provider: str, path: Path, *,
        source_info: Optional[os.stat_result] = None) -> dict:
    current = source_info
    if current is None:
        descriptor, current, _ = _open_regular_nofollow(path)
        if descriptor is not None:
            os.close(descriptor)
    return {
        "provider": provider,
        "sessionId": _file_access_session_id(
            provider, path, source_info=source_info),
        "source": str(path),
        "subtranscripts": [],
        "evidence": ["file-access"],
        "confidence": _binding_confidence(["file-access"]),
        "sizeBytes": current.st_size if current is not None else 0,
    }


def store_fingerprint(
        home: Path, *,
        desktop_state: Optional[_ClaudeDesktopBindingState] = None,
        ) -> dict:
    """Digest over every candidate file in every bindable store.

    An assessment is a statement about a moment. Sealing hundreds of
    megabytes takes long enough for an agent to finish a turn and write a
    new session, and nothing about "these are the bound conversations"
    stays true across that. A timestamp would not catch it either -- the
    question is not "is the newest file newer" but "is this the same set
    of candidates I judged", which a rewritten or removed file changes
    just as much as an added one.

    Transcript content is never retained. Ordinary stores contribute paths,
    sizes, and mtimes; Desktop contributes its already-read metadata snapshot
    plus the no-follow conversation-unit inventory used by its binder.
    """
    hasher = hashlib.sha256()
    count = 0
    # Bind coverage also depends on every known store root. Its absent/present
    # state must participate in the revalidation token or a
    # stale "complete, zero sessions" assessment can survive a newly-created
    # Desktop store. lstat deliberately does not follow a leaf symlink.
    for store, roots in sorted(KNOWN_STORE_ROOTS.items()):
        for relative in sorted(roots):
            root = home / relative
            try:
                info = root.lstat()
            except FileNotFoundError:
                state = "missing"
            except OSError as exc:
                state = f"unreadable:{exc.errno}"
            else:
                state = "\0".join(str(value) for value in _stat_signature(info))
            hasher.update(
                f"store-root\0{store}\0{relative}\0{state}\n".encode("utf-8"))
    if desktop_state is None:
        _, _, desktop_state = _claude_desktop_binding_scan(home)
    desktop_snapshots = desktop_state.metadata_snapshots
    desktop_coverage = desktop_state.coverage
    hasher.update((
        "desktop-coverage\0"
        + json.dumps(desktop_coverage, sort_keys=True, separators=(",", ":"))
        + "\n"
    ).encode("utf-8"))
    hasher.update(
        f"desktop-binding-complete\0{int(desktop_state.complete)}\n".encode(
            "utf-8"))
    for snapshot in sorted(desktop_snapshots, key=lambda item: str(item.path)):
        hasher.update((
            f"{snapshot.path}\0"
            + "\0".join(str(value) for value in
                          _stat_signature(snapshot.metadata_info))
            + "\n"
        ).encode("utf-8"))
        count += 1
    for source_relative, artifact_snapshot in desktop_state.artifact_snapshots:
        hasher.update((
            "desktop-unit\0" + source_relative + "\0"
            + json.dumps(
                artifact_snapshot, ensure_ascii=False,
                separators=(",", ":"),
            )
            + "\n"
        ).encode("utf-8"))
        # Metadata itself was counted above; the inventory also contains it.
        count += max(0, len(artifact_snapshot[0]) - 1)
    for path in sorted(
        list((home / ".claude" / "projects").glob("*/*.jsonl"))
        + list((home / ".codex" / "sessions").rglob("*.jsonl"))
        + list((home / ".codex" / "archived_sessions").rglob("*.jsonl"))
        + list((home / ".gemini" / "tmp").glob("*/chats/*.json"))
        + [meta for _, folder in VSCODE_FORKS
           for meta in (home / "Library" / "Application Support" / folder
                        / "User" / "workspaceStorage").glob("*/workspace.json")]
    ):
        try:
            info = path.stat()
        except OSError:
            # A file that vanished between listing and stat is itself a
            # change, and folding its path in keeps that visible.
            hasher.update(f"{path}\0missing\n".encode("utf-8"))
            count += 1
            continue
        hasher.update(
            f"{path}\0{info.st_size}\0{info.st_mtime_ns}\n".encode("utf-8"))
        count += 1
    return {"digest": hasher.hexdigest(), "fileCount": count}


def build_bindings(home: Path, workspace: str, *, repo_url: Optional[str] = None,
                   deep: bool = False) -> dict:
    """The whole output of `bind`.

    `assessed` is always true here, and that is the field the consumer
    actually needs: it is what lets "a binder ran and found nothing" be
    told apart from "no binder ran". An empty `bindings` list on its own
    cannot make that distinction, and a consumer that treats the two the
    same will delete a workspace whose conversations nobody checked for.
    """
    workspace = _canon_workspace(workspace)
    claude_bindings, claude_complete = bind_claude(home, workspace, deep=deep)
    desktop_candidates, desktop_complete, desktop_state = (
        _claude_desktop_binding_scan(home))
    desktop_bindings = _bind_claude_desktop_candidates(
        desktop_candidates, workspace)
    codex_bindings, codex_complete = bind_codex(home, workspace, repo_url, deep=deep)
    gemini_bindings, gemini_complete = bind_gemini(home, workspace, deep=deep)
    fork_bindings, forks_complete = bind_vscode_forks(home, workspace)
    bindings = (claude_bindings + desktop_bindings + codex_bindings
                + gemini_bindings + fork_bindings)
    unbound = unbound_stores_present(home)
    # Completeness is a property of the whole machine, not of the store
    # that happened to be scanned last. One unreadable rollout, one
    # unrecognised header, or one store with no binder is enough to make
    # "this workspace has no conversations" an assertion nobody checked.
    scanned_fully = (
        claude_complete and desktop_complete and codex_complete
        and gemini_complete and forks_complete and not unbound)
    bindings.sort(key=lambda b: (b["provider"], b["sessionId"]))
    return _binding_result(
        workspace, repo_url, deep, bindings,
        store_fingerprint(home, desktop_state=desktop_state),
        claude_complete, desktop_complete, codex_complete,
        gemini_complete, forks_complete, unbound, scanned_fully,
    )


# The frozen wire contract for one workspace's snapshot. Version 1.
#
# Everything a consumer outside this repository (Zoint first) may rely
# on. Three semantic limits are part of the contract, not commentary:
#
# 1. `coverage: "complete"` means every candidate binding was
#    conclusively classified -- decided by authoritative metadata or
#    read to EOF and found not to mention the workspace. It does NOT
#    mean the machine was completely observed.
# 2. `storeFingerprint` identifies the session-store state that was
#    observed at snapshot time, for same-or-changed comparison. It is
#    not a provenance proof of anything inside the stores.
# 3. A snapshot is historical evidence, never destructive authorization.
#    Anything acting on it must have Modore revalidate at the moment of
#    action -- the `revalidate` hook on the archive path exists for
#    exactly this.
#
# Additive changes (new optional keys) do not bump the version;
# renaming, removing, or changing the meaning of any key listed here
# does.
SNAPSHOT_SCHEMA = "modore.agent-state-snapshot"
SNAPSHOT_SCHEMA_VERSION = 1


def _binding_result(workspace, repo_url, deep, bindings, fingerprint,
                    claude_complete, desktop_complete, codex_complete,
                    gemini_complete, forks_complete, unbound,
                    scanned_fully) -> dict:
    """One workspace's answer, assembled the same way whichever path
    produced it -- single or batch. Kept in one place so the two cannot
    drift into reporting coverage differently."""
    return {
        "schema": SNAPSHOT_SCHEMA,
        "schemaVersion": SNAPSHOT_SCHEMA_VERSION,
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "contract": ("session ids, evidence types, and sizes only; transcript "
                     "content is read for file-access evidence but never retained"),
        "workspace": workspace,
        "repoUrl": normalize_repo_url(repo_url) if repo_url else None,
        "deep": deep,
        # How much of the store was actually examined, which is a
        # different claim from whether the run finished.
        #
        #   shallow   -- matched recorded working directories only, so an
        #                empty result means "no session was *run* here",
        #                not "no session touched this repo".
        #   truncated -- a look that started and could not finish: a
        #                content scan that stopped early, a transcript
        #                that would not open, a store whose identity data
        #                is missing. It tried; it did not conclude.
        #   complete  -- every candidate was conclusively classified.
        #                Either its own metadata was authoritative enough
        #                to decide, or it was read to EOF and found not to
        #                mention the workspace. Not "every byte was read":
        #                a session already bound by its header gains
        #                nothing from being read again, and editor entries
        #                have no transcript body at all.
        "coverage": ("complete" if scanned_fully else "truncated") if deep else "shallow",
        "coverageDetail": {
            "claude": "complete" if claude_complete else "incomplete",
            "claudeDesktop": (
                "complete" if desktop_complete else "incomplete"),
            "codex": "complete" if codex_complete else "incomplete",
            "gemini": "complete" if gemini_complete else "incomplete",
            "editors": "complete" if forks_complete else "incomplete",
            "unboundStores": unbound,
        },
        "assessed": True,
        "storeFingerprint": fingerprint,
        "bindings": bindings,
        "summary": {
            "total": len(bindings),
            "byProvider": {
                p: sum(1 for b in bindings if b["provider"] == p)
                for p in (
                    "claude", CLAUDE_DESKTOP_PROVIDER, "codex", "gemini",
                    *sorted(VSCODE_PROVIDER_IDS.values()),
                )
            },
            "byConfidence": {
                c: sum(1 for b in bindings if b["confidence"] == c)
                for c in ("high", "medium", "low")
            },
            "sizeBytes": sum(b["sizeBytes"] for b in bindings),
        },
    }


def _format_size(size_bytes: int) -> str:
    if size_bytes >= 1 << 30:
        return f"{size_bytes / (1 << 30):.1f}GB"
    if size_bytes >= 1 << 20:
        return f"{size_bytes / (1 << 20):.0f}MB"
    return f"{size_bytes / 1024:.0f}KB"


def render_report(scree: dict, limit: int) -> str:
    lines = ["Modore scree — a map of what agents left behind (metadata-only · deterministic join)"]
    store_bits = []
    for store in scree["stores"]:
        if store["status"] == "missing":
            store_bits.append(f"{store['store']} none")
        else:
            note = f"+unresolved {store['unrecognized']}" if store["unrecognized"] else ""
            if store.get("subtranscripts"):
                note += f"+nested {store['subtranscripts']}"
            store_bits.append(f"{store['store']} {store['count']}{note}")
    lines.append("stores: " + " · ".join(store_bits))
    groups = scree["groups"]
    cross = sum(1 for g in groups if g["cross_tool"])
    orphan = sum(1 for g in groups if g["orphan"])
    lines.append(f"{len(groups)} groups — cross-tool {cross} · orphan {orphan}"
                 f" · unresolved sessions {scree['unresolved_sessions']}")
    lineage_summary = scree.get("lineage", {}).get("summary")
    if lineage_summary:
        lineage_line = (f"work paths {lineage_summary['total']}:"
                        f" alive+git {lineage_summary['alive_git']}"
                        f" · alive+plain {lineage_summary['alive_plain']}"
                        f" · vanished {lineage_summary['vanished']}")
        if lineage_summary.get("unknown"):
            lineage_line += f" · unknown {lineage_summary['unknown']}"
        if lineage_summary.get("case_ghosts"):
            lineage_line += f" · case ghosts {lineage_summary['case_ghosts']}"
        lines.append(lineage_line)
    lines.append("")
    for rank, group in enumerate(groups[:limit], start=1):
        marks = []
        if group["cross_tool"]:
            marks.append("cross-tool")
        if group["orphan"]:
            marks.append("orphan")
        elif group["orphan"] is None:
            marks.append("path unknown")
        if group["worktrees"]:
            marks.append(f"worktree {len(group['worktrees'])}")
        tools = " · ".join(f"{name} {count}" for name, count in sorted(group["tools"].items()))
        label = group["key"] if group["grouped_by"] == "repo" else group["key"][3:]
        lines.append(f"{rank:2d}. [{'|'.join(marks) or 'single'}] {label}")
        lines.append(f"     {tools} | workspaces {len(group['workspaces'])}"
                     f" | {_format_size(group['size_bytes'])} | last active {group['last_active']}")
    retention = scree.get("retention", {})
    if retention.get("stores"):
        lines.append("")
        lines.append("retention forecast (estimated from observed file ages)")
        mode_label = {"rolling": "rolling", "long": "long retention", "insufficient": "insufficient data",
                      "configured": "configured"}
        for store in retention["stores"]:
            bits = [mode_label.get(store["mode"], store["mode"])]
            if store["mode"] == "rolling":
                bits[0] = f"rolling ~{store['window_days']}d"
            elif store["mode"] == "configured":
                days = store["configured_days"]
                bits[0] = ("configured: kept indefinitely" if days >= EFFECTIVELY_INDEFINITE_DAYS
                            else f"configured ~{days}d")
            bits.append(f"oldest {store['oldest_days']}d")
            if store["stalled"]:
                bits.append("recording may have stalled")
            lines.append(f"  {store['store']}: " + " · ".join(bits))
        expiring = retention.get("expiring", [])
        if expiring:
            wanted = [e for e in expiring if not e.get("owner_deleted")]
            alive = [e for e in wanted if e["story_alive"] is True]
            orphaned = [e for e in wanted if e["story_alive"] is False]
            unknown = [e for e in wanted if e["story_alive"] is None]
            counts = [f"alive workspaces {len(alive)}",
                      f"orphaned {len(orphaned)}",
                      f"unknown {len(unknown)}"]
            discarded = len(expiring) - len(wanted)
            if discarded:
                counts.append(f"already deleted in the app {discarded}")
            lines.append(f"  expiring soon (within D-{EXPIRY_SOON_DAYS}) {len(expiring)}"
                         f" — " + " · ".join(counts))
            for entry in alive[:5]:
                lines.append(f"    D-{entry['days_left']} {entry['workspace']}"
                             f" ({entry['tool']}, {_format_size(entry['size_bytes'])})")
    worktrees = scree.get("worktrees", {})
    if worktrees.get("items"):
        items = worktrees["items"]
        counts: dict[str, int] = {}
        for item in items:
            counts[item["verdict"]] = counts.get(item["verdict"], 0) + 1
        lines.append("")
        lines.append("worktree anchor judgment (git registry · push state, read-only)")
        strays = [i for i in items if i.get("stray_checkout")]
        lines.append(f"  total {len(items)} — protected (local material or lock) {counts.get('protected', 0)}"
                     f" · Git copy evidence {counts.get('rebuildable', 0)}"
                     f" · unreadable {counts.get('unreadable', 0)}"
                     f" · unregistered {sum(1 for i in items if i['registered'] is False)}"
                     f" · registration unknown {sum(1 for i in items if i['registered'] is None)}"
                     f" · stray checkouts {len(strays)}")
        for item in strays:
            lines.append(f"    stray checkout: {item['path']} @ {item['branch']}"
                         f" ({item['verdict']}, unpushed {item['unpushed_commits']})")
        if worktrees["registered_missing"]:
            lines.append(f"  registry orphans (registered but vanished on disk) {len(worktrees['registered_missing'])}")
        for item in [i for i in items if i["verdict"] == "rebuildable"][:6]:
            lines.append(f"    Git copy evidence: {item['path']} (last commit {item['last_commit'] or '?'})")
        lines.append("  live usage unverified; no cleanup authorized; disk reclaim not measured")
        for item in items:
            for error in item.get("errors", []):
                lines.append(f"    {item['path']}: {error['operation']} · {error['reason']}")
        if worktrees.get("truncated"):
            lines.append("  partial inventory; completed evidence retained")
    return "\n".join(lines)


MAX_PRESERVE_BYTES = 8 * 1024 * 1024

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")
_API_KEY_RE = re.compile(
    r"\b(?:sk|pk)-[A-Za-z0-9]{16,}\b"
    r"|\bgh[opsu]_[A-Za-z0-9]{16,}\b"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|\bASIA[0-9A-Z]{16}\b"
    r"|\bxox[baprs]-[A-Za-z0-9-]{10,}\b"
    r"|\bAIza[A-Za-z0-9_-]{20,}\b"
    r"|\bglpat-[A-Za-z0-9_-]{16,}\b")


def mask_text(text: str, home: Path) -> str:
    """Default-on redaction: email, JWT, PEM private keys, known API-key
    prefixes, and the caller's home path. Order matters — keys before the
    generic home-path swap so a key embedded in a home-relative path still
    gets caught by its own pattern first."""
    text = _PRIVATE_KEY_RE.sub("<private-key-redacted>", text)
    text = _JWT_RE.sub("<jwt-redacted>", text)
    text = _API_KEY_RE.sub("<api-key-redacted>", text)
    text = _EMAIL_RE.sub("<email-redacted>", text)
    home_str = str(home)
    if home_str:
        text = text.replace(home_str, "~")
    return text


# Content-block kinds that carry prose across the stores seen so far.
# Claude writes `text`; Codex splits the same thing by direction into
# `input_text`/`output_text`. Matching only `text` silently produced empty
# exports for every Codex session -- and Codex is the larger store on a
# machine that uses both.
TURN_TEXT_TYPES = ("text", "input_text", "output_text")


@dataclass(frozen=True)
class VisibleTurn:
    """One person-visible turn with its provider event provenance.

    Iteration deliberately yields only ``(role, text)`` so the title,
    inspect, and preserve readers keep consuming the same canonical
    conversation definition. Timestamp and event identity are additive
    provenance for search/evidence; they never change what counts as a
    visible turn.
    """

    role: str
    text: str
    at: Optional[str] = None
    event_id: Optional[str] = None

    def __iter__(self):
        yield self.role
        yield self.text


def _event_string(container: dict, *keys: str) -> Optional[str]:
    for key in keys:
        value = container.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _extract_turn(line: dict) -> Optional[VisibleTurn]:
    """Best-effort visible turn from one Claude, Codex, or Gemini record."""
    message = line.get("message") if isinstance(line.get("message"), dict) else None
    payload = line.get("payload") if isinstance(line.get("payload"), dict) else None
    container = message or payload
    if not isinstance(container, dict):
        return None
    role = container.get("role") or line.get("type")
    at = _event_string(line, "timestamp", "createdAt", "created_at", "_audit_timestamp") \
        or _event_string(container, "timestamp", "createdAt", "created_at")
    event_id = _event_string(line, "uuid", "eventId", "event_id") \
        or _event_string(container, "id", "uuid", "eventId", "event_id")
    content = container.get("content")
    if isinstance(content, str):
        return VisibleTurn(str(role or "?"), content, at, event_id)
    if isinstance(content, list):
        # Gemini's items carry `text` with no `type` at all, so an item
        # that is nothing but text counts as text.
        parts = [c.get("text", "") for c in content
                 if isinstance(c, dict)
                 and (c.get("type") in TURN_TEXT_TYPES or ("text" in c and "type" not in c))]
        joined = "\n".join(p for p in parts if p)
        return VisibleTurn(str(role or "?"), joined, at, event_id) if joined else None
    # Codex also emits a plain `agent_message` payload whose text is not
    # wrapped in a content list at all.
    if isinstance(container.get("message"), str) and container.get("type") == "agent_message":
        return VisibleTurn("assistant", container["message"], at, event_id)
    return None


# --- Session titles (display only, never gate input) -----------------------
#
# Binding evidence is a fact about deletion safety. A title is a fact
# about a person's memory, and the two must not be mixed: a title is
# lossy, guessed, and sometimes wrong, and nothing that decides whether a
# workspace may be deleted is allowed to rest on it.
#
# Extracting one is the first time this module retains any part of a
# conversation, so the terms are narrow: local only, masked by default,
# one line, length-capped, and produced for a session the caller names --
# never swept.

TITLE_MAX_CHARS = 80
# Above this a user turn is pasted context -- a stack trace, a file, a
# transcript -- not a request. Such a turn describes what was handed to
# the agent, not what the person wanted.
TITLE_PASTE_CHARS = 600
# Below this it is an acknowledgement: "네", "ok", "continue".
TITLE_MIN_CHARS = 8
# Turns that are structurally not requests, however long they are.
TITLE_SKIP_PREFIXES = ("/", "<", "#", "```")
# Phrases that resume or acknowledge rather than ask. They are real user
# turns of a reasonable length, so no length or shape rule catches them,
# and as a title they describe the mechanics of the session instead of
# its subject. Matched against the whole first line, folded -- a request
# that merely contains "continue" is still a request.
TITLE_BOILERPLATE = {
    "continue", "continue.", "go on", "go ahead", "proceed", "keep going",
    "continue from where you left off", "continue from where you left off.",
    "resume", "이어서", "계속", "계속해", "계속해줘", "진행", "진행해", "ㄱㄱ",
}


class _BoundedBinaryLines:
    """Iterate complete binary lines without ever allocating a giant line."""

    def __init__(self, handle, *, maximum_bytes: int,
                 deadline: Optional[float] = None, maximum_line_bytes: Optional[int] = None):
        self.maximum_line_bytes = MAX_LINE_BYTES if maximum_line_bytes is None else maximum_line_bytes
        self.handle = handle
        self.maximum_bytes = maximum_bytes
        self.deadline = deadline
        self.consumed = 0
        self.truncated = False
        self.timed_out = False
        self.reached_eof = False

    def _past_deadline(self) -> bool:
        if self.deadline is not None and time.monotonic() >= self.deadline:
            self.timed_out = True
            self.truncated = True
            return True
        return False

    def __iter__(self):
        while not self._past_deadline():
            remaining = self.maximum_bytes - self.consumed
            if remaining <= 0:
                # One byte is enough to distinguish an exact-boundary EOF
                # from omitted content, and is still a fixed allocation.
                if self.handle.read(1):
                    self.truncated = True
                else:
                    self.reached_eof = True
                return
            line = self.handle.readline(min(self.maximum_line_bytes + 1, remaining + 1))
            if not line:
                self.reached_eof = True
                return
            self.consumed += len(line)
            if self.consumed > self.maximum_bytes:
                self.truncated = True
                return
            oversized = len(line) > self.maximum_line_bytes
            if oversized:
                self.truncated = True
            # readline(limit) returns a prefix when a line exceeds the cap.
            # Drain that one line in equally bounded chunks so a later healthy
            # record remains visible without ever materialising the damaged
            # line. Draining still spends the per-file byte/deadline budget.
            while line and not line.endswith(b"\n") and oversized:
                if self._past_deadline():
                    return
                remaining = self.maximum_bytes - self.consumed
                if remaining <= 0:
                    self.truncated = True
                    return
                line = self.handle.readline(min(self.maximum_line_bytes + 1, remaining + 1))
                self.consumed += len(line)
                if self.consumed > self.maximum_bytes:
                    self.truncated = True
                    return
            if oversized:
                continue
            yield line


def _read_jsonl_turns(
        handle, *, deadline: Optional[float] = None,
        maximum_bytes: Optional[int] = None,
        maximum_line_bytes: Optional[int] = None,
        ) -> tuple[list[VisibleTurn], bool, bool, bool, bool]:
    """Decode bounded visible records from an already-open binary stream."""
    turns: list[VisibleTurn] = []
    decoded_any = False
    parse_failed = False
    lines = _BoundedBinaryLines(
        handle,
        maximum_bytes=(SESSION_CONTENT_MAX_BYTES
                       if maximum_bytes is None else maximum_bytes),
        deadline=deadline, maximum_line_bytes=maximum_line_bytes)
    for line in lines:
        try:
            parsed = json.loads(line)
        except JSON_PARSE_ERRORS:
            parse_failed = True
            continue
        if not isinstance(parsed, dict):
            parse_failed = True
            continue
        decoded_any = True
        turn = _extract_turn(parsed)
        if turn:
            turns.append(turn)
    return (turns, decoded_any, lines.truncated, lines.timed_out,
            parse_failed)


def _read_session_turns(
        source: Path, home: Optional[Path] = None, *,
        deadline: Optional[float] = None, full_content: bool = False,
        expected_fingerprint: Optional[tuple] = None,
        ) -> tuple[list[VisibleTurn], str]:
    """`(turns, status)` for one session.

    The status is the half that matters. A transcript that vanished
    between binding and reading is the normal case here -- providers
    sweep their own stores -- and "no conversation" and "the conversation
    can no longer be read" are different facts to put in front of someone
    deciding whether to delete something. Returning `[]` for both is the
    same collapse the coverage work spent its length preventing, and it
    reappeared the moment a new reader was written.

    Status is one of `ok`, `missing`, `unreadable`, `unrecognized`,
    `truncated`, or `time`.
    """
    desktop_descriptor, _, desktop_status = _open_claude_desktop_primary(
        source, home)
    if desktop_status != "not-desktop":
        if desktop_status != "ok" or desktop_descriptor is None:
            return ([], desktop_status)
        try:
            before = os.fstat(desktop_descriptor)
            if expected_fingerprint is not None and _search_stat_fingerprint(before) != expected_fingerprint:
                return ([], "unreadable")
            with os.fdopen(os.dup(desktop_descriptor), "rb") as handle:
                (turns, decoded_any, truncated, timed_out,
                 parse_failed) = _read_jsonl_turns(
                    handle, deadline=deadline, **({"maximum_bytes": sys.maxsize,
                        "maximum_line_bytes": 16 * 1024 * 1024} if full_content else {}))
            after = os.fstat(desktop_descriptor)
        except OSError:
            return ([], "unreadable")
        finally:
            os.close(desktop_descriptor)
        if _stat_signature(before) != _stat_signature(after):
            return ([], "unreadable")
        if timed_out:
            return (turns, "time")
        if truncated:
            return (turns, "truncated")
        if not decoded_any and before.st_size > 0:
            return ([], "unrecognized")
        if parse_failed:
            return (turns, "parse")
        return (turns, "ok")
    turns: list[VisibleTurn] = []
    if source.suffix == ".json":
        if deadline is not None and time.monotonic() >= deadline:
            return ([], "time")
        raw, read_info, read_status = _read_regular_bytes_nofollow(
            source, SESSION_CONTENT_MAX_BYTES)
        if raw is None:
            return ([], read_status)
        if expected_fingerprint is not None and (read_info is None or
                _search_stat_fingerprint(read_info) != expected_fingerprint):
            return ([], "unreadable")
        try:
            payload = json.loads(raw.decode("utf-8-sig"))
        except JSON_PARSE_ERRORS:
            return ([], "unrecognized")
        if deadline is not None and time.monotonic() >= deadline:
            return ([], "time")
        if not isinstance(payload, dict):
            return ([], "unrecognized")
        messages = payload.get("messages")
        if not isinstance(messages, list):
            # A JSON object that happens to sit in Gemini's chats directory
            # is not evidence of an empty conversation.  Only the provider's
            # messages array is a structure this reader can exhaustively
            # inspect; anything else must withhold a definitive absence.
            return ([], "unrecognized")
        for message in messages:
            if not isinstance(message, dict):
                return ([], "unrecognized")
            # Gemini names the speaker `type`, where the JSONL stores use
            # `role`. Without normalising it every Gemini turn arrives
            # with an unknown speaker and no user request is ever found,
            # so the title silently degrades to the weakest fallback.
            normalised = dict(message)
            if "role" not in normalised and isinstance(normalised.get("type"), str):
                normalised["role"] = normalised["type"]
            turn = _extract_turn({
                "message": normalised,
                "timestamp": message.get("timestamp"),
                "uuid": message.get("uuid"),
            })
            if turn:
                turns.append(turn)
        return (turns, "ok")

    descriptor, before, open_status = _open_regular_nofollow(source)
    if descriptor is None or before is None:
        return ([], open_status)
    try:
        if expected_fingerprint is not None and _search_stat_fingerprint(before) != expected_fingerprint:
            return ([], "unreadable")
        with os.fdopen(os.dup(descriptor), "rb") as handle:
            (turns, decoded_any, truncated, timed_out,
             parse_failed) = _read_jsonl_turns(
                handle, deadline=deadline, **({"maximum_bytes": sys.maxsize,
                        "maximum_line_bytes": 16 * 1024 * 1024} if full_content else {}))
        after = os.fstat(descriptor)
    except OSError:
        return ([], "unreadable")
    finally:
        os.close(descriptor)
    if _stat_signature(before) != _stat_signature(after):
        return ([], "unreadable")
    if timed_out:
        return (turns, "time")
    if truncated:
        return (turns, "truncated")
    # A JSONL file none of whose lines parsed is not an empty
    # conversation; it is a file this build cannot read.
    if not decoded_any and before.st_size > 0:
        return ([], "unrecognized")
    if parse_failed:
        return (turns, "parse")
    return (turns, "ok")


def _canonical_visible_turns(turns: list[VisibleTurn]) -> list[VisibleTurn]:
    """Collapse provider duplicates and remove harness-only roles."""
    deduped: list[VisibleTurn] = []
    for turn in turns:
        if (deduped and deduped[-1].role == turn.role
                and deduped[-1].text == turn.text):
            previous = deduped[-1]
            deduped[-1] = VisibleTurn(
                previous.role,
                previous.text,
                previous.at or turn.at,
                previous.event_id or turn.event_id,
            )
            continue
        deduped.append(turn)
    return [turn for turn in deduped
            if turn.role.lower() not in ("developer", "system")]


def visible_turns(
        source: Path, home: Optional[Path] = None, *,
        deadline: Optional[float] = None, full_content: bool = False,
        expected_fingerprint: Optional[tuple] = None,
        ) -> tuple[list[VisibleTurn], str]:
    """`(turns, status)` for one session, as a person would read it.

    The single definition of what counts as the conversation. It lived
    inside `inspect` and nothing else could reach it, so every other
    reader answered a slightly different question about the same file --
    `search` could return the same Codex reply twice or surface harness
    instructions as a hit, and `title` could name a session after
    something the harness said rather than anything a person did.

    Two provider facts, both measured rather than assumed:

    Codex records one reply twice, as `response_item/message` and again
    as `event_msg/agent_message`, so a straight read doubles every agent
    turn -- 16 of 41 turns on a live rollout. Collapsing *consecutive*
    identical turns is provider-agnostic and cannot merge two things a
    person genuinely said twice, because a reply always separates those.

    `developer` and `system` turns are the harness talking to the agent,
    not the conversation. They are the longest thing in a Codex rollout,
    and treating them as content pushes the actual exchange off screen.
    """
    turns, status = _read_session_turns(source, home, deadline=deadline,
                                        **({"full_content": True} if full_content else {}),
                                        **({"expected_fingerprint": expected_fingerprint}
                                           if expected_fingerprint is not None else {}))
    if status not in ("ok", "truncated", "time", "parse"):
        return ([], status)
    return (_canonical_visible_turns(turns), status)


def _turns_from_session(
        source: Path, home: Optional[Path] = None) -> list[VisibleTurn]:
    """Turns only, for callers that already treat absence as absence.

    `title` is one: a session it cannot read gets a date-shaped fallback,
    which is honest on its own terms. `inspect` needs the status and uses
    `_read_session_turns` directly.
    """
    return visible_turns(source, home)[0]


def _is_user_role(role: str) -> bool:
    return role.lower() in {"user", "human", "user_message"}


def _meaningful_request(text: str) -> Optional[str]:
    """The one line of a user turn worth showing, or None.

    Without this the title becomes an attachment notice, a slash command,
    a wrapped system block, or the first line of a pasted file -- all of
    which are the first user turn and none of which is what the person
    was trying to do.
    """
    stripped = text.strip()
    if not stripped or len(stripped) > TITLE_PASTE_CHARS:
        return None
    if stripped.startswith(TITLE_SKIP_PREFIXES):
        return None
    first = next((line.strip() for line in stripped.splitlines() if line.strip()), "")
    if len(first) < TITLE_MIN_CHARS or first.startswith(TITLE_SKIP_PREFIXES):
        return None
    return first


def _clip(text: str) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= TITLE_MAX_CHARS:
        return collapsed
    return collapsed[: TITLE_MAX_CHARS - 1].rstrip() + "\u2026"


def build_title(source: Path, home: Path, *, raw: bool = False,
                fallback_label: Optional[str] = None) -> dict:
    """Title, and where it came from.

    `titleSource` is not decoration. A first-request title and a
    date-shaped fallback look alike in a list and mean very different
    things, and only the caller showing them can decide whether to admit
    the difference.
    """
    desktop_payload, desktop_status = _read_claude_desktop_metadata(
        source, home)
    if desktop_status == "ok" and desktop_payload is not None:
        desktop_title = desktop_payload.get("title")
        if isinstance(desktop_title, str) and desktop_title.strip():
            title = desktop_title if raw else mask_text(desktop_title, home)
            return {"title": _clip(title), "titleSource": "provider-metadata"}

    turns = _turns_from_session(source, home)
    requests = [candidate for role, text in turns if _is_user_role(role)
                for candidate in [_meaningful_request(text)] if candidate]

    def is_boilerplate(candidate: str) -> bool:
        return candidate.strip().casefold().rstrip(".!~ ") in {
            phrase.rstrip(".!~ ") for phrase in TITLE_BOILERPLATE
        }

    title = None
    origin = "date"
    if requests:
        # Prefer the first request that says what the session was about.
        # A resumption marker is the first user turn of every continued
        # session, and taking it verbatim titles them all identically.
        subject = next((r for r in requests if not is_boilerplate(r)), None)
        title, origin = (subject, "first-request") if subject else (requests[0], "resumption")
    elif turns:
        # Nothing recognisable as a request, but the session had content:
        # the last thing said is a better anchor than the file's mtime.
        for role, text in reversed(turns):
            candidate = _meaningful_request(text)
            if candidate:
                title, origin = candidate, "recent-turn"
                break

    if title is None:
        try:
            stamp = time.strftime("%Y-%m-%d", time.localtime(source.stat().st_mtime))
        except OSError:
            stamp = "날짜 미상"
        title = f"{stamp} {fallback_label or '작업'}"

    if not raw:
        title = mask_text(title, home)
    return {"title": _clip(title), "titleSource": origin}


# --- Session inspection (display only, never gate input) --------------------
#
# The fourth deliberate content exception, and the one that makes the
# other three make sense to a person: `bind --deep` proves a session
# touched a workspace, `title` names it, `preserve` exports it -- and
# none of them lets the owner simply *look at* a conversation the
# machine already holds. Modore's judgment stays metadata-only;
# inspection is what the judgment plane is deliberately blind to,
# surfaced on explicit request. Nothing returned here is an input to
# any verdict -- structurally: no judgment path calls it.

INSPECT_TURN_CHARS = 400
INSPECT_DEFAULT_TURNS = 20


def _session_provider(source: Path, home: Path) -> str:
    """Which store a transcript lives in, from its path alone."""
    text = str(source)
    if _claude_desktop_metadata_for_path(source) is not None:
        return CLAUDE_DESKTOP_PROVIDER
    if "/.claude/" in text or text.startswith(str(home / ".claude")):
        return "claude"
    if "/.codex/" in text:
        return "codex"
    if "/.gemini/" in text:
        return "gemini"
    if "workspaceStorage" in text:
        return "editor"
    return "unknown"


def _session_workspace(
        provider: str, source: Path,
        home: Optional[Path] = None) -> Optional[str]:
    """The workspace the session itself recorded, when the store keeps one."""
    try:
        if provider == CLAUDE_DESKTOP_PROVIDER:
            payload, status = _read_claude_desktop_metadata(source, home)
            if status != "ok" or payload is None:
                return None
            for value in payload.get("userSelectedFolders", []):
                location = _safe_location(value)
                if location:
                    return location["basename"]
            location = _safe_location(payload.get("cwd"))
            return location["basename"] if location else None
        if provider == "claude":
            descriptor, before, status = _open_regular_nofollow(source)
            if descriptor is None or before is None:
                return None
            workspace = None
            try:
                with os.fdopen(os.dup(descriptor), "rb") as handle:
                    for _ in range(CLAUDE_SCAN_LINES):
                        line = _read_json_line(handle)
                        if line is None:
                            break
                        if isinstance(line.get("cwd"), str):
                            workspace = _canon_workspace(line["cwd"])
                            break
                after = os.fstat(descriptor)
            finally:
                os.close(descriptor)
            if _stat_signature(before) != _stat_signature(after):
                return None
            return workspace
        elif provider == "codex":
            descriptor, before, status = _open_regular_nofollow(source)
            if descriptor is None or before is None:
                return None
            try:
                with os.fdopen(os.dup(descriptor), "rb") as handle:
                    first = _read_json_line(handle)
                after = os.fstat(descriptor)
            finally:
                os.close(descriptor)
            if _stat_signature(before) != _stat_signature(after):
                return None
            payload = (first or {}).get("payload")
            if isinstance(payload, dict) and isinstance(payload.get("cwd"), str):
                return _canon_workspace(payload["cwd"])
    except OSError:
        return None
    # Gemini records only a path hash; there is no workspace string to read.
    return None


def build_inspect(source: Path, home: Path, *, raw: bool = False,
                  turn_limit: int = INSPECT_DEFAULT_TURNS,
                  start: Optional[int] = None, full_content: bool = False) -> dict:
    """One session's conversation, prepared for display.

    The rules that make this safe to expose are the point, not the
    plumbing: one caller-named session per invocation, never swept;
    masked by default; every turn capped, because a pasted stack trace is
    context the agent was handed, not something a preview should replay;
    and the recent window plus the opening request, because a person
    recognising a session needs how it started and where it ended, not
    the middle. Subagent transcripts are not opened -- expanding those is
    its own explicit act.
    """
    provider = _session_provider(source, home)
    turns, status = visible_turns(source, home, **({"full_content": True} if full_content else {}))
    return _inspect_payload(
        turns, status=status, provider=provider,
        session_id=_file_access_session_id(
            provider if provider in ("claude", "codex", "gemini",
                                     CLAUDE_DESKTOP_PROVIDER) else "claude",
            source, home),
        workspace=_session_workspace(provider, source, home),
        home=home, raw=raw, turn_limit=turn_limit, start=start)


def _inspect_payload(
        turns: list[VisibleTurn], *, status: str, provider: str,
        session_id: str, workspace: Optional[str], home: Path,
        raw: bool, turn_limit: int,
        start: Optional[int] = None,
        ) -> dict:
    """Render already-resolved turns through inspect's one output contract."""

    def clip(text: str) -> str:
        cleaned = " ".join(text.split())
        if not raw:
            cleaned = mask_text(cleaned, home)
        if len(cleaned) > INSPECT_TURN_CHARS:
            cleaned = cleaned[: INSPECT_TURN_CHARS - 1].rstrip() + "\u2026"
        return cleaned

    first_user = next((clip(text) for role, text in turns
                       if _is_user_role(role) and text.strip()), None)
    window_start = max(0, len(turns) - turn_limit) if start is None else max(0, start)
    window = turns[window_start:window_start + turn_limit] if turn_limit > 0 else []
    return {
        # `ok` / `missing` / `unreadable` / `unrecognized`. A caller that
        # shows "no conversation" for anything but `ok` is telling
        # someone about to delete this that there was nothing to lose.
        "status": status,
        "provider": provider,
        "sessionId": session_id,
        "workspace": workspace,
        "messageCount": len(turns),
        "userTurnCount": sum(1 for role, _ in turns if _is_user_role(role)),
        "firstUserTurn": first_user,
        # `index` is the turn's ordinal in the window, because a display
        # needs stable identity and the obvious substitute -- role plus
        # text -- collides on exactly the case the dedupe rule
        # deliberately preserves: the same person saying the same thing
        # twice with a reply in between.
        "windowStart": window_start,
        "turns": [{"index": position, "sourceIndex": window_start + position,
                   "role": turn.role, "text": clip(turn.text),
                   "at": turn.at, "eventId": turn.event_id}
                  for position, turn in enumerate(window) if turn.text.strip()],
        "omittedTurns": max(0, len(turns) - len(window)),
        "masked": not raw,
    }


def build_inspect_many(
        sources: list[Path], home: Path, *, raw: bool = False,
        turn_limit: int = INSPECT_DEFAULT_TURNS,
        ) -> dict:
    """One logical Codex conversation assembled from named rollout files."""
    if not sources or len(sources) > 64:
        raise ValueError("inspect-many requires between 1 and 64 sources")
    if len(sources) == 1:
        return build_inspect(
            sources[0], home, raw=raw, turn_limit=turn_limit)

    expected_provider: Optional[str] = None
    expected_session_id: Optional[str] = None
    combined: list[VisibleTurn] = []
    seen_events: set[tuple[str, str]] = set()
    # Session index supplies newest first. Read oldest first so the resulting
    # conversation keeps its original chronology.
    for source in reversed(sources):
        provider = _session_provider(source, home)
        session_id = _file_access_session_id(
            provider if provider in ("claude", "codex", "gemini",
                                     CLAUDE_DESKTOP_PROVIDER) else "claude",
            source, home)
        if expected_provider is None:
            expected_provider = provider
            expected_session_id = session_id
        if provider != expected_provider or session_id != expected_session_id:
            raise ValueError("inspect-many sources do not belong to one session")
        turns, status = visible_turns(source, home)
        if status != "ok":
            return _inspect_payload(
                [], status=status, provider=provider,
                session_id=session_id,
                workspace=_session_workspace(provider, sources[0], home),
                home=home, raw=raw, turn_limit=turn_limit)
        for turn in turns:
            if turn.event_id:
                identity = (turn.role.casefold(), turn.event_id)
                if identity in seen_events:
                    continue
                seen_events.add(identity)
            combined.append(turn)

    combined = _canonical_visible_turns(combined)
    return _inspect_payload(
        combined, status="ok", provider=expected_provider or "codex",
        session_id=expected_session_id or "",
        workspace=_session_workspace(expected_provider or "codex", sources[0], home),
        home=home, raw=raw, turn_limit=turn_limit)


def render_preserve(source: Path, home: Path, *, raw: bool) -> str:
    requested_source = source
    desktop_descriptor, desktop_source, desktop_status = (
        _open_claude_desktop_primary(source, home))
    if desktop_status != "not-desktop":
        if (desktop_status != "ok" or desktop_source is None
                or desktop_descriptor is None):
            raise ValueError(f"cannot resolve Desktop conversation: {desktop_status}")
        source = desktop_source
    lines = ["# Preserved session export", "",
             f"Source: `{requested_source if raw else str(requested_source).replace(str(home), '~')}`",
             f"Masking: {'DISABLED (--raw)' if raw else 'default-on (email/JWT/API-key/private-key/home-path)'}",
             ""]
    turns = 0

    def consume(handle) -> None:
        nonlocal turns
        for raw_line in handle:
            if not raw_line.strip():
                continue
            try:
                parsed = json.loads(raw_line)
            except JSON_PARSE_ERRORS:
                continue
            if not isinstance(parsed, dict):
                continue
            turn = _extract_turn(parsed)
            if turn is None:
                continue
            role, text = turn
            if not raw:
                text = mask_text(text, home)
            lines.extend((f"## {role}", "", text, ""))
            turns += 1

    if desktop_descriptor is not None:
        try:
            before = os.fstat(desktop_descriptor)
            if before.st_size > MAX_PRESERVE_BYTES:
                raise ValueError(
                    f"refusing to export {source}: exceeds {MAX_PRESERVE_BYTES} bytes "
                    "(single-session exports are meant to be reviewed, not bulk-dumped)")
            with os.fdopen(os.dup(desktop_descriptor), "r", encoding="utf-8",
                           errors="replace") as handle:
                consume(handle)
            if _stat_signature(before) != _stat_signature(
                    os.fstat(desktop_descriptor)):
                raise ValueError("Desktop conversation changed during export")
        finally:
            os.close(desktop_descriptor)
    else:
        if not source.is_file():
            raise FileNotFoundError(f"no such session file: {source}")
        if source.stat().st_size > MAX_PRESERVE_BYTES:
            raise ValueError(f"refusing to export {source}: exceeds {MAX_PRESERVE_BYTES} bytes "
                             "(single-session exports are meant to be reviewed, not bulk-dumped)")
        with source.open("r", encoding="utf-8", errors="replace") as handle:
            consume(handle)
    if turns == 0:
        lines.append("_(no recognizable turns — file kept in its original session-store format)_")
    return "\n".join(lines)


# Original session backups are deliberately separate from the lossy Markdown
# export. Keep them in this sealed script so the app's pinned invocation does
# not load an unverified helper from a mutable Python search path.
BACKUP_MAX_BYTES = 2 * 1024 * 1024 * 1024
BACKUP_MAX_FILES = 10000
BACKUP_MAX_DEPTH = 128
RESTORE_MAX_DIRECTORIES = 192
RESTORE_JOURNAL_NAME = "journal.jsonl"
RESTORE_RECOVERY_MAX_PARENT_ENTRIES = 4096
RESTORE_RECOVERY_MAX_LEDGERS = 32
RESTORE_RECOVERY_MAX_JOURNAL_BYTES = 16 * 1024 * 1024
RESTORE_LEGACY_LEDGER_PATTERN = re.compile(
    r"^\.modore-restore-ledger-(?P<pid>[0-9]+)-[0-9a-f]{16}$")
RESTORE_TARGET_LEDGER_PATTERN = re.compile(
    r"^\.modore-restore-ledger-v3-[0-9a-f]{64}$")
RESTORE_LEDGER_PATTERN = re.compile(
    r"^(?:\.modore-restore-ledger-[0-9]+-[0-9a-f]{16}"
    r"|\.modore-restore-ledger-v3-[0-9a-f]{64})$")
BACKUP_MANIFEST_MAX_BYTES = 4 * 1024 * 1024
BACKUP_CHUNK_BYTES = 1024 * 1024
# APFS/HFS+ expose NAME_MAX=255 UTF-16 code units (not UTF-8 bytes). Every
# payload path is restored one component at a time, so reject a forged ZIP
# name the shipped filesystem cannot create before calling it "verified".
RESTORE_NAME_MAX_UNITS = 255
# macOS reports PATH_MAX=1024 and symlink(2) reserves one byte for NUL: a
# 1,024-byte target is already ENAMETOOLONG. Verification must never approve a
# payload restore cannot create on the shipped platform.
BACKUP_SYMLINK_MAX_BYTES = 1023
BACKUP_EXCLUSIONS = [
    "workspace-code", "project-memory", "settings-and-credentials",
    "other-sessions", "external-referenced-files",
]
BACKUP_DESKTOP_EXCLUSIONS = [
    "other-conversation-units", "external-referenced-files",
]


def _backup_relative(value: str) -> PurePosixPath:
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise ValueError("invalid archive path")
    path = PurePosixPath(value)
    if path.is_absolute() or any(p in ("", ".", "..") for p in value.split("/")):
        raise ValueError("unsafe archive path")
    if len(path.parts) > BACKUP_MAX_DEPTH:
        raise ValueError("archive path is too deep")
    try:
        if any(_filesystem_name_units(component) > RESTORE_NAME_MAX_UNITS
               for component in path.parts):
            raise ValueError("archive path component is too long")
    except UnicodeEncodeError as exc:
        raise ValueError("archive path is not a filesystem name") from exc
    return path


def _backup_scope(source_relative: str) -> tuple[str, list[PurePosixPath]]:
    source = _backup_relative(source_relative)
    parts = source.parts
    if (len(parts) == 4 and parts[:2] == (".claude", "projects")
            and source.suffix == ".jsonl"):
        session = source.stem
        if not session or session in (".", ".."):
            raise ValueError("invalid session name")
        return "Claude", [
            source.parent / session / "subagents",
            source.parent / session / "tool-results",
            *[PurePosixPath(".claude") / kind / session
              for kind in ("file-history", "image-cache", "uploads")],
        ]
    if (len(parts) >= 3 and parts[0] == ".codex"
            and parts[1] in ("sessions", "archived_sessions")
            and source.suffix == ".jsonl"):
        return "Codex", []
    desktop_prefix = CLAUDE_DESKTOP_LOCAL_SESSIONS
    if (len(parts) >= len(desktop_prefix) + 3
            and parts[:len(desktop_prefix)] == desktop_prefix
            and source.suffix == ".json"
            and re.fullmatch(r"local_[A-Za-z0-9_-]+", source.stem)):
        # The metadata JSON plus its same-named directory is the complete
        # owned unit.  userSelectedFolders may point anywhere on disk, but no
        # path from metadata is ever turned into a backup root.
        return CLAUDE_DESKTOP_TOOL, [source.with_suffix("")]
    raise ValueError(
        "only Claude projects, Claude Desktop conversation units, and Codex session stores are supported")


def _backup_scope_name(source_relative: str) -> str:
    provider, _ = _backup_scope(source_relative)
    if provider == CLAUDE_DESKTOP_TOOL:
        return "claude-desktop-conversation-unit"
    if provider == "Claude":
        return "claude-code-session"
    return "codex-session"


def _stat_identity(value: os.stat_result) -> tuple[int, int]:
    return (value.st_dev, value.st_ino)


def _stat_signature(value: os.stat_result) -> tuple[int, int, int, int, int, int, int]:
    return (
        value.st_dev, value.st_ino, stat.S_IFMT(value.st_mode), value.st_size,
        value.st_mtime_ns, value.st_ctime_ns, value.st_nlink,
    )


def _content_signature(value: os.stat_result) -> tuple[int, int, int]:
    return (value.st_size, value.st_mtime_ns, value.st_ctime_ns)


def _validated_leaf_name(value: str) -> str:
    if (not isinstance(value, str) or not value or value in (".", "..")
            or "/" in value or "\x00" in value):
        raise ValueError("invalid filesystem name")
    return value


def _restore_target_ledger_name(root_name: str) -> str:
    """Return the one recovery ledger name reserved for a destination leaf.

    A random ledger can only be rediscovered by scanning its whole parent.
    That cannot make bounded progress across independent CLI invocations.
    Keeping the destination mapping in the name makes current-target recovery
    one exact no-follow lookup; the journal still validates the unhashed leaf.
    """
    validated = _validated_leaf_name(root_name)
    # APFS commonly compares names case-insensitively after Unicode
    # decomposition. Hash that equivalence class so a crash under `Foo` is
    # found by a retry spelling `foo` or by composed/decomposed Unicode. On a
    # case-sensitive volume this intentionally serializes otherwise-distinct
    # names; the collision is safe because the journal validates its exact
    # unhashed root name before any recovery.
    canonical = unicodedata.normalize(
        "NFD", unicodedata.normalize("NFD", validated).casefold())
    digest = hashlib.sha256(os.fsencode(canonical)).hexdigest()
    return f".modore-restore-ledger-v3-{digest}"


def _relative_components(value: str | PurePosixPath) -> tuple[str, ...]:
    relative = _backup_relative(str(value))
    for component in relative.parts:
        _validated_leaf_name(component)
    return relative.parts


def _open_directory_component(
        parent_descriptor: int, name: str, *,
        expected: Optional[tuple[int, int]] = None
        ) -> tuple[int, tuple[int, int]]:
    """Open one directory component without a pathname check/use gap."""
    _validated_leaf_name(name)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        descriptor = os.open(name, flags, dir_fd=parent_descriptor)
    except OSError as exc:
        try:
            named = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
        except OSError:
            named = None
        if exc.errno == errno.ELOOP or (
                named is not None and stat.S_ISLNK(named.st_mode)):
            raise ValueError("symlinks are not supported in session backups") from exc
        raise
    try:
        info = os.fstat(descriptor)
    except BaseException:
        os.close(descriptor)
        raise
    # Directory mtimes/ctimes change when unrelated names are created in the
    # same directory (for example, publishing a backup beside a synthetic
    # HOME in an integration test).  The security boundary is the opened
    # component's inode, device, and no-follow traversal; entry identities are
    # inventoried separately and the entire scoped tree is walked again before
    # publication.
    signature = _stat_identity(info)
    if (not stat.S_ISDIR(info.st_mode)
            or (expected is not None and signature != expected)):
        os.close(descriptor)
        raise ValueError("session path changed during backup")
    return descriptor, signature


@dataclass(frozen=True)
class _BackupEntry:
    relative: str
    kind: str
    signature: tuple[int, int, int, int, int, int, int]

    @property
    def size(self) -> int:
        return self.signature[3]


@dataclass
class _BackupInventory:
    entries: dict[str, _BackupEntry]
    directories: dict[str, tuple[int, int]]
    device: int

    def snapshot(self) -> tuple:
        return (
            tuple(sorted((key, entry.kind, entry.signature)
                         for key, entry in self.entries.items())),
            tuple(sorted(self.directories.items())),
        )


def _backup_open_parent(
        home_descriptor: int, relative: str | PurePosixPath,
        directories: dict[str, tuple[int, int]], *,
        record: bool) -> tuple[int, str]:
    parts = _relative_components(relative)
    descriptor = os.dup(home_descriptor)
    prefix: list[str] = []
    try:
        home_identity = _stat_identity(os.fstat(descriptor))
        if record:
            directories.setdefault("", home_identity)
        elif directories.get("") != home_identity:
            raise ValueError("session home changed during backup")
        for component in parts[:-1]:
            prefix.append(component)
            key = "/".join(prefix)
            expected = None if record else directories.get(key)
            if not record and expected is None:
                raise ValueError("session directory was not inventoried")
            next_descriptor, identity = _open_directory_component(
                descriptor, component, expected=expected)
            os.close(descriptor)
            descriptor = next_descriptor
            if record:
                previous = directories.setdefault(key, identity)
                if previous != identity:
                    raise ValueError("session path changed during inventory")
        return descriptor, parts[-1]
    except BaseException:
        os.close(descriptor)
        raise


def _backup_open_directory(
        home_descriptor: int, relative: PurePosixPath,
        directories: dict[str, tuple[int, int]], *,
        record: bool,
        missing_ok: bool = False) -> Optional[int]:
    parent_descriptor, name = _backup_open_parent(
        home_descriptor, relative, directories, record=record)
    try:
        key = str(relative)
        expected = None if record else directories.get(key)
        if not record and expected is None:
            raise ValueError("session directory was not inventoried")
        try:
            descriptor, identity = _open_directory_component(
                parent_descriptor, name, expected=expected)
        except FileNotFoundError:
            if missing_ok:
                return None
            raise
        if record:
            previous = directories.setdefault(key, identity)
            if previous != identity:
                os.close(descriptor)
                raise ValueError("session path changed during inventory")
        return descriptor
    finally:
        os.close(parent_descriptor)


def _backup_inventory(home_descriptor: int, source_relative: str) -> _BackupInventory:
    """Inventory one session below an already-open canonical home directory.

    Every later read reopens components beneath this descriptor and requires
    the exact directory/file identities recorded here. A parent renamed and
    replaced by a symlink can therefore never redirect the copy outside home.
    """
    provider, roots = _backup_scope(source_relative)
    allow_owned_links = provider == CLAUDE_DESKTOP_TOOL
    entries: dict[str, _BackupEntry] = {}
    directories: dict[str, tuple[int, int]] = {
        "": _stat_identity(os.fstat(home_descriptor)),
    }
    source_device: Optional[int] = None

    def require_device(info: os.stat_result) -> None:
        if source_device is not None and info.st_dev != source_device:
            raise ValueError("session scope crosses a filesystem boundary")

    def add(relative: PurePosixPath, *, allow_link: bool = False) -> None:
        nonlocal source_device
        parent_descriptor, name = _backup_open_parent(
            home_descriptor, relative, directories, record=True)
        try:
            info = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
        finally:
            os.close(parent_descriptor)
        kind = "symlink" if stat.S_ISLNK(info.st_mode) else "file"
        if kind == "symlink" and not allow_link:
            raise ValueError("symlinks are not supported in session backups")
        if kind == "file" and not stat.S_ISREG(info.st_mode):
            raise ValueError("session backups require regular files")
        if kind == "file" and info.st_nlink != 1:
            raise ValueError("hard-linked files are not supported in session backups")
        if source_device is None:
            source_device = info.st_dev
            if any(identity[0] != source_device for identity in directories.values()):
                raise ValueError("session scope crosses a filesystem boundary")
        require_device(info)
        key = str(relative)
        entries[key] = _BackupEntry(key, kind, _stat_signature(info))
        if len(entries) > BACKUP_MAX_FILES:
            raise ValueError("session backup has too many files")

    def walk(relative: PurePosixPath) -> None:
        try:
            descriptor = _backup_open_directory(
                home_descriptor, relative, directories, record=True, missing_ok=True)
        except FileNotFoundError:
            return
        if descriptor is None:
            return
        try:
            require_device(os.fstat(descriptor))
            if len(directories) > BACKUP_MAX_FILES:
                raise ValueError("session backup has too many directories")
            try:
                entries_context = os.scandir(descriptor)
            except OSError as exc:
                raise ValueError("session sidecar directory is unreadable") from exc
            with entries_context as directory_entries:
                for directory_entry in directory_entries:
                    name = directory_entry.name
                    _validated_leaf_name(name)
                    child = relative / name
                    try:
                        info = os.stat(
                            name, dir_fd=descriptor,
                            follow_symlinks=False)
                    except FileNotFoundError as exc:
                        raise ValueError(
                            "session files changed during inventory") from exc
                    require_device(info)
                    if stat.S_ISDIR(info.st_mode):
                        child_descriptor, identity = _open_directory_component(
                            descriptor, name, expected=_stat_identity(info))
                        try:
                            key = str(child)
                            previous = directories.setdefault(key, identity)
                            if previous != identity:
                                raise ValueError(
                                    "session path changed during inventory")
                        finally:
                            os.close(child_descriptor)
                        walk(child)
                    elif stat.S_ISLNK(info.st_mode):
                        add(child, allow_link=allow_owned_links)
                    elif stat.S_ISREG(info.st_mode):
                        add(child)
                    else:
                        raise ValueError(
                            "session backups require regular files")
        finally:
            os.close(descriptor)

    add(PurePosixPath(source_relative))
    for relative in roots:
        walk(relative)

    if source_device is None:
        raise ValueError("session source is missing")
    if any(identity[0] != source_device for identity in directories.values()):
        raise ValueError("session scope crosses a filesystem boundary")
    inventory = _BackupInventory(
        dict(sorted(entries.items())), directories, source_device)
    if sum(entry.size for entry in inventory.entries.values()) > BACKUP_MAX_BYTES:
        raise ValueError("session backup exceeds the size limit")
    restore_directories: set[PurePosixPath] = set()
    for name in inventory.entries:
        parent = PurePosixPath(name).parent
        while str(parent) != ".":
            restore_directories.add(parent)
            parent = parent.parent
        if len(restore_directories) > RESTORE_MAX_DIRECTORIES:
            # Restore has a deliberately bounded descriptor/cleanup ledger.
            # Reject before reading payload bytes or allocating a temporary
            # ZIP, rather than doing gigabytes of work for an archive the
            # verifier is guaranteed to reject.
            raise ValueError("backup has too many restore directories")

    if provider == CLAUDE_DESKTOP_TOOL:
        metadata_entry = inventory.entries[source_relative]
        metadata = _backup_read_bytes(
            home_descriptor, inventory, metadata_entry,
            limit=CLAUDE_DESKTOP_METADATA_MAX_BYTES)
        payload = _parse_claude_desktop_metadata(metadata, PurePosixPath(source_relative).stem)
        if payload is None:
            raise ValueError("invalid Claude Desktop conversation metadata")
        cli_session_id = payload["cliSessionId"]
        if re.fullmatch(r"[A-Za-z0-9_-]+", cli_session_id) is None:
            raise ValueError("invalid Claude Desktop primary transcript identity")
        unit = PurePosixPath(source_relative).with_suffix("")
        primary = [
            entry for entry in inventory.entries.values()
            if PurePosixPath(entry.relative).name == f"{cli_session_id}.jsonl"
            and unit in PurePosixPath(entry.relative).parents
            and entry.kind == "file"
        ]
        if len(primary) != 1:
            raise ValueError("Claude Desktop conversation has no unique primary transcript")
    return inventory


def _backup_stream(source, target=None, *, limit: int = BACKUP_MAX_BYTES) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    while True:
        chunk = source.read(BACKUP_CHUNK_BYTES)
        if not chunk:
            break
        size += len(chunk)
        if size > limit:
            raise ValueError("session backup exceeds the size limit")
        digest.update(chunk)
        if target is not None:
            target.write(chunk)
    return size, digest.hexdigest()


def _backup_read_file(
        home_descriptor: int, inventory: _BackupInventory,
        entry: _BackupEntry, target=None, *,
        limit: int = BACKUP_MAX_BYTES) -> tuple[int, str]:
    parent_descriptor, name = _backup_open_parent(
        home_descriptor, entry.relative, inventory.directories, record=False)
    try:
        try:
            descriptor = os.open(
                name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=parent_descriptor,
            )
        except OSError as exc:
            raise ValueError(
                "session changed during backup; retry after it stops writing") from exc
        try:
            before = os.fstat(descriptor)
            if (not stat.S_ISREG(before.st_mode)
                    or before.st_dev != inventory.device
                    or before.st_nlink != 1
                    or _stat_signature(before) != entry.signature):
                raise ValueError("session changed during backup; retry after it stops writing")
            with os.fdopen(os.dup(descriptor), "rb") as source:
                result = _backup_stream(source, target, limit=limit)
            after = os.fstat(descriptor)
            named = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
            if (_stat_signature(before) != _stat_signature(after)
                    or _stat_signature(after) != _stat_signature(named)):
                raise ValueError("session changed during backup; retry after it stops writing")
            return result
        finally:
            os.close(descriptor)
    finally:
        os.close(parent_descriptor)


def _backup_read_bytes(
        home_descriptor: int, inventory: _BackupInventory,
        entry: _BackupEntry, *, limit: int) -> bytes:
    target = io.BytesIO()
    size, _ = _backup_read_file(
        home_descriptor, inventory, entry, target, limit=limit)
    if size > limit:
        raise ValueError("session backup exceeds the size limit")
    return target.getvalue()


def _backup_read_symlink(
        home_descriptor: int, inventory: _BackupInventory,
        entry: _BackupEntry, target=None) -> tuple[int, str]:
    """Copy a Desktop-owned link as link text, never its referent.

    Desktop sandboxes commonly leave ``.claude/debug/latest`` pointing at a
    now-vanished VM path.  Rejecting it made an otherwise valid conversation
    impossible to preserve; following it could escape the conversation unit.
    The ZIP payload therefore stores only ``readlink(2)`` bytes and restore
    recreates the link after every regular file has been written.
    """
    parent_descriptor, name = _backup_open_parent(
        home_descriptor, entry.relative, inventory.directories, record=False)
    try:
        before = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
        if (not stat.S_ISLNK(before.st_mode)
                or _stat_signature(before) != entry.signature):
            raise ValueError("session changed during backup; retry after it stops writing")
        value = os.fsencode(os.readlink(name, dir_fd=parent_descriptor))
        if len(value) > BACKUP_SYMLINK_MAX_BYTES:
            raise ValueError("session backup symlink target is too large")
        after = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
        current = os.fsencode(os.readlink(name, dir_fd=parent_descriptor))
        if _stat_signature(before) != _stat_signature(after) or current != value:
            raise ValueError("session changed during backup; retry after it stops writing")
        digest = hashlib.sha256(value).hexdigest()
        if target is not None:
            target.write(value)
        return len(value), digest
    finally:
        os.close(parent_descriptor)


def _backup_manifest(archive: zipfile.ZipFile) -> dict:
    infos = archive.infolist()
    if not infos or len(infos) > BACKUP_MAX_FILES + 1:
        raise ValueError("invalid archive file count")
    names = [info.filename for info in infos]
    if len(names) != len(set(names)) or "manifest.json" not in names:
        raise ValueError("duplicate entries or missing backup manifest")
    for info in infos:
        _backup_relative(info.filename)
        mode = info.external_attr >> 16
        if (info.is_dir() or (stat.S_IFMT(mode) not in (0, stat.S_IFREG))
                or info.flag_bits & 1
                or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
            raise ValueError("unsupported archive entry")
    manifest_info = archive.getinfo("manifest.json")
    if manifest_info.file_size > BACKUP_MANIFEST_MAX_BYTES:
        raise ValueError("backup manifest exceeds the size limit")
    try:
        manifest = json.loads(archive.read(manifest_info))
    except JSON_PARSE_ERRORS as exc:
        raise ValueError("invalid backup manifest") from exc
    if not isinstance(manifest, dict) or manifest.get("schemaVersion") != 1:
        raise ValueError("unsupported backup manifest")
    source = manifest.get("sourceRelative")
    provider, roots = _backup_scope(source)
    if manifest.get("provider") != provider:
        raise ValueError("backup provider does not match its source")
    expected_scope = _backup_scope_name(source)
    if manifest.get("scope", expected_scope) != expected_scope:
        raise ValueError("backup scope does not match its source")
    entries = manifest.get("files")
    if not isinstance(entries, list) or not entries or len(entries) > BACKUP_MAX_FILES:
        raise ValueError("invalid backup manifest files")
    expected = {"manifest.json"}
    entries_by_path = {}
    payload_paths: set[str] = set()
    payload_ancestors: set[str] = set()
    restore_directories: set[PurePosixPath] = set()
    total = 0
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("invalid backup file entry")
        relative = _backup_relative(entry.get("path"))
        if str(relative) != source and not any(root in relative.parents for root in roots):
            raise ValueError("backup entry is outside this session's scope")
        name = "payload/" + str(relative)
        if name in expected:
            raise ValueError("duplicate backup file path")
        relative_text = str(relative)
        parents = {
            str(parent) for parent in relative.parents
            if str(parent) != "."
        }
        # ZIP has no filesystem type constraints between payload entries. A
        # symlink/file can therefore be declared at `a` while another payload
        # lives at `a/b`; verification used to approve that impossible tree
        # and restore then failed after partial work. Every payload entry is a
        # leaf, so neither an earlier nor a later path may be its ancestor.
        if (relative_text in payload_ancestors
                or any(parent in payload_paths for parent in parents)):
            raise ValueError("backup payload paths have an ancestor conflict")
        expected.add(name)
        entries_by_path[relative_text] = entry
        payload_paths.add(relative_text)
        payload_ancestors.update(parents)
        parent = relative.parent
        while str(parent) != ".":
            restore_directories.add(parent)
            parent = parent.parent
        if len(restore_directories) > RESTORE_MAX_DIRECTORIES:
            raise ValueError("backup has too many restore directories")
        size, digest = entry.get("size"), entry.get("sha256")
        kind = entry.get("kind", "file")
        expected_category = _backup_category(
            provider, source, str(relative))
        if (type(size) is not int or size < 0 or not isinstance(digest, str)
                or re.fullmatch(r"[0-9a-f]{64}", digest) is None
                or kind not in ("file", "symlink")
                or entry.get("category") != expected_category
                or (kind == "symlink" and size > BACKUP_SYMLINK_MAX_BYTES)):
            raise ValueError("invalid backup file metadata")
        if kind == "symlink" and not (
                provider == CLAUDE_DESKTOP_TOOL
                and str(relative) != source
                and any(root in relative.parents for root in roots)):
            raise ValueError("backup symlinks are limited to Claude Desktop sidecars")
        total += size
        if total > BACKUP_MAX_BYTES:
            raise ValueError("session backup exceeds the size limit")
        if name not in names or archive.getinfo(name).file_size != size:
            raise ValueError("backup file is missing or has the wrong size")
    if expected != set(names) or "payload/" + source not in expected:
        raise ValueError("backup has unexpected files or no primary transcript")
    if provider == CLAUDE_DESKTOP_TOOL:
        metadata_info = archive.getinfo("payload/" + source)
        metadata_entry = entries_by_path.get(source)
        if (metadata_entry is None or metadata_entry.get("kind", "file") != "file"
                or metadata_info.file_size > CLAUDE_DESKTOP_METADATA_MAX_BYTES):
            raise ValueError("invalid Claude Desktop conversation metadata")
        payload = _parse_claude_desktop_metadata(
            archive.read(metadata_info), PurePosixPath(source).stem)
        if payload is None:
            raise ValueError("invalid Claude Desktop conversation metadata")
        cli_session_id = payload["cliSessionId"]
        if re.fullmatch(r"[A-Za-z0-9_-]+", cli_session_id) is None:
            raise ValueError("invalid Claude Desktop primary transcript identity")
        unit = PurePosixPath(source).with_suffix("")
        primary = [
            path for path, entry in entries_by_path.items()
            if PurePosixPath(path).name == f"{cli_session_id}.jsonl"
            and unit in PurePosixPath(path).parents
            and entry.get("kind", "file") == "file"
        ]
        if len(primary) != 1:
            raise ValueError("Claude Desktop backup has no unique primary transcript")
    return manifest


def _backup_verify_open(archive: zipfile.ZipFile) -> dict:
    manifest = _backup_manifest(archive)
    for entry in manifest["files"]:
        with archive.open("payload/" + entry["path"]) as source:
            if entry.get("kind", "file") == "symlink":
                value = source.read(BACKUP_SYMLINK_MAX_BYTES + 1)
                size = len(value)
                digest = hashlib.sha256(value).hexdigest()
                if not value or b"\x00" in value:
                    raise ValueError("backup symlink target is invalid")
            else:
                size, digest = _backup_stream(source, limit=entry["size"])
        if (size, digest) != (entry["size"], entry["sha256"]):
            raise ValueError("backup checksum mismatch")
    return manifest


def _backup_result(archive: Path, manifest: dict, restored: Path | None = None) -> dict:
    # A Desktop conversation unit is archived recursively without filtering
    # names. It can contain copied code, settings, tokens, or credentials, so
    # claiming those categories were excluded would be a false safety receipt.
    exclusions = (BACKUP_DESKTOP_EXCLUSIONS
                  if manifest["provider"] == CLAUDE_DESKTOP_TOOL
                  else BACKUP_EXCLUSIONS)
    return {
        "schemaVersion": 1, "status": "restored" if restored else "verified",
        "archive": str(archive), "provider": manifest["provider"],
        "scope": manifest.get("scope") or _backup_scope_name(manifest["sourceRelative"]),
        "sourceRelative": manifest["sourceRelative"],
        "fileCount": len(manifest["files"]),
        "totalBytes": sum(e["size"] for e in manifest["files"]),
        "categories": sorted(set(e["category"] for e in manifest["files"]
                                 if isinstance(e.get("category"), str))),
        "excluded": list(exclusions),
        "masked": False, "encrypted": False,
        "restoredRoot": str(restored) if restored else None,
        "restoredSource": str(restored / manifest["sourceRelative"]) if restored else None,
    }


def verify_session_backup(archive: Path) -> dict:
    archive = archive.expanduser().absolute()
    with _open_backup_bundle(archive) as bundle:
        return _backup_result(archive, _backup_verify_open(bundle))


@contextlib.contextmanager
def _open_backup_bundle(archive: Path):
    """Open one selected archive inode without blocking on special files."""
    descriptor = os.open(
        archive,
        os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC,
    )
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError("backup archive is not a regular file")
        visible_before = os.lstat(archive)
        referent_before = os.stat(archive)
        if _stat_identity(referent_before) != _stat_identity(opened):
            raise ValueError("backup archive path changed before verification")
        before = _content_signature(opened)
        with os.fdopen(os.dup(descriptor), "rb") as handle:
            with zipfile.ZipFile(handle) as bundle:
                yield bundle
        after = os.fstat(descriptor)
        try:
            visible_after = os.lstat(archive)
            referent_after = os.stat(archive)
        except OSError as exc:
            raise ValueError(
                "backup archive path changed during verification") from exc
        if (_content_signature(after) != before
                or _stat_signature(visible_after)
                != _stat_signature(visible_before)
                or _stat_identity(referent_after) != _stat_identity(after)):
            raise ValueError("backup archive changed during verification")
    finally:
        os.close(descriptor)


def _install_sigterm_cleanup(cleanup: Callable[[], None]) -> Any:
    """Run operation-owned cleanup before LocalProcessRunner's hard kill.

    The app terminates a timed-out process group with SIGTERM, then SIGKILL one
    second later. Python's default SIGTERM action skips ``finally`` blocks, so
    a backup could otherwise leave a multi-gigabyte partial ZIP and a restore
    could leave its partial output tree. The handler exits through SystemExit,
    which also lets ordinary context managers finish closing their handles.
    """
    previous = signal.getsignal(signal.SIGTERM)

    def handle(signum, _frame) -> None:
        try:
            cleanup()
        finally:
            raise SystemExit(128 + signum)

    try:
        signal.signal(signal.SIGTERM, handle)
    except ValueError:
        # Signal handlers may only be installed on Python's main thread. The
        # shipped CLI always runs there; keeping library calls functional on a
        # worker thread does not weaken the app-owned execution path.
        return None
    return previous


def _restore_sigterm_handler(previous: Any) -> None:
    if previous is not None:
        signal.signal(signal.SIGTERM, previous)


@contextlib.contextmanager
def _blocked_sigterm():
    """Make one filesystem mutation and its ownership record indivisible."""
    if not hasattr(signal, "pthread_sigmask"):
        yield
        return
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def _directory_path_identity(path: Path, expected: tuple[int, int]) -> bool:
    """Validate a visible directory path without ever following a link."""
    try:
        descriptor = _open_directory_nofollow(path)
    except OSError:
        return False
    try:
        info = os.fstat(descriptor)
        return stat.S_ISDIR(info.st_mode) and _stat_identity(info) == expected
    finally:
        os.close(descriptor)


def _unlink_same_file_at(
        parent_descriptor: int, name: str, identity: tuple[int, int]) -> None:
    """Best-effort cleanup inside an already-open parent directory."""
    try:
        current = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
        if _stat_identity(current) == identity and stat.S_ISREG(current.st_mode):
            os.unlink(name, dir_fd=parent_descriptor)
    except OSError:
        pass


def _rollback_new_entry_at(
        parent_descriptor: int, name: str, identity: tuple[int, int], *,
        directory: bool) -> None:
    """Undo a created name only while it still names the known inode."""
    try:
        current = os.stat(
            name, dir_fd=parent_descriptor, follow_symlinks=False)
        expected_kind = (stat.S_ISDIR(current.st_mode) if directory
                         else not stat.S_ISDIR(current.st_mode))
        if _stat_identity(current) != identity or not expected_kind:
            return
        if directory:
            os.rmdir(name, dir_fd=parent_descriptor)
        else:
            os.unlink(name, dir_fd=parent_descriptor)
    except OSError:
        pass


def _rename_directory_exclusive(
        source_descriptor: int, source_name: str,
        destination_descriptor: int, destination_name: str) -> None:
    """Publish a private directory without replacing an existing name."""
    source = os.fsencode(_validated_leaf_name(source_name))
    destination = os.fsencode(_validated_leaf_name(destination_name))
    libc = ctypes.CDLL(None, use_errno=True)
    function = None
    flag = 0
    if sys.platform == "darwin" and hasattr(libc, "renameatx_np"):
        function = libc.renameatx_np
        flag = 0x00000004  # RENAME_EXCL
    elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        function = libc.renameat2
        flag = 0x1  # RENAME_NOREPLACE
    if function is None:
        raise ValueError(
            "restore platform lacks exclusive directory publication")
    function.argtypes = [
        ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p,
        ctypes.c_uint,
    ]
    function.restype = ctypes.c_int
    if function(
            source_descriptor, source,
            destination_descriptor, destination, flag) == 0:
        return
    error = ctypes.get_errno()
    if error in (errno.EEXIST, errno.ENOTEMPTY):
        raise ValueError(
            "restore requires a NEW directory; existing data is never overwritten")
    raise OSError(error, os.strerror(error))


def _remove_same_file(path: Path, identity: tuple[int, int]) -> None:
    """Compatibility wrapper for descriptor-anchored temporary cleanup."""
    try:
        parent_descriptor = _open_directory_nofollow(path.parent)
    except OSError:
        return
    try:
        _unlink_same_file_at(parent_descriptor, path.name, identity)
    finally:
        os.close(parent_descriptor)


def _backup_verify_descriptor(descriptor: int) -> dict:
    """Verify the exact opened ZIP inode, independent of its visible name."""
    with os.fdopen(os.dup(descriptor), "rb") as handle:
        handle.seek(0)
        with zipfile.ZipFile(handle) as bundle:
            return _backup_verify_open(bundle)


def _backup_category(provider: str, source_relative: str, name: str) -> str:
    path = PurePosixPath(name)
    path_parts = path.parts
    if provider == CLAUDE_DESKTOP_TOOL:
        unit = PurePosixPath(source_relative).with_suffix("")
        inside = PurePosixPath(name).relative_to(unit).parts if name != source_relative else ()
        return (
            "metadata" if name == source_relative else
            "audit" if inside == ("audit.jsonl",) else
            "subagents" if "subagents" in inside else
            "queue" if "sessions" in inside and name.endswith(".jsonl") else
            "transcript" if name.endswith(".jsonl") else
            "uploads" if inside and inside[0] == "uploads" else
            "outputs" if inside and inside[0] == "outputs" else
            "sidecar"
        )
    if name == source_relative:
        return "transcript"
    if provider == "Claude":
        _, roots = _backup_scope(source_relative)
        for category, root in zip(
                ("subagents", "tool-results", "file-history", "image-cache", "uploads"),
                roots):
            if path == root or root in path.parents:
                return category
    return "sidecar"


def build_session_backup(source: Path, home: Path, destination: Path, *,
                         include_sensitive: bool = False) -> dict:
    if not include_sensitive:
        raise ValueError("raw backup includes private content; --include-sensitive is required")
    original_home = home.expanduser().absolute()
    home = original_home.resolve(strict=True)
    source = source.expanduser().absolute()
    # Preserve the store-relative spelling, including any symlink to reject.
    try:
        relative = source.relative_to(home).as_posix()
    except ValueError:
        # macOS callers can name a canonical home through /var rather than
        # /private/var. Resolve only the home prefix, not the session itself.
        relative = source.relative_to(original_home).as_posix()
    provider, _ = _backup_scope(relative)
    parent = destination.expanduser().absolute().parent.resolve(strict=True)
    destination_name = _validated_leaf_name(destination.name)
    destination = parent / destination_name
    if any(root == parent or root in parent.parents for root in
           (home / ".claude", home / ".codex/sessions", home / ".codex/archived_sessions",
            _claude_desktop_root(home))):
        raise ValueError("keep the backup outside the live session store")
    manifest = {
        "schemaVersion": 1,
        "provider": provider,
        "scope": _backup_scope_name(relative),
        "sourceRelative": relative,
        "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "files": [],
    }

    home_descriptor = _open_directory_nofollow(home)
    try:
        parent_descriptor = _open_directory_nofollow(parent)
    except BaseException:
        os.close(home_descriptor)
        raise
    parent_identity = _stat_identity(os.fstat(parent_descriptor))
    try:
        os.stat(
            destination_name, dir_fd=parent_descriptor,
            follow_symlinks=False)
    except FileNotFoundError:
        pass
    except BaseException:
        os.close(parent_descriptor)
        os.close(home_descriptor)
        raise
    else:
        os.close(parent_descriptor)
        os.close(home_descriptor)
        raise ValueError(
            "backup destination already exists; choose a new filename")
    temporary_name = ".modore-backup-" + os.urandom(16).hex()
    temporary_descriptor = -1
    temporary_identity: Optional[tuple[int, int]] = None
    state = {"published": False, "completed": False}

    def cleanup() -> None:
        if temporary_identity is not None:
            _unlink_same_file_at(
                parent_descriptor, temporary_name, temporary_identity)
        if (state["published"] and not state["completed"]
                and temporary_identity is not None):
            _unlink_same_file_at(
                parent_descriptor, destination_name, temporary_identity)

    previous_sigterm = _install_sigterm_cleanup(cleanup)
    try:
        inventory = _backup_inventory(home_descriptor, relative)
        with _blocked_sigterm():
            try:
                temporary_descriptor = os.open(
                    temporary_name,
                    os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o600,
                    dir_fd=parent_descriptor,
                )
            except FileExistsError as exc:
                raise ValueError(
                    "could not allocate a private backup filename") from exc
            try:
                temporary_info = os.fstat(temporary_descriptor)
            except BaseException:
                try:
                    recovered = os.fstat(temporary_descriptor)
                except OSError:
                    recovered = None
                if recovered is not None:
                    _rollback_new_entry_at(
                        parent_descriptor, temporary_name,
                        _stat_identity(recovered), directory=False)
                raise
            if (not stat.S_ISREG(temporary_info.st_mode)
                    or temporary_info.st_nlink != 1):
                raise ValueError("backup temporary file is not private")
            temporary_identity = _stat_identity(temporary_info)
            os.fchmod(temporary_descriptor, 0o600)

        # ZipFile receives a duplicate of the already-open inode. It never
        # resolves the random temporary name.
        with os.fdopen(os.dup(temporary_descriptor), "r+b") as handle:
            handle.seek(0)
            handle.truncate()
            with zipfile.ZipFile(
                    handle, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
                total = 0
                for name, inventory_entry in inventory.entries.items():
                    with bundle.open(
                            "payload/" + name, "w", force_zip64=True) as target:
                        reader = (_backup_read_symlink
                                  if inventory_entry.kind == "symlink"
                                  else _backup_read_file)
                        size, digest = reader(
                            home_descriptor, inventory, inventory_entry, target)
                    total += size
                    if total > BACKUP_MAX_BYTES:
                        raise ValueError("session backup exceeds the size limit")
                    manifest["files"].append({
                        "path": name,
                        "size": size,
                        "sha256": digest,
                        "category": _backup_category(provider, relative, name),
                        "kind": inventory_entry.kind,
                    })

                # Rewalk from the fixed home descriptor, then hash every exact
                # inventoried inode again before making a success claim.
                current = _backup_inventory(home_descriptor, relative)
                if inventory.snapshot() != current.snapshot():
                    raise ValueError(
                        "session files changed during backup; retry when idle")
                for manifest_entry in manifest["files"]:
                    inventory_entry = inventory.entries[manifest_entry["path"]]
                    reader = (_backup_read_symlink
                              if inventory_entry.kind == "symlink"
                              else _backup_read_file)
                    if reader(
                            home_descriptor, inventory, inventory_entry) != (
                                manifest_entry["size"], manifest_entry["sha256"]):
                        raise ValueError(
                            "session changed during backup; retry when idle")
                bundle.writestr(
                    "manifest.json",
                    json.dumps(manifest, ensure_ascii=False, indent=2),
                )
            handle.flush()
        os.fsync(temporary_descriptor)

        named_temp = os.stat(
            temporary_name, dir_fd=parent_descriptor, follow_symlinks=False)
        opened_temp = os.fstat(temporary_descriptor)
        if (_stat_identity(named_temp) != temporary_identity
                or _stat_identity(opened_temp) != temporary_identity
                or not stat.S_ISREG(named_temp.st_mode)
                or named_temp.st_nlink != 1
                or opened_temp.st_nlink != 1):
            raise ValueError("backup temporary file changed during creation")
        before_verify = os.fstat(temporary_descriptor)
        verified_manifest = _backup_verify_descriptor(temporary_descriptor)
        after_verify = os.fstat(temporary_descriptor)
        if _content_signature(before_verify) != _content_signature(after_verify):
            raise ValueError("backup ZIP changed during verification")
        if verified_manifest != manifest:
            raise ValueError("backup manifest changed during verification")
        if not _directory_path_identity(parent, parent_identity):
            raise ValueError(
                "backup destination directory changed during creation")

        # linkat is an atomic no-clobber publish from the exact named inode in
        # the already-open parent. Never reopen the temporary ZIP by pathname.
        with _blocked_sigterm():
            named_temp = os.stat(
                temporary_name, dir_fd=parent_descriptor,
                follow_symlinks=False)
            if (_stat_identity(named_temp) != temporary_identity
                    or named_temp.st_nlink != 1
                    or _stat_identity(os.fstat(
                        temporary_descriptor)) != temporary_identity):
                raise ValueError(
                    "backup temporary file changed before publish")
            try:
                os.link(
                    temporary_name,
                    destination_name,
                    src_dir_fd=parent_descriptor,
                    dst_dir_fd=parent_descriptor,
                    follow_symlinks=False,
                )
            except FileExistsError as exc:
                raise ValueError(
                    "backup destination already exists; choose a new filename") from exc
            state["published"] = True
        published = os.stat(
            destination_name, dir_fd=parent_descriptor, follow_symlinks=False)
        if (_stat_identity(published) != temporary_identity
                or not stat.S_ISREG(published.st_mode)
                or published.st_nlink != 2
                or os.fstat(temporary_descriptor).st_nlink != 2):
            raise ValueError("published backup identity mismatch")
        # Linking changes ctime/nlink, so take a fresh stable signature and
        # verify the exact opened inode again after publication. A mutation in
        # the gap after the first verify can never become a success receipt.
        before_published_verify = os.fstat(temporary_descriptor)
        if _backup_verify_descriptor(temporary_descriptor) != manifest:
            raise ValueError("published backup manifest mismatch")
        after_published_verify = os.fstat(temporary_descriptor)
        if (_content_signature(before_published_verify)
                != _content_signature(after_published_verify)):
            raise ValueError("published backup changed during verification")
        named_temp = os.stat(
            temporary_name, dir_fd=parent_descriptor, follow_symlinks=False)
        published = os.stat(
            destination_name, dir_fd=parent_descriptor, follow_symlinks=False)
        if (_stat_identity(named_temp) != temporary_identity
                or _stat_identity(published) != temporary_identity
                or named_temp.st_nlink != 2
                or published.st_nlink != 2):
            raise ValueError("published backup names changed during verification")
        if not _directory_path_identity(parent, parent_identity):
            raise ValueError(
                "backup destination directory changed during publish")
        state["completed"] = True
        return _backup_result(destination, manifest)
    finally:
        with _blocked_sigterm():
            try:
                cleanup()
            finally:
                if temporary_descriptor >= 0:
                    try:
                        os.close(temporary_descriptor)
                    except OSError:
                        pass
                for descriptor in (parent_descriptor, home_descriptor):
                    try:
                        os.close(descriptor)
                    except OSError:
                        pass
                _restore_sigterm_handler(previous_sigterm)

@dataclass
class _RestoreOwnedEntry:
    parent: str
    name: str
    kind: str
    identity: tuple[int, int]
    size: int
    digest: str
    guard_name: Optional[str]
    released_signature: Optional[tuple[int, int, int, int, int, int, int]] = None
    release_descriptor: Optional[int] = None


class _RestoreLedger:
    """Own restore outputs by open descriptors, never by mutable paths."""

    def __init__(self, parent: Path, parent_descriptor: int, root_name: str):
        self.parent = parent
        self.parent_descriptor = os.dup(parent_descriptor)
        try:
            parent_info = os.fstat(self.parent_descriptor)
        except BaseException:
            os.close(self.parent_descriptor)
            raise
        self.parent_identity = _stat_identity(parent_info)
        self.parent_device = parent_info.st_dev
        self.root_name = _validated_leaf_name(root_name)
        self.root_descriptor: Optional[int] = None
        self.root_identity: Optional[tuple[int, int]] = None
        self.root_published = False
        self.plan_committed = False
        self.release_committed = False
        self.device: Optional[int] = None
        self.guard_name: Optional[str] = None
        self.guard_descriptor: Optional[int] = None
        self.guard_identity: Optional[tuple[int, int]] = None
        self.journal_descriptor: Optional[int] = None
        self.journal_identity: Optional[tuple[int, int]] = None
        # relative -> (identity, parent relative, leaf name). Directories are
        # reopened from the pinned root only while used; retaining one FD per
        # directory would recreate the same exhaustion the file guard avoids.
        self.directories: dict[
            str, tuple[tuple[int, int], str, str]
        ] = {}
        self.owned: list[_RestoreOwnedEntry] = []

    def create_root(self) -> None:
        staging_name = ".restore-root"
        with _blocked_sigterm():
            try:
                os.stat(
                    self.root_name,
                    dir_fd=self.parent_descriptor,
                    follow_symlinks=False,
                )
            except FileNotFoundError:
                pass
            else:
                raise ValueError(
                    "restore requires a NEW directory; existing data is never overwritten")
            self._create_guard_directory()
            if self.guard_descriptor is None:
                raise ValueError("restore integrity ledger is unavailable")
            try:
                os.mkdir(staging_name, 0o700, dir_fd=self.guard_descriptor)
            except FileExistsError as exc:
                raise ValueError(
                    "restore staging directory already exists") from exc
            descriptor = -1
            try:
                descriptor = os.open(
                    staging_name,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=self.guard_descriptor,
                )
                opened = os.fstat(descriptor)
                identity = _stat_identity(opened)
                # Ledger ownership before the namespace recheck: if that
                # recheck fails, cleanup can remove only this exact inode.
                self.root_identity = identity
                observed = os.stat(
                    staging_name,
                    dir_fd=self.guard_descriptor,
                    follow_symlinks=False,
                )
            except BaseException:
                if descriptor >= 0:
                    if self.root_identity is None:
                        try:
                            recovered = os.fstat(descriptor)
                        except OSError:
                            recovered = None
                        if (recovered is not None
                                and stat.S_ISDIR(recovered.st_mode)):
                            self.root_identity = _stat_identity(recovered)
                    if (self.root_identity is not None
                            and self.guard_descriptor is not None):
                        _rollback_new_entry_at(
                            self.guard_descriptor, staging_name,
                            self.root_identity, directory=True)
                    os.close(descriptor)
                if (self.guard_name is not None
                        and self.guard_identity is not None):
                    _rollback_new_entry_at(
                        self.parent_descriptor, self.guard_name,
                        self.guard_identity, directory=True)
                raise
            if (not stat.S_ISDIR(opened.st_mode)
                    or _stat_identity(observed) != self.root_identity
                    or observed.st_dev != self.parent_device
                    or opened.st_dev != self.parent_device):
                os.close(descriptor)
                raise ValueError(
                    "restore destination crossed a filesystem boundary")
            self.root_descriptor = descriptor
            self.device = opened.st_dev
            os.fchmod(descriptor, 0o700)
            try:
                self._start_journal()
            except BaseException:
                # `_start_journal` can fail before it owns a descriptor (for
                # example EMFILE).  At that point both the staging root and
                # ledger directory are still empty operation-created objects;
                # reclaim them synchronously instead of stranding a hidden
                # directory that no future journal can identify.
                self.cleanup()
                raise

    def _create_guard_directory(self) -> None:
        """Create one private hard-link ledger beside the visible restore.

        Holding an FD for every restored regular file exhausts the default
        macOS descriptor limit on ordinary Desktop conversations. A hard link
        pins the same inode without consuming a descriptor, so inode reuse
        cannot make rollback delete a replacement installed at the visible
        name. Only this one private directory needs to stay open.
        """
        candidate = _restore_target_ledger_name(self.root_name)
        try:
            os.mkdir(candidate, 0o700, dir_fd=self.parent_descriptor)
        except FileExistsError as exc:
            # The exact name serializes every restore of this destination. A
            # journaled dead operation is recovered before construction. What
            # remains can be live, foreign, ambiguous, or a SIGKILL in the tiny
            # pre-journal window; none may be adopted or removed by guessing.
            raise ValueError(
                "restore integrity ledger already exists; another restore may "
                "be active or manual recovery is required") from exc
        descriptor = -1
        identity: Optional[tuple[int, int]] = None
        try:
            descriptor = os.open(
                candidate,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                | os.O_CLOEXEC,
                dir_fd=self.parent_descriptor,
            )
            opened = os.fstat(descriptor)
            identity = _stat_identity(opened)
            named = os.stat(
                candidate, dir_fd=self.parent_descriptor,
                follow_symlinks=False)
            if (not stat.S_ISDIR(opened.st_mode)
                    or opened.st_dev != self.parent_device
                    or _stat_identity(named) != identity):
                raise ValueError(
                    "restore ledger directory changed during creation")
            os.fchmod(descriptor, 0o700)
            self.guard_name = candidate
            self.guard_descriptor = descriptor
            self.guard_identity = identity
        except BaseException:
            if descriptor >= 0:
                os.close(descriptor)
            if identity is not None:
                _rollback_new_entry_at(
                    self.parent_descriptor, candidate, identity,
                    directory=True)
            raise

    def _start_journal(self) -> None:
        if (self.guard_descriptor is None or self.root_identity is None
                or self.device is None):
            raise ValueError("restore ledger journal has no owned root")
        descriptor = os.open(
            RESTORE_JOURNAL_NAME,
            os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            | os.O_CLOEXEC | os.O_APPEND,
            0o600,
            dir_fd=self.guard_descriptor,
        )
        try:
            info = os.fstat(descriptor)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_dev != self.device):
                raise ValueError("restore recovery journal is not private")
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.journal_descriptor = descriptor
            self.journal_identity = _stat_identity(info)
            self._journal_record({
                "type": "header",
                "schema": 3,
                "pid": os.getpid(),
                "parentIdentity": list(self.parent_identity),
                "rootName": self.root_name,
                "rootIdentity": list(self.root_identity),
                "device": self.device,
            })
        except BaseException:
            identity = self.journal_identity
            if identity is None:
                try:
                    identity = _stat_identity(os.fstat(descriptor))
                except OSError:
                    pass
            if identity is not None:
                _unlink_same_file_at(
                    self.guard_descriptor, RESTORE_JOURNAL_NAME, identity)
            os.close(descriptor)
            self.journal_descriptor = None
            self.journal_identity = None
            raise

    def _journal_record(self, payload: dict, *, sync: bool = True) -> None:
        if self.journal_descriptor is None:
            raise ValueError("restore recovery journal is unavailable")
        encoded = (json.dumps(
            payload, ensure_ascii=True, separators=(",", ":")) + "\n").encode(
                "ascii")
        if len(encoded) > MAX_LINE_BYTES:
            raise ValueError("restore recovery journal record is too large")
        offset = 0
        while offset < len(encoded):
            offset += os.write(self.journal_descriptor, encoded[offset:])
        if sync:
            os.fsync(self.journal_descriptor)

    def install_recovery_plan(self, entries: list[dict]) -> None:
        """Persist paths and created-directory identities before payloads."""
        parents: set[str] = set()
        for index, entry in enumerate(entries):
            relative = _backup_relative(entry["path"])
            parent = "" if str(relative.parent) == "." else str(relative.parent)
            if parent:
                parents.add(parent)
            kind = entry.get("kind", "file")
            guard = f"{index:08x}"
            self._journal_record({
                "type": "plan",
                "parent": parent,
                "name": _validated_leaf_name(relative.name),
                "kind": kind,
                "size": entry["size"],
                "digest": entry["sha256"],
                "guard": guard,
            }, sync=False)
        planned_directories: set[str] = set()
        for parent in parents:
            parts = PurePosixPath(parent).parts
            planned_directories.update(
                "/".join(parts[:index])
                for index in range(1, len(parts) + 1))
        # Persist the exact private directory namespace before creating any
        # directory.  The explicit intent commit, not a newline prefix, is the
        # recovery boundary.  A crash before it leaves an empty root; a crash
        # after it can remove only these paths from the still-private root.
        for relative in sorted(
                planned_directories,
                key=lambda value: (value.count("/"), value)):
            parts = _relative_components(relative)
            self._journal_record({
                "type": "directory-intent",
                "path": relative,
                "parent": "/".join(parts[:-1]),
                "name": _validated_leaf_name(parts[-1]),
            }, sync=False)
        self._journal_record({
            "type": "intent-commit",
            "plans": len(entries),
            "directories": len(planned_directories),
        }, sync=False)
        assert self.journal_descriptor is not None
        os.fsync(self.journal_descriptor)

        # Directories have no hard-link guard. Create every intended ancestor,
        # record the identity observed at creation, and fsync the complete
        # proof set as one second batch before payload extraction.
        for parent in sorted(
                planned_directories,
                key=lambda value: (value.count("/"), value)):
            descriptor = self.open_directory(parent, create=True)
            os.close(descriptor)
        for relative in sorted(
                self.directories,
                key=lambda value: (value.count("/"), value)):
            identity, parent, name = self.directories[relative]
            self._journal_record({
                "type": "directory",
                "path": relative,
                "parent": parent,
                "name": name,
                "identity": list(identity),
            }, sync=False)
        self._journal_record({
            "type": "plan-commit",
            "plans": len(entries),
            "directories": len(self.directories),
        }, sync=False)
        assert self.journal_descriptor is not None
        os.fsync(self.journal_descriptor)
        self.plan_committed = True

    def commit_release(self) -> None:
        """Durably bind every completed payload identity before publication."""
        if not self.plan_committed:
            raise ValueError("restore recovery plan is not committed")
        self.validate_all()
        for ordinal, entry in enumerate(self.owned):
            self._journal_record({
                "type": "release",
                "ordinal": ordinal,
                "identity": list(entry.identity),
            }, sync=False)
        self._journal_record({
            "type": "release-commit",
            "entries": len(self.owned),
        }, sync=False)
        assert self.journal_descriptor is not None
        os.fsync(self.journal_descriptor)
        self.release_committed = True

    def publish_root(self) -> None:
        """Atomically publish the fully verified private root once."""
        if not self.release_committed or self.root_published:
            raise ValueError("restore is not ready for publication")
        self.validate_root()
        if self.guard_descriptor is None:
            raise ValueError("restore integrity ledger is unavailable")
        with _blocked_sigterm():
            _rename_directory_exclusive(
                self.guard_descriptor, ".restore-root",
                self.parent_descriptor, self.root_name)
            self.root_published = True
            self.validate_root()

    def validate_root(self) -> None:
        if self.root_descriptor is None or self.root_identity is None:
            raise ValueError("restore destination was not created")
        if not _directory_path_identity(self.parent, self.parent_identity):
            raise ValueError("restore destination parent changed during restore")
        root_parent = (self.parent_descriptor if self.root_published
                       else self.guard_descriptor)
        root_name = self.root_name if self.root_published else ".restore-root"
        if root_parent is None:
            raise ValueError("restore integrity ledger is unavailable")
        try:
            named = os.stat(
                root_name, dir_fd=root_parent, follow_symlinks=False)
        except OSError as exc:
            raise ValueError("restore destination changed during restore") from exc
        if (not stat.S_ISDIR(named.st_mode)
                or _stat_identity(named) != self.root_identity):
            raise ValueError("restore destination changed during restore")

    def open_directory(self, relative: str, *, create: bool) -> int:
        self.validate_root()
        assert self.root_descriptor is not None
        descriptor = os.dup(self.root_descriptor)
        if not relative:
            return descriptor
        prefix: list[str] = []
        try:
            for component in _relative_components(relative):
                parent_key = "/".join(prefix)
                prefix.append(component)
                key = "/".join(prefix)
                recorded = self.directories.get(key)
                if recorded is None:
                    if not create:
                        raise ValueError(
                            "restore directory changed during restore")
                    with _blocked_sigterm():
                        try:
                            os.mkdir(component, 0o700, dir_fd=descriptor)
                        except FileExistsError as exc:
                            raise ValueError(
                                "restore archive paths conflict with existing data") from exc
                        child = -1
                        try:
                            child = os.open(
                                component,
                                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                dir_fd=descriptor,
                            )
                            opened = os.fstat(child)
                            identity = _stat_identity(opened)
                            # Record the opened inode before the fallible named
                            # recheck or chmod.
                            self.directories[key] = (
                                identity, parent_key, component)
                            observed = os.stat(
                                component,
                                dir_fd=descriptor,
                                follow_symlinks=False,
                            )
                            if (not stat.S_ISDIR(opened.st_mode)
                                    or _stat_identity(observed) != identity
                                    or opened.st_dev != self.device):
                                raise ValueError(
                                    "restore directory changed during creation")
                            os.fchmod(child, 0o700)
                        except BaseException:
                            if child >= 0:
                                if key not in self.directories:
                                    try:
                                        recovered = os.fstat(child)
                                    except OSError:
                                        recovered = None
                                    if (recovered is not None
                                            and stat.S_ISDIR(
                                                recovered.st_mode)):
                                        self.directories[key] = (
                                            _stat_identity(recovered),
                                            parent_key, component)
                                os.close(child)
                            raise
                else:
                    identity, recorded_parent, recorded_name = recorded
                    if (recorded_parent != parent_key
                            or recorded_name != component):
                        raise ValueError("restore directory ledger mismatch")
                    try:
                        child = os.open(
                            component,
                            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                            dir_fd=descriptor,
                        )
                    except OSError as exc:
                        raise ValueError(
                            "restore directory changed during restore") from exc
                    try:
                        opened = os.fstat(child)
                    except BaseException:
                        os.close(child)
                        raise
                    if (not stat.S_ISDIR(opened.st_mode)
                            or _stat_identity(opened) != identity
                            or opened.st_dev != self.device):
                        os.close(child)
                        raise ValueError(
                            "restore directory changed during restore")
                os.close(descriptor)
                descriptor = child
            return descriptor
        except BaseException:
            os.close(descriptor)
            raise

    def _open_owned_directory(self, relative: str) -> int:
        """Reopen one recorded directory from the pinned operation root.

        Unlike ``open_directory``, cleanup deliberately does not validate the
        mutable public root name first. If that name was swapped, the held root
        FD still lets rollback remove outputs from the exact directory it
        created. A moved child that is no longer reachable is left untouched
        rather than guessed at through a path.
        """
        if self.root_descriptor is None:
            raise ValueError("restore destination was not created")
        descriptor = os.dup(self.root_descriptor)
        if not relative:
            return descriptor
        prefix: list[str] = []
        try:
            for component in _relative_components(relative):
                prefix.append(component)
                key = "/".join(prefix)
                recorded = self.directories.get(key)
                if recorded is None:
                    raise ValueError(
                        "restore directory is not operation-owned")
                identity, _, recorded_name = recorded
                if recorded_name != component:
                    raise ValueError("restore directory ledger mismatch")
                child = os.open(
                    component,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                    | os.O_CLOEXEC,
                    dir_fd=descriptor,
                )
                try:
                    opened = os.fstat(child)
                    if (not stat.S_ISDIR(opened.st_mode)
                            or _stat_identity(opened) != identity
                            or opened.st_dev != self.device):
                        raise ValueError(
                            "restore directory changed during rollback")
                except BaseException:
                    os.close(child)
                    raise
                os.close(descriptor)
                descriptor = child
            return descriptor
        except BaseException:
            os.close(descriptor)
            raise

    def record_owned(
            self, parent: str, name: str, kind: str,
            identity: tuple[int, int], size: int, digest: str, *,
            descriptor: Optional[int] = None,
            parent_descriptor: Optional[int] = None) -> None:
        guard_name: Optional[str] = None
        guard_identity: Optional[tuple[int, int]] = None
        try:
            if descriptor is not None:
                if (parent_descriptor is None
                        or self.guard_descriptor is None):
                    raise ValueError("restore file has no integrity ledger")
                opened = os.fstat(descriptor)
                named = os.stat(
                    name, dir_fd=parent_descriptor,
                    follow_symlinks=False)
                if (not stat.S_ISREG(opened.st_mode)
                        or opened.st_nlink != 1
                        or _stat_identity(opened) != identity
                        or _stat_identity(named) != identity):
                    raise ValueError(
                        "restored file changed before ledger recording")
                guard_name = f"{len(self.owned):08x}"
                # Record the expected inode before link(2): Python can deliver
                # KeyboardInterrupt after the syscall created the name but
                # before the next bytecode runs. The exception path can then
                # still remove only a guard name pointing at this held inode.
                guard_identity = identity
                try:
                    os.link(
                        name, guard_name,
                        src_dir_fd=parent_descriptor,
                        dst_dir_fd=self.guard_descriptor,
                        follow_symlinks=False,
                    )
                except OSError as exc:
                    if exc.errno in (
                            errno.EOPNOTSUPP, errno.ENOTSUP, errno.EPERM,
                            errno.EXDEV):
                        raise ValueError(
                            "restore destination filesystem does not support "
                            "required hard-link integrity guards") from exc
                    raise
                guarded = os.stat(
                    guard_name, dir_fd=self.guard_descriptor,
                    follow_symlinks=False)
                opened_after = os.fstat(descriptor)
                if (not stat.S_ISREG(guarded.st_mode)
                        or _stat_identity(guarded) != identity
                        or _stat_identity(opened_after) != identity
                        or opened_after.st_nlink != 2
                        or guarded.st_nlink != 2):
                    raise ValueError(
                        "restore file integrity link changed during creation")
            self.owned.append(_RestoreOwnedEntry(
                parent, name, kind, identity, size, digest, guard_name))
        except BaseException:
            if (guard_name is not None and guard_identity is not None
                    and self.guard_descriptor is not None):
                _rollback_new_entry_at(
                    self.guard_descriptor, guard_name, guard_identity,
                    directory=False)
            raise

    def create_owned_regular(
            self, parent: str, name: str, size: int, digest: str,
            parent_descriptor: int) -> tuple[int, tuple[int, int]]:
        """Create the guarded inode before exposing its visible restore name.

        The complete guard-to-path plan is fsynced first. A SIGKILL can thus
        leave an unlinked private guard or a visible hard link, but never an
        untracked visible regular file.
        """
        if self.guard_descriptor is None:
            raise ValueError("restore file has no integrity ledger")
        guard_name = f"{len(self.owned):08x}"
        descriptor = -1
        identity: Optional[tuple[int, int]] = None
        recorded = False
        try:
            with _blocked_sigterm():
                descriptor = os.open(
                    guard_name,
                    os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                    | os.O_CLOEXEC,
                    0o600,
                    dir_fd=self.guard_descriptor,
                )
                opened = os.fstat(descriptor)
                identity = _stat_identity(opened)
                if (not stat.S_ISREG(opened.st_mode)
                        or opened.st_nlink != 1
                        or opened.st_dev != self.device):
                    raise ValueError(
                        "restore output is not a private regular file")
                os.fchmod(descriptor, 0o600)
                self.owned.append(_RestoreOwnedEntry(
                    parent, name, "file", identity, size, digest,
                    guard_name))
                recorded = True
                try:
                    os.link(
                        guard_name, name,
                        src_dir_fd=self.guard_descriptor,
                        dst_dir_fd=parent_descriptor,
                        follow_symlinks=False,
                    )
                except OSError as exc:
                    if exc.errno in (
                            errno.EOPNOTSUPP, errno.ENOTSUP, errno.EPERM,
                            errno.EXDEV):
                        raise ValueError(
                            "restore destination filesystem does not support "
                            "required hard-link integrity guards") from exc
                    raise
                guarded = os.stat(
                    guard_name, dir_fd=self.guard_descriptor,
                    follow_symlinks=False)
                named = os.stat(
                    name, dir_fd=parent_descriptor,
                    follow_symlinks=False)
                after = os.fstat(descriptor)
                if (not stat.S_ISREG(guarded.st_mode)
                        or _stat_identity(guarded) != identity
                        or _stat_identity(named) != identity
                        or _stat_identity(after) != identity
                        or guarded.st_nlink != 2
                        or named.st_nlink != 2
                        or after.st_nlink != 2):
                    raise ValueError(
                        "restore file integrity link changed during creation")
            return (descriptor, identity)
        except BaseException:
            if identity is not None:
                _rollback_new_entry_at(
                    parent_descriptor, name, identity, directory=False)
                _rollback_new_entry_at(
                    self.guard_descriptor, guard_name, identity,
                    directory=False)
            if recorded and self.owned and self.owned[-1].identity == identity:
                self.owned.pop()
            if descriptor >= 0:
                os.close(descriptor)
            raise

    def create_owned_symlink(
            self, parent: str, name: str, value: bytes,
            size: int, digest: str, parent_descriptor: int,
            ) -> tuple[int, int]:
        """Create and pin a symlink privately before exposing its name."""
        if self.guard_descriptor is None:
            raise ValueError("restore file has no integrity ledger")
        guard_name = f"{len(self.owned):08x}"
        identity: Optional[tuple[int, int]] = None
        recorded = False
        try:
            with _blocked_sigterm():
                os.symlink(
                    value, os.fsencode(guard_name),
                    dir_fd=self.guard_descriptor)
                guarded = os.stat(
                    guard_name, dir_fd=self.guard_descriptor,
                    follow_symlinks=False)
                identity = _stat_identity(guarded)
                if (not stat.S_ISLNK(guarded.st_mode)
                        or guarded.st_dev != self.device
                        or guarded.st_nlink != 1):
                    raise ValueError("restore output is not a private symlink")
                self.owned.append(_RestoreOwnedEntry(
                    parent, name, "symlink", identity, size, digest,
                    guard_name))
                recorded = True
                try:
                    os.link(
                        guard_name, name,
                        src_dir_fd=self.guard_descriptor,
                        dst_dir_fd=parent_descriptor,
                        follow_symlinks=False)
                except OSError as exc:
                    if exc.errno in (
                            errno.EOPNOTSUPP, errno.ENOTSUP, errno.EPERM,
                            errno.EXDEV):
                        raise ValueError(
                            "restore destination filesystem does not support "
                            "required hard-link integrity guards") from exc
                    raise
                named = os.stat(
                    name, dir_fd=parent_descriptor,
                    follow_symlinks=False)
                guarded_after = os.stat(
                    guard_name, dir_fd=self.guard_descriptor,
                    follow_symlinks=False)
                if (not stat.S_ISLNK(named.st_mode)
                        or not stat.S_ISLNK(guarded_after.st_mode)
                        or _stat_identity(named) != identity
                        or _stat_identity(guarded_after) != identity
                        or named.st_nlink != 2
                        or guarded_after.st_nlink != 2
                        or os.fsencode(os.readlink(
                            name, dir_fd=parent_descriptor)) != value):
                    raise ValueError(
                        "restore symlink integrity link changed during creation")
            return identity
        except BaseException:
            if identity is not None:
                _rollback_new_entry_at(
                    parent_descriptor, name, identity, directory=False)
                _rollback_new_entry_at(
                    self.guard_descriptor, guard_name, identity,
                    directory=False)
            if recorded and self.owned and self.owned[-1].identity == identity:
                self.owned.pop()
            raise

    def validate_all(self) -> None:
        self.validate_root()
        for relative in sorted(
                self.directories,
                key=lambda value: (value.count("/"), value)):
            descriptor = self.open_directory(relative, create=False)
            os.close(descriptor)
        for entry in self.owned:
            parent_descriptor = self.open_directory(
                entry.parent, create=False)
            try:
                try:
                    named = os.stat(
                        entry.name,
                        dir_fd=parent_descriptor,
                        follow_symlinks=False,
                    )
                except OSError as exc:
                    raise ValueError(
                        "restored file changed during restore") from exc
                expected_kind = (
                    stat.S_ISLNK(named.st_mode)
                    if entry.kind == "symlink"
                    else stat.S_ISREG(named.st_mode)
                )
                if (not expected_kind
                        or _stat_identity(named) != entry.identity
                        or named.st_dev != self.device):
                    raise ValueError("restored file changed during restore")
                if entry.kind == "symlink":
                    if (entry.guard_name is None
                            or self.guard_descriptor is None):
                        raise ValueError(
                            "restored symlink lost its integrity link")
                    guarded = os.stat(
                        entry.guard_name,
                        dir_fd=self.guard_descriptor,
                        follow_symlinks=False)
                    value = os.fsencode(os.readlink(
                        entry.name, dir_fd=parent_descriptor))
                    guard_value = os.fsencode(os.readlink(
                        entry.guard_name, dir_fd=self.guard_descriptor))
                    named_after = os.stat(
                        entry.name, dir_fd=parent_descriptor,
                        follow_symlinks=False)
                    if (not stat.S_ISLNK(named_after.st_mode)
                            or not stat.S_ISLNK(guarded.st_mode)
                            or named_after.st_dev != self.device
                            or _stat_identity(named_after) != entry.identity
                            or _stat_identity(guarded) != entry.identity
                            or named_after.st_nlink != 2
                            or guarded.st_nlink != 2
                            or guard_value != value
                            or _stat_signature(named_after)
                            != _stat_signature(named)):
                        raise ValueError(
                            "restored file changed during restore")
                    final = (len(value), hashlib.sha256(value).hexdigest())
                else:
                    if (entry.guard_name is None
                            or self.guard_descriptor is None):
                        raise ValueError(
                            "restored file lost its integrity link")
                    guarded = os.stat(
                        entry.guard_name,
                        dir_fd=self.guard_descriptor,
                        follow_symlinks=False)
                    descriptor = os.open(
                        entry.name,
                        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                        | os.O_CLOEXEC,
                        dir_fd=parent_descriptor,
                    )
                    try:
                        opened = os.fstat(descriptor)
                        if (_stat_identity(opened) != entry.identity
                                or not stat.S_ISREG(opened.st_mode)
                                or opened.st_nlink != 2
                                or not stat.S_ISREG(guarded.st_mode)
                                or guarded.st_nlink != 2
                                or _stat_identity(guarded) != entry.identity
                                or opened.st_dev != self.device):
                            raise ValueError(
                                "restored file changed during restore")
                        with os.fdopen(os.dup(descriptor), "rb") as source:
                            final = _backup_stream(source, limit=entry.size)
                        after = os.fstat(descriptor)
                        named_after = os.stat(
                            entry.name, dir_fd=parent_descriptor,
                            follow_symlinks=False)
                        guarded_after = os.stat(
                            entry.guard_name,
                            dir_fd=self.guard_descriptor,
                            follow_symlinks=False)
                        if (_stat_signature(opened)
                                != _stat_signature(after)
                                or _stat_identity(named_after)
                                != entry.identity
                                or _stat_identity(guarded_after)
                                != entry.identity):
                            raise ValueError(
                                "restored file changed during restore")
                    finally:
                        os.close(descriptor)
            finally:
                os.close(parent_descriptor)
            if final != (entry.size, entry.digest):
                raise ValueError("restored file checksum mismatch")

    def cleanup(self) -> None:
        # The pinned root still names operation-owned files if the public root
        # itself is moved. A separately moved child is left untouched rather
        # than followed through an attacker-controlled path.
        for entry in reversed(self.owned):
            parent_descriptor: Optional[int] = None
            try:
                parent_descriptor = self._open_owned_directory(entry.parent)
            except (OSError, ValueError):
                pass
            if parent_descriptor is not None:
                try:
                    named = os.stat(
                        entry.name,
                        dir_fd=parent_descriptor,
                        follow_symlinks=False,
                    )
                    # dev+ino is not enough after unlink/recreate: Linux can
                    # reuse the just-freed inode immediately. Reconfirm the
                    # payload as well as the namespace identity. Symlinks are
                    # bounded; regular files are pinned by private hard links.
                    payload_matches = False
                    if (entry.kind == "symlink"
                            and stat.S_ISLNK(named.st_mode)):
                        value = os.fsencode(os.readlink(
                            entry.name, dir_fd=parent_descriptor))
                        after = os.stat(
                            entry.name,
                            dir_fd=parent_descriptor,
                            follow_symlinks=False,
                        )
                        payload_matches = (
                            _stat_identity(after) == entry.identity
                            and len(value) == entry.size
                            and hashlib.sha256(value).hexdigest()
                            == entry.digest
                        )
                    elif (entry.kind == "file"
                          and stat.S_ISREG(named.st_mode)):
                        if entry.release_descriptor is not None:
                            held = os.fstat(entry.release_descriptor)
                            payload_matches = (
                                stat.S_ISREG(held.st_mode)
                                and _stat_identity(held) == entry.identity
                            )
                        elif (entry.guard_name is not None
                                and self.guard_descriptor is not None):
                            guarded = os.stat(
                                entry.guard_name,
                                dir_fd=self.guard_descriptor,
                                follow_symlinks=False)
                            payload_matches = (
                                stat.S_ISREG(guarded.st_mode)
                                and _stat_identity(guarded)
                                == entry.identity
                            )
                        elif entry.released_signature is not None:
                            payload_matches = (
                                _stat_signature(named)
                                == entry.released_signature
                            )
                    if (_stat_identity(named) == entry.identity
                            and payload_matches):
                        os.unlink(entry.name, dir_fd=parent_descriptor)
                except (OSError, ValueError):
                    pass
                finally:
                    os.close(parent_descriptor)
            if (entry.guard_name is not None
                    and self.guard_descriptor is not None):
                try:
                    guarded = os.stat(
                        entry.guard_name,
                        dir_fd=self.guard_descriptor,
                        follow_symlinks=False)
                    if (_stat_identity(guarded) == entry.identity):
                        os.unlink(
                            entry.guard_name,
                            dir_fd=self.guard_descriptor)
                except OSError:
                    pass
        for key in sorted(
                self.directories,
                key=lambda value: (value.count("/"), value),
                reverse=True):
            identity, parent_key, name = self.directories[key]
            try:
                parent_descriptor = self._open_owned_directory(parent_key)
            except (OSError, ValueError):
                continue
            try:
                named = os.stat(
                    name,
                    dir_fd=parent_descriptor,
                    follow_symlinks=False,
                )
                if (stat.S_ISDIR(named.st_mode)
                        and _stat_identity(named) == identity):
                    os.rmdir(name, dir_fd=parent_descriptor)
            except OSError:
                pass
            finally:
                os.close(parent_descriptor)
        if self.root_identity is not None:
            root_parent = (self.parent_descriptor if self.root_published
                           else self.guard_descriptor)
            root_name = self.root_name if self.root_published else ".restore-root"
            try:
                if root_parent is None:
                    raise FileNotFoundError
                named = os.stat(
                    root_name, dir_fd=root_parent,
                    follow_symlinks=False,
                )
                if (stat.S_ISDIR(named.st_mode)
                        and _stat_identity(named) == self.root_identity):
                    os.rmdir(root_name, dir_fd=root_parent)
            except OSError:
                pass

        self._remove_guard_directory()

    def _remove_guard_directory(self) -> None:
        if self.guard_name is None or self.guard_identity is None:
            return
        if self.guard_descriptor is None:
            return
        try:
            remaining = os.listdir(self.guard_descriptor)
        except OSError:
            return
        # A completed in-process cleanup may intentionally preserve a user
        # replacement in the visible tree, but it must have consumed every
        # operation-owned hard link. If any guard remains, retain the journal
        # for next-run recovery instead of discarding the ownership proof.
        expected = ({RESTORE_JOURNAL_NAME}
                    if self.journal_identity is not None else set())
        if set(remaining) != expected:
            return
        if (self.journal_descriptor is not None
                and self.journal_identity is not None):
            _unlink_same_file_at(
                self.guard_descriptor, RESTORE_JOURNAL_NAME,
                self.journal_identity)
        try:
            named = os.stat(
                self.guard_name,
                dir_fd=self.parent_descriptor,
                follow_symlinks=False)
            if (not stat.S_ISDIR(named.st_mode)
                    or _stat_identity(named) != self.guard_identity):
                return
            os.rmdir(
                self.guard_name, dir_fd=self.parent_descriptor)
        except OSError:
            return
        self.guard_name = None
        self.guard_identity = None

    def _validate_released_entry(
            self, entry: _RestoreOwnedEntry,
            ) -> tuple[int, int, int, int, int, int, int]:
        """Validate one unguarded output with at most one transient file FD."""
        parent_descriptor = self.open_directory(entry.parent, create=False)
        try:
            try:
                named = os.stat(
                    entry.name, dir_fd=parent_descriptor,
                    follow_symlinks=False)
            except OSError as exc:
                raise ValueError(
                    "restored file changed before success") from exc
            if (named.st_dev != self.device
                    or _stat_identity(named) != entry.identity):
                raise ValueError("restored file changed before success")
            if entry.kind == "symlink":
                if not stat.S_ISLNK(named.st_mode):
                    raise ValueError("restored file changed before success")
                value = os.fsencode(os.readlink(
                    entry.name, dir_fd=parent_descriptor))
                after = os.stat(
                    entry.name, dir_fd=parent_descriptor,
                    follow_symlinks=False)
                if (_stat_signature(after) != _stat_signature(named)
                        or len(value) != entry.size
                        or hashlib.sha256(value).hexdigest() != entry.digest):
                    raise ValueError(
                        "restored symlink changed before success")
                return _stat_signature(after)

            if (entry.guard_name is not None
                    or not stat.S_ISREG(named.st_mode)
                    or named.st_nlink != 1):
                raise ValueError("restored file guard release is incomplete")
            descriptor = os.open(
                entry.name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=parent_descriptor,
            )
            try:
                opened = os.fstat(descriptor)
                if (not stat.S_ISREG(opened.st_mode)
                        or opened.st_nlink != 1
                        or _stat_identity(opened) != entry.identity):
                    raise ValueError("restored file changed before success")
                with os.fdopen(os.dup(descriptor), "rb") as source:
                    verified = _backup_stream(source, limit=entry.size)
                after = os.fstat(descriptor)
                named_after = os.stat(
                    entry.name, dir_fd=parent_descriptor,
                    follow_symlinks=False)
                if (_stat_signature(opened) != _stat_signature(after)
                        or _stat_signature(named_after)
                        != _stat_signature(after)
                        or verified != (entry.size, entry.digest)):
                    raise ValueError(
                        "restored file checksum mismatch before success")
                return _stat_signature(after)
            finally:
                os.close(descriptor)
        finally:
            os.close(parent_descriptor)

    def validate_success_boundary(self) -> None:
        """Recheck every released payload, then rapidly recheck its namespace.

        A filesystem offers no atomic checksum snapshot across many independent
        files. The first pass therefore hashes every payload with one bounded
        FD, and the reverse pass detects ctime/identity drift that happened
        while later payloads were hashed. The unavoidable residual boundary is
        only after an entry's final namespace check and before this process
        returns; this does not claim to lock out a concurrent same-user writer.
        """
        self.validate_root()
        snapshots = [
            (entry, self._validate_released_entry(entry))
            for entry in self.owned
        ]
        for entry, signature in reversed(snapshots):
            parent_descriptor = self.open_directory(
                entry.parent, create=False)
            try:
                named = os.stat(
                    entry.name, dir_fd=parent_descriptor,
                    follow_symlinks=False)
                if (_stat_signature(named) != signature):
                    raise ValueError(
                        "restored file changed at success boundary")
                if entry.kind == "symlink":
                    value = os.fsencode(os.readlink(
                        entry.name, dir_fd=parent_descriptor))
                    after = os.stat(
                        entry.name, dir_fd=parent_descriptor,
                        follow_symlinks=False)
                    if (_stat_signature(after) != signature
                            or len(value) != entry.size
                            or hashlib.sha256(value).hexdigest()
                            != entry.digest):
                        raise ValueError(
                            "restored symlink changed at success boundary")
            finally:
                os.close(parent_descriptor)
        self.validate_root()

    def release_guards(self) -> None:
        """Drop integrity links only after archive and outputs validate."""
        if not self.release_committed or not self.root_published:
            raise ValueError("restore publication is not durably committed")
        self.validate_root()
        if self.guard_descriptor is None:
            raise ValueError("restore integrity ledger is unavailable")
        for entry in self.owned:
            if entry.kind == "symlink":
                if entry.guard_name is None:
                    raise ValueError(
                        "restored symlink lost its integrity link")
                parent_descriptor = self.open_directory(
                    entry.parent, create=False)
                try:
                    named = os.stat(
                        entry.name, dir_fd=parent_descriptor,
                        follow_symlinks=False)
                    guarded = os.stat(
                        entry.guard_name, dir_fd=self.guard_descriptor,
                        follow_symlinks=False)
                    value = os.fsencode(os.readlink(
                        entry.name, dir_fd=parent_descriptor))
                    guard_value = os.fsencode(os.readlink(
                        entry.guard_name, dir_fd=self.guard_descriptor))
                    if (not stat.S_ISLNK(named.st_mode)
                            or not stat.S_ISLNK(guarded.st_mode)
                            or _stat_identity(named) != entry.identity
                            or _stat_identity(guarded) != entry.identity
                            or named.st_nlink != 2
                            or guarded.st_nlink != 2
                            or value != guard_value
                            or len(value) != entry.size
                            or hashlib.sha256(value).hexdigest()
                            != entry.digest):
                        raise ValueError(
                            "restored symlink changed before publication")
                    os.unlink(
                        entry.guard_name, dir_fd=self.guard_descriptor)
                    entry.guard_name = None
                    released = os.stat(
                        entry.name, dir_fd=parent_descriptor,
                        follow_symlinks=False)
                    if (_stat_identity(released) != entry.identity
                            or released.st_nlink != 1):
                        raise ValueError(
                            "restored symlink changed during publication")
                    entry.released_signature = _stat_signature(released)
                finally:
                    os.close(parent_descriptor)
                continue
            if entry.kind != "file":
                continue
            if entry.guard_name is None:
                raise ValueError(
                    "restored file lost its integrity link")
            parent_descriptor = self.open_directory(
                entry.parent, create=False)
            descriptor = -1
            try:
                descriptor = os.open(
                    entry.name,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                    | os.O_CLOEXEC,
                    dir_fd=parent_descriptor,
                )
                # Only the ownership handoff is signal-atomic. Hashing and the
                # unlink syscall remain interruptible; the one transient FD
                # lets the SIGTERM cleanup identify this exact inode at every
                # point without blocking cancellation across the whole loop.
                with _blocked_sigterm():
                    entry.release_descriptor = descriptor

                opened = os.fstat(descriptor)
                named = os.stat(
                    entry.name, dir_fd=parent_descriptor,
                    follow_symlinks=False)
                guarded = os.stat(
                    entry.guard_name,
                    dir_fd=self.guard_descriptor,
                    follow_symlinks=False)
                if (not stat.S_ISREG(opened.st_mode)
                        or not stat.S_ISREG(named.st_mode)
                        or not stat.S_ISREG(guarded.st_mode)
                        or _stat_identity(opened) != entry.identity
                        or _stat_identity(named) != entry.identity
                        or _stat_identity(guarded) != entry.identity
                        or opened.st_nlink != 2
                        or named.st_nlink != 2
                        or guarded.st_nlink != 2):
                    raise ValueError(
                        "restored file changed before publication")

                os.lseek(descriptor, 0, os.SEEK_SET)
                before_hash = os.fstat(descriptor)
                with os.fdopen(os.dup(descriptor), "rb") as source:
                    verified = _backup_stream(source, limit=entry.size)
                after_hash = os.fstat(descriptor)
                if (_stat_signature(before_hash)
                        != _stat_signature(after_hash)
                        or verified != (entry.size, entry.digest)):
                    raise ValueError(
                        "restored file checksum mismatch before publication")

                os.unlink(
                    entry.guard_name,
                    dir_fd=self.guard_descriptor)
                entry.guard_name = None
                released = os.stat(
                    entry.name, dir_fd=parent_descriptor,
                    follow_symlinks=False)
                if (_stat_identity(released) != entry.identity
                        or released.st_nlink != 1):
                    raise ValueError(
                        "restored file changed during publication")

                # Rehash after unlink. This closes the otherwise exploitable
                # gap between a successful checksum and removal of the inode
                # guard, including a write raced from an unlink hook.
                os.lseek(descriptor, 0, os.SEEK_SET)
                before_rehash = os.fstat(descriptor)
                with os.fdopen(os.dup(descriptor), "rb") as source:
                    reverified = _backup_stream(source, limit=entry.size)
                after_rehash = os.fstat(descriptor)
                named_after = os.stat(
                    entry.name, dir_fd=parent_descriptor,
                    follow_symlinks=False)
                if (_stat_signature(before_rehash)
                        != _stat_signature(after_rehash)
                        or _stat_identity(named_after) != entry.identity
                        or _stat_signature(named_after)
                        != _stat_signature(after_rehash)
                        or reverified != (entry.size, entry.digest)):
                    raise ValueError(
                        "restored file checksum mismatch during publication")
                with _blocked_sigterm():
                    entry.released_signature = _stat_signature(after_rehash)
                    entry.release_descriptor = None
                    os.close(descriptor)
                    descriptor = -1
            finally:
                # On failure the descriptor remains recorded for cleanup to
                # pin the inode. ledger.close owns that FD after cleanup.
                if (descriptor >= 0
                        and entry.release_descriptor is None):
                    os.close(descriptor)
                os.close(parent_descriptor)
        self.validate_success_boundary()
        self._remove_guard_directory()
        if self.guard_name is not None:
            raise ValueError(
                "restore integrity ledger could not be removed")

    def close(self) -> None:
        for entry in self.owned:
            if entry.release_descriptor is not None:
                try:
                    os.close(entry.release_descriptor)
                except OSError:
                    pass
                entry.release_descriptor = None
        self.owned.clear()
        self.directories.clear()
        if self.root_descriptor is not None:
            try:
                os.close(self.root_descriptor)
            except OSError:
                pass
            self.root_descriptor = None
        if self.guard_descriptor is not None:
            try:
                os.close(self.guard_descriptor)
            except OSError:
                pass
            self.guard_descriptor = None
        if self.journal_descriptor is not None:
            try:
                os.close(self.journal_descriptor)
            except OSError:
                pass
            self.journal_descriptor = None
        try:
            os.close(self.parent_descriptor)
        except OSError:
            pass


def _restore_regular(
        bundle: zipfile.ZipFile, entry: dict,
        ledger: _RestoreLedger) -> tuple[int, str]:
    relative = _backup_relative(entry["path"])
    parent = "" if str(relative.parent) == "." else str(relative.parent)
    name = _validated_leaf_name(relative.name)
    parent_descriptor = ledger.open_directory(parent, create=True)
    descriptor = -1
    try:
        descriptor, identity = ledger.create_owned_regular(
            parent, name, entry["size"], entry["sha256"],
            parent_descriptor)
        with os.fdopen(os.dup(descriptor), "wb") as output, bundle.open(
                "payload/" + entry["path"]) as source:
            result = _backup_stream(
                source, output, limit=entry["size"])
            output.flush()
        os.fsync(descriptor)
        after = os.fstat(descriptor)
        named = os.stat(
            name, dir_fd=parent_descriptor, follow_symlinks=False)
        if (_stat_identity(after) != identity
                or _stat_identity(named) != identity
                or not stat.S_ISREG(named.st_mode)
                or after.st_nlink != 2
                or named.st_nlink != 2):
            raise ValueError("restored file changed during restore")
        os.lseek(descriptor, 0, os.SEEK_SET)
        with os.fdopen(os.dup(descriptor), "rb") as restored:
            confirmed = _backup_stream(
                restored, limit=entry["size"])
        if result != confirmed:
            raise ValueError("restored file checksum mismatch")
        return result
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        os.close(parent_descriptor)


def _restore_symlink(
        bundle: zipfile.ZipFile, entry: dict,
        ledger: _RestoreLedger) -> tuple[int, str]:
    relative = _backup_relative(entry["path"])
    parent = "" if str(relative.parent) == "." else str(relative.parent)
    name = _validated_leaf_name(relative.name)
    with bundle.open("payload/" + entry["path"]) as source:
        value = source.read(BACKUP_SYMLINK_MAX_BYTES + 1)
    if len(value) > BACKUP_SYMLINK_MAX_BYTES:
        raise ValueError("backup symlink target is too large")
    result = (len(value), hashlib.sha256(value).hexdigest())
    parent_descriptor = ledger.open_directory(parent, create=True)
    try:
        identity = ledger.create_owned_symlink(
            parent, name, value, entry["size"], entry["sha256"],
            parent_descriptor)
        current = os.readlink(
            os.fsencode(name), dir_fd=parent_descriptor)
        named_after = os.stat(
            name, dir_fd=parent_descriptor, follow_symlinks=False)
        if (current != value
                or _stat_identity(named_after) != identity
                or not stat.S_ISLNK(named_after.st_mode)):
            raise ValueError("restored symlink changed during restore")
        return result
    finally:
        os.close(parent_descriptor)


def _restore_live_store_roots() -> tuple[Path, ...]:
    """Provider-owned roots where restored copies must never be written."""
    home = Path.home().expanduser().absolute()
    try:
        home = home.resolve(strict=True)
    except OSError:
        # The lexical roots still catch the ordinary HOME spelling. Any
        # existing symlink spelling is also considered below when possible.
        pass
    return (
        home / ".claude",
        home / ".codex",
        _claude_desktop_root(home),
    )


def _restore_path_key(path: Path) -> str:
    """macOS store spelling key; its default volumes ignore ASCII case."""
    return os.path.normpath(str(path)).casefold()


def _restore_spelling_is_under(path: Path, root: Path) -> bool:
    path_key = _restore_path_key(path)
    root_key = _restore_path_key(root).rstrip("/") or "/"
    return (path_key == root_key
            or (root_key == "/" and path_key.startswith("/"))
            or path_key.startswith(root_key + "/"))


def _restore_directory_identity(path: Path) -> Optional[tuple[int, int]]:
    try:
        descriptor = _open_directory_nofollow(path)
    except OSError:
        return None
    try:
        info = os.fstat(descriptor)
        return _stat_identity(info) if stat.S_ISDIR(info.st_mode) else None
    finally:
        os.close(descriptor)


def _restore_ancestor_identities(path: Path) -> set[tuple[int, int]]:
    identities: set[tuple[int, int]] = set()
    current = path
    while True:
        identity = _restore_directory_identity(current)
        if identity is not None:
            identities.add(identity)
        if current.parent == current:
            break
        current = current.parent
    return identities


def _reject_live_restore_destination(destination: Path) -> None:
    """Keep a verified copy from becoming live provider state by placement."""
    destination_candidates = [destination]
    try:
        os.lstat(destination)
    except FileNotFoundError:
        pass
    except OSError:
        # The restore ledger will reject any existing/unreadable leaf without
        # following it. There is no safely resolved alias to compare here.
        pass
    else:
        try:
            resolved_destination = destination.resolve(strict=True)
        except OSError:
            resolved_destination = None
        if (resolved_destination is not None
                and resolved_destination not in destination_candidates):
            destination_candidates.append(resolved_destination)

    root_candidates: list[Path] = []
    root_identities: set[tuple[int, int]] = set()
    for root in _restore_live_store_roots():
        candidate = root.expanduser().absolute()
        root_candidates.append(candidate)
        try:
            resolved = root.resolve(strict=False)
        except OSError:
            resolved = None
        if resolved is not None and resolved not in root_candidates:
            root_candidates.append(resolved)
        for root_path in (candidate, resolved):
            if root_path is None:
                continue
            identity = _restore_directory_identity(root_path)
            if identity is not None:
                root_identities.add(identity)

    spelling_match = any(
        _restore_spelling_is_under(path, root)
        for path in destination_candidates
        for root in root_candidates
    )
    # Identity catches aliases whose spelling bears no resemblance to the
    # provider root. Case folding catches `.CLAUDE` before a not-yet-existing
    # leaf has an inode, which is required on default case-insensitive APFS.
    identity_match = bool(root_identities.intersection(
        identity
        for path in destination_candidates
        for identity in _restore_ancestor_identities(path)
    ))
    if spelling_match or identity_match:
        raise ValueError(
            "restore destination must be outside live AI session stores")


def _restore_json_identity(value: Any) -> Optional[tuple[int, int]]:
    if (not isinstance(value, list) or len(value) != 2
            or any(type(item) is not int or item < 0 for item in value)):
        return None
    return (value[0], value[1])


def _restore_pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _recover_one_restore_ledger(
        parent: Path, parent_descriptor: int, ledger_name: str) -> bool:
    """Recover one fully journaled dead restore; ambiguity is left untouched."""
    guard_descriptor = -1
    journal_descriptor = -1
    root_descriptor = -1
    ledger: Optional[_RestoreLedger] = None
    try:
        guard_descriptor = os.open(
            ledger_name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=parent_descriptor,
        )
        guard_info = os.fstat(guard_descriptor)
        if (not stat.S_ISDIR(guard_info.st_mode)
                or guard_info.st_uid != os.getuid()
                or guard_info.st_mode & 0o077):
            return False
        names = os.listdir(guard_descriptor)
        # Private state can contain one guard per payload plus the journal and
        # `.restore-root`; after publication only the latter moves away.
        if len(names) > BACKUP_MAX_FILES + 2:
            return False
        try:
            journal_descriptor = os.open(
                RESTORE_JOURNAL_NAME,
                os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=guard_descriptor,
            )
        except FileNotFoundError:
            # Before the journal is created, the only possible operation-owned
            # object is an empty staging root inside this private ledger. It has
            # never been published, so removing that empty object cannot touch
            # a user-selected destination.
            legacy_match = RESTORE_LEGACY_LEDGER_PATTERN.fullmatch(ledger_name)
            # A legacy random ledger carries the creating PID, so an empty
            # pre-journal crash can be distinguished from a live creator. The
            # deterministic v3 name deliberately contains no PID. Without a
            # durable journal lock there is no ownership proof, so v3 fails
            # closed and leaves the private objects for manual inspection.
            if legacy_match is None:
                return False
            pid = int(legacy_match.group("pid"))
            if _restore_pid_is_alive(pid) or set(names) - {".restore-root"}:
                return False
            if ".restore-root" in names:
                staging_fd = os.open(
                    ".restore-root",
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                    | os.O_CLOEXEC,
                    dir_fd=guard_descriptor)
                try:
                    if os.listdir(staging_fd):
                        return False
                finally:
                    os.close(staging_fd)
                os.rmdir(".restore-root", dir_fd=guard_descriptor)
            os.rmdir(ledger_name, dir_fd=parent_descriptor)
            return True
        journal_info = os.fstat(journal_descriptor)
        if (not stat.S_ISREG(journal_info.st_mode)
                or journal_info.st_nlink != 1
                or journal_info.st_uid != os.getuid()
                or journal_info.st_mode & 0o077
                or journal_info.st_size > RESTORE_RECOVERY_MAX_JOURNAL_BYTES):
            return False
        try:
            fcntl.flock(
                journal_descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        raw_chunks: list[bytes] = []
        raw_size = 0
        while raw_size <= RESTORE_RECOVERY_MAX_JOURNAL_BYTES:
            chunk = os.read(journal_descriptor, min(
                65536,
                RESTORE_RECOVERY_MAX_JOURNAL_BYTES + 1 - raw_size))
            if not chunk:
                break
            raw_chunks.append(chunk)
            raw_size += len(chunk)
        if raw_size > RESTORE_RECOVERY_MAX_JOURNAL_BYTES:
            return False
        raw = b"".join(raw_chunks)
        first_newline = raw.find(b"\n")
        if first_newline < 0:
            return False
        try:
            header = json.loads(raw[:first_newline])
        except JSON_PARSE_ERRORS:
            return False
        if not isinstance(header, dict):
            return False
        parent_identity = _stat_identity(os.fstat(parent_descriptor))
        root_identity = _restore_json_identity(header.get("rootIdentity"))
        pid = header.get("pid")
        root_name = header.get("rootName")
        if (header.get("type") != "header"
                or header.get("schema") not in (2, 3)
                or type(pid) is not int
                or not isinstance(root_name, str)
                or not RESTORE_LEDGER_PATTERN.fullmatch(ledger_name)
                or _restore_json_identity(header.get("parentIdentity"))
                != parent_identity
                or root_identity is None
                or header.get("device") != guard_info.st_dev):
            return False
        root_name = _validated_leaf_name(root_name)
        legacy_name_valid = (
            header.get("schema") == 2
            and RESTORE_LEGACY_LEDGER_PATTERN.fullmatch(ledger_name) is not None
            and ledger_name.startswith(f".modore-restore-ledger-{pid}-")
        )
        target_name_valid = (
            header.get("schema") == 3
            and ledger_name == _restore_target_ledger_name(root_name)
        )
        if not (legacy_name_valid or target_name_valid):
            return False
        root_in_guard = False
        try:
            root_descriptor = os.open(
                root_name,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=parent_descriptor,
            )
        except FileNotFoundError:
            root_in_guard = True
            root_descriptor = os.open(
                ".restore-root",
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=guard_descriptor,
            )
        root_info = os.fstat(root_descriptor)
        if (not stat.S_ISDIR(root_info.st_mode)
                or _stat_identity(root_info) != root_identity
                or root_info.st_dev != guard_info.st_dev):
            return False

        def remove_private_root_and_ledger(
                expected_directories: Optional[set[str]] = None) -> bool:
            """Remove a bounded, exact namespace from the private staging root."""
            if not root_in_guard:
                return False
            expected_directories = expected_directories or set()
            if len(expected_directories) > RESTORE_MAX_DIRECTORIES:
                return False
            for relative in expected_directories:
                _relative_components(relative)
            directory_identities: dict[str, tuple[int, int]] = {}

            def open_relative(relative: str) -> int:
                descriptor = os.dup(root_descriptor)
                try:
                    for component in (_relative_components(relative)
                                      if relative else ()):
                        child = os.open(
                            component,
                            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                            | os.O_CLOEXEC,
                            dir_fd=descriptor)
                        os.close(descriptor)
                        descriptor = child
                    return descriptor
                except BaseException:
                    os.close(descriptor)
                    raise

            # Preflight every directory before deleting anything. The root is
            # still hidden under the random 0700 ledger and payload extraction
            # cannot start before plan-commit, so an exact all-directory tree
            # is operation staging rather than user-visible output.
            pending = [""]
            while pending:
                relative = pending.pop()
                descriptor = open_relative(relative)
                try:
                    info = os.fstat(descriptor)
                    if (not stat.S_ISDIR(info.st_mode)
                            or info.st_uid != os.getuid()
                            or info.st_dev != guard_info.st_dev):
                        return False
                    if relative:
                        directory_identities[relative] = _stat_identity(info)
                    iterator = os.scandir(descriptor)
                    try:
                        for entry in iterator:
                            child_relative = (
                                f"{relative}/{entry.name}"
                                if relative else entry.name)
                            if (child_relative not in expected_directories
                                    or child_relative
                                    in directory_identities
                                    or len(directory_identities)
                                    >= len(expected_directories)):
                                return False
                            named = os.stat(
                                entry.name, dir_fd=descriptor,
                                follow_symlinks=False)
                            if (not stat.S_ISDIR(named.st_mode)
                                    or named.st_uid != os.getuid()
                                    or named.st_dev != guard_info.st_dev):
                                return False
                            directory_identities[child_relative] = (
                                _stat_identity(named))
                            pending.append(child_relative)
                    finally:
                        iterator.close()
                finally:
                    os.close(descriptor)
            for relative in sorted(
                    directory_identities,
                    key=lambda value: (value.count("/"), value),
                    reverse=True):
                parts = _relative_components(relative)
                parent_relative = "/".join(parts[:-1])
                parent_fd = open_relative(parent_relative)
                try:
                    named = os.stat(
                        parts[-1], dir_fd=parent_fd,
                        follow_symlinks=False)
                    if (not stat.S_ISDIR(named.st_mode)
                            or _stat_identity(named)
                            != directory_identities[relative]):
                        return False
                    os.rmdir(parts[-1], dir_fd=parent_fd)
                finally:
                    os.close(parent_fd)
            expected_guard_names = {
                RESTORE_JOURNAL_NAME,
                ".restore-root",
            }
            iterator = os.scandir(root_descriptor)
            try:
                if next(iterator, None) is not None:
                    return False
            finally:
                iterator.close()
            guard_names: set[str] = set()
            iterator = os.scandir(guard_descriptor)
            try:
                for index, entry in enumerate(iterator):
                    if index > len(expected_guard_names):
                        return False
                    guard_names.add(entry.name)
            finally:
                iterator.close()
            if guard_names != expected_guard_names:
                return False
            named_root = os.stat(
                ".restore-root", dir_fd=guard_descriptor,
                follow_symlinks=False)
            if (not stat.S_ISDIR(named_root.st_mode)
                    or _stat_identity(named_root) != root_identity):
                return False
            os.rmdir(".restore-root", dir_fd=guard_descriptor)
            _unlink_same_file_at(
                guard_descriptor, RESTORE_JOURNAL_NAME,
                _stat_identity(journal_info))
            iterator = os.scandir(guard_descriptor)
            try:
                if next(iterator, None) is not None:
                    return False
            finally:
                iterator.close()
            named_guard = os.stat(
                ledger_name, dir_fd=parent_descriptor,
                follow_symlinks=False)
            if (not stat.S_ISDIR(named_guard.st_mode)
                    or _stat_identity(named_guard)
                    != _stat_identity(guard_info)):
                return False
            os.rmdir(ledger_name, dir_fd=parent_descriptor)
            return True

        def intended_directories_before_plan_commit(
                body_records: list[dict],
                ) -> Optional[set[str]]:
            commits = [index for index, record in enumerate(body_records)
                       if record.get("type") == "intent-commit"]
            if len(commits) != 1:
                return None
            commit_index = commits[0]
            commit = body_records[commit_index]
            plans: list[dict] = []
            intents: set[str] = set()
            reading_intents = False
            for record in body_records[:commit_index]:
                record_type = record.get("type")
                if record_type == "directory-intent":
                    reading_intents = True
                    relative = record.get("path")
                    parent_relative = record.get("parent")
                    name = record.get("name")
                    if (not isinstance(relative, str) or not relative
                            or not isinstance(parent_relative, str)
                            or not isinstance(name, str)
                            or relative in intents):
                        return None
                    parts = _relative_components(relative)
                    if (parent_relative != "/".join(parts[:-1])
                            or name != _validated_leaf_name(parts[-1])):
                        return None
                    intents.add(relative)
                    continue
                if record_type != "plan" or reading_intents:
                    return None
                parent_relative = record.get("parent")
                name = record.get("name")
                guard_name = record.get("guard")
                if (not isinstance(parent_relative, str)
                        or not isinstance(name, str)
                        or guard_name != f"{len(plans):08x}"):
                    return None
                if parent_relative:
                    _relative_components(parent_relative)
                _validated_leaf_name(name)
                plans.append(record)
                if len(plans) > BACKUP_MAX_FILES:
                    return None
            planned: set[str] = set()
            for plan in plans:
                parent_relative = plan["parent"]
                if parent_relative:
                    parts = PurePosixPath(parent_relative).parts
                    planned.update(
                        "/".join(parts[:index])
                        for index in range(1, len(parts) + 1))
            if (commit.get("plans") != len(plans)
                    or commit.get("directories") != len(intents)
                    or intents != planned):
                return None
            return intents

        # The header is fsynced separately. If SIGKILL tears the later batched
        # plan write, payload creation has not begun, so the exact pinned empty
        # root can be removed without interpreting an incomplete plan. This
        # prevents an empty destination from permanently blocking the retry.
        plan_raw = raw[first_newline + 1:]
        raw_lines = plan_raw.split(b"\n")
        if raw_lines and raw_lines[-1] == b"":
            raw_lines.pop()
        elif raw_lines:
            # Ignore only the final torn append. Whether the durable prefix is
            # actionable is decided by explicit intent/plan/release commits.
            raw_lines.pop()
        plan_records: list[dict] = []
        malformed_after_commit = False
        for line in raw_lines:
            try:
                record = json.loads(line)
            except JSON_PARSE_ERRORS:
                malformed_after_commit = any(
                    item.get("type") == "plan-commit"
                    for item in plan_records)
                break
            if not isinstance(record, dict):
                malformed_after_commit = any(
                    item.get("type") == "plan-commit"
                    for item in plan_records)
                break
            plan_records.append(record)
        records = [header, *plan_records]
        if (len(records) > (2 * BACKUP_MAX_FILES
                            + 2 * RESTORE_MAX_DIRECTORIES + 5)
                or any(not isinstance(record, dict) for record in records)):
            return False
        body = records[1:]
        commit_indexes = [
            index for index, record in enumerate(body)
            if record.get("type") == "plan-commit"
        ]
        if len(commit_indexes) != 1:
            # A newline-terminated prefix is not a committed plan. The first
            # fsynced intent commit precedes every mkdir, so recovery either
            # proves the exact private directory namespace or requires an
            # empty root. Payload extraction has not started in either case.
            intended = intended_directories_before_plan_commit(body)
            if intended is not None:
                return remove_private_root_and_ledger(intended)
            return remove_private_root_and_ledger() if root_in_guard else False
        commit_index = commit_indexes[0]
        plan_section = body[:commit_index]
        plan_commit = body[commit_index]
        intended_directories = intended_directories_before_plan_commit(
            plan_section)
        if intended_directories is None:
            return False
        release_section = body[commit_index + 1:]
        release_identities: dict[int, tuple[int, int]] = {}
        release_committed = False
        if release_section:
            if (release_section[-1].get("type") != "release-commit"
                    or malformed_after_commit):
                # Publication happens only after release-commit fsync. While
                # the root remains private, a torn release prefix adds no new
                # ownership fact and all hard-link guards still prove every
                # payload; ignore the prefix and recover from the committed
                # plan. A public root without the commit remains fail-closed.
                if not root_in_guard:
                    return False
                release_section = []
        if release_section:
            release_commit = release_section[-1]
            release_rows = release_section[:-1]
            for record in release_rows:
                ordinal = record.get("ordinal")
                identity = _restore_json_identity(record.get("identity"))
                if (record.get("type") != "release"
                        or type(ordinal) is not int or ordinal < 0
                        or identity is None
                        or ordinal in release_identities):
                    return False
                release_identities[ordinal] = identity
            if (release_commit.get("entries") != len(release_rows)
                    or set(release_identities) != set(range(len(release_rows)))):
                return False
            release_committed = True
        if not root_in_guard and not release_committed:
            # New schema never publishes before the release identity set is
            # durable. A public root without it is ambiguous and untouched.
            return False

        directories: dict[str, tuple[tuple[int, int], str, str]] = {}
        owned: list[_RestoreOwnedEntry] = []
        expected_names = {
            RESTORE_JOURNAL_NAME,
            *({".restore-root"} if root_in_guard else set()),
        }
        planned_directories: set[str] = set()
        plans: list[dict] = []
        directory_proofs: dict[
            str, tuple[
                tuple[int, int],
                str,
                str,
            ],
        ] = {}
        reading_directories = False
        intent_commit_seen = False
        for record in plan_section:
            record_type = record.get("type")
            if record_type == "directory-intent":
                if reading_directories:
                    return False
                continue
            if record_type == "intent-commit":
                if intent_commit_seen or reading_directories:
                    return False
                intent_commit_seen = True
                continue
            if record_type == "directory":
                if not intent_commit_seen:
                    return False
                reading_directories = True
                relative = record.get("path")
                parent_relative = record.get("parent")
                name = record.get("name")
                identity = _restore_json_identity(record.get("identity"))
                if (not isinstance(relative, str) or not relative
                        or not isinstance(parent_relative, str)
                        or not isinstance(name, str)
                        or identity is None
                        or relative in directory_proofs):
                    return False
                parts = _relative_components(relative)
                expected_parent = "/".join(parts[:-1])
                expected_name = _validated_leaf_name(parts[-1])
                if (parent_relative != expected_parent
                        or name != expected_name):
                    return False
                directory_proofs[relative] = (
                    identity, parent_relative, expected_name)
                continue
            parent_relative = record.get("parent")
            name = record.get("name")
            if (record_type != "plan" or intent_commit_seen
                    or reading_directories
                    or not isinstance(parent_relative, str)
                    or not isinstance(name, str)):
                return False
            if parent_relative:
                _relative_components(parent_relative)
                parts = PurePosixPath(parent_relative).parts
                planned_directories.update(
                    "/".join(parts[:index])
                    for index in range(1, len(parts) + 1))
            name = _validated_leaf_name(name)
            if len(plans) >= BACKUP_MAX_FILES:
                return False
            kind = record.get("kind")
            size = record.get("size")
            digest = record.get("digest")
            guard_name = record.get("guard")
            if (kind not in ("file", "symlink")
                    or type(size) is not int or size < 0
                    or not isinstance(digest, str)
                    or re.fullmatch(r"[0-9a-f]{64}", digest) is None
                    or not isinstance(guard_name, str)
                    or guard_name != f"{len(plans):08x}"):
                return False
            plans.append({
                "parent": parent_relative,
                "name": name,
                "kind": kind,
                "size": size,
                "digest": digest,
                "guard": guard_name,
            })

        if (plan_commit.get("plans") != len(plans)
                or plan_commit.get("directories") != len(directory_proofs)
                or len(planned_directories) > RESTORE_MAX_DIRECTORIES
                or planned_directories != intended_directories
                or set(directory_proofs) != planned_directories):
            return False
        if release_committed and len(release_identities) != len(plans):
            return False
        for relative in sorted(
                planned_directories,
                key=lambda value: (value.count("/"), value)):
            identity, parent_relative, name = (
                directory_proofs[relative])
            parent_fd = os.dup(root_descriptor)
            try:
                for component in _relative_components(relative):
                    child_fd = os.open(
                        component,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                        | os.O_CLOEXEC,
                        dir_fd=parent_fd)
                    os.close(parent_fd)
                    parent_fd = child_fd
                info = os.fstat(parent_fd)
                if (not stat.S_ISDIR(info.st_mode)
                        or _stat_identity(info) != identity):
                    return False
                directories[relative] = (
                    identity, parent_relative, name)
            finally:
                os.close(parent_fd)

        def visible_stat(
                parent_relative: str, name: str,
                ) -> Optional[os.stat_result]:
            parent_fd = os.dup(root_descriptor)
            try:
                for component in _relative_components(parent_relative) \
                        if parent_relative else ():
                    child_fd = os.open(
                        component,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                        | os.O_CLOEXEC,
                        dir_fd=parent_fd)
                    os.close(parent_fd)
                    parent_fd = child_fd
                try:
                    visible = os.stat(
                        name, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    return None
                return visible
            finally:
                os.close(parent_fd)

        seen_guards: set[str] = set()
        for ordinal, plan in enumerate(plans):
            parent_relative = plan["parent"]
            name = plan["name"]
            kind = plan["kind"]
            size = plan["size"]
            digest = plan["digest"]
            guard_name = plan["guard"]
            if guard_name is not None:
                if (re.fullmatch(r"[0-9a-f]{8}", guard_name) is None
                        or guard_name in seen_guards):
                    return False
                seen_guards.add(guard_name)
                try:
                    guarded = os.stat(
                        guard_name, dir_fd=guard_descriptor,
                        follow_symlinks=False)
                except FileNotFoundError:
                    guarded = None
                if guarded is None:
                    visible = visible_stat(parent_relative, name)
                    if visible is None and root_in_guard:
                        continue
                    # Once a published payload loses its hard-link guard, the
                    # journal no longer proves its complete metadata identity.
                    # dev+ino and payload bytes cannot distinguish an
                    # operation-owned entry from a same-user chmod/ACL/xattr
                    # change (and inode reuse is possible). Leave the visible
                    # tree and ledger untouched instead of adopting it for
                    # deletion. A missing private payload is safe to skip
                    # because it was never published.
                    return False
                expected_kind = (stat.S_ISLNK(guarded.st_mode)
                                 if kind == "symlink"
                                 else stat.S_ISREG(guarded.st_mode))
                if not expected_kind:
                    return False
                identity = _stat_identity(guarded)
                if (release_committed
                        and release_identities.get(ordinal) != identity):
                    return False
                visible = visible_stat(parent_relative, name)
                if (visible is not None
                        and _stat_identity(visible) != identity):
                    return False
                if not root_in_guard and visible is None:
                    return False
                if kind == "symlink":
                    guard_value = os.fsencode(os.readlink(
                        guard_name, dir_fd=guard_descriptor))
                    if (len(guard_value) != size
                            or hashlib.sha256(guard_value).hexdigest()
                            != digest):
                        return False
                expected_names.add(guard_name)
                owned.append(_RestoreOwnedEntry(
                    parent_relative, name, kind, identity, size, digest,
                    guard_name))
                continue
        if set(names) != expected_names:
            return False

        ledger = _RestoreLedger(parent, parent_descriptor, root_name)
        ledger.root_descriptor = os.dup(root_descriptor)
        ledger.root_identity = root_identity
        ledger.root_published = not root_in_guard
        ledger.plan_committed = True
        ledger.release_committed = release_committed
        ledger.device = root_info.st_dev
        ledger.guard_name = ledger_name
        ledger.guard_descriptor = os.dup(guard_descriptor)
        ledger.guard_identity = _stat_identity(guard_info)
        ledger.journal_descriptor = os.dup(journal_descriptor)
        ledger.journal_identity = _stat_identity(journal_info)
        ledger.directories = directories
        ledger.owned = owned
        ledger.cleanup()
        try:
            visible_after = os.stat(
                root_name, dir_fd=parent_descriptor,
                follow_symlinks=False)
        except FileNotFoundError:
            recovered = True
        else:
            recovered = _stat_identity(visible_after) != root_identity
        return recovered
    except (OSError, ValueError, UnicodeError, RecursionError):
        return False
    finally:
        if ledger is not None:
            ledger.close()
        for descriptor in (
                root_descriptor, journal_descriptor, guard_descriptor):
            if descriptor >= 0:
                try:
                    os.close(descriptor)
                except OSError:
                    pass


def _recover_stale_restore_ledgers_bounded(
        parent: Path, parent_descriptor: int,
        ) -> tuple[int, bool]:
    """Run one bounded best-effort sweep for unrelated/legacy ledgers.

    This sweep deliberately has no cross-process cursor: a numeric readdir
    offset is not stable after close/reopen or namespace mutation. Recovery of
    the requested destination is an exact deterministic lookup performed by
    ``restore_session_backup`` and therefore never depends on this scan.
    """
    candidates: list[str] = []
    parent_entry_cap = max(1, int(RESTORE_RECOVERY_MAX_PARENT_ENTRIES))
    ledger_cap = max(1, int(RESTORE_RECOVERY_MAX_LEDGERS))
    try:
        iterator = os.scandir(parent_descriptor)
    except OSError:
        return (0, True)
    examined = 0
    incomplete = False
    try:
        for entry in iterator:
            name = entry.name
            is_ledger = RESTORE_LEDGER_PATTERN.fullmatch(name) is not None
            if (examined >= parent_entry_cap
                    or (is_ledger
                        and len(candidates)
                        >= ledger_cap)):
                incomplete = True
                break
            examined += 1
            if is_ledger:
                candidates.append(name)
    except OSError:
        incomplete = True
    finally:
        iterator.close()
    recovered = 0
    for name in sorted(candidates):
        recovered += _recover_one_restore_ledger(
            parent, parent_descriptor, name)
    return (recovered, incomplete)


def _recover_stale_restore_ledgers(
        parent: Path, parent_descriptor: int) -> int:
    """Compatibility count for one bounded stale-restore recovery page."""
    return _recover_stale_restore_ledgers_bounded(
        parent, parent_descriptor)[0]


def restore_session_backup(archive: Path, destination: Path) -> dict:
    archive = archive.expanduser().absolute()
    parent = destination.expanduser().absolute().parent.resolve(strict=True)
    destination_name = _validated_leaf_name(destination.name)
    destination = parent / destination_name
    _reject_live_restore_destination(destination)
    parent_descriptor = _open_directory_nofollow(parent)
    try:
        # Current-target recovery is one exact lookup and remains reliable
        # across independent CLI processes even in a directory with millions
        # of unrelated names. The parent scan below is only opportunistic
        # cleanup and never gates this requested destination.
        target_ledger = _restore_target_ledger_name(destination_name)
        recovered_ledgers = int(_recover_one_restore_ledger(
            parent, parent_descriptor, target_ledger))
        swept_ledgers, recovery_incomplete = (
            _recover_stale_restore_ledgers_bounded(
                parent, parent_descriptor))
        recovered_ledgers += swept_ledgers
        ledger = _RestoreLedger(
            parent, parent_descriptor, destination_name)
    finally:
        os.close(parent_descriptor)
    # Validate all entries before creating anything. Keep the same ZIP open
    # for verification and extraction; do not reopen a path another process
    # could swap after validation.
    state = {"completed": False}

    def cleanup() -> None:
        if not state["completed"]:
            ledger.cleanup()

    previous_sigterm = _install_sigterm_cleanup(cleanup)
    try:
        with _open_backup_bundle(archive) as bundle:
            manifest = _backup_verify_open(bundle)
            ledger.create_root()
            # A link is never allowed to become a parent of a later output.
            # Extract every regular file first, then create leaf links only.
            ordered = sorted(
                manifest["files"],
                key=lambda entry: entry.get("kind") == "symlink",
            )
            ledger.install_recovery_plan(ordered)
            for entry in ordered:
                result = (
                    _restore_symlink(bundle, entry, ledger)
                    if entry.get("kind") == "symlink"
                    else _restore_regular(bundle, entry, ledger)
                )
                if result != (entry["size"], entry["sha256"]):
                    raise ValueError("backup changed during restore")
            ledger.validate_all()
            result = _backup_result(archive, manifest, destination)
            result["staleRecovery"] = {
                "recovered": recovered_ledgers,
                "incomplete": recovery_incomplete,
            }
        # The archive context validates its held inode on exit. Publish a
        # success state only after that final validation has completed. The
        # release identities are fsynced while the root is still private;
        # only then is the whole verified tree published in one exclusive
        # rename, so no partial payload ever appears at the destination.
        ledger.commit_release()
        ledger.publish_root()
        ledger.release_guards()
        state["completed"] = True
        return result
    finally:
        with _blocked_sigterm():
            try:
                cleanup()
            finally:
                ledger.close()
                _restore_sigterm_handler(previous_sigterm)

SEARCH_DEFAULT_LIMIT = 200
SEARCH_MATCHES_PER_SESSION = 3
SEARCH_SNIPPET_CHARS = 240
SEARCH_DEFAULT_BUDGET_SECONDS = 60.0
SESSION_CONTENT_ISOLATION_MAX_BYTES = 4 * 1024 * 1024


def _content_sessions_and_coverage(session_index: dict) -> tuple[list[dict], bool]:
    """Conversation rows and discovery coverage relevant to content reads.

    Editor workspace state belongs in the session browser because it is local
    state a user may lose, but it is not a transcript.  Trying to open its
    directory as a conversation inflated the denominator and converted a
    complete content sweep into an unreadable one.  The editor-only stores
    must likewise not invalidate conversation discovery coverage.
    """
    sessions = [
        session for session in session_index["sessions"]
        if session.get("kind") == "session"
    ]
    workspace_state_stores = {tool for tool, _ in VSCODE_FORKS}
    # Workspace reachability affects browser metadata, not whether every
    # discovered conversation body was searched.
    workspace_state_stores.add(WORKSPACE_PATHS_STORE)
    relevant_stores = [
        store for store in session_index["coverage"]["stores"]
        if store.get("store") not in workspace_state_stores
    ]
    complete = all(
        store.get("status") in ("ok", "missing")
        and int(store.get("unrecognized", 0)) == 0
        for store in relevant_stores
    )
    return (sessions, complete)


def _session_artifact_sources(session: dict) -> list[str]:
    sources = session.get("artifactSources")
    if isinstance(sources, list):
        valid = [source for source in sources
                 if isinstance(source, str) and source]
        if valid:
            return valid
    source = session.get("source")
    return [source] if isinstance(source, str) and source else []


def _isolated_content_json(deadline: float, producer: Callable[[], dict]
                           ) -> tuple[Optional[dict], str]:
    """Run one transcript reader behind a hard process deadline."""
    if time.monotonic() >= deadline:
        return (None, "time")
    try:
        read_descriptor, write_descriptor = os.pipe()
        pid = os.fork()
    except OSError:
        for descriptor in (locals().get("read_descriptor", -1),
                           locals().get("write_descriptor", -1)):
            if descriptor >= 0:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
        return (None, "unreadable")
    if pid == 0:
        try:
            os.close(read_descriptor)
            encoded = json.dumps(
                producer(), ensure_ascii=True,
                separators=(",", ":")).encode("utf-8")
            if len(encoded) <= SESSION_CONTENT_ISOLATION_MAX_BYTES:
                offset = 0
                while offset < len(encoded):
                    offset += os.write(write_descriptor, encoded[offset:])
        except BaseException:
            pass
        finally:
            try:
                os.close(write_descriptor)
            except OSError:
                pass
        os._exit(0)

    if not _prepare_isolated_reader(
            read_descriptor, write_descriptor, pid):
        return (None, "unreadable")
    chunks: list[bytes] = []
    total = 0
    eof = reaped = success = oversized = False
    try:
        while time.monotonic() < deadline and not (eof and reaped):
            # EOF means the owned child has closed its result pipe and is
            # exiting. Waiting another 50 ms here for every transcript made a
            # large search spend seconds doing no I/O. Keep exit reaping
            # bounded, with a short poll only after all output has arrived.
            poll_seconds = 0.001 if eof else 0.05
            ready = select.select(
                [read_descriptor] if not eof else [], [], [],
                min(poll_seconds, max(0.0, deadline - time.monotonic())))[0]
            if ready:
                try:
                    chunk = os.read(read_descriptor, 65536)
                except BlockingIOError:
                    chunk = None
                if chunk == b"":
                    eof = True
                elif chunk:
                    total += len(chunk)
                    oversized = (oversized
                                 or total > SESSION_CONTENT_ISOLATION_MAX_BYTES)
                    if not oversized:
                        chunks.append(chunk)
            if not reaped:
                try:
                    waited, wait_status = os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    waited, wait_status = pid, None
                if waited == pid:
                    reaped = True
                    success = (wait_status is not None
                               and os.WIFEXITED(wait_status)
                               and os.WEXITSTATUS(wait_status) == 0)
        if not reaped:
            if not _terminate_worktree_worker(pid):
                return (None, "worker-leaked")
            reaped = True
        if not (eof and success) or oversized:
            return (None, "time" if time.monotonic() >= deadline
                    else "unreadable")
        try:
            payload = json.loads(b"".join(chunks).decode("utf-8"))
        except JSON_PARSE_ERRORS:
            return (None, "unreadable")
        return ((payload, "ok") if isinstance(payload, dict)
                else (None, "unreadable"))
    finally:
        try:
            os.close(read_descriptor)
        except OSError:
            pass


def _search_one_session_isolated(
        source: Path, needle: str, *, raw: bool, home: Path,
        deadline: float,
        ) -> tuple[list[dict], str, int]:
    payload, worker_status = _isolated_content_json(
        deadline,
        lambda: dict(zip(
            ("hits", "status", "omitted"),
            _search_one_session_bounded(
                source, needle, raw=raw, home=home, deadline=deadline))),
    )
    if payload is None:
        return ([], worker_status, 0)
    hits = payload.get("hits")
    status = payload.get("status")
    omitted = payload.get("omitted")
    if (not isinstance(hits, list) or not isinstance(status, str)
            or type(omitted) is not int or omitted < 0):
        return ([], "unreadable", 0)
    return (hits, status, omitted)


SEARCH_ARTIFACTS_PER_WORKER = 128


def _new_search_index(home: Path):
    """Load only the sibling module (or the Mac app's pinned module)."""
    try:
        module = sys.modules.get("session_search_index")
        if module is None:
            path = Path(__file__).absolute().with_name("session_search_index.py")
            if path.is_symlink() or not path.is_file():
                return None
            spec = importlib.util.spec_from_file_location("session_search_index", path)
            if spec is None or spec.loader is None:
                return None
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
        index = module.SearchIndex(home)
        if not index.available:
            index.close()
            return None
        return index
    except (ImportError, OSError, ValueError, AttributeError):
        return None


def _search_stat_fingerprint(info: os.stat_result) -> tuple:
    return (info.st_dev, info.st_ino, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def _search_index_signature(source: Path, home: Path) -> Optional[tuple]:
    descriptor, _, status = _open_claude_desktop_primary(source, home)
    if status == "not-desktop":
        descriptor, _, status = _open_regular_nofollow(source)
    if descriptor is None or status != "ok":
        return None
    try:
        info = os.fstat(descriptor)
        return _search_stat_fingerprint(info)
    finally:
        os.close(descriptor)


def _search_index_text(turns, maximum_bytes: int = 32 * 1024 * 1024) -> Optional[str]:
    # Oversized files remain searchable through the original reader. Do not
    # allocate another complete body just to learn that the cache rejects it.
    if sum(len(turn.text) + 1 for turn in turns) > maximum_bytes:
        return None
    chunks = []
    size = 0
    for turn in turns:
        chunk = " ".join(turn.text.split()).casefold()
        try:
            size += len(chunk.encode("utf-8")) + 1
        except UnicodeError:
            return None
        if size > maximum_bytes:
            return None
        chunks.append(chunk)
    return "\n".join(chunks)


def _indexed_search_turns(source: Path, needle: str, home: Path,
                          deadline: Optional[float], index, metrics: dict):
    before = _search_index_signature(source, home)
    candidate = index.lookup(str(source), before, needle) if before else None
    if not index.available:
        metrics["unavailableArtifacts"] += 1
    if candidate is not None:
        metrics["reusedArtifacts"] += 1
    if candidate is False and before == _search_index_signature(source, home):
        metrics["skippedArtifacts"] += 1
        return [], "ok"
    metrics["sourceArtifactsRead"] += 1
    turns, status = visible_turns(source, home, deadline=deadline, full_content=True,
                                  expected_fingerprint=before)
    after = _search_index_signature(source, home)
    if before is not None and before != after:
        return [], "unreadable"
    if status == "ok" and before is not None and candidate is None:
        text = _search_index_text(turns)
        if text is not None and index.record(str(source), before, text):
            metrics["indexedArtifacts"] += 1
        if not index.available and not metrics["unavailableArtifacts"]:
            metrics["unavailableArtifacts"] += 1
    return turns, status


def _search_batch_isolated(
        sources: list[str], needle: str, *, raw: bool, home: Path,
        deadline: float, match_budget: int, first: bool,
        per_session_limit: Optional[int] = None,
        use_index: bool = False, index_metrics: Optional[dict] = None,
        ) -> list[tuple[list[dict], str, int]]:
    """Stream bounded artifact results from one owned reader process.

    Each row is committed to the pipe before opening the next source. A stuck
    later file cannot erase earlier hits. The child stops at the first hit or
    remaining match budget, so batching does not read past an explicit stop.
    Queries, full transcripts and results are not persisted. With use_index,
    completed stable artifacts update the shared private derived index.
    """
    if not sources:
        return []
    if time.monotonic() >= deadline:
        return [([], "time", 0)]
    try:
        read_descriptor, write_descriptor = os.pipe()
        pid = os.fork()
    except OSError:
        for descriptor in (locals().get("read_descriptor", -1),
                           locals().get("write_descriptor", -1)):
            if descriptor >= 0:
                os.close(descriptor)
        return [([], "unreadable", 0)]
    if pid == 0:
        index = None
        try:
            os.close(read_descriptor)
            if use_index:
                index = _new_search_index(home)
            emitted_hits = 0
            for source in sources:
                metrics = {"reusedArtifacts": 0, "skippedArtifacts": 0,
                           "sourceArtifactsRead": 0, "indexedArtifacts": 0,
                           "unavailableArtifacts": 0}
                extra = ({} if per_session_limit is None else
                         {"match_limit": per_session_limit})
                if use_index:
                    if index is not None:
                        extra.update(search_index=index, index_metrics=metrics)
                    else:
                        metrics["unavailableArtifacts"] = 1
                        metrics["sourceArtifactsRead"] = 1
                result = _search_one_session_bounded(
                    Path(source), needle, raw=raw, home=home, deadline=deadline,
                    **extra)
                wire_result = (*result, metrics) if use_index else result
                encoded = (json.dumps(wire_result, ensure_ascii=True,
                                      separators=(",", ":")) + "\n").encode("utf-8")
                if len(encoded) > SESSION_CONTENT_ISOLATION_MAX_BYTES:
                    break
                offset = 0
                while offset < len(encoded):
                    offset += os.write(write_descriptor, encoded[offset:])
                emitted_hits += len(result[0])
                if (result[1] == "time" or (first and emitted_hits)
                        or (match_budget > 0 and emitted_hits >= match_budget)):
                    break
        except BaseException:
            pass
        finally:
            if index is not None:
                index.close()
            os.close(write_descriptor)
        os._exit(0)

    if not _prepare_isolated_reader(read_descriptor, write_descriptor, pid):
        return [([], "unreadable", 0)]
    results: list[tuple[list[dict], str, int]] = []
    buffer = b""
    total = 0
    eof = reaped = success = False
    failure: Optional[str] = None
    try:
        while time.monotonic() < deadline and not (eof and reaped):
            ready = select.select(
                [read_descriptor] if not eof else [], [], [],
                min(0.001 if eof else 0.05,
                    max(0.0, deadline - time.monotonic())))[0]
            if ready:
                try:
                    chunk = os.read(read_descriptor, 65536)
                except BlockingIOError:
                    chunk = None
                if chunk == b"":
                    eof = True
                elif chunk:
                    total += len(chunk)
                    if total > SESSION_CONTENT_ISOLATION_MAX_BYTES:
                        failure = "unreadable"
                        break
                    buffer += chunk
                    while b"\n" in buffer:
                        line, buffer = buffer.split(b"\n", 1)
                        try:
                            row = json.loads(line)
                        except JSON_PARSE_ERRORS:
                            failure = "unreadable"
                            break
                        if (not isinstance(row, list) or len(row) != (4 if use_index else 3)
                                or not isinstance(row[0], list)
                                or not all(isinstance(hit, dict) for hit in row[0])
                                or not isinstance(row[1], str)
                                or type(row[2]) is not int or row[2] < 0
                                or len(results) >= len(sources)):
                            failure = "unreadable"
                            break
                        if use_index:
                            keys = ("reusedArtifacts", "skippedArtifacts", "sourceArtifactsRead",
                                    "indexedArtifacts", "unavailableArtifacts")
                            if (not isinstance(row[3], dict) or any(
                                    type(row[3].get(key)) is not int or row[3][key] < 0 for key in keys)):
                                failure = "unreadable"
                                break
                            if index_metrics is not None:
                                for key in keys:
                                    index_metrics[key] += row[3][key]
                        results.append((row[0], row[1], row[2]))
                    if failure:
                        break
            if not reaped:
                try:
                    waited, wait_status = os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    waited, wait_status = pid, None
                if waited == pid:
                    reaped = True
                    success = (wait_status is not None
                               and os.WIFEXITED(wait_status)
                               and os.WEXITSTATUS(wait_status) == 0)
        if not reaped:
            if not _terminate_worktree_worker(pid):
                failure = "worker-leaked"
            reaped = True
        hits = sum(len(row[0]) for row in results)
        expected_stop = (len(results) == len(sources)
                         or (results and results[-1][1] == "time")
                         or (first and hits > 0)
                         or (match_budget > 0 and hits >= match_budget))
        if failure is None and not (eof and success and expected_stop and not buffer):
            failure = "time" if time.monotonic() >= deadline else "unreadable"
        if failure:
            if len(results) < len(sources):
                results.append(([], failure, 0))
            elif results:
                found, _, omitted = results[-1]
                results[-1] = (found, failure, omitted)
        return results
    except BaseException:
        if not reaped:
            _terminate_worktree_worker(pid)
        raise
    finally:
        os.close(read_descriptor)


def _session_evidence_isolated(
        source: Path, needle: str, *, raw: bool, home: Path,
        deadline: float,
        ) -> tuple[list[dict], list[dict], str, dict]:
    def produce() -> dict:
        mentions, invocations, status, omissions = _session_evidence(
            source, needle, raw=raw, home=home, deadline=deadline)
        return {"mentions": mentions, "invocations": invocations,
                "status": status, "omissions": omissions}

    payload, worker_status = _isolated_content_json(deadline, produce)
    empty = {"mentions_at_least": 0, "invocations_at_least": 0}
    if payload is None:
        return ([], [], worker_status, empty)
    mentions = payload.get("mentions")
    invocations = payload.get("invocations")
    status = payload.get("status")
    omissions = payload.get("omissions")
    if (not isinstance(mentions, list) or not isinstance(invocations, list)
            or not isinstance(status, str) or not isinstance(omissions, dict)
            or any(type(omissions.get(key)) is not int
                   or omissions[key] < 0 for key in empty)):
        return ([], [], "unreadable", empty)
    return (mentions, invocations, status,
            {key: omissions[key] for key in empty})


def build_search(query: str, home: Path, *, raw: bool = False,
                 limit: int = SEARCH_DEFAULT_LIMIT,
                 first: bool = False,
                 budget_seconds: float = SEARCH_DEFAULT_BUDGET_SECONDS,
                 provider: Optional[str] = None, workspace: Optional[str] = None,
                 workspace_exact: Optional[str] = None,
                 exclude_workspace: tuple[str, ...] = (),
                 per_session_limit: Optional[int] = None,
                 use_index: bool = False) -> dict:
    """Find a phrase across every session on the machine.

    The one thing the owner kept leaving this app to do. Modore could
    already list 7,000 conversations and open any one by name, and had no
    way to answer "which of these was the one where I fixed this before" --
    so the answer came from `rg` in a terminal instead.

    A deliberate content read: the caller names what to look for, nothing
    is discovered on the app's own initiative, snippets are masked by
    default, and nothing here reaches a verdict. `report` stays
    metadata-only; this runs only when a person types a query. Deep bind's
    separate derived-evidence contract is documented at module level.

    Coverage is part of the answer, not a footnote. "No results" and "I
    could not finish looking" are different facts, and a search that
    quietly stops at a time budget while reporting nothing found is the
    same collapse this codebase keeps having to undo.
    """
    if workspace is not None and workspace_exact is not None:
        raise ValueError("choose --workspace or --workspace-exact, not both")
    started = time.monotonic()
    deadline = started + max(0.0, budget_seconds)
    needle = " ".join(query.split()).casefold()
    if not needle:
        return {"query": query, "matches": [], "scannedSessions": 0,
                "scannedArtifacts": 0, "totalSessions": 0,
                "totalArtifacts": 0, "unreadableSessions": 0,
                "leakedWorkerSessions": 0,
                "parseErrorSessions": 0,
                "truncatedSessions": 0,
                "matchesOmittedAtLeast": 0,
                "sessionsSkippedByLimit": 0,
                "coverage": "complete", "truncatedReason": None,
                "definitive": False, "evidenceKind": "conversation_mention",
                "masked": not raw}

    session_index = _build_sessions_isolated(home, deadline)
    sessions, discovery_complete = _content_sessions_and_coverage(
        session_index)
    discovered_sessions = len(sessions)
    provider_names = {"claude": "Claude", "codex": "Codex",
                      "claude-desktop": CLAUDE_DESKTOP_TOOL, "gemini": "Gemini"}
    if provider is not None and provider not in provider_names:
        raise ValueError("unsupported search provider")
    discovery_stores = session_index["coverage"]["stores"]
    if provider:
        sessions = [s for s in sessions if s["tool"] == provider_names[provider]]
        discovery_stores = [store for store in discovery_stores
                            if store.get("store") == provider_names[provider]]
        discovery_complete = bool(discovery_stores) and all(
            store.get("status") in ("ok", "missing")
            and int(store.get("unrecognized", 0)) == 0
            for store in discovery_stores)
    if workspace:
        sessions = [s for s in sessions
                    if workspace.casefold() in (s.get("workspace") or "").casefold()]
    if workspace_exact is not None:
        # Picker values name one recorded workspace. Do not resolve provider
        # paths or touch mounts, and do not include similarly named siblings.
        selected_workspace = os.path.normpath(workspace_exact)
        sessions = [s for s in sessions if s.get("workspace")
                    and os.path.normpath(s["workspace"]) == selected_workspace]
    if exclude_workspace:
        sessions = [s for s in sessions if not any(
            term.casefold() in (s.get("workspace") or "").casefold()
            for term in exclude_workspace)]
    matches: list[dict] = []
    index_metrics = {"enabled": use_index, "reusedArtifacts": 0,
                     "skippedArtifacts": 0, "sourceArtifactsRead": 0,
                     "indexedArtifacts": 0, "unavailableArtifacts": 0}
    match_ids: set[tuple] = set()
    scanned = unreadable = parse_errors = leaked_workers = truncated_sessions = 0
    scanned_artifacts = 0
    artifact_sources = [source for session in sessions
                        for source in _session_artifact_sources(session)]
    total_artifacts = len(artifact_sources)
    pending_results: list[tuple[list[dict], str, int]] = []
    matches_omitted_at_least = 0
    sessions_skipped_by_limit = 0
    truncated_reason: Optional[str] = (
        "time" if time.monotonic() >= deadline else None)

    for session in sessions:
        if len(matches) >= limit > 0:
            truncated_reason = "limit"
            break
        if not pending_results and time.monotonic() >= deadline:
            truncated_reason = "time"
            break
        session_unreadable = session_parse = session_leaked = session_truncated = False
        session_timed_out = False
        for artifact_source in _session_artifact_sources(session):
            fallback_occurrences: dict[tuple, int] = {}
            if not pending_results and time.monotonic() >= deadline:
                session_truncated = session_timed_out = True
                truncated_reason = "time"
                break
            if not pending_results:
                pending_results = _search_batch_isolated(
                    artifact_sources[scanned_artifacts:
                                     scanned_artifacts + SEARCH_ARTIFACTS_PER_WORKER],
                    needle, raw=raw, home=home, deadline=deadline,
                    match_budget=max(0, limit - len(matches)), first=first,
                    **({"use_index": True, "index_metrics": index_metrics} if use_index else {}),
                    **({} if per_session_limit is None else
                       {"per_session_limit": per_session_limit}))
            found, read_status, session_omitted = pending_results.pop(0)
            scanned_artifacts += 1
            if read_status == "time":
                session_truncated = session_timed_out = True
                truncated_reason = "time"
            elif read_status == "truncated":
                session_truncated = True
            elif read_status == "worker-leaked":
                session_unreadable = session_leaked = True
            elif read_status == "parse":
                session_parse = True
            elif read_status != "ok":
                session_unreadable = True
            if session_omitted:
                matches_omitted_at_least += session_omitted
                session_truncated = True
                if truncated_reason != "time":
                    truncated_reason = "limit"
            for hit in found:
                session_identity = session.get("sessionId") or session.get("source")
                identity = (
                    "event", session["tool"], session_identity,
                    hit["eventId"],
                ) if hit.get("eventId") else (
                    "fallback", session["tool"], session_identity,
                    hit.get("role"), hit.get("at"),
                    hit.get("_identity", hit.get("snippet")),
                )
                if not hit.get("eventId"):
                    # Replay fragments may repeat a turn, but a person can
                    # also say the same thing twice in one conversation.
                    # Match occurrences across artifacts, never snippets or
                    # separate positions inside a single artifact.
                    occurrence = fallback_occurrences.get(identity, 0)
                    fallback_occurrences[identity] = occurrence + 1
                    identity = (*identity, occurrence)
                if identity in match_ids:
                    continue
                match_ids.add(identity)
                if limit > 0 and len(matches) >= limit:
                    matches_omitted_at_least += 1
                    if truncated_reason != "time":
                        truncated_reason = "limit"
                    continue
                context = {
                    **{key: value for key, value in hit.items()
                       if key != "_identity"},
                    "tool": session["tool"],
                    "source": artifact_source,
                    "workspace": session["workspace"],
                    "lastActive": session["lastActive"],
                }
                if session.get("sessionId"):
                    context["sessionId"] = session["sessionId"]
                matches.append(context)
            if first and matches:
                truncated_reason = "first-match"
                break
            if session_timed_out or (limit > 0 and len(matches) >= limit):
                break
        scanned += 1
        unreadable += int(session_unreadable)
        parse_errors += int(session_parse)
        leaked_workers += int(session_leaked)
        truncated_sessions += int(session_truncated)
        if session_timed_out:
            break
        if first and matches:
            break
        if limit > 0 and len(matches) >= limit:
            sessions_skipped_by_limit = max(0, len(sessions) - scanned)
            if (scanned_artifacts < total_artifacts
                    or sessions_skipped_by_limit or matches_omitted_at_least):
                truncated_reason = "limit"
                break

    swept = (truncated_reason is None and scanned == len(sessions)
             and scanned_artifacts == total_artifacts
             and discovery_complete and truncated_sessions == 0
             and unreadable == 0 and parse_errors == 0)
    if truncated_reason is None:
        if truncated_sessions:
            truncated_reason = "content"
        elif not discovery_complete:
            truncated_reason = "discovery"
        elif unreadable:
            truncated_reason = "unreadable"
        elif parse_errors:
            truncated_reason = "parse"
    return {
        "query": query,
        # Newest first: the recent time you solved this is the one worth
        # reading, and the older ones are what "see all" is for.
        "matches": sorted(matches, key=lambda m: m["lastActive"], reverse=True),
        "scannedSessions": scanned,
        "scannedArtifacts": scanned_artifacts,
        "totalSessions": len(sessions),
        "discoveredSessions": discovered_sessions,
        "discoveryCoverage": {"complete": discovery_complete,
                              "stores": discovery_stores},
        "scope": {"provider": provider,
                  "workspace": workspace_exact if workspace_exact is not None else workspace,
                  "workspaceMatch": "exact" if workspace_exact is not None else "contains",
                  "excludeWorkspace": list(exclude_workspace)},
        "totalArtifacts": total_artifacts,
        "unreadableSessions": unreadable,
        "leakedWorkerSessions": leaked_workers,
        "parseErrorSessions": parse_errors,
        "truncatedSessions": truncated_sessions,
        "matchesOmittedAtLeast": matches_omitted_at_least,
        "sessionsSkippedByLimit": sessions_skipped_by_limit,
        # Did the sweep reach every session it knew about.
        "coverage": "complete" if swept else "truncated",
        "truncatedReason": truncated_reason,
        # Whether "no match" may be stated as a fact.
        #
        # Decided here rather than by each caller, because this is the
        # exact place `unknown` turns into `none` if anybody gets it
        # wrong: a sweep that visited every session but could not open 59
        # of them is a finished sweep and is not grounds for telling
        # someone the phrase never appears. The two failures are separate
        # -- stopping early, and being unable to read -- and either one
        # is enough to withhold the conclusion.
        "definitive": swept and unreadable == 0 and truncated_sessions == 0,
        # What kind of evidence a hit is. A phrase in a conversation is a
        # mention -- somebody said it. That it was ever run is a
        # different claim needing a different source, and collapsing the
        # two is how "81 occurrences" becomes "ran 81 times".
        "evidenceKind": "conversation_mention",
        "masked": not raw,
        "index": index_metrics,
    }


def build_search_page(query: str, home: Path, *, limit: int = 20,
                      offset: int = 0, **kwargs) -> dict:
    """Page matching turns, including those beyond the legacy three-hit preview.

    Offsets apply to the same query/scope on an unchanged corpus. No full
    transcript or query is persisted. A page reruns the bounded search, reusing
    the optional derived index, so a timeout is
    never presented as the end of the corpus or as a resumable checkpoint.
    """
    if not 1 <= limit <= 200 or not 0 <= offset <= 100000:
        raise ValueError("limit must be 1..200 and offset 0..100000")
    if kwargs.get("first") and offset:
        raise ValueError("--first cannot be combined with a nonzero --offset")
    cap = 1 if kwargs.get("first") else offset + limit + 1
    report = build_search(query, home, limit=cap,
                          per_session_limit=cap, **kwargs)
    matches = report["matches"]
    has_more = len(matches) > offset + limit
    report["matches"] = matches[offset:offset + limit]
    report["offset"] = offset
    report["nextOffset"] = offset + limit if has_more else None
    report["hasMore"] = (True if has_more else
                         False if report["coverage"] == "complete" else None)
    if has_more:
        report["coverage"] = "truncated"
        report["truncatedReason"] = "limit"
        report["definitive"] = False
    return report


def _search_probes(needle: str) -> tuple[tuple[str, ...], ...]:
    """Per-word alternatives a file must contain before it is worth decoding.

    One group per word in the phrase, and every group has to appear
    somewhere in the file. If the phrase is present then each of its
    words is, so requiring all of them cannot lose a match -- and it is
    far more selective than probing on a single word. Probing on the
    longest word alone picked "cache" out of "npm cache clean", which
    occurs in nearly every transcript, so nearly every session got fully
    decoded: 63s against 22s for the same corpus.

    Each group also carries the JSON-escaped spelling. A store written
    with `ensure_ascii` holds Korean as `\uc6a9\ub7c9`, where the literal
    word never appears -- without this the search is silently useless for
    most of what is on this machine.
    """
    groups: list[tuple[str, ...]] = []
    for word in needle.split() or [needle]:
        escaped = json.dumps(word, ensure_ascii=True)[1:-1].casefold()
        groups.append((word, escaped) if escaped != word else (word,))
    return tuple(groups)


# Match runs, not individual characters: the regular expression skips plain
# text in C and json.loads decodes consecutive escapes in C. A Python loop over
# every character used to spend the entire search budget on negative files.
_JSON_ESCAPE = r'\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})'
_JSON_ESCAPE_RUN = re.compile(
    _JSON_ESCAPE + r'(?:[^"\\\x00-\x1f]+|' + _JSON_ESCAPE + r')*')


def _json_text_projection(text: str) -> str:
    """Project escapes without a Python per-character walk over the corpus.

    This remains a conservative candidate gate, not a transcript parser. JSON
    punctuation is retained; only valid escape runs are decoded. Lone surrogate
    escapes can straddle I/O windows, so preserve them exactly as the existing
    bounded scanner does until an overlapping window contains the whole pair.
    """
    if "\\" not in text:
        return text

    def decode_run(match: re.Match) -> str:
        escaped = match.group(0)
        decoded = json.loads('"' + escaped + '"')
        try:
            decoded.encode("utf-8")
        except UnicodeEncodeError:
            return _project_incomplete_json_escapes(escaped)
        return decoded

    return _JSON_ESCAPE_RUN.sub(decode_run, text)


def _project_incomplete_json_escapes(text: str) -> str:
    """Project JSON escapes to their semantic characters without parsing.

    The raw search gate is allowed to over-admit a file, but it must never
    reject one whose decoded conversation contains the query. Searching the
    raw spelling alone breaks that rule for escaped slashes and for Unicode
    case-fold expansions (``Stra\\u00dfe`` semantically folds to ``strasse``).
    This small scanner interprets every valid JSON string escape while leaving
    surrounding JSON syntax in place. Invalid escapes are copied literally;
    the full parser remains the authority after this cheap necessary test.
    """
    simple = {
        '"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f",
        "n": "\n", "r": "\r", "t": "\t",
    }
    projected: list[str] = []
    position = 0
    length = len(text)
    while position < length:
        if text[position] != "\\" or position + 1 >= length:
            projected.append(text[position])
            position += 1
            continue
        marker = text[position + 1]
        if marker in simple:
            projected.append(simple[marker])
            position += 2
            continue
        if marker == "u" and position + 6 <= length:
            digits = text[position + 2:position + 6]
            try:
                first = int(digits, 16)
            except ValueError:
                first = -1
            if first >= 0:
                consumed = 6
                codepoint = first
                if (0xD800 <= first <= 0xDBFF
                        and position + 12 <= length
                        and text[position + 6:position + 8] == "\\u"):
                    try:
                        second = int(text[position + 8:position + 12], 16)
                    except ValueError:
                        second = -1
                    if 0xDC00 <= second <= 0xDFFF:
                        codepoint = (
                            0x10000 + ((first - 0xD800) << 10)
                            + (second - 0xDC00)
                        )
                        consumed = 12
                if not 0xD800 <= codepoint <= 0xDFFF:
                    projected.append(chr(codepoint))
                    position += consumed
                    continue
        # Keep malformed/incomplete escapes visible. A later overlapping
        # window will decode an escape that was merely split at a chunk edge.
        projected.append("\\")
        position += 1
    return "".join(projected)


def _file_might_contain_handle(
        handle, probes: tuple[tuple[str, ...], ...], *,
        maximum_bytes: Optional[int] = None,
        deadline: Optional[float] = None,
        ) -> tuple[bool, str]:
    if not probes:
        return (False, "ok")
    if maximum_bytes is None:
        maximum_bytes = SEARCH_PROBE_MAX_BYTES
    # A long literal Korean word is already a selective necessary condition.
    # Probe it once per window instead of scanning the same negative bytes for
    # every word of a sentence. The visible-turn matcher still checks the full
    # phrase, so an admitted candidate is never itself a search result.
    long_korean = [group for group in probes
                   if re.fullmatch(r"[\uac00-\ud7a3]{5,}", group[0])]
    if long_korean:
        probes = (max(long_korean, key=lambda group: len(group[0])),)
    outstanding = set(range(len(probes)))
    # Hangul syllables have no case variants. Without a JSON Unicode escape,
    # a required Hangul run must occur literally in UTF-8. Reject negative
    # windows in bytes before decoding/casefolding multi-gigabyte transcripts
    # (including base64 attachments). Escaped or mixed spellings still use the
    # full semantic gate below; this optimization must never lose a match.
    hangul_anchors = {}
    for position, group in enumerate(probes):
        runs = re.findall(r"[\uac00-\ud7a3]+", group[0])
        if runs:
            hangul_anchors[position] = max(runs, key=len).encode("utf-8")
    encoded_overlap = max(
        (len(probe.encode("utf-8")) for group in probes for probe in group),
        default=1,
    )
    # A semantic character can occupy twelve raw bytes as a JSON surrogate
    # pair. Retaining a raw window large enough for the longest probe means a
    # word crossing a read boundary is reconsidered whole after projection.
    semantic_overlap = max(
        (len(probe) for group in probes for probe in group), default=1,
    ) * 12 + 16
    overlap = max(encoded_overlap, semantic_overlap)
    carry = b""
    consumed = 0
    while consumed < maximum_bytes:
        if deadline is not None and time.monotonic() >= deadline:
            return (False, "time")
        chunk = handle.read(min(SEARCH_IO_CHUNK_BYTES, maximum_bytes - consumed))
        if not chunk:
            return (False, "ok")
        consumed += len(chunk)
        window = carry + chunk
        unicode_escaped = b"\\u" in window
        candidates = [position for position in outstanding
                      if position not in hangul_anchors or unicode_escaped
                      or hangul_anchors[position] in window]
        if not candidates:
            carry = window[-overlap:]
            continue
        text = window.decode("utf-8", errors="replace")
        folded = text.casefold()
        for position in candidates:
            if any(probe in folded for probe in probes[position]):
                outstanding.discard(position)
        # Raw positives may over-admit, which the visible-turn parser checks.
        # Only Unicode escapes can introduce letters absent from the raw text.
        # Simple JSON escapes introduce punctuation/control characters, so an
        # ordinary word cannot need them. Most transcripts contain many \n
        # escapes but no Unicode escapes; do not decode gigabytes of those
        # merely to establish that a normal word is absent.
        if outstanding and (unicode_escaped or any(
                any(character in probes[position][0]
                    for character in '\\"/\b\f\n\r\t')
                for position in outstanding)):
            projected = _json_text_projection(text).casefold()
            for position in tuple(outstanding):
                if any(probe in projected for probe in probes[position]):
                    outstanding.discard(position)
        if not outstanding:
            return (True, "ok")
        carry = window[-overlap:]
    return ((False, "truncated") if handle.read(1) else (False, "ok"))


def _file_might_contain(source: Path,
                        probes: tuple[tuple[str, ...], ...], *,
                        deadline: Optional[float] = None, full_content: bool = False) -> tuple[bool, str]:
    """`(worth_parsing, status)` from a bounded raw-byte scan.

    The cheap half of the search: a necessary condition, checked without
    decoding anything. Stops as soon as every word has been seen, so a
    file that matches early costs almost nothing.
    """
    if not probes:
        return (False, "ok")
    descriptor, before, status = _open_regular_nofollow(source)
    if descriptor is None or before is None:
        return (False, status)
    try:
        with os.fdopen(os.dup(descriptor), "rb") as handle:
            result = _file_might_contain_handle(
                handle, probes, deadline=deadline,
                maximum_bytes=sys.maxsize if full_content else None)
        after = os.fstat(descriptor)
        if _stat_signature(before) != _stat_signature(after):
            return (False, "unreadable")
        return result
    except OSError:
        return (False, "unreadable")
    finally:
        os.close(descriptor)


def _search_one_session_bounded(
        source: Path, needle: str, *, raw: bool,
        home: Optional[Path] = None, deadline: Optional[float] = None,
        match_limit: Optional[int] = None,
        search_index=None, index_metrics: Optional[dict] = None,
        ) -> tuple[list[dict], str, int]:
    """Matching turns in one transcript, and whether it could be read.

    Reads through `visible_turns`, so a hit is something a person could
    have seen in the viewer: Codex's doubled replies are collapsed and
    the harness's own instructions are not searchable content.
    """
    if search_index is not None and index_metrics is not None:
        if search_index.available:
            turns, read_status = _indexed_search_turns(
                source, needle, home or Path.home(), deadline, search_index, index_metrics)
            return _matching_search_turns(turns, read_status, needle, raw, home, match_limit)
        index_metrics["unavailableArtifacts"] += 1
        index_metrics["sourceArtifactsRead"] += 1
    desktop_descriptor, _, desktop_status = _open_claude_desktop_primary(
        source, home)
    if desktop_status != "not-desktop":
        if desktop_status != "ok" or desktop_descriptor is None:
            return ([], desktop_status, 0)
        try:
            before = os.fstat(desktop_descriptor)
            probes = _search_probes(needle)
            with os.fdopen(os.dup(desktop_descriptor), "rb") as handle:
                worth_parsing, probe_status = _file_might_contain_handle(
                    handle, probes, deadline=deadline,
                    maximum_bytes=sys.maxsize if match_limit is not None else None)
            if not worth_parsing:
                if _stat_signature(before) != _stat_signature(
                        os.fstat(desktop_descriptor)):
                    return ([], "unreadable", 0)
                return ([], probe_status, 0)
            os.lseek(desktop_descriptor, 0, os.SEEK_SET)
            with os.fdopen(os.dup(desktop_descriptor), "rb") as handle:
                (turns, decoded_any, truncated, timed_out,
                 parse_failed) = _read_jsonl_turns(
                    handle, deadline=deadline, **({"maximum_bytes": sys.maxsize,
                        "maximum_line_bytes": 16 * 1024 * 1024} if match_limit is not None else {}))
            after = os.fstat(desktop_descriptor)
            if (_stat_signature(before) != _stat_signature(after)
                    or (not decoded_any and before.st_size > 0)):
                return ([], "unreadable", 0)
            turns = _canonical_visible_turns(turns)
        except OSError:
            return ([], "unreadable", 0)
        finally:
            os.close(desktop_descriptor)
        read_status = (
            "time" if timed_out else "truncated" if truncated
            else "parse" if parse_failed else "ok")
    else:
        probes = _search_probes(needle)
        worth_parsing, probe_status = _file_might_contain(
            source, probes, deadline=deadline,
            **({"full_content": True} if match_limit is not None else {}))
        if probe_status not in ("ok", "truncated"):
            return ([], probe_status, 0)
        if not worth_parsing:
            return ([], probe_status, 0)
        turns, read_status = visible_turns(
            source, home, deadline=deadline,
            **({"full_content": True} if match_limit is not None else {}))
        if read_status not in ("ok", "truncated", "time", "parse"):
            return ([], read_status, 0)

    return _matching_search_turns(turns, read_status, needle, raw, home, match_limit)


def _matching_search_turns(turns, read_status: str, needle: str, raw: bool,
                           home: Optional[Path], match_limit: Optional[int]):
    mask_home = home or Path.home()

    hits: list[dict] = []
    omitted_at_least = 0
    for position, turn in enumerate(turns):
        # Confirm against the normalised turn, not the raw bytes: the
        # query had its whitespace collapsed and the transcript did not.
        if needle not in " ".join(turn.text.split()).casefold():
            continue
        if len(hits) >= (SEARCH_MATCHES_PER_SESSION if match_limit is None else match_limit):
            omitted_at_least = 1
            break
        hits.append(_search_hit(
            position, turn, needle, raw=raw, home=mask_home,
            include_identity=True))
    return (hits, read_status, omitted_at_least)


def _search_one_session(source: Path, needle: str, *,
                        raw: bool, home: Optional[Path] = None
                        ) -> tuple[list[dict], bool]:
    """Compatibility wrapper for callers that only distinguish readable."""
    hits, status, _ = _search_one_session_bounded(
        source, needle, raw=raw, home=home)
    return (hits, status == "ok")


def _search_hit(position: int, turn: VisibleTurn, needle: str, *,
                raw: bool, home: Path, include_identity: bool = False) -> dict:
    """One match, as a window around the phrase rather than a whole turn.

    A turn can be thousands of characters; what the reader needs is the
    sentence the phrase sits in. Masking is applied after the window is
    cut so the snippet a person sees is the snippet that was masked.
    """
    flat = " ".join(turn.text.split())
    folded = flat.casefold()
    where = folded.find(needle)
    if where < 0:
        where = 0
    match_end = where + len(needle)
    if len(folded) != len(flat):
        # Case folding can expand a character (for example ß -> ss).
        # Translate the match boundaries back before slicing visible text.
        folded_position = 0
        original_start = 0
        for character_index, character in enumerate(flat):
            next_position = folded_position + len(character.casefold())
            if folded_position <= where < next_position:
                original_start = character_index
            if next_position >= match_end:
                where, match_end = original_start, character_index + 1
                break
            folded_position = next_position
    half = max(0, (SEARCH_SNIPPET_CHARS - (match_end - where)) // 2)
    start = max(0, where - half)
    end = min(len(flat), match_end + half)
    snippet = flat[start:end]
    if start > 0:
        snippet = "\u2026" + snippet
    if end < len(flat):
        snippet = snippet + "\u2026"
    hit = {
        "index": position,
        "role": turn.role,
        "isUser": _is_user_role(turn.role),
        "snippet": snippet if raw else mask_text(snippet, home),
        "at": turn.at,
        "eventId": turn.event_id,
    }
    if include_identity:
        hit["_identity"] = hashlib.sha256(
            _wire_text(f"{turn.role.casefold()}\0{flat}").encode("utf-8")
        ).hexdigest()
    return hit


# The only record types that can carry a command or its outcome. Checked as
# raw substrings before anything is decoded.
PROVIDER_TOOL_MARKERS = (
    '"tool_use"', '"tool_result"', '"function_call"',
    '"function_call_output"', '"local_shell_call"',
)

# Evidence costs about twice a search, and the reason is structural
# rather than fixable: a search stops reading a file the moment it has
# seen every word, while an execution can be on any line, so a file that
# matches must be read to the end. Measured on this machine's 6.0 GB of
# transcripts: 33s to search, 59s to gather evidence. The budget is set
# above that so the common case reports complete coverage instead of
# truncating just short of the finish.
EVIDENCE_DEFAULT_BUDGET_SECONDS = 180.0
EVIDENCE_AUX_MAX_ENTRIES = 256
EVIDENCE_RECEIPT_MAX_BYTES = 64 * 1024
EVIDENCE_AUX_TOTAL_BYTES = 2 * 1024 * 1024
EVIDENCE_AUX_OUTPUT_BYTES = 2 * 1024 * 1024

EVIDENCE_KINDS = (
    "conversation_mention",
    "provider_tool_invocation",
    "modore_cleanup_receipt",
    "filesystem_observation",
)


def _provider_invocations(record: dict, needle: str, *, raw: bool,
                          home: Path) -> list[dict]:
    """Shell invocations in one provider record, before outcome correlation."""
    invocations: list[dict] = []
    message = record.get("message")
    if isinstance(message, dict):
        for part in message.get("content") or []:
            if not isinstance(part, dict) or part.get("type") != "tool_use":
                continue
            if str(part.get("name", "")).lower() not in ("bash", "shell"):
                continue
            tool_input = part.get("input")
            if not isinstance(tool_input, dict):
                raise ValueError("malformed provider tool input")
            command = tool_input.get("command")
            if isinstance(command, str):
                invocations.append({
                    "callId": str(part.get("id") or ""),
                    "command": command,
                    "at": str(record.get("timestamp") or ""),
                    "inlineStatus": None,
                })

    payload = record.get("payload") if isinstance(record.get("payload"), dict) else record
    if isinstance(payload, dict) and payload.get("type") in (
        "function_call", "local_shell_call"
    ):
        arguments = payload.get("arguments")
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except JSON_PARSE_ERRORS:
                arguments = None
        if not isinstance(arguments, dict):
            action = payload.get("action")
            arguments = action if isinstance(action, dict) else payload
        if isinstance(arguments, dict):
            command = arguments.get("cmd") or arguments.get("command")
            if isinstance(command, list):
                command = " ".join(str(part) for part in command)
            if isinstance(command, str):
                invocations.append({
                    "callId": str(payload.get("call_id") or payload.get("id") or ""),
                    "command": command,
                    "at": str(record.get("timestamp") or ""),
                    "inlineStatus": payload.get("status"),
                })

    matched: list[dict] = []
    for invocation in invocations:
        flat = " ".join(invocation["command"].split())
        if needle not in flat.casefold():
            continue
        matched.append({
            "kind": "provider_tool_invocation",
            # `rg -e 'npm cache clean'` is a search, not that cleanup
            # command. Text alone cannot distinguish intent, so the
            # reader sees the complete provider call.
            "command": flat if raw else mask_text(flat, home),
            "at": invocation["at"],
            "callId": invocation["callId"],
            "status": _inline_invocation_status(invocation["inlineStatus"]),
            "_identity": hashlib.sha256(
                _wire_text(flat).encode("utf-8")).hexdigest(),
        })
    return matched


_DENIAL_RE = re.compile(
    r"permission|not permitted|denied|rejected|cancelled|canceled|approval",
    re.IGNORECASE,
)
_SHELL_EXIT_RE = re.compile(
    r"(?:Process exited with code|Exit code)\s*:?\s*(-?\d+)", re.IGNORECASE
)


def _inline_invocation_status(value: Any) -> Optional[str]:
    status = str(value or "").casefold()
    if status in ("completed", "complete", "success", "succeeded"):
        return "completed"
    if status in ("failed", "error"):
        return "failed"
    if status in ("denied", "rejected", "cancelled", "canceled"):
        return "denied"
    return None


def _structured_exit_code(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, dict):
        exit_code = value.get("exit_code", value.get("exitCode"))
        if isinstance(exit_code, int) and not isinstance(exit_code, bool):
            return exit_code
        for nested in value.values():
            found = _structured_exit_code(nested)
            if found is not None:
                return found
    elif isinstance(value, list):
        for nested in value:
            found = _structured_exit_code(nested)
            if found is not None:
                return found
    elif isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            decoded = json.loads(value)
        except JSON_PARSE_ERRORS:
            return None
        return _structured_exit_code(decoded)
    return None


def _provider_outcomes(record: dict) -> list[tuple[str, str]]:
    """Call outcomes carried by one provider record, keyed for correlation."""
    outcomes: list[tuple[str, str]] = []
    message = record.get("message")
    if isinstance(message, dict):
        for part in message.get("content") or []:
            if not isinstance(part, dict) or part.get("type") != "tool_result":
                continue
            call_id = str(part.get("tool_use_id") or "")
            if not call_id:
                continue
            content = part.get("content")
            rendered = content if isinstance(content, str) else json.dumps(
                content, ensure_ascii=False)
            exit_match = _SHELL_EXIT_RE.search(rendered)
            if record.get("toolDenialKind"):
                status = "denied"
            elif exit_match:
                exit_code = int(exit_match.group(1))
                status = ("completed" if exit_code == 0 else
                          "denied" if _DENIAL_RE.search(rendered) else "failed")
            elif part.get("is_error") is True:
                denied = (bool(record.get("toolDenialKind"))
                          or bool(_DENIAL_RE.search(rendered)))
                status = "denied" if denied else "failed"
            else:
                status = "completed"
            outcomes.append((call_id, status))

    payload = record.get("payload") if isinstance(record.get("payload"), dict) else record
    if isinstance(payload, dict) and payload.get("type") == "function_call_output":
        call_id = str(payload.get("call_id") or "")
        if call_id:
            output = payload.get("output")
            rendered = output if isinstance(output, str) else json.dumps(
                output, ensure_ascii=False)
            structured_exit = _structured_exit_code(output)
            exit_match = _SHELL_EXIT_RE.search(rendered)
            exit_code = structured_exit if structured_exit is not None else (
                int(exit_match.group(1)) if exit_match else None
            )
            if exit_code is not None:
                status = ("completed" if exit_code == 0 else
                          "denied" if _DENIAL_RE.search(rendered) else "failed")
            elif _DENIAL_RE.search(rendered):
                status = "denied"
            else:
                status = "unknown"
            outcomes.append((call_id, status))
    return outcomes


def _session_evidence(source: Path, needle: str, *,
                      raw: bool, home: Optional[Path] = None,
                      deadline: Optional[float] = None,
                      ) -> tuple[list[dict], list[dict], str, dict]:
    """Mentions/invocations, read status, and observed cap omissions.

    One pass, not two. Invocation results can be on later lines, so the
    scan cannot stop at the call record -- but re-reading the
    file afterwards to find the mentions doubled the wall clock on this
    machine's corpus. The word test and invocation correlation share
    the single walk, and the decode into turns happens only if the walk
    saw every word.
    """
    desktop_descriptor, _, desktop_status = _open_claude_desktop_primary(
        source, home)
    omissions = {"mentions_at_least": 0, "invocations_at_least": 0}
    if desktop_status == "not-desktop" and source.suffix == ".json":
        # Gemini stores one JSON object containing a messages array. Treating
        # that object as a JSONL record can find the raw words but cannot turn
        # any nested message into a visible turn, yielding a false definitive
        # absence. Reuse the same bounded, no-follow reader used by inspect,
        # title, and search so all content surfaces agree on the conversation.
        turns, read_status = visible_turns(
            source, home, deadline=deadline)
        if read_status not in ("ok", "truncated", "time"):
            return ([], [], read_status, omissions)
        mask_home = home or Path.home()
        mentions: list[dict] = []
        for position, turn in enumerate(turns):
            if needle not in " ".join(turn.text.split()).casefold():
                continue
            if len(mentions) >= SEARCH_MATCHES_PER_SESSION:
                omissions["mentions_at_least"] = 1
                break
            mentions.append(_search_hit(
                position, turn, needle, raw=raw, home=mask_home,
                include_identity=True,
            ))
        return (mentions, [], read_status, omissions)
    if desktop_status != "not-desktop":
        if desktop_status != "ok" or desktop_descriptor is None:
            return ([], [], desktop_status, omissions)
        source_descriptor = desktop_descriptor
    else:
        source_descriptor, _, source_status = _open_regular_nofollow(source)
        if source_descriptor is None:
            return ([], [], source_status, omissions)
    mask_home = home or Path.home()
    probes = _search_probes(needle)
    if not probes:
        os.close(source_descriptor)
        return ([], [], "ok", omissions)
    outstanding = set(range(len(probes)))
    invocations: list[dict] = []
    outcomes: dict[str, str] = {}
    raw_turns: list[VisibleTurn] = []
    parse_failed = False

    def scan(handle) -> tuple[bool, bool]:
        nonlocal parse_failed
        lines = _BoundedBinaryLines(
            handle, maximum_bytes=SESSION_CONTENT_MAX_BYTES,
            deadline=deadline)
        for line in lines:
            folded = _json_text_projection(
                line.decode("utf-8", errors="replace")).casefold()
            if outstanding:
                for position in tuple(outstanding):
                    if any(probe in folded for probe in probes[position]):
                        outstanding.discard(position)
            try:
                record = json.loads(line)
            except JSON_PARSE_ERRORS:
                parse_failed = True
                continue
            if not isinstance(record, dict):
                parse_failed = True
                continue
            turn = _extract_turn(record)
            if turn is not None:
                raw_turns.append(turn)
            if not any(marker in folded for marker in PROVIDER_TOOL_MARKERS):
                continue
            for call_id, status in _provider_outcomes(record):
                outcomes[call_id] = status
            if all(any(probe in folded for probe in group)
                   for group in probes):
                try:
                    found_invocations = _provider_invocations(
                        record, needle, raw=raw, home=mask_home)
                except (AttributeError, TypeError, ValueError):
                    parse_failed = True
                    found_invocations = []
                remaining = max(
                    0, SEARCH_MATCHES_PER_SESSION - len(invocations))
                invocations.extend(found_invocations[:remaining])
                if len(found_invocations) > remaining:
                    omissions["invocations_at_least"] = max(
                        1, omissions["invocations_at_least"])
        return (lines.truncated, lines.timed_out)

    try:
        before = os.fstat(source_descriptor)
        with os.fdopen(os.dup(source_descriptor), "rb") as handle:
            truncated, timed_out = scan(handle)
        if desktop_descriptor is not None:
            if _stat_signature(before) != _stat_signature(
                    os.fstat(source_descriptor)):
                return ([], [], "unreadable", omissions)
        elif _stat_signature(before) != _stat_signature(
                os.fstat(source_descriptor)):
            return ([], [], "unreadable", omissions)
    except OSError:
        return ([], [], "unreadable", omissions)
    finally:
        os.close(source_descriptor)

    for invocation in invocations:
        call_id = invocation.get("callId", "")
        invocation["status"] = (
            outcomes.get(call_id)
            or invocation.get("status")
            or ("requested" if call_id else "unknown")
        )

    if outstanding:
        status = "time" if timed_out else "truncated" if truncated else "ok"
        if status == "ok" and parse_failed:
            status = "parse"
        return ([], [], status, omissions)

    turns = _canonical_visible_turns(raw_turns)
    mentions: list[dict] = []
    for position, turn in enumerate(turns):
        if needle not in " ".join(turn.text.split()).casefold():
            continue
        if len(mentions) >= SEARCH_MATCHES_PER_SESSION:
            omissions["mentions_at_least"] = 1
            break
        mentions.append(_search_hit(
            position, turn, needle, raw=raw, home=mask_home,
            include_identity=True
        ))
    status = "time" if timed_out else "truncated" if truncated else "ok"
    if status == "ok" and parse_failed:
        status = "parse"
    return (mentions, invocations, status, omissions)


def _receipt_integer(value: str, *, signed: bool = False) -> Optional[int]:
    if not re.fullmatch(r"-?[0-9]+" if signed else r"[0-9]+", value) or len(value) > 20:
        return None
    number = int(value)
    return number if -(2**63) <= number < 2**63 else None


def _receipt_bytes(fields: dict[str, str], key: str, *, signed: bool = False) -> Optional[int]:
    if fields.get("accountingVersion") == "2":
        return _receipt_integer(fields.get(key + "Bytes", ""), signed=signed)
    if fields.get("accountingVersion") not in (None, "1"):
        return None
    value = _receipt_integer(fields.get(key + "KB", ""), signed=signed)
    # Old writers clamped decreases and failed readings to zero. Preserve the
    # old field, but do not claim that its zero proves an unchanged volume.
    if value is None or (signed and value == 0):
        return None
    number = value * 1024
    return number if -(2**63) <= number < 2**63 else None


def _read_cleanup_receipts_bounded(
        home: Path, *, limit: int = 50,
        deadline: Optional[float] = None,
        ) -> tuple[list[dict], str]:
    """Modore action receipts, including blocked and partial outcomes.

    A receipt is stronger provenance than a conversation mention, but it
    is not synonymous with deletion: the cleanup harness also writes a
    receipt when it blocks before moving anything. Status and measured
    deltas therefore travel with the record instead of being promoted to
    an unconditional execution claim.
    """
    directory = (home / "Library" / "Application Support" / "Modore"
                 / "cleanup-receipts")
    if deadline is not None and time.monotonic() >= deadline:
        return ([], "time")
    directory_descriptor = -1
    try:
        directory_descriptor = _open_directory_nofollow(directory)
        iterator = os.scandir(directory_descriptor)
    except FileNotFoundError:
        if directory_descriptor >= 0:
            os.close(directory_descriptor)
        return ([], "missing")
    except OSError:
        if directory_descriptor >= 0:
            os.close(directory_descriptor)
        return ([], "unreadable")
    paths: list[Path] = []
    truncated = False
    try:
        for index, entry in enumerate(iterator):
            if deadline is not None and time.monotonic() >= deadline:
                return ([], "time")
            if index >= EVIDENCE_AUX_MAX_ENTRIES:
                truncated = True
                break
            if entry.name.endswith(".tsv"):
                paths.append(directory / entry.name)
    except OSError:
        return ([], "unreadable")
    finally:
        iterator.close()
        os.close(directory_descriptor)
    receipts: list[dict] = []
    consumed = 0
    for path in sorted(paths, reverse=True)[:limit]:
        if deadline is not None and time.monotonic() >= deadline:
            return (receipts, "time")
        fields: dict[str, str] = {}
        remaining = EVIDENCE_AUX_TOTAL_BYTES - consumed
        if remaining <= 0:
            truncated = True
            break
        raw, info, status = _read_regular_bytes_nofollow(
            path, min(EVIDENCE_RECEIPT_MAX_BYTES, remaining))
        if status == "truncated":
            truncated = True
            continue
        if raw is None or info is None:
            if status not in ("missing",):
                truncated = True
            continue
        consumed += len(raw)
        for line in raw.decode("utf-8", errors="replace").splitlines():
            key, _, value = line.partition("\t")
            if key and key not in fields:
                fields[key] = value
        if not fields.get("timestamp"):
            continue
        receipts.append({
            "kind": "modore_cleanup_receipt",
            "at": fields.get("timestamp", ""),
            "recipeId": fields.get("recipeId", ""),
            "label": fields.get("label", ""),
            "status": fields.get("status", ""),
            "estimatedKB": _receipt_integer(fields.get("estimatedKB", "")),
            "reclaimedKB": _receipt_integer(fields.get("reclaimedKB", "")),
            "physicalDeltaKB": _receipt_integer(fields.get("physicalDeltaKB", ""), signed=True),
            "accountingVersion": _receipt_integer(fields.get("accountingVersion", "1")) or 0,
            "estimatedBytes": _receipt_bytes(fields, "estimated"),
            "reclaimedBytes": _receipt_bytes(fields, "reclaimed"),
            "physicalDeltaBytes": _receipt_bytes(fields, "physicalDelta", signed=True),
        })
    return (receipts, "truncated" if truncated else "ok")


def read_cleanup_receipts(home: Path, *, limit: int = 50) -> list[dict]:
    return _read_cleanup_receipts_bounded(home, limit=limit)[0]


def _read_storage_observations_bounded(
        home: Path, *, limit: int = 60,
        deadline: Optional[float] = None,
        ) -> tuple[list[dict], str]:
    """Free space as it was actually measured, over time.

    Never matched against the query, and never joined to anything above.
    A cache deleted at 14:02 and space appearing at 14:03 is a sequence,
    not a proof, and this file is the only honest thing to show for it --
    the numbers, with their times, and no arrow drawn between them.
    """
    samples = (home / "Library" / "Application Support" / "Modore"
               / "storage-samples.tsv")
    if deadline is not None and time.monotonic() >= deadline:
        return ([], "time")
    out: list[dict] = []
    raw, _, status = _read_regular_bytes_nofollow(
        samples, EVIDENCE_AUX_TOTAL_BYTES)
    if raw is None:
        return ([], status)
    lines = raw.decode("utf-8", errors="replace").splitlines()
    for line in lines[-limit:]:
        parts = line.split("\t")
        if len(parts) < 4 or not parts[1].isdigit():
            continue
        out.append({
            "kind": "filesystem_observation",
            "at": parts[0],
            "freeKB": int(parts[1]),
            "dropKB": int(parts[2]) if parts[2].isdigit() else 0,
            "status": parts[3],
        })
    return (out, "ok")


def read_storage_observations(home: Path, *, limit: int = 60) -> list[dict]:
    return _read_storage_observations_bounded(home, limit=limit)[0]


def _read_evidence_auxiliary_isolated(
        home: Path, deadline: float,
        ) -> tuple[list[dict], list[dict], dict]:
    """Read receipts/samples behind the same hard wall-clock boundary.

    Deadline checks inside a reader cannot interrupt a blocked open/read/stat
    on a dead volume.  The child stays in the caller's process group so an app
    level force-cancel reaches it as well as the parent.
    """
    failure = {"complete": False, "receiptsStatus": "unreadable",
               "observationsStatus": "unreadable", "workerLeaked": False}
    if time.monotonic() >= deadline:
        return ([], [], {**failure, "receiptsStatus": "time",
                         "observationsStatus": "time"})
    try:
        read_descriptor, write_descriptor = os.pipe()
        pid = os.fork()
    except OSError:
        for descriptor in (locals().get("read_descriptor", -1),
                           locals().get("write_descriptor", -1)):
            if descriptor >= 0:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
        return ([], [], failure)
    if pid == 0:
        try:
            os.close(read_descriptor)
            receipts, receipt_status = _read_cleanup_receipts_bounded(
                home, deadline=deadline)
            observations, observation_status = (
                _read_storage_observations_bounded(home, deadline=deadline))
            payload = json.dumps({
                "receipts": receipts,
                "observations": observations,
                "receiptsStatus": receipt_status,
                "observationsStatus": observation_status,
            }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if len(payload) <= EVIDENCE_AUX_OUTPUT_BYTES:
                offset = 0
                while offset < len(payload):
                    offset += os.write(write_descriptor, payload[offset:])
        except BaseException:
            pass
        finally:
            try:
                os.close(write_descriptor)
            except OSError:
                pass
        os._exit(0)

    if not _prepare_isolated_reader(
            read_descriptor, write_descriptor, pid):
        return ([], [], failure)
    chunks: list[bytes] = []
    total = 0
    eof = reaped = success = oversized = False
    try:
        while time.monotonic() < deadline and not (eof and reaped):
            ready = select.select(
                [read_descriptor] if not eof else [], [], [],
                min(0.05, max(0.0, deadline - time.monotonic())))[0]
            if ready:
                try:
                    chunk = os.read(read_descriptor, 65536)
                except BlockingIOError:
                    chunk = None
                if chunk == b"":
                    eof = True
                elif chunk:
                    total += len(chunk)
                    oversized = oversized or total > EVIDENCE_AUX_OUTPUT_BYTES
                    if not oversized:
                        chunks.append(chunk)
            if not reaped:
                try:
                    waited, wait_status = os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    waited, wait_status = pid, None
                if waited == pid:
                    reaped = True
                    success = (wait_status is not None
                               and os.WIFEXITED(wait_status)
                               and os.WEXITSTATUS(wait_status) == 0)
        if not reaped:
            if not _terminate_worktree_worker(pid):
                return ([], [], {**failure, "receiptsStatus": "time",
                                 "observationsStatus": "time",
                                 "workerLeaked": True})
            reaped = True
        if not (eof and success) or oversized:
            status = "time" if time.monotonic() >= deadline else "unreadable"
            return ([], [], {**failure, "receiptsStatus": status,
                             "observationsStatus": status})
        try:
            payload = json.loads(b"".join(chunks).decode("utf-8"))
        except JSON_PARSE_ERRORS:
            return ([], [], failure)
        if (not isinstance(payload, dict)
                or not isinstance(payload.get("receipts"), list)
                or not isinstance(payload.get("observations"), list)
                or not isinstance(payload.get("receiptsStatus"), str)
                or not isinstance(payload.get("observationsStatus"), str)):
            return ([], [], failure)
        statuses = (payload["receiptsStatus"], payload["observationsStatus"])
        coverage = {
            "complete": all(value in ("ok", "missing") for value in statuses),
            "receiptsStatus": statuses[0],
            "observationsStatus": statuses[1],
            "workerLeaked": False,
        }
        return (payload["receipts"], payload["observations"], coverage)
    finally:
        try:
            os.close(read_descriptor)
        except OSError:
            pass


def build_evidence(query: str, home: Path, *, raw: bool = False,
                   limit: int = SEARCH_DEFAULT_LIMIT,
                   budget_seconds: float = EVIDENCE_DEFAULT_BUDGET_SECONDS) -> dict:
    """How this machine answered a question like this before.

    Four kinds of evidence, kept in four lists and never summed. Somebody
    saying "npm cache clean" is not the same claim as a provider recording
    a tool request or result. A completed Modore receipt is different from
    a blocked receipt, and neither proves why free space later changed.
    Every one is worth showing at its own strength, so the caller gets
    labelled records rather than a merged count that means nothing.

    Mentions and provider invocations answer the query. Receipts and
    observations are query-independent local context and stay in their
    own lists so a consumer cannot present them as search matches.
    """
    started = time.monotonic()
    deadline = started + max(0.0, budget_seconds)
    needle = " ".join(query.split()).casefold()
    session_index = _build_sessions_isolated(home, deadline)
    content_sessions, discovery_complete = _content_sessions_and_coverage(
        session_index)
    sessions = content_sessions if needle else []
    mentions: list[dict] = []
    invocations: list[dict] = []
    mention_ids: set[tuple] = set()
    invocation_ids: dict[tuple, int] = {}
    scanned = unreadable = parse_errors = leaked_workers = truncated_sessions = 0
    scanned_artifacts = 0
    total_artifacts = sum(
        len(_session_artifact_sources(session)) for session in sessions)
    evidence_omitted_at_least = 0
    sessions_skipped_by_limit = 0
    truncated_reason: Optional[str] = (
        "time" if time.monotonic() >= deadline else None)

    for session in sessions:
        if len(mentions) + len(invocations) >= limit > 0:
            truncated_reason = "limit"
            break
        if time.monotonic() >= deadline:
            truncated_reason = "time"
            break
        found_mentions: list[dict] = []
        found_invocations: list[dict] = []
        session_omissions = {
            "mentions_at_least": 0, "invocations_at_least": 0}
        artifact_statuses: list[str] = []
        for artifact_source in _session_artifact_sources(session):
            (artifact_mentions, artifact_invocations, artifact_status,
             artifact_omissions) = _session_evidence_isolated(
                Path(artifact_source), needle, raw=raw, home=home,
                deadline=deadline)
            scanned_artifacts += 1
            artifact_statuses.append(artifact_status)
            for hit in artifact_mentions:
                found_mentions.append({**hit, "_artifact_source": artifact_source})
            for hit in artifact_invocations:
                found_invocations.append({**hit, "_artifact_source": artifact_source})
            for key in session_omissions:
                session_omissions[key] += int(artifact_omissions.get(key, 0))
            if artifact_status == "time":
                break
        read_status = next(
            (status for status in (
                "time", "worker-leaked", "unreadable", "parse", "truncated")
             if status in artifact_statuses),
            next((status for status in artifact_statuses if status != "ok"),
                 "ok"))
        scanned += 1
        if read_status == "time":
            truncated_sessions += 1
            truncated_reason = "time"
        elif read_status == "truncated":
            truncated_sessions += 1
        elif read_status == "parse":
            parse_errors += 1
        elif read_status == "worker-leaked":
            unreadable += 1
            leaked_workers += 1
        elif read_status != "ok":
            unreadable += 1
        observed_session_omissions = sum(
            int(value) for value in session_omissions.values())
        if observed_session_omissions:
            evidence_omitted_at_least += observed_session_omissions
            if read_status == "ok":
                truncated_sessions += 1
            if truncated_reason != "time":
                truncated_reason = "limit"
        base_context = {"tool": session["tool"],
                   "workspace": session["workspace"],
                   "lastActive": session["lastActive"],
                   # The display string is local time while storage-watch
                   # observations are UTC ISO-8601. Carry the source epoch so
                   # consumers never have to compare those two spellings as
                   # strings or guess which timezone the first one used.
                   "lastActiveEpoch": session["lastActiveEpoch"]}
        if session.get("sessionId"):
            base_context["sessionId"] = session["sessionId"]
        for hit in found_mentions:
            identity = (
                "event", session["tool"], hit["eventId"]
            ) if hit.get("eventId") else (
                "fallback", session["tool"], hit.get("at") or "",
                hit["_identity"],
            )
            if identity in mention_ids:
                continue
            mention_ids.add(identity)
            artifact_source = hit.pop("_artifact_source")
            hit = {key: value for key, value in hit.items() if key != "_identity"}
            if limit > 0 and len(mentions) + len(invocations) >= limit:
                evidence_omitted_at_least += 1
                if truncated_reason != "time":
                    truncated_reason = "limit"
                continue
            mentions.append({**hit, "kind": "conversation_mention",
                             **base_context, "source": artifact_source})
        for hit in found_invocations:
            identity = (
                "call", session["tool"], hit["callId"]
            ) if hit.get("callId") else (
                "fallback", session["tool"], hit.get("at") or "",
                hit["_identity"],
            )
            artifact_source = hit.pop("_artifact_source")
            hit = {key: value for key, value in hit.items() if key != "_identity"}
            candidate = {**hit, **base_context, "source": artifact_source}
            if identity in invocation_ids:
                existing_index = invocation_ids[identity]
                strength = {"unknown": 0, "requested": 1,
                            "completed": 2, "failed": 2, "denied": 2}
                if strength.get(candidate["status"], 0) > strength.get(
                        invocations[existing_index]["status"], 0):
                    invocations[existing_index] = candidate
                continue
            if limit > 0 and len(mentions) + len(invocations) >= limit:
                evidence_omitted_at_least += 1
                if truncated_reason != "time":
                    truncated_reason = "limit"
                continue
            invocation_ids[identity] = len(invocations)
            invocations.append(candidate)
        if read_status == "time":
            break
        if limit > 0 and len(mentions) + len(invocations) >= limit:
            sessions_skipped_by_limit = max(0, len(sessions) - scanned)
            if sessions_skipped_by_limit or evidence_omitted_at_least:
                truncated_reason = "limit"
                break

    (cleanup_receipts, storage_observations,
     auxiliary_coverage) = _read_evidence_auxiliary_isolated(home, deadline)
    if not auxiliary_coverage["complete"] and truncated_reason is None:
        statuses = {
            auxiliary_coverage["receiptsStatus"],
            auxiliary_coverage["observationsStatus"],
        }
        truncated_reason = "time" if "time" in statuses else "auxiliary"

    swept = (bool(needle) and truncated_reason is None
             and scanned == len(sessions) and discovery_complete
             and truncated_sessions == 0 and unreadable == 0
             and parse_errors == 0 and auxiliary_coverage["complete"])
    if needle and truncated_reason is None:
        if truncated_sessions:
            truncated_reason = "content"
        elif not discovery_complete:
            truncated_reason = "discovery"
        elif unreadable:
            truncated_reason = "unreadable"
        elif parse_errors:
            truncated_reason = "parse"
    return {
        "query": query,
        "conversationMentions": sorted(
            mentions, key=lambda m: (bool(m.get("at")), m.get("at") or ""), reverse=True),
        "providerToolInvocations": sorted(
            invocations, key=lambda m: (bool(m.get("at")), m.get("at") or ""), reverse=True),
        "modoreCleanupReceipts": cleanup_receipts,
        "filesystemObservations": storage_observations,
        "auxiliaryCoverage": auxiliary_coverage,
        "scannedSessions": scanned,
        "scannedArtifacts": scanned_artifacts,
        "totalSessions": len(sessions),
        "totalArtifacts": total_artifacts,
        "unreadableSessions": unreadable,
        "leakedWorkerSessions": leaked_workers,
        "parseErrorSessions": parse_errors,
        "truncatedSessions": truncated_sessions,
        "evidenceOmittedAtLeast": evidence_omitted_at_least,
        "sessionsSkippedByLimit": sessions_skipped_by_limit,
        "coverage": "complete" if swept else "truncated",
        "truncatedReason": truncated_reason,
        # Whether the absence of matching mentions/invocations may be stated.
        "definitive": (swept and unreadable == 0
                       and parse_errors == 0 and truncated_sessions == 0),
        "masked": not raw,
    }


def build_titles_many(sources: list[str], home: Path, *,
                      raw: bool = False) -> dict:
    """Titles for the sessions a screen is about to show, in one pass.

    The per-session command is right for one session and wrong for a
    list: a screen showing thirty rows paid thirty process spawns for
    them, serially, which is why rows sat on "제목을 읽는 중…" long
    enough to look broken.

    Still bounded the same way `title` is -- the caller names every
    source, nothing is discovered here, and each answer is one masked
    line. A batch of explicit targets is not a bulk read of the disk.
    """
    titles = {}
    for source in sources:
        if not isinstance(source, str) or not source:
            continue
        try:
            titles[source] = build_title(Path(source), home, raw=raw)
        except OSError as exc:
            # One unreadable session must not cost the other twenty-nine
            # their titles.
            titles[source] = {"title": None, "titleSource": "error",
                              "error": str(exc)}
    return {"titles": titles}


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Judge what AI agents leave behind.")
    sub = parser.add_subparsers(dest="command")

    report = sub.add_parser("report", help="print the join/retention/worktree judgment (default)")
    report.add_argument("--json", action="store_true", help="print the full scree as JSON")
    report.add_argument("--limit", type=int, default=12, help="groups to show in the text report")
    report.add_argument("--home", type=Path, default=Path.home(), help=argparse.SUPPRESS)

    preserve = sub.add_parser(
        "preserve", help="export ONE named session file as masked Markdown (single-session, explicit)")
    preserve.add_argument("source", type=Path,
                          help="session file path, e.g. from a report's retention.expiring[].source")
    preserve.add_argument("--out", type=Path, default=None, help="write to this file instead of stdout")
    preserve.add_argument("--raw", action="store_true",
                          help="disable masking (explicit opt-out, off by default)")
    preserve.add_argument("--home", type=Path, default=Path.home(), help=argparse.SUPPRESS)

    backup = sub.add_parser(
        "backup", help="back up one original Claude/Codex session or Claude Desktop conversation unit")
    backup.add_argument("source", type=Path)
    backup.add_argument("--out", type=Path, required=True, help="new private ZIP outside the session store")
    backup.add_argument("--include-sensitive", action="store_true",
                        help="acknowledge that originals are neither masked nor encrypted")
    backup.add_argument("--home", type=Path, default=Path.home(), help=argparse.SUPPRESS)
    verify_backup = sub.add_parser("backup-verify", help="verify every file in a session backup")
    verify_backup.add_argument("archive", type=Path)
    restore_backup = sub.add_parser("backup-restore", help="restore and verify into a NEW directory only")
    restore_backup.add_argument("archive", type=Path)
    restore_backup.add_argument("--out", type=Path, required=True)

    bind = sub.add_parser(
        "bind", help="list the AI sessions bound to ONE named workspace (explicit, never automatic)")
    bind.add_argument("workspace", type=Path,
                      help="workspace path to bind against; need not still exist")
    bind.add_argument("--repo-url", default=None,
                      help="remote URL, so Codex sessions can bind by the repository "
                           "identity they recorded rather than by path alone")
    bind.add_argument("--deep", action="store_true",
                      help="also scan transcript bodies for file access under the workspace "
                           "(slower; finds sessions that ran elsewhere but worked here)")
    bind.add_argument("--home", type=Path, default=Path.home(), help=argparse.SUPPRESS)

    bind_all = sub.add_parser(
        "bind-all",
        help="bind MANY workspaces in one pass; reads a JSON array on stdin")
    bind_all.add_argument("--targets", type=Path, default=None,
                          help="read the JSON array from this file instead of stdin; "
                               "a screen's worth of absolute paths is past what a "
                               "command line should be asked to hold")
    bind_all.add_argument("--out", type=Path, default=None,
                          help="write the result here instead of stdout; the answer "
                               "grows with the machine's session count and is not "
                               "something a pipe should be asked to carry")
    bind_all.add_argument("--deep", action="store_true",
                          help="also scan transcript bodies for file access")
    bind_all.add_argument("--home", type=Path, default=Path.home(), help=argparse.SUPPRESS)

    inspect = sub.add_parser(
        "inspect", help="one session's conversation for display (masked; never gate input)")
    inspect.add_argument("source", type=Path, help="session file path from a bind result")
    inspect.add_argument("--turns", type=int, default=INSPECT_DEFAULT_TURNS,
                         help="recent turns to include")
    inspect.add_argument("--full-content", action="store_true",
                         help="stream all JSONL bytes with a 16 MiB record bound")
    inspect.add_argument("--start", type=int, default=None,
                         help="zero-based visible turn index, as returned by search")
    inspect.add_argument("--raw", action="store_true",
                         help="disable masking (explicit opt-out, off by default)")
    inspect.add_argument("--home", type=Path, default=Path.home(), help=argparse.SUPPRESS)

    inspect_many = sub.add_parser(
        "inspect-many", help="one logical session assembled from named rollout files")
    inspect_many.add_argument("--sources", type=Path, required=True,
                              help="file holding a JSON array of session paths")
    inspect_many.add_argument("--turns", type=int, default=INSPECT_DEFAULT_TURNS,
                              help="recent turns to include")
    inspect_many.add_argument("--raw", action="store_true",
                              help="disable masking (explicit opt-out, off by default)")
    inspect_many.add_argument("--home", type=Path, default=Path.home(),
                              help=argparse.SUPPRESS)

    sessions = sub.add_parser(
        "sessions", help="metadata index of every visible session, newest first (no bodies read)")
    sessions.add_argument("scope", nargs="?", choices=("current",),
                          help="resolve only the calling Codex task")
    sessions.add_argument("--limit", type=int, default=SESSIONS_DEFAULT_LIMIT,
                          help="sessions to return; 0 (the default) for all")
    sessions.add_argument("--out", type=Path, default=None,
                          help="write to this file instead of stdout")
    sessions.add_argument("--home", type=Path, default=Path.home(), help=argparse.SUPPRESS)

    search = sub.add_parser(
        "search", help="find a phrase across all sessions (masked; explicit content read)")
    # The phrase can come from a file instead of the command line. Every
    # argv on the machine is readable by any local process, and a search
    # query is the most personal thing this tool handles -- a command
    # that promises to retain nothing should not broadcast the question.
    search.add_argument("query", nargs="?", default=None, help="phrase to look for")
    search.add_argument("--query-file", type=Path, default=None,
                        help="read the phrase from this file instead of the command line")
    search.add_argument("--limit", type=int, default=SEARCH_DEFAULT_LIMIT,
                         help="maximum matches to return")
    search.add_argument("--offset", type=int, default=None,
                        help="page matching turns; reuse nextOffset with the same query/scope")
    search.add_argument("--provider", choices=("claude", "claude-desktop", "codex", "gemini"))
    search_scope = search.add_mutually_exclusive_group()
    search_scope.add_argument("--workspace", help="case-insensitive workspace path substring")
    search_scope.add_argument("--workspace-exact", help="one exact recorded workspace path")
    search.add_argument("--exclude-workspace", action="append", default=[],
                        help="exclude workspace path substring; repeatable")
    search.add_argument("--first", action="store_true",
                        help="stop after the newest matching turn")
    search.add_argument("--use-index", action="store_true",
                        help="reuse a private local derived index; verify candidates against source")
    search.add_argument("--budget-seconds", type=float,
                        default=SEARCH_DEFAULT_BUDGET_SECONDS,
                        help="stop after this long and report truncated coverage")
    search.add_argument("--raw", action="store_true",
                        help="disable masking (explicit opt-out, off by default)")
    search.add_argument("--home", type=Path, default=Path.home(), help=argparse.SUPPRESS)

    evidence = sub.add_parser(
        "evidence",
        help="how this machine handled a question like this before (four kinds, never merged)")
    evidence.add_argument("query", nargs="?", default=None, help="phrase to look for")
    evidence.add_argument("--query-file", type=Path, default=None,
                          help="read the phrase from this file instead of the command line")
    evidence.add_argument("--limit", type=int, default=SEARCH_DEFAULT_LIMIT,
                          help="maximum mentions plus provider invocations to return")
    evidence.add_argument("--budget-seconds", type=float,
                          default=EVIDENCE_DEFAULT_BUDGET_SECONDS,
                          help="stop after this long and report truncated coverage")
    evidence.add_argument("--raw", action="store_true",
                          help="disable masking (explicit opt-out, off by default)")
    evidence.add_argument("--home", type=Path, default=Path.home(), help=argparse.SUPPRESS)

    titles_many = sub.add_parser(
        "titles", help="titles for MANY named sessions in one pass (display only)")
    titles_many.add_argument("--sources", type=Path, default=None,
                             help="file holding a JSON array of session paths; default stdin")
    titles_many.add_argument("--raw", action="store_true",
                             help="disable masking (explicit opt-out, off by default)")
    titles_many.add_argument("--home", type=Path, default=Path.home(), help=argparse.SUPPRESS)

    fingerprint = sub.add_parser(
        "fingerprint", help="digest of every bindable session store, to detect drift")
    fingerprint.add_argument("--home", type=Path, default=Path.home(), help=argparse.SUPPRESS)

    title = sub.add_parser(
        "title", help="one-line title for ONE named session (display only, never gate input)")
    title.add_argument("source", type=Path, help="session file path from a bind result")
    title.add_argument("--label", default=None,
                       help="fallback label when the session has no recognisable request")
    title.add_argument("--raw", action="store_true",
                       help="disable masking (explicit opt-out, off by default)")
    title.add_argument("--home", type=Path, default=Path.home(), help=argparse.SUPPRESS)

    parser.add_argument("--json", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--limit", type=int, default=12, help=argparse.SUPPRESS)
    parser.add_argument("--home", type=Path, default=Path.home(), help=argparse.SUPPRESS)

    args = parser.parse_args(argv)

    if args.command in ("backup", "backup-verify", "backup-restore"):
        try:
            if args.command == "backup":
                result = build_session_backup(args.source, args.home, args.out,
                                              include_sensitive=args.include_sensitive)
            elif args.command == "backup-verify":
                result = verify_session_backup(args.archive)
            else:
                result = restore_session_backup(args.archive, args.out)
        except (OSError, ValueError, zipfile.BadZipFile, RuntimeError, EOFError) as exc:
            _print_wire(json.dumps({"error": str(exc)}, ensure_ascii=False))
            return 1
        _print_wire(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "preserve":
        try:
            text = render_preserve(args.source, args.home, raw=args.raw)
        except (FileNotFoundError, ValueError) as exc:
            print(f"preserve: {exc}", file=sys.stderr)
            return 1
        if args.out:
            try:
                output = _write_preserve_output(args.out, text)
            except (OSError, ValueError) as exc:
                print(f"preserve: {exc}", file=sys.stderr)
                return 1
            _print_wire(json.dumps({
                "status": "preserved",
                "output": str(output),
                "masked": not args.raw,
            }, ensure_ascii=False))
        else:
            _print_wire(text)
        return 0

    if args.command == "bind-all":
        # stdin rather than argv: a screen can carry fifty candidates and
        # their absolute paths, which is past what a command line should
        # be asked to hold.
        try:
            raw = (args.targets.read_text(encoding="utf-8")
                   if args.targets else sys.stdin.read())
            targets = json.loads(raw)
        except JSON_FILE_ERRORS as exc:
            print(f"bind-all: {exc}", file=sys.stderr)
            return 1
        if not isinstance(targets, list):
            print("bind-all: expected a JSON array of {workspace, repoUrl}", file=sys.stderr)
            return 1
        payload = _wire_text(json.dumps(
            build_bindings_many(args.home, targets, deep=args.deep),
            ensure_ascii=False, indent=2))
        if args.out:
            try:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(payload, encoding="utf-8")
            except OSError as exc:
                print(f"bind-all: {exc}", file=sys.stderr)
                return 1
            print(f"wrote {args.out}")
        else:
            _print_wire(payload)
        return 0

    if args.command == "inspect":
        try:
            payload = build_inspect(args.source, args.home, raw=args.raw,
                                    turn_limit=args.turns, start=args.start, full_content=args.full_content)
        except OSError as exc:
            print(f"inspect: {exc}", file=sys.stderr)
            return 1
        _print_wire(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "inspect-many":
        try:
            raw_sources, _, source_status = _read_regular_bytes_nofollow(
                args.sources, 512 * 1024)
            if raw_sources is None:
                raise ValueError(
                    f"source list is not a readable regular file ({source_status})")
            decoded_sources = json.loads(raw_sources.decode("utf-8"))
            if (not isinstance(decoded_sources, list)
                    or not all(isinstance(source, str) and source
                               for source in decoded_sources)):
                raise ValueError("expected a JSON array of paths")
            payload = build_inspect_many(
                [Path(source) for source in decoded_sources], args.home,
                raw=args.raw, turn_limit=args.turns)
        except JSON_FILE_ERRORS as exc:
            print(f"inspect-many: {exc}", file=sys.stderr)
            return 1
        _print_wire(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command in ("search", "evidence"):
        maximum_query_bytes = 4096
        query = args.query
        if args.query_file is not None:
            if str(args.query_file) in ("/dev/stdin", "/dev/fd/0"):
                # The agent entrypoints deliberately transport the private
                # query on stdin. This one named stream is not filesystem
                # discovery; read one byte beyond the limit and let EOF be the
                # caller's normal pipe close.
                query_stream = getattr(sys.stdin, "buffer", sys.stdin)
                query_bytes = query_stream.read(maximum_query_bytes + 1)
                if isinstance(query_bytes, str):
                    query_bytes = query_bytes.encode("utf-8")
                query_status = (
                    "truncated" if len(query_bytes) > maximum_query_bytes
                    else "ok")
            else:
                query_bytes, _, query_status = _read_regular_bytes_nofollow(
                    args.query_file, maximum_query_bytes)
            if query_bytes is None:
                if query_status == "truncated":
                    print(
                        f"{args.command}: query must be at most "
                        f"{maximum_query_bytes} UTF-8 bytes",
                        file=sys.stderr,
                    )
                    return 2
                print(
                    f"{args.command}: query file is not a readable "
                    "current-user regular file",
                    file=sys.stderr,
                )
                return 1
            if query_status == "truncated":
                print(
                    f"{args.command}: query must be at most "
                    f"{maximum_query_bytes} UTF-8 bytes",
                    file=sys.stderr,
                )
                return 2
            try:
                query = query_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                print(f"{args.command}: {exc}", file=sys.stderr)
                return 1
        if query is None:
            print(f"{args.command}: a query is required", file=sys.stderr)
            return 2
        if len(query.encode("utf-8")) > maximum_query_bytes:
            print(
                f"{args.command}: query must be at most "
                f"{maximum_query_bytes} UTF-8 bytes",
                file=sys.stderr,
            )
            return 2
        if args.command == "evidence":
            _print_wire(json.dumps(
                build_evidence(query, args.home, raw=args.raw, limit=args.limit,
                               budget_seconds=args.budget_seconds),
                ensure_ascii=False, indent=2))
            return 0
        # Straight to stdout. A result is a few hundred short snippets,
        # nowhere near the size that made `bind-all` write a file, and a
        # command whose contract is that it keeps nothing should not
        # leave the answer on disk to be tidied up afterwards -- a
        # `defer` does not run when the app is force quit.
        search_builder = build_search if args.offset is None else build_search_page
        try:
            result = search_builder(
                query, args.home, raw=args.raw, limit=args.limit,
                first=args.first, budget_seconds=args.budget_seconds,
                provider=args.provider, workspace=args.workspace,
                workspace_exact=args.workspace_exact,
                use_index=args.use_index,
                exclude_workspace=tuple(args.exclude_workspace),
                **({} if args.offset is None else {"offset": args.offset}))
        except ValueError as exc:
            print(f"search: {exc}", file=sys.stderr)
            return 2
        _print_wire(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "titles":
        # stdin rather than argv, same as `bind-all`: a screen's worth of
        # absolute paths is past what a command line should hold.
        try:
            raw_text = (args.sources.read_text(encoding="utf-8")
                        if args.sources else sys.stdin.read())
            sources = json.loads(raw_text)
        except JSON_FILE_ERRORS as exc:
            print(f"titles: {exc}", file=sys.stderr)
            return 1
        if not isinstance(sources, list):
            print("titles: expected a JSON array of session paths", file=sys.stderr)
            return 1
        _print_wire(json.dumps(build_titles_many(sources, args.home, raw=args.raw),
                               ensure_ascii=False, indent=2))
        return 0

    if args.command == "sessions":
        if args.scope == "current":
            _print_wire(json.dumps(
                build_current_session(args.home),
                ensure_ascii=False, indent=2))
            return 0
        payload = _wire_text(json.dumps(
            build_sessions(args.home, limit=args.limit),
            ensure_ascii=False, indent=2))
        # The answer goes to a file when asked: a full index is 7,205
        # entries and several megabytes here, past the runner's output
        # ceiling -- and a limit that exists to stop a runaway subprocess
        # is the wrong thing to raise for a result that is legitimately
        # large.
        if args.out:
            try:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(payload, encoding="utf-8")
            except OSError as exc:
                print(f"sessions: {exc}", file=sys.stderr)
                return 1
            print(f"wrote {args.out}")
        else:
            _print_wire(payload)
        return 0

    if args.command == "fingerprint":
        _print_wire(json.dumps(
            store_fingerprint(args.home), ensure_ascii=False, indent=2))
        return 0

    if args.command == "title":
        try:
            payload = build_title(args.source, args.home, raw=args.raw,
                                  fallback_label=args.label)
        except OSError as exc:
            print(f"title: {exc}", file=sys.stderr)
            return 1
        _print_wire(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "bind":
        # Always JSON: the only consumer is a program deciding whether a
        # workspace may be retired, and that decision must not be parsed
        # out of a human-readable table.
        _print_wire(json.dumps(
            build_bindings(args.home, str(args.workspace),
                           repo_url=args.repo_url, deep=args.deep),
            ensure_ascii=False, indent=2))
        return 0

    scree = build_scree(args.home)
    if args.json:
        _print_wire(json.dumps(scree, ensure_ascii=False, indent=2))
    else:
        _print_wire(render_report(scree, args.limit))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
