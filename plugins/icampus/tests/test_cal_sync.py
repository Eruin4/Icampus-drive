"""Signature matching, content changes, safe removal, retries, and pure previews."""
import copy
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from plugins.icampus import cal_extract, cal_google, cal_sync as sync


def state_with_events(event, count=2):
    return {"calendar_id": "calendar-id", "last_sync": "previous-sync", "events": {
        "7:11": {"notice_updated_at": "v1", "pending": False, "title": "old title",
                 "calendar_events": [{"event_id": "old-" + str(i), "extracted": copy.deepcopy(event)} for i in range(count)]}}}


def save_state(home, state):
    path = home / "state/icampus/calendar.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state), encoding="utf-8")
    return path


def collected(items):
    return {"checked_at": datetime.now(sync.TZ).isoformat(), "status": "collected",
            "courses": [{"id": 7, "name": "운영체제"}], "items": items}


def envelope(answer):
    return {"choices": [{"message": {"content": json.dumps(answer, ensure_ascii=False)}}]}


@pytest.mark.parametrize("previous_count,desired_count,actions,ids", [
    (0, 2, ["create", "create"], []),
    (1, 3, ["update", "create", "create"], ["old-0"]),
    (3, 1, ["update", "delete", "delete"], ["old-0", "old-1", "old-2"]),
    (2, 2, ["update", "update"], ["old-0", "old-1"]),
    (2, 0, ["delete", "delete"], ["old-0", "old-1"]),
])
def test_plan_pairs_duplicate_signatures_in_order(notice, event, previous_count, desired_count, actions, ids):
    state = state_with_events(event, previous_count)
    desired = [{**event, "description": event["description"] + str(i)} for i in range(desired_count)]
    decisions = {"7:11": {"has_event": bool(desired), "events": desired, "reason": "일정 판단"}}
    before = copy.deepcopy((state, desired))
    plan = sync._plan({"7:11": notice}, [], decisions, state, allow_deletions=True)
    assert [item["action"] for item in plan] == actions
    assert [item["event_id"] for item in plan if "event_id" in item] == ids
    bodies = [item["event"] for item in plan if "event" in item]
    assert [body["summary"] for body in bodies] == [row["title"] for row in desired]
    for index, item in enumerate(plan[:desired_count]):
        body = item["event"]
        assert notice["url"] in body["description"]
        if item["action"] == "update":
            assert "id" not in body
        else:
            assert len(body["id"]) == 64
            assert all(character in "0123456789abcdef" for character in body["id"])
            assert body["id"] == sync._event("7:11", index, desired[index], notice)["google_id"]
    assert (state, desired) == before


def test_plan_removed_notice_deletes_every_record_and_supports_legacy(event):
    state = state_with_events(event, 2)
    state["events"]["7:12"] = {"event_id": "legacy-id", "extracted": event}
    assert sync._plan({}, ["7:11", "7:12"], {}, state, allow_deletions=True) == [
        {"action": "delete", "key": "7:11", "event_id": "old-0"},
        {"action": "delete", "key": "7:11", "event_id": "old-1"},
        {"action": "delete", "key": "7:12", "event_id": "legacy-id"},
    ]


def test_plan_fallback_skips_without_deleting_old_events(notice, event):
    fallback = {"has_event": False, "events": [], "reason": "판단 실패", "judge_fallback": True}
    assert sync._plan({"7:11": notice}, [], {"7:11": fallback}, state_with_events(event)) == [
        {"action": "skip", "key": "7:11", "judge_fallback": True}]


def test_plan_skips_unchanged_and_empty_notices(notice):
    empty = {"has_event": False, "events": [], "reason": "날짜 없음"}
    state = {"calendar_id": None, "events": {}}
    assert sync._plan({"7:11": notice}, [], {}, state) == []
    assert sync._plan({"7:11": notice}, [], {"7:11": empty}, state) == [
        {"action": "skip", "key": "7:11", "reason": "날짜 없음"}]


@pytest.mark.parametrize("existing,bad_input,delete", [
    (False, None, True), (True, None, False),
    (False, "not-dict", False), (False, "missing-id", False),
    (False, "unknown-course", False), (False, "duplicate", False),
])
def test_run_deletion_requires_fresh_collect_without_input_failures(
    isolated_home, oauth_files, http_transport, notice, event, monkeypatch, capsys,
    existing, bad_input, delete,
):
    state = state_with_events(event)
    state["events"]["7:11"]["notice_updated_at"] = notice["updated_at"]
    state["events"]["7:11"]["content_hash"] = sync._content_hash(notice)
    state["events"]["7:99"] = {"calendar_events": [{"event_id": "removed-a", "extracted": event},
                                                       {"event_id": "removed-b", "extracted": event}]}
    path = save_state(isolated_home, state)
    items = [notice, {"kind": "assignment", "id": "irrelevant"}]
    if bad_input == "not-dict":
        items.append("bad")
    elif bad_input == "missing-id":
        items.append({"kind": "announcement", "course_id": 7})
    elif bad_input == "unknown-course":
        items.append({**notice, "course_id": 99})
    elif bad_input == "duplicate":
        items.append(dict(notice))
    collection = Mock(return_value=collected(items))
    monkeypatch.setattr(sync, "_collected", collection)
    judge = Mock(return_value={})
    monkeypatch.setattr(sync, "judge", judge)
    calls, responses = http_transport
    responses.append((200, {"items": []}))  # Actual check_auth(), transport mocked.
    if delete:
        responses.extend([(204, {}), (204, {})])
    assert sync.run(existing=existing) == 0
    summary = json.loads(capsys.readouterr().out)
    assert bool(summary["failures"]) == bool(bad_input)
    assert summary["deleted"] == int(delete)  # Counts notices, not event IDs.
    deletes = [call[1].rsplit("/", 1)[1] for call in calls if call[0] == "DELETE"]
    assert deletes == (["removed-a", "removed-b"] if delete else [])
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert ("7:99" not in saved["events"]) == delete
    assert saved["events"]["7:11"] == state["events"]["7:11"]
    judge.assert_called_once()
    assert judge.call_args.args[0] == []
    assert collection.call_args.args[1] is existing


@pytest.mark.parametrize("prior", ["new", "changed", "pending", "hash"])
def test_judge_fallback_remains_retryable_then_success_clears_pending(
    isolated_home, oauth_files, kingo_transport, notice, event, decision, monkeypatch, capsys, prior,
):
    state = state_with_events(event, 1)
    if prior == "new":
        state["events"] = {}
    elif prior == "pending":
        state["events"]["7:11"].update(pending=True, notice_updated_at="v2")
    elif prior == "hash":
        state["events"]["7:11"].update(notice_updated_at=notice["updated_at"],
                                       content_hash=sync._content_hash({**notice, "body": "old body"}))
    original_events = copy.deepcopy(state["events"])
    path = save_state(isolated_home, state)
    monkeypatch.setattr(sync, "_collected", lambda *args: collected([notice]))
    calls, responses = kingo_transport
    responses.extend([(200, {"items": []}), *[(503, {})] * 3])
    assert sync.run(existing=True) == 1
    failed_summary = json.loads(capsys.readouterr().out)
    assert failed_summary["failures"] and failed_summary["skipped"] == 1
    after_failure = json.loads(path.read_text(encoding="utf-8"))
    # Fallback does not mark an entry processed. New notices stay absent;
    # changed notices retain their old timestamp; pending entries stay pending.
    assert after_failure["events"] == original_events
    assert all(call[0] != "DELETE" for call in calls)
    responses.extend([(200, {"items": []}), (200, envelope({"7:11": decision})), (200, {"id": "successful-id"})])
    assert sync.run(existing=True) == 0
    successful_summary = json.loads(capsys.readouterr().out)
    assert successful_summary["failures"] == []
    saved = json.loads(path.read_text(encoding="utf-8"))["events"]["7:11"]
    assert saved["pending"] is False and saved["notice_updated_at"] == "v2"
    assert saved["content_hash"] == sync._content_hash(notice)
    assert saved["calendar_events"][0]["event_id"] == "successful-id"
    assert saved["decision"] == decision
    api_mutations = [call[0] for call in calls if call[1].startswith(cal_google.API) and call[0] != "GET"]
    assert api_mutations == (["POST"] if prior == "new" else ["PATCH"])


def test_partial_mutation_checkpoints_pending_for_retry(
    isolated_home, oauth_files, http_transport, notice, event, decision, monkeypatch, capsys,
):
    path = save_state(isolated_home, state_with_events(event, 2))
    desired = {**decision, "events": [event, {**event, "date": "2026-10-21"}]}
    monkeypatch.setattr(sync, "_collected", lambda *args: collected([notice]))
    monkeypatch.setattr(sync, "judge", lambda *args, **kwargs: {"7:11": desired})
    http_transport[1].extend([(200, {}), (200, {"id": "updated-first"}), (503, {})])
    assert sync.run(existing=True) == 0  # Partial progress is reported with failures.
    assert json.loads(capsys.readouterr().out)["failures"]
    saved = json.loads(path.read_text(encoding="utf-8"))["events"]["7:11"]
    assert saved["pending"] is True and saved["notice_updated_at"] == "v1"
    assert [record["event_id"] for record in saved["calendar_events"]] == ["updated-first", "old-1"]


@pytest.mark.parametrize("existing", [False, True])
def test_dry_run_outputs_plan_with_zero_state_writes(
    isolated_home, kingo_transport, notice, event, decision, monkeypatch, capsys, existing,
):
    state = state_with_events(event, 1)
    state["events"]["7:99"] = {"calendar_events": [{"event_id": "removed-id", "extracted": event}]}
    save_state(isolated_home, state)
    root = isolated_home / "state/icampus"
    (root / "last-collected.json").write_text(json.dumps(collected([])), encoding="utf-8")
    (root / "session.json").write_text('{"cookies": []}', encoding="utf-8")
    scratch_paths = []

    def collect(scratch, use_existing, deadline):
        scratch_paths.append(scratch)
        assert scratch != root and use_existing is existing
        assert (scratch / "session.json").read_bytes() == (root / "session.json").read_bytes()
        # Simulate collector writes in its ephemeral directory.
        (scratch / "last-collected.json").write_text(json.dumps(collected([notice])), encoding="utf-8")
        return collected([notice])

    monkeypatch.setattr(sync, "_collected", collect)
    desired = {**decision, "events": [event, {**event, "date": "2026-10-21"}]}
    kingo_transport[1].append((200, envelope({"7:11": desired})))
    writes = [Mock(side_effect=AssertionError("persistent writes disabled")) for _ in range(3)]
    monkeypatch.setattr(sync, "write", writes[0])
    monkeypatch.setattr(cal_extract, "write", writes[1])
    monkeypatch.setattr(cal_google, "_save", writes[2])
    auth = Mock(side_effect=AssertionError("dry run must not authenticate"))
    monkeypatch.setattr(cal_google.CalendarClient, "check_auth", auth)
    before = {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in isolated_home.rglob("*") if p.is_file()}
    judge_spy = Mock(wraps=sync.judge)
    monkeypatch.setattr(sync, "judge", judge_spy)
    assert sync.run(existing=existing, dry_run=True) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["dry_run"] is True and output["calendar_id"] == "calendar-id"
    assert output["notices_seen"] == 1 and output["failures"] == []
    assert output["decisions"] == {"7:11": desired}
    assert [item["action"] for item in output["plan"]] == (["update", "create"] if existing else ["delete", "update", "create"])
    assert judge_spy.call_args.kwargs["write_state"] is False
    for write in writes:
        write.assert_not_called()
    auth.assert_not_called()
    after = {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in isolated_home.rglob("*") if p.is_file()}
    assert after == before  # Includes absence of cache, attempt logs, and JSONL.
    assert all(not path.exists() for path in scratch_paths)
    assert len(kingo_transport[0]) == 1
    assert kingo_transport[0][0][1].startswith("http://127.0.0.1:8000/")


def test_auth_failure_exits_before_collection_or_judgment(monkeypatch):
    auth = Mock(side_effect=cal_google.CalendarAuthError())
    collection, judge = Mock(), Mock()
    monkeypatch.setattr(cal_google.CalendarClient, "check_auth", auth)
    monkeypatch.setattr(sync, "_collected", collection)
    monkeypatch.setattr(sync, "judge", judge)
    with pytest.raises(cal_google.CalendarAuthError):
        sync.run()
    collection.assert_not_called()
    judge.assert_not_called()


@pytest.mark.parametrize("failure", ["nonzero", "unchanged", "gaps", "incomplete", "wrong-status", "stale", "items-shape"])
def test_failed_fresh_collection_does_not_reach_judge_or_delete(
    isolated_home, oauth_files, http_transport, event, monkeypatch, failure,
):
    path = save_state(isolated_home, state_with_events(event))
    original = path.read_bytes()
    snapshot = isolated_home / "state/icampus/last-collected.json"
    previous = collected([])
    previous["checked_at"] = "2000-01-01T00:00:00+09:00"
    snapshot.write_text(json.dumps(previous), encoding="utf-8")

    def collector(*args, **kwargs):
        fresh = collected([])
        if failure == "nonzero":
            return SimpleNamespace(returncode=1)
        if failure == "unchanged":
            return SimpleNamespace(returncode=0)
        if failure == "gaps":
            fresh["gaps"] = ["missing course"]
        elif failure == "incomplete":
            fresh["incomplete_sections"] = ["announcements"]
        elif failure == "wrong-status":
            fresh["status"] = "failed"
        elif failure == "stale":
            fresh["checked_at"] = "2001-01-01T00:00:00+09:00"
        elif failure == "items-shape":
            fresh["items"] = {}
        snapshot.write_text(json.dumps(fresh), encoding="utf-8")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(sync.subprocess, "run", collector)
    judge = Mock()
    monkeypatch.setattr(sync, "judge", judge)
    http_transport[1].append((200, {}))
    with pytest.raises(cal_google.CalendarError):
        sync.run()
    judge.assert_not_called()
    assert path.read_bytes() == original
    assert [call[0] for call in http_transport[0]] == ["GET"]


def test_successful_fresh_collection_requires_new_snapshot(isolated_home, monkeypatch):
    root = isolated_home / "state/icampus"
    root.mkdir(parents=True)
    snapshot = root / "last-collected.json"
    snapshot.write_text(json.dumps({"checked_at": "2000-01-01T00:00:00+09:00"}), encoding="utf-8")
    expected = collected([])

    def collector(command, **kwargs):
        assert "--root" in command and command[command.index("--root") + 1] == str(root)
        assert kwargs["capture_output"] is True
        snapshot.write_text(json.dumps(expected), encoding="utf-8")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(sync.subprocess, "run", collector)
    assert sync._collected(root, False, sync.time.monotonic() + 60) == expected


@pytest.mark.parametrize("order,actions,ids", [
    ([2, 0, 1], ["update", "update", "update"], ["old-2", "old-0", "old-1"]),
    ([0, 3, 1, 2], ["update", "create", "update", "update"], ["old-0", "old-1", "old-2"]),
    ([0, 2], ["update", "update", "delete"], ["old-0", "old-2", "old-1"]),
    ([3], ["create", "delete", "delete", "delete"], ["old-0", "old-1", "old-2"]),
])
def test_signature_matching_in_preview_and_live_run(
    isolated_home, oauth_files, http_transport, notice, event, monkeypatch, capsys,
    order, actions, ids,
):
    events = [{**event, "date": "2026-10-" + str(20 + i)} for i in range(4)]
    state = state_with_events(event, 3)
    for record, extracted in zip(state["events"]["7:11"]["calendar_events"], events):
        record["extracted"] = extracted
    path = save_state(isolated_home, state)
    desired = [{**events[i], "description": "new explanation"} for i in order]
    decisions = {"7:11": {"has_event": True, "events": desired, "reason": "날짜 명시"}}
    before = copy.deepcopy((state, decisions))
    plan = sync._plan({"7:11": notice}, [], decisions, state, allow_deletions=True)
    assert [item["action"] for item in plan] == actions
    assert [item["event_id"] for item in plan if "event_id" in item] == ids
    assert (state, decisions) == before
    monkeypatch.setattr(sync, "_collected", lambda *args: collected([notice]))
    monkeypatch.setattr(sync, "judge", Mock(return_value=decisions))
    calls, responses = http_transport
    responses.append((200, {}))
    expected_saved_ids = []
    for index, item in enumerate(plan):
        if item["action"] == "delete":
            responses.append((204, {}))
        else:
            event_id = item.get("event_id", "created-" + str(index))
            expected_saved_ids.append(event_id)
            responses.append((200, {"id": event_id}))
    assert sync.run(existing=False) == 0
    assert json.loads(capsys.readouterr().out)["failures"] == []
    mutations = calls[1:]
    assert [call[0] for call in mutations] == [
        {"update": "PATCH", "create": "POST", "delete": "DELETE"}[action] for action in actions]
    assert [call[1].rsplit("/", 1)[1] for call in mutations if call[0] != "POST"] == ids
    for call, item in zip(mutations, plan):
        if "event" in item:
            assert call[2]["json"] == item["event"]
    saved = json.loads(path.read_text())["events"]["7:11"]
    assert [record["event_id"] for record in saved["calendar_events"]] == expected_saved_ids
    assert [record["extracted"] for record in saved["calendar_events"]] == desired
    assert saved["pending"] is False


def test_signature_normalizes_summary_and_uses_calendar_boundaries(notice, event):
    state = state_with_events(event, 1)
    state["events"]["7:11"]["calendar_events"][0]["extracted"]["title"] = "[운영체제] Café EXAM"
    desired = {**event, "title": "  [운영체제]\tCafe\u0301 exam\n", "end_date": event["date"],
               "description": "different explanation"}
    plan = sync._plan({"7:11": notice}, [], {"7:11": {"events": [desired]}}, state)
    assert plan[0]["action"] == "update" and plan[0]["event_id"] == "old-0"
    assert plan[0]["signature"][1:] == ("2026-10-20", "2026-10-21", True)


@pytest.mark.parametrize("changes", [
    {"title": "[운영체제] 과제"}, {"date": "2026-10-21"}, {"end_date": "2026-10-21"},
    {"time": "10:00", "all_day": False},
])
def test_different_signature_never_updates_by_position(notice, event, changes):
    state = state_with_events(event, 1)
    decisions = {"7:11": {"events": [{**event, **changes}]}}
    plan = sync._plan({"7:11": notice}, [], decisions, state, allow_deletions=True)
    assert [item["action"] for item in plan] == ["create", "delete"]
    assert plan[1]["event_id"] == "old-0"


def test_duplicate_signature_tiebreak_does_not_consume_other_event(notice, event):
    other = {**event, "date": "2026-10-21"}
    state = state_with_events(event, 3)
    state["events"]["7:11"]["calendar_events"][1]["extracted"] = other
    desired = [other, {**event, "description": "duplicate one"},
               {**event, "description": "duplicate two"}]
    plan = sync._plan({"7:11": notice}, [], {"7:11": {"events": desired}}, state)
    assert [item["event_id"] for item in plan] == ["old-1", "old-0", "old-2"]


def test_legacy_missing_extraction_is_unmatched(notice, event):
    state = {"calendar_id": "cal", "events": {"7:11": {"event_id": "legacy", "extracted": {}}}}
    plan = sync._plan({"7:11": notice}, [], {"7:11": {"events": [event]}}, state, allow_deletions=True)
    assert [item["action"] for item in plan] == ["create", "delete"]


@pytest.mark.parametrize("existing,bad_input", [(True, False), (False, True)])
@pytest.mark.parametrize("replacement", [False, True])
def test_unmatched_event_deletion_is_deferred_until_safe_fresh_run(
    isolated_home, oauth_files, http_transport, notice, event, monkeypatch, capsys,
    existing, bad_input, replacement,
):
    path = save_state(isolated_home, state_with_events(event, 1))
    desired = [{**event, "date": "2026-10-21"}] if replacement else []
    decision = {"events": desired, "has_event": bool(desired), "reason": "변경 공지"}
    collection = Mock(return_value=collected([notice] + (["bad"] if bad_input else [])))
    monkeypatch.setattr(sync, "_collected", collection)
    judge = Mock(return_value={"7:11": decision})
    monkeypatch.setattr(sync, "judge", judge)
    calls, responses = http_transport
    # Preview and executor must agree about the deletion gate.
    assert sync.run(existing=existing, dry_run=True) == 0
    preview = json.loads(capsys.readouterr().out)
    assert [item["action"] for item in preview["plan"]] == (["create"] if replacement else [])
    responses.append((200, {}))
    if replacement:
        responses.append((200, {"id": "new-id"}))
    assert sync.run(existing=existing) == 0
    capsys.readouterr()
    assert all(call[0] != "DELETE" for call in calls)
    saved = json.loads(path.read_text())["events"]["7:11"]
    assert saved["pending"] is True and saved["notice_updated_at"] == "v1"
    assert [record["event_id"] for record in saved["calendar_events"]] == (
        ["new-id", "old-0"] if replacement else ["old-0"])
    collection.return_value = collected([notice])
    responses.append((200, {}))
    if replacement:
        responses.append((200, {"id": "new-id"}))
    responses.append((204, {}))
    assert sync.run(existing=False) == 0
    assert json.loads(capsys.readouterr().out)["failures"] == []
    assert [call[1].rsplit("/", 1)[1] for call in calls if call[0] == "DELETE"] == ["old-0"]
    assert sum(call[0] == "POST" for call in calls) == int(replacement)
    saved = json.loads(path.read_text())["events"]["7:11"]
    assert saved["pending"] is False and saved["content_hash"] == sync._content_hash(notice)


@pytest.mark.parametrize("field,value", [("title", "새 시험 안내"), ("body", "2026-10-20 시험 장소 변경")])
def test_content_edit_without_timestamp_bump_is_processed_once(
    isolated_home, oauth_files, http_transport, notice, event, decision, monkeypatch, capsys, field, value,
):
    state = state_with_events(event, 1)
    state["events"]["7:11"].update(notice_updated_at=notice["updated_at"],
                                   content_hash=sync._content_hash(notice))
    path = save_state(isolated_home, state)
    edited = {**notice, field: value}
    monkeypatch.setattr(sync, "_collected", lambda *args: collected([edited]))
    judge = Mock(return_value={"7:11": decision})
    monkeypatch.setattr(sync, "judge", judge)
    http_transport[1].extend([(200, {}), (200, {"id": "old-0"})])
    assert sync.run(existing=True) == 0
    assert json.loads(capsys.readouterr().out)["updated"] == 1
    assert judge.call_args.args[0] == [edited]
    saved = json.loads(path.read_text())["events"]["7:11"]
    assert saved["content_hash"] == sync._content_hash(edited)
    assert saved["notice_updated_at"] == notice["updated_at"]
    judge.return_value = {}
    http_transport[1].append((200, {}))
    assert sync.run(existing=True) == 0
    assert json.loads(capsys.readouterr().out)["skipped"] == 1
    assert judge.call_args.args[0] == []


@pytest.mark.parametrize("legacy_hash", ["missing", None, ""])
@pytest.mark.parametrize("dry_run", [False, True])
def test_hash_migration_backfills_without_replanning(
    isolated_home, oauth_files, http_transport, notice, event, monkeypatch, capsys, legacy_hash, dry_run,
):
    state = state_with_events(event, 1)
    state["events"]["7:11"]["notice_updated_at"] = notice["updated_at"]
    if legacy_hash != "missing":
        state["events"]["7:11"]["content_hash"] = legacy_hash
    path = save_state(isolated_home, state)
    original = path.read_bytes()
    monkeypatch.setattr(sync, "_collected", lambda *args: collected([notice]))
    judge = Mock(return_value={})
    monkeypatch.setattr(sync, "judge", judge)
    if not dry_run:
        http_transport[1].append((200, {}))
    assert sync.run(existing=True, dry_run=dry_run) == 0
    output = json.loads(capsys.readouterr().out)
    assert judge.call_args.args[0] == []
    if dry_run:
        assert output["plan"] == [] and path.read_bytes() == original
        assert http_transport[0] == []
    else:
        assert output["skipped"] == 1
        saved = json.loads(path.read_text())["events"]["7:11"]
        assert saved == {**state["events"]["7:11"], "content_hash": sync._content_hash(notice)}
        assert [call[0] for call in http_transport[0]] == ["GET"]


def test_content_hash_normalization_full_body_and_field_boundaries(notice):
    source = {**notice, "title": "Café exam", "body": "First line\nSecond line"}
    equivalent = {**source, "title": "\tCafe\u0301  exam ", "body": "<p>First line</p><p>Second  line</p>"}
    assert sync._content_hash(source) == sync._content_hash(equivalent)
    assert sync._content_hash({"title": "a", "body": "bc"}) != sync._content_hash({"title": "ab", "body": "c"})
    long_body = "a" * (cal_extract.MAX_BODY_CHARS + 1)
    assert sync._content_hash({**notice, "body": long_body + "x"}) != sync._content_hash({**notice, "body": long_body + "y"})
    assert sync._content_hash({"description": "body"}) == sync._content_hash({"body": "body"})


def test_hash_mismatch_dry_run_does_not_checkpoint_or_write_cache(
    isolated_home, kingo_transport, notice, event, decision, monkeypatch, capsys,
):
    state = state_with_events(event, 1)
    old_hash = sync._content_hash({**notice, "body": "old body"})
    state["events"]["7:11"].update(notice_updated_at=notice["updated_at"], content_hash=old_hash)
    save_state(isolated_home, state)
    monkeypatch.setattr(sync, "_collected", lambda *args: collected([notice]))
    kingo_transport[1].append((200, envelope({"7:11": decision})))
    before = {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in isolated_home.rglob("*") if p.is_file()}
    assert sync.run(existing=True, dry_run=True) == 0
    output = json.loads(capsys.readouterr().out)
    assert [item["action"] for item in output["plan"]] == ["update"]
    after = {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in isolated_home.rglob("*") if p.is_file()}
    assert after == before
    assert len(kingo_transport[0]) == 1


def test_partial_hash_change_keeps_old_hash_and_retries_by_signature(
    isolated_home, oauth_files, http_transport, notice, event, monkeypatch, capsys,
):
    other = {**event, "date": "2026-10-21"}
    state = state_with_events(event, 2)
    state["events"]["7:11"]["calendar_events"][1]["extracted"] = other
    old_hash = sync._content_hash({**notice, "body": "old body"})
    state["events"]["7:11"].update(notice_updated_at=notice["updated_at"], content_hash=old_hash)
    path = save_state(isolated_home, state)
    monkeypatch.setattr(sync, "_collected", lambda *args: collected([notice]))
    desired = [{**other, "description": "changed"}, {**event, "description": "changed"}]
    judge = Mock(return_value={"7:11": {"events": desired, "reason": "날짜 명시", "has_event": True}})
    monkeypatch.setattr(sync, "judge", judge)
    calls, responses = http_transport
    responses.extend([(200, {}), (200, {"id": "old-1"}), (503, {})])
    assert sync.run(existing=True) == 0
    assert json.loads(capsys.readouterr().out)["failures"]
    saved = json.loads(path.read_text())["events"]["7:11"]
    assert saved["pending"] is True and saved["content_hash"] == old_hash
    assert [call[1].rsplit("/", 1)[1] for call in calls if call[0] == "PATCH"] == ["old-1", "old-0"]
    responses.extend([(200, {}), (200, {"id": "old-1"}), (200, {"id": "old-0"})])
    assert sync.run(existing=True) == 0
    assert json.loads(capsys.readouterr().out)["failures"] == []
    saved = json.loads(path.read_text())["events"]["7:11"]
    assert saved["pending"] is False and saved["content_hash"] == sync._content_hash(notice)
    assert [record["event_id"] for record in saved["calendar_events"]] == ["old-1", "old-0"]
    assert all(call[0] != "POST" for call in calls)


@pytest.mark.parametrize("change", [{"time": "11:00"}, {"end_date": "2026-10-21"}])
def test_timed_signature_distinguishes_start_and_end(event, change):
    timed = {**event, "all_day": False, "time": "10:00"}
    assert sync._signature(timed) == (
        event["title"].casefold(), "2026-10-20T10:00:00+09:00", "2026-10-20T11:00:00+09:00", False)
    assert sync._signature(timed) != sync._signature({**timed, **change})


@pytest.mark.parametrize("failure", ["create", "delete"])
def test_partial_insertion_preserves_unmatched_records_and_retry_survives_reorder(
    isolated_home, oauth_files, http_transport, notice, event, monkeypatch, capsys, failure,
):
    events = [{**event, "date": "2026-10-" + str(20 + i)} for i in range(4)]
    state = state_with_events(event, 3)
    for record, extracted in zip(state["events"]["7:11"]["calendar_events"], events):
        record["extracted"] = extracted
    path = save_state(isolated_home, state)
    monkeypatch.setattr(sync, "_collected", lambda *args: collected([notice]))
    decision = {"has_event": True, "events": [events[2], events[3], events[0]], "reason": "날짜 명시"}
    judge = Mock(return_value={"7:11": decision})
    monkeypatch.setattr(sync, "judge", judge)
    calls, responses = http_transport
    responses.extend([(200, {}), (200, {"id": "old-2"})])
    if failure == "delete":
        responses.extend([(200, {"id": "new-id"}), (200, {"id": "old-0"})])
    responses.append((503, {}))
    assert sync.run(existing=False) == 0
    assert json.loads(capsys.readouterr().out)["failures"]
    saved = json.loads(path.read_text())["events"]["7:11"]
    assert saved["pending"] is True
    assert {row["event_id"] for row in saved["calendar_events"]} == (
        {"old-0", "old-1", "old-2", "new-id"} if failure == "delete" else {"old-0", "old-1", "old-2"})
    # Reorder again before retry. A successful insert must be matched by its
    # signature, even though its original create index has changed.
    judge.return_value = {"7:11": {**decision, "events": [events[0], events[2], events[3]]}}
    first_run_call_count = len(calls)
    responses.extend([(200, {}), (200, {"id": "old-0"}), (200, {"id": "old-2"}),
                      (200, {"id": "new-id"}), (204, {})])
    assert sync.run(existing=False) == 0
    assert json.loads(capsys.readouterr().out)["failures"] == []
    retry = calls[first_run_call_count + 1:]
    assert [call[0] for call in retry] == ["PATCH", "PATCH", "PATCH" if failure == "delete" else "POST", "DELETE"]
    assert retry[-1][1].endswith("/old-1")
    saved = json.loads(path.read_text())["events"]["7:11"]
    assert saved["pending"] is False
    assert [row["event_id"] for row in saved["calendar_events"]] == ["old-0", "old-2", "new-id"]
