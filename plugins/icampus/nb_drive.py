"""Upload selected iCampus files to the Google Drive bridge with rclone."""
from __future__ import annotations
import json
import shutil
import subprocess
import time
import re
import unicodedata
from collections import Counter
from pathlib import Path

from plugins.icampus.nb_files import safe_filename

DESTINATION = 'muse:SERVER-MIRROR/icampus/'
RCLONE_HELP = 'rclone was not found on PATH. Install rclone and configure a remote named muse with rclone config.'


class DriveError(RuntimeError):
    """An operator-readable upload error without third-party output."""


def require_rclone():
    executable = shutil.which('rclone')
    if executable is None:
        raise DriveError(RCLONE_HELP)
    return executable


def course_label(name):
    """Readable subject name, without the collector's code/section/teacher tail."""
    name = unicodedata.normalize('NFC', str(name))
    name = re.sub(r'_[A-Za-z]+\d+_[A-Za-z0-9]+(?:\([^)]*\))?$', '', name)
    name = re.sub(r'[/\\]', ' - ', name)
    return safe_filename(' '.join(name.split()))


def course_labels(courses, saved_courses=None):
    saved = saved_courses or {}
    names = {str(row['id']): course_label(row.get('name') or row['id'])
             for row in courses if isinstance(row, dict) and 'id' in row}
    reserved = {}
    for cid, row in saved.items():
        if row.get('drive_folder_name'):
            label = course_label(row['drive_folder_name'])
            if label in reserved:
                raise DriveError('Saved iCampus course folders overlap; repair course state before syncing')
            reserved[label] = str(cid)
    labels = {}
    counts = Counter(names.values())
    natural_labels = set(names.values())
    for cid, name in sorted(names.items()):
        course_destination(cid)  # Bound IDs before reserving suffix bytes.
        label = course_label(saved[cid]['drive_folder_name']) if saved.get(cid, {}).get('drive_folder_name') else name
        if not saved.get(cid, {}).get('drive_folder_name'):
            if counts[name] > 1 or label in reserved:
                number = 0
                while True:
                    number += 1
                    suffix = f' ({cid})' if number == 1 else f' ({cid}-{number})'
                    stem = name
                    while len((stem + suffix).encode('utf-8')) > 150:
                        stem = stem[:-1]
                    label = stem + suffix
                    if label not in reserved and label not in natural_labels:
                        break
        labels[cid] = label
        reserved[label] = cid
    return labels


def course_destination(course_id, course_name=None):
    """Use course IDs internally and readable subject names in Drive."""
    cid = str(course_id)
    if not re.fullmatch(r'[0-9]{1,20}', cid):
        raise DriveError('Invalid iCampus course ID')
    return DESTINATION + course_label(course_name if course_name else cid) + '/'


def upload_file(course_id, file_path, course_folder, *, deadline=None, course_name=None):
    """Copy one survivor, preserving its name and path beneath course_folder.

    rclone copy compares existing files and skips identical content on retries.
    It never deletes remote files. No local success cache bypasses that check.
    """
    executable = require_rclone()
    path = Path(file_path).resolve()
    try:
        relative = path.relative_to(Path(course_folder).resolve())
    except ValueError:
        raise DriveError('Upload file must be inside its course folder') from None
    if not path.is_file():
        raise DriveError('Upload file does not exist')
    destination = course_destination(course_id, course_name)
    if relative.parent != Path('.'):
        destination += relative.parent.as_posix() + '/'
    timeout = None if deadline is None else deadline - time.monotonic()
    if timeout is not None and timeout <= 0:
        raise DriveError('Google Drive upload time budget exceeded')
    try:
        result = subprocess.run([executable, 'copy', str(path), destination, '--checksum'],
                                capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise DriveError(RCLONE_HELP) from None
    except subprocess.TimeoutExpired:
        raise DriveError('Google Drive upload time budget exceeded') from None
    if result.returncode:
        # rclone output can contain private paths or authenticated URLs.
        raise DriveError(f'rclone copy failed (exit {result.returncode}). Check the configured muse remote.')
    return destination + relative.name


def move_file(source, destination, *, deadline=None):
    """Keep an edited notice's single file when its readable title changes."""
    for path in (source, destination):
        if (not path.startswith(DESTINATION) or '\\' in path or
                any(part in ('', '.', '..') for part in path[len(DESTINATION):].split('/'))):
            raise DriveError('Notice move must stay inside the iCampus Drive folder')
    timeout = None if deadline is None else deadline - time.monotonic()
    if timeout is not None and timeout <= 0:
        raise DriveError('Google Drive upload time budget exceeded')
    try:
        result = subprocess.run([require_rclone(), 'moveto', source, destination],
                                capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise DriveError(RCLONE_HELP) from None
    except subprocess.TimeoutExpired:
        raise DriveError('Google Drive upload time budget exceeded') from None
    if result.returncode:
        # A crash can occur after moveto succeeds but before its checkpoint.
        # Only a positively missing source AND an existing target prove that
        # move completed; authentication/network errors must remain failures.
        if not _remote_file_exists(source, deadline):
            if _remote_file_exists(destination, deadline):
                return
        raise DriveError(f'rclone notice move failed (exit {result.returncode}). Check the configured muse remote.')


def _remote_file_exists(path, deadline):
    timeout = None if deadline is None else deadline - time.monotonic()
    if timeout is not None and timeout <= 0:
        raise DriveError('Google Drive upload time budget exceeded')
    try:
        result = subprocess.run([require_rclone(), 'lsjson', path, '--stat'],
                                capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise DriveError(RCLONE_HELP) from None
    except subprocess.TimeoutExpired:
        raise DriveError('Google Drive upload time budget exceeded') from None
    if result.returncode in (3, 4):
        return False
    if result.returncode:
        raise DriveError(f'rclone notice lookup failed (exit {result.returncode})')
    try:
        if json.loads(result.stdout)['IsDir'] is not False:
            raise DriveError('Notice path must name a file')
        return True
    except (ValueError, KeyError, TypeError):
        raise DriveError('Invalid rclone notice lookup response') from None
