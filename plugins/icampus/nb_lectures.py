"""Caption-first LearningX transcripts, processed as sequential offline batch jobs.

Run on the host: ./run -m plugins.icampus.nb_lectures
Delivery ends at the Drive SERVER-MIRROR/icampus/<course>/ destination via
nb_drive.upload_file; a lecture is done only after upload succeeds. "Server
mirror" means that Drive upload destination. NEVER write transcripts into the
server's local ~/workspace/server-mirror folder: it is a one-way Drive->server
mirror and local-only files there get deleted. --out-dir is a test-only escape
hatch for a different local directory. Media exists only in one temporary job.
All browser, HTTP, media, STT and upload boundaries can be replaced offline.
"""
from __future__ import annotations
import logging

import argparse
import contextlib
import fcntl
import html
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol
from urllib.parse import urljoin, urlsplit

from plugins.icampus.icampus import BASE, PROJECT, authenticated, load, now, write
from plugins.icampus.nb_files import safe_filename
from plugins.icampus.nb_drive import course_labels, upload_file
from plugins.icampus.nb_translate import TranslationError

DEFAULT_DISK_FLOOR = 5 * 1024**3
VIDEO_TYPES = {'video', 'movie', 'everlec', 'screenlecture'}
PLAY_HINT = '[id*="vc-vplay-btn-container"]'
PLAY_CONTROLS = ('.vc-front-screen-play-btn', '.vc-front-mixed-play-btn',
                 '.vc-front-multi-play-btn', PLAY_HINT)
HINTS = PLAY_HINT + ', [class*="dragfree"]'
MAX_TEXT = 8 * 1024**2


class LectureError(RuntimeError):
    """Only fixed reason codes may leave the adapter boundary."""
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


class STTUnavailable(LectureError):
    def __init__(self):
        super().__init__('stt-unavailable')


@dataclass(frozen=True)
class Segment:
    start: float | None
    text: str


class STT(Protocol):
    def transcribe(self, audio_path: Path, *, language=None) -> list[Segment]: ...  # antislop: ignore[stub-body] - Protocol method implemented by the injected STT adapter.


def _cuda_device_count():
    """Lazy optional probe; caption-only jobs never import the STT backend."""
    import ctranslate2
    return ctranslate2.get_cuda_device_count()


def resolve_stt_config(device='auto', compute_type=None, *, probe=None):
    """Resolve device/compute using an injectable zero-argument CUDA count probe.

    A missing/broken probe means CUDA is unavailable. Explicit CUDA fails closed;
    auto can use CPU. Model selection is independent of this resolution.
    """
    if device not in ('auto', 'cpu', 'cuda'):
        raise ValueError('invalid STT device')
    if device != 'cpu':
        try:
            available = (probe or _cuda_device_count)() > 0
        except Exception:
            logging.getLogger(__name__).warning('CUDA availability probe failed; treating CUDA as unavailable.')
            available = False
        if device == 'cuda' and not available:
            raise STTUnavailable()
        device = 'cuda' if available else 'cpu'
    if compute_type is None:
        compute_type = 'float16' if device == 'cuda' else 'int8'
    return device, compute_type


class FasterWhisperSTT:
    """CPU/int8 by default. Pre-cache the model on the host; no implicit fetch."""
    def __init__(self, model='small', language='ko', device='cpu', compute_type=None, *, probe=None):
        self.model = model
        self.language = language
        self.device = device
        self.compute_type = compute_type
        self.probe = probe
        self._engine = None

    def transcribe(self, audio_path, *, language=None):
        if self._engine is None:
            try:
                device, compute_type = resolve_stt_config(self.device, self.compute_type, probe=self.probe)
                from faster_whisper import WhisperModel
                self._engine = WhisperModel(self.model, device=device,
                                            compute_type=compute_type, local_files_only=True)
            except Exception:
                raise STTUnavailable() from None
        try:
            segments, _ = self._engine.transcribe(str(audio_path), language=language or self.language,
                                                  task='transcribe', vad_filter=True)
            return [Segment(s.start, s.text) for s in segments]
        except Exception:
            raise LectureError('stt-failed') from None


class FakeSTT:
    def __init__(self, segments=None):
        self.segments = segments if segments is not None else [Segment(0, '첫 문장.'), Segment(65, '다음 문장.')]
        self.calls = []

    def transcribe(self, audio_path, *, language=None):
        self.calls.append(Path(audio_path))
        return list(self.segments)


def _text(value):
    value = re.sub(r'<(?:br|/p)\s*/?>', '\n\n', str(value), flags=re.I)
    value = html.unescape(re.sub(r'<[^>]*>', '', value))
    return '\n\n'.join(' '.join(p.split()) for p in re.split(r'\n\s*\n', value) if p.strip())


def _seconds(value):
    fields = str(value).replace(',', '.').split(':')
    total = 0.0
    for part in fields:
        total = total * 60 + float(part)
    if not math.isfinite(total) or total < 0:
        raise ValueError('invalid timestamp')
    return total


def parse_captions(body):
    """VTT/SRT cues or JSON {segments|captions|cues: [{start,text}]}.

    Also accepts YouTube-style JSON events (tStartMs/segs/utf8). Unknown or
    malformed formats fail closed instead of silently invoking a video download.
    """
    try:
        body = body.lstrip('\ufeff').replace('\r\n', '\n').replace('\r', '\n').strip()
        segments = []
        if body.startswith(('{', '[')):
            data = json.loads(body)
            rows = data if isinstance(data, list) else next(
                (data[k] for k in ('segments', 'captions', 'cues', 'events') if k in data), [])
            for row in rows:
                text = row.get('text')
                if text is None:
                    text = ''.join(s.get('utf8', '') for s in row.get('segs', []))
                start = row.get('start', row.get('startTime'))
                if 'tStartMs' in row:
                    start = float(row['tStartMs']) / 1000
                segments.append(Segment(None if start is None else _seconds(start), _text(text or '')))
        else:
            for block in re.split(r'\n\s*\n', body):
                lines = block.strip().splitlines()
                if not lines or re.match(r'^(WEBVTT|NOTE(?:\s|$)|STYLE$|REGION$)', lines[0]):
                    continue
                timing = next((i for i, line in enumerate(lines) if '-->' in line), None)
                if timing is None:
                    raise ValueError('not a cue')
                start, end = lines[timing].split('-->', 1)
                start = _seconds(start.strip())
                if _seconds(end.strip().split()[0]) < start:
                    raise ValueError('invalid cue range')
                segments.append(Segment(start, _text('\n'.join(lines[timing + 1:]))))
        segments = [s for s in segments if s.text]
        if not segments:
            raise ValueError('empty captions')
        return segments
    except (ValueError, TypeError, AttributeError, KeyError, StopIteration):
        raise LectureError('caption-parse-failed') from None


def _http_url(url):
    parsed = urlsplit(url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        raise LectureError('unsupported-url')
    return url


def _hls(url):
    return urlsplit(url).path.lower().endswith('.m3u8')


def hls_lines(body):
    lines = [line.strip() for line in body.lstrip('\ufeff').splitlines() if line.strip()]
    if not lines or lines[0] != '#EXTM3U':
        raise LectureError('invalid-playlist')
    # Conservatively reject *all* encrypted HLS, including AES-128. Never fetch keys.
    if any(line.startswith(('#EXT-X-KEY:', '#EXT-X-SESSION-KEY:')) and
           not re.search(r'(?:^|[:,])METHOD=NONE(?:,|$)', line) for line in lines):
        raise LectureError('protected-stream')
    if any(line.startswith(('#EXT-X-BYTERANGE:', '#EXT-X-I-FRAMES-ONLY')) for line in lines):
        raise LectureError('unsupported-playlist')
    return lines


def _attribute(line, name):
    match = re.search(r'(?:[:,])' + re.escape(name) + r'=(?:"([^"]*)"|([^,]*))', line)
    return (match[1] if match[1] is not None else match[2]) if match else None


def hls_captions(body, url):
    return [urljoin(url, _attribute(line, 'URI')) for line in hls_lines(body)
            if line.startswith('#EXT-X-MEDIA:') and _attribute(line, 'TYPE') == 'SUBTITLES'
            and _attribute(line, 'URI')]


@dataclass
class Resolved:
    captions: list[str] = field(default_factory=list)
    media: str | None = None
    duration: float | None = None
    protected: bool = False
    is_hls: bool = False
    referer: str | None = None


# Search ancestors of both owner-provided hints, then generic HTML media and
# caption anchors. No fixed nesting depth, player ID, iframe name or vendor host.
PLAYER_SCRIPT = r'''() => {
 const hints = [...document.querySelectorAll('[id*="vc-vplay-btn-container"], [class*="dragfree"]')];
 const roots = [];
 for (const hint of hints) for (let p = hint; p; p = p.parentElement) roots.push(p);
 roots.push(document);
 const tracks = new Set(), media = new Set(); let duration = null, protectedStream = false;
 for (const root of roots) {
  for (const t of root.querySelectorAll('track[src], a[href], [data-caption-url], [data-subtitle-url]')) {
   const u = t.getAttribute('data-caption-url') || t.getAttribute('data-subtitle-url') || t.src || t.href;
   if (u && (t.tagName === 'TRACK' && ['subtitles','captions',''].includes(t.kind) || /\.(vtt|srt|json)(\?|$)/i.test(u) || t.hasAttribute('data-caption-url') || t.hasAttribute('data-subtitle-url'))) tracks.add(new URL(u, document.baseURI).href);
  }
  for (const v of root.querySelectorAll('video, audio, source, [data-video-url], [data-hls-url], [data-media-url]')) {
   const u = v.currentSrc || v.src || v.getAttribute('data-video-url') || v.getAttribute('data-hls-url') || v.getAttribute('data-media-url');
   if (u && !u.startsWith('blob:')) media.add(new URL(u, document.baseURI).href);
   if (Number.isFinite(v.duration)) duration = v.duration;
   if (v.mediaKeys || v.hasAttribute('data-drm')) protectedStream = true;
  }
 }
 const playing = window.uniPlayerConfig && window.uniPlayerConfig._contentPlayingInfoData;
 const stories = playing ? Object.values(playing.storyList || {}).map(story => {
  const source = story.currentMainMedia || (story.mainMediaList && Object.values(story.mainMediaList.list || {})[0]) || {};
  const uri = source.desktopMediaUri || source.mobileMediaUri;
  return {intro: !!story.isIntro, duration: story.storyDuration,
          media: uri ? new URL(uri, document.baseURI).href : null};
 }) : [];
 return {captions: [...tracks], media: [...media], duration, stories, protected: protectedStream,
         hints: hints.length, gated: !!document.querySelector('input[type="password"]')};
}'''


def _placeholder_media(url):
    # UniPlayer initially exposes a silent one-second clip before a normal play.
    path = urlsplit(url).path.lower()
    return (path.endswith('/viewer/uniplayer/preloader.mp4') or
            bool(re.search(r'/settings/viewer/uniplayer/(?:intro|outro)[0-9]*\.mp4$', path)))


class BrowserResolver:
    def __init__(self, page, timeout=20):
        self.page = page
        self.timeout = timeout

    def resolve(self, item):
        if item.get('locked'):
            raise LectureError('protected-stream')
        page, context = self.page, self.page.context
        captured_tracks, captured_media = [], []
        referers = {}
        protected = False
        hls_urls = set()

        def intercept(route):
            nonlocal protected
            request = route.request
            path = urlsplit(request.url).path.lower()
            if re.search(r'(?:widevine|playready|/license(?:/|$))', path) or path.endswith('.mpd'):
                protected = True
                route.abort()
            elif _placeholder_media(request.url):
                # UniPlayer needs this tiny initialization clip to load its controls.
                route.continue_()
            elif request.resource_type == 'media' or re.search(r'\.(?:mp4|m4v|webm|m3u8|ts|m4s|aac)$', path):
                if not _placeholder_media(request.url):
                    captured_media.append(request.url)
                if path.endswith('.m3u8'):
                    hls_urls.add(request.url)
                # No player prefetch, even on the caption path.
                route.abort()
            else:
                route.continue_()

        def response(response):
            nonlocal protected
            kind = response.headers.get('content-type', '').lower()
            path = urlsplit(response.url).path.lower()
            if response.status in (401, 403):
                # A missing analytics permission must not condemn the lecture.
                if re.search(r'\.(?:vtt|srt|m3u8|mp4)$', path):
                    protected = True
            if response.status == 200:
                if re.search(r'\.(?:vtt|srt)$', path) or 'text/vtt' in kind:
                    captured_tracks.append(response.url)
                elif 'mpegurl' in kind:
                    captured_media.append(response.url)
                    hls_urls.add(response.url)

        context.route('**/*', intercept)
        page.on('response', response)
        try:
            page.goto(source_url(item), wait_until='domcontentloaded', timeout=45000)
            until = time.monotonic() + self.timeout
            clicked = set()
            media_seen_at = None
            while True:
                tracks, media, duration = list(captured_tracks), list(captured_media), None
                for frame in page.frames:
                    try:
                        info = frame.evaluate(PLAYER_SCRIPT)
                        protected = protected or info['protected'] or info['gated']
                        tracks.extend(info['captions'])
                        for url in info['captions'] + info['media']:
                            referers[url] = getattr(frame, 'url', page.url)
                        duration = info['duration'] if info['duration'] is not None else duration
                        stories = [s for s in info.get('stories', []) if not s['intro'] and s.get('media')]
                        if len(stories) > 1:
                            raise LectureError('multipart-player')
                        if stories:
                            media.extend(s['media'] for s in stories)
                            for story in stories:
                                referers[story['media']] = getattr(frame, 'url', page.url)
                            duration = stories[0].get('duration') or duration
                        else:
                            media.extend(url for url in info['media'] if not _placeholder_media(url))
                        # Starting the normal player can populate its source metadata.
                        if info['hints'] and not tracks and not media and frame not in clicked:
                            for selector in PLAY_CONTROLS:
                                control = frame.locator(selector).first
                                if control.count() and control.is_visible():
                                    control.click(timeout=3000)
                                    clicked.add(frame)
                                    break
                    except LectureError:
                        raise
                    except Exception:
                        # A navigating/cross-origin frame may detach; poll again.
                        logging.getLogger(__name__).warning('Could not inspect a lecture frame; retrying after navigation.')
                        continue
                if protected or re.search(r'(?:/login(?:/|$)|accounts\.google\.com)', getattr(page, 'url', '')):
                    raise LectureError('protected-stream')
                if media and media_seen_at is None:
                    media_seen_at = time.monotonic()
                # Track elements can be injected a moment after the source.
                ready = tracks or (media and time.monotonic() - media_seen_at >= 1)
                if ready or (media and time.monotonic() >= until):
                    # Prefer DOM caption tracks and playlist/MP4 URLs over segments.
                    tracks = list(dict.fromkeys(tracks))
                    media.sort(key=lambda u: 0 if _hls(u) or u in hls_urls else
                               1 if urlsplit(u).path.lower().endswith('.mp4') else 2)
                    return Resolved(tracks, media[0] if media else None, duration,
                                    is_hls=bool(media and (_hls(media[0]) or media[0] in hls_urls)),
                                    referer=referers.get(tracks[0] if tracks else media[0] if media else None))
                if time.monotonic() >= until:
                    raise LectureError('player-not-found')
                page.wait_for_timeout(250)
        except LectureError:
            raise
        except Exception:
            raise LectureError('resolve-failed') from None
        finally:
            page.remove_listener('response', response)
            context.unroute('**/*', intercept)


class SessionFetcher:
    """Scoped browser cookies are copied in memory; no cookie/header files."""
    def __init__(self, context, timeout=60):
        import requests
        self.session = requests.Session()
        self.session.trust_env = False
        self.timeout = timeout
        self.context = context
        self.referer = None

    def _sync_cookies(self):
        for cookie in self.context.cookies():
            self.session.cookies.set(cookie['name'], cookie['value'],
                                     domain=cookie['domain'], path=cookie['path'],
                                     secure=cookie.get('secure', False))

    @contextlib.contextmanager
    def response(self, url):
        try:
            self._sync_cookies()
            headers = {'Referer': _http_url(self.referer)} if self.referer else {}
            with self.session.get(_http_url(url), stream=True, timeout=self.timeout, headers=headers) as response:
                if response.status_code in (401, 403) or 'text/html' in response.headers.get('content-type', ''):
                    raise LectureError('protected-stream')
                if response.status_code != 200:
                    raise LectureError('fetch-failed')
                yield response
        except LectureError:
            raise
        except Exception:
            raise LectureError('fetch-failed') from None

    def text(self, url):
        with self.response(url) as response:
            data = bytearray()
            for chunk in response.iter_content(65536):
                data.extend(chunk)
                if len(data) > MAX_TEXT:
                    raise LectureError('text-too-large')
            try:
                return data.decode('utf-8-sig')
            except UnicodeError:
                raise LectureError('caption-parse-failed') from None

    def download(self, url, path, floor=DEFAULT_DISK_FLOOR):
        with self.response(url) as response, open(path, 'wb') as output:
            tail = b''
            for chunk in response.iter_content(1024**2):
                if shutil.disk_usage(path.parent).free < floor + len(chunk):
                    raise LectureError('insufficient-disk')
                # Refuse common ISO-BMFF encryption boxes before ffmpeg sees them.
                probe = tail + chunk
                for match in re.finditer(rb'.{4}(?:pssh|sinf|tenc)', probe, re.S):
                    size = int.from_bytes(probe[match.start():match.start() + 4], 'big')
                    if 8 <= size <= 64 * 1024**2:
                        raise LectureError('protected-stream')
                tail = probe[-8:]
                output.write(chunk)

    def close(self):
        self.session.close()


class MediaDownloader:
    def __init__(self, fetcher, disk_floor=DEFAULT_DISK_FLOOR):
        self.fetcher = fetcher
        self.disk_floor = disk_floor

    def download(self, url, folder, is_hls=False):
        folder = Path(folder)
        if not (is_hls or _hls(url)):
            path = folder / 'video.mp4'
            self.fetcher.download(url, path, self.disk_floor)
            return path
        # Rewrite a VOD HLS playlist to local random-job segment names. No URLs
        # or tokens reach the filesystem, command line, ffmpeg, or its stderr.
        for _ in range(5):
            lines = hls_lines(self.fetcher.text(url))
            if any(line.startswith('#EXT-X-STREAM-INF:') for line in lines):
                variants = [line for line in lines if not line.startswith('#')]
                if not variants:
                    raise LectureError('invalid-playlist')
                url = urljoin(url, variants[0])
            else:
                break
        else:
            raise LectureError('invalid-playlist')
        if '#EXT-X-ENDLIST' not in lines:
            raise LectureError('unsupported-live-stream')
        result = ['#EXTM3U']
        index = 0
        for line in lines[1:]:
            if line.startswith('#EXT-X-MAP:'):
                uri = _attribute(line, 'URI')
                if not uri or _attribute(line, 'BYTERANGE'):
                    raise LectureError('unsupported-playlist')
                name = f'init-{index}.mp4'
                index += 1
                self.fetcher.download(urljoin(url, uri), folder / name, self.disk_floor)
                result.append(f'#EXT-X-MAP:URI="{name}"')
            elif not line.startswith('#'):
                name = f'segment-{index}.ts'
                index += 1
                self.fetcher.download(urljoin(url, line), folder / name, self.disk_floor)
                result.append(name)
            elif line.startswith(('#EXTINF:', '#EXT-X-TARGETDURATION:', '#EXT-X-MEDIA-SEQUENCE:',
                                  '#EXT-X-VERSION:', '#EXT-X-DISCONTINUITY', '#EXT-X-ENDLIST')):
                result.append(line)
        if not index:
            raise LectureError('invalid-playlist')
        path = folder / 'video.m3u8'
        path.write_text('\n'.join(result) + '\n', encoding='utf-8')
        return path


class FFmpegAudio:
    def __init__(self, binary='ffmpeg', timeout=3600):
        self.binary, self.timeout = binary, timeout

    def extract(self, video_path, audio_path):
        try:
            result = subprocess.run([self.binary, '-nostdin', '-hide_banner', '-loglevel', 'error',
                                     '-protocol_whitelist', 'file', '-i', str(video_path),
                                     '-vn', '-ac', '1', '-ar', '16000', '-y', str(audio_path)],
                                    capture_output=True, timeout=self.timeout)
        except FileNotFoundError:
            raise LectureError('ffmpeg-unavailable') from None
        except subprocess.TimeoutExpired:
            raise LectureError('audio-timeout') from None
        if result.returncode or not Path(audio_path).is_file():
            raise LectureError('audio-failed')


def source_url(item):
    """Only canonical collector links persist; never an expiring player URL."""
    cid = str(item['course_id'])
    mid = str(item.get('module_item_id') or str(item.get('id', '')).rsplit(':', 1)[-1])
    if not cid.isdecimal() or not mid.isdecimal():
        raise LectureError('invalid-module-item')
    return f'{BASE}/courses/{cid}/modules/items/{mid}'


def lecture_key(item):
    cid, content = str(item['course_id']), str(item['content_id'])
    if not re.fullmatch(r'[0-9]{1,20}', cid) or not re.fullmatch(r'[0-9]{1,20}', content):
        raise LectureError('invalid-content-id')
    return f'{cid}:{content}'


def english_course(name):
    """Use the course title, excluding the code/section and instructor suffix."""
    title = name.split('_', 1)[0]
    return bool(re.search(r'[A-Za-z]{3}', title)) and not re.search(r'[가-힣]', title)


def plan_lectures(data, state, course=None, limit=None):
    names = {str(c['id']): c.get('name', str(c['id'])) for c in data['courses']}
    selected, seen = [], set()
    for item in data['items']:
        if str(item.get('content_type', item.get('kind', ''))).lower() not in VIDEO_TYPES:
            continue
        if course is not None and str(item['course_id']) != str(course):
            continue
        key = lecture_key(item)
        source_url(item)  # Validate the route without retaining the raw URL.
        name = names.get(str(item['course_id']), str(item['course_id']))
        bilingual = english_course(name)
        previous = state.get(key, {})
        complete = previous.get('status') == 'done' and (
            not bilingual or previous.get('transcript_format') == 'en-ko-v1')
        if key in seen or complete:
            continue
        seen.add(key)
        selected.append({**item, 'course_name': name, 'bilingual': bilingual})
    return selected[:limit] if limit is not None else selected


def render_markdown(item, segments, method, duration=None):
    def line(value):
        return ' '.join(str(value if value is not None else 'unknown').split())
    fields = [('Course', item['course_name']), ('Course ID', item['course_id']),
              ('Lecture', item['title']), ('Week', item.get('week')),
              ('Duration', duration if duration is not None else item.get('duration')),
              ('Source URL', source_url(item)), ('Method', method), ('Generated-at', now())]
    paragraphs = []
    for segment in segments:
        start, text = (segment.get('start'), segment['text']) if isinstance(segment, dict) else (segment.start, segment.text)
        if start is not None:
            seconds = int(_seconds(start))
            prefix = f'[{seconds // 60:02d}:{seconds % 60:02d}] '
        else:
            prefix = ''
        paragraphs.extend(prefix + p for p in _text(text).split('\n\n') if p)
    if not paragraphs:
        raise LectureError('empty-transcript')
    return '# Lecture transcript\n\n' + '\n'.join(f'{k}: {line(v)}' for k, v in fields) + '\n\n---\n\n' + '\n\n'.join(paragraphs) + '\n'


def transcript_filename(item):
    lecture_key(item)
    return f'{item["course_id"]}-learningx-{item["content_id"]}-{safe_filename(item["title"])}.transcript.md'


def caption_segments(fetcher, url, depth=0):
    if depth > 4:
        raise LectureError('invalid-playlist')
    body = fetcher.text(url)
    if body.lstrip('\ufeff').startswith('#EXTM3U'):
        lines = hls_lines(body)
        segments = []
        for line in lines:
            if not line.startswith('#'):
                cues = caption_segments(fetcher, urljoin(url, line), depth + 1)
                segments.extend(cues)
        if not segments:
            raise LectureError('caption-parse-failed')
        return segments
    # Preserve cue-local times. Transport timestamp-map alignment is not applied.
    return parse_captions(body)


def _check_transcript_directory(path):
    # Local files in this one-way Drive->server mirror are deleted by its sync.
    mirror = (Path.home() / 'workspace/server-mirror').resolve()
    if Path(path).resolve().is_relative_to(mirror):
        raise LectureError('local-server-mirror-forbidden')


class LectureProcessor:
    def __init__(self, root, resolver, fetcher, downloader, audio, stt, *, out_dir=None,
                 uploader=upload_file, disk_floor=DEFAULT_DISK_FLOOR, disk_usage=shutil.disk_usage,
                 temp_dir=None, deadline=None, translator=None):
        self.root, self.resolver, self.fetcher = Path(root), resolver, fetcher
        self.downloader, self.audio, self.stt = downloader, audio, stt
        self.out_dir = Path(out_dir) if out_dir is not None else None
        self.uploader, self.disk_floor, self.disk_usage = uploader, disk_floor, disk_usage
        self.temp_dir = Path(temp_dir) if temp_dir is not None else self.root / 'lecture-tmp'
        for directory in (self.out_dir, self.temp_dir):
            if directory is not None:
                _check_transcript_directory(directory)
        self.deadline = deadline
        self.translator = translator
        self.manifest = self.root / 'lectures.json'

    def run(self, data, *, course=None, limit=None, dry_run=False, labels=None):
        state = load(self.manifest, {})
        selected = plan_lectures(data, state, course, limit)
        if dry_run:
            return {'dry_run': True, 'lectures': [{'course_id': str(i['course_id']),
                    'content_id': str(i['content_id']), 'title': i['title'],
                    **({'stt_language': 'en', 'translation_language': 'ko'} if i['bilingual'] else {}),
                    'source_url': source_url(i), 'filename': transcript_filename(i)} for i in selected]}
        labels = labels or course_labels(data['courses'],
            load(self.root / 'drive.json', {}).get('courses', {}))
        summary = {'done': 0, 'failed': 0, 'failures': []}
        for item in selected:  # Deliberately sequential: never retain two media jobs.
            key = lecture_key(item)
            attempts = state.get(key, {}).get('attempts', 0) + 1
            folder = None
            try:
                if self.deadline is not None and time.monotonic() >= self.deadline:
                    raise LectureError('budget-exceeded')
                self.temp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                folder = Path(tempfile.mkdtemp(prefix='lecture-', dir=self.temp_dir))
                bilingual = item['bilingual']
                checkpoint = self.root / 'lecture-english' / (key.replace(':', '-') + '.json')
                cached = load(checkpoint) if bilingual else None
                if cached and cached.get('format') == 'english-stt-v1':
                    segments = [Segment(s['start'], s['text']) for s in cached['segments']]
                    duration, method = cached.get('duration'), 'stt'
                else:
                    resolved = self.resolver.resolve(item)
                    if resolved.protected or (resolved.media and urlsplit(resolved.media).path.lower().endswith('.mpd')):
                        raise LectureError('protected-stream')
                    self.fetcher.referer = resolved.referer
                    captions = list(resolved.captions)
                    if not bilingual and not captions and resolved.media and (resolved.is_hls or _hls(resolved.media)):
                        captions = hls_captions(self.fetcher.text(resolved.media), resolved.media)
                    if captions and not bilingual:
                        segments = caption_segments(self.fetcher, captions[0])
                        method = 'captions'
                    else:
                        if not resolved.media:
                            raise LectureError('media-not-found')
                        if self.disk_usage(folder).free < self.disk_floor:
                            raise LectureError('insufficient-disk')
                        video = self.downloader.download(resolved.media, folder, resolved.is_hls)
                        audio = folder / 'audio.wav'
                        self.audio.extract(video, audio)
                        segments = self.stt.transcribe(audio, language='en') if bilingual else self.stt.transcribe(audio)
                        method = 'stt'
                    duration = resolved.duration
                    if bilingual:
                        # Validate before persisting; retries reuse text without retaining media.
                        render_markdown(item, segments, method, duration)
                        write(checkpoint, {'format': 'english-stt-v1', 'duration': duration,
                              'segments': [{'start': s.start, 'text': s.text} for s in segments]})
                text = render_markdown(item, segments, method, duration)
                if bilingual:
                    if self.translator is None:
                        from plugins.icampus.nb_translate import KoreanTranslator
                        self.translator = KoreanTranslator(self.root / 'lecture-translation-cache', deadline=self.deadline)
                    translated = self.translator.translate(segments, course_name=item['course_name'])
                    korean = render_markdown(item, translated, 'translation from English STT', duration)
                    text = text.replace('\n---\n', '\nLanguages: English original, Korean translation\n\n---\n\n## English (original transcript)\n', 1)
                    text += '\n## 한국어 (번역)\n\n' + korean.split('\n---\n\n', 1)[1]
                path = folder / transcript_filename(item)
                write(path, text)
                if self.out_dir is not None:
                    target = self.out_dir / path.name
                    write(target, text)
                    output = str(target)
                else:
                    output = self.uploader(str(item['course_id']), path, folder,
                                           course_name=labels[str(item['course_id'])], deadline=self.deadline)
                state[key] = {'status': 'done', 'method': method, 'output': output,
                              'timestamp': now(), 'attempts': attempts}
                if bilingual:
                    state[key].update(transcript_format='en-ko-v1', stt_language='en', translation_language='ko')
                summary['done'] += 1
            except BaseException as exc:
                # Never expose exception messages (requests/ffmpeg may include URLs).
                reason = exc.reason if isinstance(exc, (LectureError, TranslationError)) else 'processing-failed'
                state[key] = {'status': 'failed', 'reason': reason, 'timestamp': now(), 'attempts': attempts}
                summary['failed'] += 1
                summary['failures'].append({'course_id': str(item['course_id']),
                                            'content_id': str(item['content_id']), 'reason': reason})
                if not isinstance(exc, Exception):
                    raise
            finally:
                # Includes partial downloads, HLS segments, ffmpeg errors, parse
                # errors, upload errors, cancellation and deadline BaseExceptions.
                try:
                    if folder is not None:
                        shutil.rmtree(folder)
                finally:
                    write(self.manifest, state)
        return summary


def run_collection(data, root, *, course=None, limit=None, dry_run=False, out_dir=None,
                   model='small', language='ko', ffmpeg='ffmpeg', disk_floor=DEFAULT_DISK_FLOOR,
                   temp_dir=None, deadline=None, labels=None, device='auto', compute_type=None):
    """Shared CLI/sync hook. Locks transcript state and the collector session used for iCampus login."""
    root = Path(root)
    if dry_run:
        return LectureProcessor(root, None, None, None, None, None).run(
            data, course=course, limit=limit, dry_run=True)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.ExitStack() as stack:
        lock = stack.enter_context(open(root / 'lectures.lock', 'a'))
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Nothing pending means no browser, rclone, model, or network is needed.
        if not plan_lectures(data, load(root / 'lectures.json', {}), course, limit):
            return {'done': 0, 'failed': 0, 'failures': []}
        session_lock = stack.enter_context(open(root / 'run.lock', 'a'))
        fcntl.flock(session_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        context, page, session = stack.enter_context(authenticated(
            root, PROJECT / 'state/icampus-credentials.json', block_service_workers=True))
        stack.callback(session.close)
        fetcher = SessionFetcher(context)
        stack.callback(fetcher.close)
        remaining = max(1, deadline - time.monotonic()) if deadline else 3600
        stt = FasterWhisperSTT(model, language, device=device, compute_type=compute_type)
        if os.environ.get('ICAMPUS_SHARED_STT') == '1':
            from plugins.icampus.shared_stt import SharedGPUSTT
            stt = SharedGPUSTT(language, Segment, LectureError)
        processor = LectureProcessor(root, BrowserResolver(page), fetcher,
            MediaDownloader(fetcher, disk_floor), FFmpegAudio(ffmpeg, remaining),
            stt,
            out_dir=out_dir, disk_floor=disk_floor,
            temp_dir=temp_dir, deadline=deadline)
        return processor.run(data, course=course, limit=limit, labels=labels)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Caption-first iCampus lecture Markdown transcripts; sequential offline batch jobs. '
                    'Delivery ends at Drive SERVER-MIRROR/icampus/<course>/ via nb_drive.upload_file. '
                    'Done requires a successful upload.',
        epilog='Server mirror means the Drive SERVER-MIRROR upload destination. NEVER write transcripts '
               "into the server's local ~/workspace/server-mirror folder: it is a one-way Drive->server "
               'mirror and local-only files there get deleted.')
    parser.add_argument('--root', type=Path, default=PROJECT / 'state/icampus')
    parser.add_argument('--course')
    parser.add_argument('--limit', type=int)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--out-dir', type=Path, help='Test-only escape hatch: save text in a different local directory')
    parser.add_argument('--temp-dir', type=Path)
    parser.add_argument('--min-free-gb', type=float, default=5)
    parser.add_argument('--ffmpeg', default='ffmpeg')
    parser.add_argument('--model', default='small', help='Cached faster-whisper model name or local directory')
    parser.add_argument('--language', default='ko')
    parser.add_argument('--device', choices=('auto', 'cpu', 'cuda'), default='auto',
                        help='STT device (default: auto); explicit cuda fails if unavailable')
    parser.add_argument('--compute-type', default=None,
                        help='STT compute override (default: int8 on CPU, float16 on CUDA)')
    args = parser.parse_args(argv)
    if (args.limit is not None and args.limit < 0) or not math.isfinite(args.min_free_gb) or args.min_free_gb < 0:
        parser.error('limit and disk floor must be nonnegative')
    os.umask(0o077)
    try:
        data = load(args.root / 'last-collected.json')
        if not isinstance(data, dict) or not isinstance(data.get('items'), list) or not isinstance(data.get('courses'), list):
            raise LectureError('collection-unavailable')
        result = run_collection(data, args.root, course=args.course, limit=args.limit,
            dry_run=args.dry_run, out_dir=args.out_dir, model=args.model, language=args.language,
            ffmpeg=args.ffmpeg, disk_floor=int(args.min_free_gb * 1024**3), temp_dir=args.temp_dir,
            device=args.device, compute_type=args.compute_type)
        print(json.dumps(result, ensure_ascii=False))
        return int(bool(result.get('failed')))
    except Exception as exc:
        reason = exc.reason if isinstance(exc, LectureError) else 'startup-failed'
        print(json.dumps({'failed': 1, 'reason': reason}))
        return 1


if __name__ == '__main__':
    sys.exit(main())
