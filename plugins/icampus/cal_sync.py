"""Incremental, notice-only iCampus to Google Calendar synchronization."""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections import defaultdict, deque
from datetime import datetime
from pathlib import Path

from plugins.icampus import cal_google
from plugins.icampus.cal_extract import judge, notice_key
from plugins.icampus.icampus import PROJECT, TZ, load, now, plain, safe_url, write
from plugins.icampus.runtime import LAUNCHER, ROOT

LOG = logging.getLogger(__name__)


def _remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise cal_google.CalendarError('Calendar 실행 시간 제한 초과')
    return seconds


def _collected(root, existing, deadline):
    before = load(root / 'last-collected.json', {}).get('checked_at')
    if not existing:
        seconds = max(1, int(min(900, _remaining(deadline))))
        result = subprocess.run(
            [str(LAUNCHER), '-m', 'plugins.icampus.icampus', '--root', str(root),
             '--credentials', str(PROJECT / 'state/icampus-credentials.json'), '--budget', str(seconds)],
            cwd=ROOT, capture_output=True, text=True,
            timeout=_remaining(deadline))
        if result.returncode:
            raise cal_google.CalendarError('오늘 iCampus 정상 수집 실패; 기존 일정은 유지합니다.')
    data = load(root / 'last-collected.json', {})
    if not existing and data.get('checked_at') == before:
        raise cal_google.CalendarError('새 정상 수집 결과 없음; 기존 일정은 유지합니다.')
    stamp = datetime.fromisoformat(data.get('checked_at', '').replace('Z', '+00:00'))
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=TZ)
    if stamp.astimezone(TZ).date() != datetime.now(TZ).date():
        raise cal_google.CalendarError('오늘 iCampus 정상 수집 결과 없음')
    if (data.get('status') != 'collected' or data.get('gaps') or data.get('incomplete_sections') or
            not isinstance(data.get('items'), list) or not isinstance(data.get('courses'), list)):
        raise cal_google.CalendarError('불완전한 iCampus 수집 결과; 기존 일정은 유지합니다.')
    return data


@contextlib.contextmanager
def _collection_root(root, dry_run):
    if not dry_run:
        yield root
        return
    # Fresh collection writes snapshots and browser cookies. Keep all of them
    # ephemeral in dry-run mode, including the collector's own lock and logs.
    with tempfile.TemporaryDirectory(prefix='icampus-cal-preview-') as folder:
        scratch = Path(folder)
        for name in ('last-collected.json', 'session.json'):
            source = root / name
            if source.exists():
                shutil.copyfile(source, scratch / name)
        yield scratch


def _load_state(path):
    state = load(path, {'calendar_id': None, 'events': {}, 'last_sync': None})
    if (not isinstance(state, dict) or not isinstance(state.get('events'), dict) or
            not isinstance(state.get('calendar_id'), (str, type(None)))):
        raise cal_google.CalendarError('calendar.json 형식 오류; 기존 상태를 확인하세요.')
    for key, entry in state['events'].items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            raise cal_google.CalendarError('calendar.json 공지 상태 형식 오류')
        if _records(entry) and not state.get('calendar_id'):
            raise cal_google.CalendarError('calendar.json의 Calendar ID 누락')
    return state


def _records(entry):
    records = entry.get('calendar_events')
    if records is None:
        records = ([{'event_id': entry['event_id'], 'extracted': entry.get('extracted', {})}]
                   if entry.get('event_id') else [])
    if not isinstance(records, list) or any(
            not isinstance(row, dict) or not isinstance(row.get('event_id'), str) or
            not row['event_id'] or not isinstance(row.get('extracted'), dict) for row in records):
        raise cal_google.CalendarError('calendar.json 일정 목록 형식 오류')
    return records


def _entry(records, previous, *, title, updated_at, content_hash=None, decision=None, pending=True):
    first = records[0] if records else {}
    return {**previous, 'event_id': first.get('event_id'), 'title': title,
            'notice_updated_at': updated_at, 'extracted': first.get('extracted'),
            'calendar_events': records, 'pending': pending,
            **({'content_hash': content_hash} if content_hash is not None else {}),
            **({'decision': decision, 'synced_at': now()} if decision is not None else {})}


def _normalized_text(value):
    return ' '.join(unicodedata.normalize('NFC', str(value or '')).split())


def _content_hash(row):
    # Hash the full body, without the judge prompt's length truncation. Separate
    # fields in JSON so title/body boundaries cannot produce the same input.
    content = [_normalized_text(row.get('title')),
               _normalized_text(plain(str(row.get('body') or row.get('description') or '')))]
    return hashlib.sha256(json.dumps(content, ensure_ascii=False).encode('utf-8')).hexdigest()


def _signature(extracted):
    body = cal_google.event_body(extracted)
    all_day = extracted['all_day']
    date_field = 'date' if all_day else 'dateTime'
    return (_normalized_text(body['summary']).casefold(),
            body['start'][date_field], body['end'][date_field], all_day)


def _match_events(previous, desired):
    # Match exact (normalized summary, Calendar start, Calendar end, all_day)
    # signatures first. Description changes retain identity. Only identical
    # signatures use positional order: pair their occurrences FIFO. Never
    # fall back to position for different signatures; create/delete instead.
    by_signature = defaultdict(deque)
    for index, record in enumerate(previous):
        try:
            signature = _signature(record['extracted'])
        except (KeyError, TypeError, ValueError, cal_google.CalendarError):
            LOG.warning('Could not match a stored Calendar event signature; leaving it unmatched.')
            continue  # Legacy records without usable extraction cannot match.
        by_signature[signature].append(index)
    matches = []
    for extracted in desired:
        candidates = by_signature[_signature(extracted)]
        matches.append(candidates.popleft() if candidates else None)
    matched = {index for index in matches if index is not None}
    return matches, [index for index in range(len(previous)) if index not in matched]


def _event(key, index, extracted, notice):
    event = dict(extracted)
    # Calendar IDs permit hex characters; stable IDs prevent duplicate inserts.
    identity = ['icampus', key, index, notice.get('updated_at'), extracted]
    event['google_id'] = hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    url = safe_url(notice.get('url') or '')
    event['description'] = extracted['description'] + ('\n공지: ' + url if url else '')
    return event


def _plan(notices, removed, decisions, state, *, allow_deletions=False):
    plan = []
    for key in removed if allow_deletions else []:
        for record in _records(state['events'][key]):
            plan.append({'action': 'delete', 'key': key, 'event_id': record['event_id']})
    for key, row in notices.items():
        if key not in decisions:
            continue
        decision = decisions[key]
        if decision.get('judge_fallback'):
            plan.append({'action': 'skip', 'key': key, 'judge_fallback': True})
            continue
        previous = _records(state['events'].get(key, {}))
        desired = decision['events']
        matches, unmatched = _match_events(previous, desired)
        for index, extracted in enumerate(desired):
            matched_index = matches[index]
            item = {'action': 'update' if matched_index is not None else 'create', 'key': key,
                    'signature': _signature(extracted),
                    'event': cal_google.event_body(_event(key, index, extracted, row))}
            if matched_index is not None:
                item['event_id'] = previous[matched_index]['event_id']
                item['event'].pop('id', None)
            plan.append(item)
        if allow_deletions:
            for index in unmatched:
                plan.append({'action': 'delete', 'key': key, 'event_id': previous[index]['event_id']})
        if not desired and not previous:
            plan.append({'action': 'skip', 'key': key, 'reason': decision['reason']})
    return plan


def run(*, existing=False, dry_run=False, budget=1200):
    deadline = time.monotonic() + budget
    root = PROJECT / 'state/icampus'
    state_path = root / 'calendar.json'
    state = _load_state(state_path)
    client = cal_google.CalendarClient(deadline=deadline, write_state=not dry_run)
    if not dry_run:
        client.check_auth()  # Missing/invalid auth exits before collection/judgment.
    with _collection_root(root, dry_run) as collection_root:
        data = _collected(collection_root, existing, deadline)
    names = {str(course['id']): course['name'] for course in data['courses']}
    notices, input_failures = {}, []
    for row in data['items']:
        if not isinstance(row, dict):
            input_failures.append({'key': 'unknown', 'error': '수집 항목 형식 오류'})
            continue
        if row.get('kind') != 'announcement':
            continue
        try:
            key = notice_key(row)
            if key in notices:
                raise ValueError('duplicate notice')
            notices[key] = {**row, 'course_name': names[str(row['course_id'])]}
        except (KeyError, ValueError, TypeError):
            input_failures.append({'key': 'unknown', 'error': '공지 입력 형식 오류'})
    hashes = {key: _content_hash(row) for key, row in notices.items()}
    changed = {key: row for key, row in notices.items()
               if key not in state['events'] or state['events'][key].get('pending') or
               state['events'][key].get('notice_updated_at') != row.get('updated_at') or
               (state['events'][key].get('content_hash') and
                state['events'][key]['content_hash'] != hashes[key])}
    # Reject deletion inference on malformed input, even after a fresh collect.
    allow_deletions = not existing and not input_failures
    removed = sorted(set(state['events']) - set(notices)) if allow_deletions else []
    decisions = judge(list(changed.values()), write_state=not dry_run, deadline=deadline)
    if dry_run:
        print(json.dumps({'dry_run': True, 'calendar_id': state.get('calendar_id'),
                          'notices_seen': len(notices),
                          'plan': _plan(notices, removed, decisions, state, allow_deletions=allow_deletions),
                          'decisions': decisions, 'failures': input_failures}, ensure_ascii=False))
        return 0
    # Migration: an absent hash alone must not cause a mass re-plan. Backfill
    # unchanged legacy rows silently; changed/pending rows keep retry semantics
    # and acquire their hash only when successfully processed.
    for key in notices.keys() - changed.keys():
        if not state['events'][key].get('content_hash'):
            state['events'][key]['content_hash'] = hashes[key]
    summary = {'notices_seen': len(notices), 'created': 0, 'updated': 0, 'deleted': 0,
               'skipped': len(notices) - len(changed), 'failures': input_failures}
    completed = summary['skipped']
    mutations = 0
    calendar_id = state.get('calendar_id')
    needs_calendar = any(_records(state['events'][key]) for key in removed) or any(
        not value.get('judge_fallback') and (value['events'] or _records(state['events'].get(key, {})))
        for key, value in decisions.items())
    if needs_calendar and not calendar_id:
        calendar_id = client.ensure_calendar()
        state['calendar_id'] = calendar_id
        write(state_path, state)

    def checkpoint(key, records, previous, row, decision=None, pending=True):
        state['events'][key] = _entry(records, previous, title=row.get('title', ''),
                                      updated_at=(previous.get('notice_updated_at') if pending else row.get('updated_at')),
                                      content_hash=(previous.get('content_hash') if pending else hashes[key]),
                                      decision=decision, pending=pending)
        write(state_path, state)

    for key in removed:
        actions = set()
        try:
            previous = state['events'][key]
            records = list(_records(previous))
            had_events = bool(records)
            while records:
                _remaining(deadline)
                client.delete_event(calendar_id, records[0]['event_id'])
                mutations += 1
                actions.add('deleted')
                records.pop(0)
                checkpoint(key, records, previous, previous)
            del state['events'][key]
            write(state_path, state)
            if not had_events:
                actions.add('skipped')
            completed += 1
        except cal_google.CalendarAuthError:
            raise
        except Exception as exc:
            summary['failures'].append({'key': key, 'error': str(exc) if isinstance(exc, cal_google.CalendarError) else type(exc).__name__})
        finally:
            for action in actions:
                summary[action] += 1
    for key, row in changed.items():
        actions = set()
        try:
            _remaining(deadline)
            decision = decisions[key]
            if decision.get('judge_fallback'):
                summary['skipped'] += 1
                summary['failures'].append({'key': key, 'error': 'KingoGPT 판단 실패; 다음 실행에서 재시도'})
                continue  # Never delete old events or mark a fallback as processed.
            previous = state['events'].get(key, {})
            records = list(_records(previous))
            desired = decision['events']
            matches, unmatched = _match_events(records, desired)
            desired_indices = []
            for index, extracted in enumerate(desired):
                _remaining(deadline)
                event = _event(key, index, extracted, row)
                matched_index = matches[index]
                if matched_index is not None:
                    result = client.update_event(calendar_id, records[matched_index]['event_id'], event)
                    records[matched_index] = {'event_id': result['id'], 'extracted': extracted}
                    desired_indices.append(matched_index)
                    actions.add('updated')
                else:
                    result = client.create_event(calendar_id, event)
                    desired_indices.append(len(records))
                    records.append({'event_id': result['id'], 'extracted': extracted})
                    actions.add('created')
                mutations += 1
                checkpoint(key, records, previous, row)
            # Desired order is persisted only after updates/creates finish;
            # intermediate checkpoints retain every not-yet-deleted record.
            records = [records[index] for index in desired_indices + unmatched]
            if allow_deletions:
                while len(records) > len(desired):
                    _remaining(deadline)
                    client.delete_event(calendar_id, records[len(desired)]['event_id'])
                    mutations += 1
                    records.pop(len(desired))
                    actions.add('deleted')
                    checkpoint(key, records, previous, row)
            deferred_deletes = bool(unmatched) and not allow_deletions
            checkpoint(key, records, previous, row, decision, pending=deferred_deletes)
            if not actions:
                actions.add('skipped')
            completed += 1
        except cal_google.CalendarAuthError:
            raise
        except Exception as exc:
            summary['failures'].append({'key': key, 'error': str(exc) if isinstance(exc, cal_google.CalendarError) else type(exc).__name__})
        finally:
            for action in actions:
                summary[action] += 1
    state['last_sync'] = now()
    write(state_path, state)
    print(json.dumps(summary, ensure_ascii=False))
    return 1 if summary['failures'] and not (completed or mutations) else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description='iCampus 공지사항 날짜를 Google Calendar로 동기화')
    parser.add_argument('--dry-run', action='store_true', help='판단과 JSON 계획만 출력; 상태/캘린더 변경 없음')
    parser.add_argument('--budget', type=int, default=1200, help='전체 실행 예산(초)')
    parser.add_argument('--existing', action='store_true', help='오늘 정상 수집 결과 사용')
    auth = parser.add_mutually_exclusive_group()
    auth.add_argument('--auth-url', action='store_true')
    auth.add_argument('--auth-code', metavar='CODE')
    auth.add_argument('--check-auth', action='store_true')
    args = parser.parse_args(argv)
    if args.auth_url or args.auth_code or args.check_auth:
        if args.dry_run:
            parser.error('--dry-run은 인증 설정 옵션과 함께 사용할 수 없습니다.')
        options = ['--auth-url'] if args.auth_url else ['--auth-code', args.auth_code] if args.auth_code else ['--check']
        return cal_google.main(options)
    if args.budget <= 0:
        parser.error('--budget은 양수여야 합니다.')
    os.umask(0o077)
    # One shared flock for real/preview runs. A temporary-directory lock keeps
    # dry runs from creating or modifying any HERMES_HOME state files.
    digest = hashlib.sha256(str((PROJECT / 'state/icampus').resolve()).encode()).hexdigest()
    lock_path = Path(tempfile.gettempdir()) / ('hermes-cal-' + digest + '.lock')
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print('iCampus Calendar 동기화가 이미 실행 중입니다.', file=sys.stderr)
                return 2
            return run(existing=args.existing, dry_run=args.dry_run, budget=args.budget)
    except cal_google.CalendarAuthError as exc:
        print(str(exc), file=sys.stderr)
        return 3
    except Exception as exc:
        message = str(exc) if isinstance(exc, cal_google.CalendarError) else type(exc).__name__
        print(json.dumps({'failures': [{'error': message}]}, ensure_ascii=False))
        return 1


if __name__ == '__main__':
    sys.exit(main())
