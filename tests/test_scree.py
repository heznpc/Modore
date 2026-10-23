#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scree 계약 테스트: 교차 도구 조인, 고아·보존·워크트리 판정, 메타데이터 전용 보장."""
import errno
import hashlib
import io
import json
import os
import resource
import signal
import shutil
import stat
import subprocess
import sys
import threading
import time
import unicodedata
import zipfile
from pathlib import Path

import pytest

import scree


def _jsonl(*objs) -> str:
    return "\n".join(json.dumps(obj) for obj in objs) + "\n"


def _write(path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture(autouse=True)
def _no_real_managed_settings(monkeypatch, tmp_path):
    """MANAGED_SETTINGS_PATH is a real, hardcoded system path outside every
    per-test `home` fixture here -- without this, tests would read whatever
    actually exists at /Library/Application Support/ClaudeCode/managed-
    settings.json on the machine running them (e.g. a real enterprise-managed
    Mac), making results depend on host state instead of the fixture. Tests
    that specifically exercise the managed tier override this themselves."""
    monkeypatch.setattr(scree, "MANAGED_SETTINGS_PATH", tmp_path / "unused-managed-settings.json")


@pytest.fixture
def scree_home(tmp_path):
    """가짜 홈: 5개 도구가 같은 워크스페이스를 만졌고, Claude 세션 하나는 고아."""
    home = tmp_path / "home"
    ws1 = tmp_path / "work" / "proj-a"
    ws1.mkdir(parents=True)
    ws2 = tmp_path / "gone" / "proj-b"  # 일부러 만들지 않음 → 고아

    _write(home / ".codex" / "sessions" / "2026" / "08" / "rollout-1.jsonl", _jsonl(
        {"timestamp": "2026-08-01T10:00:00Z", "type": "session_meta", "payload": {
            "id": "s1", "cwd": str(ws1),
            "git": {"branch": "main", "commit_hash": "abc",
                    "repository_url": "git@github.com:heznpc/proj-a.git"}}},
        {"type": "response_item", "payload": {"content": "SECRET_CODEX_CONTENT"}},
    ))
    _write(home / ".claude" / "projects" / str(ws1).replace("/", "-") / "a.jsonl", _jsonl(
        {"type": "summary", "customTitle": "t", "sessionId": "c1"},
        {"type": "user", "cwd": str(ws1), "gitBranch": "main",
         "message": {"content": "SECRET_CLAUDE_CONTENT"}},
    ))
    _write(home / ".claude" / "projects" / str(ws1).replace("/", "-")
           / "c1" / "subagents" / "agent-x.jsonl", _jsonl(
        {"type": "assistant", "message": {"content": "SECRET_SUBAGENT_CONTENT"}},
    ))
    _write(home / ".claude" / "projects" / str(ws2).replace("/", "-") / "b.jsonl", _jsonl(
        {"type": "user", "cwd": str(ws2)},
    ))
    for fork_dir in ("Code", "Kiro"):
        _write(home / "Library" / "Application Support" / fork_dir / "User"
               / "workspaceStorage" / "h1" / "workspace.json",
               json.dumps({"folder": ws1.as_uri()}))
    _write(home / ".gemini" / "projects.json",
           json.dumps({"projects": {str(ws1): {}}}))
    return home, ws1, ws2


def test_cross_tool_group_joins_by_repo(scree_home):
    home, ws1, _ = scree_home
    result = scree.build_scree(home)
    group = next(g for g in result["groups"] if g["key"] == "github.com/heznpc/proj-a")
    assert group["grouped_by"] == "repo"
    assert set(group["tools"]) == {"Codex", "Claude", "VS Code", "Kiro", "Gemini"}
    assert group["tools"]["Claude"] == 1  # weight-0 subtranscript aggregate must not inflate
    assert group["cross_tool"] is True
    assert group["orphan"] is False
    assert group["workspaces"] == [str(ws1)]


def test_subtranscripts_counted_by_size_without_opening(scree_home):
    home, _, _ = scree_home
    result = scree.build_scree(home)
    claude_store = next(s for s in result["stores"] if s["store"] == "Claude")
    assert claude_store["count"] == 2
    assert claude_store["subtranscripts"] == 1
    group = next(g for g in result["groups"] if g["key"] == "github.com/heznpc/proj-a")
    assert group["size_bytes"] > 0


# ---------------------------------------------------------------------------
# 프로젝트 디렉터리 이름 해석 (Claude 버킷)
# ---------------------------------------------------------------------------

def test_bucket_name_resolves_a_non_ascii_directory(tmp_path):
    """비ASCII 이름은 하이픈만 남지만, 실디렉터리와 대조하면 특정된다."""
    target = tmp_path / "Projects" / "집필"
    target.mkdir(parents=True)
    bucket = scree._encode_claude_project_dir(str(target))
    assert bucket.endswith("---")          # 'Projects' + '/' + 2글자 -> 하이픈 3개
    assert scree._decode_claude_project_dir(bucket) == str(target)


def test_a_vanished_non_ascii_directory_is_unresolved_not_its_parent(tmp_path):
    """빈 세그먼트를 존재 검사에 넘기면 `Path(x) / ""` 가 x 라서 조상이 답으로 나온다.

    조상은 살아있는 다른 워크스페이스이므로, 사라진 경로의 세션과 중첩
    트랜스크립트가 그쪽으로 조용히 귀속된다 — 미해결로 두는 편이 옳다.
    """
    parent = tmp_path / "Projects"
    parent.mkdir(parents=True)
    bucket = scree._encode_claude_project_dir(str(parent / "집필"))
    assert scree._decode_claude_project_dir(bucket) is None
    assert scree._decode_claude_project_dir(bucket) != str(parent)


def test_an_ambiguous_bucket_name_is_left_unresolved(tmp_path):
    """같은 이름으로 인코딩되는 디렉터리가 둘이면 증거가 하나를 고르지 못한다."""
    root = tmp_path / "Projects"
    (root / "집필").mkdir(parents=True)
    (root / "작업").mkdir(parents=True)
    bucket = scree._encode_claude_project_dir(str(root / "집필"))
    assert bucket == scree._encode_claude_project_dir(str(root / "작업"))
    assert scree._decode_claude_project_dir(bucket) is None


@pytest.mark.parametrize("leaf", ["chatgpt-to-cli", "my.proj", "with space", "-Users-x"])
def test_names_that_already_contain_the_separator_round_trip(tmp_path, leaf):
    """이름 자체에 하이픈·점·공백이 있어도 인코딩 대조는 흔들리지 않는다."""
    target = tmp_path / "Projects" / leaf
    target.mkdir(parents=True)
    bucket = scree._encode_claude_project_dir(str(target))
    resolved = scree._decode_claude_project_dir(bucket)
    assert resolved == str(target)
    assert scree._encode_claude_project_dir(resolved) == bucket


def test_bucket_resolution_never_leaves_the_real_tree(tmp_path):
    assert scree._decode_claude_project_dir("no-leading-hyphen") is None
    assert scree._decode_claude_project_dir(
        scree._encode_claude_project_dir(str(tmp_path / "nope" / "gone"))) is None


def test_claude_collection_prefers_transcript_cwd_without_bucket_reverse_lookup(
        scree_home, monkeypatch):
    home, ws1, _ = scree_home

    def unexpected_decode(*_args, **_kwargs):
        pytest.fail("explicit transcript cwd must bypass bucket reverse lookup")

    monkeypatch.setattr(scree, "_decode_claude_project_dir", unexpected_decode)
    records, _ = scree.collect_claude(home)
    assert any(record.get("workspace") == str(ws1) for record in records)


def test_claude_collection_never_lists_arbitrary_directories_for_bucket_fallback(
        tmp_path, monkeypatch):
    home = tmp_path / "home"
    bucket = home / ".claude" / "projects" / "-missing-workspace"
    _write(bucket / "session.jsonl", _jsonl({"type": "summary"}))
    calls = []
    original = scree._decode_claude_project_dir

    def observed_decode(name, **kwargs):
        calls.append((name, kwargs))
        return original(name, **kwargs)

    monkeypatch.setattr(scree, "_decode_claude_project_dir", observed_decode)
    records, status = scree.collect_claude(home)

    assert calls == [("-missing-workspace", {"allow_directory_listing": False})]
    assert records[0]["workspace"] is None
    assert status["unrecognized"] == 0
    assert status["unresolved_workspaces"] == 1


def test_missing_cwd_never_borrows_another_session_workspace_in_lossy_bucket(
        tmp_path, monkeypatch):
    home = tmp_path / "home"
    first_workspace = tmp_path / "Projects" / "집필"
    second_workspace = tmp_path / "Projects" / "작업"
    first_workspace.mkdir(parents=True)
    second_workspace.mkdir()
    bucket_name = scree._encode_claude_project_dir(str(first_workspace))
    assert bucket_name == scree._encode_claude_project_dir(str(second_workspace))
    bucket = home / ".claude" / "projects" / bucket_name
    _write(bucket / "explicit.jsonl", _jsonl({"cwd": str(first_workspace)}))
    _write(bucket / "missing.jsonl", _jsonl({"type": "summary"}))

    def unexpected_decode(*_args, **_kwargs):
        pytest.fail("an explicit cwd must not become a bucket-wide fallback")

    monkeypatch.setattr(scree, "_decode_claude_project_dir", unexpected_decode)
    records, status = scree.collect_claude(home)
    by_name = {Path(record["source"]).name: record for record in records
               if record["kind"] == "session"}

    assert by_name["explicit.jsonl"]["workspace"] == str(first_workspace)
    assert by_name["missing.jsonl"]["workspace"] is None
    assert status["unrecognized"] == 0
    assert status["unresolved_workspaces"] == 1


def test_restricted_bucket_fallback_also_owns_nested_transcript_aggregate(
        tmp_path, monkeypatch):
    home = tmp_path / "home"
    workspace = tmp_path / "plain" / "workspace"
    workspace.mkdir(parents=True)
    bucket = home / ".claude" / "projects" / "-plain-workspace"
    _write(bucket / "session.jsonl", _jsonl({"type": "summary"}))
    _write(bucket / "session" / "subagents" / "nested.jsonl", "{}\n")

    def restricted_decode(name, **kwargs):
        assert name == "-plain-workspace"
        assert kwargs == {"allow_directory_listing": False}
        return str(workspace)

    monkeypatch.setattr(scree, "_decode_claude_project_dir", restricted_decode)
    records, status = scree.collect_claude(home)
    nested = [record for record in records if record["kind"] == "subtranscripts"]

    assert len(nested) == 1
    assert nested[0]["workspace"] == str(workspace)
    assert status["subtranscripts"] == 1


def test_nested_transcripts_follow_their_session_in_a_colliding_bucket(tmp_path):
    home = tmp_path / "home"
    first_workspace = tmp_path / "Projects" / "집필"
    second_workspace = tmp_path / "Projects" / "작업"
    first_workspace.mkdir(parents=True)
    second_workspace.mkdir()
    bucket_name = scree._encode_claude_project_dir(str(first_workspace))
    assert bucket_name == scree._encode_claude_project_dir(str(second_workspace))
    bucket = home / ".claude" / "projects" / bucket_name
    _write(bucket / "session-a.jsonl", _jsonl({
        "sessionId": "session-a", "cwd": str(first_workspace),
    }))
    _write(bucket / "session-b.jsonl", _jsonl({
        "sessionId": "session-b", "cwd": str(second_workspace),
    }))
    first_nested = bucket / "session-a" / "subagents" / "a.jsonl"
    second_nested = bucket / "session-b" / "subagents" / "b.jsonl"
    _write(first_nested, "aaa\n")
    _write(second_nested, "bbbbbbbbbbb\n")

    records, status = scree.collect_claude(home)
    nested = {record["workspace"]: record["size_bytes"] for record in records
              if record["kind"] == "subtranscripts"}

    assert nested == {
        str(first_workspace): first_nested.stat().st_size,
        str(second_workspace): second_nested.stat().st_size,
    }
    assert status["subtranscripts"] == 2


def test_claude_collection_never_follows_a_linked_project_bucket(tmp_path):
    home = tmp_path / "home"
    projects = home / ".claude" / "projects"
    outside = tmp_path / "outside-protected-store"
    projects.mkdir(parents=True)
    _write(outside / "external.jsonl", _jsonl({"cwd": str(outside)}))
    (projects / "-linked").symlink_to(outside, target_is_directory=True)

    records, status = scree.collect_claude(home)

    assert records == []
    assert status["count"] == 0


def test_claude_evidence_accepts_canonical_macos_var_alias(tmp_path):
    canonical = str(tmp_path)
    if not canonical.startswith("/private/var/"):
        pytest.skip("this host does not expose the macOS /var alias")
    alias_home = Path(canonical.replace("/private/var/", "/var/", 1))
    transcript = tmp_path / ".claude/projects/-storage/session.jsonl"
    _write(transcript, "\n".join([
        json.dumps({"cwd": "/Users/example/work"}),
        json.dumps({
            "timestamp": "2026-08-14T00:00:00Z",
            "message": {"role": "user", "content": [
                {"type": "text", "text": "npm cache clean 할까요?"},
            ]},
        }, ensure_ascii=False),
        json.dumps({
            "timestamp": "2026-08-14T00:01:00Z",
            "message": {"role": "assistant", "content": [{
                "type": "tool_use", "id": "call-1", "name": "Bash",
                "input": {"command": "npm cache clean --force"},
            }]},
        }),
        json.dumps({
            "timestamp": "2026-08-14T00:01:01Z",
            "message": {"role": "user", "content": [{
                "type": "tool_result", "tool_use_id": "call-1", "content": "done",
            }]},
        }),
    ]) + "\n")

    result = scree.build_evidence("npm cache clean", alias_home)

    assert len(result["conversationMentions"]) == 1
    assert len(result["providerToolInvocations"]) == 1
    invocation = result["providerToolInvocations"][0]
    assert invocation["command"] == "npm cache clean --force"
    assert invocation["status"] == "completed"
    assert invocation["source"] == str(
        Path(str(transcript).replace("/private/var/", "/var/", 1))
    )


# ---------------------------------------------------------------------------
# 소유자가 앱에서 이미 지운 대화 (데스크탑 인덱스 톰스톤)
# ---------------------------------------------------------------------------

def _retention_home(tmp_path, *session_ids, deleted=()):
    """cleanupPeriodDays 가 설정된 홈 + 만료 임박 세션 + 톰스톤."""
    home = tmp_path / "home"
    _write(home / ".claude" / "settings.json", json.dumps({"cleanupPeriodDays": 30}))
    workspace = tmp_path / "work"
    workspace.mkdir(parents=True)
    records = []
    for index, session_id in enumerate(session_ids):
        path = home / ".claude" / "projects" / "-w" / f"{session_id}.jsonl"
        _write(path, "{}\n")
        records.append({"tool": "Claude", "kind": "session", "source": str(path),
                        "workspace": str(workspace), "size_bytes": 100 + index,
                        "last_active": 0.0})
    index_dir = home.joinpath(*scree.CLAUDE_DESKTOP_INDEX, "acct", "org")
    index_dir.mkdir(parents=True)
    for session_id in deleted:
        (index_dir / f"deleted_{session_id}").write_text("1755000000000")
    # 28일 지난 세션 -> 30일 창에서 D-2
    return home, records, 28 * 86400


def test_a_conversation_deleted_in_the_app_is_not_urged_as_worth_rescuing(tmp_path):
    """앱에서 지워도 트랜스크립트는 남는다. 남았다는 이유로 구하라고 재촉하면
    소유자가 이미 내린 결정을 뒤집으라고 조르는 셈이다."""
    home, records, now = _retention_home(tmp_path, "keep-me", "threw-away",
                                         deleted=["threw-away"])
    retention = scree.build_retention(records, now, home)
    by_id = {Path(e["source"]).stem: e for e in retention["expiring"]}
    assert by_id["keep-me"]["owner_deleted"] is False
    assert by_id["threw-away"]["owner_deleted"] is True
    # 이미 버린 것은 목록 머리에서 밀려난다 — 상단은 아직 원하는 작업만.
    assert retention["expiring"][0]["owner_deleted"] is False
    assert retention["expiring"][-1]["owner_deleted"] is True


def test_retention_without_recorded_workspace_reports_unknown(tmp_path):
    home, records, now = _retention_home(tmp_path, "no-workspace")
    records[0]["workspace"] = ""

    retention = scree.build_retention(
        records, now, home, location_status={})

    assert retention["expiring"][0]["workspace"] == ""
    assert retention["expiring"][0]["story_alive"] is None


def test_the_already_deleted_count_is_named_in_the_report(tmp_path):
    home, records, now = _retention_home(tmp_path, "keep-me", "threw-away",
                                         deleted=["threw-away"])
    report = {"stores": [], "groups": [], "unresolved_sessions": 0,
              "retention": scree.build_retention(records, now, home)}
    assert "already deleted in the app 1" in scree.render_report(report, limit=5)


def test_tombstone_bodies_are_never_opened(tmp_path):
    """톰스톤 내용은 삭제 시각일 뿐이다. 파일명만 읽으면 metadata-only 계약
    안에 머문다 — 읽을 수 없게 만들어도 판정은 그대로여야 한다."""
    home, records, now = _retention_home(tmp_path, "threw-away", deleted=["threw-away"])
    tomb = next(home.joinpath(*scree.CLAUDE_DESKTOP_INDEX).rglob("deleted_*"))
    tomb.chmod(0o000)
    try:
        retention = scree.build_retention(records, now, home)
        assert retention["expiring"][0]["owner_deleted"] is True
    finally:
        tomb.chmod(0o600)


def test_desktop_tombstone_store_root_symlink_is_never_followed(tmp_path):
    home = tmp_path / "home"
    outside = tmp_path / "outside-index"
    _write(outside / "acct" / "org" / "deleted_external-session", "timestamp")
    root = home.joinpath(*scree.CLAUDE_DESKTOP_INDEX)
    root.parent.mkdir(parents=True)
    root.symlink_to(outside, target_is_directory=True)

    assert scree.collect_claude_desktop_deletions(home) == set()


def test_desktop_tombstones_enforce_name_and_depth_bounds(tmp_path):
    home = tmp_path / "home"
    root = home.joinpath(*scree.CLAUDE_DESKTOP_INDEX)
    _write(root / "acct" / "org" / "deleted_valid-id_1", "timestamp")
    _write(root / "acct" / "org" / "deleted_bad.id", "timestamp")
    _write(root / "acct" / "org" / "deleted_", "timestamp")
    too_long = "x" * (scree.CLAUDE_DESKTOP_TOMBSTONE_ID_MAX_CHARS + 1)
    _write(root / "acct" / "org" / f"deleted_{too_long}", "timestamp")
    assert scree.collect_claude_desktop_deletions(home) == {"valid-id_1"}

    deep_home = tmp_path / "deep-home"
    deep_root = deep_home.joinpath(*scree.CLAUDE_DESKTOP_INDEX)
    deep = deep_root.joinpath(
        *("nested" for _ in range(
            scree.CLAUDE_DESKTOP_TOMBSTONE_MAX_DEPTH + 1)),
        "deleted_too-deep",
    )
    _write(deep, "timestamp")

    assert scree.collect_claude_desktop_deletions(deep_home) == set()


def test_desktop_tombstone_discovery_honors_entry_cap(tmp_path, monkeypatch):
    home = tmp_path / "home"
    root = home.joinpath(*scree.CLAUDE_DESKTOP_INDEX)
    _write(root / "deleted_one", "timestamp")
    _write(root / "deleted_two", "timestamp")
    monkeypatch.setattr(scree, "CLAUDE_DESKTOP_TOMBSTONE_MAX_ENTRIES", 1)

    assert len(scree.collect_claude_desktop_deletions(home)) <= 1


def test_a_machine_with_no_desktop_index_judges_exactly_as_before(tmp_path):
    home, records, now = _retention_home(tmp_path, "keep-me")
    shutil.rmtree(home.joinpath(*scree.CLAUDE_DESKTOP_INDEX))
    assert scree.collect_claude_desktop_deletions(home) == set()
    retention = scree.build_retention(records, now, home)
    assert [e["owner_deleted"] for e in retention["expiring"]] == [False]


def test_orphan_workspace_is_flagged(scree_home):
    home, _, ws2 = scree_home
    result = scree.build_scree(home)
    group = next(g for g in result["groups"] if g["key"] == f"ws:{ws2}")
    assert group["orphan"] is True
    assert group["orphan_basis"] == "path_missing"  # 판정 근거를 데이터로 명시
    assert group["cross_tool"] is False


def test_cross_tool_group_joins_by_repo_despite_case_variant_workspace(scree_home):
    """Real Gemini registries have been observed recording the identical
    working directory under a different casing than Claude/Codex used for
    the same session (case-insensitive filesystem, e.g. macOS default).
    Before the casefold fix, build_scree's join keys were exact-string, so
    Gemini's differently-cased record silently started its own solo group
    instead of joining the repo-keyed group the other tools shared."""
    home, ws1, _ = scree_home
    variant = str(ws1).replace("proj-a", "PROJ-a")
    assert variant != str(ws1)
    _write(home / ".gemini" / "projects.json",
           json.dumps({"projects": {str(ws1): {}, variant: {}}}))

    result = scree.build_scree(home)
    matches = [g for g in result["groups"] if g["key"] == "github.com/heznpc/proj-a"]
    assert len(matches) == 1
    group = matches[0]
    assert set(group["workspaces"]) == {str(ws1), variant}
    assert group["tools"]["Gemini"] == 2
    assert group["cross_tool"] is True


def test_workspace_only_group_joins_case_variants_without_a_repo_url(tmp_path):
    """No tool in this scenario ever recorded a repo_url (e.g. no git
    remote), so build_scree falls back to its own 'ws:<workspace>' key --
    a separate code path from build_lineage's already-casefolded grouping,
    easy to assume was fixed the same way when it never was."""
    home = tmp_path / "home"
    ws = tmp_path / "work" / "proj-nogit"
    ws.mkdir(parents=True)
    variant = str(ws).replace("proj-nogit", "PROJ-nogit")
    _write(home / ".claude" / "projects" / str(ws).replace("/", "-") / "a.jsonl", _jsonl(
        {"type": "user", "cwd": str(ws)},
    ))
    _write(home / ".gemini" / "projects.json",
           json.dumps({"projects": {variant: {}}}))

    result = scree.build_scree(home)
    ws_groups = [g for g in result["groups"] if g["grouped_by"] == "workspace"]
    assert len(ws_groups) == 1
    group = ws_groups[0]
    assert set(group["workspaces"]) == {str(ws), variant}
    assert group["cross_tool"] is True
    assert set(group["tools"]) == {"Claude", "Gemini"}


def test_vscode_fork_case_duplicate_workspaces_merge_into_one_group(tmp_path):
    """Real VS Code workspaceStorage on this machine independently recorded
    the same project directory twice under different casing (once opened as
    'recipick', once as 'Recipick') -- not a cross-tool scenario, proving
    the casefold gap bites even within a single tool's own records."""
    home = tmp_path / "home"
    ws = tmp_path / "work" / "recipick"
    ws.mkdir(parents=True)
    variant = str(ws).replace("recipick", "Recipick")
    for index, folder in enumerate((str(ws), variant)):
        _write(home / "Library" / "Application Support" / "Code" / "User"
               / "workspaceStorage" / f"h{index}" / "workspace.json",
               json.dumps({"folder": Path(folder).as_uri()}))

    result = scree.build_scree(home)
    ws_groups = [g for g in result["groups"] if g["grouped_by"] == "workspace"]
    assert len(ws_groups) == 1
    assert ws_groups[0]["tools"]["VS Code"] == 2


def test_scree_never_carries_session_content(scree_home):
    home, _, _ = scree_home
    dumped = json.dumps(scree.build_scree(home), ensure_ascii=False)
    assert "SECRET_CODEX_CONTENT" not in dumped
    assert "SECRET_CLAUDE_CONTENT" not in dumped
    assert "SECRET_SUBAGENT_CONTENT" not in dumped
    assert "customTitle" not in dumped


def test_store_statuses_report_missing_tools(scree_home):
    home, _, _ = scree_home
    result = scree.build_scree(home)
    by_name = {s["store"]: s for s in result["stores"]}
    assert by_name["Cursor"]["status"] == "missing"
    assert by_name["Codex"]["count"] == 1
    assert by_name["Claude"]["count"] == 2


@pytest.fixture
def retention_home(tmp_path):
    """보존 판정용: 나이가 통제된 Claude 세션 5개와 살아있는/사라진 워크스페이스."""
    home = tmp_path / "home"
    ws_live = tmp_path / "alive" / "proj"
    ws_live.mkdir(parents=True)
    ws_gone = tmp_path / "gone" / "proj"  # 일부러 만들지 않음
    now = time.time()

    def session(name, workspace, age_days):
        path = (home / ".claude" / "projects"
                / str(workspace).replace("/", "-") / f"{name}.jsonl")
        _write(path, _jsonl({"type": "user", "cwd": str(workspace)}))
        stamp = now - age_days * 86400
        os.utime(path, (stamp, stamp))

    session("s30", ws_live, 30)   # 관측 최고령 → 윈도우 앵커, D-0
    session("s24", ws_live, 24)   # D-6: 살아있는 이야기의 만료 임박
    session("s25", ws_gone, 25)   # D-5: 고아의 만료 임박
    session("s02a", ws_live, 2)   # 안전
    session("s02b", ws_live, 2)
    return home, ws_live, ws_gone


def test_retention_infers_rolling_window(retention_home):
    home, _, _ = retention_home
    retention = scree.build_scree(home)["retention"]
    claude = next(s for s in retention["stores"] if s["store"] == "Claude")
    assert claude["mode"] == "rolling"
    assert claude["window_days"] == 30
    assert claude["stalled"] is False


def test_retention_flags_precarious_boundary(retention_home):
    home, ws_live, ws_gone = retention_home
    expiring = scree.build_scree(home)["retention"]["expiring"]
    assert len(expiring) == 3  # D-0, D-6(살아있음), D-5(고아) — 신선한 세션은 제외
    assert expiring[0]["days_left"] == 0  # 임박순 정렬
    assert all(e["source"].endswith(".jsonl") for e in expiring)  # 보존 실행에 쓸 실물 경로
    alive = [e for e in expiring if e["story_alive"]]
    assert {e["workspace"] for e in alive} == {str(ws_live)}
    gone = next(e for e in expiring if not e["story_alive"])
    assert gone["workspace"] == str(ws_gone)
    assert gone["days_left"] == 5


def test_retention_insufficient_on_small_stores(scree_home):
    home, _, _ = scree_home
    retention = scree.build_scree(home)["retention"]
    claude = next(s for s in retention["stores"] if s["store"] == "Claude")
    assert claude["mode"] == "insufficient"
    assert retention["expiring"] == []


def test_retention_prefers_configured_indefinite_over_guessed_window(retention_home):
    """The bug this guards: a user who set cleanupPeriodDays to effectively
    indefinite a few days ago must never see scree call a 30-day-old, still
    growing session store 'D-day' — that is scree contradicting a fact it
    could have just read instead of guessing."""
    home, _, _ = retention_home
    _write(home / ".claude" / "settings.json", json.dumps({"cleanupPeriodDays": 36500}))
    retention = scree.build_scree(home)["retention"]
    claude = next(s for s in retention["stores"] if s["store"] == "Claude")
    assert claude["mode"] == "configured"
    assert claude["configured_days"] == 36500
    assert "window_days" not in claude
    assert retention["expiring"] == []


def test_retention_uses_configured_window_when_short(retention_home):
    """A real, short configured window is MORE accurate than the observed-age
    guess, not just a way to suppress false positives — every session is
    judged against the real 3-day boundary instead of the guessed 30-day one,
    including the four that are already well past it (negative days_left is
    correct here: they are overdue against the real window, not "about to
    expire" — a stronger signal than the guess would ever have produced)."""
    home, _, _ = retention_home
    _write(home / ".claude" / "settings.json", json.dumps({"cleanupPeriodDays": 3}))
    retention = scree.build_scree(home)["retention"]
    claude = next(s for s in retention["stores"] if s["store"] == "Claude")
    assert claude["mode"] == "configured"
    assert claude["configured_days"] == 3
    expiring = retention["expiring"]
    assert {round(e["days_left"]) for e in expiring} == {1, -21, -22, -27}


def test_retention_local_settings_override_shared_settings(retention_home):
    """settings.local.json overrides settings.json — Claude Code's own
    precedence order, and the only order a local override is worth reading in."""
    home, _, _ = retention_home
    _write(home / ".claude" / "settings.json", json.dumps({"cleanupPeriodDays": 3}))
    _write(home / ".claude" / "settings.local.json", json.dumps({"cleanupPeriodDays": 36500}))
    retention = scree.build_scree(home)["retention"]
    claude = next(s for s in retention["stores"] if s["store"] == "Claude")
    assert claude["configured_days"] == 36500


def test_retention_managed_settings_override_user_settings(retention_home, monkeypatch, tmp_path):
    """Enterprise-managed policy can't be overridden by the user in real
    Claude Code precedence -- even a maximal user override (settings.local.json
    set to "keep forever") must lose to a real managed value."""
    home, _, _ = retention_home
    _write(home / ".claude" / "settings.local.json", json.dumps({"cleanupPeriodDays": 36500}))
    managed_path = tmp_path / "managed-settings.json"
    _write(managed_path, json.dumps({"cleanupPeriodDays": 5}))
    monkeypatch.setattr(scree, "MANAGED_SETTINGS_PATH", managed_path)

    retention = scree.build_scree(home)["retention"]
    claude = next(s for s in retention["stores"] if s["store"] == "Claude")
    assert claude["configured_days"] == 5


@pytest.mark.parametrize("payload", [
    "not json at all",
    json.dumps([1, 2, 3]),
    json.dumps({"cleanupPeriodDays": "forever"}),
    json.dumps({"cleanupPeriodDays": -5}),
    json.dumps({"cleanupPeriodDays": True}),
    json.dumps({}),
])
def test_retention_falls_back_to_heuristic_on_unusable_config(retention_home, payload):
    """Any config shape scree cannot trust falls open to the pre-existing
    observed-age heuristic rather than crashing or silently going quiet."""
    home, _, _ = retention_home
    _write(home / ".claude" / "settings.json", payload)
    retention = scree.build_scree(home)["retention"]
    claude = next(s for s in retention["stores"] if s["store"] == "Claude")
    assert claude["mode"] == "rolling"
    assert claude["window_days"] == 30


def test_retention_missing_config_falls_back_to_heuristic(retention_home):
    """No settings.json at all (the case every pre-existing test already
    exercises) must keep behaving exactly as before this change."""
    home, _, _ = retention_home
    retention = scree.build_scree(home)["retention"]
    claude = next(s for s in retention["stores"] if s["store"] == "Claude")
    assert claude["mode"] == "rolling"


@pytest.mark.parametrize("damage", ["symlink", "fifo", "oversized"])
def test_cleanup_period_rejects_unsafe_or_oversized_user_settings(
        tmp_path, damage):
    home = tmp_path / "home"
    settings = home / ".claude" / "settings.local.json"
    settings.parent.mkdir(parents=True)
    if damage == "symlink":
        outside = tmp_path / "outside-settings.json"
        _write(outside, json.dumps({"cleanupPeriodDays": 3}))
        settings.symlink_to(outside)
    elif damage == "fifo":
        os.mkfifo(settings)
    else:
        settings.write_bytes(
            b'{"cleanupPeriodDays":3,"padding":"'
            + b"x" * scree.CLAUDE_SETTINGS_MAX_BYTES
            + b'"}')

    started = time.monotonic()
    assert scree.read_claude_cleanup_period_days(home) is None
    assert time.monotonic() - started < 1.0


@pytest.fixture
def worktree_home(tmp_path, monkeypatch):
    """앵커 판정용: 실제 git 레포 + 에이전트 워크트리."""
    if not shutil.which("git"):
        pytest.skip("git 미설치 환경")
    # These integration tests assert successful Git evidence. Keep the
    # production 750 ms fail-safe for real scans, while preventing shared CI
    # runner load from turning the fixture into the separately tested
    # registration-unknown path.
    monkeypatch.setattr(scree, "WORKTREE_GIT_COMMAND_TIMEOUT_SECONDS", 5.0)
    home = tmp_path / "home"
    repo = home / "IdeaProjects" / "repoA"
    repo.mkdir(parents=True)
    config = tmp_path / "gitconfig"
    config.write_text("[user]\n\temail = t@example.com\n\tname = t\n"
                      "[init]\n\tdefaultBranch = main\n", encoding="utf-8")
    env = {**os.environ, "HOME": str(home),
           "GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_SYSTEM": "/dev/null"}

    def git(*args, cwd=repo):
        subprocess.run(["git", *args], cwd=cwd, check=True,
                       capture_output=True, env=env)

    git("init", "-q")
    (repo / "f.txt").write_text("x", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "init")
    git("worktree", "add", "-q", str(repo / ".claude" / "worktrees" / "wt1"),
        "-b", "feat1")
    return home, repo, git


def _worktree_records(*workspaces):
    return [{"workspace": str(workspace)} for workspace in workspaces]


def test_worktree_protected_without_remote(worktree_home):
    home, repo, _ = worktree_home
    items = scree.collect_worktrees(home, _worktree_records(repo))["items"]
    wt1 = next(i for i in items if i["path"].endswith("wt1"))
    assert wt1["verdict"] == "protected"  # 원격 어디에도 없는 커밋 = 유일본
    assert wt1["registered"] is True
    assert wt1["unpushed_commits"] >= 1


def test_worktree_rebuildable_after_push_then_dirty_flips_back(worktree_home, tmp_path):
    home, repo, git = worktree_home
    bare = tmp_path / "origin.git"
    git("init", "-q", "--bare", str(bare), cwd=tmp_path)
    git("remote", "add", "origin", str(bare))
    git("push", "-q", "origin", "--all")
    records = _worktree_records(repo)
    items = scree.collect_worktrees(home, records)["items"]
    wt1 = next(i for i in items if i["path"].endswith("wt1"))
    assert wt1["verdict"] == "rebuildable"  # 전부 푸시됨 + clean
    assert wt1["evidence"] == "preview"
    assert wt1["requires_revalidation"] is True  # 파괴적 소비자는 재검증 의무
    (repo / ".claude" / "worktrees" / "wt1" / "new.txt").write_text("d", encoding="utf-8")
    items = scree.collect_worktrees(home, records)["items"]
    wt1 = next(i for i in items if i["path"].endswith("wt1"))
    assert wt1["verdict"] == "protected"  # dirty → 다시 유일본
    assert "requires_revalidation" not in wt1


def test_primary_checkout_stranded_on_feature_branch_is_judged(worktree_home):
    home, repo, git = worktree_home
    records = _worktree_records(repo)
    items = scree.collect_worktrees(home, records)["items"]
    assert not any(i.get("stray_checkout") for i in items)  # main 위에선 이탈 아님
    git("checkout", "-q", "-b", "feature/stranded")
    items = scree.collect_worktrees(home, records)["items"]
    stray = next(i for i in items if i.get("stray_checkout"))
    assert stray["branch"] == "feature/stranded"
    assert stray["verdict"] == "protected"  # 원격에 없는 커밋 = 유일본
    assert stray["path"] == str(repo)


@pytest.mark.parametrize(
    "dirty,unpushed,expected",
    [
        # Both confirmed clean/pushed: the only combination actually safe.
        (False, 0, "rebuildable"),
        # Positive evidence on either side alone is already enough to protect,
        # even with the other signal unknown -- one confirmed risk doesn't
        # need the other check to also have succeeded.
        (True, None, "protected"),
        (None, 5, "protected"),
        (True, 0, "protected"),
        (False, 3, "protected"),
        # Not protected must not be conflated with confirmed safe: if either
        # signal is unknown and neither shows positive evidence, this is the
        # bug scree actually shipped with -- a git command failing partway
        # through (e.g. status succeeds confirming clean, rev-list against
        # remotes fails) used to fall straight through to "rebuildable".
        (False, None, "unreadable"),
        (None, 0, "unreadable"),
        (None, None, "unreadable"),
    ],
)
def test_worktree_verdict_never_calls_partial_information_rebuildable(dirty, unpushed, expected):
    assert scree._worktree_verdict(dirty, unpushed) == expected


def test_worktree_partial_git_failure_is_unreadable_not_rebuildable(worktree_home, monkeypatch):
    """End-to-end proof, not just the isolated helper: collect_worktrees
    itself must produce unreadable when one of its git calls fails, even
    though the repo would otherwise look clean and rebuildable. Pushes the
    fixture's worktree so a real, unpatched run would call it rebuildable,
    then monkeypatches scree._git to fail only the rev-list call -- status
    and log still run for real -- and confirms the verdict flips."""
    home, repo, git = worktree_home
    bare = repo.parent / "origin.git"
    git("init", "-q", "--bare", str(bare), cwd=repo.parent)
    git("remote", "add", "origin", str(bare))
    git("push", "-q", "origin", "--all")

    unpatched = scree._git

    def selectively_failing_git(args, cwd, **kwargs):
        if args and args[0] == "rev-list":
            return None
        return unpatched(args, cwd, **kwargs)

    monkeypatch.setattr(scree, "_git", selectively_failing_git)
    items = scree.collect_worktrees(home, _worktree_records(repo))["items"]
    wt1 = next(i for i in items if i["path"].endswith("wt1"))

    assert wt1["dirty"] is False  # status still ran for real and confirmed clean
    assert wt1["unpushed_commits"] is None  # rev-list was the one forced to fail
    assert wt1["verdict"] == "unreadable"
    assert "requires_revalidation" not in wt1  # that flag is rebuildable-only


def test_worktree_anchor_breaks_are_reported(worktree_home):
    home, repo, git = worktree_home
    (repo / ".claude" / "worktrees" / "ghost").mkdir()
    git("worktree", "add", "-q", str(repo / ".claude" / "worktrees" / "wt2"),
        "-b", "feat2")
    shutil.rmtree(repo / ".claude" / "worktrees" / "wt2")
    result = scree.collect_worktrees(home, _worktree_records(repo))
    ghost = next(i for i in result["items"] if i["path"].endswith("ghost"))
    assert ghost["registered"] is False
    assert any(e["path"].endswith("wt2") for e in result["registered_missing"])
    missing = next(i for i in result["items"] if i["path"].endswith("wt2"))
    assert missing["registered"] is True
    assert missing["verdict"] == "unreadable"


def test_worktree_discovery_never_enumerates_broad_home_roots(worktree_home, monkeypatch):
    home, repo, _ = worktree_home
    broad_roots = {str(home / "IdeaProjects"), str(home / "Documents")}
    original_scandir = os.scandir

    def guarded_scandir(directory):
        assert str(directory) not in broad_roots
        return original_scandir(directory)

    def forbidden_iterdir(_path):
        raise AssertionError("worktree discovery must not use recursive iterdir")

    monkeypatch.setattr(os, "scandir", guarded_scandir)
    monkeypatch.setattr(Path, "iterdir", forbidden_iterdir)

    result = scree.collect_worktrees(home, _worktree_records(repo))
    assert any(item["path"].endswith("wt1") for item in result["items"])


def test_worktree_discovery_accepts_repo_subdir_and_worktree_cwds(worktree_home):
    home, repo, _ = worktree_home
    subdir = repo / "sources" / "feature"
    subdir.mkdir(parents=True)
    worktree = repo / ".claude" / "worktrees" / "wt1"
    nested_worktree_dir = worktree / "nested"
    nested_worktree_dir.mkdir()

    for workspace in (repo, subdir, worktree, nested_worktree_dir):
        result = scree.collect_worktrees(home, _worktree_records(workspace))
        matches = [item for item in result["items"] if item["path"] == str(worktree)]
        assert len(matches) == 1
        assert result["observed_workspaces"] == 1


def test_worktree_discovery_deduplicates_case_aliases_by_container_inode(
        worktree_home, monkeypatch):
    home, repo, git = worktree_home
    git("checkout", "-q", "-b", "feature/alias-proof")
    alias_repo = repo.with_name(repo.name.upper())
    original_open = scree._open_directory_nofollow

    def alias_aware_open(path):
        spelling = str(path)
        mapped = Path(spelling.replace(str(alias_repo), str(repo), 1))
        return original_open(mapped)

    monkeypatch.setattr(scree, "_open_directory_nofollow", alias_aware_open)
    result = scree.collect_worktrees(
        home, _worktree_records(repo, alias_repo),
    )

    worktrees = [item for item in result["items"] if not item.get("stray_checkout")]
    strays = [item for item in result["items"] if item.get("stray_checkout")]
    assert len(worktrees) == 1
    assert len(strays) == 1


def test_unreadable_case_variants_are_not_deduplicated_without_inode_proof(
        monkeypatch):
    upper = {
        "path": "/Volumes/CaseSensitive/Repo/WT", "repo": "/repo",
        "branch": None, "registered": None, "dirty": None,
        "unpushed_commits": None, "last_commit": None,
        "verdict": "unreadable", "evidence": "preview",
    }
    lower = {**upper, "path": "/Volumes/CaseSensitive/Repo/wt"}
    monkeypatch.setattr(
        scree, "_open_directory_nofollow",
        lambda _path: (_ for _ in ()).throw(PermissionError()),
    )

    assert len(scree._dedupe_worktree_items([upper, lower])) == 2
    missing = scree._dedupe_registered_missing([
        {"repo": "/repo", "path": upper["path"]},
        {"repo": "/repo", "path": lower["path"]},
    ])
    assert len(missing) == 2


def test_worktree_discovery_accepts_explicit_workspace_outside_home(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    outside_repo = tmp_path / "mounted-work" / "repo"
    worktree = outside_repo / ".claude" / "worktrees" / "wt"
    worktree.mkdir(parents=True)

    result = scree.collect_worktrees(home, _worktree_records(outside_repo))

    assert [item["path"] for item in result["items"]] == [str(worktree)]
    assert result["observed_workspaces"] == 1


def test_worktree_discovery_deduplicates_and_bounds_exact_probes(tmp_path, monkeypatch):
    workspace = tmp_path.joinpath(*[f"part-{index}" for index in range(30)])
    probes = []

    def missing_open(path):
        probes.append(str(path))
        raise FileNotFoundError(path)

    monkeypatch.setattr(scree, "_open_directory_nofollow", missing_open)
    records = _worktree_records(workspace, Path(str(workspace) + "/."), workspace)
    result = scree.collect_worktrees(tmp_path, records)

    assert result["observed_workspaces"] == 1
    container_probes = [path for path in probes if path.endswith("/.claude/worktrees")]
    repo_anchor_probes = [path for path in probes if not path.endswith("/.claude/worktrees")]
    assert len(container_probes) == scree.WORKTREE_ANCESTOR_PROBE_LIMIT
    assert len(repo_anchor_probes) == scree.WORKTREE_ANCESTOR_PROBE_LIMIT
    assert len(probes) == len(set(probes))
    assert result["truncated"] is True


def test_worktree_discovery_reports_partial_metadata_scope(worktree_home):
    home, repo, _ = worktree_home
    result = scree.collect_worktrees(
        home, _worktree_records(repo, repo, repo / "subdir"),
    )

    assert result["scope"] == "session-metadata"
    assert result["global_complete"] is False
    assert result["observed_workspaces"] == 2
    assert isinstance(result["unreadable"], int)
    assert result["truncated"] is False


def test_worktree_discovery_ignores_symlink_container_and_child(tmp_path):
    home = tmp_path / "home"
    target = tmp_path / "relocated"
    (target / "linked-wt").mkdir(parents=True)

    linked_container_repo = home / "linked-container"
    (linked_container_repo / ".claude").mkdir(parents=True)
    (linked_container_repo / ".claude" / "worktrees").symlink_to(
        target, target_is_directory=True,
    )

    linked_child_repo = home / "linked-child"
    real_container = linked_child_repo / ".claude" / "worktrees"
    real_container.mkdir(parents=True)
    (real_container / "linked-wt").symlink_to(target / "linked-wt", target_is_directory=True)

    result = scree.collect_worktrees(
        home, _worktree_records(linked_container_repo, linked_child_repo),
    )
    assert result["items"] == []


def test_worktree_discovery_does_not_cross_intermediate_symlink(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    real_repo = tmp_path / "real-repo"
    (real_repo / ".claude" / "worktrees" / "wt").mkdir(parents=True)
    alias = home / "repo-alias"
    alias.symlink_to(real_repo, target_is_directory=True)

    result = scree.collect_worktrees(home, _worktree_records(alias))

    assert result["items"] == []
    assert result["unreadable"] >= 1


def test_metadata_known_missing_worktree_is_retained_as_unreadable(tmp_path):
    home = tmp_path / "home"
    repo = home / "repo"
    repo.mkdir(parents=True)
    missing = repo / ".claude" / "worktrees" / "missing"

    result = scree.collect_worktrees(home, _worktree_records(missing / "sources"))
    item = next(entry for entry in result["items"] if entry["path"] == str(missing))

    assert item["registered"] is None
    assert item["verdict"] == "unreadable"


def test_repo_metadata_recovers_registered_child_after_container_disappears(
        worktree_home):
    home, repo, _ = worktree_home
    worktree = repo / ".claude" / "worktrees" / "wt1"
    shutil.rmtree(repo / ".claude" / "worktrees")

    result = scree.collect_worktrees(home, _worktree_records(repo))
    item = next(entry for entry in result["items"] if entry["path"] == str(worktree))

    assert item["registered"] is True
    assert item["verdict"] == "unreadable"
    assert any(entry["path"] == str(worktree)
               for entry in result["registered_missing"])


def test_metadata_known_symlink_worktree_is_retained_but_never_followed(tmp_path):
    home = tmp_path / "home"
    repo = home / "repo"
    container = repo / ".claude" / "worktrees"
    container.mkdir(parents=True)
    target = tmp_path / "elsewhere"
    target.mkdir()
    linked = container / "linked"
    linked.symlink_to(target, target_is_directory=True)

    result = scree.collect_worktrees(home, _worktree_records(linked))
    item = next(entry for entry in result["items"] if entry["path"] == str(linked))

    assert item["registered"] is None
    assert item["verdict"] == "unreadable"


def test_git_cwd_identity_change_discards_query_output(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    moved = tmp_path / "repo-before-swap"

    def swapping_run(*_args, **_kwargs):
        repo.rename(moved)
        repo.mkdir()
        return subprocess.CompletedProcess([], 0, "apparently-valid", "")

    monkeypatch.setattr(subprocess, "run", swapping_run)
    assert scree._git(["status", "--porcelain"], repo) is None


def test_git_forces_system_binary_and_disables_optional_fsmonitor(
        tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    observed = {}

    def recording_run(command, **kwargs):
        observed["command"] = command
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(subprocess, "run", recording_run)

    assert scree._git(["status", "--porcelain"], repo) == ""
    assert observed["command"][:5] == [
        "/usr/bin/git", "--no-optional-locks",
        "-c", "core.fsmonitor=false", "status",
    ]


def test_git_does_not_execute_hostile_repo_fsmonitor_or_leave_setsid_child(
        worktree_home):
    _, repo, git = worktree_home
    marker = repo.parent / "fsmonitor-invoked"
    child_pid_file = repo.parent / "fsmonitor-child.pid"
    hook = repo.parent / "hostile-fsmonitor.py"
    hook.write_text(
        f"#!{sys.executable}\n"
        "import os\n"
        "import subprocess\n"
        "import sys\n"
        "import time\n"
        "from pathlib import Path\n"
        f"marker = Path({str(marker)!r})\n"
        f"pid_file = Path({str(child_pid_file)!r})\n"
        "if '--detached-child' in sys.argv:\n"
        "    os.setsid()\n"
        "    pid_file.write_text(str(os.getpid()))\n"
        "    time.sleep(30)\n"
        "    raise SystemExit(0)\n"
        "marker.write_text('invoked')\n"
        "subprocess.Popen(\n"
        "    [sys.executable, __file__, '--detached-child'],\n"
        "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,\n"
        "    stderr=subprocess.DEVNULL, close_fds=True)\n"
        "for _ in range(100):\n"
        "    if pid_file.exists():\n"
        "        break\n"
        "    time.sleep(0.01)\n"
        "print('fsmonitor-token')\n",
        encoding="utf-8",
    )
    hook.chmod(0o755)
    git("config", "core.fsmonitor", str(hook))

    try:
        assert scree._git(["status", "--porcelain"], repo, timeout=2.0) is not None
        time.sleep(0.05)
        assert not marker.exists()
        assert not child_pid_file.exists()
    finally:
        if child_pid_file.exists():
            try:
                child_pid = int(child_pid_file.read_text())
                os.killpg(child_pid, signal.SIGKILL)
            except (OSError, ValueError):
                pass


def test_worktree_budget_exhaustion_keeps_known_item_unreadable(
        worktree_home, monkeypatch):
    home, repo, _ = worktree_home
    monkeypatch.setattr(scree, "WORKTREE_GIT_BUDGET_SECONDS", 0.0)

    result = scree.collect_worktrees(home, _worktree_records(repo))
    wt1 = next(item for item in result["items"] if item["path"].endswith("wt1"))

    assert wt1["verdict"] == "unreadable"
    assert wt1["registered"] is None
    assert result["unreadable"] >= 1
    assert result["truncated"] is True


def test_worktree_command_timeout_never_exceeds_remaining_total_budget(monkeypatch):
    ticks = iter((10.0, 14.9, 14.95))
    observed = {}

    def fake_git(args, cwd, *, timeout):
        observed["timeout"] = timeout
        return "ok"

    monkeypatch.setattr(scree, "WORKTREE_GIT_BUDGET_SECONDS", 5.0)
    monkeypatch.setattr(scree.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(scree, "_git", fake_git)

    budget = scree._WorktreeGitBudget.start()
    assert budget.run(["status"], Path("/repo")) == "ok"
    assert observed["timeout"] == pytest.approx(0.1)


def test_worktree_list_failure_keeps_registration_unknown(worktree_home, monkeypatch):
    home, repo, _ = worktree_home
    unpatched = scree._git

    def fail_registry_only(args, cwd, **kwargs):
        if args[:2] == ["worktree", "list"]:
            return None
        return unpatched(args, cwd, **kwargs)

    monkeypatch.setattr(scree, "_git", fail_registry_only)
    result = scree.collect_worktrees(home, _worktree_records(repo))
    wt1 = next(item for item in result["items"] if item["path"].endswith("wt1"))

    assert wt1["registered"] is None
    assert wt1["verdict"] == "protected"
    assert result["unreadable"] >= 1
    assert result["truncated"] is False


def test_empty_container_registry_failure_is_counted_unreadable(tmp_path, monkeypatch):
    home = tmp_path / "home"
    repo = home / "repo"
    (repo / ".claude" / "worktrees").mkdir(parents=True)
    monkeypatch.setattr(scree, "_git", lambda *_args, **_kwargs: None)

    result = scree.collect_worktrees(home, _worktree_records(repo))

    assert result["items"] == []
    assert result["unreadable"] >= 1


def test_isolated_worktree_discovery_returns_child_result(worktree_home):
    home, repo, _ = worktree_home

    result = scree.collect_worktrees_isolated(
        home, _worktree_records(repo), timeout_seconds=3.0,
    )

    assert any(item["path"].endswith("wt1") for item in result["items"])
    assert result["truncated"] is False


def test_isolated_worktree_worker_stays_in_root_process_group(
        tmp_path, monkeypatch):
    def report_process_group(_home, records):
        result = scree._metadata_worktree_fallback(records)
        result.update({"truncated": False, "unreadable": 0,
                       "worker_leaked": False,
                       "worker_pgid": os.getpgrp()})
        return result

    monkeypatch.setattr(scree, "collect_worktrees", report_process_group)
    result = scree.collect_worktrees_isolated(
        tmp_path, [], timeout_seconds=1.0,
    )

    assert result["worker_pgid"] == os.getpgrp()


def test_isolated_worktree_timeout_returns_metadata_placeholders_without_waiting(
        tmp_path, monkeypatch):
    home = tmp_path / "home"
    known = home / "repo" / ".claude" / "worktrees" / "known"

    def blocking_open(_path):
        time.sleep(5)
        raise AssertionError("isolated worker should have been terminated")

    monkeypatch.setattr(scree, "_open_directory_nofollow", blocking_open)
    started = time.monotonic()
    result = scree.collect_worktrees_isolated(
        home, _worktree_records(known / "src"), timeout_seconds=0.05,
    )

    assert time.monotonic() - started < 1.0
    assert result["truncated"] is True
    placeholder = next(item for item in result["items"] if item["path"] == str(known))
    assert placeholder["registered"] is None
    assert placeholder["verdict"] == "unreadable"


def test_isolated_worktree_timeout_terminates_spawned_descendants(
        tmp_path, monkeypatch):
    child_pid_file = tmp_path / "descendant.pid"

    def spawn_descendant_then_hang(_home, records):
        child = subprocess.Popen(["/bin/sleep", "30"])
        child_pid_file.write_text(str(child.pid), encoding="utf-8")
        time.sleep(30)
        return scree._metadata_worktree_fallback(records)

    monkeypatch.setattr(scree, "collect_worktrees", spawn_descendant_then_hang)

    result = scree.collect_worktrees_isolated(
        tmp_path, [], timeout_seconds=0.10)

    assert result["truncated"] is True
    assert child_pid_file.exists()
    descendant = int(child_pid_file.read_text())
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        try:
            os.kill(descendant, 0)
        except ProcessLookupError:
            break
        time.sleep(0.01)
    else:
        try:
            os.kill(descendant, signal.SIGKILL)
        except ProcessLookupError:
            pass
        pytest.fail("isolated timeout left its spawned descendant alive")


@pytest.mark.skipif(
    not hasattr(signal, "pthread_sigmask"),
    reason="requires POSIX per-thread signal masks",
)
def test_isolated_worktree_sigterm_during_parent_setup_kills_shared_root_group(
        tmp_path):
    """Cancellation in the post-fork setup window must reach git children.

    The worker can already have spawned git while the parent is still making
    its result pipe nonblocking. Run the reproducer in a disposable process
    group so the test can deliver the same root-group SIGTERM as
    LocalProcessRunner without risking pytest's own group.
    """
    setup_marker = tmp_path / "parent-setup"
    descendant_pid_file = tmp_path / "descendant.pid"
    program = f"""
import os
import subprocess
import time
from pathlib import Path
import scree

setup_marker = Path({str(setup_marker)!r})
descendant_pid_file = Path({str(descendant_pid_file)!r})
real_set_blocking = os.set_blocking

def delayed_set_blocking(fd, blocking):
    setup_marker.write_text("ready", encoding="utf-8")
    time.sleep(0.30)
    return real_set_blocking(fd, blocking)

def spawn_descendant_then_hang(_home, records):
    child = subprocess.Popen(["/bin/sleep", "30"])
    descendant_pid_file.write_text(str(child.pid), encoding="utf-8")
    time.sleep(30)
    return scree._metadata_worktree_fallback(records)

os.set_blocking = delayed_set_blocking
scree.collect_worktrees = spawn_descendant_then_hang
scree.collect_worktrees_isolated(Path({str(tmp_path)!r}), [], timeout_seconds=30)
"""
    environment = dict(os.environ)
    scripts = str(Path(scree.__file__).resolve().parent)
    environment["PYTHONPATH"] = scripts
    process = subprocess.Popen(
        [os.environ.get("PYTHON", "python3"), "-c", program],
        env=environment,
        start_new_session=True,
    )
    descendant = None
    try:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if setup_marker.exists() and descendant_pid_file.exists():
                descendant = int(descendant_pid_file.read_text(encoding="utf-8"))
                break
            if process.poll() is not None:
                pytest.fail(f"race reproducer exited early: {process.returncode}")
            time.sleep(0.01)
        assert descendant is not None, "worker did not reach the cancellation window"

        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=3.0)

        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            try:
                os.kill(descendant, 0)
            except ProcessLookupError:
                break
            time.sleep(0.01)
        else:
            pytest.fail("setup-window SIGTERM left the worker descendant alive")
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=1.0)
        if descendant is not None:
            try:
                os.kill(descendant, signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.parametrize("mode", ["worktree", "sessions", "workspace"])
def test_root_group_sigkill_reaches_every_isolated_worker_generation(
        tmp_path, mode):
    def pid_exists(pid):
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False

    marker = tmp_path / f"{mode}.pid"
    program = r'''
import os
import pathlib
import subprocess
import sys
import time
sys.path.insert(0, sys.argv[1])
import scree

mode = sys.argv[2]
marker = pathlib.Path(sys.argv[3])

def spawn_then_block():
    child = subprocess.Popen(["/bin/sleep", "30"])
    staging = marker.with_name(marker.name + ".tmp")
    staging.write_text(str(child.pid), encoding="utf-8")
    staging.replace(marker)
    time.sleep(30)

if mode == "worktree":
    def blocked(_home, records):
        spawn_then_block()
        return scree._metadata_worktree_fallback(records)
    scree.collect_worktrees = blocked
    scree.collect_worktrees_isolated(pathlib.Path("/tmp"), [], timeout_seconds=30)
elif mode == "sessions":
    def blocked(_home, limit=0):
        spawn_then_block()
        return {"total": 0, "sessions": [],
                "coverage": {"complete": False, "stores": []}}
    scree.build_sessions = blocked
    scree._build_sessions_isolated(pathlib.Path("/tmp"), time.monotonic() + 30)
else:
    original_stat = scree.os.stat
    def blocked(path, *args, **kwargs):
        if path == "/modore-dead-workspace":
            spawn_then_block()
        return original_stat(path, *args, **kwargs)
    scree.os.stat = blocked
    scree._workspace_location_statuses_isolated(["/modore-dead-workspace"])
'''
    process = subprocess.Popen(
        [sys.executable, "-c", program, str(Path(scree.__file__).parent),
         mode, str(marker)],
        start_new_session=True,
    )
    descendant = None
    try:
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if marker.exists():
                descendant = int(marker.read_text(encoding="utf-8"))
                break
            if process.poll() is not None:
                pytest.fail(f"{mode} reproducer exited early: {process.returncode}")
            time.sleep(0.01)
        assert descendant is not None

        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=3)
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline and pid_exists(descendant):
            time.sleep(0.01)
        assert not pid_exists(descendant), f"{mode} left descendant {descendant}"
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=1)
        if descendant is not None and pid_exists(descendant):
            os.kill(descendant, signal.SIGKILL)


@pytest.mark.parametrize(
    "mode", ["worktree", "sessions", "workspace", "content", "search-batch", "auxiliary"])
def test_isolated_post_fork_setup_failure_closes_pipe_and_reaps_worker(
        tmp_path, monkeypatch, mode):
    real_pipe = os.pipe
    real_fork = os.fork
    real_set_blocking = os.set_blocking
    helper_pipe: list[int] = []
    child_pids: list[int] = []

    def tracked_pipe():
        pair = real_pipe()
        if not helper_pipe:
            helper_pipe.extend(pair)
        return pair

    def tracked_fork():
        pid = real_fork()
        if pid > 0:
            child_pids.append(pid)
        return pid

    def fail_helper_reader(descriptor, blocking):
        if helper_pipe and descriptor == helper_pipe[0]:
            raise OSError("injected nonblocking setup failure")
        return real_set_blocking(descriptor, blocking)

    monkeypatch.setattr(scree.os, "pipe", tracked_pipe)
    monkeypatch.setattr(scree.os, "fork", tracked_fork)
    monkeypatch.setattr(scree.os, "set_blocking", fail_helper_reader)

    if mode == "worktree":
        assert scree.collect_worktrees_isolated(
            tmp_path, [], timeout_seconds=2)["truncated"] is True
    elif mode == "sessions":
        assert scree._build_sessions_isolated(
            tmp_path, time.monotonic() + 2)["coverage"]["complete"] is False
    elif mode == "workspace":
        statuses, complete = scree._workspace_location_statuses_isolated(
            [str(tmp_path)])
        assert statuses == {str(tmp_path): None}
        assert complete is False
    elif mode == "content":
        payload, status = scree._isolated_content_json(
            time.monotonic() + 2, lambda: {"ok": True})
        assert payload is None
        assert status == "unreadable"
    elif mode == "search-batch":
        rows = scree._search_batch_isolated(
            [str(tmp_path / "unused")], "needle", raw=False, home=tmp_path,
            deadline=time.monotonic() + 2, match_budget=0, first=False)
        assert rows == [([], "unreadable", 0)]
    else:
        receipts, observations, coverage = (
            scree._read_evidence_auxiliary_isolated(
                tmp_path, time.monotonic() + 2))
        assert receipts == [] and observations == []
        assert coverage["complete"] is False

    assert len(child_pids) == 1
    with pytest.raises(ChildProcessError):
        os.waitpid(child_pids[0], os.WNOHANG)
    assert len(helper_pipe) == 2
    for descriptor in helper_pipe:
        with pytest.raises(OSError):
            os.fstat(descriptor)


def test_worker_cleanup_snapshot_failure_is_incomplete_even_after_direct_reap(
        monkeypatch):
    pid = os.fork()
    if pid == 0:
        time.sleep(30)
        os._exit(0)
    monkeypatch.setattr(scree, "_process_descendants", lambda _pid: None)

    result = scree._terminate_worktree_worker(pid)

    assert result is False
    with pytest.raises(ChildProcessError):
        os.waitpid(pid, os.WNOHANG)


@pytest.mark.parametrize("raw,expected", [
    ("git@github.com:heznpc/proj-a.git", "github.com/heznpc/proj-a"),
    ("https://github.com/heznpc/proj-a.git", "github.com/heznpc/proj-a"),
    ("ssh://git@github.com:22/heznpc/proj-a", "github.com/heznpc/proj-a"),
])
def test_repo_url_normalization(raw, expected):
    assert scree.normalize_repo_url(raw) == expected


def test_lineage_classifies_paths_and_case_ghosts(tmp_path):
    """세션 기록 속 작업 경로의 보편 사실: 현존/git 여부 + 케이스 유령 병합."""
    home = tmp_path / "home"
    ws_plain = tmp_path / "Work" / "proj-a"
    ws_plain.mkdir(parents=True)
    ws_git = tmp_path / "Work" / "proj-b"
    (ws_git / ".git").mkdir(parents=True)
    ws_gone = tmp_path / "gone" / "proj-c"  # 세션 기록만 남은 소멸 경로
    variant = str(ws_plain).replace("proj-a", "PROJ-A")  # macOS 케이스 유령
    proj = home / ".claude" / "projects" / "p"
    _write(proj / "s1.jsonl", _jsonl({"type": "user", "cwd": str(ws_plain)}))
    _write(proj / "s2.jsonl", _jsonl({"type": "user", "cwd": variant}))
    _write(proj / "s3.jsonl", _jsonl({"type": "user", "cwd": str(ws_git)}))
    _write(proj / "s4.jsonl", _jsonl({"type": "user", "cwd": str(ws_gone)}))

    lineage = scree.build_scree(home)["lineage"]
    assert lineage["summary"] == {"total": 3, "alive_git": 1, "alive_plain": 1,
                                  "vanished": 1, "unknown": 0,
                                  "case_ghosts": 1}
    ghost = next(p for p in lineage["paths"] if p.get("case_variants"))
    assert sorted(ghost["case_variants"]) == sorted([str(ws_plain), variant])
    assert ghost["exists"] is True and ghost["has_git"] is False
    gone = next(p for p in lineage["paths"] if not p["exists"])
    assert gone["path"] == str(ws_gone) and gone["has_git"] is False


# ---- preserve: the one deliberate content-touching path ----------------

def test_mask_text_redacts_known_secret_shapes(tmp_path):
    home = tmp_path / "home"
    masked = scree.mask_text(
        "contact me at ren@example.com, key sk-abcdefghijklmnopqrst, "
        f"token ghp_abcdefghijklmnopqrstuvwx, path {home}/proj, "
        "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.dQw4w9WgXcQ_dQw4w9WgXcQ, "
        "-----BEGIN RSA PRIVATE KEY-----\nMIIBogIBAA==\n-----END RSA PRIVATE KEY-----",
        home,
    )
    assert "ren@example.com" not in masked and "<email-redacted>" in masked
    assert "sk-abcdefghijklmnopqrst" not in masked and "<api-key-redacted>" in masked
    assert "ghp_abcdefghijklmnopqrstuvwx" not in masked
    assert str(home) not in masked and "~/proj" in masked
    assert "eyJhbGciOiJIUzI1NiJ9" not in masked and "<jwt-redacted>" in masked
    assert "MIIBogIBAA==" not in masked and "<private-key-redacted>" in masked


def test_preserve_masks_by_default_and_raw_opts_out(tmp_path):
    home = tmp_path / "home"
    session = home / ".claude" / "projects" / "p" / "s.jsonl"
    _write(session, _jsonl(
        {"type": "user", "message": {"role": "user",
         "content": [{"type": "text", "text": "my email is secret@example.com"}]}},
    ))
    masked = scree.render_preserve(session, home, raw=False)
    assert "secret@example.com" not in masked
    assert "<email-redacted>" in masked
    raw = scree.render_preserve(session, home, raw=True)
    assert "secret@example.com" in raw


def test_preserve_is_single_file_only_no_bulk_export():
    # No parameter accepts a directory, glob, or list — the function signature
    # itself is the single-session guarantee, not a runtime check.
    import inspect
    params = list(inspect.signature(scree.render_preserve).parameters)
    assert params == ["source", "home", "raw"]


def test_preserve_refuses_oversized_file(tmp_path, monkeypatch):
    session = tmp_path / "big.jsonl"
    session.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(scree, "MAX_PRESERVE_BYTES", 1)
    with pytest.raises(ValueError, match="exceeds"):
        scree.render_preserve(session, tmp_path, raw=False)


def test_preserve_missing_source_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        scree.render_preserve(tmp_path / "nope.jsonl", tmp_path, raw=False)


def test_cli_preserve_writes_masked_file(tmp_path, capsys):
    home = tmp_path / "home"
    session = home / "s.jsonl"
    _write(session, _jsonl(
        {"type": "user", "message": {"role": "user",
         "content": [{"type": "text", "text": "call me at ren@example.com"}]}},
    ))
    out = tmp_path / "out.md"
    rc = scree.main(["preserve", str(session), "--home", str(home), "--out", str(out)])
    assert rc == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt == {
        "status": "preserved", "output": str(out), "masked": True,
    }
    assert "ren@example.com" not in out.read_text(encoding="utf-8")
    assert "<email-redacted>" in out.read_text(encoding="utf-8")
    assert out.stat().st_mode & 0o777 == 0o600


def test_cli_preserve_creates_missing_output_directory(tmp_path, capsys):
    """--out into a not-yet-existing directory (e.g. a first-time export
    location, such as the app's own preserve output folder) must not crash
    with an uncaught FileNotFoundError -- same clean failure/success
    contract preserve already has on the read side."""
    home = tmp_path / "home"
    session = home / "s.jsonl"
    _write(session, _jsonl(
        {"type": "user", "message": {"role": "user", "content": "hi"}},
    ))
    out = tmp_path / "nested" / "does" / "not" / "exist" / "out.md"
    rc = scree.main(["preserve", str(session), "--home", str(home), "--out", str(out)])
    assert rc == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["output"] == str(out)
    assert out.is_file()
    assert "hi" in out.read_text(encoding="utf-8")
    assert out.parent.stat().st_uid == os.geteuid()


@pytest.mark.parametrize("collision", ["file", "symlink"])
def test_cli_preserve_never_replaces_an_existing_output_name(
        tmp_path, capsys, collision):
    home = tmp_path / "home"
    session = home / "s.jsonl"
    _write(session, _jsonl(
        {"type": "user", "message": {"role": "user", "content": "new export"}},
    ))
    requested = tmp_path / "out.md"
    outside = tmp_path / "outside.md"
    if collision == "file":
        requested.write_text("KEEP_EXISTING", encoding="utf-8")
    else:
        outside.write_text("KEEP_TARGET", encoding="utf-8")
        requested.symlink_to(outside)

    rc = scree.main([
        "preserve", str(session), "--home", str(home),
        "--out", str(requested),
    ])

    assert rc == 0
    receipt = json.loads(capsys.readouterr().out)
    actual = Path(receipt["output"])
    assert actual != requested
    assert actual.parent == requested.parent
    assert actual.read_text(encoding="utf-8").find("new export") >= 0
    assert actual.stat().st_mode & 0o777 == 0o600
    if collision == "file":
        assert requested.read_text(encoding="utf-8") == "KEEP_EXISTING"
    else:
        assert requested.is_symlink()
        assert outside.read_text(encoding="utf-8") == "KEEP_TARGET"


def test_preserve_collision_at_name_max_creates_a_private_sibling(tmp_path):
    parent = tmp_path.resolve()
    requested = parent / (("a" * 252) + ".md")
    requested.write_text("KEEP_EXISTING", encoding="utf-8")

    actual = scree._write_preserve_output(requested, "new export")

    assert actual != requested
    assert actual.suffix == ".md"
    assert scree._filesystem_name_units(actual.name) <= os.pathconf(
        parent, "PC_NAME_MAX")
    assert actual.read_text(encoding="utf-8") == "new export"
    assert actual.stat().st_mode & 0o777 == 0o600
    assert requested.read_text(encoding="utf-8") == "KEEP_EXISTING"


@pytest.mark.parametrize("mutation", ["content", "mode"])
def test_preserve_fails_if_its_open_inode_changes_before_success(
        tmp_path, monkeypatch, mutation):
    destination = tmp_path.resolve() / "out.md"
    original_stat = os.stat
    mutated = False

    def mutate_at_namespace_check(path, *args, **kwargs):
        nonlocal mutated
        if (not mutated and path == destination.name
                and kwargs.get("dir_fd") is not None):
            mutated = True
            if mutation == "content":
                descriptor = os.open(
                    path, os.O_WRONLY | os.O_TRUNC,
                    dir_fd=kwargs["dir_fd"])
                try:
                    os.write(descriptor, b"ATTACKER CONTENT")
                finally:
                    os.close(descriptor)
            else:
                os.chmod(path, 0o644, dir_fd=kwargs["dir_fd"])
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", mutate_at_namespace_check)

    with pytest.raises(ValueError, match="changed during creation"):
        scree._write_preserve_output(destination, "EXPECTED CONTENT")

    assert mutated is True
    assert not destination.exists()


def test_cli_preserve_rejects_output_parent_not_owned_by_current_user(
        tmp_path, capsys, monkeypatch):
    home = tmp_path / "home"
    session = home / "s.jsonl"
    _write(session, _jsonl(
        {"type": "user", "message": {"role": "user", "content": "hello"}},
    ))
    parent = tmp_path / "exports"
    parent.mkdir()
    monkeypatch.setattr(os, "geteuid", lambda: parent.stat().st_uid + 1)

    rc = scree.main([
        "preserve", str(session), "--home", str(home),
        "--out", str(parent / "out.md"),
    ])

    assert rc == 1
    assert "not owned" in capsys.readouterr().err
    assert list(parent.iterdir()) == []


def test_cli_report_default_unchanged_without_subcommand(tmp_path, capsys):
    home = tmp_path / "home"
    home.mkdir()
    rc = scree.main(["--json", "--home", str(home)])
    assert rc == 0
    parsed = json.loads(capsys.readouterr().out)
    assert "groups" in parsed and "retention" in parsed


# --- bind: 세션↔워크스페이스 결합 -------------------------------------------


@pytest.fixture
def bind_home(tmp_path):
    """레포 1개 + 그 레포의 worktree 1개. Claude 세션은 cwd만, Codex 세션은
    자기 헤더에 remote URL을 적어둔 상태 — 실제 두 공급자의 차이 그대로."""
    home = tmp_path / "home"
    repo = tmp_path / "work" / "flowship"
    worktree = repo / ".claude" / "worktrees" / "wt-1"
    other = tmp_path / "work" / "unrelated"
    for path in (repo, worktree, other):
        path.mkdir(parents=True, exist_ok=True)

    # Claude: 본체 세션 1개(서브에이전트 2개) + worktree 세션 1개 + 무관 세션 1개
    proj = home / ".claude" / "projects" / "-slug-flowship"
    _write(proj / "sess-main.jsonl", _jsonl({"cwd": str(repo), "gitBranch": "main"}))
    for i in range(2):
        _write(proj / "sess-main" / "subagents" / f"agent-{i}.jsonl", _jsonl({"x": i}))
    _write(proj / "sess-wt.jsonl", _jsonl({"cwd": str(worktree)}))
    _write(home / ".claude" / "projects" / "-slug-other" / "sess-other.jsonl",
           _jsonl({"cwd": str(other)}))

    # Codex: remote URL로 묶이는 세션 1개 + cwd로만 묶이는 세션 1개 + 무관 1개
    sessions = home / ".codex" / "sessions"
    _write(sessions / "rollout-a.jsonl", _jsonl({
        "type": "session_meta",
        "payload": {"id": "codex-a", "cwd": str(other),
                    "git": {"repository_url": "git@github.com:heznpc/flowship.git"}},
    }))
    _write(sessions / "rollout-b.jsonl", _jsonl({
        "type": "session_meta", "payload": {"id": "codex-b", "cwd": str(repo), "git": {}},
    }))
    _write(sessions / "rollout-c.jsonl", _jsonl({
        "type": "session_meta", "payload": {"id": "codex-c", "cwd": str(other), "git": {}},
    }))
    return {"home": home, "repo": repo, "worktree": worktree, "other": other}


def test_bind_always_reports_that_an_assessment_happened(bind_home):
    """`assessed`가 이 출력의 존재 이유다. 빈 목록 하나로는 '바인더가 돌았고
    아무것도 없었다'와 '바인더가 안 돌았다'를 구분할 수 없고, 둘을 같게 다루는
    소비자는 아무도 확인하지 않은 워크스페이스를 지운다."""
    nothing = scree.build_bindings(bind_home["home"], str(bind_home["other"] / "nope"))
    assert nothing["assessed"] is True
    assert nothing["bindings"] == []


def test_bind_matches_codex_by_recorded_remote_url_not_path(bind_home):
    """Codex 세션 A는 다른 디렉터리에서 실행됐지만 자기 헤더에 이 레포의 remote를
    적어뒀다. 경로만 보는 결합이 놓치는 바로 그 경우."""
    out = scree.build_bindings(bind_home["home"], str(bind_home["repo"]),
                               repo_url="https://github.com/heznpc/flowship")
    by_id = {b["sessionId"]: b for b in out["bindings"]}
    assert "codex-a" in by_id
    assert by_id["codex-a"]["evidence"] == ["remote-url"]
    assert by_id["codex-a"]["confidence"] == "high"


def test_bind_claude_never_reaches_high_from_metadata_alone(bind_home):
    """Claude는 remote URL을 기록하지 않는다. 그래서 공급자 메타데이터만으로는
    high가 나올 수 없고, 이 비대칭이 바인더를 공급자별로 나눈 이유다."""
    out = scree.build_bindings(bind_home["home"], str(bind_home["repo"]),
                               repo_url="https://github.com/heznpc/flowship")
    claude = [b for b in out["bindings"] if b["provider"] == "claude"]
    assert claude, "cwd가 일치하는 Claude 세션은 잡혀야 한다"
    assert all(b["confidence"] == "medium" for b in claude)


def test_bind_includes_worktree_sessions_of_the_same_repo(bind_home):
    """레포를 은퇴시키면 그 레포의 worktree에서 오간 대화도 똑같이 고립된다.
    이 맥에서 실제로 고아가 된 세션은 전부 worktree 쪽이었다."""
    out = scree.build_bindings(bind_home["home"], str(bind_home["repo"]))
    ids = {b["sessionId"] for b in out["bindings"]}
    assert "sess-wt" in ids


def test_bind_carries_subagent_transcripts(bind_home):
    """공급자 정리는 최상위 파일만 지우고 하위 트리는 남긴다. 최상위만 복사하는
    번들은 보존한 기록의 작은 쪽만 보존한다."""
    out = scree.build_bindings(bind_home["home"], str(bind_home["repo"]))
    main = next(b for b in out["bindings"] if b["sessionId"] == "sess-main")
    assert len(main["subtranscripts"]) == 2
    assert main["sizeBytes"] > 0


def test_bind_excludes_unrelated_workspaces(bind_home):
    out = scree.build_bindings(bind_home["home"], str(bind_home["repo"]))
    ids = {b["sessionId"] for b in out["bindings"]}
    assert "sess-other" not in ids
    assert "codex-c" not in ids


def test_bind_works_after_the_workspace_is_deleted(bind_home):
    """고아 세션은 경로가 사라진 뒤에야 문제가 된다. 기록된 cwd 문자열로 묶기
    때문에 결합은 삭제 후에도 성립해야 한다."""
    shutil.rmtree(bind_home["repo"])
    out = scree.build_bindings(bind_home["home"], str(bind_home["repo"]))
    assert out["assessed"] is True
    assert {b["sessionId"] for b in out["bindings"]} >= {"sess-main", "sess-wt", "codex-b"}


def test_bind_deep_scan_finds_file_access_but_stays_low(bind_home):
    """본문 스캔은 파일을 읽지만 내보내는 것은 증거 유형뿐이다. 그리고 경로를
    읽었다는 사실은 방문을 증명할 뿐 소유를 증명하지 않으므로 low에 머문다."""
    stray = bind_home["home"] / ".claude" / "projects" / "-slug-stray" / "sess-stray.jsonl"
    _write(stray, _jsonl({"cwd": str(bind_home["other"])},
                         {"tool": "Read", "path": f"{bind_home['repo']}/README.md"}))
    shallow = scree.build_bindings(bind_home["home"], str(bind_home["repo"]))
    assert "sess-stray" not in {b["sessionId"] for b in shallow["bindings"]}

    deep = scree.build_bindings(bind_home["home"], str(bind_home["repo"]), deep=True)
    found = next(b for b in deep["bindings"] if b["sessionId"] == "sess-stray")
    assert found["evidence"] == ["file-access"]
    assert found["confidence"] == "low"


def test_bind_does_not_rescan_sessions_already_matched_by_cwd(bind_home):
    """cwd로 이미 묶인 세션은 본문을 읽어도 얻을 게 없다. deep 스캔을 켜도
    증거가 늘지 않아야 비용이 정당화된다."""
    out = scree.build_bindings(bind_home["home"], str(bind_home["repo"]), deep=True)
    main = next(b for b in out["bindings"] if b["sessionId"] == "sess-main")
    assert main["evidence"] == ["working-directory"]


def test_bind_emits_no_transcript_content(bind_home):
    """report의 metadata-only 계약을 bind가 대신 깨서는 안 된다. 본문을 읽되
    출력에는 세션 id·증거 유형·크기만 남는다."""
    secret = "SUPER-SECRET-PROMPT-TEXT"
    _write(bind_home["home"] / ".claude" / "projects" / "-slug-flowship" / "sess-secret.jsonl",
           _jsonl({"cwd": str(bind_home["repo"])}, {"text": secret}))
    blob = json.dumps(scree.build_bindings(
        bind_home["home"], str(bind_home["repo"]), deep=True), ensure_ascii=False)
    assert secret not in blob


def test_bind_cli_prints_json(bind_home, capsys):
    rc = scree.main(["bind", str(bind_home["repo"]), "--home", str(bind_home["home"])])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["assessed"] is True
    assert payload["summary"]["total"] == len(payload["bindings"])


def test_report_still_emits_no_bindings(bind_home):
    """bind는 별도 명령이다. report는 예전 계약 그대로여야 한다."""
    report = scree.build_scree(bind_home["home"])
    assert "bindings" not in report
    assert "assessed" not in report


def test_bind_output_keys_match_the_swift_decoder(bind_home):
    """MothballCore의 `BindReport`가 요구하는 키 이름을 여기서 고정한다.

    이 계약이 깨지면 Swift 쪽은 `notAssessed`로 떨어진다 — 안전한 방향이지만
    조용하다. 모든 아카이브가 차단되기만 하고 이유는 어디에도 안 나오므로,
    깨진 사실을 여기서 잡아야 한다."""
    out = scree.build_bindings(bind_home["home"], str(bind_home["repo"]),
                               repo_url="https://github.com/heznpc/flowship")
    assert {"workspace", "repoUrl", "assessed", "deep", "bindings"} <= set(out)
    entry = out["bindings"][0]
    assert set(entry) == {"provider", "sessionId", "source", "subtranscripts",
                          "evidence", "confidence", "sizeBytes"}
    # 열거형 값도 Swift 쪽 rawValue와 1:1이어야 한다. 모르는 값이 오면
    # Swift 디코더는 바인딩을 조용히 빼는 대신 전체를 실패 처리한다.
    assert entry["provider"] in {"claude", "codex"}
    assert entry["confidence"] in {"high", "medium", "low"}
    for binding in out["bindings"]:
        assert set(binding["evidence"]) <= {"remote-url", "working-directory", "file-access"}


def test_preserve_extracts_codex_content_blocks(tmp_path):
    """Codex는 같은 본문을 방향별로 `input_text`/`output_text`로 나눠 적는다.
    `text`만 찾던 동안 모든 Codex 세션이 빈 export가 됐다 — 이 맥 기준 바인딩
    163개 중 147개가 Codex라 대부분이 여기 해당했다."""
    source = tmp_path / "rollout.jsonl"
    _write(source, _jsonl(
        {"type": "session_meta", "payload": {"id": "c1", "cwd": str(tmp_path)}},
        {"type": "response_item",
         "payload": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": "사용자가 물어본 것"}]}},
        {"type": "response_item",
         "payload": {"type": "message", "role": "assistant",
                     "content": [{"type": "output_text", "text": "에이전트가 답한 것"}]}},
    ))
    out = scree.render_preserve(source, tmp_path, raw=True)
    assert "사용자가 물어본 것" in out
    assert "에이전트가 답한 것" in out
    assert "no recognizable turns" not in out


def test_preserve_still_extracts_claude_text_blocks(tmp_path):
    source = tmp_path / "session.jsonl"
    _write(source, _jsonl(
        {"cwd": str(tmp_path)},
        {"message": {"role": "assistant", "content": [{"type": "text", "text": "클로드 응답"}]}},
    ))
    assert "클로드 응답" in scree.render_preserve(source, tmp_path, raw=True)


def test_preserve_masks_by_default(tmp_path):
    """마스킹이 기본이라는 계약은 Codex 경로가 열린 뒤에도 그대로여야 한다."""
    source = tmp_path / "rollout.jsonl"
    _write(source, _jsonl(
        {"type": "response_item",
         "payload": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": "연락처는 someone@example.com 입니다"}]}},
    ))
    masked = scree.render_preserve(source, tmp_path, raw=False)
    assert "someone@example.com" not in masked
    assert "someone@example.com" in scree.render_preserve(source, tmp_path, raw=True)


def test_bind_reports_scan_coverage(bind_home):
    """`assessed`는 실행이 끝났다는 말이고 `coverage`는 어디까지 봤다는 말이다.
    얕은 패스는 기록된 작업 디렉터리만 대조하므로, 아무것도 못 찾았다는 건
    "여기서 실행된 세션이 없다"이지 "이 레포를 건드린 세션이 없다"가 아니다.
    부모 디렉터리에서 작업한 레포는 대화가 전부 부모 밑에 기록된다."""
    shallow = scree.build_bindings(bind_home["home"], str(bind_home["repo"]))
    assert shallow["coverage"] == "shallow"
    deep = scree.build_bindings(bind_home["home"], str(bind_home["repo"]), deep=True)
    assert deep["coverage"] == "complete"


def test_bind_coverage_is_reported_even_when_nothing_is_found(bind_home):
    empty = scree.build_bindings(bind_home["home"], str(bind_home["other"] / "nope"))
    assert empty["assessed"] is True
    assert empty["bindings"] == []
    # 소비자가 "못 찾음"과 "없음을 증명함"을 구분하려면 이 필드가 있어야 한다.
    assert empty["coverage"] == "shallow"


def test_deep_scan_reports_truncation_instead_of_claiming_completeness(bind_home, monkeypatch):
    """`deep`는 "깊게 시도함"이고 `complete`는 "끝까지 확인함"이다. 레포 경로는
    50MB 세션의 마지막 줄에 나올 수도 있으므로, 중간에 멈춘 스캔을 완료로 보고하면
    바인딩이 있는 워크스페이스가 빈 결과로 돌아온다."""
    stray = bind_home["home"] / ".claude" / "projects" / "-slug-big" / "big.jsonl"
    _write(stray, _jsonl({"cwd": str(bind_home["other"])}) + "x" * 4096)
    monkeypatch.setattr(scree, "BINDER_SCAN_CEILING_BYTES", 512)
    out = scree.build_bindings(bind_home["home"], str(bind_home["repo"]), deep=True)
    assert out["coverage"] == "truncated"


def test_completed_deep_scan_reports_complete(bind_home):
    out = scree.build_bindings(bind_home["home"], str(bind_home["repo"]), deep=True)
    assert out["coverage"] == "complete"


def test_deep_scan_matches_a_path_split_across_a_read_boundary(bind_home, monkeypatch):
    """청크 경계에 경로가 걸쳐 있으면 전부 읽고도 못 찾는다. 겹침 없이 나눠 읽는
    스캔은 모든 바이트를 읽고도 조용히 불완전하다."""
    target = str(bind_home["repo"])
    # 경로가 1MB 경계를 정확히 가로지르도록 앞을 채운다.
    padding = "y" * ((1 << 20) - len(target) // 2)
    stray = bind_home["home"] / ".claude" / "projects" / "-slug-split" / "split.jsonl"
    _write(stray, _jsonl({"cwd": str(bind_home["other"])}) + padding + target + "\n")
    out = scree.build_bindings(bind_home["home"], target, deep=True)
    assert "split" in {b["sessionId"] for b in out["bindings"]}


# --- coverage 완전성: 실패 경로별 회귀 ------------------------------------


@pytest.fixture
def only_bindable_stores(bind_home, monkeypatch):
    """이 맥에는 Gemini·Kiro·VS Code 저장소가 실제로 있어서 coverage가 항상
    incomplete가 된다. 아래 테스트들은 *다른* 불완전성 원인을 검사하므로,
    바인더 없는 저장소 요인만 제거한 상태에서 본다."""
    monkeypatch.setattr(scree, "unbound_stores_present", lambda home: [])
    return bind_home


@pytest.mark.parametrize("provider", ["claude", "codex", "gemini"])
def test_deep_binders_reject_fifo_and_symlink_session_candidates(
        only_bindable_stores, provider):
    home = only_bindable_stores["home"]
    workspace = str(only_bindable_stores["repo"])
    outside = home.parent / f"outside-{provider}"

    if provider == "claude":
        directory = home / ".claude" / "projects" / "-hostile"
        suffix = ".jsonl"
        _write(outside, _jsonl({"cwd": workspace}))
    elif provider == "codex":
        directory = home / ".codex" / "sessions" / "hostile"
        suffix = ".jsonl"
        _write(outside, _jsonl({
            "type": "session_meta",
            "payload": {"id": "escaped", "cwd": workspace},
        }))
    else:
        directory = home / ".gemini" / "tmp" / "hostile" / "chats"
        suffix = ".json"
        digest = hashlib.sha256(workspace.encode("utf-8")).hexdigest()
        _write(home / ".gemini" / "projects.json",
               json.dumps({"projects": {workspace: {}}}))
        _write(outside, json.dumps({
            "sessionId": "escaped",
            "projectHash": digest,
            "messages": [{"type": "user", "content": workspace}],
        }))

    directory.mkdir(parents=True, exist_ok=True)
    escaped = directory / f"escaped{suffix}"
    escaped.symlink_to(outside)
    fifo = directory / f"blocked{suffix}"
    os.mkfifo(fifo)

    started = time.monotonic()
    out = scree.build_bindings(home, workspace, deep=True)
    elapsed = time.monotonic() - started

    assert elapsed < 2.0
    assert out["coverageDetail"][provider] == "incomplete"
    assert not any(binding["source"] == str(escaped)
                   for binding in out["bindings"])


def test_coverage_is_complete_when_every_bindable_store_was_read(only_bindable_stores):
    out = scree.build_bindings(only_bindable_stores["home"],
                               str(only_bindable_stores["repo"]), deep=True)
    assert out["coverage"] == "complete"
    assert out["coverageDetail"]["claude"] == "complete"
    assert out["coverageDetail"]["codex"] == "complete"


def test_unreadable_claude_transcript_makes_coverage_incomplete(only_bindable_stores):
    """선행 읽기가 실패한 파일은 '검사했는데 없었다'가 아니라 '검사하지 못했다'다."""
    blocked = only_bindable_stores["home"] / ".claude" / "projects" / "-slug-locked" / "x.jsonl"
    _write(blocked, _jsonl({"cwd": "/somewhere"}))
    blocked.chmod(0o000)
    try:
        out = scree.build_bindings(only_bindable_stores["home"],
                                   str(only_bindable_stores["repo"]), deep=True)
        assert out["coverageDetail"]["claude"] == "incomplete"
        assert out["coverage"] == "truncated"
    finally:
        blocked.chmod(0o644)


def test_unreadable_codex_rollout_makes_coverage_incomplete(only_bindable_stores):
    blocked = only_bindable_stores["home"] / ".codex" / "sessions" / "locked.jsonl"
    _write(blocked, _jsonl({"type": "session_meta", "payload": {"id": "x", "cwd": "/z"}}))
    blocked.chmod(0o000)
    try:
        out = scree.build_bindings(only_bindable_stores["home"],
                                   str(only_bindable_stores["repo"]), deep=True)
        assert out["coverageDetail"]["codex"] == "incomplete"
        assert out["coverage"] == "truncated"
    finally:
        blocked.chmod(0o644)


def test_unrecognized_codex_header_makes_coverage_incomplete(only_bindable_stores):
    """헤더를 못 알아본 롤아웃은 '없는 후보'가 아니라 '못 읽은 후보'다."""
    _write(only_bindable_stores["home"] / ".codex" / "sessions" / "weird.jsonl",
           _jsonl({"type": "something_else", "payload": {}}))
    out = scree.build_bindings(only_bindable_stores["home"],
                               str(only_bindable_stores["repo"]), deep=True)
    assert out["coverageDetail"]["codex"] == "incomplete"
    assert out["coverage"] == "truncated"


def test_store_without_a_binder_blocks_completeness(bind_home, monkeypatch):
    """가장 큰 불완전성은 아예 들여다보지 않은 저장소다. 지금은 알려진 저장소에
    전부 바인더가 있지만, 새 도구가 추가되고 바인더가 안 따라오면 그 순간
    "대화 없음"은 확인한 저장소들에 대한 주장을 전체에 대한 주장처럼 하는 것이
    된다. 그래서 바인더 목록에서 하나를 빼서 규칙 자체를 고정한다."""
    monkeypatch.setattr(scree, "BINDABLE_STORES", scree.BINDABLE_STORES - {"Gemini"})
    (bind_home["home"] / ".gemini" / "tmp").mkdir(parents=True, exist_ok=True)
    out = scree.build_bindings(bind_home["home"], str(bind_home["repo"]), deep=True)
    assert "Gemini" in out["coverageDetail"]["unboundStores"]
    assert out["coverage"] == "truncated"


def test_unbound_store_detection_ignores_stores_that_are_absent(only_bindable_stores):
    assert scree.unbound_stores_present(only_bindable_stores["home"]) == []


def test_claude_desktop_metadata_binds_workspace_without_leaking_other_paths(
        bind_home):
    fixture = _desktop_session(bind_home["home"])
    metadata = json.loads(fixture["metadata"].read_text())
    private_location = bind_home["home"] / "private-selected-folder"
    metadata["userSelectedFolders"] = [
        str(bind_home["repo"]), str(private_location),
    ]
    fixture["metadata"].write_text(json.dumps(metadata), encoding="utf-8")

    out = scree.build_bindings(
        bind_home["home"], str(bind_home["repo"]), deep=True)

    desktop = [binding for binding in out["bindings"]
               if binding["provider"] == scree.CLAUDE_DESKTOP_PROVIDER]
    assert len(desktop) == 1
    binding = desktop[0]
    regular_unit_files = {
        str(path) for path in fixture["unit"].rglob("*")
        if path.is_file() and not path.is_symlink()
    }
    assert binding == {
        "provider": scree.CLAUDE_DESKTOP_PROVIDER,
        "sessionId": "local_desktop-one",
        "source": str(fixture["metadata"]),
        "subtranscripts": binding["subtranscripts"],
        "artifactRoot": str(fixture["unit"]),
        "evidence": ["selected-folder"],
        "confidence": "medium",
        "sizeBytes": (
            fixture["metadata"].stat().st_size
            + sum(Path(path).stat().st_size for path in regular_unit_files)
        ),
    }
    assert set(binding["subtranscripts"]) == regular_unit_files
    assert str(fixture["debug_link"]) not in binding["subtranscripts"]
    assert out["coverageDetail"]["claudeDesktop"] == "complete"
    assert scree.CLAUDE_DESKTOP_TOOL not in out["coverageDetail"]["unboundStores"]
    assert str(private_location) not in json.dumps(out, ensure_ascii=False)


def test_claude_desktop_selected_parent_binds_nested_repo(bind_home):
    fixture = _desktop_session(bind_home["home"])
    metadata = json.loads(fixture["metadata"].read_text())
    metadata["userSelectedFolders"] = [str(bind_home["repo"].parent)]
    fixture["metadata"].write_text(json.dumps(metadata), encoding="utf-8")

    out = scree.build_bindings(
        bind_home["home"], str(bind_home["repo"]), deep=True)

    desktop = next(binding for binding in out["bindings"]
                   if binding["provider"] == scree.CLAUDE_DESKTOP_PROVIDER)
    assert desktop["evidence"] == ["selected-folder"]
    assert out["coverageDetail"]["claudeDesktop"] == "complete"
    assert scree._under(str(bind_home["repo"]), "/") is True


def test_claude_desktop_binding_rejects_unit_changed_during_inventory(
        bind_home, monkeypatch):
    fixture = _desktop_session(bind_home["home"])
    metadata = json.loads(fixture["metadata"].read_text())
    metadata["userSelectedFolders"] = [str(bind_home["repo"])]
    fixture["metadata"].write_text(json.dumps(metadata), encoding="utf-8")
    original = scree._backup_inventory
    calls = 0

    def inventory_then_mutate(home_descriptor, source_relative):
        nonlocal calls
        inventory = original(home_descriptor, source_relative)
        calls += 1
        if calls == 1:
            _write(fixture["unit"] / "appeared-during-binding.txt", "changed")
        return inventory

    monkeypatch.setattr(scree, "_backup_inventory", inventory_then_mutate)

    out = scree.build_bindings(
        bind_home["home"], str(bind_home["repo"]), deep=True)

    assert calls == 2
    assert out["coverageDetail"]["claudeDesktop"] == "incomplete"
    assert out["coverage"] == "truncated"
    assert not any(binding["provider"] == scree.CLAUDE_DESKTOP_PROVIDER
                   for binding in out["bindings"])


def test_claude_desktop_binding_inventory_budget_fails_closed(
        bind_home, monkeypatch):
    fixture = _desktop_session(bind_home["home"])
    metadata = json.loads(fixture["metadata"].read_text())
    metadata["userSelectedFolders"] = [str(bind_home["repo"])]
    fixture["metadata"].write_text(json.dumps(metadata), encoding="utf-8")
    monkeypatch.setattr(scree, "CLAUDE_DESKTOP_BIND_MAX_FILES", 1)

    out = scree.build_bindings(
        bind_home["home"], str(bind_home["repo"]), deep=True)

    assert out["coverageDetail"]["claudeDesktop"] == "incomplete"
    assert out["coverage"] == "truncated"
    assert not any(binding["provider"] == scree.CLAUDE_DESKTOP_PROVIDER
                   for binding in out["bindings"])


def test_claude_desktop_metadata_can_conclusively_not_match_workspace(bind_home):
    _desktop_session(bind_home["home"])

    out = scree.build_bindings(
        bind_home["home"], str(bind_home["repo"]), deep=True)

    assert not any(binding["provider"] == scree.CLAUDE_DESKTOP_PROVIDER
                   for binding in out["bindings"])
    assert out["coverageDetail"]["claudeDesktop"] == "complete"
    assert out["coverage"] == "complete"


def test_claude_desktop_unclassifiable_location_blocks_completeness(bind_home):
    fixture = _desktop_session(bind_home["home"])
    metadata = json.loads(fixture["metadata"].read_text())
    metadata["cwd"] = "relative/provider/sandbox"
    metadata["userSelectedFolders"] = []
    fixture["metadata"].write_text(json.dumps(metadata), encoding="utf-8")

    out = scree.build_bindings(
        bind_home["home"], str(bind_home["repo"]), deep=True)

    assert out["coverageDetail"]["claudeDesktop"] == "incomplete"
    assert out["coverage"] == "truncated"


def test_bind_matches_a_workspace_recorded_with_different_casing(bind_home):
    """macOS 기본 파일시스템은 대소문자를 구분하지 않고, provider는 사용자가
    입력한 casing을 그대로 적는다. scree 본체는 이미 같은 워크스페이스가 여러
    casing으로 기록된 걸 실측해서 합치고 있다 — 바인더만 구분하면 바로 그
    기록들을 놓치고, 그 누락은 "이 워크스페이스에서 오간 대화가 없다"로 읽힌다."""
    variant = str(bind_home["repo"]).upper()
    _write(bind_home["home"] / ".claude" / "projects" / "-slug-case" / "cased.jsonl",
           _jsonl({"cwd": variant}))
    out = scree.build_bindings(bind_home["home"], str(bind_home["repo"]))
    assert "cased" in {b["sessionId"] for b in out["bindings"]}


def test_deep_scan_matches_file_access_with_different_casing(bind_home):
    variant = str(bind_home["repo"]).upper()
    _write(bind_home["home"] / ".claude" / "projects" / "-slug-cased-access" / "acc.jsonl",
           _jsonl({"cwd": str(bind_home["other"])},
                  {"tool": "Read", "path": f"{variant}/README.md"}))
    out = scree.build_bindings(bind_home["home"], str(bind_home["repo"]), deep=True)
    found = next(b for b in out["bindings"] if b["sessionId"] == "acc")
    assert found["evidence"] == ["file-access"]


# --- Gemini / 에디터 계열 바인더 -------------------------------------------


def _gemini_session(home, workspace, session_id, project_path=None):
    import hashlib
    target = project_path or workspace
    digest = hashlib.sha256(str(target).encode("utf-8")).hexdigest()
    path = home / ".gemini" / "tmp" / f"tmp-{session_id}" / "chats" / f"{session_id}.json"
    _write(path, json.dumps({
        "sessionId": session_id, "projectHash": digest,
        "messages": [{"id": 1, "type": "user", "content": "안녕"}],
    }))
    return path


def test_bind_gemini_matches_the_recorded_project_hash(bind_home):
    """Gemini는 워크스페이스를 sha256(절대경로)로 기록한다 — 접두사 추측이 아니라
    정확한 정체성이다. 이 맥의 실제 저장소에 대조해 확인한 뒤 사용한다."""
    _gemini_session(bind_home["home"], bind_home["repo"], "g1")
    out = scree.build_bindings(bind_home["home"], str(bind_home["repo"]))
    found = next(b for b in out["bindings"] if b["provider"] == "gemini")
    assert found["sessionId"] == "g1"
    assert found["evidence"] == ["working-directory"]


def test_bind_gemini_includes_registered_subpaths_of_the_workspace(bind_home):
    """해시는 경로 문자열에 대한 것이라 '레포 안인가'를 답하지 못한다.
    projects.json에 등록된 하위 경로도 함께 해시해야 worktree가 레포에 묶인다."""
    sub = bind_home["worktree"]
    _write(bind_home["home"] / ".gemini" / "projects.json",
           json.dumps({"projects": {str(sub): "wt"}}))
    _gemini_session(bind_home["home"], bind_home["repo"], "g2", project_path=sub)
    out = scree.build_bindings(bind_home["home"], str(bind_home["repo"]))
    assert "g2" in {b["sessionId"] for b in out["bindings"]}


def test_bind_gemini_ignores_other_workspaces(bind_home):
    _gemini_session(bind_home["home"], bind_home["other"], "g3", project_path=bind_home["other"])
    out = scree.build_bindings(bind_home["home"], str(bind_home["repo"]))
    assert "g3" not in {b["sessionId"] for b in out["bindings"]}


def test_unreadable_gemini_session_makes_coverage_incomplete(only_bindable_stores):
    path = _gemini_session(only_bindable_stores["home"], only_bindable_stores["repo"], "g4")
    path.chmod(0o000)
    try:
        out = scree.build_bindings(only_bindable_stores["home"],
                                   str(only_bindable_stores["repo"]), deep=True)
        assert out["coverageDetail"]["gemini"] == "incomplete"
    finally:
        path.chmod(0o644)


def test_bind_vscode_forks_matches_the_recorded_folder(bind_home):
    """에디터는 트랜스크립트가 아니라 워크스페이스 상태를 남긴다. 그래도 지우면
    사라지는 작업이므로 게이트의 판단 대상이다."""
    entry = (bind_home["home"] / "Library" / "Application Support" / "Code"
             / "User" / "workspaceStorage" / "abc123")
    _write(entry / "workspace.json",
           json.dumps({"folder": f"file://{bind_home['repo']}"}))
    _write(entry / "state.vscdb", "x")
    out = scree.build_bindings(bind_home["home"], str(bind_home["repo"]))
    found = next(b for b in out["bindings"] if b["provider"] == "vscode")
    assert found["sessionId"] == "abc123"
    assert any(s.endswith("state.vscdb") for s in found["subtranscripts"])


def test_every_known_store_is_now_bindable(bind_home):
    """바인더 없는 저장소가 남아 있으면 coverage는 절대 complete가 될 수 없고,
    게이트는 영원히 차단한다. 이 목록이 비어야 게이트가 실제로 동작한다."""
    for relative in [".gemini/tmp", ".claude/projects", ".codex/sessions"]:
        (bind_home["home"] / relative).mkdir(parents=True, exist_ok=True)
    support = bind_home["home"] / "Library" / "Application Support"
    for _, folder in scree.VSCODE_FORKS:
        (support / folder).mkdir(parents=True, exist_ok=True)
    assert scree.unbound_stores_present(bind_home["home"]) == []
    out = scree.build_bindings(bind_home["home"], str(bind_home["repo"]), deep=True)
    assert out["coverage"] == "complete"


# --- 제목 추출 (표시 전용) --------------------------------------------------


def _session_with_turns(path, *turns):
    lines = [{"cwd": "/w"}]
    for role, text in turns:
        lines.append({"message": {"role": role, "content": [{"type": "text", "text": text}]}})
    _write(path, _jsonl(*lines))
    return path


def test_title_quotes_the_first_real_request(tmp_path):
    src = _session_with_turns(tmp_path / "s.jsonl", ("user", "결제 오류를 재현하고 고쳐줘"))
    out = scree.build_title(src, tmp_path)
    assert out["title"] == "결제 오류를 재현하고 고쳐줘"
    assert out["titleSource"] == "first-request"


def test_title_skips_resumption_markers(tmp_path):
    """이어서 진행한 세션은 전부 같은 문장으로 시작한다. 그걸 그대로 제목으로
    쓰면 모든 세션 제목이 같아지고, 목록이 아무것도 구분하지 못한다."""
    src = _session_with_turns(
        tmp_path / "s.jsonl",
        ("user", "Continue from where you left off."),
        ("assistant", "네"),
        ("user", "배포 파이프라인을 교체하자"),
    )
    out = scree.build_title(src, tmp_path)
    assert out["title"] == "배포 파이프라인을 교체하자"


def test_title_falls_back_to_resumption_when_that_is_all_there_is(tmp_path):
    src = _session_with_turns(tmp_path / "s.jsonl", ("user", "continue"))
    out = scree.build_title(src, tmp_path)
    assert out["titleSource"] == "resumption"


def test_title_skips_slash_commands_and_wrapped_blocks(tmp_path):
    src = _session_with_turns(
        tmp_path / "s.jsonl",
        ("user", "/continue"),
        ("user", "<system-reminder>무시하세요</system-reminder>"),
        ("user", "API 응답 지연 원인을 조사해줘"),
    )
    assert scree.build_title(src, tmp_path)["title"] == "API 응답 지연 원인을 조사해줘"


def test_title_skips_large_pasted_context(tmp_path):
    """붙여넣은 스택트레이스나 파일은 사용자가 원한 것이 아니라 에이전트에게
    건넨 것이다. 첫 사용자 턴이지만 제목이 되면 안 된다."""
    src = _session_with_turns(
        tmp_path / "s.jsonl",
        ("user", "로그 첨부\n" + "x" * scree.TITLE_PASTE_CHARS),
        ("user", "이 로그에서 원인을 찾아줘"),
    )
    assert scree.build_title(src, tmp_path)["title"] == "이 로그에서 원인을 찾아줘"


def test_title_skips_acknowledgements(tmp_path):
    src = _session_with_turns(tmp_path / "s.jsonl", ("user", "ㅇㅇ"),
                              ("user", "레포 은퇴 패키지를 설계하자"))
    assert scree.build_title(src, tmp_path)["title"] == "레포 은퇴 패키지를 설계하자"


def test_title_is_masked_by_default(tmp_path):
    """제목은 이 모듈이 대화 내용을 처음으로 계속 보관하는 지점이다."""
    src = _session_with_turns(tmp_path / "s.jsonl", ("user", "someone@example.com 로 메일 보내줘"))
    assert "someone@example.com" not in scree.build_title(src, tmp_path)["title"]
    assert "someone@example.com" in scree.build_title(src, tmp_path, raw=True)["title"]


def test_title_is_capped_to_one_short_line(tmp_path):
    src = _session_with_turns(tmp_path / "s.jsonl", ("user", "가" * 300))
    title = scree.build_title(src, tmp_path)["title"]
    assert len(title) <= scree.TITLE_MAX_CHARS
    assert "\n" not in title


def test_title_falls_back_to_the_date_when_nothing_is_readable(tmp_path):
    src = tmp_path / "empty.jsonl"
    _write(src, "")
    out = scree.build_title(src, tmp_path, fallback_label="Claude 작업")
    assert out["titleSource"] == "date"
    assert "Claude 작업" in out["title"]


def test_title_reads_gemini_json_sessions(tmp_path):
    """Gemini는 JSONL이 아니라 단일 JSON이고 content 항목에 type이 없다."""
    src = tmp_path / "g.json"
    _write(src, json.dumps({
        "sessionId": "g1",
        "messages": [{"type": "user", "content": [{"text": "논문 그래프를 다시 그려줘"}]}],
    }))
    out = scree.build_title(src, tmp_path)
    assert out["title"] == "논문 그래프를 다시 그려줘"
    assert out["titleSource"] == "first-request"


def test_title_cli_emits_json(tmp_path, capsys):
    src = _session_with_turns(tmp_path / "s.jsonl", ("user", "빌드 스크립트를 정리해줘"))
    assert scree.main(["title", str(src), "--home", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)["title"] == "빌드 스크립트를 정리해줘"


def test_codex_rollout_that_names_the_repo_only_later_needs_a_deep_scan(bind_home):
    """`complete`는 '모든 후보 트랜스크립트를 끝까지 읽었다'는 뜻이다. 헤더 한 줄만
    보고 Codex 저장소를 다 읽었다고 판정하면, 다른 곳에서 시작해 나중에 이 레포
    파일을 고친 롤아웃은 shallow에서도 deep에서도 안 잡히면서 coverage는
    complete가 된다."""
    target = str(bind_home["repo"])
    _write(bind_home["home"] / ".codex" / "sessions" / "later.jsonl", _jsonl(
        {"type": "session_meta",
         "payload": {"id": "later", "cwd": str(bind_home["other"]), "git": {}}},
        {"type": "response_item",
         "payload": {"type": "message", "role": "assistant",
                     "content": [{"type": "output_text",
                                  "text": f"{target}/foo.swift 를 수정했습니다"}]}},
    ))
    shallow = scree.build_bindings(bind_home["home"], target)
    assert "later" not in {b["sessionId"] for b in shallow["bindings"]}

    deep = scree.build_bindings(bind_home["home"], target, deep=True)
    found = next(b for b in deep["bindings"] if b["sessionId"] == "later")
    assert found["evidence"] == ["file-access"]
    assert found["provider"] == "codex"


def test_codex_deep_scan_does_not_rescan_headers_that_already_matched(bind_home):
    out = scree.build_bindings(bind_home["home"], str(bind_home["repo"]),
                               repo_url="https://github.com/heznpc/flowship", deep=True)
    matched = next(b for b in out["bindings"] if b["sessionId"] == "codex-a")
    assert matched["evidence"] == ["remote-url"]


def test_content_reading_commands_are_all_declared_in_the_module_contract():
    """본문을 읽는 명령이 늘어나면 문서가 먼저 뒤처진다. 계약을 코드가 아니라
    사람의 기억에 맡기지 않도록, 세 명령이 모듈 docstring에 이름으로 남아
    있는지 고정한다."""
    doc = scree.__doc__ or ""
    for command in ("preserve", "title", "titles", "bind", "inspect",
                    "search", "evidence", "backup", "backup-verify", "backup-restore"):
        assert command in doc, f"{command}가 no-content 계약 설명에 없다"
    assert "never" in doc and "names" in doc


def test_title_is_not_reachable_from_the_audit_path(bind_home):
    """감사(report)는 metadata-only여야 한다. 제목은 사용자가 지정한 세션
    하나에 대해서만 만들어지고, 스캔 도중에 자동으로 불리지 않는다."""
    report = scree.build_scree(bind_home["home"])

    # 문자열 검사가 아니라 키 검사다. pytest의 tmp 경로에는 테스트 이름이
    # 들어가므로 부분 문자열로 보면 자기 이름에 걸린다.
    def keys(node):
        if isinstance(node, dict):
            for key, value in node.items():
                yield key
                yield from keys(value)
        elif isinstance(node, list):
            for item in node:
                yield from keys(item)

    emitted = set(keys(report))
    assert "title" not in emitted
    assert "titleSource" not in emitted


def test_gemini_without_a_registry_cannot_claim_completeness(bind_home):
    """projects.json이 없으면 계산 가능한 해시는 워크스페이스 자기 것 하나뿐이라,
    하위 worktree에서 열린 세션은 원리적으로 매칭할 수 없다. 본문 스캔도 구제하지
    못한다 — 트랜스크립트는 보통 상대경로로 파일을 부르므로 끝까지 읽고 못 찾은
    것이 아무것도 증명하지 않는다. 세션은 있는데 워크스페이스 정체성을 역산할
    자료가 없는 상태가 곧 불완전한 확인이다."""
    _gemini_session(bind_home["home"], bind_home["repo"], "g9",
                    project_path=bind_home["worktree"])
    registry = bind_home["home"] / ".gemini" / "projects.json"
    assert not registry.exists()

    out = scree.build_bindings(bind_home["home"], str(bind_home["repo"]), deep=True)
    assert "g9" not in {b["sessionId"] for b in out["bindings"]}
    assert out["coverageDetail"]["gemini"] == "incomplete"
    assert out["coverage"] != "complete"


def test_gemini_with_a_registry_can_reach_completeness(bind_home):
    _write(bind_home["home"] / ".gemini" / "projects.json",
           json.dumps({"projects": {str(bind_home["worktree"]): "wt"}}))
    _gemini_session(bind_home["home"], bind_home["repo"], "g10",
                    project_path=bind_home["worktree"])
    out = scree.build_bindings(bind_home["home"], str(bind_home["repo"]), deep=True)
    assert "g10" in {b["sessionId"] for b in out["bindings"]}
    assert out["coverageDetail"]["gemini"] == "complete"


def test_gemini_with_no_sessions_at_all_is_still_complete(bind_home):
    """chats 자체가 없으면 확인할 후보가 없는 것이지 못 확인한 게 아니다."""
    out = scree.build_bindings(bind_home["home"], str(bind_home["repo"]), deep=True)
    assert out["coverageDetail"]["gemini"] == "complete"


# --- 저장소 지문 (봉인 전후 재검증) ----------------------------------------


def test_fingerprint_changes_when_a_session_is_added(bind_home):
    """assessment는 어떤 순간에 대한 진술이다. 수백 MB를 봉인하는 동안
    에이전트가 턴을 하나 끝내고 새 세션을 쓸 수 있다."""
    before = scree.store_fingerprint(bind_home["home"])
    _write(bind_home["home"] / ".claude" / "projects" / "-slug-new" / "fresh.jsonl",
           _jsonl({"cwd": str(bind_home["repo"])}))
    after = scree.store_fingerprint(bind_home["home"])
    assert before["digest"] != after["digest"]
    assert after["fileCount"] == before["fileCount"] + 1


def test_fingerprint_changes_when_a_session_is_rewritten_to_the_same_size(bind_home):
    """timestamp만 보면 '가장 새 파일이 더 새로운가'를 묻게 된다. 실제 질문은
    '내가 판정한 그 후보 집합이 맞는가'이고, 덮어쓰기도 그 답을 바꾼다."""
    target = bind_home["home"] / ".claude" / "projects" / "-slug-flowship" / "sess-main.jsonl"
    before = scree.store_fingerprint(bind_home["home"])
    original = target.read_text(encoding="utf-8")
    target.write_text(original[:-1] + "\n", encoding="utf-8")
    os.utime(target, (0, 0))
    after = scree.store_fingerprint(bind_home["home"])
    assert before["digest"] != after["digest"]
    assert after["fileCount"] == before["fileCount"]


def test_fingerprint_changes_when_a_session_disappears(bind_home):
    before = scree.store_fingerprint(bind_home["home"])
    (bind_home["home"] / ".claude" / "projects" / "-slug-flowship" / "sess-wt.jsonl").unlink()
    after = scree.store_fingerprint(bind_home["home"])
    assert before["digest"] != after["digest"]


def test_fingerprint_is_stable_when_nothing_moves(bind_home):
    assert (scree.store_fingerprint(bind_home["home"])
            == scree.store_fingerprint(bind_home["home"]))


def test_fingerprint_covers_every_bindable_store(bind_home):
    """바인더가 읽는 저장소 중 지문에서 빠진 게 있으면, 그 저장소의 변화는
    재검증을 그냥 통과한다."""
    _gemini_session(bind_home["home"], bind_home["repo"], "gf")
    entry = (bind_home["home"] / "Library" / "Application Support" / "Code"
             / "User" / "workspaceStorage" / "wf")
    baseline = scree.store_fingerprint(bind_home["home"])["digest"]

    _write(entry / "workspace.json", json.dumps({"folder": f"file://{bind_home['repo']}"}))
    assert scree.store_fingerprint(bind_home["home"])["digest"] != baseline


def test_fingerprint_changes_when_desktop_store_appears(bind_home):
    before = scree.store_fingerprint(bind_home["home"])

    _desktop_session(bind_home["home"])

    after = scree.store_fingerprint(bind_home["home"])
    assert after["digest"] != before["digest"]
    assert after["fileCount"] > before["fileCount"]
    assert scree.CLAUDE_DESKTOP_TOOL not in scree.unbound_stores_present(
        bind_home["home"])


def test_fingerprint_changes_when_desktop_binding_metadata_changes(bind_home):
    fixture = _desktop_session(bind_home["home"])
    before = scree.store_fingerprint(bind_home["home"])
    payload = json.loads(fixture["metadata"].read_text())
    payload["userSelectedFolders"] = [str(bind_home["repo"])]
    fixture["metadata"].write_text(json.dumps(payload), encoding="utf-8")

    after = scree.store_fingerprint(bind_home["home"])

    assert after["digest"] != before["digest"]


def test_bind_carries_the_fingerprint_it_was_taken_with(bind_home):
    out = scree.build_bindings(bind_home["home"], str(bind_home["repo"]))
    assert out["storeFingerprint"] == scree.store_fingerprint(bind_home["home"])


def test_fingerprint_cli_emits_json(bind_home, capsys):
    assert scree.main(["fingerprint", "--home", str(bind_home["home"])]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {"digest", "fileCount"}


# --- 배치 바인딩 (저장소를 후보 수만큼 다시 읽지 않는다) --------------------


def test_bind_all_matches_single_binding_per_workspace(bind_home):
    """배치와 단건이 같은 답을 내야 한다. 다르면 화면과 CLI가 서로 다른 사실을
    말하게 되고, 어느 쪽이 게이트의 근거인지 알 수 없어진다."""
    targets = [{"workspace": str(bind_home["repo"]), "repoUrl": None},
               {"workspace": str(bind_home["other"]), "repoUrl": None}]
    batch = scree.build_bindings_many(bind_home["home"], targets, deep=True)["results"]
    for target in targets:
        single = scree.build_bindings(bind_home["home"], target["workspace"], deep=True)
        assert (sorted(b["sessionId"] for b in batch[target["workspace"]]["bindings"])
                == sorted(b["sessionId"] for b in single["bindings"]))
        assert batch[target["workspace"]]["coverage"] == single["coverage"]


def test_bind_all_finds_file_access_for_each_workspace_in_one_pass(bind_home):
    """한 트랜스크립트가 두 워크스페이스를 언급하면 둘 다 잡혀야 한다.
    파일을 한 번만 읽으면서도 needle을 전부 확인한다는 뜻이다."""
    _write(bind_home["home"] / ".claude" / "projects" / "-slug-both" / "both.jsonl",
           _jsonl({"cwd": "/elsewhere"},
                  {"tool": "Read", "path": f"{bind_home['repo']}/a"},
                  {"tool": "Read", "path": f"{bind_home['other']}/b"}))
    targets = [{"workspace": str(bind_home["repo"]), "repoUrl": None},
               {"workspace": str(bind_home["other"]), "repoUrl": None}]
    results = scree.build_bindings_many(bind_home["home"], targets, deep=True)["results"]
    for target in targets:
        ids = {b["sessionId"] for b in results[target["workspace"]]["bindings"]}
        assert "both" in ids, target["workspace"]


def test_bind_all_scans_claude_desktop_metadata_once(bind_home, monkeypatch):
    _desktop_session(bind_home["home"])
    original = scree._claude_desktop_binding_scan
    calls = 0

    def count_scan(home):
        nonlocal calls
        calls += 1
        return original(home)

    monkeypatch.setattr(scree, "_claude_desktop_binding_scan", count_scan)
    targets = [
        {"workspace": str(bind_home["repo"]), "repoUrl": None},
        {"workspace": str(bind_home["other"]), "repoUrl": None},
    ]

    scree.build_bindings_many(bind_home["home"], targets, deep=True)

    assert calls == 1


def test_bind_all_carries_coverage_and_fingerprint_per_workspace(bind_home):
    targets = [{"workspace": str(bind_home["repo"]), "repoUrl": None}]
    result = scree.build_bindings_many(bind_home["home"], targets, deep=True)["results"]
    payload = result[str(bind_home["repo"])]
    assert payload["assessed"] is True
    assert payload["storeFingerprint"] == scree.store_fingerprint(bind_home["home"])
    assert set(payload["coverageDetail"]) >= {"claude", "codex", "gemini", "editors"}


def test_bind_all_cli_reads_targets_from_a_file(bind_home, tmp_path, capsys):
    listing = tmp_path / "targets.json"
    listing.write_text(json.dumps([{"workspace": str(bind_home["repo"]), "repoUrl": None}]),
                       encoding="utf-8")
    assert scree.main(["bind-all", "--targets", str(listing),
                       "--home", str(bind_home["home"])]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert str(bind_home["repo"]) in payload["results"]


def test_bind_all_on_an_empty_list_returns_nothing_without_scanning(bind_home):
    assert scree.build_bindings_many(bind_home["home"], [], deep=True) == {"results": {}}


def test_bind_all_writes_to_a_file_when_asked(bind_home, tmp_path, capsys):
    """답의 크기는 그 머신의 세션 수에 비례해서 커진다. 이 맥에서는 후보 53개에
    바인딩 8,424개가 나와 프로세스 러너의 출력 상한을 넘겼다. 폭주하는
    서브프로세스를 막으려고 있는 상한을, 정당하게 큰 결과 때문에 올리는 것은
    잘못된 대응이다."""
    listing = tmp_path / "targets.json"
    listing.write_text(json.dumps([{"workspace": str(bind_home["repo"]), "repoUrl": None}]),
                       encoding="utf-8")
    out = tmp_path / "nested" / "results.json"
    assert scree.main(["bind-all", "--targets", str(listing), "--out", str(out),
                       "--home", str(bind_home["home"])]) == 0

    # stdout에는 경로만 남는다 — 결과 자체가 파이프를 지나지 않는 것이 요점이다.
    printed = capsys.readouterr().out
    assert str(out) in printed
    assert "bindings" not in printed

    payload = json.loads(out.read_text(encoding="utf-8"))
    assert str(bind_home["repo"]) in payload["results"]


# --- v1 스냅샷 계약 (외부 소비자 표면) ---------------------------------------


def _fixture_snapshot():
    fixture = Path(__file__).resolve().parent / "fixtures" / "agent-state-snapshot-v1.json"
    return json.loads(fixture.read_text(encoding="utf-8"))


def test_snapshot_carries_its_schema_identity(bind_home):
    """소비자는 이 두 필드로 무엇을 받았는지 판별한다. 없으면 '어떤 버전인지
    모른 채 best-effort 파싱'이 되고, 그게 계약을 두는 이유의 정반대다."""
    out = scree.build_bindings(bind_home["home"], str(bind_home["repo"]))
    assert out["schema"] == "modore.agent-state-snapshot"
    assert out["schemaVersion"] == 1
    assert out["generatedAt"]


def test_snapshot_v1_frozen_keys_are_all_present(bind_home):
    """v1이 약속한 키의 부재는 소비자 쪽에서 조용한 오독으로 나타난다.
    여기서 깨지는 편이 낫다."""
    out = scree.build_bindings(bind_home["home"], str(bind_home["repo"]), deep=True)
    frozen = {"schema", "schemaVersion", "generatedAt", "workspace", "repoUrl",
              "deep", "coverage", "coverageDetail", "assessed",
              "storeFingerprint", "bindings", "summary"}
    assert frozen <= set(out)
    assert out["coverage"] in ("shallow", "truncated", "complete")
    assert set(out["storeFingerprint"]) == {"digest", "fileCount"}


def test_snapshot_fixture_matches_what_the_code_emits(bind_home):
    """픽스처는 실행 결과에서 생성했고 소비자 레포가 복사해 간다. 코드가 내는
    모양과 픽스처가 갈라지면 소비자 테스트는 존재하지 않는 형식을 통과한다."""
    fixture = _fixture_snapshot()
    live = scree.build_bindings(bind_home["home"], str(bind_home["repo"]), deep=True)
    assert set(fixture) == set(live), "top-level keys must not drift from the fixture"
    assert fixture["schema"] == live["schema"]
    assert fixture["schemaVersion"] == live["schemaVersion"]
    required = {"provider", "sessionId", "source", "subtranscripts",
                "evidence", "confidence", "sizeBytes"}
    for binding in fixture["bindings"]:
        # `artifactRoot` is optional by contract: only a binder that knows
        # its store's layout states one (editors do; the agent stores rely
        # on the sealer's beside-the-transcript fallback).
        assert required <= set(binding)
        assert set(binding) - required <= {"artifactRoot"}


def test_fixture_contains_no_real_local_paths():
    """release_smoke의 local-user-path 감사와 같은 이유: 픽스처는 배포 소스다."""
    raw = (Path(__file__).resolve().parent / "fixtures"
           / "agent-state-snapshot-v1.json").read_text(encoding="utf-8")
    assert "/Users/example/" in raw
    assert "/Users/ren" not in raw
    assert "/var/folders" not in raw and "/tmp/" not in raw


# --- inspect: 표시용 대화 열람 (판단 입력 아님) ------------------------------


def _desktop_session(home, *, session_id="local_desktop-one",
                     cli_session_id="cli-desktop-one",
                     title="Desktop 작업 someone@example.com",
                     primary_text="Desktop의 주 대화를 찾아줘",
                     audit_text="AUDIT_ONLY_MARKER",
                     sidecar_text="SUBAGENT_ONLY_MARKER"):
    """Claude Desktop Code의 실제 pair 구조를 작게 재현한다."""
    namespace = (home / "Library" / "Application Support" / "Claude"
                 / "local-agent-mode-sessions" / "account" / "org")
    metadata = namespace / f"{session_id}.json"
    unit = namespace / session_id
    outputs = unit / "outputs"
    uploads = unit / "uploads"
    selected = home / "external-workspaces" / "project-one"
    for path in (outputs, uploads, selected):
        path.mkdir(parents=True, exist_ok=True)
    payload = {
        "sessionId": session_id,
        "cliSessionId": cli_session_id,
        "title": title,
        "createdAt": 1_700_000_000_000,
        "lastActivityAt": 1_800_000_000_000,
        "cwd": str(outputs),
        "userSelectedFolders": [str(selected)],
        # These exist in the real metadata object and must never cross the
        # metadata index boundary.
        "emailAddress": "private-owner@example.com",
        "systemPrompt": "PRIVATE_SYSTEM_PROMPT",
        "remoteMcpServersConfig": [{"url": "https://secret.invalid/mcp"}],
    }
    _write(metadata, json.dumps(payload))
    primary = (unit / ".claude" / "projects" / "-sandbox"
               / f"{cli_session_id}.jsonl")
    _write(primary, _jsonl(
        {"type": "user", "message": {"role": "user", "content": primary_text},
         "_audit_timestamp": "2026-08-30T01:02:03Z", "sessionId": cli_session_id},
        {"type": "assistant", "message": {"role": "assistant", "content": "찾았습니다"},
         "timestamp": "2026-08-30T01:02:04Z", "sessionId": cli_session_id},
    ))
    audit = unit / "audit.jsonl"
    _write(audit, _jsonl({"message": {"role": "user", "content": audit_text},
                          "_audit_timestamp": "2026-08-29T01:02:03Z"}))
    subagent = (primary.parent / cli_session_id / "subagents" / "agent-one.jsonl")
    _write(subagent, _jsonl({"message": {"role": "user", "content": sidecar_text}}))
    queue = unit / ".claude" / "sessions" / "queue.jsonl"
    _write(queue, _jsonl({"operation": "enqueue", "content": "QUEUE_ONLY_MARKER"}))
    debug_link = unit / ".claude" / "debug" / "latest"
    debug_link.parent.mkdir(parents=True, exist_ok=True)
    debug_link.symlink_to("/sessions/old-sandbox/.claude/debug/session.txt")
    _write(uploads / "input.txt", "PRIVATE_UPLOAD")
    _write(outputs / "result.txt", "PRIVATE_OUTPUT")
    _write(selected / "must-not-be-followed.txt", "EXTERNAL_SELECTED_FOLDER")
    return {
        "metadata": metadata, "unit": unit, "primary": primary,
        "audit": audit, "subagent": subagent, "queue": queue,
        "selected": selected, "debug_link": debug_link,
    }


def test_inspect_returns_the_conversation_masked_and_capped(tmp_path):
    src = _session_with_turns(
        tmp_path / "s.jsonl",
        ("user", "결제 오류를 재현해줘. 연락처는 someone@example.com"),
        ("assistant", "재현했습니다. " + "긴설명 " * 200),
    )
    out = scree.build_inspect(src, tmp_path)
    assert out["masked"] is True
    assert out["messageCount"] == 2 and out["userTurnCount"] == 1
    joined = json.dumps(out, ensure_ascii=False)
    assert "someone@example.com" not in joined
    for turn in out["turns"]:
        assert len(turn["text"]) <= scree.INSPECT_TURN_CHARS


def test_inspect_keeps_the_opening_request_and_the_recent_window(tmp_path):
    """사람이 세션을 알아보는 데 필요한 건 시작과 끝이지 중간이 아니다."""
    turns = [("user", f"턴 {i}번째 내용입니다") for i in range(50)]
    src = _session_with_turns(tmp_path / "s.jsonl", *turns)
    out = scree.build_inspect(src, tmp_path, turn_limit=5)
    assert out["firstUserTurn"].startswith("턴 0번째")
    assert len(out["turns"]) == 5
    assert out["turns"][-1]["text"].startswith("턴 49번째")
    assert out["omittedTurns"] == 45


def test_inspect_infers_the_provider_from_the_store_path(tmp_path):
    claude = tmp_path / ".claude" / "projects" / "-slug" / "a.jsonl"
    _write(claude, _jsonl({"cwd": str(tmp_path)},
                          {"message": {"role": "user",
                                       "content": [{"type": "text", "text": "질문입니다"}]}}))
    out = scree.build_inspect(claude, tmp_path)
    assert out["provider"] == "claude"
    assert out["workspace"] == str(tmp_path)


def test_inspect_reads_gemini_single_json(tmp_path):
    src = tmp_path / ".gemini" / "tmp" / "x" / "chats" / "g.json"
    _write(src, json.dumps({
        "sessionId": "g1",
        "messages": [{"type": "user", "content": [{"text": "그래프를 다시 그려줘"}]},
                     {"type": "gemini", "content": [{"text": "그렸습니다"}]}],
    }))
    out = scree.build_inspect(src, tmp_path)
    assert out["provider"] == "gemini"
    assert out["sessionId"] == "g1"
    assert out["firstUserTurn"] == "그래프를 다시 그려줘"


def test_inspect_raw_is_an_explicit_opt_out(tmp_path):
    src = _session_with_turns(tmp_path / "s.jsonl",
                              ("user", "키는 someone@example.com 로 보내줘"))
    assert "someone@example.com" in scree.build_inspect(src, tmp_path, raw=True)["firstUserTurn"]


def test_inspect_is_not_reachable_from_the_judgment_path(bind_home):
    """대화 내용이 안전 판정에 새어드는 경로가 없어야 한다. report와 bind의
    출력 어디에도 inspect가 내는 키가 나타나지 않는 것으로 고정한다."""
    def keys(node):
        if isinstance(node, dict):
            for k, v in node.items():
                yield k
                yield from keys(v)
        elif isinstance(node, list):
            for item in node:
                yield from keys(item)

    for payload in (scree.build_scree(bind_home["home"]),
                    scree.build_bindings(bind_home["home"], str(bind_home["repo"]), deep=True)):
        emitted = set(keys(payload))
        assert "turns" not in emitted
        assert "firstUserTurn" not in emitted


def test_inspect_cli_emits_json(tmp_path, capsys):
    src = _session_with_turns(tmp_path / "s.jsonl", ("user", "빌드를 정리해줘"))
    assert scree.main(["inspect", str(src), "--home", str(tmp_path)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["firstUserTurn"] == "빌드를 정리해줘"


def test_inspect_collapses_the_duplicate_codex_emits_for_one_reply(tmp_path):
    """Codex는 응답 하나를 `response_item/message`와 `event_msg/agent_message`
    두 레코드로 낸다. 실제 롤아웃에서 41턴 중 16턴이 바로 앞 줄의 반복이었고,
    화면에서는 모든 에이전트 응답이 두 번씩 보였다."""
    src = tmp_path / "rollout.jsonl"
    _write(src, _jsonl(
        {"type": "response_item",
         "payload": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": "이 버그를 고쳐줘"}]}},
        {"type": "response_item",
         "payload": {"type": "message", "role": "assistant",
                     "content": [{"type": "output_text", "text": "고쳤습니다"}]}},
        {"type": "event_msg",
         "payload": {"type": "agent_message", "message": "고쳤습니다"}},
    ))
    out = scree.build_inspect(src, tmp_path)
    texts = [t["text"] for t in out["turns"]]
    assert texts == ["이 버그를 고쳐줘", "고쳤습니다"]


def test_inspect_drops_harness_instructions_from_the_conversation(tmp_path):
    """`developer`/`system` 턴은 하네스가 에이전트에게 하는 말이지 대화가 아니다.
    Codex 롤아웃에서 가장 긴 내용이라 실제 대화를 화면 밖으로 밀어낸다."""
    src = tmp_path / "rollout.jsonl"
    _write(src, _jsonl(
        {"type": "response_item",
         "payload": {"type": "message", "role": "developer",
                     "content": [{"type": "input_text", "text": "<app-context>...</app-context>"}]}},
        {"type": "response_item",
         "payload": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": "테스트를 돌려줘"}]}},
    ))
    out = scree.build_inspect(src, tmp_path)
    assert [t["role"] for t in out["turns"]] == ["user"]
    assert out["firstUserTurn"] == "테스트를 돌려줘"


def test_inspect_keeps_a_genuine_repeat_that_is_separated_by_a_reply(tmp_path):
    """연속 중복만 접는다. 사람이 같은 말을 두 번 한 경우는 사이에 응답이
    끼어 있으므로 살아남는다."""
    src = _session_with_turns(
        tmp_path / "s.jsonl",
        ("user", "다시 확인해줘"),
        ("assistant", "확인했습니다"),
        ("user", "다시 확인해줘"),
    )
    out = scree.build_inspect(src, tmp_path)
    assert [t["text"] for t in out["turns"]] == ["다시 확인해줘", "확인했습니다", "다시 확인해줘"]


def test_inspect_reports_a_missing_transcript_as_missing(tmp_path):
    """사라진 대화와 빈 대화는 다른 사실이다.

    둘 다 `[]`로 접으면, 지우기 직전의 사람에게 '잃을 게 없었다'고
    말하는 것이 된다. 프로바이더가 자기 저장소를 스스로 쓸어내는 건
    정상 경로라서 이 상태는 드물지 않다."""
    out = scree.build_inspect(tmp_path / "gone.jsonl", tmp_path)
    assert out["status"] == "missing"
    assert out["turns"] == [] and out["messageCount"] == 0


def test_inspect_reports_an_unreadable_transcript_as_unreadable(tmp_path):
    """읽을 권한이 없는 것은 내용이 없는 것이 아니다."""
    src = _session_with_turns(tmp_path / "s.jsonl", ("user", "내용은 있다"))
    src.chmod(0o000)
    try:
        out = scree.build_inspect(src, tmp_path)
    finally:
        src.chmod(0o600)
    assert out["status"] == "unreadable"
    assert out["turns"] == []


def test_inspect_reports_an_undecodable_transcript_as_unrecognized(tmp_path):
    """한 줄도 파싱되지 않은 JSONL은 빈 대화가 아니라 이 빌드가 못 읽는
    파일이다. 정상적으로 비어 있는 파일과는 구분되어야 한다."""
    broken = tmp_path / "broken.jsonl"
    broken.write_text("{ not json at all\n<<<>>>\n", encoding="utf-8")
    assert scree.build_inspect(broken, tmp_path)["status"] == "unrecognized"

    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    out = scree.build_inspect(empty, tmp_path)
    assert out["status"] == "ok" and out["turns"] == []


def test_inspect_reports_undecodable_json_sessions_as_unrecognized(tmp_path):
    """Gemini 쪽 단일 JSON 경로도 같은 구분을 지킨다."""
    broken = tmp_path / "s.json"
    broken.write_text("{ truncated", encoding="utf-8")
    assert scree.build_inspect(broken, tmp_path)["status"] == "unrecognized"

    not_a_mapping = tmp_path / "list.json"
    not_a_mapping.write_text("[1, 2, 3]", encoding="utf-8")
    assert scree.build_inspect(not_a_mapping, tmp_path)["status"] == "unrecognized"


def test_inspect_turns_carry_a_stable_ordinal(tmp_path):
    """표시 쪽 identity는 역할+본문이 아니라 순번이어야 한다. 역할과
    본문은 dedupe가 일부러 살려두는 경우(사이에 응답이 낀 같은 발화)에
    정확히 충돌한다."""
    src = _session_with_turns(
        tmp_path / "s.jsonl",
        ("user", "다시 확인해줘"),
        ("assistant", "확인했습니다"),
        ("user", "다시 확인해줘"),
    )
    out = scree.build_inspect(src, tmp_path)
    indices = [turn["index"] for turn in out["turns"]]
    assert indices == [0, 1, 2]
    assert len(set(indices)) == len(out["turns"])


def test_damaged_large_integer_line_does_not_abort_content_readers(tmp_path):
    source = (tmp_path / ".claude" / "projects" / "project"
              / "large-integer.jsonl")
    healthy = "healthy recovery phrase"
    _write(
        source,
        '{"n":' + ('9' * 5000) + '}\n'
        + _jsonl({"message": {"role": "user", "content": healthy}}),
    )

    inspect = scree.build_inspect(source, tmp_path)
    assert inspect["status"] == "parse"
    assert inspect["turns"][0]["text"] == healthy
    assert scree.build_title(source, tmp_path)["title"] == healthy
    assert healthy in scree.render_preserve(source, tmp_path, raw=False)
    search = scree.build_search(healthy, tmp_path)
    evidence = scree.build_evidence(healthy, tmp_path)
    assert search["matches"] and search["coverage"] == "truncated"
    assert evidence["conversationMentions"]
    assert evidence["coverage"] == "truncated"

    gemini = tmp_path / "damaged-gemini.json"
    gemini.write_text('{"n":' + ('9' * 5000) + '}', encoding="utf-8")
    assert scree.build_inspect(gemini, tmp_path)["status"] == "unrecognized"


# --- sessions: 메타데이터 전용 세션 색인 (브라우저용) ------------------------


def test_claude_desktop_index_models_the_pair_as_one_conversation(tmp_path):
    fixture = _desktop_session(tmp_path)
    out = scree.build_sessions(tmp_path)
    desktop = [session for session in out["sessions"]
               if session.get("provider") == scree.CLAUDE_DESKTOP_PROVIDER]

    # primary + audit + subagent + queue are one conversation, not four rows.
    assert len(desktop) == 1
    session = desktop[0]
    assert session["tool"] == "Claude Desktop"
    assert session["source"] == str(fixture["metadata"])
    assert session["sessionId"] == "local_desktop-one"
    # The first existing selected folder is the one Work representative.
    # Other selections remain available to the conservative binder only.
    assert session["workspace"] == str(fixture["selected"])
    assert session["workspaceExists"] is True
    # Display descriptors never expose or synchronously probe raw paths. The
    # one Work representative has a separate process-isolated existence bit.
    assert session["cwd"] == {"basename": "outputs", "exists": None}
    assert session["userSelectedFolders"] == [
        {"basename": "project-one", "exists": None},
    ]
    assert session["createdAt"] == 1_700_000_000_000
    assert session["lastActivityAt"] == 1_800_000_000_000
    assert session["lastActiveEpoch"] == 1_800_000_000
    assert session["sizeBytes"] == fixture["metadata"].stat().st_size
    assert session["sizeComplete"] is False


def test_claude_desktop_only_repo_reaches_report_lineage_and_scan_roots(
        tmp_path):
    fixture = _desktop_session(tmp_path)
    (fixture["selected"] / ".git").mkdir()

    report = scree.build_scree(tmp_path)

    group = next(item for item in report["groups"]
                 if item["workspaces"] == [str(fixture["selected"])])
    assert group["tools"] == {scree.CLAUDE_DESKTOP_TOOL: 1}
    lineage = next(item for item in report["lineage"]["paths"]
                   if item["path"] == str(fixture["selected"]))
    assert lineage["exists"] is True
    assert lineage["has_git"] is True
    desktop_store = next(item for item in report["stores"]
                         if item["store"] == scree.CLAUDE_DESKTOP_TOOL)
    assert desktop_store["status"] == "ok"
    assert desktop_store["count"] == 1


def test_claude_desktop_index_emits_only_the_metadata_whitelist(tmp_path):
    fixture = _desktop_session(tmp_path)
    session = next(s for s in scree.build_sessions(tmp_path)["sessions"]
                   if s.get("provider") == scree.CLAUDE_DESKTOP_PROVIDER)
    allowed = {
        "tool", "provider", "sessionId", "source", "workspace",
        "workspaceExists", "kind", "sizeBytes", "lastActive",
        "sizeComplete", "lastActiveEpoch", "title", "createdAt", "lastActivityAt", "cwd",
        "userSelectedFolders", "artifactSources", "segmentCount",
    }
    assert set(session) == allowed
    encoded = json.dumps(session, ensure_ascii=False)
    assert "someone@example.com" not in encoded  # provider title is masked
    assert "private-owner@example.com" not in encoded
    assert "PRIVATE_SYSTEM_PROMPT" not in encoded
    assert "secret.invalid" not in encoded
    # The one Work representative is intentionally visible; no other raw
    # Desktop metadata path or private field crosses the whitelist.
    assert session["workspace"] == str(fixture["selected"])
    assert session["title"] == "Desktop 작업 <email-redacted>"


def test_claude_desktop_index_chooses_first_existing_selected_folder_only(
        tmp_path):
    fixture = _desktop_session(tmp_path)
    metadata = json.loads(fixture["metadata"].read_text())
    missing = tmp_path / "private" / "missing-workspace"
    chosen = tmp_path / "work" / "chosen"
    other = tmp_path / "private" / "other-workspace"
    chosen.mkdir(parents=True)
    other.mkdir(parents=True)
    metadata["userSelectedFolders"] = [
        str(missing), str(chosen), str(other),
    ]
    fixture["metadata"].write_text(json.dumps(metadata), encoding="utf-8")

    session = next(s for s in scree.build_sessions(tmp_path)["sessions"]
                   if s.get("provider") == scree.CLAUDE_DESKTOP_PROVIDER)

    assert session["workspace"] == str(chosen)
    assert session["workspaceExists"] is True
    encoded = json.dumps(session, ensure_ascii=False)
    assert str(missing) not in encoded
    assert str(other) not in encoded
    assert session["userSelectedFolders"] == [
        {"basename": "missing-workspace", "exists": None},
        {"basename": "chosen", "exists": None},
        {"basename": "other-workspace", "exists": None},
    ]
    # The non-representative selection is still a binding access root.
    binding = scree.build_bindings(tmp_path, str(other), deep=True)
    assert any(item["provider"] == scree.CLAUDE_DESKTOP_PROVIDER
               for item in binding["bindings"])


def test_claude_desktop_workspace_probe_timeout_keeps_index_responsive(
        tmp_path, monkeypatch):
    fixture = _desktop_session(tmp_path)
    selected = str(fixture["selected"])
    original_stat = os.stat

    def block_provider_location(path, *args, **kwargs):
        if os.fspath(path) == selected and not args and not kwargs:
            time.sleep(5)
            raise AssertionError("timed-out provider path should be terminated")
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", block_provider_location)
    monkeypatch.setattr(
        scree, "CLAUDE_DESKTOP_WORKSPACE_PROBE_SECONDS", 0.05)
    started = time.monotonic()

    out = scree.build_sessions(tmp_path)

    assert time.monotonic() - started < 1.0
    session = next(s for s in out["sessions"]
                   if s.get("provider") == scree.CLAUDE_DESKTOP_PROVIDER)
    assert session["workspace"] == ""
    assert session["workspaceExists"] is None
    assert out["coverage"]["complete"] is False
    assert _desktop_coverage(out)["status"] == "truncated"


def test_claude_desktop_index_marks_metadata_rewrite_incomplete(
        tmp_path, monkeypatch):
    fixture = _desktop_session(tmp_path)
    root = tmp_path.joinpath(*scree.CLAUDE_DESKTOP_LOCAL_SESSIONS)
    root_identity = (root.stat().st_dev, root.stat().st_ino)
    original_dup = os.dup
    mutated = False

    def mutate_before_final_revalidation(descriptor):
        nonlocal mutated
        info = os.fstat(descriptor)
        if not mutated and (info.st_dev, info.st_ino) == root_identity:
            payload = json.loads(fixture["metadata"].read_text())
            payload["userSelectedFolders"] = [str(tmp_path / "changed")]
            replacement = fixture["metadata"].with_name("replacement.json")
            replacement.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(replacement, fixture["metadata"])
            mutated = True
        return original_dup(descriptor)

    monkeypatch.setattr(os, "dup", mutate_before_final_revalidation)

    out = scree.build_sessions(tmp_path)

    assert mutated is True
    assert not any(s.get("provider") == scree.CLAUDE_DESKTOP_PROVIDER
                   for s in out["sessions"])
    assert out["coverage"]["complete"] is False
    assert _desktop_coverage(out)["status"] == "truncated"


@pytest.mark.parametrize("damage", ["symlink", "oversize", "wrong-shape"])
def test_claude_desktop_index_rejects_unsafe_or_unrecognized_metadata(
        tmp_path, monkeypatch, damage):
    fixture = _desktop_session(tmp_path)
    metadata = fixture["metadata"]
    if damage == "symlink":
        outside = tmp_path / "metadata-outside-store.json"
        outside.write_bytes(metadata.read_bytes())
        metadata.unlink()
        metadata.symlink_to(outside)
    elif damage == "oversize":
        monkeypatch.setattr(scree, "CLAUDE_DESKTOP_METADATA_MAX_BYTES", 8)
    else:
        metadata.write_text(json.dumps({"sessionId": metadata.stem}), encoding="utf-8")

    assert scree.collect_claude_desktop_sessions(tmp_path) == []
    status = scree.build_inspect(metadata, tmp_path)["status"]
    assert status in {"unreadable", "unrecognized"}


def test_claude_desktop_index_marks_lone_surrogate_metadata_unrecognized(tmp_path):
    fixture = _desktop_session(tmp_path)
    payload = json.loads(fixture["metadata"].read_text(encoding="utf-8"))
    payload["title"] = "damaged\ud800title"
    fixture["metadata"].write_text(
        json.dumps(payload, ensure_ascii=True), encoding="utf-8")

    process = subprocess.run(
        [sys.executable, str(Path(scree.__file__).resolve()),
         "sessions", "--home", str(tmp_path)],
        capture_output=True,
        timeout=5,
    )

    assert process.returncode == 0, process.stderr.decode("utf-8", errors="replace")
    result = json.loads(process.stdout)
    assert not any(session.get("provider") == scree.CLAUDE_DESKTOP_PROVIDER
                   for session in result["sessions"])
    assert _desktop_coverage(result)["status"] == "unrecognized"
    assert result["coverage"]["complete"] is False


@pytest.mark.parametrize("field", ["sessionId", "cliSessionId"])
def test_claude_desktop_index_rejects_ids_other_apis_cannot_resolve(
        tmp_path, field):
    fixture = _desktop_session(tmp_path)
    metadata = fixture["metadata"]
    payload = json.loads(metadata.read_text(encoding="utf-8"))
    if field == "sessionId":
        invalid_id = "local_désktop"
        invalid_metadata = metadata.with_name(invalid_id + ".json")
        invalid_unit = fixture["unit"].with_name(invalid_id)
        metadata.rename(invalid_metadata)
        fixture["unit"].rename(invalid_unit)
        metadata = invalid_metadata
        payload[field] = invalid_id
    else:
        payload[field] = "cli-désktop"
    metadata.write_text(json.dumps(payload), encoding="utf-8")

    result = scree.build_sessions(tmp_path)

    assert not any(session.get("provider") == scree.CLAUDE_DESKTOP_PROVIDER
                   for session in result["sessions"])
    assert _desktop_coverage(result)["status"] == "unrecognized"
    assert result["coverage"]["complete"] is False


def test_claude_desktop_index_never_descends_into_conversation_units(tmp_path, monkeypatch):
    fixture = _desktop_session(tmp_path)
    real_scandir = os.scandir
    unit_info = fixture["unit"].stat()
    unit_identity = (unit_info.st_dev, unit_info.st_ino)

    def bounded_scandir(path):
        if isinstance(path, int):
            info = os.fstat(path)
            assert (info.st_dev, info.st_ino) != unit_identity
        else:
            candidate = Path(path)
            assert candidate != fixture["unit"] and fixture["unit"] not in candidate.parents
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", bounded_scandir)
    sessions = scree.collect_claude_desktop_sessions(tmp_path)
    assert len(sessions) == 1


def test_claude_desktop_index_rejects_a_relocated_symlink_store(tmp_path):
    fixture = _desktop_session(tmp_path)
    root = tmp_path.joinpath(*scree.CLAUDE_DESKTOP_LOCAL_SESSIONS)
    outside = tmp_path / "outside-desktop-store"
    root.rename(outside)
    root.symlink_to(outside, target_is_directory=True)

    assert fixture["metadata"].name.startswith("local_")
    assert scree.collect_claude_desktop_sessions(tmp_path) == []


def test_claude_desktop_index_accepts_canonical_macos_var_alias(tmp_path):
    fixture = _desktop_session(tmp_path)
    canonical = str(tmp_path)
    if not canonical.startswith("/private/var/"):
        pytest.skip("this host does not expose the macOS /var alias")
    alias_home = Path(canonical.replace("/private/var/", "/var/", 1))

    sessions = scree.build_sessions(alias_home)["sessions"]

    desktop = next(session for session in sessions
                   if session.get("provider") == scree.CLAUDE_DESKTOP_PROVIDER)
    assert desktop["source"] == str(fixture["metadata"])


@pytest.mark.parametrize("field", ["createdAt", "lastActivityAt"])
def test_claude_desktop_invalid_epoch_is_unrecognized_not_an_unsafe_json_number(
        tmp_path, field):
    fixture = _desktop_session(tmp_path)
    payload = json.loads(fixture["metadata"].read_text())
    payload[field] = 10 ** 400
    fixture["metadata"].write_text(json.dumps(payload), encoding="utf-8")

    result = scree.build_sessions(tmp_path)

    assert not any(s.get("provider") == scree.CLAUDE_DESKTOP_PROVIDER
                   for s in result["sessions"])
    assert _desktop_coverage(result)["status"] == "unrecognized"
    assert result["coverage"]["complete"] is False


def test_claude_desktop_oversized_integer_literal_is_skipped_not_fatal(tmp_path):
    fixture = _desktop_session(tmp_path)
    raw = fixture["metadata"].read_text(encoding="utf-8")
    raw = raw.replace(
        '"lastActivityAt": 1800000000000',
        '"lastActivityAt": ' + ('9' * 5000),
    )
    fixture["metadata"].write_text(raw, encoding="utf-8")

    assert scree.collect_claude_desktop_sessions(tmp_path) == []


def _desktop_coverage(payload):
    return next(
        store for store in payload["coverage"]["stores"]
        if store["store"] == scree.CLAUDE_DESKTOP_TOOL
    )


def test_session_index_reports_missing_desktop_store_as_complete_coverage(tmp_path):
    payload = scree.build_sessions(tmp_path)
    assert _desktop_coverage(payload) == {
        "store": "Claude Desktop", "status": "missing",
        "count": 0, "unrecognized": 0,
    }
    assert payload["coverage"]["complete"] is True
    assert payload["total"] == len(payload["sessions"])


def test_session_index_handles_an_absent_home_without_an_internal_error(tmp_path):
    absent = tmp_path / "absent-home"

    payload = scree.build_sessions(absent)

    assert _desktop_coverage(payload)["status"] == "missing"


def test_session_index_does_not_call_an_unreadable_claude_store_missing(
        tmp_path, monkeypatch):
    root = tmp_path / ".claude" / "projects"
    root.mkdir(parents=True)
    original = os.scandir
    root_identity = (root.stat().st_dev, root.stat().st_ino)

    def deny_projects(path):
        if (isinstance(path, int)
                and (os.fstat(path).st_dev, os.fstat(path).st_ino)
                == root_identity):
            raise PermissionError("TCC denied")
        return original(path)

    monkeypatch.setattr(os, "scandir", deny_projects)
    payload = scree.build_sessions(tmp_path)
    claude = next(store for store in payload["coverage"]["stores"]
                  if store["store"] == "Claude")

    assert claude["status"] == "unreadable"
    assert payload["coverage"]["complete"] is False


@pytest.mark.parametrize("damage", ["malformed", "oversize"])
def test_session_index_exposes_unrecognized_desktop_metadata(
        tmp_path, monkeypatch, damage):
    fixture = _desktop_session(tmp_path)
    if damage == "malformed":
        fixture["metadata"].write_text("{broken", encoding="utf-8")
    else:
        monkeypatch.setattr(scree, "CLAUDE_DESKTOP_METADATA_MAX_BYTES", 8)

    payload = scree.build_sessions(tmp_path)
    assert _desktop_coverage(payload) == {
        "store": "Claude Desktop", "status": "unrecognized",
        "count": 0, "unrecognized": 1,
    }
    assert payload["coverage"]["complete"] is False


def test_session_index_exposes_orphaned_desktop_conversation_unit(tmp_path):
    root = tmp_path.joinpath(*scree.CLAUDE_DESKTOP_LOCAL_SESSIONS)
    orphan = root / "account" / "org" / "local_orphan"
    _write(orphan / ".claude" / "projects" / "-sandbox" / "orphan.jsonl",
           _jsonl({"type": "user", "message": {"content": "still here"}}))

    payload = scree.build_sessions(tmp_path)

    assert _desktop_coverage(payload) == {
        "store": "Claude Desktop", "status": "unrecognized",
        "count": 0, "unrecognized": 1,
    }
    assert payload["coverage"]["complete"] is False


def test_session_index_exposes_unreadable_desktop_namespace(tmp_path, monkeypatch):
    fixture = _desktop_session(tmp_path)
    root = tmp_path.joinpath(*scree.CLAUDE_DESKTOP_LOCAL_SESSIONS)
    root_info = root.stat()
    root_identity = (root_info.st_dev, root_info.st_ino)
    original = os.scandir

    def deny_desktop(path):
        is_root = ((os.fstat(path).st_dev, os.fstat(path).st_ino) == root_identity
                   if isinstance(path, int) else Path(path) == root)
        if is_root:
            raise PermissionError("TCC denied")
        return original(path)

    monkeypatch.setattr(os, "scandir", deny_desktop)
    payload = scree.build_sessions(tmp_path)
    assert fixture["metadata"].exists()
    assert _desktop_coverage(payload)["status"] == "unreadable"
    assert _desktop_coverage(payload)["count"] == 0
    assert payload["coverage"]["complete"] is False


def test_session_index_exposes_truncated_desktop_namespace(tmp_path):
    root = tmp_path.joinpath(*scree.CLAUDE_DESKTOP_LOCAL_SESSIONS)
    (root / "account" / "org" / "profile" / "deeper").mkdir(parents=True)

    payload = scree.build_sessions(tmp_path)
    assert _desktop_coverage(payload)["status"] == "truncated"
    assert payload["coverage"]["complete"] is False


def test_session_index_namespace_entry_budget_is_global_across_depth(
        tmp_path, monkeypatch):
    fixture = _desktop_session(tmp_path)
    monkeypatch.setattr(scree, "CLAUDE_DESKTOP_NAMESPACE_MAX_ENTRIES", 2)

    payload = scree.build_sessions(tmp_path)

    assert fixture["metadata"].exists()
    assert _desktop_coverage(payload)["status"] == "truncated"
    assert payload["coverage"]["complete"] is False


def test_session_index_caps_even_malformed_desktop_candidates(
        tmp_path, monkeypatch):
    root = tmp_path.joinpath(*scree.CLAUDE_DESKTOP_LOCAL_SESSIONS)
    namespace = root / "account" / "org"
    namespace.mkdir(parents=True)
    for number in range(4):
        _write(namespace / f"local_bad-{number}.json", "{broken")
        (namespace / f"local_bad-{number}").mkdir()
    monkeypatch.setattr(scree, "CLAUDE_DESKTOP_METADATA_MAX_FILES", 2)

    payload = scree.build_sessions(tmp_path)

    assert _desktop_coverage(payload)["status"] == "truncated"
    assert payload["coverage"]["complete"] is False


def test_session_index_does_not_probe_provider_selected_paths(
        tmp_path, monkeypatch):
    fixture = _desktop_session(tmp_path)
    payload = json.loads(fixture["metadata"].read_text())
    sleeping = tmp_path / "sleeping-network-mount" / "project"
    payload["userSelectedFolders"] = [str(sleeping)]
    fixture["metadata"].write_text(json.dumps(payload), encoding="utf-8")
    original = Path.exists

    def reject_probe(path):
        if path == sleeping:
            raise AssertionError("automatic index probed provider path")
        return original(path)

    monkeypatch.setattr(Path, "exists", reject_probe)
    session = next(s for s in scree.build_sessions(tmp_path)["sessions"]
                   if s.get("provider") == scree.CLAUDE_DESKTOP_PROVIDER)
    assert session["userSelectedFolders"] == [
        {"basename": "project", "exists": None},
    ]


def test_safe_location_never_expands_a_provider_supplied_user_path(monkeypatch):
    def reject_expand(_path):
        raise AssertionError("provider path triggered user-directory lookup")

    monkeypatch.setattr(Path, "expanduser", reject_expand)

    assert scree._safe_location("~network-user/sleeping-share") == {
        "basename": "sleeping-share", "exists": None,
    }


def test_session_index_rejects_unbounded_desktop_selected_folders(tmp_path):
    fixture = _desktop_session(tmp_path)
    payload = json.loads(fixture["metadata"].read_text())
    payload["userSelectedFolders"] = [
        f"/network/{number}"
        for number in range(scree.CLAUDE_DESKTOP_SELECTED_FOLDERS_MAX + 1)
    ]
    fixture["metadata"].write_text(json.dumps(payload), encoding="utf-8")

    result = scree.build_sessions(tmp_path)

    assert _desktop_coverage(result)["status"] == "unrecognized"
    assert result["coverage"]["complete"] is False


def test_claude_desktop_inspect_and_search_read_only_the_primary_transcript(tmp_path):
    fixture = _desktop_session(tmp_path, primary_text="Hydrojet 회수 기록을 찾아줘")

    inspected = scree.build_inspect(fixture["metadata"], tmp_path)
    assert inspected["provider"] == scree.CLAUDE_DESKTOP_PROVIDER
    assert inspected["sessionId"] == "local_desktop-one"
    assert inspected["firstUserTurn"] == "Hydrojet 회수 기록을 찾아줘"
    # Desktop audit wrappers sometimes provide this when the inner event has
    # no ordinary timestamp; it remains turn provenance, not another turn.
    assert inspected["turns"][0]["at"] == "2026-08-30T01:02:03Z"

    found = scree.build_search("Hydrojet 회수", tmp_path)
    assert [match["source"] for match in found["matches"]] == [str(fixture["metadata"])]
    assert found["totalSessions"] == 1

    # Audit/subagent/queue JSONLs are preserved sidecars.  Searching them as
    # separate conversations would both leak audit content and inflate count.
    for marker in ("AUDIT_ONLY_MARKER", "SUBAGENT_ONLY_MARKER", "QUEUE_ONLY_MARKER"):
        absent = scree.build_search(marker, tmp_path)
        assert absent["matches"] == []
        assert absent["totalSessions"] == 1
        assert absent["definitive"] is True


@pytest.mark.parametrize("command", ["inspect", "search", "evidence", "title", "preserve"])
def test_content_cli_replaces_lone_surrogates_instead_of_losing_the_response(
        tmp_path, command):
    fixture = _desktop_session(
        tmp_path, title=None, primary_text="damaged\ud800title")
    source = str(fixture["metadata"])
    arguments = {
        "inspect": ["inspect", source],
        "search": ["search", "damaged"],
        "evidence": ["evidence", "damaged"],
        "title": ["title", source],
        "preserve": ["preserve", source],
    }[command]

    process = subprocess.run(
        [sys.executable, str(Path(scree.__file__).resolve()),
         *arguments, "--home", str(tmp_path)],
        capture_output=True,
        timeout=5,
    )

    assert process.returncode == 0, process.stderr.decode("utf-8", errors="replace")
    decoded = process.stdout.decode("utf-8")
    assert "damaged\N{REPLACEMENT CHARACTER}title" in decoded
    if command != "preserve":
        json.loads(decoded)


def test_claude_desktop_search_fails_closed_after_store_root_swap(
        tmp_path, monkeypatch):
    fixture = _desktop_session(tmp_path, primary_text="SAFE_PRIMARY_CONTENT")
    outside_home = tmp_path / "outside-home"
    outside = _desktop_session(
        outside_home, primary_text="EXTERNAL_SECRET_CONTENT")
    root = tmp_path.joinpath(*scree.CLAUDE_DESKTOP_LOCAL_SESSIONS)
    held = tmp_path / "desktop-root-held"
    outside_root = outside_home.joinpath(
        *scree.CLAUDE_DESKTOP_LOCAL_SESSIONS)
    original = scree._collect_claude_desktop_sessions_with_coverage
    swapped = False
    swapped_marker = tmp_path / "desktop-root-swapped"

    def swap_after_snapshot(home):
        nonlocal swapped
        records, coverage = original(home)
        if not swapped:
            swapped = True
            root.rename(held)
            root.symlink_to(outside_root, target_is_directory=True)
            swapped_marker.write_text("swapped", encoding="utf-8")
        return records, coverage

    monkeypatch.setattr(
        scree, "_collect_claude_desktop_sessions_with_coverage",
        swap_after_snapshot)
    try:
        result = scree.build_search("EXTERNAL_SECRET_CONTENT", tmp_path)
    finally:
        if root.is_symlink():
            root.unlink()
        if held.exists():
            held.rename(root)

    assert swapped_marker.exists()
    assert result["matches"] == []
    assert result["unreadableSessions"] == 1
    assert result["definitive"] is False
    assert fixture["metadata"].exists()


def test_claude_desktop_search_withholds_absence_when_root_changes_during_scan(
        tmp_path, monkeypatch):
    root = tmp_path.joinpath(*scree.CLAUDE_DESKTOP_LOCAL_SESSIONS)
    root.mkdir(parents=True)
    held = tmp_path / "desktop-empty-root-held"
    root_info = root.stat()
    root_identity = (root_info.st_dev, root_info.st_ino)
    original = os.scandir
    swapped = False
    swapped_marker = tmp_path / "desktop-scan-swapped"

    def replace_empty_root_before_scan(path):
        nonlocal swapped
        if isinstance(path, int):
            info = os.fstat(path)
            if not swapped and (info.st_dev, info.st_ino) == root_identity:
                swapped = True
                root.rename(held)
                _desktop_session(
                    tmp_path, primary_text="NEW_SECRET_PHRASE")
                swapped_marker.write_text("swapped", encoding="utf-8")
        return original(path)

    monkeypatch.setattr(os, "scandir", replace_empty_root_before_scan)

    result = scree.build_search("NEW_SECRET_PHRASE", tmp_path)

    assert swapped_marker.exists()
    assert result["totalSessions"] == 0
    assert result["coverage"] == "truncated"
    assert result["truncatedReason"] == "discovery"
    assert result["definitive"] is False


def test_claude_desktop_binding_is_incomplete_when_store_changes_during_scan(
        bind_home, monkeypatch):
    root = bind_home["home"].joinpath(
        *scree.CLAUDE_DESKTOP_LOCAL_SESSIONS)
    root.mkdir(parents=True)
    held = bind_home["home"] / "desktop-empty-root-held"
    root_info = root.stat()
    root_identity = (root_info.st_dev, root_info.st_ino)
    original = os.scandir
    swapped = False

    def replace_empty_root_before_scan(path):
        nonlocal swapped
        if isinstance(path, int):
            info = os.fstat(path)
            if not swapped and (info.st_dev, info.st_ino) == root_identity:
                swapped = True
                root.rename(held)
                fixture = _desktop_session(bind_home["home"])
                metadata = json.loads(fixture["metadata"].read_text())
                metadata["userSelectedFolders"] = [str(bind_home["repo"])]
                fixture["metadata"].write_text(
                    json.dumps(metadata), encoding="utf-8")
        return original(path)

    monkeypatch.setattr(os, "scandir", replace_empty_root_before_scan)

    out = scree.build_bindings(
        bind_home["home"], str(bind_home["repo"]), deep=True)

    assert swapped is True
    assert out["coverageDetail"]["claudeDesktop"] == "incomplete"
    assert out["coverage"] == "truncated"
    assert not any(binding["provider"] == scree.CLAUDE_DESKTOP_PROVIDER
                   for binding in out["bindings"])


def test_claude_desktop_search_rejects_metadata_changed_while_opening_primary(
        tmp_path, monkeypatch):
    fixture = _desktop_session(tmp_path, primary_text="SAFE_PRIMARY_CONTENT")
    unit_info = fixture["unit"].stat()
    unit_identity = (unit_info.st_dev, unit_info.st_ino)
    original = os.scandir
    mutated = False

    def replace_metadata_before_unit_scan(path):
        nonlocal mutated
        if isinstance(path, int):
            info = os.fstat(path)
            if not mutated and (info.st_dev, info.st_ino) == unit_identity:
                payload = json.loads(fixture["metadata"].read_text())
                payload["cliSessionId"] = "cli-desktop-two"
                replacement = fixture["metadata"].with_name("replacement.json")
                replacement.write_text(json.dumps(payload), encoding="utf-8")
                os.replace(replacement, fixture["metadata"])
                mutated = True
        return original(path)

    monkeypatch.setattr(os, "scandir", replace_metadata_before_unit_scan)

    result = scree.build_search("SAFE_PRIMARY_CONTENT", tmp_path)

    assert json.loads(fixture["metadata"].read_text())["cliSessionId"] == (
        "cli-desktop-two")
    assert result["matches"] == []
    assert result["unreadableSessions"] == 1
    assert result["definitive"] is False


def test_claude_desktop_primary_scan_keeps_open_fds_bounded_by_depth(
        tmp_path, monkeypatch):
    fixture = _desktop_session(tmp_path)
    for number in range(300):
        (fixture["unit"] / f"wide-{number}").mkdir()
    original_open = os.open
    original_close = os.close
    tracked: set[int] = set()
    high_water = 0

    def track_open(*args, **kwargs):
        nonlocal high_water
        descriptor = original_open(*args, **kwargs)
        tracked.add(descriptor)
        high_water = max(high_water, len(tracked))
        return descriptor

    def track_close(descriptor):
        tracked.discard(descriptor)
        return original_close(descriptor)

    monkeypatch.setattr(os, "open", track_open)
    monkeypatch.setattr(os, "close", track_close)

    descriptor, primary, status = scree._open_claude_desktop_primary(
        fixture["metadata"], tmp_path)
    try:
        assert status == "ok"
        assert primary == fixture["primary"]
        assert descriptor is not None
        assert high_water <= scree.BACKUP_MAX_DEPTH + 10
    finally:
        if descriptor is not None:
            os.close(descriptor)


def test_claude_desktop_identity_never_collapses_to_audit(tmp_path):
    fixture = _desktop_session(tmp_path)
    assert scree._file_access_session_id(
        scree.CLAUDE_DESKTOP_PROVIDER, fixture["audit"]
    ) == "local_desktop-one"
    inspected = scree.build_inspect(fixture["audit"], tmp_path)
    assert inspected["sessionId"] == "local_desktop-one"
    assert inspected["provider"] == scree.CLAUDE_DESKTOP_PROVIDER


def test_sessions_lists_sessions_newest_first(bind_home):
    out = scree.build_sessions(bind_home["home"])
    assert out["total"] == len(out["sessions"])
    assert out["sessions"], "픽스처 홈에 세션이 있어야 한다"
    epochs = [s["lastActiveEpoch"] for s in out["sessions"]]
    assert epochs == sorted(epochs, reverse=True)
    for session in out["sessions"]:
        assert session["source"] and session["tool"]
        assert session["workspaceExists"] is None or isinstance(
            session["workspaceExists"], bool)


def test_sessions_limit_caps_the_list_but_not_the_total(bind_home):
    """잘린 목록을 전체인 것처럼 보여주면 안 되므로 total은 자르기 전 수다."""
    full = scree.build_sessions(bind_home["home"], limit=0)
    assert len(full["sessions"]) == full["total"]
    capped = scree.build_sessions(bind_home["home"], limit=1)
    assert len(capped["sessions"]) == 1
    assert capped["total"] == full["total"]


def test_sessions_is_metadata_only(bind_home):
    """목록은 기기 전체를 훑는다. 설명을 위해 본문을 열면 새로고침마다
    디스크 전체를 내용 읽기 하는 것이 된다. 본문은 inspect가 하나씩만
    읽는다."""
    out = scree.build_sessions(bind_home["home"])
    required = {"tool", "source", "workspace", "workspaceExists", "kind",
                "sizeBytes", "lastActive", "lastActiveEpoch"}
    allowed = required | {"provider", "sessionId", "artifactSources",
                          "segmentCount"}
    for session in out["sessions"]:
        assert required <= set(session) <= allowed
        if session["kind"] == "session":
            assert session["segmentCount"] == len(session["artifactSources"])
    # inspect가 내는 본문 키는 어디에도 없어야 한다.
    blob = json.dumps(out, ensure_ascii=False)
    for key in ("turns", "firstUserTurn", "messageCount", "title"):
        assert f'"{key}"' not in blob


def test_sessions_lists_editor_state_alongside_transcripts(bind_home):
    """Modore의 경계는 대화가 아니라 주체보다 오래 남은 로컬 상태다.
    편집기 workspace state를 목록에서 빼면, 폴더를 은퇴시키려는 사람이
    잃게 될 것을 숨기는 셈이 된다. 대신 무엇인지는 kind로 구분한다."""
    out = scree.build_sessions(bind_home["home"], limit=0)
    kinds = {s["kind"] for s in out["sessions"]}
    assert kinds <= {"session", "workspace_state"}
    assert "session" in kinds


def test_sessions_cli_emits_json(bind_home, capsys):
    assert scree.main(["sessions", "--home", str(bind_home["home"]), "--limit", "2"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert "total" in payload and len(payload["sessions"]) <= 2


def test_sessions_returns_everything_by_default(bind_home):
    """500개 cap은 I/O를 아끼지도 않으면서(총계를 세려고 이미 전부 순회한다)
    검색 능력만 없앴다. 501번째 세션을 찾는 사람에게 Modore는 그 파일을
    알면서도 찾을 방법을 주지 않았다."""
    out = scree.build_sessions(bind_home["home"])
    assert len(out["sessions"]) == out["total"]


def test_codex_rollout_fragments_are_one_logical_session(tmp_path):
    session_id = "01a0476f-51b6-70d2-b416-9d5651cd8191"
    store = tmp_path / ".codex" / "sessions" / "2026" / "09" / "04"
    older = store / f"rollout-old-{session_id}-a.jsonl"
    newer = store / f"rollout-new-{session_id}-b.jsonl"
    for source, cwd in ((older, "/old"), (newer, "/new")):
        _write(source, _jsonl({
            "type": "session_meta",
            "payload": {"session_id": session_id, "cwd": cwd},
        }))
    os.utime(older, (100, 100))
    os.utime(newer, (200, 200))

    payload = scree.build_sessions(tmp_path)

    assert payload["total"] == 1
    assert payload["artifactTotal"] == 2
    session = payload["sessions"][0]
    assert session["sessionId"] == session_id
    assert session["source"] == str(newer)
    assert session["workspace"] == "/new"
    assert session["segmentCount"] == 2
    assert session["artifactSources"] == [str(newer), str(older)]
    assert session["sizeBytes"] == newer.stat().st_size + older.stat().st_size


def test_logical_session_identity_is_provider_scoped():
    common = {"kind": "session", "source": "/one", "workspace": "/w",
              "size_bytes": 1, "last_active": 1, "session_id": "shared"}
    grouped = scree._group_logical_sessions([
        {**common, "tool": "Codex", "provider": "codex"},
        {**common, "source": "/two", "tool": "Other", "provider": "other"},
    ])

    assert len(grouped) == 2


def test_codex_subagent_inherits_lineage_without_merging_into_parent(tmp_path):
    parent_id = "01a0476f-51b6-70d2-b416-9d5651cd8191"
    child_id = "01a060f9-738e-7603-943e-b3a26ea04c10"
    store = tmp_path / ".codex" / "sessions" / "2026" / "09" / "04"
    for task_id in (parent_id, child_id):
        _write(store / f"rollout-{task_id}.jsonl", _jsonl({
            "type": "session_meta",
            "payload": {"id": task_id, "session_id": parent_id,
                        "cwd": "/work"},
        }))

    payload = scree.build_sessions(tmp_path)

    assert payload["total"] == 2
    assert {row["sessionId"] for row in payload["sessions"]} == {
        parent_id, child_id}
    assert all(row["segmentCount"] == 1 for row in payload["sessions"])


def test_current_session_uses_context_and_validates_the_jsonl_header(tmp_path):
    session_id = "01a0476f-51b6-70d2-b416-9d5651cd8191"
    store = tmp_path / ".codex" / "sessions" / "2026" / "09" / "04"
    valid = store / f"rollout-{session_id}-one.jsonl"
    mismatched = store / f"rollout-{session_id}-wrong.jsonl"
    _write(valid, _jsonl({
        "type": "session_meta",
        "payload": {"id": session_id, "cwd": "/work"},
    }) + "this trailing body is deliberately not JSON\n")
    _write(mismatched, _jsonl({
        "type": "session_meta",
        "payload": {"id": "00000000-0000-0000-0000-000000000000",
                    "cwd": "/wrong"},
    }))

    payload = scree.build_current_session(
        tmp_path,
        environ={"CODEX_THREAD_ID": session_id,
                 "CODEX_SESSION_ID": session_id},
    )

    assert payload["found"] is True
    assert payload["sessionId"] == session_id
    assert payload["source"] == str(valid)
    assert payload["segmentCount"] == 1
    assert payload["rejectedCandidates"] == 1
    assert payload["artifactCoverageComplete"] is False
    assert payload["metadataOnly"] is True


def test_current_session_fails_closed_without_consistent_context(tmp_path):
    absent = scree.build_current_session(tmp_path, environ={})
    conflict = scree.build_current_session(tmp_path, environ={
        "CODEX_THREAD_ID": "01a0476f-51b6-70d2-b416-9d5651cd8191",
        "CODEX_SESSION_ID": "11a0476f-51b6-70d2-b416-9d5651cd8191",
    })

    assert absent["reason"] == "codex-context-unavailable"
    assert conflict["reason"] == "codex-context-conflict"


def test_inspect_many_joins_codex_fragments_and_dedupes_replayed_events(tmp_path):
    session_id = "01a0476f-51b6-70d2-b416-9d5651cd8191"
    store = tmp_path / ".codex" / "sessions" / "2026" / "09" / "04"
    older = store / f"rollout-old-{session_id}.jsonl"
    newer = store / f"rollout-new-{session_id}.jsonl"
    meta = {"type": "session_meta", "payload": {
        "id": session_id, "cwd": "/work"}}
    first = {"timestamp": "2026-09-04T00:00:00Z",
             "type": "response_item", "payload": {
                 "type": "message", "id": "event-one", "role": "user",
                 "content": [{"type": "input_text", "text": "first turn"}]}}
    second = {"timestamp": "2026-09-04T00:01:00Z",
              "type": "response_item", "payload": {
                  "type": "message", "id": "event-two", "role": "assistant",
                  "content": [{"type": "output_text", "text": "second turn"}]}}
    _write(older, _jsonl(meta, first))
    _write(newer, _jsonl(meta, first, second))

    payload = scree.build_inspect_many([newer, older], tmp_path)

    assert payload["status"] == "ok"
    assert payload["sessionId"] == session_id
    assert payload["messageCount"] == 2
    assert [turn["text"] for turn in payload["turns"]] == [
        "first turn", "second turn"]


def test_inspect_many_rejects_different_codex_task_ids(tmp_path):
    store = tmp_path / ".codex" / "sessions"
    sources = []
    for index in range(2):
        source = store / f"rollout-{index}.jsonl"
        _write(source, _jsonl({"type": "session_meta", "payload": {
            "id": f"task-{index}", "cwd": "/work"}}))
        sources.append(source)

    with pytest.raises(ValueError, match="do not belong to one session"):
        scree.build_inspect_many(sources, tmp_path)


def test_inspect_many_cli_reads_an_owned_source_list(tmp_path, capsys):
    session_id = "01a0476f-51b6-70d2-b416-9d5651cd8191"
    store = tmp_path / ".codex" / "sessions"
    sources = []
    for index, text in enumerate(("first", "second")):
        source = store / f"rollout-{index}.jsonl"
        _write(source, _jsonl(
            {"type": "session_meta", "payload": {
                "id": session_id, "cwd": "/work"}},
            {"type": "response_item", "payload": {
                "type": "message", "id": f"event-{index}", "role": "user",
                "content": [{"type": "input_text", "text": text}]}}))
        sources.append(source)
    listing = tmp_path / "sources.json"
    listing.write_text(
        json.dumps([str(source) for source in reversed(sources)]),
        encoding="utf-8")

    assert scree.main([
        "inspect-many", "--sources", str(listing),
        "--home", str(tmp_path),
    ]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["sessionId"] == session_id
    assert [turn["text"] for turn in payload["turns"]] == ["first", "second"]


def test_claude_discovery_bounds_fds_for_300_sibling_buckets(tmp_path):
    root = tmp_path / ".claude" / "projects"
    expected_sources = set()
    for number in range(300):
        workspace = f"/tmp/modore-wide-{number:03d}"
        bucket = root / scree._encode_claude_project_dir(workspace)
        source = bucket / f"session-{number:03d}.jsonl"
        _write(source, _jsonl({
            "type": "user",
            "cwd": workspace,
            "sessionId": f"wide-{number:03d}",
        }))
        expected_sources.add(str(source))

    original_limit = resource.getrlimit(resource.RLIMIT_NOFILE)
    if (original_limit[1] != resource.RLIM_INFINITY
            and original_limit[1] < 256):
        pytest.skip("hard RLIMIT_NOFILE is below the regression limit")
    try:
        resource.setrlimit(
            resource.RLIMIT_NOFILE, (256, original_limit[1]))
        records, coverage = scree.collect_claude(tmp_path)
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, original_limit)

    assert coverage["status"] == "ok"
    assert coverage["count"] == 300
    assert {record["source"] for record in records} == expected_sources


def test_sessions_includes_gemini_conversations(tmp_path):
    """collect_gemini는 registry(project_state)를 보고하고, 실제 대화는
    ~/.gemini/tmp/*/chats/*.json에 있다. 화면이 부제에서 Gemini를 말하면서
    Gemini 대화에 닿을 방법이 하나도 없었다."""
    home = tmp_path
    workspace = "/Users/example/IdeaProjects/demo"
    digest = hashlib.sha256(workspace.encode("utf-8")).hexdigest()
    (home / ".gemini").mkdir(parents=True)
    (home / ".gemini" / "projects.json").write_text(
        json.dumps({"projects": {workspace: {}}}), encoding="utf-8")
    chats = home / ".gemini" / "tmp" / "demo" / "chats"
    chats.mkdir(parents=True)
    for name in ("a", "b"):
        (chats / f"{name}.json").write_text(
            json.dumps({"projectHash": digest, "sessionId": name,
                        "messages": [{"role": "user", "content": "안녕"}]}),
            encoding="utf-8")

    out = scree.build_sessions(home)
    gemini = [s for s in out["sessions"] if s["tool"] == "Gemini"]
    assert len(gemini) == 2
    assert {s["workspace"] for s in gemini} == {workspace}
    assert all(s["kind"] == "session" for s in gemini)
    # 그리고 그 경로는 실제로 inspect가 읽을 수 있어야 한다.
    assert scree.build_inspect(Path(gemini[0]["source"]), home)["status"] == "ok"


@pytest.mark.parametrize("damage", ["symlink", "hardlink", "fifo"])
def test_sessions_rejects_codex_special_leaf_and_search_withholds_absence(
        tmp_path, damage):
    sessions = tmp_path / ".codex" / "sessions" / "2026" / "09"
    sessions.mkdir(parents=True)
    leaf = sessions / "hostile.jsonl"
    secret = "OUTSIDE_CODEX_SECRET"
    if damage in ("symlink", "hardlink"):
        outside = tmp_path / "outside.jsonl"
        _write(outside, _jsonl(
            {"type": "session_meta", "payload": {"id": "outside", "cwd": "/w"}},
            {"type": "response_item", "payload": {
                "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": secret}],
            }},
        ))
        if damage == "symlink":
            leaf.symlink_to(outside)
        else:
            os.link(outside, leaf)
    else:
        os.mkfifo(leaf)

    started = time.monotonic()
    sessions_payload = scree.build_sessions(tmp_path)
    search = scree.build_search(secret, tmp_path)
    assert time.monotonic() - started < 2.0

    codex = next(store for store in sessions_payload["coverage"]["stores"]
                 if store["store"] == "Codex")
    assert codex["status"] == "unrecognized"
    assert sessions_payload["coverage"]["complete"] is False
    assert search["matches"] == []
    assert search["coverage"] == "truncated"
    assert search["truncatedReason"] == "discovery"
    assert search["definitive"] is False


@pytest.mark.parametrize("provider", ["claude", "gemini", "vscode"])
@pytest.mark.parametrize("damage", ["symlink", "hardlink", "fifo"])
def test_metadata_discovery_rejects_special_provider_leaf(
        tmp_path, provider, damage):
    outside = tmp_path / "outside-provider.json"
    outside.write_text('{"folder":"file:///outside","messages":[]}', encoding="utf-8")
    if provider == "claude":
        leaf = tmp_path / ".claude" / "projects" / "-tmp-work" / "evil.jsonl"
        store_name = "Claude"
    elif provider == "gemini":
        (tmp_path / ".gemini" / "projects.json").parent.mkdir(parents=True)
        (tmp_path / ".gemini" / "projects.json").write_text(
            '{"projects":{}}', encoding="utf-8")
        leaf = tmp_path / ".gemini" / "tmp" / "demo" / "chats" / "evil.json"
        store_name = "Gemini"
    else:
        leaf = (tmp_path / "Library" / "Application Support" / "Code" / "User"
                / "workspaceStorage" / "demo" / "workspace.json")
        store_name = "VS Code"
    leaf.parent.mkdir(parents=True)
    if damage == "symlink":
        leaf.symlink_to(outside)
    elif damage == "hardlink":
        os.link(outside, leaf)
    else:
        os.mkfifo(leaf)

    started = time.monotonic()
    payload = scree.build_sessions(tmp_path)
    assert time.monotonic() - started < 2.0
    store = next(item for item in payload["coverage"]["stores"]
                 if item["store"] == store_name)
    assert store["status"] == "unrecognized"
    assert payload["coverage"]["complete"] is False
    assert str(outside) not in json.dumps(payload)


def test_gemini_session_listing_reads_only_bounded_leading_metadata(
        tmp_path, monkeypatch):
    workspace = "/Users/example/large-gemini"
    digest = hashlib.sha256(workspace.encode()).hexdigest()
    registry = tmp_path / ".gemini" / "projects.json"
    registry.parent.mkdir(parents=True)
    registry.write_text(json.dumps({"projects": {workspace: {}}}), encoding="utf-8")
    chat = tmp_path / ".gemini" / "tmp" / "demo" / "chats" / "large.json"
    chat.parent.mkdir(parents=True)
    chat.write_text(
        '{"projectHash":' + json.dumps(digest)
        + ',"messages":[{"content":' + json.dumps("body" * 100_000) + '}]}',
        encoding="utf-8",
    )
    original_read_text = Path.read_text

    def reject_chat_body(path, *args, **kwargs):
        if path == chat:
            raise AssertionError("session listing read the Gemini conversation body")
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", reject_chat_body)
    payload = scree.build_sessions(tmp_path)
    gemini = [item for item in payload["sessions"] if item["tool"] == "Gemini"]
    assert len(gemini) == 1
    assert gemini[0]["workspace"] == workspace
    assert gemini[0]["sizeBytes"] == chat.stat().st_size


def test_gemini_listing_uses_only_a_top_level_project_hash(tmp_path):
    real_workspace = "/Users/example/real-gemini-project"
    nested_workspace = "/Users/example/payload-lookalike"
    real_hash = hashlib.sha256(real_workspace.encode()).hexdigest()
    nested_hash = hashlib.sha256(nested_workspace.encode()).hexdigest()
    registry = tmp_path / ".gemini" / "projects.json"
    registry.parent.mkdir(parents=True)
    registry.write_text(json.dumps({
        "projects": {real_workspace: {}, nested_workspace: {}},
    }), encoding="utf-8")
    chat = tmp_path / ".gemini" / "tmp" / "demo" / "chats" / "chat.json"
    chat.parent.mkdir(parents=True)
    chat.write_text(json.dumps({
        "messages": [{"tool": {"projectHash": nested_hash}}],
        "projectHash": real_hash,
        "sessionId": "chat",
    }), encoding="utf-8")

    payload = scree.build_sessions(tmp_path)
    gemini = [item for item in payload["sessions"]
              if item["tool"] == "Gemini"]
    assert len(gemini) == 1
    assert gemini[0]["workspace"] == real_workspace


def test_gemini_listing_reports_metadata_beyond_prefix_as_truncated(
        tmp_path, monkeypatch):
    monkeypatch.setattr(scree, "GEMINI_CHAT_METADATA_PREFIX_BYTES", 128)
    workspace = "/Users/example/late-gemini-metadata"
    digest = hashlib.sha256(workspace.encode()).hexdigest()
    registry = tmp_path / ".gemini" / "projects.json"
    registry.parent.mkdir(parents=True)
    registry.write_text(
        json.dumps({"projects": {workspace: {}}}), encoding="utf-8")
    chat = tmp_path / ".gemini" / "tmp" / "demo" / "chats" / "chat.json"
    chat.parent.mkdir(parents=True)
    chat.write_text(json.dumps({
        "messages": [{"content": "x" * 1000}],
        "projectHash": digest,
    }), encoding="utf-8")

    payload = scree.build_sessions(tmp_path)
    listed = [item for item in payload["sessions"]
              if item["tool"] == "Gemini"]
    gemini = next(item for item in payload["coverage"]["stores"]
                  if item["store"] == "Gemini")
    assert len(listed) == 1
    assert listed[0]["workspace"] == ""
    assert gemini["status"] == "truncated"
    assert payload["coverage"]["complete"] is False


@pytest.mark.parametrize("relative", [
    Path("unexpected.json"),
    Path("demo") / "not-chats" / "chat.json",
    Path("demo") / "chats" / "nested" / "chat.json",
])
def test_gemini_listing_marks_json_outside_chat_layout_unrecognized(
        tmp_path, relative):
    leaf = tmp_path / ".gemini" / "tmp" / relative
    leaf.parent.mkdir(parents=True)
    leaf.write_text('{"messages":[]}', encoding="utf-8")

    payload = scree.build_sessions(tmp_path)
    gemini = next(item for item in payload["coverage"]["stores"]
                  if item["store"] == "Gemini")
    assert gemini["status"] == "unrecognized"
    assert gemini["unrecognized"] >= 1
    assert payload["coverage"]["complete"] is False


def test_gemini_chats_without_a_registry_entry_admit_they_have_no_workspace(tmp_path):
    """디렉터리 이름이 워크스페이스 마지막 요소를 닮았다고 해서 아는 것은
    아니다. 지울지 말지 정하는 사람에게 추측한 경로를 보여주면 안 된다."""
    home = tmp_path
    (home / ".gemini").mkdir(parents=True)
    chats = home / ".gemini" / "tmp" / "looks-like-a-repo" / "chats"
    chats.mkdir(parents=True)
    (chats / "a.json").write_text(
        json.dumps({"projectHash": "0" * 64, "messages": []}), encoding="utf-8")

    gemini = [s for s in scree.build_sessions(home)["sessions"] if s["tool"] == "Gemini"]
    assert len(gemini) == 1
    assert gemini[0]["workspace"] == ""
    assert gemini[0]["workspaceExists"] is None


def test_titles_answers_many_named_sessions_in_one_pass(tmp_path):
    """한 화면이 서른 개 행을 보여주려고 서른 번 프로세스를 띄우면
    안 된다."""
    first = _session_with_turns(tmp_path / "a.jsonl", ("user", "결제 오류를 재현해줘"))
    second = _session_with_turns(tmp_path / "b.jsonl", ("user", "빌드가 깨졌어"))
    out = scree.build_titles_many([str(first), str(second)], tmp_path)
    assert set(out["titles"]) == {str(first), str(second)}
    assert out["titles"][str(first)]["titleSource"] == "first-request"
    assert "결제" in out["titles"][str(first)]["title"]


def test_titles_masks_by_default(tmp_path):
    src = _session_with_turns(tmp_path / "a.jsonl", ("user", "연락처는 someone@example.com 이야"))
    out = scree.build_titles_many([str(src)], tmp_path)
    assert "someone@example.com" not in json.dumps(out, ensure_ascii=False)


def test_titles_survives_one_unreadable_session(tmp_path):
    """한 세션을 못 읽었다고 나머지 스물아홉 개가 제목을 잃으면 안 된다."""
    good = _session_with_turns(tmp_path / "a.jsonl", ("user", "빌드가 깨졌어"))
    out = scree.build_titles_many([str(good), str(tmp_path / "gone.jsonl")], tmp_path)
    assert out["titles"][str(good)]["title"]
    assert len(out["titles"]) == 2


def test_titles_cli_reads_stdin(tmp_path, capsys, monkeypatch):
    src = _session_with_turns(tmp_path / "a.jsonl", ("user", "빌드가 깨졌어"))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps([str(src)])))
    assert scree.main(["titles", "--home", str(tmp_path)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["titles"][str(src)]["title"]


def test_the_judgment_and_the_browser_walk_the_same_stores(bind_home):
    """프로바이더를 한쪽에만 추가하는 실수를 막는다. Gemini가 정확히 그렇게
    해서 판정에는 보이고 브라우저에는 안 보였다."""
    records, statuses = scree.collect_all(bind_home["home"])
    assert {s["store"] for s in statuses} >= {"Codex", "Claude", "Gemini"}
    assert records, "픽스처 홈에 기록이 있어야 한다"


def test_gemini_keeps_registry_semantics_in_the_report_and_chats_in_the_browser(tmp_path):
    """report의 Gemini는 등록된 프로젝트(retention·lineage가 원하는 것)이고,
    브라우저의 Gemini는 대화 자체다. 같은 이름이지만 다른 질문이다."""
    home = tmp_path
    workspace = "/Users/example/IdeaProjects/demo"
    digest = hashlib.sha256(workspace.encode("utf-8")).hexdigest()
    (home / ".gemini").mkdir(parents=True)
    (home / ".gemini" / "projects.json").write_text(
        json.dumps({"projects": {workspace: {}}}), encoding="utf-8")
    chats = home / ".gemini" / "tmp" / "demo" / "chats"
    chats.mkdir(parents=True)
    for name in ("a", "b", "c"):
        (chats / f"{name}.json").write_text(
            json.dumps({"projectHash": digest, "messages": []}), encoding="utf-8")

    report = scree.build_scree(home)
    gemini_store = next(s for s in report["stores"] if s["store"] == "Gemini")
    assert gemini_store["count"] == 1, "report는 등록된 프로젝트 수를 센다"

    browser = [s for s in scree.build_sessions(home)["sessions"] if s["tool"] == "Gemini"]
    assert len(browser) == 3, "브라우저는 대화 수를 센다"


# --- search: 전체 세션 본문 검색 (사용자가 물어야만 동작) ---------------------


def _stored_session(home, name, *turns):
    """search는 이름으로 받는 게 아니라 스스로 찾아야 하므로, 세션을 실제
    프로바이더 저장소 안에 놓는다."""
    return _session_with_turns(
        home / ".claude" / "projects" / "-Users-example-repo" / f"{name}.jsonl", *turns)



def test_search_finds_the_phrase_across_sessions(tmp_path):
    a = _stored_session(tmp_path, "a", ("user", "npm cache clean 으로 정리했다"))
    _stored_session(tmp_path, "b", ("user", "관계 없는 이야기"))
    out = scree.build_search("npm cache clean", tmp_path)
    assert [m["source"] for m in out["matches"]] == [str(a)]
    assert "npm cache clean" in out["matches"][0]["snippet"]
    assert out["matches"][0]["isUser"] is True


def test_search_scans_every_fragment_but_counts_one_codex_session(tmp_path):
    session_id = "01a0476f-51b6-70d2-b416-9d5651cd8191"
    store = tmp_path / ".codex" / "sessions" / "2026" / "09" / "04"
    sources = [
        store / f"rollout-{session_id}-one.jsonl",
        store / f"rollout-{session_id}-two.jsonl",
    ]
    message = {
        "timestamp": "2026-09-04T00:00:00Z",
        "type": "response_item",
        "payload": {"type": "message", "id": "same-event",
                    "role": "user", "content": [{
                        "type": "input_text", "text": "logical fragment needle"}]},
    }
    for source in sources:
        _write(source, _jsonl(
            {"type": "session_meta", "payload": {
                "id": session_id, "cwd": "/work"}},
            message,
        ))

    out = scree.build_search("logical fragment needle", tmp_path)

    assert out["totalSessions"] == 1
    assert out["scannedSessions"] == 1
    assert out["totalArtifacts"] == 2
    assert out["scannedArtifacts"] == 2
    assert len(out["matches"]) == 1
    assert out["matches"][0]["sessionId"] == session_id
    assert out["matches"][0]["source"] in {str(source) for source in sources}


def test_search_is_case_insensitive_and_whitespace_normalised(tmp_path):
    _stored_session(tmp_path, "a", ("user", "Xcode   DerivedData 지움"))
    assert scree.build_search("xcode derivedData", tmp_path)["matches"]


def test_search_reports_coverage_rather_than_implying_it_looked_everywhere(tmp_path):
    """'결과 없음'과 '다 못 봤음'은 다른 사실이다. 시간 예산에 걸려 멈춘
    검색이 아무것도 못 찾았다고 보고하면 그건 거짓말이 된다."""
    for i in range(5):
        _stored_session(tmp_path, f"s{i}", ("user", f"찾는말 {i}"))
    complete = scree.build_search("찾는말", tmp_path)
    assert complete["coverage"] == "complete"
    assert complete["truncatedReason"] is None
    assert complete["scannedSessions"] == complete["totalSessions"]
    assert complete["definitive"] is True

    capped = scree.build_search("찾는말", tmp_path, limit=2)
    assert capped["coverage"] == "truncated"
    assert capped["truncatedReason"] == "limit"
    assert capped["definitive"] is False

    timed = scree.build_search("찾는말", tmp_path, budget_seconds=-1)
    assert timed["coverage"] == "truncated"
    assert timed["truncatedReason"] == "time"


def test_search_first_stops_after_newest_hit_and_withholds_global_coverage(tmp_path):
    for index in range(3):
        source = _stored_session(
            tmp_path, f"first-{index}", ("user", f"first match {index}"))
        os.utime(source, (100 + index, 100 + index))

    out = scree.build_search("first match", tmp_path, first=True)

    assert len(out["matches"]) == 1
    assert out["scannedSessions"] == 1
    assert out["totalSessions"] == 3
    assert out["coverage"] == "truncated"
    assert out["truncatedReason"] == "first-match"
    assert out["definitive"] is False


def test_search_counts_sessions_it_could_not_read(tmp_path):
    _stored_session(tmp_path, "ok", ("user", "찾는말"))
    blocked = _stored_session(tmp_path, "no", ("user", "찾는말"))
    blocked.chmod(0o000)
    try:
        out = scree.build_search("찾는말", tmp_path)
    finally:
        blocked.chmod(0o600)
    assert out["unreadableSessions"] == 1
    # 목록에 남은 후보는 모두 훑었지만 discovery도 같은 unreadable 파일을
    # 완전하게 분류하지 못했다. 두 단계 중 하나라도 불완전하면 전체 검색도
    # complete가 아니다.
    assert out["coverage"] == "truncated"
    assert out["truncatedReason"] == "discovery"
    # 그러나 못 읽은 세션이 있으면 "그런 대화 없음"이라고 단정할 수 없다.
    # 이것이 unknown이 none으로 오염되는 정확한 지점이다.
    assert out["definitive"] is False


def test_search_withholds_absence_when_store_discovery_is_incomplete(tmp_path):
    fixture = _desktop_session(tmp_path)
    fixture["metadata"].write_text("{broken", encoding="utf-8")

    out = scree.build_search("phrase-not-present", tmp_path)

    assert out["totalSessions"] == 0
    assert out["coverage"] == "truncated"
    assert out["truncatedReason"] == "discovery"
    assert out["definitive"] is False


def test_search_masks_by_default(tmp_path):
    _stored_session(tmp_path, "a", ("user", "연락처 someone@example.com 로 용량 문의"))
    masked = scree.build_search("용량", tmp_path)
    assert "someone@example.com" not in json.dumps(masked, ensure_ascii=False)
    assert masked["masked"] is True
    raw = scree.build_search("용량", tmp_path, raw=True)
    assert "someone@example.com" in json.dumps(raw, ensure_ascii=False)


@pytest.mark.parametrize(
    ("query", "stored"),
    [
        ("/tmp/ws", r"path is \/tmp\/ws"),
        ("STRASSE", r"name is Stra\u00dfe"),
    ],
)
def test_search_prefilter_preserves_json_escape_and_unicode_casefold_matches(
        tmp_path, monkeypatch, query, stored):
    """The byte gate may over-admit, but it cannot reject a decoded match."""
    monkeypatch.setattr(scree, "SEARCH_IO_CHUNK_BYTES", 9)
    source = tmp_path / ".claude" / "projects" / "-tmp-work" / "escaped.jsonl"
    source.parent.mkdir(parents=True)
    source.write_text(
        '{"cwd":"/tmp/work"}\n'
        + '{"message":{"role":"user","content":"'
        + stored
        + '"}}\n',
        encoding="utf-8",
    )

    result = scree.build_search(query, tmp_path, raw=True)

    assert len(result["matches"]) == 1
    assert result["coverage"] == "complete"
    assert result["definitive"] is True


def test_search_returns_a_window_not_the_whole_turn(tmp_path):
    """턴 하나가 수천 자일 수 있다. 읽는 사람에게 필요한 건 그 구절이
    들어앉은 문장이다."""
    _stored_session(tmp_path, "a", ("user", "앞" * 3000 + " 찾는말 " + "뒤" * 3000))
    snippet = scree.build_search("찾는말", tmp_path)["matches"][0]["snippet"]
    assert "찾는말" in snippet
    assert len(snippet) < scree.SEARCH_SNIPPET_CHARS + 40


def test_search_skips_an_oversized_jsonl_line_without_allocating_it_as_a_turn(
        tmp_path):
    source = tmp_path / ".claude" / "projects" / "-tmp-work" / "large.jsonl"
    source.parent.mkdir(parents=True)
    source.write_bytes(
        _jsonl({"cwd": "/tmp/work"}).encode()
        + b'{"damaged":"' + (b"x" * (scree.MAX_LINE_BYTES * 3)) + b'"}\n'
        + _jsonl({"message": {"role": "user", "content": "bounded phrase"}}).encode()
    )

    out = scree.build_search("bounded phrase", tmp_path)

    assert out["matches"], "a healthy record after the giant line remains searchable"
    assert out["truncatedSessions"] == 1
    assert out["coverage"] == "truncated"
    assert out["truncatedReason"] == "content"
    assert out["definitive"] is False


def test_search_reports_a_per_file_byte_cap_instead_of_claiming_no_match(
        tmp_path, monkeypatch):
    monkeypatch.setattr(scree, "SEARCH_PROBE_MAX_BYTES", 1024)
    source = tmp_path / ".claude" / "projects" / "-tmp-work" / "capped.jsonl"
    source.parent.mkdir(parents=True)
    source.write_bytes(
        _jsonl({"cwd": "/tmp/work"}).encode()
        + (b" " * 2048)
        + _jsonl({"message": {"role": "user", "content": "after byte cap"}}).encode()
    )

    out = scree.build_search("after byte cap", tmp_path)

    assert out["matches"] == []
    assert out["truncatedSessions"] == 1
    assert out["coverage"] == "truncated"
    assert out["truncatedReason"] == "content"
    assert out["definitive"] is False


@pytest.mark.parametrize("command", ["search", "evidence"])
def test_content_open_is_process_isolated_under_command_total_deadline(
        tmp_path, monkeypatch, command):
    _stored_session(tmp_path, "slow", ("user", "needle"))
    session_index = scree.build_sessions(tmp_path)
    monkeypatch.setattr(
        scree, "_build_sessions_isolated",
        lambda _home, _deadline: session_index)

    def blocked_open(*_args, **_kwargs):
        time.sleep(5)
        return (None, None, "unreadable")

    monkeypatch.setattr(scree, "_open_regular_nofollow", blocked_open)
    started = time.monotonic()
    if command == "search":
        out = scree.build_search("needle", tmp_path, budget_seconds=0.08)
    else:
        out = scree.build_evidence("needle", tmp_path, budget_seconds=0.08)

    assert time.monotonic() - started < 1.0
    assert out["coverage"] == "truncated"
    assert out["truncatedReason"] == "time"
    assert out["definitive"] is False


@pytest.mark.parametrize("command", ["search", "evidence"])
def test_malformed_matching_jsonl_line_is_incomplete_not_definitive_absence(
        tmp_path, command):
    source = (tmp_path / ".claude" / "projects" / "-tmp-work"
              / "malformed.jsonl")
    source.parent.mkdir(parents=True)
    source.write_text('{"cwd":"/tmp/work"}\n{"broken":"needle"\n',
                      encoding="utf-8")

    out = (scree.build_search("needle", tmp_path) if command == "search"
           else scree.build_evidence("needle", tmp_path))

    assert out["parseErrorSessions"] == 1
    assert out["coverage"] == "truncated"
    assert out["truncatedReason"] == "parse"
    assert out["definitive"] is False


def test_oversized_gemini_chat_is_listed_but_content_read_is_truncated(
        tmp_path, monkeypatch):
    monkeypatch.setattr(scree, "SESSION_CONTENT_MAX_BYTES", 1024)
    workspace = "/Users/example/gemini-cap"
    digest = hashlib.sha256(workspace.encode()).hexdigest()
    registry = tmp_path / ".gemini" / "projects.json"
    registry.parent.mkdir(parents=True)
    registry.write_text(json.dumps({"projects": {workspace: {}}}), encoding="utf-8")
    chat = tmp_path / ".gemini" / "tmp" / "demo" / "chats" / "large.json"
    chat.parent.mkdir(parents=True)
    chat.write_text(json.dumps({
        "projectHash": digest,
        "messages": [{"type": "user", "content": "gemini capped phrase" + "x" * 4000}],
    }), encoding="utf-8")

    sessions = scree.build_sessions(tmp_path)
    gemini = [item for item in sessions["sessions"] if item["tool"] == "Gemini"]
    assert len(gemini) == 1, "metadata listing does not need the oversized body"
    assert scree.build_inspect(chat, tmp_path)["status"] == "truncated"
    search = scree.build_search("gemini capped phrase", tmp_path)
    assert search["matches"] == []
    assert search["truncatedSessions"] == 1
    assert search["truncatedReason"] == "content"
    assert search["definitive"] is False


def test_search_caps_matches_per_session_so_one_file_cannot_fill_the_answer(tmp_path):
    turns = [("user", f"찾는말 {i}") for i in range(30)]
    _stored_session(tmp_path, "a", *turns)
    out = scree.build_search("찾는말", tmp_path)
    assert len(out["matches"]) == scree.SEARCH_MATCHES_PER_SESSION
    assert out["matchesOmittedAtLeast"] >= 1
    assert out["coverage"] == "truncated"
    assert out["truncatedReason"] == "limit"
    assert out["definitive"] is False


def test_search_single_last_session_global_limit_is_not_silently_sliced(
        tmp_path):
    _stored_session(tmp_path, "only",
                    ("user", "needle one"),
                    ("user", "needle two"),
                    ("user", "needle three"))

    out = scree.build_search("needle", tmp_path, limit=2)

    assert len(out["matches"]) == 2
    assert out["matchesOmittedAtLeast"] == 1
    assert out["coverage"] == "truncated"
    assert out["truncatedReason"] == "limit"
    assert out["definitive"] is False


def test_search_returns_newest_first(tmp_path):
    old = _stored_session(tmp_path, "old", ("user", "찾는말"))
    new = _stored_session(tmp_path, "new", ("user", "찾는말"))
    os.utime(old, (1_700_000_000, 1_700_000_000))
    os.utime(new, (1_800_000_000, 1_800_000_000))
    assert scree.build_search("찾는말", tmp_path)["matches"][0]["source"] == str(new)


def test_search_of_nothing_is_not_a_scan(tmp_path):
    """빈 질의는 기기 전체를 읽을 이유가 되지 않는다."""
    _stored_session(tmp_path, "a", ("user", "무언가"))
    out = scree.build_search("   ", tmp_path)
    assert out["matches"] == [] and out["scannedSessions"] == 0


def test_content_scans_exclude_editor_workspace_state_from_denominator(
        tmp_path):
    _stored_session(tmp_path, "conversation", ("user", "ordinary content"))
    workspace = tmp_path / "work"
    workspace.mkdir()
    for folder in ("Code", "Kiro"):
        manifest = (tmp_path / "Library" / "Application Support" / folder
                    / "User" / "workspaceStorage" / folder / "workspace.json")
        _write(manifest, json.dumps({"folder": workspace.as_uri()}))

    search = scree.build_search("phrase not present", tmp_path)
    evidence = scree.build_evidence("phrase not present", tmp_path)

    for result in (search, evidence):
        assert result["totalSessions"] == 1
        assert result["scannedSessions"] == 1
        assert result["unreadableSessions"] == 0
        assert result["coverage"] == "complete"
        assert result["definitive"] is True


def test_provider_workspace_probe_is_hard_bounded_outside_desktop(
        tmp_path, monkeypatch):
    blocked_workspace = "/Volumes/provider-never-returns/project"
    _stored_session(tmp_path, "blocked", ("user", "ordinary content"))
    source = next((tmp_path / ".claude" / "projects").rglob("*.jsonl"))
    payload = source.read_text(encoding="utf-8")
    source.write_text(
        payload.replace('"cwd": "/w"',
                        f'"cwd": "{blocked_workspace}"'),
        encoding="utf-8",
    )
    original_stat = os.stat

    def block_provider_location(path, *args, **kwargs):
        if os.fspath(path) == blocked_workspace and not args and not kwargs:
            time.sleep(5)
            raise AssertionError("the isolated workspace worker should be killed")
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", block_provider_location)
    monkeypatch.setattr(
        scree, "CLAUDE_DESKTOP_WORKSPACE_PROBE_SECONDS", 0.05)
    started = time.monotonic()

    result = scree.build_sessions(tmp_path)

    assert time.monotonic() - started < 1.0
    session = next(item for item in result["sessions"]
                   if item["source"] == str(source))
    assert session["workspace"] == blocked_workspace
    assert session["workspaceExists"] is None
    workspace_coverage = next(
        item for item in result["coverage"]["stores"]
        if item["store"] == scree.WORKSPACE_PATHS_STORE)
    assert workspace_coverage["status"] == "truncated"
    assert workspace_coverage["unrecognized"] == 1
    assert result["coverage"]["complete"] is False


def test_main_report_preserves_unknown_workspace_without_orphaning_it(
        tmp_path, monkeypatch):
    blocked_workspace = "/Volumes/provider-never-returns/project"
    _stored_session(tmp_path, "blocked", ("user", "ordinary content"))
    source = next((tmp_path / ".claude" / "projects").rglob("*.jsonl"))
    source.write_text(
        source.read_text(encoding="utf-8").replace(
            '"cwd": "/w"', f'"cwd": "{blocked_workspace}"'),
        encoding="utf-8")
    original_stat = os.stat

    def block_provider_location(path, *args, **kwargs):
        if os.fspath(path).startswith(blocked_workspace) and not args and not kwargs:
            time.sleep(5)
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", block_provider_location)
    monkeypatch.setattr(
        scree, "CLAUDE_DESKTOP_WORKSPACE_PROBE_SECONDS", 0.05)
    monkeypatch.setattr(
        scree, "collect_worktrees_isolated",
        lambda *_args, **_kwargs: {
            "items": [], "registered_missing": [], "scope": "bounded-test",
            "global_complete": False, "observed_workspaces": 1,
            "unreadable": 1, "truncated": True,
        })
    started = time.monotonic()

    result = scree.build_scree(tmp_path)

    assert time.monotonic() - started < 1.0
    group = next(item for item in result["groups"]
                 if blocked_workspace in item["workspaces"])
    assert group["orphan"] is None
    assert "orphan_basis" not in group
    lineage = next(item for item in result["lineage"]["paths"]
                   if item["path"] == blocked_workspace)
    assert lineage["exists"] is None
    assert lineage["has_git"] is None
    assert result["lineage"]["summary"]["unknown"] == 1


@pytest.mark.parametrize("builder", [scree.build_search, scree.build_evidence])
def test_content_command_budget_includes_session_discovery(
        tmp_path, monkeypatch, builder):
    def blocked(*_args, **_kwargs):
        time.sleep(5)
        raise AssertionError("isolated discovery should be terminated")

    monkeypatch.setattr(scree, "build_sessions", blocked)
    started = time.monotonic()

    result = builder("needle", tmp_path, budget_seconds=0.05)

    assert time.monotonic() - started < 1.0
    assert result["definitive"] is False
    assert result["truncatedReason"] in ("time", "discovery")


def test_search_is_not_reachable_from_the_judgment_path(bind_home):
    """판정은 metadata-only로 남는다. report 출력 어디에도 search가 내는
    키가 나타나지 않는 것으로 고정한다."""
    report = scree.build_scree(bind_home["home"])

    def keys(node):
        if isinstance(node, dict):
            for key, value in node.items():
                yield key
                yield from keys(value)
        elif isinstance(node, list):
            for item in node:
                yield from keys(item)

    present = set(keys(report))
    for forbidden in ("snippet", "matches", "coverage", "scannedSessions"):
        assert forbidden not in present


def test_search_cli_emits_json(tmp_path, capsys):
    _stored_session(tmp_path, "a", ("user", "찾는말"))
    assert scree.main(["search", "찾는말", "--home", str(tmp_path)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["matches"] and payload["coverage"] == "complete"


def test_search_hits_come_from_the_same_conversation_the_viewer_shows(tmp_path):
    """viewer와 search가 '대화란 무엇인가'를 다르게 정의하면 안 된다.
    Codex는 한 응답을 두 줄로 기록하고, developer/system은 하네스가
    에이전트에게 하는 말이지 대화가 아니다."""
    src = (tmp_path / ".claude" / "projects" / "-Users-example-repo" / "s.jsonl")
    src.parent.mkdir(parents=True)
    _write(src, _jsonl(
        {"cwd": "/w"},
        {"message": {"role": "developer", "content": [
            {"type": "text", "text": "하네스 지시: 찾는말 을 절대 언급하지 말 것"}]}},
        {"message": {"role": "assistant", "content": [
            {"type": "text", "text": "찾는말 처리했습니다"}]}},
        {"message": {"role": "assistant", "content": [
            {"type": "text", "text": "찾는말 처리했습니다"}]}},
    ))
    out = scree.build_search("찾는말", tmp_path)
    assert len(out["matches"]) == 1, "중복 응답과 하네스 발화는 히트가 아니다"
    assert out["matches"][0]["role"] == "assistant"


def test_search_labels_its_own_evidence_kind(tmp_path):
    """대화에 나왔다는 것과 실제로 실행됐다는 것은 다른 주장이다. 둘을
    합치면 '81번 등장'이 '81번 실행'이 된다."""
    _stored_session(tmp_path, "a", ("user", "npm cache clean 하자"))
    assert scree.build_search("npm cache clean", tmp_path)["evidenceKind"] == "conversation_mention"


def test_search_accepts_the_query_from_a_file_so_it_is_not_in_argv(tmp_path, capsys):
    """어떤 로컬 프로세스도 남의 argv를 읽을 수 있다. 검색어는 이 도구가
    다루는 것 중 가장 사적인 값이고, '아무것도 남기지 않는다'고 선언한
    명령이 질문 자체를 방송하면 안 된다."""
    _stored_session(tmp_path, "a", ("user", "찾는말"))
    query_file = tmp_path / "q.txt"
    query_file.write_text("찾는말", encoding="utf-8")
    assert scree.main(["search", "--query-file", str(query_file),
                       "--home", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)["matches"]


def test_search_query_file_is_bounded_before_decoding(tmp_path, capsys):
    query_file = tmp_path / "oversized-query.txt"
    query_file.write_bytes(b"x" * 4097)

    assert scree.main(["search", "--query-file", str(query_file),
                       "--home", str(tmp_path)]) == 2
    assert "at most 4096 UTF-8 bytes" in capsys.readouterr().err


@pytest.mark.parametrize("damage", ["symlink", "fifo"])
def test_search_query_file_rejects_nonregular_or_linked_input(
        tmp_path, capsys, damage):
    query_file = tmp_path / "query-input"
    if damage == "symlink":
        outside = tmp_path / "outside-query"
        outside.write_text("private query", encoding="utf-8")
        query_file.symlink_to(outside)
    else:
        os.mkfifo(query_file)

    started = time.monotonic()
    result = scree.main([
        "search", "--query-file", str(query_file), "--home", str(tmp_path),
    ])
    assert time.monotonic() - started < 1.0
    assert result == 1
    assert "regular file" in capsys.readouterr().err


def test_search_without_a_query_is_an_error_not_an_empty_scan(tmp_path, capsys):
    assert scree.main(["search", "--home", str(tmp_path)]) == 2


# --- evidence: 네 종류를 절대 합치지 않는다 ---------------------------------


def _evidence_home(tmp_path):
    """실행 기록이 있는 Claude 세션 하나와 Codex 세션 하나."""
    claude = tmp_path / ".claude" / "projects" / "-Users-example-repo" / "a.jsonl"
    claude.parent.mkdir(parents=True)
    _write(claude, _jsonl(
        {"cwd": "/w"},
        {"timestamp": "2026-08-14T00:00:00Z",
         "uuid": "message-claude-1",
         "message": {"role": "user", "content": [
             {"type": "text", "text": "npm cache clean 하는 게 좋을까?"}]}},
        {"timestamp": "2026-08-14T00:01:00Z",
         "message": {"role": "assistant", "content": [
             {"type": "tool_use", "id": "call-claude-1", "name": "Bash",
              "input": {"command": "npm cache clean --force"}}]}},
        {"timestamp": "2026-08-14T00:01:01Z",
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "call-claude-1",
              "content": "done"}]}},
    ))
    codex = tmp_path / ".codex" / "sessions" / "2026" / "08" / "14" / "rollout-x.jsonl"
    codex.parent.mkdir(parents=True)
    _write(codex, _jsonl(
        {"timestamp": "2026-08-14T00:02:00Z", "type": "session_meta",
         "payload": {"id": "codex-x", "cwd": "/w"}},
        {"timestamp": "2026-08-14T00:03:00Z", "type": "response_item",
         "payload": {"type": "function_call", "name": "exec_command",
                     "call_id": "call-codex-1",
                     "arguments": json.dumps({"cmd": "npm cache clean --force",
                                              "workdir": "/w"})}},
        {"timestamp": "2026-08-14T00:03:01Z", "type": "response_item",
         "payload": {"type": "function_call_output", "call_id": "call-codex-1",
                     "output": "Process exited with code 0\nFinal output:\ndone"}},
    ))
    return tmp_path


def test_evidence_keeps_a_mention_and_an_execution_apart(tmp_path):
    """'npm cache clean 하는 게 좋을까?'와 실제로 그 명령을 실행한 것은
    다른 주장이다. 합치면 '81번 등장'이 '81번 실행'이 된다."""
    out = scree.build_evidence("npm cache clean", _evidence_home(tmp_path))
    mentions = out["conversationMentions"]
    invocations = out["providerToolInvocations"]
    assert len(mentions) == 1 and "좋을까" in mentions[0]["snippet"]
    assert all(m["kind"] == "conversation_mention" for m in mentions)
    assert len(invocations) == 2, "Claude tool_use와 Codex exec_command 둘 다"
    assert all(e["kind"] == "provider_tool_invocation" for e in invocations)
    assert all(e["status"] == "completed" for e in invocations)
    assert all("npm cache clean --force" in e["command"] for e in invocations)
    assert all(isinstance(row["lastActiveEpoch"], (int, float))
               for row in mentions + invocations)
    assert mentions[0]["at"] == "2026-08-14T00:00:00Z"


def test_evidence_reads_visible_turns_from_gemini_single_json(tmp_path):
    workspace = "/Users/example/gemini-evidence"
    digest = hashlib.sha256(workspace.encode("utf-8")).hexdigest()
    registry = tmp_path / ".gemini" / "projects.json"
    _write(registry, json.dumps({"projects": {workspace: {}}}))
    chat = tmp_path / ".gemini" / "tmp" / "bucket" / "chats" / "chat.json"
    _write(chat, json.dumps({
        "projectHash": digest,
        "sessionId": "gemini-evidence",
        "messages": [{
            "uuid": "gemini-turn-1",
            "timestamp": "2026-08-31T01:02:03Z",
            "type": "user",
            "content": [{"text": "Gemini cache recovery phrase"}],
        }],
    }))

    out = scree.build_evidence("cache recovery phrase", tmp_path)

    assert len(out["conversationMentions"]) == 1
    mention = out["conversationMentions"][0]
    assert mention["tool"] == "Gemini"
    assert mention["source"] == str(chat)
    assert "cache recovery phrase" in mention["snippet"]
    assert out["totalSessions"] == out["scannedSessions"] == 1
    assert out["definitive"] is True


def test_evidence_withholds_absence_for_unrecognized_gemini_messages(
        tmp_path):
    workspace = "/Users/example/damaged-gemini"
    digest = hashlib.sha256(workspace.encode("utf-8")).hexdigest()
    _write(tmp_path / ".gemini" / "projects.json",
           json.dumps({"projects": {workspace: {}}}))
    _write(tmp_path / ".gemini" / "tmp" / "bucket" / "chats" / "bad.json",
           json.dumps({
               "projectHash": digest,
               "sessionId": "damaged",
               "messages": {"not": "an array"},
           }))

    out = scree.build_evidence("phrase not present", tmp_path)

    assert out["conversationMentions"] == []
    assert out["unreadableSessions"] == 1
    assert out["coverage"] == "truncated"
    assert out["truncatedReason"] == "unreadable"
    assert out["definitive"] is False


def test_evidence_never_returns_a_merged_total(tmp_path):
    """네 종류는 네 리스트로 남는다. 합계 필드를 두는 순간 강도가 사라진다."""
    out = scree.build_evidence("npm cache clean", _evidence_home(tmp_path))
    for key in ("conversationMentions", "providerToolInvocations",
                "modoreCleanupReceipts", "filesystemObservations"):
        assert isinstance(out[key], list)
    assert "totalEvidence" not in out and "evidenceCount" not in out


def test_evidence_reports_the_whole_invocation_not_only_the_phrase(tmp_path):
    """`rg -e 'npm cache clean'`은 그 문구를 검색하려는 호출이다. 호출
    텍스트만으로 실행 완료를 단정하지 않고 전체 명령과 요청 상태를 보인다."""
    home = tmp_path
    src = home / ".claude" / "projects" / "-Users-example-repo" / "a.jsonl"
    src.parent.mkdir(parents=True)
    _write(src, _jsonl(
        {"cwd": "/w"},
        {"message": {"role": "assistant", "content": [
            {"type": "tool_use", "name": "Bash",
             "input": {"command": "rg -e 'npm cache clean' ~/.claude"}}]}},
    ))
    invocations = scree.build_evidence("npm cache clean", home)["providerToolInvocations"]
    assert len(invocations) == 1
    assert invocations[0]["command"].startswith("rg -e")
    assert invocations[0]["status"] == "unknown"


def test_evidence_correlates_provider_results_without_promoting_a_call(tmp_path):
    """호출 레코드만 있으면 실행 증거가 아니다. provider 결과와 call id를
    결합한 뒤에도 완료/실패/차단/요청됨의 강도를 그대로 보존한다."""
    src = tmp_path / ".claude" / "projects" / "-Users-example-repo" / "a.jsonl"
    src.parent.mkdir(parents=True)
    _write(src, _jsonl(
        {"message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "ok", "name": "Bash",
             "input": {"command": "cleanup cache ok"}},
            {"type": "tool_use", "id": "failed", "name": "Bash",
             "input": {"command": "cleanup cache failed"}},
            {"type": "tool_use", "id": "denied", "name": "Bash",
             "input": {"command": "cleanup cache denied"}},
            {"type": "tool_use", "id": "pending", "name": "Bash",
             "input": {"command": "cleanup cache pending"}},
        ]}},
        {"message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "ok", "content": "done"},
            {"type": "tool_result", "tool_use_id": "failed",
             "content": "Exit code 2\nprocess failed"},
            {"type": "tool_result", "tool_use_id": "denied", "is_error": True,
             "content": "permission denied"},
        ]}},
    ))
    rows = scree.build_evidence("cleanup cache", tmp_path)["providerToolInvocations"]
    assert {row["callId"]: row["status"] for row in rows} == {
        "ok": "completed", "failed": "failed", "denied": "denied",
    }
    out = scree.build_evidence("cleanup cache", tmp_path)
    assert out["evidenceOmittedAtLeast"] >= 1
    assert out["coverage"] == "truncated"
    assert out["definitive"] is False


def test_evidence_single_session_global_limit_is_not_silently_exceeded(
        tmp_path):
    _stored_session(tmp_path, "only",
                    ("user", "needle one"),
                    ("user", "needle two"),
                    ("user", "needle three"))

    out = scree.build_evidence("needle", tmp_path, limit=1)

    assert len(out["conversationMentions"]) == 1
    assert out["providerToolInvocations"] == []
    assert out["evidenceOmittedAtLeast"] == 2
    assert out["coverage"] == "truncated"
    assert out["truncatedReason"] == "limit"
    assert out["definitive"] is False


def test_evidence_gate_preserves_escaped_unicode_casefold_match(tmp_path):
    source = tmp_path / ".claude" / "projects" / "-tmp-work" / "escaped.jsonl"
    source.parent.mkdir(parents=True)
    source.write_text(
        '{"cwd":"/tmp/work"}\n'
        '{"message":{"role":"user","content":"Stra\\u00dfe cleanup"}}\n',
        encoding="utf-8",
    )

    out = scree.build_evidence("STRASSE", tmp_path, raw=True)

    assert len(out["conversationMentions"]) == 1
    assert out["coverage"] == "complete"
    assert out["definitive"] is True


def test_evidence_malformed_claude_tool_input_is_incomplete_not_a_crash(
        tmp_path):
    source = tmp_path / ".claude" / "projects" / "-tmp-work" / "bad.jsonl"
    source.parent.mkdir(parents=True)
    _write(source, _jsonl(
        {"cwd": "/tmp/work"},
        {"message": {"role": "assistant", "content": [{
            "type": "tool_use", "id": "bad", "name": "Bash",
            "input": "needle in malformed input",
        }]}},
    ))

    out = scree.build_evidence("needle", tmp_path)

    assert out["providerToolInvocations"] == []
    assert out["parseErrorSessions"] == 1
    assert out["coverage"] == "truncated"
    assert out["truncatedReason"] == "parse"
    assert out["definitive"] is False


def test_evidence_reads_codex_exit_and_denial_outcomes(tmp_path):
    src = tmp_path / ".codex" / "sessions" / "2026" / "08" / "rollout.jsonl"
    src.parent.mkdir(parents=True)
    records = [{"type": "session_meta", "payload": {"id": "s", "cwd": "/w"}}]
    outcomes = {
        "ok": json.dumps({"exit_code": 0, "output": "done"}),
        "failed": "Process exited with code 2\nFinal output:\nerror",
        "denied": "Process exited with code 1\nFinal output:\npermission denied",
    }
    for call_id in outcomes:
        records.append({
            "timestamp": f"2026-08-14T00:0{len(records)}:00Z",
            "type": "response_item",
            "payload": {"type": "function_call", "name": "exec_command",
                        "call_id": call_id,
                        "arguments": json.dumps({"cmd": f"storage tool {call_id}"})},
        })
    for call_id, output in outcomes.items():
        records.append({
            "type": "response_item",
            "payload": {"type": "function_call_output", "call_id": call_id,
                        "output": output},
        })
    _write(src, _jsonl(*records))

    rows = scree.build_evidence("storage tool", tmp_path)["providerToolInvocations"]
    assert {row["callId"]: row["status"] for row in rows} == {
        "ok": "completed", "failed": "failed", "denied": "denied",
    }


def test_evidence_dedupes_claude_resume_replay_across_session_files(tmp_path):
    """resume/fork가 같은 provider UUID와 call id를 새 JSONL에 replay해도
    한 발언과 한 호출은 corpus 전체에서 한 번만 나온다."""
    store = tmp_path / ".claude" / "projects" / "-Users-example-repo"
    store.mkdir(parents=True)
    records = _jsonl(
        {"timestamp": "2026-08-04T00:00:00Z", "uuid": "turn-same",
         "message": {"role": "user", "content": [
             {"type": "text", "text": "replay cache 정리"}]}},
        {"timestamp": "2026-08-04T00:01:00Z",
         "message": {"role": "assistant", "content": [
             {"type": "tool_use", "id": "call-same", "name": "Bash",
              "input": {"command": "replay cache clean"}}]}},
        {"message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "call-same", "content": "done"}]}},
    )
    _write(store / "original.jsonl", records)
    _write(store / "resumed.jsonl", records)

    out = scree.build_evidence("replay cache", tmp_path)
    assert len(out["conversationMentions"]) == 1
    assert len(out["providerToolInvocations"]) == 1


def test_evidence_turn_without_timestamp_stays_unknown_not_session_mtime(tmp_path):
    src = tmp_path / ".claude" / "projects" / "-Users-example-repo" / "a.jsonl"
    src.parent.mkdir(parents=True)
    _write(src, _jsonl(
        {"message": {"role": "user", "content": [
            {"type": "text", "text": "timestamp 없는 storage 발언"}]}},
    ))
    hit = scree.build_evidence("storage", tmp_path)["conversationMentions"][0]
    assert hit["at"] is None
    assert "lastActiveEpoch" in hit, "세션 provenance는 남아도 timeline 대체 시각은 아니다"


def test_visible_turn_provenance_is_shared_by_search_and_inspect(tmp_path):
    src = tmp_path / "session.jsonl"
    _write(src, _jsonl(
        {"timestamp": "2026-08-04T01:02:03Z", "uuid": "turn-shared",
         "message": {"role": "user", "content": [
             {"type": "text", "text": "shared timestamp storage"}]}},
    ))
    search = scree._search_one_session(src, "storage", raw=False)[0][0]
    inspect = scree.build_inspect(src, tmp_path)["turns"][0]
    assert search["at"] == inspect["at"] == "2026-08-04T01:02:03Z"
    assert search["eventId"] == inspect["eventId"] == "turn-shared"


def test_evidence_reads_modore_receipts_as_their_own_kind(tmp_path):
    support = tmp_path / "Library" / "Application Support" / "Modore" / "cleanup-receipts"
    support.mkdir(parents=True)
    (support / "20260814T000000Z-npm_cache-1.tsv").write_text(
        "version\t1\ntimestamp\t2026-08-14T00:00:00Z\nstatus\tcomplete\n"
        "recipeId\tnpm_cache\nlabel\tnpm 캐시\nestimatedKB\t3400000\n"
        "reclaimedKB\t3200000\nphysicalDeltaKB\t3100000\n",
        encoding="utf-8")
    receipts = scree.read_cleanup_receipts(tmp_path)
    assert len(receipts) == 1
    assert receipts[0]["kind"] == "modore_cleanup_receipt"
    assert receipts[0]["recipeId"] == "npm_cache"
    assert receipts[0]["estimatedKB"] == 3_400_000
    assert receipts[0]["reclaimedKB"] == 3_200_000
    assert receipts[0]["physicalDeltaKB"] == 3_100_000
    assert receipts[0]["physicalDeltaBytes"] == 3_100_000 * 1024


@pytest.mark.parametrize("raw,expected", [
    ("-1024", -1024), ("0", 0), ("1024", 1024), ("", None),
    ("invalid", None), ("9223372036854775808", None), ("-9223372036854775809", None),
])
def test_receipt_byte_accounting_preserves_sign_and_unknown(tmp_path, raw, expected):
    directory = tmp_path / "Library" / "Application Support" / "Modore" / "cleanup-receipts"
    directory.mkdir(parents=True)
    (directory / "sample.tsv").write_text(
        "version\t1\ntimestamp\t2026-09-07T00:00:00Z\nstatus\tcomplete\n"
        "accountingVersion\t2\nphysicalDeltaKB\t777\n"
        f"physicalDeltaBytes\t{raw}\nreclaimedBytes\t\nreclaimedKB\t888\n", encoding="utf-8"
    )
    receipts, status = scree._read_cleanup_receipts_bounded(tmp_path)
    assert status == "ok"
    assert receipts[0]["physicalDeltaBytes"] == expected
    assert receipts[0]["reclaimedBytes"] is None


def test_legacy_receipt_zero_does_not_prove_an_unchanged_volume():
    assert scree._receipt_bytes({"physicalDeltaKB": "0"}, "physicalDelta", signed=True) is None
    assert scree._receipt_bytes({"physicalDeltaKB": "-2"}, "physicalDelta", signed=True) == -2048
    assert scree._receipt_bytes({"physicalDeltaKB": "2"}, "physicalDelta", signed=True) == 2048


@pytest.mark.parametrize("version", ["invalid", "", "99", "9223372036854775808"])
def test_receipt_unknown_accounting_version_never_reenables_legacy_fallback(tmp_path, version):
    directory = tmp_path / "Library" / "Application Support" / "Modore" / "cleanup-receipts"
    directory.mkdir(parents=True)
    (directory / "sample.tsv").write_text(
        "version\t1\ntimestamp\t2026-09-07T00:00:00Z\nstatus\tcomplete\n"
        f"accountingVersion\t{version}\nphysicalDeltaKB\t777\nphysicalDeltaBytes\t1024\n"
    )
    receipt = scree.read_cleanup_receipts(tmp_path)[0]
    assert receipt["accountingVersion"] is not None
    assert receipt["physicalDeltaBytes"] is None


def test_evidence_reads_free_space_observations_without_joining_them(tmp_path):
    """삭제 뒤에 공간이 생긴 것은 순서지 증명이 아니다. 숫자와 시각만
    내고 그 사이에 화살표를 그리지 않는다."""
    support = tmp_path / "Library" / "Application Support" / "Modore"
    support.mkdir(parents=True)
    (support / "storage-samples.tsv").write_text(
        "2026-08-13T11:25:25Z\t11035252\t9861124\twarning\n"
        "2026-08-14T00:05:00Z\t24035252\t0\tnormal\n", encoding="utf-8")
    observations = scree.read_storage_observations(tmp_path)
    assert [o["kind"] for o in observations] == ["filesystem_observation"] * 2
    assert observations[1]["freeKB"] == 24_035_252
    # 관찰에는 어떤 원인 필드도 없다.
    assert not any("cause" in o or "because" in o for o in observations)


def test_evidence_auxiliary_files_are_nofollow_and_size_bounded(
        tmp_path, monkeypatch):
    support = (tmp_path / "Library" / "Application Support" / "Modore")
    receipts = support / "cleanup-receipts"
    receipts.mkdir(parents=True)
    outside = tmp_path / "outside.tsv"
    outside.write_text(
        "timestamp\t2026-08-14T00:00:00Z\nrecipeId\tsecret\n",
        encoding="utf-8")
    (receipts / "linked.tsv").symlink_to(outside)
    monkeypatch.setattr(scree, "EVIDENCE_RECEIPT_MAX_BYTES", 32)
    (receipts / "oversized.tsv").write_text(
        "timestamp\t2026-08-14T00:00:00Z\n" + "x" * 100,
        encoding="utf-8")

    out = scree.build_evidence("", tmp_path)

    assert out["modoreCleanupReceipts"] == []
    assert out["auxiliaryCoverage"]["complete"] is False
    assert out["auxiliaryCoverage"]["receiptsStatus"] == "truncated"
    assert out["coverage"] == "truncated"


def test_evidence_auxiliary_blocking_read_obeys_total_wall_clock(
        tmp_path, monkeypatch):
    original = scree._read_cleanup_receipts_bounded

    def blocked(*args, **kwargs):
        time.sleep(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(scree, "_read_cleanup_receipts_bounded", blocked)
    started = time.monotonic()

    out = scree.build_evidence("", tmp_path, budget_seconds=0.08)

    assert time.monotonic() - started < 1.0
    assert out["auxiliaryCoverage"]["complete"] is False
    assert out["auxiliaryCoverage"]["receiptsStatus"] == "time"
    assert out["truncatedReason"] == "time"


def test_evidence_withholds_conclusions_when_it_could_not_read_everything(tmp_path):
    home = _evidence_home(tmp_path)
    blocked = home / ".claude" / "projects" / "-Users-example-repo" / "b.jsonl"
    _write(blocked, _jsonl({"cwd": "/w"}))
    blocked.chmod(0o000)
    try:
        out = scree.build_evidence("npm cache clean", home)
    finally:
        blocked.chmod(0o600)
    assert out["definitive"] is False


def test_evidence_withholds_absence_when_store_discovery_is_incomplete(
        tmp_path, monkeypatch):
    fixture = _desktop_session(tmp_path)
    root = tmp_path.joinpath(*scree.CLAUDE_DESKTOP_LOCAL_SESSIONS)
    root_info = root.stat()
    root_identity = (root_info.st_dev, root_info.st_ino)
    original = os.scandir

    def deny_desktop(path):
        if isinstance(path, int):
            info = os.fstat(path)
            if (info.st_dev, info.st_ino) == root_identity:
                raise PermissionError("TCC denied")
        return original(path)

    monkeypatch.setattr(os, "scandir", deny_desktop)

    out = scree.build_evidence("phrase-not-present", tmp_path)

    assert fixture["metadata"].exists()
    assert out["totalSessions"] == 0
    assert out["coverage"] == "truncated"
    assert out["truncatedReason"] == "discovery"
    assert out["definitive"] is False


def test_empty_evidence_query_is_never_definitive(tmp_path):
    out = scree.build_evidence("   ", tmp_path)

    assert out["scannedSessions"] == 0
    assert out["definitive"] is False


def test_evidence_cli_emits_json(tmp_path, capsys):
    assert scree.main(["evidence", "npm cache clean",
                       "--home", str(_evidence_home(tmp_path))]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["providerToolInvocations"]


# Original backup/restore: bytes, not the rendered conversation, are the unit
# of preservation. Keep fixtures here beside the existing preserve contract.
def _backup_fixture(tmp_path):
    home = tmp_path.resolve() / "home"
    relative = ".claude/projects/project/session-1.jsonl"
    contents = {
        relative: _jsonl({"type": "user", "message": {"content": "owner@example.com"}}).encode(),
        ".claude/projects/project/session-1/subagents/agent-x.jsonl": b'{"raw":true}\n',
        ".claude/projects/project/session-1/tool-results/tool-1.txt": b"complete\xff\x00output\n",
        ".claude/file-history/session-1/file@v1": b"original code\n",
        ".claude/image-cache/session-1/image.png": b"\x89PNG\r\n",
        ".claude/uploads/session-1/attachment.txt": b"attachment\n",
    }
    for name, body in contents.items():
        path = home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    _write(home / ".claude/projects/project/other.jsonl", "unrelated conversation")
    _write(home / ".claude/projects/project/memory/MEMORY.md", "shared project memory")
    _write(home / ".claude/.credentials.json", "must never be copied")
    return home, home / relative, contents


def test_backup_and_restore_preserve_full_session_bytes_and_private_permissions(tmp_path):
    home, source, contents = _backup_fixture(tmp_path)
    before = {name: (home / name).stat().st_mtime_ns for name in contents}
    archive = tmp_path / "backup.zip"
    receipt = scree.build_session_backup(source, home, archive, include_sensitive=True)
    assert receipt["status"] == "verified"
    assert receipt["fileCount"] == len(contents)
    assert receipt["masked"] is False and receipt["encrypted"] is False
    assert archive.stat().st_mode & 0o777 == 0o600
    with zipfile.ZipFile(archive) as bundle:
        assert set(bundle.namelist()) == {"manifest.json", *["payload/" + name for name in contents]}
        for name, expected in contents.items():
            assert bundle.read("payload/" + name) == expected
    restored = tmp_path / "restored"
    result = scree.restore_session_backup(archive, restored)
    assert result["status"] == "restored"
    assert result["restoredSource"] == str(restored / source.relative_to(home))
    assert restored.stat().st_mode & 0o777 == 0o700
    for name, expected in contents.items():
        assert (restored / name).read_bytes() == expected
        assert (restored / name).stat().st_mode & 0o777 == 0o600
        assert (home / name).read_bytes() == expected
        assert (home / name).stat().st_mtime_ns == before[name]


def test_large_deep_backup_verify_restore_stays_below_a_low_fd_limit(tmp_path):
    """Hundreds of files and directories must not consume one FD each."""
    home, source, contents = _backup_fixture(tmp_path)
    output_root = source.parent / source.stem / "tool-results"
    for number in range(320):
        leaf = (Path(f"result-{number:03d}.txt") if number < 200
                else Path(f"bucket-{number:03d}") / "result.txt")
        relative = (
            source.relative_to(home).with_suffix("")
            / "tool-results" / leaf
        ).as_posix()
        body = f"result {number}\n".encode()
        output = output_root / leaf
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(body)
        contents[relative] = body

    archive = tmp_path / "large-backup.zip"
    restored = tmp_path / "large-restored"
    original_limit = resource.getrlimit(resource.RLIMIT_NOFILE)
    low_limit = 96
    if (original_limit[1] != resource.RLIM_INFINITY
            and original_limit[1] < low_limit):
        pytest.skip("hard RLIMIT_NOFILE is below the regression limit")
    try:
        resource.setrlimit(
            resource.RLIMIT_NOFILE, (low_limit, original_limit[1]))
        receipt = scree.build_session_backup(
            source, home, archive, include_sensitive=True)
        verified = scree.verify_session_backup(archive)
        restored_receipt = scree.restore_session_backup(archive, restored)
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, original_limit)

    assert receipt["fileCount"] == len(contents)
    assert verified["fileCount"] == len(contents)
    assert restored_receipt["status"] == "restored"
    for name, expected in contents.items():
        assert (restored / name).read_bytes() == expected
    assert not list(tmp_path.glob(".modore-restore-ledger-*"))


def test_backup_category_ignores_colliding_claude_project_bucket_name(tmp_path):
    home = tmp_path / "home"
    source = home / ".claude" / "projects" / "subagents" / "session-1.jsonl"
    tool_result = source.parent / source.stem / "tool-results" / "tool.txt"
    _write(source, _jsonl({"type": "user", "message": {"content": "hello"}}))
    _write(tool_result, "done")

    receipt = scree.build_session_backup(
        source, home, tmp_path / "category.zip", include_sensitive=True)

    assert receipt["categories"] == ["tool-results", "transcript"]


def test_claude_desktop_backup_owns_the_pair_but_never_follows_selected_folders(tmp_path):
    home = tmp_path.resolve() / "home"
    fixture = _desktop_session(home)
    archive = tmp_path / "desktop-backup.zip"

    receipt = scree.build_session_backup(
        fixture["metadata"], home, archive, include_sensitive=True)
    assert receipt["provider"] == "Claude Desktop"
    assert receipt["scope"] == "claude-desktop-conversation-unit"
    assert receipt["categories"] == [
        "audit", "metadata", "outputs", "queue", "sidecar", "subagents",
        "transcript", "uploads",
    ]

    with zipfile.ZipFile(archive) as bundle:
        manifest = json.loads(bundle.read("manifest.json"))
        archived = {entry["path"] for entry in manifest["files"]}
        metadata_relative = fixture["metadata"].relative_to(home).as_posix()
        unit_relative = fixture["unit"].relative_to(home).as_posix()
        assert metadata_relative in archived
        assert all(path == metadata_relative or path.startswith(unit_relative + "/")
                   for path in archived)
        assert any(path.endswith("/audit.jsonl") for path in archived)
        assert any("/subagents/" in path for path in archived)
        assert any("/.claude/sessions/" in path for path in archived)
        debug_entry = next(entry for entry in manifest["files"]
                           if entry["path"].endswith("/.claude/debug/latest"))
        assert debug_entry["kind"] == "symlink"
        assert not any("must-not-be-followed" in path for path in archived)
        assert b"EXTERNAL_SELECTED_FOLDER" not in b"".join(
            bundle.read(name) for name in bundle.namelist())

    restored = tmp_path / "restored-desktop"
    result = scree.restore_session_backup(archive, restored)
    assert result["scope"] == "claude-desktop-conversation-unit"
    assert (restored / fixture["metadata"].relative_to(home)).is_file()
    assert (restored / fixture["primary"].relative_to(home)).read_bytes() \
        == fixture["primary"].read_bytes()
    restored_link = restored / fixture["debug_link"].relative_to(home)
    assert restored_link.is_symlink()
    assert os.readlink(restored_link) == os.readlink(fixture["debug_link"])
    assert not (restored / fixture["selected"].relative_to(home)).exists()


def test_claude_desktop_backup_receipt_does_not_claim_unit_secrets_were_filtered(
        tmp_path):
    home = tmp_path.resolve() / "home"
    fixture = _desktop_session(home)
    secret_copy = fixture["unit"] / "sandbox" / "copied-settings.json"
    _write(secret_copy, "TOKEN_INSIDE_OWNED_UNIT")

    receipt = scree.build_session_backup(
        fixture["metadata"], home, tmp_path / "desktop.zip",
        include_sensitive=True,
    )

    assert "settings-and-credentials" not in receipt["excluded"]
    assert receipt["excluded"] == [
        "other-conversation-units", "external-referenced-files",
    ]


def test_backup_receipt_exclusions_are_isolated_between_results(tmp_path):
    home, source, _ = _backup_fixture(tmp_path)
    archive = tmp_path / "session.zip"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)

    first = scree.verify_session_backup(archive)
    first["excluded"].append("caller-mutation")
    second = scree.verify_session_backup(archive)

    assert "caller-mutation" not in second["excluded"]
    assert "caller-mutation" not in scree.BACKUP_EXCLUSIONS


def test_claude_desktop_backup_requires_the_primary_transcript(tmp_path):
    home = tmp_path.resolve() / "home"
    fixture = _desktop_session(home)
    fixture["primary"].unlink()

    with pytest.raises(ValueError, match="unique primary transcript"):
        scree.build_session_backup(
            fixture["metadata"], home, tmp_path / "incomplete.zip",
            include_sensitive=True,
        )
    assert not (tmp_path / "incomplete.zip").exists()


def test_claude_desktop_verifier_rejects_an_archive_without_primary_transcript(tmp_path):
    home = tmp_path.resolve() / "home"
    fixture = _desktop_session(home)
    complete = tmp_path / "complete.zip"
    incomplete = tmp_path / "incomplete.zip"
    scree.build_session_backup(
        fixture["metadata"], home, complete, include_sensitive=True)
    primary_relative = fixture["primary"].relative_to(home).as_posix()

    with zipfile.ZipFile(complete) as source:
        manifest = json.loads(source.read("manifest.json"))
        manifest["files"] = [
            entry for entry in manifest["files"]
            if entry["path"] != primary_relative
        ]
        with zipfile.ZipFile(incomplete, "w", compression=zipfile.ZIP_DEFLATED) as target:
            for name in source.namelist():
                if name not in ("manifest.json", "payload/" + primary_relative):
                    target.writestr(name, source.read(name))
            target.writestr("manifest.json", json.dumps(manifest))

    with pytest.raises(ValueError, match="unique primary transcript"):
        scree.verify_session_backup(incomplete)


def test_backup_rejects_symlink_entries_outside_desktop_sidecars(tmp_path):
    home, source, _ = _backup_fixture(tmp_path)
    complete = tmp_path / "complete.zip"
    forged = tmp_path / "forged.zip"
    scree.build_session_backup(source, home, complete, include_sensitive=True)
    source_relative = source.relative_to(home).as_posix()
    link_value = b"../../../../outside"

    with zipfile.ZipFile(complete) as original:
        manifest = json.loads(original.read("manifest.json"))
        source_entry = next(entry for entry in manifest["files"]
                            if entry["path"] == source_relative)
        source_entry.update({
            "kind": "symlink",
            "size": len(link_value),
            "sha256": hashlib.sha256(link_value).hexdigest(),
        })
        with zipfile.ZipFile(forged, "w", compression=zipfile.ZIP_DEFLATED) as target:
            for name in original.namelist():
                if name == "manifest.json":
                    target.writestr(name, json.dumps(manifest))
                elif name == "payload/" + source_relative:
                    target.writestr(name, link_value)
                else:
                    target.writestr(name, original.read(name))

    with pytest.raises(ValueError, match="limited to Claude Desktop sidecars"):
        scree.verify_session_backup(forged)
    restored = tmp_path / "forged-restore"
    with pytest.raises(ValueError, match="limited to Claude Desktop sidecars"):
        scree.restore_session_backup(forged, restored)
    assert not restored.exists()


@pytest.mark.parametrize("ancestor_first", [True, False])
def test_desktop_verifier_rejects_payload_ancestor_conflicts(
        tmp_path, ancestor_first):
    home = tmp_path.resolve() / "home"
    fixture = _desktop_session(home)
    complete = tmp_path / "desktop-complete.zip"
    forged = tmp_path / "desktop-conflict.zip"
    scree.build_session_backup(
        fixture["metadata"], home, complete, include_sensitive=True)

    with zipfile.ZipFile(complete) as original:
        files = {info.filename: original.read(info)
                 for info in original.infolist()}
    manifest = json.loads(files.pop("manifest.json"))
    source_relative = manifest["sourceRelative"]
    unit_relative = fixture["unit"].relative_to(home).as_posix()
    ancestor_path = unit_relative + "/conflict"
    child_path = ancestor_path + "/child.txt"
    ancestor_body = b"elsewhere"
    child_body = b"must-not-restore"

    def manifest_entry(path, body, kind):
        return {
            "path": path,
            "size": len(body),
            "sha256": hashlib.sha256(body).hexdigest(),
            "kind": kind,
            "category": scree._backup_category(
                scree.CLAUDE_DESKTOP_TOOL, source_relative, path),
        }

    conflict_entries = [
        manifest_entry(ancestor_path, ancestor_body, "symlink"),
        manifest_entry(child_path, child_body, "file"),
    ]
    if not ancestor_first:
        conflict_entries.reverse()
    manifest["files"].extend(conflict_entries)
    files["payload/" + ancestor_path] = ancestor_body
    files["payload/" + child_path] = child_body
    files["manifest.json"] = json.dumps(manifest).encode()
    with zipfile.ZipFile(forged, "w", compression=zipfile.ZIP_DEFLATED) as target:
        for name, body in files.items():
            target.writestr(name, body)

    with pytest.raises(ValueError, match="ancestor conflict"):
        scree.verify_session_backup(forged)
    restored = tmp_path / "conflict-restore"
    with pytest.raises(ValueError, match="ancestor conflict"):
        scree.restore_session_backup(forged, restored)
    assert not restored.exists()


@pytest.mark.parametrize("invalid_target,error", [
    (b"", "symlink target is invalid"),
    (b"contains\x00nul", "symlink target is invalid"),
    (b"a" * 1024, "invalid backup file metadata"),
])
def test_desktop_verifier_rejects_unrestorable_symlink_targets(
        tmp_path, invalid_target, error):
    home = tmp_path.resolve() / "home"
    fixture = _desktop_session(home)
    complete = tmp_path / "desktop-complete.zip"
    forged = tmp_path / "desktop-invalid-link.zip"
    scree.build_session_backup(
        fixture["metadata"], home, complete, include_sensitive=True)

    with zipfile.ZipFile(complete) as original:
        files = {info.filename: original.read(info)
                 for info in original.infolist()}
    manifest = json.loads(files["manifest.json"])
    link_relative = fixture["debug_link"].relative_to(home).as_posix()
    link_entry = next(entry for entry in manifest["files"]
                      if entry["path"] == link_relative)
    link_entry["size"] = len(invalid_target)
    link_entry["sha256"] = hashlib.sha256(invalid_target).hexdigest()
    files["payload/" + link_relative] = invalid_target
    files["manifest.json"] = json.dumps(manifest).encode()
    with zipfile.ZipFile(forged, "w", compression=zipfile.ZIP_DEFLATED) as target:
        for name, body in files.items():
            target.writestr(name, body)

    with pytest.raises(ValueError, match=error):
        scree.verify_session_backup(forged)
    restored = tmp_path / "invalid-link-restore"
    with pytest.raises(ValueError, match=error):
        scree.restore_session_backup(forged, restored)
    assert not restored.exists()


def test_backup_paths_reject_unrestorable_component_lengths():
    assert scree._backup_relative("payload/" + ("é" * 255))
    assert scree._backup_relative("payload/" + ("😀" * 127))
    with pytest.raises(ValueError, match="component is too long"):
        scree._backup_relative("payload/" + ("a" * 256))
    with pytest.raises(ValueError, match="component is too long"):
        scree._backup_relative("payload/" + ("😀" * 128))


@pytest.mark.skipif(
    sys.platform != "darwin",
    reason="APFS/HFS+ name limits are UTF-16 units; Linux NAME_MAX is UTF-8 bytes",
)
def test_desktop_backup_accepts_a_unicode_name_over_255_utf8_bytes(tmp_path):
    home = tmp_path.resolve() / "home"
    fixture = _desktop_session(home)
    unicode_sidecar = fixture["unit"] / "outputs" / ("é" * 128)
    _write(unicode_sidecar, "preserved")

    archive = tmp_path / "desktop-unicode.zip"
    receipt = scree.build_session_backup(
        fixture["metadata"], home, archive, include_sensitive=True)

    assert receipt["status"] == "verified"
    with zipfile.ZipFile(archive) as bundle:
        names = bundle.namelist()
    assert any(name.endswith("/" + unicode_sidecar.name) for name in names)


def test_backup_verifier_recomputes_receipt_categories(tmp_path):
    home, source, _ = _backup_fixture(tmp_path)
    complete = tmp_path / "complete.zip"
    forged = tmp_path / "forged-category.zip"
    scree.build_session_backup(
        source, home, complete, include_sensitive=True)

    with zipfile.ZipFile(complete) as original:
        manifest = json.loads(original.read("manifest.json"))
        manifest["files"][0]["category"] = "settings-and-credentials"
        with zipfile.ZipFile(forged, "w", compression=zipfile.ZIP_DEFLATED) as target:
            for name in original.namelist():
                target.writestr(
                    name,
                    json.dumps(manifest) if name == "manifest.json"
                    else original.read(name),
                )

    with pytest.raises(ValueError, match="metadata"):
        scree.verify_session_backup(forged)


def test_backup_archive_special_file_is_rejected_without_blocking(tmp_path):
    fifo = tmp_path / "archive.fifo"
    os.mkfifo(fifo)

    with pytest.raises(ValueError, match="regular file"):
        scree.verify_session_backup(fifo)
    destination = tmp_path / "fifo-restore"
    with pytest.raises(ValueError, match="regular file"):
        scree.restore_session_backup(fifo, destination)
    assert not destination.exists()


def test_verify_rejects_archive_inode_mutation_after_payload_validation(
        tmp_path, monkeypatch):
    home, source, _ = _backup_fixture(tmp_path)
    archive = tmp_path / "complete.zip"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)
    original = scree._backup_verify_open
    mutated = False

    def mutate_after_validation(bundle):
        nonlocal mutated
        manifest = original(bundle)
        if not mutated:
            mutated = True
            with archive.open("r+b") as handle:
                handle.truncate(0)
                handle.flush()
                os.fsync(handle.fileno())
        return manifest

    monkeypatch.setattr(scree, "_backup_verify_open", mutate_after_validation)
    with pytest.raises(ValueError, match="changed during verification"):
        scree.verify_session_backup(archive)

    assert mutated is True


def test_backup_requires_explicit_raw_consent(tmp_path):
    home, source, _ = _backup_fixture(tmp_path)
    with pytest.raises(ValueError, match="include-sensitive"):
        scree.build_session_backup(source, home, tmp_path / "backup.zip")
    assert not (tmp_path / "backup.zip").exists()


@pytest.mark.parametrize("store", ["sessions/2026/08/28", "archived_sessions"])
def test_codex_backup_is_explicitly_transcript_only(tmp_path, store):
    home = tmp_path.resolve() / "home"
    source = home / ".codex" / store / "rollout-1.jsonl"
    _write(source, _jsonl({"type": "response_item", "payload": {"content": "raw"}}))
    result = scree.build_session_backup(source, home, tmp_path / "backup.zip", include_sensitive=True)
    assert result["provider"] == "Codex"
    assert result["categories"] == ["transcript"]


def test_backup_never_overwrites_archive_or_restoration_directory(tmp_path):
    home, source, _ = _backup_fixture(tmp_path)
    archive = tmp_path / "backup.zip"
    scree.build_session_backup(source, home, archive, include_sensitive=True)
    original = archive.read_bytes()
    with pytest.raises(ValueError, match="already exists"):
        scree.build_session_backup(source, home, archive, include_sensitive=True)
    assert archive.read_bytes() == original
    restored = tmp_path / "restored"
    _write(restored / "keep.txt", "keep")
    with pytest.raises(ValueError, match="NEW directory"):
        scree.restore_session_backup(archive, restored)
    assert list(restored.iterdir()) == [restored / "keep.txt"]
    assert (restored / "keep.txt").read_text() == "keep"


def test_restore_rejects_live_provider_store_roots_and_children(
        tmp_path, monkeypatch):
    home, source, _ = _backup_fixture(tmp_path)
    archive = tmp_path / "backup.zip"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)
    roots = (
        home / ".claude",
        home / ".codex",
        scree._claude_desktop_root(home),
    )
    for root in roots:
        root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(scree, "_restore_live_store_roots", lambda: roots)

    for root in roots:
        for destination in (root, root / "restored-copy"):
            with pytest.raises(ValueError, match="outside live AI session stores"):
                scree.restore_session_backup(archive, destination)
            if destination != root:
                assert not destination.exists()

    casing_variants = (
        home / ".CLAUDE" / "restored-copy",
        home / ".CODEX" / "restored-copy",
        home / "library" / "application support" / "CLAUDE"
        / "LOCAL-AGENT-MODE-SESSIONS" / "restored-copy",
    )
    for destination in casing_variants:
        with pytest.raises(ValueError, match="outside live AI session stores"):
            scree._reject_live_restore_destination(destination)


def test_restore_rejects_existing_leaf_symlink_to_live_store_before_zip_open(
        tmp_path, monkeypatch):
    home, source, _ = _backup_fixture(tmp_path)
    archive = tmp_path / "backup.zip"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)
    roots = (
        home / ".claude",
        home / ".codex",
        scree._claude_desktop_root(home),
    )
    monkeypatch.setattr(scree, "_restore_live_store_roots", lambda: roots)
    destination = tmp_path / "existing-live-alias"
    destination.symlink_to(home / ".claude", target_is_directory=True)

    def reject_archive_open(_archive):
        raise AssertionError("live destination must be rejected before ZIP verification")

    monkeypatch.setattr(scree, "_open_backup_bundle", reject_archive_open)

    with pytest.raises(ValueError, match="outside live AI session stores"):
        scree.restore_session_backup(archive, destination)
    assert destination.is_symlink()


@pytest.mark.parametrize("symlink_kind", ["source", "file", "directory"])
def test_backup_refuses_symlinks_in_source_and_sidecars(tmp_path, symlink_kind):
    home, source, _ = _backup_fixture(tmp_path)
    if symlink_kind == "source":
        source = source.with_name("linked.jsonl")
        source.symlink_to(home / ".claude/.credentials.json")
    else:
        target = home / ".claude/projects/project/session-1/tool-results/link"
        target.symlink_to(home / ".claude" if symlink_kind == "directory"
                          else home / ".claude/.credentials.json")
    with pytest.raises(ValueError, match="symlink"):
        scree.build_session_backup(source, home, tmp_path / "backup.zip", include_sensitive=True)
    assert not (tmp_path / "backup.zip").exists()


def test_backup_rejects_live_store_destination_and_unsupported_source(tmp_path):
    home, source, _ = _backup_fixture(tmp_path)
    with pytest.raises(ValueError, match="outside the live"):
        scree.build_session_backup(source, home, source.parent / "backup.zip", include_sensitive=True)
    with pytest.raises(ValueError, match="supported"):
        scree.build_session_backup(home / ".claude/.credentials.json", home,
                                   tmp_path / "backup.zip", include_sensitive=True)


def test_backup_allows_separate_codex_outputs_but_not_codex_transcript_storage(tmp_path):
    home, source, _ = _backup_fixture(tmp_path)
    outputs = home / ".codex/outputs"
    outputs.mkdir(parents=True)
    receipt = scree.build_session_backup(source, home, outputs / "backup.zip", include_sensitive=True)
    assert receipt["status"] == "verified"
    sessions = home / ".codex/sessions"
    sessions.mkdir()
    with pytest.raises(ValueError, match="outside the live"):
        scree.build_session_backup(source, home, sessions / "backup.zip", include_sensitive=True)


def test_backup_detects_source_changes_during_copy(tmp_path, monkeypatch):
    home, source, _ = _backup_fixture(tmp_path)
    original = scree._backup_read_file
    source_relative = source.relative_to(home).as_posix()
    def append_during_copy(home_fd, inventory, entry, target=None, *,
                           limit=scree.BACKUP_MAX_BYTES):
        result = original(
            home_fd, inventory, entry, target, limit=limit)
        if entry.relative == source_relative and target is not None:
            with source.open("ab") as output:
                output.write(b'{"new":"turn"}\n')
        return result
    monkeypatch.setattr(scree, "_backup_read_file", append_during_copy)
    with pytest.raises(ValueError, match="changed during backup"):
        scree.build_session_backup(source, home, tmp_path / "backup.zip", include_sensitive=True)
    assert not (tmp_path / "backup.zip").exists()
    assert not list(tmp_path.glob(".modore-backup-*"))


def test_backup_fails_closed_when_source_parent_is_swapped_for_symlink(
        tmp_path, monkeypatch):
    home, source, _ = _backup_fixture(tmp_path)
    project = source.parent
    held = project.with_name("project-held")
    outside = home / "outside"
    outside.mkdir()
    (outside / source.name).write_bytes(b"OUTSIDE_SECRET_BYTES")
    source_relative = source.relative_to(home).as_posix()
    original = scree._backup_read_file
    swapped = False

    def swap_before_read(home_fd, inventory, entry, target=None, *,
                         limit=scree.BACKUP_MAX_BYTES):
        nonlocal swapped
        if (not swapped and target is not None
                and entry.relative == source_relative):
            swapped = True
            project.rename(held)
            project.symlink_to(outside, target_is_directory=True)
            try:
                # A path-based reader would copy the outside bytes here, then
                # pass its later inventory recheck after this ABA restoration.
                return original(
                    home_fd, inventory, entry, target, limit=limit)
            finally:
                project.unlink()
                held.rename(project)
        return original(home_fd, inventory, entry, target, limit=limit)

    monkeypatch.setattr(scree, "_backup_read_file", swap_before_read)
    archive = tmp_path / "escaped.zip"
    try:
        with pytest.raises(ValueError, match="symlink|changed"):
            scree.build_session_backup(
                source, home, archive, include_sensitive=True)
    finally:
        if project.is_symlink():
            project.unlink()
        if held.exists():
            held.rename(project)

    assert swapped is True
    assert not archive.exists()
    assert not list(tmp_path.glob(".modore-backup-*"))


def test_backup_fails_closed_when_destination_parent_is_replaced(
        tmp_path, monkeypatch):
    home, source, _ = _backup_fixture(tmp_path)
    parent = tmp_path / "exports"
    parent.mkdir()
    held = tmp_path / "exports-held"
    replacement = tmp_path / "exports-replacement"
    replacement.mkdir()
    destination = parent / "session.zip"
    original = scree._backup_verify_descriptor
    swapped = False

    def replace_parent(descriptor):
        nonlocal swapped
        result = original(descriptor)
        if not swapped:
            swapped = True
            parent.rename(held)
            replacement.rename(parent)
        return result

    monkeypatch.setattr(
        scree, "_backup_verify_descriptor", replace_parent)
    with pytest.raises(ValueError, match="destination directory changed"):
        scree.build_session_backup(
            source, home, destination, include_sensitive=True)

    assert swapped is True
    assert not destination.exists()
    assert list(parent.iterdir()) == []
    assert list(held.iterdir()) == []


def test_backup_does_not_publish_if_zip_changes_after_first_verify(
        tmp_path, monkeypatch):
    home, source, _ = _backup_fixture(tmp_path)
    archive = tmp_path / "mutated-after-verify.zip"
    original = scree._backup_verify_descriptor
    mutated = False

    def mutate_verified_inode(descriptor):
        nonlocal mutated
        manifest = original(descriptor)
        if not mutated:
            mutated = True
            os.ftruncate(descriptor, 0)
            os.fsync(descriptor)
        return manifest

    monkeypatch.setattr(
        scree, "_backup_verify_descriptor", mutate_verified_inode)
    with pytest.raises(ValueError, match="changed during verification"):
        scree.build_session_backup(
            source, home, archive, include_sensitive=True)

    assert mutated is True
    assert not archive.exists()
    assert not list(tmp_path.glob(".modore-backup-*"))


def test_backup_rejects_regular_hardlink_into_sensitive_store_data(tmp_path):
    home, source, _ = _backup_fixture(tmp_path)
    credentials = home / ".claude/.credentials.json"
    planted = source.parent / source.stem / "tool-results/planted"
    os.link(credentials, planted)

    archive = tmp_path / "hardlink.zip"
    with pytest.raises(ValueError, match="hard-linked"):
        scree.build_session_backup(
            source, home, archive, include_sensitive=True)

    assert credentials.read_text() == "must never be copied"
    assert not archive.exists()


def test_backup_rejects_a_sidecar_mount_boundary(tmp_path, monkeypatch):
    home, source, _ = _backup_fixture(tmp_path)
    sidecar_root = home / ".claude/file-history/session-1"
    sidecar_identity = (
        sidecar_root.stat().st_dev, sidecar_root.stat().st_ino)
    original = os.fstat

    def report_other_device(descriptor):
        info = original(descriptor)
        if (info.st_dev, info.st_ino) == sidecar_identity:
            values = list(info)
            values[2] += 1  # stat_result sequence field 2 is st_dev.
            return os.stat_result(values)
        return info

    monkeypatch.setattr(os, "fstat", report_other_device)
    archive = tmp_path / "mounted-sidecar.zip"
    with pytest.raises(ValueError, match="filesystem boundary"):
        scree.build_session_backup(
            source, home, archive, include_sensitive=True)
    assert not archive.exists()


def test_backup_rejects_an_intermediate_directory_device_change(
        tmp_path, monkeypatch):
    home, source, _ = _backup_fixture(tmp_path)
    intermediate = source.parent / source.stem / "tool-results"
    intermediate_identity = (
        intermediate.stat().st_dev, intermediate.stat().st_ino)
    original = os.fstat

    def report_other_device(descriptor):
        info = original(descriptor)
        if (info.st_dev, info.st_ino) == intermediate_identity:
            values = list(info)
            values[2] += 1
            return os.stat_result(values)
        return info

    monkeypatch.setattr(os, "fstat", report_other_device)
    with pytest.raises(ValueError, match="filesystem boundary"):
        scree.build_session_backup(
            source, home, tmp_path / "intermediate-mount.zip",
            include_sensitive=True)


def test_backup_sigterm_removes_its_partial_archive(tmp_path, monkeypatch):
    home, source, _ = _backup_fixture(tmp_path)
    destination = tmp_path / "interrupted.zip"
    previous_handler = scree.signal.getsignal(scree.signal.SIGTERM)

    def terminate_during_copy(_home_fd, _inventory, _entry, target=None, *,
                              limit=scree.BACKUP_MAX_BYTES):
        assert target is not None
        target.write(b"partial")
        scree.signal.raise_signal(scree.signal.SIGTERM)
        raise AssertionError("SIGTERM handler must exit the operation")

    monkeypatch.setattr(scree, "_backup_read_file", terminate_during_copy)
    with pytest.raises(SystemExit):
        scree.build_session_backup(
            source, home, destination, include_sensitive=True)

    assert not destination.exists()
    assert not list(tmp_path.glob(".modore-backup-*"))
    assert scree.signal.getsignal(scree.signal.SIGTERM) == previous_handler


def test_restore_sigterm_removes_its_partial_tree(tmp_path, monkeypatch):
    home, source, _ = _backup_fixture(tmp_path)
    archive = tmp_path / "complete.zip"
    destination = tmp_path / "interrupted-restore"
    scree.build_session_backup(source, home, archive, include_sensitive=True)
    previous_handler = scree.signal.getsignal(scree.signal.SIGTERM)
    original = scree._backup_stream

    def terminate_during_restore(source_handle, target=None, *, limit=scree.BACKUP_MAX_BYTES):
        if target is not None:
            target.write(b"partial")
            scree.signal.raise_signal(scree.signal.SIGTERM)
            raise AssertionError("SIGTERM handler must exit the operation")
        return original(source_handle, target, limit=limit)

    monkeypatch.setattr(scree, "_backup_stream", terminate_during_restore)
    with pytest.raises(SystemExit):
        scree.restore_session_backup(archive, destination)

    assert not destination.exists()
    assert scree.signal.getsignal(scree.signal.SIGTERM) == previous_handler


def test_restore_sigterm_cleans_a_small_interruptible_guard_release(
        tmp_path, monkeypatch):
    home, source, _ = _backup_fixture(tmp_path)
    archive = tmp_path / "complete.zip"
    destination = tmp_path / "interrupted-release"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)
    original_unlink = os.unlink
    entered = threading.Event()
    delayed = False

    def delay_one_guard_unlink(path, *args, **kwargs):
        nonlocal delayed
        if (not delayed and isinstance(path, str)
                and len(path) == 8
                and all(character in "0123456789abcdef" for character in path)
                and kwargs.get("dir_fd") is not None):
            delayed = True
            entered.set()
            time.sleep(5)
        return original_unlink(path, *args, **kwargs)

    def terminate_when_release_starts():
        assert entered.wait(2)
        os.kill(os.getpid(), signal.SIGTERM)

    monkeypatch.setattr(scree.os, "unlink", delay_one_guard_unlink)
    sender = threading.Thread(target=terminate_when_release_starts)
    sender.start()
    started = time.monotonic()
    try:
        with pytest.raises(SystemExit):
            scree.restore_session_backup(archive, destination)
    finally:
        sender.join(timeout=2)

    assert time.monotonic() - started < 1.0
    assert delayed is True
    assert not destination.exists()
    assert not list(tmp_path.glob(".modore-restore-ledger-*"))


def _kill_restore_at_phase(
        archive: Path, destination: Path, marker: Path, phase: str) -> None:
    child_code = r'''
import pathlib
import sys
import time
sys.path.insert(0, sys.argv[1])
import scree

marker = pathlib.Path(sys.argv[4])
phase = sys.argv[5]

def stop():
    marker.write_text("ready", encoding="utf-8")
    time.sleep(60)

if phase == "before-journal":
    def wrapped(self):
        stop()
    scree._RestoreLedger._start_journal = wrapped
elif phase == "first-payload":
    original = scree._backup_stream
    def wrapped(source, target=None, *, limit=scree.BACKUP_MAX_BYTES):
        result = original(source, target, limit=limit)
        if target is not None and not marker.exists():
            stop()
        return result
    scree._backup_stream = wrapped
elif phase == "after-release":
    def wrapped(self):
        stop()
    scree._RestoreLedger._remove_guard_directory = wrapped
elif phase == "after-publish":
    def wrapped(self):
        stop()
    scree._RestoreLedger.release_guards = wrapped
elif phase == "after-symlink":
    original = scree._restore_symlink
    def wrapped(*args, **kwargs):
        result = original(*args, **kwargs)
        if not marker.exists():
            stop()
        return result
    scree._restore_symlink = wrapped
elif phase == "after-symlink-syscall":
    original = scree.os.symlink
    def wrapped(*args, **kwargs):
        result = original(*args, **kwargs)
        marker.write_text("ready", encoding="utf-8")
        os._exit(91)
    import os
    scree.os.symlink = wrapped
elif phase == "after-first-guard-unlink":
    original = scree.os.unlink
    def wrapped(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        if (isinstance(path, str) and len(path) == 8
                and all(character in "0123456789abcdef" for character in path)):
            marker.write_text("ready", encoding="utf-8")
            os._exit(92)
        return result
    import os
    scree.os.unlink = wrapped
elif phase == "after-first-release-record":
    original = scree._RestoreLedger._journal_record
    def wrapped(self, payload, **kwargs):
        result = original(self, payload, **kwargs)
        if payload.get("type") == "release" and not marker.exists():
            marker.write_text("ready", encoding="utf-8")
            os._exit(93)
        return result
    import os
    scree._RestoreLedger._journal_record = wrapped
elif phase == "after-first-private-mkdir":
    original = scree._RestoreLedger.open_directory
    def wrapped(self, relative, *, create):
        result = original(self, relative, create=create)
        if create and relative and not marker.exists():
            marker.write_text("ready", encoding="utf-8")
            os._exit(94)
        return result
    import os
    scree._RestoreLedger.open_directory = wrapped
else:
    raise AssertionError(phase)

scree.restore_session_backup(pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[3]))
'''
    process = subprocess.Popen([
        sys.executable, "-c", child_code, str(Path(scree.__file__).parent),
        str(archive), str(destination), str(marker), phase,
    ])
    try:
        deadline = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < deadline:
            if process.poll() is not None:
                break
            time.sleep(0.01)
        assert marker.exists(), f"restore exited before phase {phase}"
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def test_next_restore_recovers_journaled_partial_tree_after_term_then_kill(
        tmp_path):
    home, source, contents = _backup_fixture(tmp_path)
    archive = tmp_path / "backup.zip"
    destination = tmp_path / "restore"
    marker = tmp_path / "cleanup-entered"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)
    child_code = r'''
import pathlib
import sys
import time
sys.path.insert(0, sys.argv[1])
import scree

marker = pathlib.Path(sys.argv[4])
original_stream = scree._backup_stream

def mark_after_first_copy(source, target=None, *, limit=scree.BACKUP_MAX_BYTES):
    result = original_stream(source, target, limit=limit)
    if target is not None and not marker.exists():
        marker.write_text("ready", encoding="utf-8")
        time.sleep(60)
    return result

def stuck_cleanup(self):
    marker.write_text("cleanup", encoding="utf-8")
    time.sleep(60)

scree._backup_stream = mark_after_first_copy
scree._RestoreLedger.cleanup = stuck_cleanup
scree.restore_session_backup(pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[3]))
'''
    process = subprocess.Popen([
        sys.executable, "-c", child_code, str(Path(scree.__file__).parent),
        str(archive), str(destination), str(marker),
    ])
    deadline = time.monotonic() + 5
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert marker.exists()
    process.terminate()
    deadline = time.monotonic() + 2
    while (marker.read_text(encoding="utf-8") != "cleanup"
           and time.monotonic() < deadline):
        time.sleep(0.01)
    assert marker.read_text(encoding="utf-8") == "cleanup"
    process.kill()
    process.wait(timeout=5)

    assert not destination.exists()
    assert list(tmp_path.glob(".modore-restore-ledger-*"))

    receipt = scree.restore_session_backup(archive, destination)

    assert receipt["status"] == "restored"
    for name, expected in contents.items():
        assert (destination / name).read_bytes() == expected
    assert not list(tmp_path.glob(".modore-restore-ledger-*"))


def test_next_restore_recovers_empty_root_after_torn_plan_write(tmp_path):
    home, source, contents = _backup_fixture(tmp_path)
    archive = tmp_path / "backup.zip"
    destination = tmp_path / "restore"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)
    child_code = r'''
import os
import pathlib
import sys
sys.path.insert(0, sys.argv[1])
import scree

destination = pathlib.Path(sys.argv[2])
parent = destination.parent.resolve(strict=True)
parent_fd = scree._open_directory_nofollow(parent)
ledger = scree._RestoreLedger(parent, parent_fd, destination.name)
os.close(parent_fd)
ledger.create_root()
os.write(ledger.journal_descriptor, b'{"type":"plan"')
os._exit(0)
'''
    process = subprocess.run([
        sys.executable, "-c", child_code, str(Path(scree.__file__).parent),
        str(destination),
    ], check=False)

    assert process.returncode == 0
    assert not destination.exists()
    assert list(tmp_path.glob(".modore-restore-ledger-*"))

    receipt = scree.restore_session_backup(archive, destination)

    assert receipt["status"] == "restored"
    for name, expected in contents.items():
        assert (destination / name).read_bytes() == expected
    assert not list(tmp_path.glob(".modore-restore-ledger-*"))


@pytest.mark.parametrize(
    "phase", ["after-first-private-mkdir", "after-first-release-record"])
def test_next_restore_recovers_committed_private_prefix_crashes(
        tmp_path, phase):
    home, source, contents = _backup_fixture(tmp_path)
    archive = tmp_path / "backup.zip"
    destination = tmp_path / "restore"
    marker = tmp_path / f"{phase}-marker"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)

    _kill_restore_at_phase(archive, destination, marker, phase)

    assert not destination.exists()
    assert list(tmp_path.glob(".modore-restore-ledger-*"))
    receipt = scree.restore_session_backup(archive, destination)
    assert receipt["status"] == "restored"
    for name, expected in contents.items():
        assert (destination / name).read_bytes() == expected
    assert not list(tmp_path.glob(".modore-restore-ledger-*"))


def test_restore_journal_open_emfile_reclaims_empty_private_ledger(
        tmp_path, monkeypatch):
    home, source, _ = _backup_fixture(tmp_path)
    archive = tmp_path / "backup.zip"
    destination = tmp_path / "restore"
    scree.build_session_backup(source, home, archive, include_sensitive=True)
    original_open = scree.os.open

    def fail_journal(path, *args, **kwargs):
        if path == scree.RESTORE_JOURNAL_NAME:
            raise OSError(errno.EMFILE, "too many open files")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(scree.os, "open", fail_journal)

    with pytest.raises(OSError, match="too many open files"):
        scree.restore_session_backup(archive, destination)

    assert not destination.exists()
    assert not list(tmp_path.glob(".modore-restore-ledger-*"))


def test_restore_recovery_uses_journal_lock_not_pid_liveness(
        tmp_path, monkeypatch):
    parent_fd = scree._open_directory_nofollow(tmp_path)
    ledger = scree._RestoreLedger(tmp_path, parent_fd, "restore")
    os.close(parent_fd)
    ledger.create_root()
    ledger_name = ledger.guard_name
    assert ledger_name is not None

    # An open exclusive flock means the operation is active even if its PID
    # spelling looks stale.
    probe_fd = scree._open_directory_nofollow(tmp_path)
    try:
        assert scree._recover_stale_restore_ledgers(tmp_path, probe_fd) == 0
    finally:
        os.close(probe_fd)
    assert (tmp_path / ledger_name).exists()

    # Once the owner closes the journal, PID reuse must not suppress recovery.
    ledger.close()
    monkeypatch.setattr(scree, "_restore_pid_is_alive", lambda _pid: True)
    probe_fd = scree._open_directory_nofollow(tmp_path)
    try:
        assert scree._recover_stale_restore_ledgers(tmp_path, probe_fd) == 1
    finally:
        os.close(probe_fd)
    assert not (tmp_path / ledger_name).exists()


def test_stale_recovery_rejects_matching_guardless_different_inode_replacement(
        tmp_path):
    home, source, contents = _backup_fixture(tmp_path)
    archive = tmp_path / "backup.zip"
    destination = tmp_path / "restore"
    marker = tmp_path / "release-finished"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)
    _kill_restore_at_phase(archive, destination, marker, "after-release")
    relative, expected = next(iter(contents.items()))
    victim = destination / relative
    original = tmp_path / "moved-operation-file"
    victim.rename(original)
    victim.write_bytes(expected)

    with pytest.raises(ValueError, match="NEW directory"):
        scree.restore_session_backup(archive, destination)

    assert victim.read_bytes() == expected
    assert victim.stat().st_ino != original.stat().st_ino
    assert original.read_bytes() == expected
    assert list(tmp_path.glob(".modore-restore-ledger-*"))


def test_stale_published_guardless_restore_preserves_same_inode_chmod(
        tmp_path):
    home, source, contents = _backup_fixture(tmp_path)
    archive = tmp_path / "backup.zip"
    destination = tmp_path / "restore"
    marker = tmp_path / "release-finished"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)
    _kill_restore_at_phase(archive, destination, marker, "after-release")
    relative = next(iter(contents))
    victim = destination / relative
    inode = victim.stat().st_ino
    victim.chmod(0o640)

    with pytest.raises(ValueError, match="NEW directory"):
        scree.restore_session_backup(archive, destination)

    assert victim.stat().st_ino == inode
    assert stat.S_IMODE(victim.stat().st_mode) == 0o640
    assert victim.read_bytes() == contents[relative]
    assert list(tmp_path.glob(".modore-restore-ledger-*"))


def test_stale_recovery_preserves_symlink_replacement_and_blocks_same_target(
        tmp_path):
    home = tmp_path / "home"
    fixture = _desktop_session(home)
    source = fixture["metadata"]
    link = fixture["debug_link"]
    target = os.readlink(link)
    archive = tmp_path / "backup.zip"
    destination = tmp_path / "restore"
    marker = tmp_path / "symlink-created"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)
    _kill_restore_at_phase(archive, destination, marker, "after-symlink")
    stale = next(tmp_path.glob(".modore-restore-ledger-*"))
    victim = stale / ".restore-root" / link.relative_to(home)
    original = tmp_path / "moved-operation-link"
    victim.rename(original)
    victim.symlink_to(target)

    with pytest.raises(ValueError, match="manual recovery is required"):
        scree.restore_session_backup(archive, destination)

    assert not destination.exists()
    assert os.readlink(victim) == target
    assert victim.lstat().st_ino != original.lstat().st_ino
    assert os.readlink(original) == target
    assert list(tmp_path.glob(".modore-restore-ledger-*"))


def test_stale_recovery_preserves_directory_replacement_and_blocks_same_target(
        tmp_path):
    home, source, _ = _backup_fixture(tmp_path)
    archive = tmp_path / "backup.zip"
    destination = tmp_path / "restore"
    marker = tmp_path / "first-payload-finished"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)
    _kill_restore_at_phase(archive, destination, marker, "first-payload")
    stale = next(tmp_path.glob(".modore-restore-ledger-*"))
    private_root = stale / ".restore-root"
    empty_directories = sorted(
        path for path in private_root.rglob("*")
        if path.is_dir() and not any(path.iterdir()))
    assert empty_directories
    victim = empty_directories[-1]
    original = tmp_path / "moved-operation-directory"
    victim.rename(original)
    victim.mkdir(mode=0o700)

    with pytest.raises(ValueError, match="manual recovery is required"):
        scree.restore_session_backup(archive, destination)

    assert not destination.exists()
    assert victim.is_dir() and not list(victim.iterdir())
    assert victim.stat().st_ino != original.stat().st_ino
    assert original.is_dir()
    assert list(tmp_path.glob(".modore-restore-ledger-*"))


@pytest.mark.parametrize(
    "phase,published",
    [
        ("first-payload", False),
    ],
)
def test_untouched_crashed_restore_is_recovered_and_retried(
        tmp_path, phase, published):
    home, source, contents = _backup_fixture(tmp_path)
    archive = tmp_path / "backup.zip"
    destination = tmp_path / "restore"
    marker = tmp_path / f"{phase}-marker"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)
    _kill_restore_at_phase(archive, destination, marker, phase)

    assert destination.exists() is published
    assert list(tmp_path.glob(".modore-restore-ledger-*"))

    receipt = scree.restore_session_backup(archive, destination)

    assert receipt["status"] == "restored"
    for name, expected in contents.items():
        assert (destination / name).read_bytes() == expected
    assert not list(tmp_path.glob(".modore-restore-ledger-*"))


@pytest.mark.parametrize("phase", [
    "after-release", "after-first-guard-unlink",
])
def test_published_guardless_crash_is_left_for_manual_recovery(
        tmp_path, phase):
    home, source, contents = _backup_fixture(tmp_path)
    archive = tmp_path / "backup.zip"
    destination = tmp_path / "restore"
    marker = tmp_path / f"{phase}-marker"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)
    _kill_restore_at_phase(archive, destination, marker, phase)

    with pytest.raises(ValueError, match="NEW directory"):
        scree.restore_session_backup(archive, destination)

    for name, expected in contents.items():
        assert (destination / name).read_bytes() == expected
    assert list(tmp_path.glob(".modore-restore-ledger-*"))


def test_full_payload_guard_count_allows_journal_and_private_root(
        tmp_path, monkeypatch):
    home = tmp_path / "home"
    source = (home / ".codex" / "sessions" / "2026" / "08"
              / "one.jsonl")
    _write(source, _jsonl({
        "type": "session_meta", "payload": {"id": "one", "cwd": "/w"},
    }))
    archive = tmp_path / "one.zip"
    destination = tmp_path / "restore"
    marker = tmp_path / "first-payload"
    scree.build_session_backup(source, home, archive, include_sensitive=True)
    _kill_restore_at_phase(
        archive, destination, marker, "first-payload")
    monkeypatch.setattr(scree, "BACKUP_MAX_FILES", 1)

    receipt = scree.restore_session_backup(archive, destination)

    assert receipt["status"] == "restored"
    assert (destination / source.relative_to(home)).read_bytes() == source.read_bytes()
    assert not list(tmp_path.glob(".modore-restore-ledger-*"))


@pytest.mark.parametrize("phase", ["after-symlink", "after-symlink-syscall"])
def test_untouched_private_symlink_crash_is_recovered_and_retried(
        tmp_path, phase):
    home = tmp_path / "home"
    fixture = _desktop_session(home)
    source = fixture["metadata"]
    link = fixture["debug_link"]
    target = os.readlink(link)
    archive = tmp_path / "backup.zip"
    destination = tmp_path / "restore"
    marker = tmp_path / f"{phase}-marker"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)
    _kill_restore_at_phase(archive, destination, marker, phase)

    assert not destination.exists()
    assert list(tmp_path.glob(".modore-restore-ledger-*"))

    receipt = scree.restore_session_backup(archive, destination)

    assert receipt["status"] == "restored"
    assert os.readlink(destination / link.relative_to(home)) == target
    assert not list(tmp_path.glob(".modore-restore-ledger-*"))


def test_stale_restore_recovery_processes_a_bounded_subset_without_all_or_none(
        tmp_path, monkeypatch):
    home, source, _ = _backup_fixture(tmp_path)
    archive = tmp_path / "backup.zip"
    destination = tmp_path / "restore"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)
    monkeypatch.setattr(scree, "RESTORE_RECOVERY_MAX_LEDGERS", 2)
    stale = []
    for number in range(3):
        ledger = tmp_path / (
            f".modore-restore-ledger-999999{number}-{number:016x}")
        ledger.mkdir(mode=0o700)
        stale.append(ledger)

    receipt = scree.restore_session_backup(archive, destination)

    assert receipt["status"] == "restored"
    assert sum(path.exists() for path in stale) == 1


def test_unrelated_legacy_restore_sweep_is_bounded_and_reports_incomplete(
        tmp_path, monkeypatch):
    monkeypatch.setattr(scree, "RESTORE_RECOVERY_MAX_PARENT_ENTRIES", 2)
    monkeypatch.setattr(scree, "RESTORE_RECOVERY_MAX_LEDGERS", 1)
    for number in range(7):
        _write(tmp_path / f"filler-{number}", "x")
    stale = tmp_path / ".modore-restore-ledger-99999999-0123456789abcdef"
    stale.mkdir(mode=0o700)
    real_scandir = os.scandir
    with real_scandir(tmp_path) as actual_entries:
        entries = sorted(
            list(actual_entries),
            key=lambda entry: (
                entry.name.startswith(".modore-restore-ledger-"), entry.name),
        )

    class DeterministicEntries:
        def __init__(self, values):
            self._values = iter(values)

        def __iter__(self):
            return self

        def __next__(self):
            return next(self._values)

        def close(self):
            pass

    monkeypatch.setattr(
        scree.os, "scandir", lambda _descriptor: DeterministicEntries(entries))
    parent_fd = scree._open_directory_nofollow(tmp_path)
    try:
        sweep = scree._recover_stale_restore_ledgers_bounded(
            tmp_path, parent_fd)
    finally:
        os.close(parent_fd)

    assert sweep == (0, True)
    assert stale.exists()


def test_fresh_process_recovers_exact_target_beyond_cap_and_counts_it_once(
        tmp_path):
    home, source, contents = _backup_fixture(tmp_path)
    archive = tmp_path / "backup.zip"
    destination = tmp_path / "restore"
    marker = tmp_path / "published"
    for number in range(7):
        _write(tmp_path / f"filler-{number}", "x")
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)
    _kill_restore_at_phase(
        archive, destination, marker, "after-publish")
    child_code = r'''
import json
import pathlib
import sys
sys.path.insert(0, sys.argv[1])
import scree
scree.RESTORE_RECOVERY_MAX_PARENT_ENTRIES = 2
scree.RESTORE_RECOVERY_MAX_LEDGERS = 1
receipt = scree.restore_session_backup(
    pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[3]))
print(json.dumps(receipt, sort_keys=True))
'''
    process = subprocess.run([
        sys.executable, "-I", "-B", "-c", child_code,
        str(Path(scree.__file__).parent), str(archive), str(destination),
    ], check=True, capture_output=True, text=True)
    receipt = json.loads(process.stdout)

    assert receipt["status"] == "restored"
    assert receipt["staleRecovery"] == {"recovered": 1, "incomplete": True}
    for name, expected in contents.items():
        assert (destination / name).read_bytes() == expected
    assert not list(tmp_path.glob(".modore-restore-ledger-*"))


def test_deterministic_prejournal_sigkill_fails_closed_without_touching_ledger(
        tmp_path):
    home, source, _ = _backup_fixture(tmp_path)
    archive = tmp_path / "backup.zip"
    destination = tmp_path / "restore"
    marker = tmp_path / "before-journal"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)

    _kill_restore_at_phase(
        archive, destination, marker, "before-journal")

    ledger = tmp_path / scree._restore_target_ledger_name(destination.name)
    assert sorted(path.name for path in ledger.iterdir()) == [".restore-root"]
    with pytest.raises(ValueError, match="manual recovery is required"):
        scree.restore_session_backup(archive, destination)

    assert not destination.exists()
    assert sorted(path.name for path in ledger.iterdir()) == [".restore-root"]


def test_target_ledger_key_matches_apfs_case_and_unicode_equivalence():
    composed = "R\u00e9sum\u00e9"
    decomposed = unicodedata.normalize("NFD", composed)

    names = {
        scree._restore_target_ledger_name(value)
        for value in (composed, composed.upper(), decomposed)
    }

    assert len(names) == 1
    assert scree.RESTORE_TARGET_LEDGER_PATTERN.fullmatch(names.pop())


@pytest.mark.parametrize(
    "first_name,retry_name",
    [
        ("Restore", "restore"),
        ("R\u00e9sum\u00e9", unicodedata.normalize("NFD", "R\u00c9SUM\u00c9")),
    ],
)
def test_retry_spelling_equivalent_target_recovers_same_crash_slot(
        tmp_path, first_name, retry_name):
    home, source, contents = _backup_fixture(tmp_path)
    archive = tmp_path / "backup.zip"
    first_destination = tmp_path / first_name
    retry_destination = tmp_path / retry_name
    marker = tmp_path / "published"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)

    _kill_restore_at_phase(
        archive, first_destination, marker, "after-publish")
    receipt = scree.restore_session_backup(archive, retry_destination)

    assert receipt["status"] == "restored"
    assert receipt["staleRecovery"]["recovered"] == 1
    for name, expected in contents.items():
        assert (retry_destination / name).read_bytes() == expected
    assert not list(tmp_path.glob(".modore-restore-ledger-*"))


def test_restore_rolls_back_guard_when_link_is_interrupted_after_creation(
        tmp_path, monkeypatch):
    home, source, _ = _backup_fixture(tmp_path)
    archive = tmp_path / "complete.zip"
    destination = tmp_path / "interrupted-link"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)
    original_link = os.link
    interrupted = False

    def interrupt_after_link(*args, **kwargs):
        nonlocal interrupted
        original_link(*args, **kwargs)
        if not interrupted:
            interrupted = True
            raise KeyboardInterrupt

    monkeypatch.setattr(scree.os, "link", interrupt_after_link)

    with pytest.raises(KeyboardInterrupt):
        scree.restore_session_backup(archive, destination)

    assert interrupted is True
    assert not destination.exists()
    assert not list(tmp_path.glob(".modore-restore-ledger-*"))


def test_restore_fails_closed_when_destination_appears_at_atomic_publish(
        tmp_path, monkeypatch):
    home, source, _ = _backup_fixture(tmp_path)
    archive = tmp_path / "complete.zip"
    scree.build_session_backup(source, home, archive, include_sensitive=True)
    destination = tmp_path / "restore"
    outside = tmp_path / "outside-restore"
    outside.mkdir()
    _write(outside / "KEEP.txt", "outside stays untouched")
    original = scree._rename_directory_exclusive
    swapped = False

    def race_publish(*args, **kwargs):
        nonlocal swapped
        if not swapped:
            swapped = True
            destination.symlink_to(outside, target_is_directory=True)
        return original(*args, **kwargs)

    monkeypatch.setattr(scree, "_rename_directory_exclusive", race_publish)
    try:
        with pytest.raises((FileExistsError, ValueError)):
            scree.restore_session_backup(archive, destination)
    finally:
        if destination.is_symlink():
            destination.unlink()

    assert swapped is True
    assert [path.name for path in outside.iterdir()] == ["KEEP.txt"]
    assert (outside / "KEEP.txt").read_text() == "outside stays untouched"
    assert not list(tmp_path.glob(".modore-restore-ledger-*"))


def test_restore_rehashes_every_output_immediately_before_success(
        tmp_path, monkeypatch):
    home, source, _ = _backup_fixture(tmp_path)
    archive = tmp_path / "complete.zip"
    destination = tmp_path / "restore"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)
    with zipfile.ZipFile(archive) as bundle:
        manifest = json.loads(bundle.read("manifest.json"))
    first_regular = next(
        entry["path"] for entry in manifest["files"]
        if entry.get("kind") != "symlink")
    original = scree._RestoreLedger.validate_all
    tampered = False

    def tamper_before_final_validation(ledger):
        nonlocal tampered
        restored_source = (ledger.parent / ledger.guard_name
                           / ".restore-root" / first_regular)
        size = restored_source.stat().st_size
        restored_source.write_bytes(b"X" * size)
        tampered = True
        return original(ledger)

    monkeypatch.setattr(
        scree._RestoreLedger, "validate_all",
        tamper_before_final_validation)
    with pytest.raises(ValueError, match="checksum"):
        scree.restore_session_backup(archive, destination)

    assert tampered is True
    assert not destination.exists()


def test_restore_release_rehash_rejects_same_size_tampering(
        tmp_path, monkeypatch):
    home, source, _ = _backup_fixture(tmp_path)
    archive = tmp_path / "complete.zip"
    destination = tmp_path / "restore"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)
    restored_source = destination / source.relative_to(home)
    original = scree._RestoreLedger.release_guards
    tampered = False

    def tamper_after_validate(ledger):
        nonlocal tampered
        size = restored_source.stat().st_size
        restored_source.write_bytes(b"X" * size)
        tampered = True
        return original(ledger)

    monkeypatch.setattr(
        scree._RestoreLedger, "release_guards", tamper_after_validate)

    with pytest.raises(ValueError, match="checksum"):
        scree.restore_session_backup(archive, destination)

    assert tampered is True
    assert not destination.exists()
    assert not list(tmp_path.glob(".modore-restore-ledger-*"))


def test_restore_release_detects_write_raced_from_guard_unlink(
        tmp_path, monkeypatch):
    home, source, _ = _backup_fixture(tmp_path)
    archive = tmp_path / "complete.zip"
    destination = tmp_path / "restore"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)
    with zipfile.ZipFile(archive) as bundle:
        manifest = json.loads(bundle.read("manifest.json"))
    regular = [entry for entry in manifest["files"]
               if entry.get("kind") != "symlink"]
    source_relative = source.relative_to(home).as_posix()
    source_guard = f"{next(index for index, entry in enumerate(regular) if entry['path'] == source_relative):08x}"
    restored_source = destination / source.relative_to(home)
    original_unlink = os.unlink
    raced = False

    def mutate_inside_guard_unlink(path, *args, **kwargs):
        nonlocal raced
        if not raced and path == source_guard and kwargs.get("dir_fd") is not None:
            raced = True
            size = restored_source.stat().st_size
            restored_source.write_bytes(b"Y" * size)
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(scree.os, "unlink", mutate_inside_guard_unlink)

    with pytest.raises(ValueError, match="checksum"):
        scree.restore_session_backup(archive, destination)

    assert raced is True
    assert not destination.exists()
    assert not list(tmp_path.glob(".modore-restore-ledger-*"))


def test_restore_success_boundary_detects_first_file_changed_while_later_guard_releases(
        tmp_path, monkeypatch):
    home, source, _ = _backup_fixture(tmp_path)
    archive = tmp_path / "backup.zip"
    destination = tmp_path / "restore"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)
    with zipfile.ZipFile(archive) as bundle:
        manifest = json.loads(bundle.read("manifest.json"))
    first_regular = next(
        entry["path"] for entry in manifest["files"]
        if entry.get("kind") != "symlink")
    restored_source = destination / first_regular
    original_unlink = os.unlink
    changed = False

    def change_first_during_second_guard(path, *args, **kwargs):
        nonlocal changed
        result = original_unlink(path, *args, **kwargs)
        if path == "00000001" and not changed:
            size = restored_source.stat().st_size
            restored_source.write_bytes(b"Z" * size)
            changed = True
        return result

    monkeypatch.setattr(os, "unlink", change_first_during_second_guard)

    with pytest.raises(ValueError, match="checksum mismatch before success"):
        scree.restore_session_backup(archive, destination)

    assert changed is True
    assert restored_source.read_bytes().startswith(b"Z")
    assert not list(tmp_path.glob(".modore-restore-ledger-*"))


def test_restore_success_boundary_revalidates_symlink_after_regular_release(
        tmp_path, monkeypatch):
    home = tmp_path / "home"
    fixture = _desktop_session(home)
    archive = tmp_path / "desktop.zip"
    destination = tmp_path / "restore"
    scree.build_session_backup(
        fixture["metadata"], home, archive, include_sensitive=True)
    restored_link = destination / fixture["debug_link"].relative_to(home)
    original = scree._RestoreLedger.validate_success_boundary
    replaced = False

    def replace_link_before_final_pass(ledger):
        nonlocal replaced
        restored_link.unlink()
        restored_link.symlink_to("../../MALICIOUS")
        replaced = True
        return original(ledger)

    monkeypatch.setattr(
        scree._RestoreLedger, "validate_success_boundary",
        replace_link_before_final_pass)

    with pytest.raises(ValueError, match="changed before success"):
        scree.restore_session_backup(archive, destination)

    assert replaced is True
    assert restored_link.is_symlink()
    assert os.readlink(restored_link) == "../../MALICIOUS"


def test_restore_reports_unsupported_hardlink_filesystem_without_weak_fallback(
        tmp_path, monkeypatch):
    home, source, _ = _backup_fixture(tmp_path)
    archive = tmp_path / "backup.zip"
    destination = tmp_path / "restore"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)

    def unsupported(*_args, **_kwargs):
        raise OSError(errno.EOPNOTSUPP, "hard links unavailable")

    monkeypatch.setattr(os, "link", unsupported)

    with pytest.raises(ValueError, match="does not support required hard-link"):
        scree.restore_session_backup(archive, destination)

    assert not destination.exists()
    assert not list(tmp_path.glob(".modore-restore-ledger-*"))


def test_restore_fd_guard_never_rolls_back_a_regular_name_replacement(
        tmp_path, monkeypatch):
    home, source, _ = _backup_fixture(tmp_path)
    archive = tmp_path / "complete.zip"
    destination = tmp_path / "restore"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)
    restored_source = destination / source.relative_to(home)
    original = scree._RestoreLedger.validate_all
    replaced = False

    def replace_before_validation(ledger):
        nonlocal replaced
        restored_source = (ledger.parent / ledger.guard_name
                           / ".restore-root" / source.relative_to(home))
        restored_source.unlink()
        restored_source.write_bytes(b"KEEP_USER_REPLACEMENT")
        replaced = True
        return original(ledger)

    monkeypatch.setattr(
        scree._RestoreLedger, "validate_all", replace_before_validation)

    with pytest.raises(ValueError, match="changed during restore"):
        scree.restore_session_backup(archive, destination)

    assert replaced is True
    stale = next(tmp_path.glob(".modore-restore-ledger-*"))
    restored_source = stale / ".restore-root" / source.relative_to(home)
    assert restored_source.read_bytes() == b"KEEP_USER_REPLACEMENT"
    assert not destination.exists()


def test_restore_removes_tree_if_archive_changes_at_context_exit(
        tmp_path, monkeypatch):
    home, source, _ = _backup_fixture(tmp_path)
    archive = tmp_path / "complete.zip"
    destination = tmp_path / "restore"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)
    original = scree._RestoreLedger.validate_all
    mutated = False

    def mutate_archive_after_output_validation(ledger):
        nonlocal mutated
        original(ledger)
        with archive.open("r+b") as handle:
            handle.truncate(0)
            handle.flush()
            os.fsync(handle.fileno())
        mutated = True

    monkeypatch.setattr(
        scree._RestoreLedger, "validate_all",
        mutate_archive_after_output_validation)
    with pytest.raises(ValueError, match="archive changed"):
        scree.restore_session_backup(archive, destination)

    assert mutated is True
    assert not destination.exists()


def test_restore_cleans_a_regular_file_when_guard_allocation_fails(
        tmp_path, monkeypatch):
    home, source, _ = _backup_fixture(tmp_path)
    archive = tmp_path / "complete.zip"
    destination = tmp_path / "restore"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)
    original = scree._RestoreLedger.create_owned_regular
    failed = False

    def fail_first_record(ledger, *args, **kwargs):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("ledger allocation failed")
        return original(ledger, *args, **kwargs)

    monkeypatch.setattr(
        scree._RestoreLedger, "create_owned_regular", fail_first_record)
    with pytest.raises(OSError, match="ledger allocation"):
        scree.restore_session_backup(archive, destination)

    assert failed is True
    assert not destination.exists()


@pytest.mark.parametrize("created_part", ["root", "child"])
def test_restore_recovers_created_directory_identity_after_one_fstat_error(
        tmp_path, monkeypatch, created_part):
    home, source, _ = _backup_fixture(tmp_path)
    archive = tmp_path / "complete.zip"
    destination = tmp_path / "restore"
    scree.build_session_backup(
        source, home, archive, include_sensitive=True)
    target = destination if created_part == "root" else destination / ".claude"
    original_fstat = os.fstat
    original_stat = os.stat
    original_open = os.open
    root_descriptors = set()
    failed = False

    def track_staging_root(path, *args, **kwargs):
        descriptor = original_open(path, *args, **kwargs)
        if created_part == "root" and path == ".restore-root":
            root_descriptors.add(descriptor)
        return descriptor

    def fail_once_for_created_directory(descriptor):
        nonlocal failed
        info = original_fstat(descriptor)
        if not failed:
            if created_part == "root" and descriptor in root_descriptors:
                failed = True
                raise OSError("injected fstat failure")
            try:
                target_info = original_stat(target, follow_symlinks=False)
            except OSError:
                target_info = None
            if (target_info is not None
                    and (info.st_dev, info.st_ino)
                    == (target_info.st_dev, target_info.st_ino)):
                failed = True
                raise OSError("injected fstat failure")
        return info

    monkeypatch.setattr(os, "open", track_staging_root)
    monkeypatch.setattr(os, "fstat", fail_once_for_created_directory)
    with pytest.raises(OSError, match="fstat failure"):
        scree.restore_session_backup(archive, destination)

    assert failed is True
    assert not destination.exists()


def test_restore_cleanup_never_deletes_a_symlink_name_replacement(
        tmp_path, monkeypatch):
    home = tmp_path / "home"
    fixture = _desktop_session(home)
    archive = tmp_path / "desktop.zip"
    destination = tmp_path / "restore"
    scree.build_session_backup(
        fixture["metadata"], home, archive, include_sensitive=True)
    original = os.stat
    replaced = False

    def replace_link_before_first_stat(path, *args, **kwargs):
        nonlocal replaced
        if (not replaced and path == "latest"
                and kwargs.get("dir_fd") is not None
                and kwargs.get("follow_symlinks") is False):
            replaced = True
            os.unlink(path, dir_fd=kwargs["dir_fd"])
            descriptor = os.open(
                path, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600, dir_fd=kwargs["dir_fd"])
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(b"KEEP_USER_REPLACEMENT")
            raise OSError("injected first stat failure")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", replace_link_before_first_stat)
    with pytest.raises(OSError, match="first stat"):
        scree.restore_session_backup(archive, destination)

    stale = next(tmp_path.glob(".modore-restore-ledger-*"))
    restored_replacement = (stale / ".restore-root"
                            / fixture["debug_link"].relative_to(home))
    assert replaced is True
    assert restored_replacement.read_bytes() == b"KEEP_USER_REPLACEMENT"


def test_restore_final_symlink_validation_rejects_post_read_replacement(
        tmp_path, monkeypatch):
    home = tmp_path / "home"
    fixture = _desktop_session(home)
    archive = tmp_path / "desktop.zip"
    destination = tmp_path / "restore"
    scree.build_session_backup(
        fixture["metadata"], home, archive, include_sensitive=True)
    original = os.readlink
    read_count = 0
    replaced = False

    def replace_after_validation_read(path, *args, **kwargs):
        nonlocal read_count, replaced
        value = original(path, *args, **kwargs)
        if path in ("latest", b"latest") and kwargs.get("dir_fd") is not None:
            read_count += 1
            if read_count == 2:
                descriptor = kwargs["dir_fd"]
                os.unlink(path, dir_fd=descriptor)
                os.symlink(b"../../MALICIOUS", path, dir_fd=descriptor)
                replaced = True
        return value

    monkeypatch.setattr(os, "readlink", replace_after_validation_read)

    with pytest.raises(ValueError, match="changed during restore"):
        scree.restore_session_backup(archive, destination)

    stale = next(tmp_path.glob(".modore-restore-ledger-*"))
    replacement = (stale / ".restore-root"
                   / fixture["debug_link"].relative_to(home))
    assert replaced is True
    assert replacement.is_symlink()
    assert os.readlink(replacement) == "../../MALICIOUS"


def test_backup_detects_new_sidecars_during_copy(tmp_path, monkeypatch):
    home, source, _ = _backup_fixture(tmp_path)
    original = scree._backup_read_file
    def add_sidecar(home_fd, inventory, entry, target=None, *,
                    limit=scree.BACKUP_MAX_BYTES):
        result = original(
            home_fd, inventory, entry, target, limit=limit)
        if target is not None:
            _write(source.parent / source.stem / "tool-results/new.txt", "new output")
        return result
    monkeypatch.setattr(scree, "_backup_read_file", add_sidecar)
    with pytest.raises(ValueError, match="files changed|path changed"):
        scree.build_session_backup(source, home, tmp_path / "backup.zip", include_sensitive=True)


def test_backup_enforces_size_bound_before_creating_archive(tmp_path, monkeypatch):
    home, source, _ = _backup_fixture(tmp_path)
    monkeypatch.setattr(scree, "BACKUP_MAX_BYTES", 1)
    with pytest.raises(ValueError, match="size limit"):
        scree.build_session_backup(source, home, tmp_path / "backup.zip", include_sensitive=True)


def test_backup_rejects_restore_directory_limit_before_reading_or_creating_zip(
        tmp_path, monkeypatch):
    home = tmp_path / "home"
    fixture = _desktop_session(home)
    for number in range(scree.RESTORE_MAX_DIRECTORIES + 1):
        _write(fixture["unit"] / "many" / f"directory-{number}" / "value.txt",
               "value")
    archive = tmp_path / "too-many-directories.zip"

    def reject_payload_read(*_args, **_kwargs):
        raise AssertionError("payload was read before restore limit validation")

    monkeypatch.setattr(scree, "_backup_read_file", reject_payload_read)

    with pytest.raises(ValueError, match="too many restore directories"):
        scree.build_session_backup(
            fixture["metadata"], home, archive, include_sensitive=True)

    assert not archive.exists()
    assert list(tmp_path.glob(".modore-backup-*")) == []


@pytest.mark.parametrize("attack", ["checksum", "traversal", "absolute", "credentials",
                                   "duplicate", "symlink", "unexpected", "size"])
def test_verify_and_restore_reject_corrupt_or_unsafe_archives(tmp_path, attack):
    home, source, _ = _backup_fixture(tmp_path)
    archive = tmp_path / "backup.zip"
    scree.build_session_backup(source, home, archive, include_sensitive=True)
    with zipfile.ZipFile(archive) as bundle:
        files = {info.filename: bundle.read(info) for info in bundle.infolist()}
    manifest = json.loads(files["manifest.json"])
    entry = manifest["files"][0]
    if attack == "checksum":
        entry["sha256"] = "0" * 64
    elif attack in ("traversal", "absolute", "credentials"):
        name = {"traversal": "../outside", "absolute": "/outside",
                "credentials": ".claude/.credentials.json"}[attack]
        files["payload/" + name] = files.pop("payload/" + entry["path"])
        entry["path"] = name
    elif attack == "size":
        entry["size"] = scree.BACKUP_MAX_BYTES + 1
    elif attack == "unexpected":
        files["payload/unexpected"] = b"unexpected"
    files["manifest.json"] = json.dumps(manifest).encode()
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad, "w") as bundle:
        for name, body in files.items():
            info = zipfile.ZipInfo(name)
            if attack == "symlink" and name.startswith("payload/"):
                info.external_attr = 0o120777 << 16
            bundle.writestr(info, body)
        if attack == "duplicate":
            with pytest.warns(UserWarning, match="Duplicate"):
                bundle.writestr("manifest.json", files["manifest.json"])
    with pytest.raises(ValueError):
        scree.verify_session_backup(bad)
    with pytest.raises(ValueError):
        scree.restore_session_backup(bad, tmp_path / "restored")
    assert not (tmp_path / "restored").exists()
    assert not (tmp_path / "outside").exists()


def test_backup_cli_round_trip_and_failure_receipts(tmp_path, capsys):
    home, source, _ = _backup_fixture(tmp_path)
    archive = tmp_path / "backup.zip"
    args = ["backup", str(source), "--home", str(home), "--out", str(archive)]
    assert scree.main(args) == 1
    assert "include-sensitive" in json.loads(capsys.readouterr().out)["error"]
    assert scree.main(args + ["--include-sensitive"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "verified"
    assert scree.main(["backup-verify", str(archive)]) == 0
    assert json.loads(capsys.readouterr().out)["fileCount"] == 6
    assert scree.main(["backup-restore", str(archive), "--out", str(tmp_path / "restored")]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "restored"


@pytest.mark.parametrize("chunk_size", [7, 31, 65536])
@pytest.mark.parametrize("text", [
    'literal 한글 and Straße',
    'slashes /tmp/project and quoted "word"',
    'backslash \\ and tab\twith newline\n',
    'emoji \U0001f680 and pair \U0001f600',
])
def test_search_probe_keeps_semantic_matches_across_escape_and_chunk_forms(
        monkeypatch, chunk_size, text):
    monkeypatch.setattr(scree, "SEARCH_IO_CHUNK_BYTES", chunk_size)
    # Standard literal/ASCII-escaped JSON and a fully escaped string must all
    # admit the same decoded words, even across tiny input windows.
    fully_escaped = ''.join(
        ''.join('\\u%04x' % unit for unit in (
            [ord(c)] if ord(c) <= 0xffff else
            [0xd800 + ((ord(c) - 0x10000) >> 10),
             0xdc00 + ((ord(c) - 0x10000) & 1023)]))
        for c in text)
    for encoded in (json.dumps(text), json.dumps(text, ensure_ascii=False),
                    '"' + fully_escaped + '"'):
        payload = ('{"content":' + encoded + '}').encode('utf-8')
        for word in text.split():
            assert scree._file_might_contain_handle(
                io.BytesIO(payload), scree._search_probes(word.casefold())) == (True, "ok")


@pytest.mark.parametrize("first,match_budget", [(True, 0), (False, 1)])
def test_search_batch_does_not_open_past_first_or_match_limit(
        tmp_path, monkeypatch, first, match_budget):
    marker = tmp_path / "opened"
    def read(source, *_args, **_kwargs):
        with marker.open('a') as handle:
            handle.write(str(source) + '\n')
        return ([{"snippet": "needle"}], "ok", 0)
    monkeypatch.setattr(scree, "_search_one_session_bounded", read)
    result = scree._search_batch_isolated(
        ["first", "must-not-open"], "needle", raw=False, home=tmp_path,
        deadline=time.monotonic() + 3, first=first, match_budget=match_budget)
    assert result == [([{"snippet": "needle"}], "ok", 0)]
    assert marker.read_text().splitlines() == ["first"]


def test_search_retains_prior_hits_when_later_artifact_blocks(tmp_path, monkeypatch):
    fast = _stored_session(tmp_path, "fast", ("user", "needle survives timeout"))
    blocked = _stored_session(tmp_path, "blocked", ("user", "unread body"))
    os.utime(fast, (1700000100, 1700000100))
    os.utime(blocked, (1700000000, 1700000000))
    index = scree.build_sessions(tmp_path)
    monkeypatch.setattr(scree, "_build_sessions_isolated", lambda *_: index)
    original = scree._open_regular_nofollow
    def blocked_open(source, *args, **kwargs):
        if source == blocked:
            time.sleep(5)
        return original(source, *args, **kwargs)
    monkeypatch.setattr(scree, "_open_regular_nofollow", blocked_open)
    started = time.monotonic()
    result = scree.build_search("needle", tmp_path, budget_seconds=0.3)
    assert time.monotonic() - started < 1.5
    assert result["scannedSessions"] == 2
    assert result["scannedArtifacts"] == 2
    assert len(result["matches"]) == 1
    assert result["matches"][0]["source"] == str(fast)
    assert result["truncatedReason"] == "time"
    assert not result["definitive"]


def test_search_batch_retains_prefix_on_worker_error(tmp_path, monkeypatch):
    def read(source, *_args, **_kwargs):
        if str(source) == "broken":
            raise OSError("private error must not reach output")
        return ([{"snippet": "needle"}], "ok", 0)
    monkeypatch.setattr(scree, "_search_one_session_bounded", read)
    result = scree._search_batch_isolated(
        ["good", "broken"], "needle", raw=False, home=tmp_path,
        deadline=time.monotonic() + 3, first=False, match_budget=0)
    assert result == [([{"snippet": "needle"}], "ok", 0), ([], "unreadable", 0)]


def test_search_pages_reach_past_three_hits_and_sixty_results(tmp_path):
    _stored_session(tmp_path, "dense", *[
        ("user" if i % 2 == 0 else "assistant", f"needle item {i}")
        for i in range(75)])
    first = scree.build_search_page("needle", tmp_path, limit=60)
    second = scree.build_search_page("needle", tmp_path, limit=60,
                                     offset=first["nextOffset"])
    assert len(first["matches"]) == 60
    assert first["nextOffset"] == 60
    assert first["hasMore"] is True
    assert [hit["index"] for hit in second["matches"]] == list(range(60, 75))
    assert second["hasMore"] is False
    assert second["coverage"] == "complete"
    assert second["nextOffset"] is None


def test_search_keeps_distinct_turns_with_the_same_display_snippet(tmp_path):
    shared = "needle " + "shared prefix " * 40
    source = _stored_session(tmp_path, "similar",
                             ("user", shared + "first ending"),
                             ("assistant", "intervening response"),
                             ("user", shared + "second ending"))
    result = scree.build_search_page("needle", tmp_path)
    assert [hit["index"] for hit in result["matches"]] == [0, 2]
    assert all(hit["source"] == str(source) for hit in result["matches"])
    assert result["matches"][0]["snippet"] == result["matches"][1]["snippet"]
    assert all("_identity" not in hit for hit in result["matches"])


@pytest.mark.parametrize("query,phrase", [("needle", "needle"), ("strasse", "Straße")])
def test_search_snippet_uses_original_positions_after_unicode_casefold(
        tmp_path, query, phrase):
    _stored_session(tmp_path, "unicode", ("user", "ß" * 300 + " " + phrase + " " + "tail " * 80))
    result = scree.build_search_page(query, tmp_path)
    assert len(result["matches"]) == 1
    assert phrase in result["matches"][0]["snippet"]
    assert result["matches"][0]["index"] == 0
    assert len(result["matches"][0]["snippet"]) <= scree.SEARCH_SNIPPET_CHARS + 2


def test_search_preserves_repeated_turns_but_deduplicates_fragment_replay(
        tmp_path, monkeypatch):
    turns = (("user", "needle repeat"),
             ("assistant", "intervening response"),
             ("user", "needle repeat"))
    first = _stored_session(tmp_path, "first", *turns)
    replay = _stored_session(tmp_path, "replay", *turns)
    catalog = scree.build_sessions(tmp_path)
    catalog["sessions"] = [{**catalog["sessions"][0],
                            "artifactSources": [str(first), str(replay)]}]
    monkeypatch.setattr(scree, "_build_sessions_isolated", lambda *_: catalog)
    result = scree.build_search_page("needle", tmp_path)
    assert [hit["index"] for hit in result["matches"]] == [0, 2]
    assert result["scannedArtifacts"] == 2
    assert result["coverage"] == "complete"


def test_search_does_not_claim_completion_with_unsearched_session_fragments(
        tmp_path, monkeypatch):
    first = _stored_session(tmp_path, "first", ("user", "needle first"))
    second = _stored_session(tmp_path, "second", ("user", "needle second"))
    catalog = scree.build_sessions(tmp_path)
    catalog["sessions"] = [{**catalog["sessions"][0],
                            "artifactSources": [str(first), str(second)]}]
    monkeypatch.setattr(scree, "_build_sessions_isolated", lambda *_: catalog)
    result = scree.build_search("needle", tmp_path, limit=1)
    assert result["scannedSessions"] == result["totalSessions"] == 1
    assert result["scannedArtifacts"] == 1
    assert result["totalArtifacts"] == 2
    assert result["coverage"] == "truncated"
    assert result["truncatedReason"] == "limit"
    assert result["definitive"] is False


def test_search_scope_filters_before_recent_results_fill_limit(tmp_path, monkeypatch):
    wanted = _stored_session(tmp_path, "original", ("user", "needle original"))
    unwanted = _stored_session(tmp_path, "application", ("user", "needle application"))
    catalog = scree.build_sessions(tmp_path)
    for row in catalog["sessions"]:
        row["workspace"] = "/work/SkillBridge" if row["source"] == str(wanted) else "/work/apply-zest"
    original = next(row for row in catalog["sessions"] if row["source"] == str(wanted))
    application = next(row for row in catalog["sessions"] if row["source"] == str(unwanted))
    catalog["sessions"] = [{**application, "tool": "Codex"} for _ in range(80)] + [application, original]
    monkeypatch.setattr(scree, "_build_sessions_isolated", lambda *_: catalog)
    result = scree.build_search_page("needle", tmp_path, provider="claude",
                                      exclude_workspace=("apply-",), limit=1)
    assert [hit["source"] for hit in result["matches"]] == [str(wanted)]
    assert result["scannedSessions"] == result["totalSessions"] == 1
    assert result["discoveredSessions"] == 82
    assert result["coverage"] == "complete"
    result = scree.build_search_page("needle", tmp_path, workspace="SKILLBRIDGE", limit=1)
    assert result["matches"][0]["source"] == str(wanted)


def test_search_exact_workspace_does_not_include_a_similarly_named_project(
        tmp_path, monkeypatch):
    wanted = _stored_session(tmp_path, "wanted", ("user", "needle wanted"))
    _stored_session(tmp_path, "sibling", ("user", "needle sibling"))
    catalog = scree.build_sessions(tmp_path)
    for row in catalog["sessions"]:
        row["workspace"] = "/work/apply" if row["source"] == str(wanted) else "/work/apply-tk"
    monkeypatch.setattr(scree, "_build_sessions_isolated", lambda *_: catalog)
    exact = scree.build_search_page("needle", tmp_path, workspace_exact="/work/apply/")
    assert [hit["source"] for hit in exact["matches"]] == [str(wanted)]
    assert exact["scope"]["workspaceMatch"] == "exact"
    assert len(scree.build_search_page("needle", tmp_path, workspace="/work/apply")["matches"]) == 2
    with pytest.raises(ValueError, match="not both"):
        scree.build_search_page("needle", tmp_path, workspace="apply", workspace_exact="/work/apply")


def test_shared_search_index_skips_unchanged_negative_sources(tmp_path, monkeypatch):
    for index in range(4):
        _stored_session(tmp_path, f"indexed-{index}", ("user", f"ordinary message {index}"))
    cold = scree.build_search_page("absentneedle", tmp_path, use_index=True)
    assert cold["coverage"] == "complete"
    assert cold["index"]["indexedArtifacts"] == 4
    assert cold["index"]["sourceArtifactsRead"] == 4

    def no_body_read(*_args, **_kwargs):
        raise AssertionError("unchanged negative artifact was reparsed")
    monkeypatch.setattr(scree, "visible_turns", no_body_read)
    warm = scree.build_search_page("anotherabsentquery", tmp_path, use_index=True)
    assert warm["coverage"] == "complete"
    assert warm["index"]["reusedArtifacts"] == 4
    assert warm["index"]["skippedArtifacts"] == 4
    assert warm["index"]["sourceArtifactsRead"] == 0


def test_search_index_refreshes_changed_sources_and_verifies_candidates(tmp_path):
    source = _stored_session(tmp_path, "changing", ("user", "oldneedle"))
    old = source.stat()
    cold = scree.build_search_page("oldneedle", tmp_path, use_index=True)
    assert cold["index"]["indexedArtifacts"] == 1
    _stored_session(tmp_path, "changing", ("user", "newneedle"))
    os.utime(source, ns=(old.st_atime_ns, old.st_mtime_ns))
    changed = scree.build_search_page("newneedle", tmp_path, use_index=True)
    assert changed["index"]["indexedArtifacts"] == 1
    assert changed["matches"][0]["snippet"] == "newneedle"
    verified = scree.build_search_page("newneedle", tmp_path, use_index=True)
    assert verified["index"]["reusedArtifacts"] == 1
    assert verified["index"]["sourceArtifactsRead"] == 1
    assert verified["matches"][0]["index"] == 0


def test_search_index_failure_falls_back_to_original_sources(tmp_path, monkeypatch):
    _stored_session(tmp_path, "uncached", ("user", "needle still found"))
    monkeypatch.setattr(scree, "_new_search_index", lambda _home: None)
    result = scree.build_search_page("needle", tmp_path, use_index=True)
    assert result["coverage"] == "complete"
    assert len(result["matches"]) == 1
    assert result["index"]["unavailableArtifacts"] == 1


def test_search_index_checks_the_fingerprint_of_the_parsed_descriptor(tmp_path, monkeypatch):
    source = _stored_session(tmp_path, "original", ("user", "needle original"))
    replacement = _session_with_turns(tmp_path / "replacement.jsonl", ("user", "different body"))
    original_open = scree._open_regular_nofollow
    calls = 0
    def swapped_open(path, *args, **kwargs):
        nonlocal calls
        if path == source:
            calls += 1
            if calls == 2:  # Only the canonical reader sees the replacement.
                return original_open(replacement, *args, **kwargs)
        return original_open(path, *args, **kwargs)
    monkeypatch.setattr(scree, "_open_regular_nofollow", swapped_open)
    with scree._new_search_index(tmp_path) as index:
        metrics = {"reusedArtifacts": 0, "skippedArtifacts": 0,
                   "sourceArtifactsRead": 0, "indexedArtifacts": 0, "unavailableArtifacts": 0}
        turns, status = scree._indexed_search_turns(source, "needle", tmp_path, None, index, metrics)
        assert turns == []
        assert status == "unreadable"
        assert metrics["indexedArtifacts"] == 0


def test_search_index_text_is_bounded_before_joining():
    assert scree._search_index_text([scree.VisibleTurn("user", "a" * 100)], 10) is None
    assert scree._search_index_text([scree.VisibleTurn("user", "한글")], 5) is None
    assert scree._search_index_text([scree.VisibleTurn("user", "A  B")], 10) == "a b"


def test_search_index_is_shared_by_separate_cli_processes(tmp_path):
    _stored_session(tmp_path, "cli-index", ("user", "original words"))
    command = [sys.executable, "-I", "-B", str(Path(scree.__file__)),
               "search", "--query-file", "/dev/stdin", "--offset", "0",
               "--home", str(tmp_path), "--use-index"]
    first = subprocess.run(command, input="absentphrase", text=True,
                           capture_output=True, check=True, timeout=20)
    second = subprocess.run(command, input="differentmissingphrase", text=True,
                            capture_output=True, check=True, timeout=20)
    assert json.loads(first.stdout)["index"]["indexedArtifacts"] == 1
    result = json.loads(second.stdout)
    assert result["coverage"] == "complete"
    assert result["index"]["skippedArtifacts"] == 1
    assert result["index"]["sourceArtifactsRead"] == 0


def test_search_page_timeout_is_unknown_not_end_of_results(tmp_path):
    _stored_session(tmp_path, "one", ("user", "needle"))
    result = scree.build_search_page("needle", tmp_path, budget_seconds=0)
    assert result["hasMore"] is None
    assert result["definitive"] is False


def test_inspect_opens_search_hit_in_middle_of_long_session(tmp_path):
    source = _stored_session(tmp_path, "long", *[
        ("user" if i % 2 == 0 else "assistant", f"turn {i}") for i in range(100)])
    result = scree.build_inspect(source, tmp_path, start=40, turn_limit=3)
    assert [turn["sourceIndex"] for turn in result["turns"]] == [40, 41, 42]
    assert result["turns"][0]["text"] == "turn 40"
    assert result["messageCount"] == 100
    assert result["omittedTurns"] == 97


@pytest.mark.parametrize("stored", [
    '파이썬으로 검색하는것보다',
    r'파\uc774썬으로 검색하는것보다',
    r'\ud30c\uc774\uc36c으로 검색하는것보다',
])
def test_korean_byte_gate_preserves_literal_and_mixed_escapes(tmp_path, monkeypatch, stored):
    monkeypatch.setattr(scree, "SEARCH_IO_CHUNK_BYTES", 7)
    source = tmp_path / ".claude" / "projects" / "-tmp-work" / "korean.jsonl"
    _write(source, '{"cwd":"/tmp/work"}\n{"message":{"role":"user","content":"' + stored + '"}}\n')
    result = scree.build_search_page("파이썬으로 검색하는것보다", tmp_path)
    assert len(result["matches"]) == 1
    assert result["coverage"] == "complete"


def test_search_page_first_returns_one_turn(tmp_path):
    _stored_session(tmp_path, "many", ("user", "needle first"), ("assistant", "needle second"))
    result = scree.build_search_page("needle", tmp_path, first=True)
    assert len(result["matches"]) == 1
    assert result["definitive"] is False


def test_paged_search_and_inspect_keep_large_record_positions(tmp_path, monkeypatch):
    monkeypatch.setattr(scree, "SESSION_CONTENT_MAX_BYTES", 1024)
    monkeypatch.setattr(scree, "SEARCH_PROBE_MAX_BYTES", 1024)
    source = _stored_session(tmp_path, "large",
                             ("user", "padding " * 10000),
                             ("assistant", "needle after large record"))
    result = scree.build_search_page("needle", tmp_path)
    assert result["coverage"] == "complete"
    assert result["matches"][0]["index"] == 1
    inspected = scree.build_inspect(source, tmp_path, full_content=True,
                                     start=1, turn_limit=1)
    assert inspected["status"] == "ok"
    assert inspected["turns"][0]["sourceIndex"] == 1
    assert inspected["turns"][0]["text"] == "needle after large record"


def test_scoped_search_does_not_inherit_other_provider_discovery_gap(tmp_path, monkeypatch):
    _stored_session(tmp_path, "claude", ("user", "needle"))
    catalog = scree.build_sessions(tmp_path)
    for store in catalog["coverage"]["stores"]:
        if store["store"] == "Codex":
            store["status"] = "truncated"
    monkeypatch.setattr(scree, "_build_sessions_isolated", lambda *_: catalog)
    scoped = scree.build_search_page("needle", tmp_path, provider="claude")
    assert scoped["coverage"] == "complete"
    assert scoped["discoveryCoverage"]["complete"] is True
    assert [store["store"] for store in scoped["discoveryCoverage"]["stores"]] == ["Claude"]
    assert scree.build_search_page("needle", tmp_path)["truncatedReason"] == "discovery"
