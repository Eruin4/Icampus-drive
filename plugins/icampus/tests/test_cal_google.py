"""OAuth, REST retries, and event conversion with Session.request mocked."""
import base64
import hashlib
import json
import re
from urllib.parse import parse_qs, urlencode, urlsplit
from unittest.mock import Mock

import pytest
import requests

from plugins.icampus import cal_google as google


@pytest.mark.parametrize("start,end,exclusive", [
    ("2026-10-20", None, "2026-10-21"),
    ("2026-10-20", "2026-10-22", "2026-10-23"),
    ("2026-12-31", None, "2027-01-01"),
    ("2028-02-28", "2028-02-29", "2028-03-01"),
])
def test_all_day_exclusive_end(event, start, end, exclusive):
    body = google.event_body({**event, "date": start, "end_date": end})
    assert body == {"summary": event["title"], "description": event["description"],
                    "start": {"date": start}, "end": {"date": exclusive}}


@pytest.mark.parametrize("date,time,end_date,end", [
    ("2026-10-20", "09:30", None, "2026-10-20T10:30:00+09:00"),
    ("2026-12-31", "23:30", None, "2027-01-01T00:30:00+09:00"),
    ("2026-10-20", "23:30", "2026-10-22", "2026-10-23T00:30:00+09:00"),
])
def test_timed_display_hour_timezone_and_note(event, date, time, end_date, end):
    # A timed range applies the display hour to the last inclusive date.
    body = google.event_body({**event, "date": date, "time": time,
                              "end_date": end_date, "all_day": False, "google_id": "abc123"})
    assert body["start"] == {"dateTime": date + "T" + time + ":00+09:00", "timeZone": "Asia/Seoul"}
    assert body["end"] == {"dateTime": end, "timeZone": "Asia/Seoul"}
    assert body["description"] == event["description"] + "\n종료 시각 미확인: 캘린더 표시용 1시간을 적용했습니다."
    assert body["id"] == "abc123"
    assert "google_id" not in event


def test_reversed_date_range_rejected(event):
    with pytest.raises(google.CalendarError, match="종료 날짜"):
        google.event_body({**event, "end_date": "2026-10-19"})


def test_oauth_url_state_and_pkce(oauth_files, isolated_home, http_transport):
    url = google.auth_url()
    parsed = urlsplit(url)
    assert (parsed.scheme, parsed.netloc, parsed.path) == ("https", "accounts.google.com", "/o/oauth2/v2/auth")
    params = {key: values[0] for key, values in parse_qs(parsed.query).items()}
    pending_path = isolated_home / "google_calendar_oauth_pending.json"
    pending = json.loads(pending_path.read_text(encoding="utf-8"))
    assert params["state"] == pending["state"]
    assert re.fullmatch(r"[A-Za-z0-9_-]{43,}", pending["state"])
    assert re.fullmatch(r"[A-Za-z0-9_-]{43,128}", pending["code_verifier"])
    challenge = base64.urlsafe_b64encode(hashlib.sha256(pending["code_verifier"].encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    assert params["code_challenge"] == challenge
    assert params["code_challenge_method"] == "S256"
    assert params["client_id"] == oauth_files[0]["client_id"] == pending["client_id"]
    assert params["redirect_uri"] == pending["redirect_uri"] == google.REDIRECT_URI
    assert params["scope"] == google.SCOPE
    assert params["response_type"] == "code"
    assert params["access_type"] == "offline" and params["prompt"] == "consent"
    assert isinstance(pending["created_at"], (int, float))
    assert pending_path.stat().st_mode & 0o777 == 0o600
    assert "code_verifier" not in params and "client_secret" not in params
    first_state = params["state"]
    assert parse_qs(urlsplit(google.auth_url()).query)["state"][0] != first_state
    assert http_transport[0] == []


@pytest.mark.parametrize("full_url", [False, True])
def test_auth_code_exchange_uses_pkce_and_saves_token(oauth_files, isolated_home, http_transport, full_url):
    calls, responses = http_transport
    params = parse_qs(urlsplit(google.auth_url()).query)
    pending = json.loads((isolated_home / "google_calendar_oauth_pending.json").read_text(encoding="utf-8"))
    code = "test-code"
    if full_url:
        code = google.REDIRECT_URI + "?" + urlencode({"code": code, "state": params["state"][0]})
    responses.append((200, {"access_token": "new-access", "refresh_token": "new-refresh",  # antislop: ignore[hardcoded-secret] - synthetic offline test fixture.
                            "expires_in": 3600, "scope": google.SCOPE}))
    google.exchange_auth_code(code)
    assert len(calls) == 1
    method, url, kwargs = calls[0]
    assert (method, url) == ("POST", google.TOKEN_URL)
    assert kwargs["data"] == {**oauth_files[0], "code": "test-code", "code_verifier": pending["code_verifier"],
                              "redirect_uri": google.REDIRECT_URI, "grant_type": "authorization_code"}
    assert kwargs["allow_redirects"] is False
    token_path = isolated_home / "google_calendar_user_token.json"
    token = json.loads(token_path.read_text(encoding="utf-8"))
    assert token["access_token"] == "new-access" and token["refresh_token"] == "new-refresh"
    assert token["client_id"] == oauth_files[0]["client_id"]
    assert token_path.stat().st_mode & 0o777 == 0o600
    assert not (isolated_home / "google_calendar_oauth_pending.json").exists()


@pytest.mark.parametrize("bad", ["wrong-state", "expired", "client-mismatch", "missing", "empty-code"])
def test_invalid_oauth_flow_never_reaches_transport(oauth_files, isolated_home, http_transport, bad):
    google.auth_url()
    path = isolated_home / "google_calendar_oauth_pending.json"
    pending = json.loads(path.read_text(encoding="utf-8"))
    code = "test-code"
    if bad == "wrong-state":
        code = google.REDIRECT_URI + "?code=test-code&state=incorrect"
    elif bad == "expired":
        pending["created_at"] -= 1801
    elif bad == "client-mismatch":
        pending["client_id"] = "another-client"
    elif bad == "empty-code":
        code = "  "
    if bad == "missing":
        path.unlink()
    else:
        path.write_text(json.dumps(pending), encoding="utf-8")
    with pytest.raises(google.CalendarAuthError):
        google.exchange_auth_code(code)
    assert http_transport[0] == []


def test_refresh_on_401_replays_request_with_new_token(oauth_files, isolated_home, http_transport, event):
    calls, responses = http_transport
    responses.extend([(401, {"error": "expired access"}),
                      (200, {"access_token": "new-access", "expires_in": 3600}),  # antislop: ignore[hardcoded-secret] - synthetic offline test fixture.
                      (200, {"id": "created-id"})])
    result = google.CalendarClient().create_event("calendar/id@example.com", event)
    assert result == {"id": "created-id"}
    first, refresh, retry = calls
    assert first[:2] == ("POST", google.API + "/calendars/calendar%2Fid%40example.com/events")
    assert refresh[:2] == ("POST", google.TOKEN_URL)
    assert refresh[2]["data"] == {**oauth_files[0], "refresh_token": "test-refresh", "grant_type": "refresh_token"}  # antislop: ignore[hardcoded-secret] - synthetic offline test fixture.
    assert first[2]["headers"]["Authorization"] == "Bearer old-access"
    assert retry[2]["headers"]["Authorization"] == "Bearer new-access"
    assert first[:2] == retry[:2] and first[2]["json"] == retry[2]["json"]
    assert all(call[2]["allow_redirects"] is False for call in calls)
    token = json.loads((isolated_home / "google_calendar_user_token.json").read_text(encoding="utf-8"))
    assert token["refresh_token"] == "test-refresh" and token["access_token"] == "new-access"


def test_expiring_token_refreshes_without_writing_when_disabled(oauth_files, isolated_home, http_transport, monkeypatch):
    _, token = oauth_files
    token["expires_at"] = 0
    path = isolated_home / "google_calendar_user_token.json"
    path.write_text(json.dumps(token), encoding="utf-8")
    before = path.read_bytes()
    save = Mock(side_effect=AssertionError("token writes disabled"))
    monkeypatch.setattr(google, "_save", save)
    calls, responses = http_transport
    responses.extend([(200, {"access_token": "new-access", "expires_in": 3600}), (200, {"items": []})])  # antislop: ignore[hardcoded-secret] - synthetic offline test fixture.
    google.CalendarClient(write_state=False).check_auth()
    assert calls[0][:2] == ("POST", google.TOKEN_URL)
    assert calls[1][2]["headers"]["Authorization"] == "Bearer new-access"
    save.assert_not_called()
    assert path.read_bytes() == before


@pytest.mark.parametrize("status,payload,error", [
    (403, {"error": {"errors": [{"reason": "insufficientPermissions"}]}}, google.CalendarAuthError),
    (403, {"error": {"status": "UNAUTHENTICATED"}}, google.CalendarAuthError),
    (403, {"error": {"errors": [{"reason": "rateLimitExceeded"}]}}, google.CalendarError),
    (404, {"error": "secret-body"}, google.CalendarError),
    (429, {"error": "secret-body"}, google.CalendarError),
    (500, {"error": "secret-body"}, google.CalendarError),
])
def test_rest_error_mapping_and_safe_message(oauth_files, http_transport, status, payload, error):
    http_transport[1].append((status, payload))
    with pytest.raises(error) as caught:
        google.CalendarClient().check_auth()
    assert type(caught.value) is error
    assert "secret-body" not in str(caught.value)
    assert "old-access" not in str(caught.value)


def test_second_401_is_auth_failure_without_another_retry(oauth_files, http_transport):
    calls, responses = http_transport
    responses.extend([(401, {}), (200, {"access_token": "new-access"}), (401, {})])  # antislop: ignore[hardcoded-secret] - synthetic offline test fixture.
    with pytest.raises(google.CalendarAuthError):
        google.CalendarClient().check_auth()
    assert len(calls) == 3


@pytest.mark.parametrize("status,error", [(400, google.CalendarAuthError), (401, google.CalendarAuthError),
                                         (403, google.CalendarAuthError), (503, google.CalendarError)])
def test_refresh_error_mapping(oauth_files, http_transport, status, error):
    http_transport[1].append((status, {"error": "test-secret"}))
    with pytest.raises(error) as caught:
        google.CalendarClient()._credentials(force=True)
    assert type(caught.value) is error
    assert "test-secret" not in str(caught.value)


def test_connection_error_is_safe_calendar_error(oauth_files, http_transport):
    http_transport[1].append(requests.ConnectionError("test-secret raw transport details"))
    with pytest.raises(google.CalendarError, match="연결 실패") as caught:
        google.CalendarClient().check_auth()
    assert "test-secret" not in str(caught.value)


@pytest.mark.parametrize("payload", [[], "not-an-object", None])
def test_success_response_requires_json_object(oauth_files, http_transport, payload):
    http_transport[1].append((200, payload))
    with pytest.raises(google.CalendarError, match="응답 형식 오류"):
        google.CalendarClient().check_auth()


@pytest.mark.parametrize("status", [204, 404, 410])
def test_delete_accepts_already_absent_event(oauth_files, http_transport, status):
    calls, responses = http_transport
    responses.append((status, {}))
    assert google.CalendarClient().delete_event("cal/id", "event/id") is None
    assert calls[0][:2] == ("DELETE", google.API + "/calendars/cal%2Fid/events/event%2Fid")


def test_missing_updated_event_is_recreated(oauth_files, http_transport, event):
    calls, responses = http_transport
    responses.extend([(410, {}), (200, {"id": "replacement"})])
    assert google.CalendarClient().update_event("cal", "gone", {**event, "google_id": "stable-id"}) == {"id": "replacement"}
    assert [call[0] for call in calls] == ["PATCH", "POST"]
    assert "id" not in calls[0][2]["json"]
    assert calls[1][2]["json"]["id"] == "stable-id"


def test_create_conflict_updates_existing_event(oauth_files, http_transport, event):
    calls, responses = http_transport
    responses.extend([(409, {}), (200, {"id": "stable-id", "status": "confirmed"}), (200, {"id": "stable-id"})])
    assert google.CalendarClient().create_event("cal", {**event, "google_id": "stable-id"}) == {"id": "stable-id"}
    assert [call[0] for call in calls] == ["POST", "GET", "PATCH"]


def test_create_conflict_skips_tombstone(oauth_files, http_transport, event):
    calls, responses = http_transport
    responses.extend([(409, {}), (410, {}), (200, {"id": "restored"})])
    google.CalendarClient().create_event("cal", {**event, "google_id": "stable-id"})
    assert calls[2][2]["json"]["id"] == hashlib.sha256(b"stable-id:restored").hexdigest()


def test_calendar_selection_paginates_and_prefers_saved_writable_id(oauth_files, isolated_home, http_transport):
    path = isolated_home / "state/icampus/cal-calendar.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"calendar_id": "preferred"}), encoding="utf-8")
    calls, responses = http_transport
    responses.extend([(200, {"items": [{"id": "read-only", "summary": "iCampus", "accessRole": "reader"},
                                       {"id": "first", "summary": "iCampus", "accessRole": "writer"}], "nextPageToken": "page2"}),
                      (200, {"items": [{"id": "preferred", "summary": "iCampus", "accessRole": "owner"}]})])
    assert google.CalendarClient().ensure_calendar() == "preferred"
    assert calls[1][2]["params"]["pageToken"] == "page2"
    assert all(call[0] == "GET" for call in calls)


def test_missing_auth_and_expired_deadline_do_not_call_http(isolated_home, http_transport):
    with pytest.raises(google.CalendarAuthError):
        google.CalendarClient().check_auth()
    with pytest.raises(google.CalendarError, match="시간 제한"):
        google.CalendarClient(deadline=0)._timeout()
    assert http_transport[0] == []
