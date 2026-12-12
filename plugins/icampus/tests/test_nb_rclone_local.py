"""Optional rclone integration using temporary local paths and an empty config."""
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from plugins.icampus import nb_drive

REAL_RUN = subprocess.run


@pytest.fixture
def local_drive(tmp_path, monkeypatch):
    executable = os.environ.get('ICAMPUS_TEST_RCLONE') or shutil.which('rclone')
    if not executable:
        pytest.skip('rclone test binary unavailable; set ICAMPUS_TEST_RCLONE')
    monkeypatch.setenv('RCLONE_CONFIG', os.devnull)
    monkeypatch.setenv('RCLONE_CACHE_DIR', str(tmp_path / 'cache'))
    monkeypatch.setattr(nb_drive, 'require_rclone', lambda: executable)
    # Only this local-backend integration may launch a subprocess. All remote
    # destinations are replaced by temporary filesystem paths; no account config.
    monkeypatch.setattr(nb_drive.subprocess, 'run', REAL_RUN)
    remote = tmp_path / 'remote'
    remote.mkdir()
    monkeypatch.setattr(nb_drive, 'DESTINATION', str(remote) + '/')
    return remote


def test_real_rclone_checksum_skips_recreated_staging_and_copies_edits(local_drive, tmp_path):
    staged = tmp_path / 'staged'
    staged.mkdir()
    source = staged / 'lecture.txt'
    source.write_text('first')
    os.utime(source, (1000000000, 1000000000))
    target = Path(nb_drive.upload_file(7, source, staged, course_name='Subject'))
    assert target.read_text() == 'first'
    previous_mtime = target.stat().st_mtime_ns
    os.utime(source, (1000001000, 1000001000))
    nb_drive.upload_file(7, source, staged, course_name='Subject')
    assert target.stat().st_mtime_ns == previous_mtime
    source.write_text('other')  # Same length, different checksum.
    nb_drive.upload_file(7, source, staged, course_name='Subject')
    assert target.read_text() == 'other'
    assert list(local_drive.rglob('lecture.txt')) == [target]


def test_real_rclone_completed_move_is_retryable(local_drive):
    source, target = local_drive / 'old.md', local_drive / 'new.md'
    source.write_text('notice')
    nb_drive.move_file(str(source), str(target))
    nb_drive.move_file(str(source), str(target))
    assert not source.exists() and target.read_text() == 'notice'
    with pytest.raises(nb_drive.DriveError):
        nb_drive.move_file(str(source), str(local_drive / 'also-missing.md'))
