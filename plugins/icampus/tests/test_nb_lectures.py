"""Deterministic offline adapter/processor tests; no browser, ffmpeg, or model."""
import contextlib
import json
import sys
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urljoin

import pytest

from plugins.icampus import icampus, nb_drive, nb_lectures as lectures, nb_sync

FIXTURES = Path(__file__).parent / 'fixtures/lectures'
PLAYER_URL = 'https://player.invalid/view/'
MEDIA = 'https://media.invalid/master.m3u8?token=fixture-secret'
CAPTION = PLAYER_URL + 'captions.vtt?signature=fixture-secret'


@pytest.fixture
def item():
    return {'id': '7:learning:41', 'course_id': 7, 'content_id': 99,
            'content_type': 'everlec', 'kind': 'learning', 'category': '강의',
            'title': '강의: 소개', 'week': '1주차',
            'url': 'https://player.invalid/secret?token=fixture-secret'}


def collection(item):
    return {'courses': [{'id': 7, 'name': '운영체제_SWE3001_41(교수)'}], 'items': [item]}


class Snapshot(HTMLParser):
    """Fake DOM snapshot from a fixture; evaluate() doesn't launch a browser."""
    def __init__(self, filename):
        super().__init__()
        self.info = dict(captions=[], media=[], hints=0, duration=130,
                         protected=False, gated=False)
        self.feed((FIXTURES / filename).read_text())

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if 'vc-vplay-btn-container' in attrs.get('id', '') or 'dragfree' in attrs.get('class', ''):
            self.info['hints'] += 1
        if tag == 'track':
            self.info['captions'].append(urljoin(PLAYER_URL, attrs['src']))
        if tag == 'source' or 'data-hls-url' in attrs:
            self.info['media'].append(attrs.get('src', attrs.get('data-hls-url')))


class FakePage:
    def __init__(self, fixture):
        self.context = SimpleNamespace(route=Mock(), unroute=Mock())
        self.snapshot = Snapshot(fixture).info
        self.frames = [self]
        self.listeners = {}
        self.visits = []
        self.url = PLAYER_URL

    def on(self, name, fn):
        self.listeners[name] = fn

    def remove_listener(self, name, fn):
        assert self.listeners.pop(name) is fn

    def goto(self, url, **kwargs):
        self.visits.append(url)

    def wait_for_timeout(self, milliseconds):  # antislop: ignore[stub-body] - Test double; the injected test clock advances outside this method.
        # Advancing the injected test clock is handled by the test.
        pass

    def evaluate(self, script):
        assert '[id*="vc-vplay-btn-container"]' in script
        assert '[class*="dragfree"]' in script
        return self.snapshot


class FakeFetcher:
    def __init__(self):
        self.texts = {CAPTION: (FIXTURES / 'captions.vtt').read_text(),
                      MEDIA: (FIXTURES / 'master.m3u8').read_text(),
                      'https://media.invalid/video.m3u8?token=fixture-secret': (FIXTURES / 'video.m3u8').read_text()}
        self.calls, self.downloads = [], []

    def text(self, url):
        self.calls.append(url)
        return self.texts[url]

    def download(self, url, path, floor):
        self.downloads.append((url, path))
        path.write_bytes(b'fixture media')


class FakeDownloader:
    def __init__(self):
        self.paths = []

    def download(self, url, folder, is_hls=False):
        path = folder / 'video.mp4'
        path.write_bytes(b'large fake video')
        (folder / 'segment.ts').write_bytes(b'partial segment')
        self.paths.append(path)
        return path


class FakeAudio:
    def __init__(self):
        self.paths = []

    def extract(self, video, audio):
        assert video.exists()
        audio.write_bytes(b'fake PCM')
        self.paths.append(audio)


@pytest.fixture
def job(tmp_path):
    downloader, audio, fetcher = FakeDownloader(), FakeAudio(), FakeFetcher()
    resolver = SimpleNamespace(resolve=Mock(return_value=lectures.Resolved(media='https://media.invalid/a.mp4')))
    processor = lectures.LectureProcessor(tmp_path / 'state', resolver, fetcher, downloader, audio,
        lectures.FakeSTT(), out_dir=tmp_path / 'output',
        disk_usage=lambda _: SimpleNamespace(free=10 * 1024**3))
    return processor


def state(job):
    return json.loads(job.manifest.read_text())['7:99']


def assert_clean(job):
    assert list(job.temp_dir.iterdir()) == []
    assert all(not p.exists() for p in job.downloader.paths + job.audio.paths)


def test_caption_player_produces_text_without_any_media_download(job, item):
    page = FakePage('player-captions.html')
    job.resolver = lectures.BrowserResolver(page)
    job.downloader.download = Mock(side_effect=AssertionError('media forbidden'))
    job.disk_usage = Mock(side_effect=AssertionError('disk check only for media'))
    result = job.run(collection(item))
    assert result['done'] == 1
    assert state(job)['method'] == 'captions'
    text = next(job.out_dir.glob('*.md')).read_text()
    assert '[00:01] 안녕하세요. 첫 수업입니다.' in text
    assert '[01:05] 다음 문장 & 설명입니다.' in text
    job.downloader.download.assert_not_called()
    job.disk_usage.assert_not_called()
    assert job.fetcher.downloads == []
    assert job.audio.paths == []
    assert page.visits == ['https://canvas.skku.edu/courses/7/modules/items/41']
    page.context.unroute.assert_called_once()
    assert not page.listeners
    assert_clean(job)


def test_hls_player_stt_success_removes_video_audio_and_all_segments(job, item, monkeypatch):
    ticks = iter(range(100))
    monkeypatch.setattr(lectures.time, 'monotonic', lambda: next(ticks))
    job.resolver = lectures.BrowserResolver(FakePage('player-hls.html'))
    assert job.run(collection(item))['done'] == 1
    assert state(job)['method'] == 'stt'
    assert len(job.downloader.paths) == len(job.audio.paths) == 1
    assert_clean(job)


@pytest.mark.parametrize('stage', ['download', 'audio', 'stt', 'upload', 'render', 'interrupt'])
def test_every_failure_after_partial_media_cleans_entire_job(job, item, monkeypatch, stage):
    def explode(*args, **kwargs):
        raise RuntimeError('https://private.invalid/?token=DO-NOT-STORE')
    if stage == 'download':
        original = job.downloader.download
        def partial(*args):
            original(*args)
            explode()
        job.downloader.download = partial
    elif stage == 'audio':
        original = job.audio.extract
        def partial(*args):
            original(*args)
            explode()
        job.audio.extract = partial
    elif stage == 'stt':
        job.stt.transcribe = explode
    elif stage == 'render':
        job.stt.segments = [lectures.Segment(float('nan'), 'bad timestamp')]
    elif stage == 'interrupt':
        def interrupt(*args):
            raise KeyboardInterrupt()
        job.stt.transcribe = interrupt
    else:
        job.out_dir = None
        def upload(cid, path, folder, **kwargs):
            assert job.downloader.paths[0].exists()  # upload must precede deletion
            assert path.exists()
            explode()
        job.uploader = upload
    if stage == 'interrupt':
        with pytest.raises(KeyboardInterrupt):
            job.run(collection(item))
    else:
        assert job.run(collection(item))['failed'] == 1
    assert state(job)['status'] == 'failed'
    assert 'DO-NOT-STORE' not in job.manifest.read_text()
    assert_clean(job)


def test_caption_parse_failure_never_falls_back_to_media_and_cleans(job, item):
    job.resolver.resolve.return_value = lectures.Resolved(captions=[CAPTION])
    job.fetcher.texts[CAPTION] = 'not a caption file'
    assert job.run(collection(item))['failed'] == 1
    assert state(job)['reason'] == 'caption-parse-failed'
    assert job.downloader.paths == []
    assert_clean(job)


def test_disk_guard_refuses_before_download_and_records_reason(job, item):
    job.disk_usage = lambda _: SimpleNamespace(free=lectures.DEFAULT_DISK_FLOOR - 1)
    assert job.run(collection(item))['failed'] == 1
    assert state(job)['reason'] == 'insufficient-disk'
    assert state(job)['attempts'] == 1
    assert job.downloader.paths == []
    assert_clean(job)


def test_manifest_skips_done_and_retries_failed(job, item):
    data = collection(item)
    job.stt.transcribe = Mock(side_effect=RuntimeError('failed'))
    assert job.run(data)['failed'] == 1
    assert state(job)['attempts'] == 1
    job.stt = lectures.FakeSTT()
    assert job.run(data)['done'] == 1
    assert state(job)['attempts'] == 2
    paths = len(job.downloader.paths)
    job.resolver.resolve.reset_mock()
    assert job.run(data) == {'done': 0, 'failed': 0, 'failures': []}
    job.resolver.resolve.assert_not_called()
    assert len(job.downloader.paths) == paths
    assert state(job)['attempts'] == 2


def english_collection(item):
    return {'courses': [{'id': 7, 'name': 'Probability and Random Process_SWE3026_41(교수)'}],
            'items': [item]}


def test_english_stt_once_then_translation_with_matching_timestamps(job, item):
    job.stt.transcribe = Mock(return_value=[lectures.Segment(12, 'The expected value is zero.')])
    job.translator = SimpleNamespace(translate=Mock(return_value=[lectures.Segment(12, '기댓값은 0입니다.')]))
    # Existing caption tracks have no reliable language metadata; English audio is the source.
    job.resolver.resolve.return_value.captions = [CAPTION]
    assert job.run(english_collection(item))['done'] == 1
    job.stt.transcribe.assert_called_once_with(job.audio.paths[0], language='en')
    assert job.translator.translate.call_count == 1
    text = next(job.out_dir.glob('*.md')).read_text()
    assert '## English (original transcript)' in text
    assert '[00:12] The expected value is zero.' in text
    assert '## 한국어 (번역)' in text
    assert '[00:12] 기댓값은 0입니다.' in text
    assert state(job)['stt_language'] == 'en'
    assert job.run(english_collection(item))['done'] == 0
    assert job.stt.transcribe.call_count == 1
    assert_clean(job)


@pytest.mark.parametrize('stage', ['translation', 'upload'])
def test_english_retry_reuses_stt_checkpoint(job, item, stage):
    job.stt.transcribe = Mock(return_value=[lectures.Segment(12, 'An independent event.')])
    job.translator = SimpleNamespace(translate=Mock(return_value=[lectures.Segment(12, '독립 사건입니다.')]))
    if stage == 'translation':
        job.translator.translate.side_effect = lectures.TranslationError('translation-failed')
    else:
        job.out_dir = None
        job.uploader = Mock(side_effect=RuntimeError('upload failed'))
    assert job.run(english_collection(item))['failed'] == 1
    if stage == 'translation':
        assert state(job)['reason'] == 'translation-failed'
    # Even a browser/media outage must not force a second STT pass on retry.
    job.resolver.resolve = Mock(side_effect=AssertionError('must use cached English'))
    job.translator.translate.side_effect = None
    job.uploader = Mock(return_value='muse:SERVER-MIRROR/icampus/English/lecture.md')
    assert job.run(english_collection(item))['done'] == 1
    assert job.stt.transcribe.call_count == 1
    assert len(job.audio.paths) == 1
    job.resolver.resolve.assert_not_called()
    assert_clean(job)


def test_old_english_outputs_are_rebuilt_once_but_korean_outputs_stay_done(item):
    previous = {'7:99': {'status': 'done', 'method': 'stt'}}
    assert len(lectures.plan_lectures(english_collection(item), previous)) == 1
    assert lectures.plan_lectures(collection(item), previous) == []
    previous['7:99']['transcript_format'] = 'en-ko-v1'
    assert lectures.plan_lectures(english_collection(item), previous) == []


def test_translation_chunks_cache_and_preserve_segment_alignment(tmp_path, monkeypatch):
    from plugins.icampus import nb_translate
    monkeypatch.setattr(nb_translate, 'MAX_CHARS', 10)
    request = Mock(side_effect=['["첫 문장입니다."]', '["둘째 문장입니다."]'])
    translator = nb_translate.KoreanTranslator(tmp_path / 'cache', request=request)
    segments = [lectures.Segment(1, 'First sentence.'), lectures.Segment(65, 'Second sentence.')]
    result = translator.translate(segments, course_name='Probability')
    assert [(s.start, s.text) for s in result] == [(1, '첫 문장입니다.'), (65, '둘째 문장입니다.')]
    assert request.call_count == 2
    assert translator.translate(segments, course_name='Probability') == result
    assert request.call_count == 2


def test_invalid_translation_cannot_complete_lecture_or_poison_cache(tmp_path):
    from plugins.icampus.nb_translate import KoreanTranslator, TranslationError
    request = Mock(return_value='["", "둘"]')
    translator = KoreanTranslator(tmp_path / 'cache', request=request)
    with pytest.raises(TranslationError, match='translation-failed'):
        translator.translate([lectures.Segment(0, 'One.'), lectures.Segment(1, 'Two.')], course_name='Math')
    assert request.call_count == 4  # two whole-batch attempts, then two on the first half
    assert not list((tmp_path / 'cache').glob('*.json'))


def test_translation_deadline_prevents_request(tmp_path):
    from plugins.icampus.nb_translate import KoreanTranslator, TranslationError
    request = Mock()
    translator = KoreanTranslator(tmp_path / 'cache', request=request, deadline=0)
    with pytest.raises(TranslationError, match='budget-exceeded'):
        translator.translate([lectures.Segment(0, 'One.')], course_name='Math')
    request.assert_not_called()


def test_malformed_long_translation_is_subdivided_without_losing_alignment(tmp_path):
    from plugins.icampus.nb_translate import KoreanTranslator
    request = Mock(side_effect=['["누락"]', 'truncated JSON', '["첫째"]', '["둘째"]'])
    translator = KoreanTranslator(tmp_path / 'cache', request=request)
    source = [lectures.Segment(1, 'First.'), lectures.Segment(2, 'Second.')]
    result = translator.translate(source, course_name='Math')
    assert result == [lectures.Segment(1, '첫째'), lectures.Segment(2, '둘째')]
    assert translator.translate(source, course_name='Math') == result
    assert request.call_count == 4


def test_translation_network_failures_do_not_trigger_subdivision(tmp_path):
    from plugins.icampus.nb_translate import KoreanTranslator, TranslationError
    request = Mock(side_effect=OSError('offline'))
    translator = KoreanTranslator(tmp_path / 'cache', request=request)
    with pytest.raises(TranslationError, match='translation-failed'):
        translator.translate([lectures.Segment(1, 'First.'), lectures.Segment(2, 'Second.')], course_name='Math')
    assert request.call_count == 2


def test_many_short_segments_use_bounded_translation_arrays(tmp_path):
    from plugins.icampus.nb_translate import KoreanTranslator
    sizes = []
    def request(prompt):
        count = len(json.loads(prompt)['segments'])
        sizes.append(count)
        return json.dumps(['번역'] * count)
    translator = KoreanTranslator(tmp_path / 'cache', request=request)
    source = [lectures.Segment(i, 'One.') for i in range(100)]
    result = translator.translate(source, course_name='Math')
    assert [s.start for s in result] == list(range(100))
    assert max(sizes) <= 32
    assert len(result) == 100


def test_translation_accepts_complete_json_fence_but_still_validates_array(tmp_path):
    from plugins.icampus.nb_translate import KoreanTranslator
    request = Mock(return_value='```json\n["기댓값은 0입니다."]\n```')
    translator = KoreanTranslator(tmp_path / 'cache', request=request)
    assert translator.translate([lectures.Segment(3, 'The expected value is zero.')], course_name='Math') == [
        lectures.Segment(3, '기댓값은 0입니다.')]
    request.assert_called_once()


def test_translation_segment_ids_restore_order_and_reject_missing_or_extra_ids(tmp_path):
    from plugins.icampus.nb_translate import KoreanTranslator
    request = Mock(return_value='{"1":"둘째", "0":"첫째"}')
    translator = KoreanTranslator(tmp_path / 'cache', request=request)
    assert translator.translate([lectures.Segment(1, 'First.'), lectures.Segment(2, 'Second.')], course_name='Math') == [
        lectures.Segment(1, '첫째'), lectures.Segment(2, '둘째')]
    for invalid in ({'0': '하나'}, {'0': '하나', '1': '둘', '2': '추가'}):
        with pytest.raises(ValueError):
            translator._validate(invalid, 2)


def test_live_translation_request_uses_numbered_segments(tmp_path, monkeypatch):
    from plugins.icampus import cal_extract
    from plugins.icampus.nb_translate import KoreanTranslator
    import requests
    monkeypatch.setattr(cal_extract, '_api_key', lambda: 'test-key')
    response = SimpleNamespace(raise_for_status=Mock(), json=lambda: {
        'choices': [{'message': {'content': '{"0":"첫째", "1":"둘째"}'}}]})
    post = Mock(return_value=response)
    monkeypatch.setattr(requests, 'post', post)
    translator = KoreanTranslator(tmp_path / 'cache')
    result = translator.translate([lectures.Segment(1, 'First.'), lectures.Segment(2, 'Second.')], course_name='Math')
    payload = post.call_args.kwargs['json']
    assert json.loads(payload['messages'][1]['content'])['segments'] == {'0': 'First.', '1': 'Second.'}
    assert [s.text for s in result] == ['첫째', '둘째']


def test_markdown_headers_timestamp_paragraphs_filename_and_no_signed_urls(job, item):
    job.resolver.resolve.return_value.duration = 130
    job.stt.segments = [lectures.Segment(2, 'one\n\nsecond paragraph'), {'start': 3661, 'text': 'last'}]
    assert job.run(collection(item))['done'] == 1
    path = next(job.out_dir.glob('*.md'))
    assert path.name == '7-learningx-99-' + lectures.safe_filename(item['title']) + '.transcript.md'
    text = path.read_text()
    for header in ['Course:', 'Course ID: 7', 'Lecture: 강의: 소개', 'Week: 1주차',
                   'Duration: 130', 'Source URL:', 'Method: stt', 'Generated-at:']:
        assert header in text
    assert '[00:02] one\n\n[00:02] second paragraph' in text
    assert '[61:01] last' in text
    assert 'fixture-secret' not in text + job.manifest.read_text()
    assert (path.stat().st_mode & 0o777) == 0o600


def test_caption_parser_strips_vtt_headers_and_timing_markup():
    cues = lectures.parse_captions((FIXTURES / 'captions.vtt').read_text())
    assert cues == [lectures.Segment(1.2, '안녕하세요. 첫 수업입니다.'),
                    lectures.Segment(65.0, '다음 문장 & 설명입니다.')]
    assert all('WEBVTT' not in c.text and '-->' not in c.text and 'metadata' not in c.text for c in cues)


@pytest.mark.parametrize('body,expected', [
    ('1\r\n00:00:02,100 --> 00:00:03,000\r\nHello\r\n', lectures.Segment(2.1, 'Hello')),
    ('{"segments":[{"start":3,"text":"Hello"}]}', lectures.Segment(3, 'Hello')),
    ('[{"text":"No time"}]', lectures.Segment(None, 'No time')),
    ('{"events":[{"tStartMs":1500,"segs":[{"utf8":"Hello"}]}]}', lectures.Segment(1.5, 'Hello')),
])
def test_srt_and_json_caption_shapes(body, expected):
    assert lectures.parse_captions(body) == [expected]


@pytest.mark.parametrize('body', ['', 'WEBVTT\n\n', '<html>sign in</html>',
                                 '{"unknown":[]}', '00:00:03 --> 00:00:01\nbad'])
def test_invalid_captions_are_typed(body):
    with pytest.raises(lectures.LectureError, match='caption-parse-failed'):
        lectures.parse_captions(body)


def test_real_hls_downloader_rewrites_urls_to_local_segments(tmp_path):
    fetcher = FakeFetcher()
    path = lectures.MediaDownloader(fetcher).download(MEDIA, tmp_path)
    text = path.read_text()
    assert '#EXT-X-ENDLIST' in text and '#EXTINF:5.0,' in text
    assert 'https:' not in text and 'fixture-secret' not in text
    assert len(fetcher.downloads) == 2
    assert all(p.exists() for _, p in fetcher.downloads)
    assert [u for u, _ in fetcher.downloads] == [
        'https://media.invalid/part0.ts?signature=fixture-secret',
        'https://media.invalid/part1.ts?signature=fixture-secret']


@pytest.mark.parametrize('key', ['#EXT-X-KEY:METHOD=AES-128,URI="secret.key"',
                               '#EXT-X-SESSION-KEY:METHOD=SAMPLE-AES,URI="license"'])
def test_encrypted_hls_refused_without_fetching_keys_or_media(job, item, key):
    job.resolver.resolve.return_value = lectures.Resolved(media=MEDIA)
    job.fetcher.texts[MEDIA] = '#EXTM3U\n' + key + '\npart.ts\n#EXT-X-ENDLIST'
    assert job.run(collection(item))['failed'] == 1
    assert state(job)['reason'] == 'protected-stream'
    assert job.downloader.paths == job.fetcher.downloads == []
    assert job.fetcher.calls == [MEDIA]
    assert_clean(job)


def test_subtitles_in_hls_master_are_preferred_without_media(job, item):
    job.resolver.resolve.return_value = lectures.Resolved(media=MEDIA)
    job.fetcher.texts[MEDIA] = '#EXTM3U\n#EXT-X-MEDIA:TYPE=SUBTITLES,URI="https://player.invalid/view/captions.vtt?signature=fixture-secret"\n'
    assert job.run(collection(item))['done'] == 1
    assert state(job)['method'] == 'captions'
    assert job.downloader.paths == []


def test_upload_uses_existing_drive_helper_and_saved_course_folder(job, item, monkeypatch):
    job.out_dir = None
    commands = []
    monkeypatch.setattr(nb_drive, 'require_rclone', lambda: '/fake/rclone')
    def run(command, **kwargs):
        commands.append(command)
        assert job.downloader.paths[0].exists()
        assert Path(command[2]).read_text().startswith('# Lecture transcript')
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(nb_drive.subprocess, 'run', run)
    job.uploader = nb_drive.upload_file
    result = job.run(collection(item), labels={'7': '기존 폴더'})
    assert result['done'] == 1
    assert commands[0][3] == 'muse:SERVER-MIRROR/icampus/기존 폴더/'
    assert state(job)['output'].endswith('/' + lectures.transcript_filename(item))
    assert_clean(job)


def test_dry_run_filters_limits_skips_done_without_writes_or_adapters(job, item):
    second = {**item, 'content_id': 100, 'id': '7:learning:42'}
    data = collection(item)
    data['items'] += [second, {**item, 'course_id': 8}, {**item, 'content_type': 'zoom'}]
    plan = job.run(data, course='7', limit=1, dry_run=True)
    assert len(plan['lectures']) == 1
    assert plan['lectures'][0]['content_id'] == '99'
    job.resolver.resolve.assert_not_called()
    assert not job.root.exists()
    assert not job.out_dir.exists()
    assert 'fixture-secret' not in json.dumps(plan)
    assert lectures.run_collection(data, job.root, dry_run=True, limit=0)['lectures'] == []


def test_strict_sequential_jobs_and_cross_course_content_ids(job, item):
    data = collection(item)
    data['items'].append({**item, 'course_id': 8})
    data['courses'].append({'id': 8, 'name': '두번째'})
    original = job.downloader.download
    def single(url, folder, is_hls=False):
        assert len(list(job.temp_dir.iterdir())) == 1
        assert all(not p.exists() for p in job.downloader.paths)
        return original(url, folder, is_hls)
    job.downloader.download = single
    assert job.run(data)['done'] == 2
    assert set(json.loads(job.manifest.read_text())) == {'7:99', '8:99'}
    assert_clean(job)


def test_resolver_blocks_media_prefetch_and_drm_and_releases_hooks(item):
    page = FakePage('player-captions.html')
    def goto(*args, **kwargs):
        route = Mock(request=SimpleNamespace(url='https://media.invalid/a.mp4?secret=x', resource_type='media'))
        page.context.route.call_args.args[1](route)
        route.abort.assert_called_once()
        route.continue_.assert_not_called()
    page.goto = goto
    assert lectures.BrowserResolver(page).resolve(item).captions == [CAPTION]
    page.snapshot['protected'] = True
    with pytest.raises(lectures.LectureError, match='protected-stream'):
        lectures.BrowserResolver(page).resolve(item)
    assert page.context.unroute.call_count == 2


def test_faster_whisper_missing_dependency_is_clear_typed_error(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, 'faster_whisper', None)
    engine = lectures.FasterWhisperSTT()
    with pytest.raises(lectures.STTUnavailable, match='stt-unavailable'):
        engine.transcribe(tmp_path / 'audio.wav')


def test_faster_whisper_lazy_config_and_generator_failure(tmp_path, monkeypatch):
    calls = []
    class Engine:
        def __init__(self, model, **kwargs):
            calls.append((model, kwargs))
        def transcribe(self, path, **kwargs):
            calls.append((path, kwargs))
            return iter([SimpleNamespace(start=1, text='transcript')]), None
    monkeypatch.setitem(sys.modules, 'faster_whisper', SimpleNamespace(WhisperModel=Engine))
    engine = lectures.FasterWhisperSTT('base', language='en')
    assert calls == []
    assert engine.transcribe(tmp_path / 'audio.wav') == [lectures.Segment(1, 'transcript')]
    assert calls[0] == ('base', {'device': 'cpu', 'compute_type': 'int8', 'local_files_only': True})
    assert calls[1][1]['language'] == 'en'
    def fail(*args, **kwargs):
        raise RuntimeError('private message')
        yield  # antislop: ignore[dead-code] - keeps this failure lazy by making fail() a generator.
    engine._engine.transcribe = lambda *args, **kwargs: (fail(), None)
    with pytest.raises(lectures.LectureError, match='stt-failed'):
        engine.transcribe(tmp_path / 'audio.wav')


def test_ffmpeg_uses_only_local_paths_and_configured_binary(tmp_path, monkeypatch):
    video, audio = tmp_path / 'video.mp4', tmp_path / 'audio.wav'
    video.write_bytes(b'fake')
    def run(command, **kwargs):
        assert command[0] == '/custom/ffmpeg'
        assert command[command.index('-protocol_whitelist') + 1] == 'file'
        assert not any('http' in part for part in command)
        audio.write_bytes(b'fake')
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(lectures.subprocess, 'run', run)
    lectures.FFmpegAudio('/custom/ffmpeg').extract(video, audio)


def test_cli_dry_run_never_opens_browser(job, item, capsys):
    icampus.write(job.root / 'last-collected.json', collection(item))
    before = {p: p.read_bytes() for p in job.root.rglob('*') if p.is_file()}
    assert lectures.main(['--root', str(job.root), '--course', '7', '--limit', '1', '--dry-run']) == 0
    assert len(json.loads(capsys.readouterr().out)['lectures']) == 1
    assert before == {p: p.read_bytes() for p in job.root.rglob('*') if p.is_file()}


@pytest.mark.parametrize('enabled,dry_run', [(False, False), (True, False), (True, True)])
def test_nb_sync_hook_is_default_off_and_dry_run_readonly(tmp_path, item, monkeypatch, capsys, enabled, dry_run):
    monkeypatch.setattr(nb_sync, 'PROJECT', tmp_path)
    monkeypatch.setattr(nb_sync, 'require_rclone', lambda: '/fake/rclone')
    data = collection(item)
    data['checked_at'] = icampus.now()
    data['status'] = 'collected'
    monkeypatch.setattr(nb_sync, 'read_collection', lambda *args: data)
    real = lectures.run_collection
    hook = Mock(side_effect=lambda *args, **kwargs: real(*args, **kwargs) if kwargs.get('dry_run') else
                {'done': 1, 'failed': 0, 'failures': []})
    monkeypatch.setattr(lectures, 'run_collection', hook)
    args = ['--existing'] + (['--lectures', '--lecture-limit', '1'] if enabled else []) + (['--dry-run'] if dry_run else [])
    assert nb_sync.main(args) == 0
    output = json.loads(capsys.readouterr().out)
    assert hook.call_count == int(enabled)
    assert ('lectures' in output) is enabled
    if dry_run:
        assert not (tmp_path / 'state').exists()
        assert output['lectures']['lectures'][0]['content_id'] == '99'


@pytest.mark.parametrize('status,content_type', [(401, 'text/vtt'), (403, 'video/mp4'), (200, 'text/html')])
def test_authenticated_fetcher_rejects_gates_without_response_text_or_secrets(status, content_type, monkeypatch):
    cookies = [{'name': 'session', 'value': 'test-only-cookie', 'domain': '.example.invalid', 'path': '/', 'secure': True}]
    fetcher = lectures.SessionFetcher(SimpleNamespace(cookies=lambda: cookies))
    @contextlib.contextmanager
    def get(url, **kwargs):
        assert fetcher.session.cookies.get('session') == 'test-only-cookie'
        yield SimpleNamespace(status_code=status, headers={'content-type': content_type})
    monkeypatch.setattr(fetcher.session, 'get', get)
    with pytest.raises(lectures.LectureError, match='^protected-stream$'):
        fetcher.text('https://media.invalid/captions.vtt?token=DO-NOT-STORE')
    fetcher.close()


def test_real_fetcher_stream_checks_disk_and_mp4_encryption_boxes(tmp_path, monkeypatch):
    fetcher = lectures.SessionFetcher(SimpleNamespace(cookies=lambda: []))
    chunks = [b'\x00\x00\x00\x20ps', b'shENCRYPTED']
    @contextlib.contextmanager
    def response(url):
        yield SimpleNamespace(iter_content=lambda _: iter(chunks))
    monkeypatch.setattr(fetcher, 'response', response)
    monkeypatch.setattr(lectures.shutil, 'disk_usage', lambda _: SimpleNamespace(free=1000))
    with pytest.raises(lectures.LectureError, match='protected-stream'):
        fetcher.download('https://media.invalid/x.mp4', tmp_path / 'video.mp4', floor=0)
    chunks[:] = [b'media']
    monkeypatch.setattr(lectures.shutil, 'disk_usage', lambda _: SimpleNamespace(free=3))
    with pytest.raises(lectures.LectureError, match='insufficient-disk'):
        fetcher.download('https://media.invalid/x.mp4', tmp_path / 'other.mp4', floor=0)
    fetcher.close()


def test_ffmpeg_missing_binary_is_typed(tmp_path, monkeypatch):
    def run(*args, **kwargs):
        raise FileNotFoundError('private path')
    monkeypatch.setattr(lectures.subprocess, 'run', run)
    with pytest.raises(lectures.LectureError, match='ffmpeg-unavailable'):
        lectures.FFmpegAudio().extract(tmp_path / 'video.mp4', tmp_path / 'audio.wav')


def test_delayed_captions_are_found_before_stt_fallback(item, monkeypatch):
    page = FakePage('player-hls.html')
    ticks = iter(i / 10 for i in range(100))
    monkeypatch.setattr(lectures.time, 'monotonic', lambda: next(ticks))
    def wait(milliseconds):
        page.snapshot['captions'] = [CAPTION]
    page.wait_for_timeout = wait
    assert lectures.BrowserResolver(page).resolve(item).captions == [CAPTION]


def test_runtime_uses_icampus_session_and_closes_every_adapter(tmp_path, item, monkeypatch):
    monkeypatch.setattr(lectures, 'PROJECT', tmp_path)
    fetcher = FakeFetcher()
    fetcher.close = Mock()
    lifecycle = []
    @contextlib.contextmanager
    def browser(auth_root, credentials, **kwargs):
        assert auth_root == tmp_path / 'state/icampus'
        assert credentials == tmp_path / 'state/icampus-credentials.json'
        assert kwargs['block_service_workers'] is True
        lifecycle.append('open')
        try:
            yield object(), object(), SimpleNamespace(close=Mock())
        finally:
            lifecycle.append('close')
    monkeypatch.setattr(lectures, 'authenticated', browser)
    monkeypatch.setattr(lectures, 'SessionFetcher', lambda ctx: fetcher)
    monkeypatch.setattr(lectures, 'BrowserResolver', lambda page: SimpleNamespace(resolve=lambda item:
        lectures.Resolved(captions=[CAPTION])))
    root = tmp_path / 'state/icampus'
    assert lectures.run_collection(collection(item), root, out_dir=tmp_path / 'output')['done'] == 1
    assert lifecycle == ['open', 'close']
    fetcher.close.assert_called_once()
    assert list((root / 'lecture-tmp').iterdir()) == []
    assert lectures.run_collection(collection(item), root)['done'] == 0
    assert lifecycle == ['open', 'close']


def test_standalone_respects_previously_saved_drive_folder(job, item):
    icampus.write(job.root / 'drive.json', {'courses': {'7': {'drive_folder_name': 'saved course'}}})
    job.out_dir = None
    job.uploader = Mock(return_value='muse:SERVER-MIRROR/icampus/saved course/text.md')
    assert job.run(collection(item))['done'] == 1
    assert job.uploader.call_args.kwargs['course_name'] == 'saved course'


def test_cli_does_not_print_third_party_exception_messages(job, item, monkeypatch, capsys):
    icampus.write(job.root / 'last-collected.json', collection(item))
    def fail(*args, **kwargs):
        raise RuntimeError('cookie=DO-NOT-STORE https://private.invalid/?signature=DO-NOT-STORE')
    monkeypatch.setattr(lectures, 'run_collection', fail)
    assert lectures.main(['--root', str(job.root)]) == 1
    output = capsys.readouterr().out
    assert 'DO-NOT-STORE' not in output
    assert json.loads(output)['reason'] == 'startup-failed'


def test_hls_fragmented_mp4_map_is_local_and_live_or_byterange_is_refused(tmp_path):
    fetcher = FakeFetcher()
    fetcher.texts[MEDIA] = '#EXTM3U\n#EXT-X-MAP:URI="init.mp4?token=secret"\n#EXTINF:1,\npart.m4s?token=secret\n#EXT-X-ENDLIST'
    path = lectures.MediaDownloader(fetcher).download(MEDIA, tmp_path)
    assert '#EXT-X-MAP:URI="init-0.mp4"' in path.read_text()
    assert 'secret' not in path.read_text()
    assert len(fetcher.downloads) == 2
    fetcher.texts[MEDIA] = '#EXTM3U\n#EXTINF:1,\npart.ts'
    with pytest.raises(lectures.LectureError, match='unsupported-live-stream'):
        lectures.MediaDownloader(fetcher).download(MEDIA, tmp_path)
    fetcher.texts[MEDIA] += '\n#EXT-X-BYTERANGE:100@0'
    with pytest.raises(lectures.LectureError, match='unsupported-playlist'):
        lectures.MediaDownloader(fetcher).download(MEDIA, tmp_path)


def test_failed_lecture_does_not_block_the_next_lecture(job, item):
    data = collection(item)
    data['items'].append({**item, 'content_id': 100, 'id': '7:learning:42'})
    def resolve(row):
        if row['content_id'] == 99:
            raise lectures.LectureError('protected-stream')
        return lectures.Resolved(captions=[CAPTION])
    job.resolver.resolve.side_effect = resolve
    result = job.run(data)
    assert (result['failed'], result['done']) == (1, 1)
    assert state(job)['reason'] == 'protected-stream'
    assert json.loads(job.manifest.read_text())['7:100']['status'] == 'done'
    assert_clean(job)


def test_dash_is_conservatively_refused_before_any_download(job, item):
    job.resolver.resolve.return_value = lectures.Resolved(media='https://media.invalid/protected.mpd')
    assert job.run(collection(item))['failed'] == 1
    assert state(job)['reason'] == 'protected-stream'
    assert job.downloader.paths == []
    assert_clean(job)


@pytest.mark.parametrize('device,count,override,expected', [
    ('auto', 1, None, ('cuda', 'float16')),
    ('auto', 0, None, ('cpu', 'int8')),
    ('cpu', 1, None, ('cpu', 'int8')),
    ('cuda', 1, None, ('cuda', 'float16')),
    ('cpu', 0, 'float32', ('cpu', 'float32')),
    ('cuda', 1, 'int8_float16', ('cuda', 'int8_float16')),
    ('auto', 1, 'float32', ('cuda', 'float32')),
    ('auto', 0, 'float32', ('cpu', 'float32')),
])
def test_device_resolution_uses_only_fake_probe(device, count, override, expected, monkeypatch):
    import builtins
    original = builtins.__import__
    backend_imports = []
    def guarded(name, *args, **kwargs):
        if name.split('.')[0] in ('ctranslate2', 'faster_whisper'):
            backend_imports.append(name)
            raise AssertionError('real backend import forbidden')
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', guarded)
    probe = Mock(return_value=count)
    assert lectures.resolve_stt_config(device, override, probe=probe) == expected
    assert probe.call_count == int(device != 'cpu')
    assert backend_imports == []


@pytest.mark.parametrize('count', [0, -1])
@pytest.mark.parametrize('compute_type', [None, 'int8'])
def test_explicit_cuda_unavailable_fails_closed_with_fake_probe(count, compute_type):
    with pytest.raises(lectures.STTUnavailable, match='^stt-unavailable$'):
        lectures.resolve_stt_config('cuda', compute_type, probe=lambda: count)


@pytest.mark.parametrize('device', ['auto', 'cuda'])
def test_probe_failure_uses_cpu_only_for_auto(device):
    def unavailable():
        raise RuntimeError('test-only private backend message')
    if device == 'auto':
        assert lectures.resolve_stt_config(device, probe=unavailable) == ('cpu', 'int8')
    else:
        with pytest.raises(lectures.STTUnavailable, match='^stt-unavailable$'):
            lectures.resolve_stt_config(device, probe=unavailable)


@pytest.mark.parametrize('device,count,override,resolved', [
    ('auto', 1, None, ('cuda', 'float16')),
    ('auto', 0, None, ('cpu', 'int8')),
    ('cpu', 1, None, ('cpu', 'int8')),
    ('cuda', 1, None, ('cuda', 'float16')),
    ('cuda', 1, 'int8_float16', ('cuda', 'int8_float16')),
])
def test_resolved_stt_keeps_selected_model_and_local_only(tmp_path, monkeypatch, device, count, override, resolved):
    model = Mock(return_value=SimpleNamespace(transcribe=lambda *args, **kwargs:
        (iter([SimpleNamespace(start=0, text='fixture transcript')]), None)))
    monkeypatch.setitem(sys.modules, 'faster_whisper', SimpleNamespace(WhisperModel=model))
    probe = Mock(return_value=count)
    engine = lectures.FasterWhisperSTT('selected-local-model', device=device, compute_type=override, probe=probe)
    probe.assert_not_called()
    model.assert_not_called()
    for _ in range(2):
        assert engine.transcribe(tmp_path / 'audio.wav') == [lectures.Segment(0, 'fixture transcript')]
    model.assert_called_once_with('selected-local-model', device=resolved[0], compute_type=resolved[1],
                                  local_files_only=True)
    assert probe.call_count == int(device != 'cpu')


def test_unavailable_cuda_records_failed_manifest_and_cleans_media(job, item):
    job.stt = lectures.FasterWhisperSTT(device='cuda', probe=lambda: 0)
    result = job.run(collection(item))
    assert result['done'] == 0 and result['failed'] == 1
    assert state(job)['reason'] == 'stt-unavailable'
    assert state(job)['status'] == 'failed'
    assert_clean(job)


def test_caption_job_never_probes_or_loads_stt_even_with_explicit_cuda(job, item):
    probe = Mock(side_effect=AssertionError('captions do not need STT'))
    job.stt = lectures.FasterWhisperSTT(device='cuda', probe=probe)
    job.resolver.resolve.return_value = lectures.Resolved(captions=[CAPTION])
    assert job.run(collection(item))['done'] == 1
    probe.assert_not_called()
    assert job.stt._engine is None
    assert job.downloader.paths == job.audio.paths == []
    assert_clean(job)


@pytest.mark.parametrize('options,device,compute', [
    ([], 'auto', None),
    (['--device', 'cpu'], 'cpu', None),
    (['--device', 'cuda', '--compute-type', 'float32'], 'cuda', 'float32'),
    (['--device', 'auto', '--compute-type', 'int8'], 'auto', 'int8'),
])
def test_cli_device_compute_options_reach_collection(job, item, monkeypatch, capsys, options, device, compute):
    icampus.write(job.root / 'last-collected.json', collection(item))
    run = Mock(return_value={'done': 0, 'failed': 0, 'failures': []})
    monkeypatch.setattr(lectures, 'run_collection', run)
    assert lectures.main(['--root', str(job.root), '--model', 'chosen-model', *options]) == 0
    assert json.loads(capsys.readouterr().out)['failed'] == 0
    assert run.call_args.kwargs['device'] == device
    assert run.call_args.kwargs['compute_type'] == compute
    assert run.call_args.kwargs['model'] == 'chosen-model'
    assert run.call_args.kwargs['out_dir'] is None


def test_cli_rejects_unknown_device(capsys):
    with pytest.raises(SystemExit) as exc:
        lectures.main(['--device', 'invalid'])
    assert exc.value.code == 2
    assert 'invalid choice' in capsys.readouterr().err


@pytest.mark.parametrize('options,device,compute', [
    ({}, 'auto', None),
    ({'device': 'cpu'}, 'cpu', None),
    ({'device': 'cuda', 'compute_type': 'int8_float16'}, 'cuda', 'int8_float16'),
])
def test_run_collection_passes_stt_configuration_lazily(tmp_path, item, monkeypatch, options, device, compute):
    monkeypatch.setattr(lectures, 'PROJECT', tmp_path)
    @contextlib.contextmanager
    def browser(*args, **kwargs):
        yield object(), object(), SimpleNamespace(close=Mock())
    fetcher = FakeFetcher()
    fetcher.close = Mock()
    monkeypatch.setattr(lectures, 'authenticated', browser)
    monkeypatch.setattr(lectures, 'SessionFetcher', lambda ctx: fetcher)
    monkeypatch.setattr(lectures, 'BrowserResolver', lambda page: SimpleNamespace(resolve=lambda item:
        lectures.Resolved(captions=[CAPTION])))
    factory = Mock(return_value=lectures.FakeSTT())
    monkeypatch.setattr(lectures, 'FasterWhisperSTT', factory)
    result = lectures.run_collection(collection(item), tmp_path / 'state/icampus',
        out_dir=tmp_path / 'output', model='chosen-model', language='en', **options)
    assert result['done'] == 1
    factory.assert_called_once_with('chosen-model', 'en', device=device, compute_type=compute)
    assert factory.return_value.calls == []
    fetcher.close.assert_called_once()


def test_real_upload_failure_stays_failed_then_retries_and_skips(job, item, monkeypatch):
    job.out_dir = None
    job.uploader = nb_drive.upload_file
    monkeypatch.setattr(nb_drive, 'require_rclone', lambda: '/fake/rclone')
    upload = Mock(side_effect=[SimpleNamespace(returncode=1), SimpleNamespace(returncode=0)])
    monkeypatch.setattr(nb_drive.subprocess, 'run', upload)
    first = job.run(collection(item))
    assert first['done'] == 0 and first['failed'] == 1
    assert state(job)['status'] == 'failed' and state(job)['attempts'] == 1
    assert 'output' not in state(job)
    assert_clean(job)
    assert job.run(collection(item))['done'] == 1
    assert state(job)['status'] == 'done' and state(job)['attempts'] == 2
    assert state(job)['output'].startswith('muse:SERVER-MIRROR/icampus/')
    assert job.run(collection(item)) == {'done': 0, 'failed': 0, 'failures': []}
    assert upload.call_count == 2
    assert_clean(job)


@pytest.mark.parametrize('directory', ['out_dir', 'temp_dir'])
@pytest.mark.parametrize('symlink', [False, True])
def test_local_server_mirror_rejects_transcript_directories(tmp_path, monkeypatch, directory, symlink):
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    mirror = tmp_path / 'workspace/server-mirror'
    target = mirror / 'icampus'
    if symlink:
        mirror.mkdir(parents=True)
        alias = tmp_path / 'alias'
        alias.symlink_to(mirror, target_is_directory=True)
        target = alias / 'icampus'
    with pytest.raises(lectures.LectureError, match='^local-server-mirror-forbidden$'):
        lectures.LectureProcessor(tmp_path / 'state', None, None, None, None, None,
                                  **{directory: target})
    assert not target.exists()


@pytest.mark.parametrize('held_lock', ['lectures.lock', 'run.lock'])
def test_runtime_locks_refuse_overlapping_jobs(tmp_path, item, monkeypatch, held_lock):
    monkeypatch.setattr(lectures, 'PROJECT', tmp_path)
    root = tmp_path / 'state/icampus'
    root.mkdir(parents=True)
    browser = Mock(side_effect=AssertionError('locked jobs must not open browser'))
    monkeypatch.setattr(lectures, 'authenticated', browser)
    with (root / held_lock).open('a') as lock:
        lectures.fcntl.flock(lock, lectures.fcntl.LOCK_EX | lectures.fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            lectures.run_collection(collection(item), root)
    browser.assert_not_called()


@pytest.mark.parametrize('failure', [SystemExit, GeneratorExit])
def test_baseexception_cleanup_checkpoints_failed_manifest(job, item, failure):
    def interrupt(*args):
        raise failure()
    job.stt.transcribe = interrupt
    with pytest.raises(failure):
        job.run(collection(item))
    assert state(job)['status'] == 'failed'
    assert_clean(job)


def test_local_write_failure_cleans_media_and_records_failure(job, item, monkeypatch):
    write = lectures.write
    def fail_local(path, text):
        if Path(path).parent == job.out_dir:
            raise OSError('test-only private path')
        return write(path, text)
    monkeypatch.setattr(lectures, 'write', fail_local)
    assert job.run(collection(item))['failed'] == 1
    assert state(job)['status'] == 'failed'
    assert_clean(job)


def test_module_import_never_imports_optional_stt_backends(monkeypatch):
    import builtins
    import importlib.util
    original = builtins.__import__
    blocked = Mock(side_effect=AssertionError('optional backend import forbidden'))
    def guarded(name, *args, **kwargs):
        if name.split('.')[0] in ('ctranslate2', 'faster_whisper'):
            return blocked(name)
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', guarded)
    spec = importlib.util.spec_from_file_location('offline_lecture_import', lectures.__file__)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    blocked.assert_not_called()


def test_cuda_dry_run_never_probes_or_loads_model(job, item, monkeypatch, capsys):
    icampus.write(job.root / 'last-collected.json', collection(item))
    factory = Mock(side_effect=AssertionError('dry run must not construct STT'))
    monkeypatch.setattr(lectures, 'FasterWhisperSTT', factory)
    assert lectures.main(['--root', str(job.root), '--dry-run', '--device', 'cuda',
                          '--compute-type', 'float16']) == 0
    assert len(json.loads(capsys.readouterr().out)['lectures']) == 1
    factory.assert_not_called()


def test_resolver_starts_real_lecture_instead_of_returning_silent_preloader(item, monkeypatch):
    page = FakePage('player-hls.html')
    preloader = 'https://lcms.invalid/viewer/uniplayer/preloader.mp4'
    real = 'https://media.invalid/lecture.mp4'
    page.snapshot.update(media=[preloader], captions=[], hints=1)
    control = Mock()
    control.count.return_value = 1
    control.is_visible.return_value = True
    control.click.side_effect = lambda **kwargs: page.snapshot.update(media=[real])
    page.locator = Mock(return_value=SimpleNamespace(first=control))
    ticks = iter(i / 10 for i in range(1000))
    monkeypatch.setattr(lectures.time, 'monotonic', lambda: next(ticks))
    def goto(*args, **kwargs):
        route = Mock(request=SimpleNamespace(url=preloader, resource_type='media'))
        page.context.route.call_args.args[1](route)
    page.goto = goto
    result = lectures.BrowserResolver(page).resolve(item)
    assert result.media == real
    control.click.assert_called_once()


def test_resolver_uses_full_lecture_metadata_and_excludes_intro(item, monkeypatch):
    page = FakePage('player-hls.html')
    intro = 'https://lcms.invalid/settings/viewer/uniplayer/intro1.mp4'
    real = 'https://media.invalid/full-lecture.mp4'
    page.snapshot.update(media=[intro], captions=[], hints=0, stories=[
        {'intro': True, 'duration': 0, 'media': intro},
        {'intro': False, 'duration': 3557.47, 'media': real},
    ])
    ticks = iter(i / 10 for i in range(1000))
    monkeypatch.setattr(lectures.time, 'monotonic', lambda: next(ticks))
    result = lectures.BrowserResolver(page).resolve(item)
    assert result.media == real
    assert result.duration == 3557.47
    assert result.referer == page.url


def test_resolver_refuses_to_silently_drop_later_stories(item):
    page = FakePage('player-hls.html')
    page.snapshot['stories'] = [
        {'intro': False, 'duration': 30, 'media': 'https://media.invalid/part1.mp4'},
        {'intro': False, 'duration': 60, 'media': 'https://media.invalid/part2.mp4'},
    ]
    with pytest.raises(lectures.LectureError, match='multipart-player'):
        lectures.BrowserResolver(page).resolve(item)


def test_fetcher_preserves_player_referer_for_vod_download(monkeypatch):
    fetcher = lectures.SessionFetcher(SimpleNamespace(cookies=lambda: []))
    fetcher.referer = 'https://lcms.invalid/em/lecture-id'
    @contextlib.contextmanager
    def get(url, **kwargs):
        assert kwargs['headers'] == {'Referer': fetcher.referer}
        yield SimpleNamespace(status_code=200, headers={'content-type': 'text/vtt'},
                              iter_content=lambda _: [b'WEBVTT\n\n00:00.000 --> 00:01.000\nhello'])
    monkeypatch.setattr(fetcher.session, 'get', get)
    assert 'hello' in fetcher.text('https://vod.invalid/captions.vtt')
    fetcher.close()
