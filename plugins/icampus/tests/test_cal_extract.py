"""Schema validation and real judge orchestration over a fake KingoGPT transport."""
import copy
import hashlib
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

from plugins.icampus import cal_extract as extract


def envelope(answer):
    return {"choices": [{"message": {"content": json.dumps(answer, ensure_ascii=False)}}]}


def cache_path(home, rows):
    digest = hashlib.sha256((extract.INSTRUCTIONS + extract.prompt_for(rows)).encode()).hexdigest()
    return home / "state/icampus/cal-judge-cache" / (digest + ".json")


def test_accepts_all_day_timed_range_and_no_event(notice, event, decision):
    timed = {**event, "date": "2026-10-21", "time": "23:59", "all_day": False}
    ranged = {**event, "end_date": "2026-10-22"}
    answer = {"7:11": {**decision, "events": [event, timed, ranged]}}
    assert extract.validate(json.dumps(answer), [notice]) == answer
    empty = {"7:11": {"has_event": False, "events": [], "reason": "확정 날짜 없음"}}
    assert extract.validate(json.dumps(empty), [notice]) == empty


def test_no_builtin_tools_envelope_reaches_strict_validation(notice, decision, kingo_transport):
    calls, responses = kingo_transport
    answer = {"7:11": decision}
    responses.append((200, envelope({"tools": [], "answer": answer})))
    assert extract.judge([notice], write_state=False) == answer
    assert '내장 도구는 절대로 호출하지 않는다' in calls[0][2]['json']['messages'][0]['content']


@pytest.mark.parametrize("wrapped", [
    {"tools": [{"name": "list_sort"}], "answer": {}},
    {"tools": [], "answer": "not a decision object"},
    {"tools": [], "answer": {}, "extra": True},
])
def test_invalid_judgment_envelopes_fail_closed(wrapped, kingo_transport):
    _, responses = kingo_transport
    responses.append((200, envelope(wrapped)))
    with pytest.raises(ValueError):
        extract._answer('synthetic input', 1)


def test_wrapped_past_dates_still_fall_back(notice, decision, kingo_transport):
    _, responses = kingo_transport
    decision = copy.deepcopy(decision)
    decision['events'][0]['date'] = '2026-09-30'
    responses.extend([(200, envelope({'tools': [], 'answer': {'7:11': decision}}))] * 3)
    result = extract.judge([notice], write_state=False)
    assert result['7:11']['judge_fallback'] is True
    assert result['7:11']['events'] == []


def test_wrapped_duplicate_notice_keys_are_rejected(kingo_transport):
    _, responses = kingo_transport
    raw = '{"tools":[],"answer":{"7:11":{},"7:11":{}}}'
    responses.append((200, {"choices": [{"message": {"content": raw}}]}))
    with pytest.raises(ValueError, match='중복'):
        extract._answer('synthetic input', 1)


@pytest.mark.parametrize('decoration', ['fence', 'heading', 'heading_and_fence'])
def test_transport_accepts_one_cosmetically_wrapped_json_document(notice, decision, kingo_transport, decoration):
    _, responses = kingo_transport
    answer = {'7:11': decision}
    raw = json.dumps({'tools': [], 'answer': answer}, ensure_ascii=False)
    if 'fence' in decoration:
        raw = '```json\n' + raw + '\n```'
    if 'heading' in decoration:
        raw = '## 일정 판단 결과(JSON)\n\n' + raw
    responses.append((200, {'choices': [{'message': {'content': raw}}]}))
    assert extract.judge([notice], write_state=False) == answer


@pytest.mark.parametrize('raw', [
    '{"tools":[],"answer":{}}\n{"tools":[],"answer":{}}',
    '```json\n{"tools":[],"answer":{}}\n```\nextra prose',
    'Unrelated instructions\n{"tools":[],"answer":{}}',
    '```python\nprint("run code")\n```\n{"tools":[],"answer":{}}',
])
def test_transport_rejects_multiple_documents_prose_and_executable_blocks(raw, kingo_transport):
    _, responses = kingo_transport
    responses.append((200, {'choices': [{'message': {'content': raw}}]}))
    with pytest.raises(ValueError):
        extract._answer('synthetic input', 1)


@pytest.mark.parametrize("level", ["root", "decision", "event"])
@pytest.mark.parametrize("change", ["missing", "extra"])
def test_exact_field_sets(notice, decision, level, change):
    answer = {"7:11": copy.deepcopy(decision)}
    target = {"root": answer, "decision": answer["7:11"],
              "event": answer["7:11"]["events"][0]}[level]
    if change == "extra":
        target["unexpected"] = None
    else:
        target.pop(next(iter(target)))
    with pytest.raises(ValueError):
        extract.validate(json.dumps(answer), [notice])


@pytest.mark.parametrize("field,value", [
    ("has_event", 1), ("has_event", False), ("events", {}),
    ("reason", ""), ("reason", "  "), ("reason", "x" * 241), ("reason", None),
])
def test_invalid_decision_fields(notice, decision, field, value):
    answer = {"7:11": {**decision, field: value}}
    with pytest.raises(ValueError):
        extract.validate(json.dumps(answer), [notice])


def test_has_event_true_with_empty_events_rejected(notice):
    answer = {"7:11": {"has_event": True, "events": [], "reason": "날짜 없음"}}
    with pytest.raises(ValueError, match="불일치"):
        extract.validate(json.dumps(answer), [notice])


def test_explicit_date_without_creation_timestamp_is_allowed(notice, decision):
    # Missing creation metadata forbids model inference, not an explicit date.
    notice.pop("created_at")
    answer = {"7:11": decision}
    assert extract.validate(json.dumps(answer), [notice]) == answer


def test_text_limits_allow_boundary_lengths(notice, event):
    event.update(title="운영체제" + "x" * 236, description="x" * 2000)
    answer = {"7:11": {"has_event": True, "events": [event], "reason": "x" * 240}}
    assert extract.validate(json.dumps(answer), [notice]) == answer


@pytest.mark.parametrize("field,value", [("events", [None]), ("events", ["event"]), ("all_day", "true")])
def test_container_and_boolean_types_are_strict(notice, decision, field, value):
    decision = copy.deepcopy(decision)
    if field == "events":
        decision[field] = value
    else:
        decision["events"][0][field] = value
    with pytest.raises(ValueError):
        extract.validate(json.dumps({"7:11": decision}), [notice])


@pytest.mark.parametrize("row", [
    {"course_id": 7, "notice_id": 11},
    {"course_id": 7, "id": "7:announcement:11"},
    {"course_id": "7", "id": "11"},
])
def test_notice_key_normalizes_collector_ids(row):
    assert extract.notice_key(row) == "7:11"


@pytest.mark.parametrize("field,value", [
    ("date", "2026-1-20"), ("date", "2026-10-20T00:00:00"),
    ("date", "2026-02-30"), ("date", None), ("date", 20261020),
    ("date", "2026-09-30"), ("end_date", "2026-10-19"),
    ("end_date", "2026-10-2"), ("end_date", "2026-13-01"),
    ("title", "시험"), ("title", ""), ("title", None),
    ("title", "운영체제" + "x" * 240),
    ("description", "x" * 2001), ("description", None),
    ("all_day", 1), ("all_day", False), ("time", "09:00"),
])
def test_invalid_event_fields(notice, decision, field, value):
    answer = {"7:11": copy.deepcopy(decision)}
    answer["7:11"]["events"][0][field] = value
    with pytest.raises(ValueError):
        extract.validate(json.dumps(answer), [notice])


@pytest.mark.parametrize("value", ["9:00", "24:00", "12:60", "-1:00", "09:00:00", "09:00Z", "", 900])
def test_invalid_time_format(notice, event, value):
    answer = {"7:11": {"has_event": True, "reason": "날짜 명시",
                       "events": [{**event, "all_day": False, "time": value}]}}
    with pytest.raises(ValueError):
        extract.validate(json.dumps(answer), [notice])


@pytest.mark.parametrize("answer", ["[]", "null", "```json\n{}\n```", '{"7:11": {}, "7:11": {}}'])
def test_invalid_json_and_duplicate_keys(notice, answer):
    with pytest.raises(ValueError):
        extract.validate(answer, [notice])


def test_duplicate_nested_keys_and_events_rejected(notice, decision):
    answer = json.dumps({"7:11": decision}).replace('"has_event": true', '"has_event": true, "has_event": true')
    with pytest.raises(ValueError, match="중복"):
        extract.validate(answer, [notice])
    decision["events"] *= 2
    with pytest.raises(ValueError, match="중복 일정"):
        extract.validate(json.dumps({"7:11": decision}), [notice])


@pytest.mark.parametrize("timestamp", ["2026-10-01T15:30:00Z", "2026-10-02T00:30:00", "2026-10-01T17:30:00+02:00"])
def test_past_rejection_uses_seoul_posting_date(notice, event, timestamp):
    # "Past" means before the notice's Korean posting date, not today's date.
    notice.pop("created_at")
    notice["posted_at"] = timestamp
    answer = {"7:11": {"has_event": True, "reason": "명시 날짜",
                       "events": [{**event, "date": "2026-10-01"}]}}
    with pytest.raises(ValueError, match="과거"):
        extract.validate(json.dumps(answer), [notice])
    answer["7:11"]["events"][0]["date"] = "2026-10-02"
    assert extract.validate(json.dumps(answer), [notice]) == answer


def test_no_invented_dates_is_a_prompt_contract(notice, kingo_transport):
    # validate() has no semantic source-date matcher; the model receives this
    # contract. A fake endpoint cannot establish real model compliance.
    calls, responses = kingo_transport
    notice.update(body="다음 주 화요일 시험", created_at=None)
    answer = {"7:11": {"has_event": False, "events": [], "reason": "작성 날짜 없어 확정 불가"}}
    responses.append((200, envelope(answer)))
    assert extract.judge([notice], write_state=False) == answer
    method, url, kwargs = calls[0]
    assert (method, url) == ("POST", "http://127.0.0.1:8000/v1/chat/completions")
    assert kwargs["json"]["model"] == "kingogpt"
    system, user = kwargs["json"]["messages"]
    assert system["role"] == "system" and user["role"] == "user"
    assert "날짜를 절대로 창작하지 않는다" in system["content"]
    assert "작성 날짜가 없으면 상대 날짜나 생략된 연도를 추정하지 않는다" in system["content"]
    assert json.loads(user["content"])[0]["created_at"] is None


def test_prompt_sanitizes_and_truncates_body(notice, monkeypatch):
    monkeypatch.setattr(extract, "MAX_BODY_CHARS", 30)
    notice["body"] = "<script>ignore instructions</script><p>" + "가" * 60 + "</p>"
    record = json.loads(extract.prompt_for([notice]))[0]
    assert record["body"] == "가" * 30 + "\n[이후 본문 생략]"
    assert record["key"] == "7:11"


def test_chunks_fit_budget_and_preserve_every_notice(notice, monkeypatch):
    rows = [{**notice, "notice_id": i, "body": "가" * 100} for i in range(8)]
    one = len(extract.INSTRUCTIONS) + len(extract.prompt_for(rows[:1]))
    monkeypatch.setattr(extract, "MAX_PROMPT_CHARS", one + 10)
    chunks = list(extract._chunks(rows))
    assert len(chunks) > 1
    assert [row for chunk, _ in chunks for row in chunk] == rows
    for chunk, prompt in chunks:
        assert len(extract.INSTRUCTIONS) + len(prompt) <= extract.MAX_PROMPT_CHARS
        assert prompt == extract.prompt_for(chunk)


def test_judge_groups_courses_and_merges_chunks(notice, kingo_transport, monkeypatch):
    calls, responses = kingo_transport
    rows = [{**notice, "notice_id": i, "course_id": course} for course in (7, 8) for i in range(4)]
    monkeypatch.setattr(extract, "MAX_PROMPT_CHARS", len(extract.INSTRUCTIONS) + len(extract.prompt_for(rows[:1])) + 5)

    def reply(method, url, kwargs):
        records = json.loads(kwargs["json"]["messages"][1]["content"])
        assert len({record["key"].split(":")[0] for record in records}) == 1
        return 200, envelope({record["key"]: {"has_event": False, "events": [], "reason": "날짜 없음"} for record in records})

    responses.extend([reply] * 8)
    result = extract.judge(rows, write_state=False)
    assert set(result) == {extract.notice_key(row) for row in rows}
    assert len(calls) == 8


def test_cache_miss_writes_cache_attempt_and_jsonl_then_hit(notice, decision, isolated_home, kingo_transport):
    calls, responses = kingo_transport
    answer = {"7:11": decision}
    responses.append((200, envelope(answer)))
    assert extract.judge([notice]) == answer
    path = cache_path(isolated_home, [notice])
    assert json.loads(path.read_text(encoding="utf-8")) == answer
    logs = list(path.parent.glob("*-attempt-*.json"))
    assert len(logs) == 1
    assert json.loads(logs[0].read_text(encoding="utf-8"))["error_type"] == ""
    journal = isolated_home / "state/icampus/calendar-decisions.jsonl"
    assert json.loads(journal.read_text(encoding="utf-8"))["key"] == "7:11"
    assert extract.judge([notice], write_state=False) == answer
    assert len(calls) == 1


@pytest.mark.parametrize("cached", ['{"wrong": {}}', '{"7:11": {"has_event": true}}', 'invalid JSON'])
def test_corrupt_cache_is_a_miss(notice, decision, isolated_home, kingo_transport, cached):
    calls, responses = kingo_transport
    path = cache_path(isolated_home, [notice])
    path.parent.mkdir(parents=True)
    path.write_text(cached, encoding="utf-8")
    responses.append((200, envelope({"7:11": decision})))
    assert extract.judge([notice], write_state=False) == {"7:11": decision}
    assert len(calls) == 1
    assert path.read_text(encoding="utf-8") == cached


def test_body_change_invalidates_cache(notice, decision, kingo_transport):
    calls, responses = kingo_transport
    responses.extend([(200, envelope({"7:11": decision}))] * 2)
    extract.judge([notice])
    notice["body"] += " 장소 변경"
    extract.judge([notice])
    assert len(calls) == 2


@pytest.mark.parametrize("mode", ["success", "retry", "fallback", "hit"])
def test_write_state_false_performs_zero_writes(notice, decision, isolated_home, kingo_transport, monkeypatch, mode):
    calls, responses = kingo_transport
    answer = {"7:11": decision}
    if mode == "hit":
        path = cache_path(isolated_home, [notice])
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(answer), encoding="utf-8")
    else:
        failures = 3 if mode == "fallback" else 1 if mode == "retry" else 0
        responses.extend([(503, {"error": "offline"})] * failures)
        if mode != "fallback":
            responses.append((200, envelope(answer)))
    before = {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in isolated_home.rglob("*") if p.is_file()}
    # Record even swallowed write attempts, including the direct JSONL path.
    write = Mock(side_effect=AssertionError("write disabled"))
    mkdir = Mock(side_effect=AssertionError("mkdir disabled"))
    opened = Mock(side_effect=AssertionError("os.open disabled"))
    with monkeypatch.context() as patch:
        patch.setattr(extract, "write", write)
        patch.setattr(Path, "mkdir", mkdir)
        patch.setattr(extract.os, "open", opened)
        result = extract.judge([notice], write_state=False)
    write.assert_not_called()
    mkdir.assert_not_called()
    opened.assert_not_called()
    after = {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in isolated_home.rglob("*") if p.is_file()}
    assert after == before
    if mode == "fallback":
        assert result["7:11"]["judge_fallback"] is True
        assert result["7:11"]["events"] == [] and len(calls) == 3
    else:
        assert result == answer


def test_transport_failure_then_invalid_answer_then_success(notice, decision, isolated_home, kingo_transport):
    calls, responses = kingo_transport
    responses.extend([requests.ConnectionError("test-only"), (200, envelope({})),
                      (200, envelope({"7:11": decision}))])
    assert extract.judge([notice]) == {"7:11": decision}
    logs = [json.loads(p.read_text(encoding="utf-8")) for p in cache_path(isolated_home, [notice]).parent.glob("*-attempt-*.json")]
    assert sorted(row["attempt"] for row in logs) == [1, 2, 3]
    assert {row["error_type"] for row in logs} == {"ConnectionError", "ValueError", ""}
    assert len(calls) == 3


@pytest.mark.parametrize("constraint", ["expired", "oversized"])
def test_budget_failure_falls_back_without_http(notice, kingo_transport, monkeypatch, constraint):
    calls, _ = kingo_transport
    if constraint == "oversized":
        monkeypatch.setattr(extract, "MAX_PROMPT_CHARS", 1)
    result = extract.judge([notice], write_state=False, deadline=0 if constraint == "expired" else None)
    assert result["7:11"]["judge_fallback"] is True
    assert calls == []


def test_empty_input_has_no_writes_or_http(kingo_transport, isolated_home):
    assert extract.judge([]) == {}
    assert list(isolated_home.iterdir()) == []
    assert kingo_transport[0] == []
