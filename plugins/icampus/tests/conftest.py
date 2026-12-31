"""Isolated calendar tests: no credentials, live HTTP, or collector subprocesses."""
import copy
import json
import socket
import subprocess
import sys
from unittest.mock import Mock

import pytest
import requests

from plugins.icampus import cal_extract, cal_google, cal_sync, icampus


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    for module in (icampus, cal_extract, cal_sync):
        monkeypatch.setattr(module, "PROJECT", home)
    return home


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    # Assertions inside judge() can be caught as fallbacks; also check calls
    # at teardown so an accidental real transport cannot silently pass.
    blocked = Mock(side_effect=AssertionError("unmocked network/subprocess call"))
    for name in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, name, blocked)
    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.setattr(requests.sessions.Session, "send", blocked)
    monkeypatch.setattr(subprocess, "run", blocked)
    yield
    blocked.assert_not_called()


@pytest.fixture
def http_transport(monkeypatch):
    """Script real requests.Response objects at Session.request, below _http/_answer."""
    calls, pending = [], []

    def request(session, method, url, **kwargs):
        calls.append((method.upper(), url, copy.deepcopy(kwargs)))
        assert pending, "unexpected HTTP request"
        outcome = pending.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        if callable(outcome):
            outcome = outcome(method.upper(), url, kwargs)
        status, payload = outcome
        response = requests.Response()
        response.status_code = status
        response.url = url
        response._content = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        response.encoding = "utf-8"
        return response

    monkeypatch.setattr(requests.sessions.Session, "request", request)
    yield calls, pending
    assert not pending, "expected HTTP responses were not consumed"


@pytest.fixture
def kingo_transport(monkeypatch, http_transport):
    # Exercise the documented requests-only path independent of whether the
    # optional OpenAI SDK is installed. The real _answer() remains under test.
    monkeypatch.setitem(sys.modules, "openai", None)
    monkeypatch.setattr(cal_extract, "_api_key", lambda: "test-only-key")
    return http_transport


@pytest.fixture
def notice():
    return {"course_id": 7, "notice_id": 11, "kind": "announcement",
            "course_name": "운영체제", "title": "시험 안내",
            "body": "2026-10-20 시험, 2026-10-21 과제 마감",
            "created_at": "2026-10-01T09:00:00+09:00", "updated_at": "v2",
            "url": "https://canvas.skku.edu/courses/7/announcements/11"}


@pytest.fixture
def event():
    return {"title": "[운영체제] 시험", "date": "2026-10-20",
            "end_date": None, "time": None, "all_day": True,
            "description": "시험 안내"}


@pytest.fixture
def decision(event):
    return {"has_event": True, "events": [event], "reason": "시험 날짜 명시"}


@pytest.fixture
def oauth_files(isolated_home):
    client = {"client_id": "test-client", "client_secret": "test-secret"}  # antislop: ignore[hardcoded-secret] - synthetic offline test fixture.
    (isolated_home / "google_calendar_client_secret.json").write_text(
        json.dumps({"installed": client}), encoding="utf-8")
    token = {"access_token": "old-access", "refresh_token": "test-refresh",  # antislop: ignore[hardcoded-secret] - synthetic offline test fixture.
             "expires_at": 10**12, "scope": cal_google.SCOPE,
             "client_id": client["client_id"]}
    (isolated_home / "google_calendar_user_token.json").write_text(
        json.dumps(token), encoding="utf-8")
    return client, token
