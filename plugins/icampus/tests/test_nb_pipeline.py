"""Offline regressions for material checkpoints, Drive retries and untrusted names."""
import contextlib
import hashlib
import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

from plugins.icampus import icampus, nb_drive, nb_files, nb_notices, nb_sync


def collected(items, courses=None):
    return {'checked_at': icampus.now(), 'status': 'collected',
            'courses': courses or [{'id': 7, 'name': 'Subject'}], 'items': items}


def material(cid=7, fid=12, **extra):
    return {'kind': 'file', 'course_id': cid, 'file_id': fid,
            'filename': 'lecture.txt', 'updated_at': 'v1', **extra}


@pytest.fixture
def pipeline(isolated_home, monkeypatch):
    root = isolated_home / 'state/icampus'
    root.mkdir(parents=True)
    monkeypatch.setattr(nb_sync, 'PROJECT', isolated_home)
    monkeypatch.setattr(nb_sync, 'require_rclone', lambda: '/mock/rclone')
    monkeypatch.setattr(nb_drive, 'require_rclone', lambda: '/mock/rclone')
    monkeypatch.setattr(nb_sync, 'authenticated', lambda *args: contextlib.nullcontext(object()))
    downloads, commands = [], []

    def download(meta, auth, folder):
        downloads.append(nb_files.file_key(meta))
        path = Path(folder) / (nb_files.file_key(meta).replace(':', '-') + '.txt')
        path.write_text('identical material')
        meta.update(path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())

    def run(command, **kwargs):
        commands.append(command)
        return Mock(returncode=0)

    monkeypatch.setattr(nb_sync, 'download', download)
    monkeypatch.setattr(nb_drive.subprocess, 'run', run)
    return root, downloads, commands


def test_changed_material_is_retried_but_unchanged_material_is_skipped(pipeline, capsys):
    root, downloads, commands = pipeline
    for version, expected in [('v1', 1), ('v1', 0), ('v2', 1), ('v2', 0)]:
        icampus.write(root / 'last-collected.json', collected([material(updated_at=version)]))
        assert nb_sync.main(['--existing']) == 0
        assert json.loads(capsys.readouterr().out)['uploaded'] == expected
    assert downloads == ['7:12', '7:12']
    assert len(commands) == 2


def test_identical_content_keeps_both_course_checkpoints_without_seen_file(pipeline, capsys):
    root, downloads, commands = pipeline
    icampus.write(root / 'last-collected.json', collected([material(), material(cid=8)]))
    assert nb_sync.main(['--existing']) == 0
    capsys.readouterr()
    state = icampus.load(root / 'drive.json')
    assert len(state['uploaded']) == 2
    (root / 'drive-seen.json').unlink()
    assert nb_sync.main(['--existing']) == 0
    assert json.loads(capsys.readouterr().out)['uploaded'] == 0
    assert downloads == ['7:12', '8:12']


def test_material_upload_failure_resumes_only_failed_file(pipeline, monkeypatch, capsys):
    root, downloads, commands = pipeline
    icampus.write(root / 'last-collected.json', collected([material(), material(fid=13)]))
    real_upload = nb_sync.upload_file

    def upload(cid, path, *args, **kwargs):
        if '13' in path.name:
            raise nb_drive.DriveError('synthetic failure')
        return real_upload(cid, path, *args, **kwargs)

    monkeypatch.setattr(nb_sync, 'upload_file', upload)
    assert nb_sync.main(['--existing']) == 1
    result = json.loads(capsys.readouterr().out)
    assert result['uploaded'] == 1 and len(result['failures']) == 1
    assert icampus.load(root / 'drive.json')['last_sync'] is None
    monkeypatch.setattr(nb_sync, 'upload_file', real_upload)
    assert nb_sync.main(['--existing']) == 0
    assert json.loads(capsys.readouterr().out)['uploaded'] == 1
    assert downloads == ['7:12', '7:13', '7:13']
    assert icampus.load(root / 'drive.json')['last_sync']


def test_legacy_digest_state_rechecks_once_then_migrates(pipeline, capsys):
    root, downloads, commands = pipeline
    digest = 'a' * 64
    icampus.write(root / 'drive.json', {'courses': {}, 'uploaded': {
        digest: {'course_id': '7', 'file_id': '12', 'filename': 'lecture.txt'}}, 'last_sync': None})
    icampus.write(root / 'drive-seen.json', {'7:12': {'reason': '업로드 완료'}})
    icampus.write(root / 'last-collected.json', collected([material()]))
    assert nb_sync.main(['--existing']) == 0
    assert json.loads(capsys.readouterr().out)['uploaded'] == 1
    assert nb_sync.main(['--existing']) == 0
    assert json.loads(capsys.readouterr().out)['uploaded'] == 0
    assert downloads == ['7:12']


def test_rclone_uses_content_comparison_for_new_staging_mtimes(pipeline, capsys):
    root, _, commands = pipeline
    icampus.write(root / 'last-collected.json', collected([material()]))
    assert nb_sync.main(['--existing']) == 0
    capsys.readouterr()
    assert '--checksum' in commands[0]


@pytest.mark.parametrize('crash', [False, True])
def test_lecture_failures_preserve_previous_success_checkpoint(pipeline, monkeypatch, capsys, crash):
    from plugins.icampus import nb_lectures
    root, _, _ = pipeline
    icampus.write(root / 'last-collected.json', collected([]))
    previous = '2026-01-01T00:00:00+09:00'
    icampus.write(root / 'drive.json', {'courses': {}, 'uploaded': {}, 'last_sync': previous})

    def lectures(*args, **kwargs):
        if crash:
            raise RuntimeError('private signed URL must not appear in output')
        return {'done': 0, 'failed': 1, 'failures': [{'reason': 'upload-failed'}]}

    monkeypatch.setattr(nb_lectures, 'run_collection', lectures)
    assert nb_sync.main(['--existing', '--lectures']) == 1
    output = capsys.readouterr().out
    assert json.loads(output)['failures']
    assert 'private signed URL' not in output
    state = icampus.load(root / 'drive.json')
    assert state['last_sync'] == previous
    assert state['last_status'] == 'partial'


@pytest.mark.parametrize('names', [
    ['Subject', 'Subject', 'Subject (8)'],
    ['긴이름' * 100, '긴이름' * 100, 'Other'],
])
def test_course_labels_are_unique_even_after_truncation(names):
    courses = [{'id': cid, 'name': name} for cid, name in zip([7, 8, 9], names)]
    labels = nb_drive.course_labels(courses)
    assert len(set(labels.values())) == 3
    assert nb_drive.course_labels(list(reversed(courses))) == labels
    assert all(len(name.encode()) <= 150 for name in labels.values())


def test_new_course_does_not_reuse_an_archived_folder():
    saved = {'1': {'drive_folder_name': 'Subject'}}
    assert nb_drive.course_labels([{'id': 7, 'name': 'Subject'}], saved)['7'] != 'Subject'


@pytest.mark.parametrize('bad_id', ['../7', '7/8', '7' * 200, '٧'])
def test_untrusted_course_and_notice_ids_are_bounded_ascii(bad_id):
    with pytest.raises(nb_drive.DriveError):
        nb_drive.course_destination(bad_id)
    with pytest.raises(nb_drive.DriveError):
        nb_notices.notice_id({'notice_id': bad_id})


@pytest.mark.parametrize('filename', ['../../outside.txt', r'..\outside.txt', '\x00bad\nname.pdf', '.' * 5, '강의' * 200 + '.pdf'])
def test_download_filename_stays_one_bounded_component(filename):
    name = nb_files.safe_filename(filename)
    assert name not in ('', '.', '..')
    assert '/' not in name and '\\' not in name
    assert all(ord(char) >= 32 and ord(char) != 127 for char in name)
    assert len(name.encode()) <= 150


@pytest.mark.parametrize('outcome', ['stream_failure', 'html', 'empty', 'deadline'])
def test_failed_download_never_leaves_a_completed_file(tmp_path, monkeypatch, outcome):
    meta = material()
    session = Mock()
    response = Mock(status_code=200, url='https://files.example.test/lecture')
    response.headers = {'Content-Type': 'application/pdf'}
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)

    def chunks(*_):
        if outcome == 'stream_failure':
            yield b'partial'
            raise requests.ConnectionError('synthetic connection failure')
        if outcome == 'html':
            yield b'<html>Sign in</html>'
        if outcome == 'deadline':
            monkeypatch.setattr(nb_files.time, 'monotonic', lambda: 10**12)
            yield b'late'

    response.iter_content.side_effect = chunks
    session.get.return_value = response
    monkeypatch.setattr(nb_files.Client, 'get', lambda *_: ({'url': response.url}, None))
    with pytest.raises(icampus.CollectionError):
        nb_files.download(meta, session, tmp_path)
    assert not any(path.is_file() for path in tmp_path.rglob('*'))
    assert 'path' not in meta and 'sha256' not in meta


def test_upload_timeout_never_reports_success(tmp_path, monkeypatch):
    path = tmp_path / 'lecture.txt'
    path.write_text('content')
    monkeypatch.setattr(nb_drive, 'require_rclone', lambda: '/mock/rclone')
    monkeypatch.setattr(nb_drive.subprocess, 'run', Mock(side_effect=subprocess.TimeoutExpired('rclone', 1)))
    with pytest.raises(nb_drive.DriveError, match='time budget'):
        nb_drive.upload_file(7, path, tmp_path, deadline=nb_drive.time.monotonic() + 1)


def test_notice_rename_recovers_after_remote_move_before_checkpoint(pipeline, monkeypatch, capsys, notice):
    root, _, commands = pipeline
    remote = {}
    transfers = []

    def run(command, **kwargs):
        operation, source = command[1:3]
        if operation == 'copy':
            target = command[3] + Path(source).name
            content = Path(source).read_text()
            if remote.get(target) != content:
                transfers.append(target)
                remote[target] = content
            return Mock(returncode=0)
        if operation == 'moveto':
            target = command[3]
            if source not in remote:
                return Mock(returncode=4)
            remote[target] = remote.pop(source)
            if crash[0]:
                crash[0] = False
                raise KeyboardInterrupt()  # Remote success, no following Python checkpoint.
            return Mock(returncode=0)
        if operation == 'lsjson':
            if source in remote:
                return Mock(returncode=0, stdout=json.dumps({'IsDir': False}))
            return Mock(returncode=4, stdout='')
        raise AssertionError(operation)

    crash = [False]
    monkeypatch.setattr(nb_drive.subprocess, 'run', run)
    icampus.write(root / 'last-collected.json', collected([notice]))
    assert nb_sync.main(['--existing']) == 0
    capsys.readouterr()
    crash[0] = True
    icampus.write(root / 'last-collected.json', collected([{**notice, 'title': 'Second title'}]))
    with pytest.raises(KeyboardInterrupt):
        nb_sync.main(['--existing'])
    capsys.readouterr()
    assert icampus.load(root / 'drive.json')['last_status'] == 'partial'
    # The LMS title can change again before recovery; first finish the pending move.
    icampus.write(root / 'last-collected.json', collected([{**notice, 'title': 'Third title'}]))
    assert nb_sync.main(['--existing']) == 0
    capsys.readouterr()
    assert len(remote) == 1
    assert 'Third title' in next(iter(remote))
    assert len(transfers) == 2


def test_long_extension_is_truncated_without_copying_part_into_stem():
    assert nb_files.safe_filename('lecture.verylongextension') == 'lecture.verylongext'


@pytest.mark.parametrize('tail', ['../outside.md', 'Subject/../../outside.md', 'Subject/./file.md', '/file.md', 'Subject\\file.md'])
def test_notice_move_cannot_escape_mirror(tail):
    with pytest.raises(nb_drive.DriveError, match='stay inside'):
        nb_drive.move_file(nb_drive.DESTINATION + tail, nb_drive.DESTINATION + 'Subject/safe.md')


def test_notice_export_removes_url_credentials_before_writing(tmp_path, notice):
    url = ('https://fake-user:fake-password@files.example.test/material?'  # antislop: ignore[hardcoded-secret] - synthetic offline test fixture.
           'token=fake-token&api_key=fake-key&X-Amz-Credential=fake-credential&download=1')
    export = nb_notices.plan_notices(collected([{**notice, 'url': url, 'body': 'See ' + url}]))[0]
    path = nb_notices.write_notices(export, tmp_path)
    content = path.read_text()
    assert 'https://files.example.test/material?download=1' in content
    assert 'fake-' not in content


@pytest.mark.parametrize('value', ['https://[broken', 'https://[::invalid]/file'])
def test_malformed_urls_are_redacted_without_crashing(value):
    assert icampus.safe_url(value) == ''


def test_saved_overlapping_course_folders_fail_before_upload():
    saved = {'7': {'drive_folder_name': 'Subject'}, '8': {'drive_folder_name': 'Subject'}}
    with pytest.raises(nb_drive.DriveError, match='overlap'):
        nb_drive.course_labels([{'id': 7, 'name': 'Subject'}], saved)


@pytest.mark.parametrize('outcomes', [
    [(1, ''), (1, '')],  # Failed move and failed source lookup: not a missing file.
    [(1, ''), (3, ''), (3, '')],  # Both missing: cannot claim success.
    [(1, ''), (3, ''), (0, '{invalid')],
    [(1, ''), (3, ''), (0, '{"IsDir":true}')],
    [(1, ''), (0, '{"IsDir":true}')],
])
def test_failed_notice_moves_require_positive_recovery_evidence(monkeypatch, outcomes):
    monkeypatch.setattr(nb_drive, 'require_rclone', lambda: '/mock/rclone')
    run = Mock(side_effect=[Mock(returncode=code, stdout=out) for code, out in outcomes])
    monkeypatch.setattr(nb_drive.subprocess, 'run', run)
    with pytest.raises(nb_drive.DriveError):
        nb_drive.move_file(nb_drive.DESTINATION + 'Subject/old.md', nb_drive.DESTINATION + 'Subject/new.md')
    assert run.call_count == len(outcomes)


def test_budget_expiry_keeps_completed_materials_and_reports_partial(pipeline, monkeypatch, capsys):
    root, downloads, _ = pipeline
    icampus.write(root / 'last-collected.json', collected([material(), material(fid=13)]))
    real_upload = nb_sync.upload_file

    def upload(cid, path, *args, **kwargs):
        if '13' in path.name:
            raise nb_sync.BudgetExpired()
        return real_upload(cid, path, *args, **kwargs)

    monkeypatch.setattr(nb_sync, 'upload_file', upload)
    assert nb_sync.main(['--existing']) == 1
    result = json.loads(capsys.readouterr().out)
    assert result['uploaded'] == 1 and result['failures'][0]['stage'] == 'budget'
    state = icampus.load(root / 'drive.json')
    assert list(state['uploaded']) == ['7:12']
    assert state['last_sync'] is None and state['last_status'] == 'partial'


def test_seen_write_failure_does_not_advance_success_timestamp(pipeline, monkeypatch, capsys):
    root, _, _ = pipeline
    icampus.write(root / 'last-collected.json', collected([]))
    real_write = nb_sync.write

    def write(path, value):
        if path.name == 'drive-seen.json':
            raise OSError('synthetic disk failure')
        return real_write(path, value)

    monkeypatch.setattr(nb_sync, 'write', write)
    assert nb_sync.main(['--existing']) == 1
    result = json.loads(capsys.readouterr().out)
    assert result['failures'] == [{'stage': 'state', 'reason': 'OSError'}]
    state = icampus.load(root / 'drive.json')
    assert state['last_sync'] is None and state['last_status'] == 'partial'


def test_course_labels_are_reserved_before_first_upload(pipeline, monkeypatch, capsys):
    root, _, commands = pipeline
    courses = [{'id': 7, 'name': 'Subject'}, {'id': 8, 'name': 'Subject'}]
    icampus.write(root / 'last-collected.json', collected([material()], courses))
    real_upload = nb_sync.upload_file
    monkeypatch.setattr(nb_sync, 'upload_file', Mock(side_effect=nb_drive.DriveError('synthetic failure')))
    assert nb_sync.main(['--existing']) == 1
    capsys.readouterr()
    saved_label = icampus.load(root / 'drive.json')['courses']['7']['drive_folder_name']
    assert saved_label == 'Subject (7)'
    # Removing the other section from the next inventory cannot change the path.
    icampus.write(root / 'last-collected.json', collected([material()]))
    monkeypatch.setattr(nb_sync, 'upload_file', real_upload)
    assert nb_sync.main(['--existing']) == 0
    capsys.readouterr()
    assert commands[-1][3] == nb_drive.DESTINATION + saved_label + '/'


def test_modified_material_failure_keeps_old_revision_retryable(pipeline, monkeypatch, capsys):
    root, downloads, _ = pipeline
    icampus.write(root / 'last-collected.json', collected([material()]))
    assert nb_sync.main(['--existing']) == 0
    capsys.readouterr()
    before = icampus.load(root / 'drive.json')
    icampus.write(root / 'last-collected.json', collected([material(updated_at='v2')]))
    real_upload = nb_sync.upload_file
    monkeypatch.setattr(nb_sync, 'upload_file', Mock(side_effect=nb_drive.DriveError('synthetic failure')))
    assert nb_sync.main(['--existing']) == 1
    capsys.readouterr()
    failed = icampus.load(root / 'drive.json')
    assert failed['uploaded'] == before['uploaded']
    assert failed['last_sync'] == before['last_sync']
    monkeypatch.setattr(nb_sync, 'upload_file', real_upload)
    assert nb_sync.main(['--existing']) == 0
    capsys.readouterr()
    assert downloads == ['7:12'] * 3
    assert icampus.load(root / 'drive.json')['uploaded'] != before['uploaded']


def test_partial_collector_run_keeps_last_complete_inventory(tmp_path, monkeypatch, http_transport):
    _, responses = http_transport
    root = tmp_path / 'collector'
    previous = {'checked_at': 'previous-success', 'status': 'collected', 'items': []}
    icampus.write(root / 'last-collected.json', previous)
    session = requests.Session()
    monkeypatch.setattr(icampus, 'authenticated', lambda *args: contextlib.nullcontext((None, object(), session)))
    monkeypatch.setattr(icampus, 'current_courses', lambda rows: rows)
    monkeypatch.setattr(icampus, 'module_data', lambda *args: {'modules': [], 'menu': [], 'absent': True})
    monkeypatch.setattr(icampus, 'board_data', lambda *args: ([], {'course_id': 7, 'kind': 'board', 'count': 0}))
    monkeypatch.setattr(icampus.time, 'sleep', lambda *_: None)
    responses.extend([(200, [{'id': 7, 'name': 'Synthetic course', 'term': {'name': 'Synthetic term'}}]),
                      (200, []), (200, []), (200, []), (200, []),
                      (500, {}), (500, {}), (500, {}), (200, []), (200, {'syllabus_body': ''})])
    snapshot, data = icampus.collect(root, tmp_path / 'fake-credentials.json')
    assert data['status'] == 'partial' and data['incomplete_sections'] == ['7:file']
    assert icampus.load(root / 'last-collected.json') == previous
    assert icampus.load(snapshot / 'data.json')['status'] == 'partial'


def test_collector_timeout_is_bounded_and_does_not_publish_signed_url(monkeypatch, http_transport):
    calls, responses = http_transport
    monkeypatch.setattr(icampus.time, 'sleep', lambda *_: None)
    responses.extend([requests.Timeout('https://fake-user:fake-password@example.test/?token=fake-token')] * 3)  # antislop: ignore[hardcoded-secret] - synthetic offline test fixture.
    client = icampus.Client(requests.Session(), icampus.time.monotonic() + 30)
    with pytest.raises(icampus.CollectionError, match='^Timeout$'):
        client.get('/api/v1/courses')
    assert len(calls) == 3 and client.audit == []


def test_staging_disk_failure_cannot_mark_run_complete(pipeline, monkeypatch, capsys):
    root, _, _ = pipeline
    icampus.write(root / 'last-collected.json', collected([material()]))
    monkeypatch.setattr(nb_sync.tempfile, 'TemporaryDirectory', Mock(side_effect=OSError('synthetic disk failure')))
    assert nb_sync.main(['--existing']) == 1
    result = json.loads(capsys.readouterr().out)
    assert result['failures'] == [{'stage': 'sync', 'reason': 'OSError'}]
    state = icampus.load(root / 'drive.json')
    assert state['last_sync'] is None and state['last_status'] == 'partial'
