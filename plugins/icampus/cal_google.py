"""Google Calendar v3 REST and user OAuth, using only requests and stdlib.

Client secrets: google_chat_user_client_secret.json (preferred), otherwise
google_calendar_client_secret.json, under HERMES_HOME. Chat tokens are never used.
"""
from __future__ import annotations
import logging

import argparse
import base64
import hashlib
import json
import os
import secrets
import sys
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from zoneinfo import ZoneInfo

import requests

from hermes_constants import get_hermes_home

SCOPE = 'https://www.googleapis.com/auth/calendar'
API = 'https://www.googleapis.com/calendar/v3'
TOKEN_URL = 'https://oauth2.googleapis.com/token'
REDIRECT_URI = 'http://localhost:1'
TZ = ZoneInfo('Asia/Seoul')
AUTH_MESSAGE = ('Google Calendar 인증이 없거나 유효하지 않습니다. 프로젝트 폴더에서 '
                './run -m plugins.icampus.cal_sync --auth-url 을 한 번 실행하고, '
                '동의 후 ./run -m plugins.icampus.cal_sync --auth-code CODE 를 실행하세요.')


class CalendarError(RuntimeError):
    """Safe operator message; never include raw HTTP responses or credentials."""


class CalendarAuthError(CalendarError):
    def __init__(self, message=AUTH_MESSAGE):
        super().__init__(message)


def _path(name):
    return get_hermes_home() / name


def _load(path, default=None):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return default


def _save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix=path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _client():
    path = _path('google_chat_user_client_secret.json')
    if not path.exists():
        path = _path('google_calendar_client_secret.json')
    try:
        data = _load(path, {})
        client = data.get('installed') or data.get('web')
        if not isinstance(client, dict) or not client.get('client_id') or not client.get('client_secret'):
            raise ValueError()
        return client
    except (OSError, ValueError, TypeError, AttributeError):
        raise CalendarAuthError('Google OAuth 클라이언트 파일을 HERMES_HOME의 '
                                'google_chat_user_client_secret.json 또는 google_calendar_client_secret.json에 저장하세요. '
                                + AUTH_MESSAGE) from None


def _http(method, url, *, timeout=30, **kwargs):
    try:
        return requests.request(method, url, timeout=timeout, allow_redirects=False, **kwargs)
    except requests.RequestException:
        raise CalendarError('Google Calendar 연결 실패; 다음 실행에서 재시도하세요.') from None


def _json(response):
    try:
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError()
        return data
    except (ValueError, TypeError):
        raise CalendarError('Google Calendar 응답 형식 오류') from None


def auth_url():
    client = _client()
    verifier = secrets.token_urlsafe(64)
    state = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode('ascii')).digest()).rstrip(b'=').decode('ascii')
    _save(_path('google_calendar_oauth_pending.json'),
          {'state': state, 'code_verifier': verifier, 'created_at': time.time(),
           'client_id': client['client_id'], 'redirect_uri': REDIRECT_URI})
    return 'https://accounts.google.com/o/oauth2/v2/auth?' + urlencode({
        'client_id': client['client_id'], 'redirect_uri': REDIRECT_URI, 'response_type': 'code',
        'scope': SCOPE, 'access_type': 'offline', 'prompt': 'consent', 'state': state,
        'code_challenge': challenge, 'code_challenge_method': 'S256'})


def _token_payload(data, previous=None):
    previous = previous or {}
    scopes = data.get('scope', previous.get('scope', SCOPE))
    if not isinstance(scopes, str) or SCOPE not in scopes.split():
        raise CalendarAuthError()
    refresh = data.get('refresh_token') or previous.get('refresh_token')
    access = data.get('access_token')
    if not isinstance(refresh, str) or not refresh or not isinstance(access, str) or not access:
        raise CalendarAuthError()
    try:
        expires = time.time() + float(data.get('expires_in', 3600))
    except (ValueError, TypeError):
        raise CalendarAuthError() from None
    return {'access_token': access, 'refresh_token': refresh, 'expires_at': expires,
            'scope': scopes, 'client_id': previous.get('client_id')}


def exchange_auth_code(code):
    client = _client()
    try:
        pending = _load(_path('google_calendar_oauth_pending.json'), {})
        if (not pending.get('code_verifier') or not pending.get('state') or
                time.time() - pending['created_at'] > 1800 or pending.get('client_id') != client['client_id']):
            raise ValueError()
        if code.startswith(('http://', 'https://')):
            params = parse_qs(urlsplit(code).query)
            if params.get('state', [''])[0] != pending['state']:
                raise ValueError()
            code = params['code'][0]
        if not code.strip():
            raise ValueError()
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        raise CalendarAuthError('OAuth 절차가 없거나 만료되었습니다. ' + AUTH_MESSAGE) from None
    response = _http('POST', TOKEN_URL, data={
        'client_id': client['client_id'], 'client_secret': client['client_secret'],
        'code': code, 'code_verifier': pending['code_verifier'],
        'redirect_uri': REDIRECT_URI, 'grant_type': 'authorization_code'})
    if response.status_code != 200:
        raise CalendarAuthError('Google 인증 코드 교환 실패. ' + AUTH_MESSAGE)
    payload = _token_payload(_json(response), {'client_id': client['client_id']})
    _save(_path('google_calendar_user_token.json'), payload)
    _path('google_calendar_oauth_pending.json').unlink(missing_ok=True)


def revoke():
    path = _path('google_calendar_user_token.json')
    try:
        token = _load(path, {})
        value = token.get('refresh_token') or token.get('access_token')
        if value:
            response = _http('POST', 'https://oauth2.googleapis.com/revoke', data={'token': value})
            if response.status_code not in (200, 400):
                raise CalendarError('Google 인증 취소 실패 (HTTP ' + str(response.status_code) + ')')
    except (ValueError, AttributeError, TypeError):
        raise CalendarError('Calendar 토큰 파일 형식 오류; 로컬 파일은 삭제했습니다.') from None
    finally:
        path.unlink(missing_ok=True)
        _path('google_calendar_oauth_pending.json').unlink(missing_ok=True)


def event_body(event):
    """end_date is inclusive; untimed events end on the following day.

    The extraction schema has no end time. Timed entries use a one-hour
    display duration (not an inferred course duration), described explicitly.
    """
    start_date = date.fromisoformat(event['date'])
    end_date = date.fromisoformat(event.get('end_date') or event['date'])
    if end_date < start_date:
        raise CalendarError('일정 종료 날짜가 시작 날짜보다 빠릅니다.')
    body = {'summary': event['title'], 'description': event.get('description', '')}
    if event['all_day']:
        body['start'] = {'date': start_date.isoformat()}
        body['end'] = {'date': (end_date + timedelta(days=1)).isoformat()}
    else:
        start = datetime.fromisoformat(event['date'] + 'T' + event['time']).replace(tzinfo=TZ)
        end = datetime.combine(end_date, start.timetz()) + timedelta(hours=1)
        body['start'] = {'dateTime': start.isoformat(), 'timeZone': 'Asia/Seoul'}
        body['end'] = {'dateTime': end.isoformat(), 'timeZone': 'Asia/Seoul'}
        body['description'] += '\n종료 시각 미확인: 캘린더 표시용 1시간을 적용했습니다.'
    if event.get('google_id'):
        body['id'] = event['google_id']
    return body


class CalendarClient:
    def __init__(self, *, deadline=None, write_state=True):
        self.deadline = deadline
        self.write_state = write_state
        self.token = None

    def _timeout(self):
        remaining = 30 if self.deadline is None else min(30, self.deadline - time.monotonic())
        if remaining <= 0:
            raise CalendarError('Calendar 실행 시간 제한 초과')
        return remaining

    def _credentials(self, force=False):
        if self.token is None:
            try:
                self.token = _load(_path('google_calendar_user_token.json'), {})
                if not isinstance(self.token, dict) or not self.token.get('refresh_token'):
                    raise ValueError()
                if SCOPE not in self.token.get('scope', '').split():
                    raise ValueError()
            except (OSError, ValueError, AttributeError, TypeError):
                raise CalendarAuthError() from None
        try:
            valid = self.token.get('access_token') and float(self.token.get('expires_at', 0)) > time.time() + 60
        except (ValueError, TypeError):
            logging.getLogger(__name__).warning('Could not parse Calendar token expiry; refreshing credentials.')
            valid = False
        if not force and valid:
            return self.token['access_token']
        client = _client()
        if self.token.get('client_id') and self.token['client_id'] != client['client_id']:
            raise CalendarAuthError()
        response = _http('POST', TOKEN_URL, timeout=self._timeout(), data={
            'client_id': client['client_id'], 'client_secret': client['client_secret'],
            'refresh_token': self.token['refresh_token'], 'grant_type': 'refresh_token'})
        if response.status_code in (400, 401, 403):
            raise CalendarAuthError()
        if response.status_code != 200:
            raise CalendarError('Calendar 인증 갱신 실패 (HTTP ' + str(response.status_code) + ')')
        self.token = _token_payload(_json(response), self.token)
        if self.write_state:
            _save(_path('google_calendar_user_token.json'), self.token)
        return self.token['access_token']

    def _request(self, method, path, *, params=None, body=None, allowed=()):
        access = self._credentials()
        response = _http(method, API + path, timeout=self._timeout(), params=params, json=body,
                         headers={'Authorization': 'Bearer ' + access})
        if response.status_code == 401:
            access = self._credentials(force=True)
            response = _http(method, API + path, timeout=self._timeout(), params=params, json=body,
                             headers={'Authorization': 'Bearer ' + access})
        if response.status_code == 401:
            raise CalendarAuthError()
        if response.status_code == 403:
            error = _json(response).get('error', {})
            reasons = [entry.get('reason') for entry in error.get('errors', []) if isinstance(entry, dict)]
            if 'insufficientPermissions' in reasons or error.get('status') == 'UNAUTHENTICATED':
                raise CalendarAuthError()
        if response.status_code in allowed:
            return None
        if not 200 <= response.status_code < 300:
            raise CalendarError('Google Calendar ' + method + ' 실패 (HTTP ' + str(response.status_code) + ')')
        return {} if response.status_code == 204 else _json(response)

    def check_auth(self):
        self._request('GET', '/users/me/calendarList', params={'maxResults': 1})

    def ensure_calendar(self, name='iCampus'):
        folder = _path('state/icampus')
        path = folder / 'cal-calendar.json'
        saved = _load(path, {})
        page = None
        writable = []
        seen = set()
        while True:
            params = {'maxResults': 250}
            if page:
                params['pageToken'] = page
            data = self._request('GET', '/users/me/calendarList', params=params)
            writable.extend(row for row in data.get('items', [])
                            if row.get('summary') == name and row.get('accessRole') in ('owner', 'writer'))
            page = data.get('nextPageToken')
            if not page:
                break
            if page in seen:
                raise CalendarError('Calendar 목록 페이지 순환 오류')
            seen.add(page)
        chosen = next((row for row in writable if row.get('id') == saved.get('calendar_id')), None)
        if chosen is None and writable:
            chosen = writable[0]
        if chosen is None:
            chosen = self._request('POST', '/calendars', body={'summary': name, 'timeZone': 'Asia/Seoul'})
        if not chosen.get('id'):
            raise CalendarError('Calendar ID 응답 누락')
        if self.write_state:
            _save(path, {'calendar_id': chosen['id'], 'name': name})
        return chosen['id']

    def create_event(self, calendar_id, event):
        path = '/calendars/' + quote(calendar_id, safe='') + '/events'
        body = event_body(event)
        for _ in range(4):
            result = self._request('POST', path, body=body, allowed=(409,) if body.get('id') else ())
            if result is not None:
                if not result.get('id'):
                    raise CalendarError('Calendar 일정 ID 응답 누락')
                return result
            # Stable IDs make retries safe after lost responses; deleted IDs cannot be reused.
            # Advance past tombstones when a removed notice reappears.
            existing = self._request('GET', path + '/' + quote(body['id'], safe=''), allowed=(404, 410))
            if existing is not None and existing.get('status') != 'cancelled':
                return self.update_event(calendar_id, body['id'], {**event, 'google_id': body['id']})
            body['id'] = hashlib.sha256((body['id'] + ':restored').encode()).hexdigest()
        raise CalendarError('삭제된 Calendar 일정 ID 복구 재시도 한도 초과')

    def update_event(self, calendar_id, event_id, event):
        path = '/calendars/' + quote(calendar_id, safe='') + '/events/' + quote(event_id, safe='')
        body = event_body(event)
        body.pop('id', None)
        result = self._request('PATCH', path, body=body, allowed=(404, 410))
        if result is None:
            return self.create_event(calendar_id, event)
        if not result.get('id'):
            raise CalendarError('Calendar 일정 ID 응답 누락')
        return result

    def delete_event(self, calendar_id, event_id):
        path = '/calendars/' + quote(calendar_id, safe='') + '/events/' + quote(event_id, safe='')
        self._request('DELETE', path, allowed=(404, 410))


def ensure_calendar(name='iCampus'):
    return CalendarClient().ensure_calendar(name)


def create_event(calendar_id, event):
    return CalendarClient().create_event(calendar_id, event)


def update_event(calendar_id, event_id, event):
    return CalendarClient().update_event(calendar_id, event_id, event)


def delete_event(calendar_id, event_id):
    return CalendarClient().delete_event(calendar_id, event_id)


def check_auth():
    try:
        CalendarClient().check_auth()
        print('Google Calendar 인증 정상')
        return True
    except CalendarError as exc:
        print(str(exc), file=sys.stderr)
        return False


def main(argv=None):
    parser = argparse.ArgumentParser(description='Google Calendar 사용자 OAuth 설정')
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--check', action='store_true')
    group.add_argument('--auth-url', action='store_true')
    group.add_argument('--auth-code', metavar='CODE')
    group.add_argument('--revoke', action='store_true')
    args = parser.parse_args(argv)
    try:
        if args.check:
            return 0 if check_auth() else 1
        if args.auth_url:
            print(auth_url())
        elif args.auth_code:
            exchange_auth_code(args.auth_code)
            print('Google Calendar 인증 저장 완료')
        elif args.revoke:
            revoke()
            print('Google Calendar 인증 취소 및 로컬 토큰 삭제 완료')
        return 0
    except (CalendarError, OSError, ValueError):
        # No raw exception strings: OAuth/network exceptions may contain secrets.
        print('Google Calendar 인증 설정 실패. 클라이언트 파일을 확인하고 --auth-url부터 다시 진행하세요.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
