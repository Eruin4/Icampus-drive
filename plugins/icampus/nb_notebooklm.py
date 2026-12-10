"""Original synchronous Playwright automation for per-course NotebookLM sources.

Site flows and selector choices were informed by the MIT-licensed
kof-notebooklm-mcp reference: client/browser.py, pages/notebooks.py and
pages/notebook_detail.py. This module is an independent implementation.
"""
from __future__ import annotations
import contextlib
import hashlib
import logging
import os
import re
import time
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from plugins.icampus.icampus import PROJECT, load, write
from plugins.icampus.nb_files import MAX_BYTES
from plugins.icampus.nb_filter import MAX_WORDS, word_count

LOG = logging.getLogger(__name__)
HOME = 'https://notebooklm.google.com'
ALLOWED_HOSTS = ('notebooklm.google.com', 'notebook.google.com')
NOTEBOOK_URL = re.compile(r'https://notebook(lm)?\.google\.com/notebook/([A-Za-z0-9_-]+)')
LOGIN_HELP = 'Google 로그인 필요: iCampus 프로젝트에서 ./run -m plugins.icampus.nb_login 을 실행해 한 번 로그인하세요.'
CARDS = ('mat-card.project-button-card', '[data-testid="notebook-card"]', 'a[href*="/notebook/"]')
CREATE = ('[data-testid="create-notebook"]', 'button[aria-label*="Create new notebook"]',
          'button[aria-label*="새 노트북"]', 'button[aria-label*="建立新的筆記本"]',
          'button:has-text("Create new")', 'button:has-text("새로 만들기")', 'button:has-text("새 노트북")')
TITLE = ('input.title-input', '[data-testid="notebook-title-input"]')
PANELS = ('section.source-panel', '[data-testid="sources-panel"]')
ROWS = ('div.single-source-container', '[data-testid="source-item"]')
ADD = ('button.add-source-button', '[data-testid="add-source"]',
       'button[aria-label="Add source"]', 'button:has-text("Add source")',
       'button:has-text("소스 추가")', 'button:has-text("출처 추가")', 'button:has-text("新增來源")')
DIALOG = ('mat-dialog-container', '[role="dialog"]')
BUSY = '[aria-busy="true"], mat-progress-spinner, [role="progressbar"], [data-testid="processing"], .loading, .spinner, .processing'
EMPTY = '[data-testid="empty-sources"], .empty-source-container, .no-sources, .empty-state'


class NotebookError(RuntimeError):
    pass


class LoginRequired(NotebookError):
    pass


@dataclass
class PageContext:
    page: object
    deadline: float
    last_upload: dict | None = None


def normalized(value):
    return re.sub(r'\s+', ' ', unicodedata.normalize('NFKC', value)).strip().casefold()


def notebook_url(notebook_id):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', notebook_id):
        raise NotebookError('NotebookLM 노트북 식별자 형식 오류')
    return HOME + '/notebook/' + notebook_id


def _page(ctx):
    return getattr(ctx, 'page', ctx)


def _timeout(ctx, limit=30):
    remaining = getattr(ctx, 'deadline', time.monotonic() + limit) - time.monotonic()
    if remaining <= 0:
        raise NotebookError('NotebookLM 실행 시간 제한 초과')
    return max(1, int(min(limit, remaining) * 1000))


def _visible(parent, selectors):
    for selector in selectors:
        locator = parent.locator(selector).first
        if locator.count() and locator.is_visible():
            return locator
    return None


def check_login(page):
    host = urlsplit(page.url).hostname
    if host not in ALLOWED_HOSTS:
        raise LoginRequired(LOGIN_HELP)
    wall = page.locator('input[type="email"], input[type="password"], a[href*="accounts.google.com/ServiceLogin"]')
    if any(wall.nth(i).is_visible() for i in range(wall.count())):
        raise LoginRequired(LOGIN_HELP)
    buttons = page.get_by_role('button', name=re.compile(r'^(Sign in|로그인|登入)$', re.I))
    if any(buttons.nth(i).is_visible() for i in range(buttons.count())):
        raise LoginRequired(LOGIN_HELP)


def screenshot(ctx):
    """Private debug artifacts use random names, never course/user/file names."""
    try:
        folder = PROJECT / 'state/icampus/nb-debug'
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = folder / (uuid.uuid4().hex + '.png')
        _page(ctx).screenshot(path=str(path), timeout=5000)
        os.chmod(path, 0o600)
    except Exception:
        LOG.warning('NotebookLM 실패 스크린샷 저장 실패')


@contextlib.contextmanager
def browser(headless=True, deadline=None, *, block_service_workers=False):
    from playwright.sync_api import sync_playwright
    profile = PROJECT / 'state/icampus/notebooklm-profile'
    profile.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(profile, 0o700)
    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            user_data_dir=str(profile), headless=headless,
            service_workers='block' if block_service_workers else 'allow',
            executable_path=playwright.chromium.executable_path,
            # Match manual Chromium's OS keyring so its Google cookies remain readable.
            ignore_default_args=['--password-store=basic', '--use-mock-keychain'],
            viewport={'width': 1280, 'height': 900})
        ctx = PageContext(context.pages[0] if context.pages else context.new_page(),
                          deadline if deadline is not None else time.monotonic() + 1800)
        ctx.page.set_default_timeout(15000)
        try:
            yield ctx
        finally:
            context.close()


def _goto(ctx, url):
    page = _page(ctx)
    page.goto(url, wait_until='domcontentloaded', timeout=_timeout(ctx, 45))
    if urlsplit(page.url).hostname not in ALLOWED_HOSTS:
        # Google can briefly visit accounts.google.com to refresh a saved session.
        try:
            page.wait_for_url(re.compile(r'https://notebook(lm)?\.google\.com(?:/|$)'),
                              timeout=_timeout(ctx, 10))
        except Exception:
            check_login(page)
            raise
    check_login(page)


def _wait_visible(ctx, selectors, limit=30):
    until = time.monotonic() + _timeout(ctx, limit) / 1000
    while time.monotonic() < until:
        check_login(_page(ctx))
        element = _visible(_page(ctx), selectors)
        if element is not None:
            return element
        _page(ctx).wait_for_timeout(300)
    raise NotebookError('NotebookLM 화면 요소 확인 실패')


def _close_dialog(ctx):
    if _visible(_page(ctx), DIALOG) is not None:
        _page(ctx).keyboard.press('Escape')
        _page(ctx).wait_for_timeout(300)


def _open(ctx, notebook_id):
    _goto(ctx, notebook_url(notebook_id))
    _wait_visible(ctx, PANELS)
    _close_dialog(ctx)
    # Angular may mount the source panel before populating its rows.
    _page(ctx).wait_for_timeout(1000)


def _cards(page):
    for selector in CARDS:
        cards = page.locator(selector)
        if cards.count():
            return cards
    return page.locator(CARDS[0])


def _card_info(card):
    title = card.locator('span.project-button-title, [data-testid="notebook-title"]').first
    text = title.inner_text().strip() if title.count() else card.inner_text().strip().split('\n')[0]
    href = card.get_attribute('href') or ''
    link = card.locator('a[href*="/notebook/"]').first
    if not href and link.count():
        href = link.get_attribute('href') or ''
    match = NOTEBOOK_URL.match(HOME + href if href.startswith('/notebook/') else href)
    if match:
        return match[2], text
    if title.count():
        match = re.fullmatch(r'project-([A-Za-z0-9_-]+)-title', title.get_attribute('id') or '')
        if match:
            return match[1], text
    value = card.get_attribute('data-notebook-id')
    if value:
        notebook_url(value)
        return value, text
    raise NotebookError('노트북 목록 형식 변경: 식별자 확인 실패')


def _list_notebooks(ctx):
    _goto(ctx, HOME)
    _wait_visible(ctx, (*CARDS, *CREATE))
    page = _page(ctx)
    # Collect cards while scrolling; IDs prevent double-counting virtualized rows.
    result, previous, stable = {}, None, 0
    while stable < 3:
        _timeout(ctx)
        cards = _cards(page)
        for i in range(cards.count()):
            notebook_id, title = _card_info(cards.nth(i))
            result[notebook_id] = title
        snapshot = frozenset(result)
        stable = stable + 1 if snapshot == previous else 0
        previous = snapshot
        more = page.get_by_role('button', name=re.compile(r'^(Load more|Show more|더 보기)$', re.I))
        if more.count() and more.first.is_visible() and more.first.is_enabled():
            more.first.click(timeout=_timeout(ctx))
            stable = 0
        elif cards.count():
            cards.last.scroll_into_view_if_needed(timeout=_timeout(ctx))
        page.wait_for_timeout(500)
    return result


def _rename(ctx, title):
    _close_dialog(ctx)
    field = _wait_visible(ctx, TITLE)
    field.fill(title, timeout=_timeout(ctx))
    field.press('Enter', timeout=_timeout(ctx))
    field.blur(timeout=_timeout(ctx))
    _page(ctx).wait_for_timeout(750)
    if normalized(field.input_value()) != normalized(title):
        raise NotebookError('NotebookLM 과목명 저장 확인 실패')


def ensure_notebook(page_ctx, course_name) -> tuple[str, bool]:
    """Prefer exact normalized title; reject ambiguous prefix matches.

    Journal a just-created notebook before renaming so a failed rename can be
    resumed without creating another notebook on the next run.
    """
    ctx = page_ctx
    try:
        target = normalized(course_name)
        if not target:
            raise NotebookError('빈 과목명')
        pending_path = PROJECT / 'state/icampus/nb-notebooks-pending.json'
        pending = load(pending_path, {})
        key = hashlib.sha256(target.encode('utf-8')).hexdigest()
        if key in pending:
            notebook_id = pending[key]
            try:
                _open(ctx, notebook_id)
            except NotebookError:
                del pending[key]
                write(pending_path, pending)
                LOG.warning('NotebookLM 생성 복구 노트북 열기 실패: 오래된 복구 기록 제거 후 다시 조회')
            else:
                _rename(ctx, course_name)
                _open(ctx, notebook_id)
                if normalized(_wait_visible(ctx, TITLE).input_value()) != target:
                    raise NotebookError('과목명 저장 재확인 실패')
                del pending[key]
                write(pending_path, pending)
                return notebook_id, False
        notebooks = _list_notebooks(ctx)
        exact = [nid for nid, title in notebooks.items() if normalized(title) == target]
        matches = exact or [nid for nid, title in notebooks.items() if normalized(title).startswith(target)]
        if len(matches) > 1:
            raise NotebookError('같은 과목명 노트북이 여러 개임: 이름 확인 필요')
        if matches:
            _open(ctx, matches[0])
            return matches[0], False
        _wait_visible(ctx, CREATE).click(timeout=_timeout(ctx))
        _page(ctx).wait_for_url(NOTEBOOK_URL, timeout=_timeout(ctx))
        match = NOTEBOOK_URL.match(_page(ctx).url)
        if not match:
            raise NotebookError('새 노트북 URL 확인 실패')
        notebook_id = match[2]
        pending[key] = notebook_id
        write(pending_path, pending)
        _rename(ctx, course_name)
        # Reload to confirm the rename survived a server round trip.
        _open(ctx, notebook_id)
        if normalized(_wait_visible(ctx, TITLE).input_value()) != target:
            raise NotebookError('새 노트북 과목명 저장 실패')
        del pending[key]
        write(pending_path, pending)
        return notebook_id, True
    except Exception:
        screenshot(ctx)
        raise


def _panel_rows(ctx):
    panel = _wait_visible(ctx, PANELS)
    for selector in ROWS:
        rows = panel.locator(selector)
        if rows.count():
            return panel, rows
    return panel, panel.locator(ROWS[0])


def _row_title(row):
    title = row.locator('div.source-title, [data-testid="source-title"]').first
    if not title.count():
        raise NotebookError('출처 제목 확인 실패')
    return title.inner_text().strip()


def _count_loaded(ctx):
    panel, rows = _panel_rows(ctx)
    # Prefer an explicit total when available, including a virtualized source list.
    headers = panel.locator('[data-testid="source-count"], h2, h3, .source-panel-title')
    for i in range(headers.count()):
        text = headers.nth(i).inner_text().strip()
        match = re.fullmatch(r'(?:Sources|소스|출처|來源)\s*\((\d+)\)|\s*(\d+)\s*(?:sources|개)', text, re.I)
        if match:
            return max(int(match[1] or match[2]), rows.count())
        if headers.nth(i).get_attribute('data-testid') == 'source-count' and text.isdecimal():
            return max(int(text), rows.count())
    if panel.locator(BUSY).count():
        raise NotebookError('출처 목록 로딩 중: 개수 확인 불가')
    if rows.count():
        # Fail closed for lists that advertise virtualization without a total.
        if panel.locator('cdk-virtual-scroll-viewport, [data-virtualized="true"]').count():
            raise NotebookError('가상 출처 목록 전체 개수 확인 불가')
        return rows.count()
    if panel.locator(EMPTY).count() or panel.get_by_text(re.compile(
            r'No sources|Add sources to get started|소스가 없|출처가 없|소스를 추가하여|尚未新增來源', re.I)).count():
        return 0
    raise NotebookError('출처 목록 형식 확인 실패: 빈 목록으로 추정하지 않음')


def source_count(page_ctx, notebook_id) -> int:
    try:
        _open(page_ctx, notebook_id)
        previous = None
        for _ in range(4):
            count = _count_loaded(page_ctx)
            if previous == count:
                return count
            previous = count
            _page(page_ctx).wait_for_timeout(750)
        raise NotebookError('출처 개수 안정화 실패')
    except Exception:
        screenshot(page_ctx)
        raise


def _matching_source(ctx, name):
    _, rows = _panel_rows(ctx)
    names = {normalized(name), normalized(Path(name).stem)}
    matches = [rows.nth(i) for i in range(rows.count()) if normalized(_row_title(rows.nth(i))) in names]
    if len(matches) > 1:
        raise NotebookError('동일 업로드 출처가 여러 개임: 수동 확인 필요')
    return matches[0] if matches else None


def _wait_processed(ctx, name):
    until = time.monotonic() + _timeout(ctx, 180) / 1000
    stable = 0
    while time.monotonic() < until:
        check_login(_page(ctx))
        alerts = _page(ctx).locator('[data-testid="error"], [role="alert"], mat-snack-bar-container')
        for i in range(alerts.count()):
            if alerts.nth(i).is_visible() and re.search(
                    r'error|failed|exceed|limit|too large|unable|오류|실패|초과|한도|錯誤|失敗', alerts.nth(i).inner_text(), re.I):
                raise NotebookError('NotebookLM 업로드 거부: 형식/무료 한도 확인 필요')
        row = _matching_source(ctx, name)
        if row is not None:
            icons = row.locator('mat-icon').all_text_contents()
            if row.locator('[data-testid="source-error"], .source-error, [data-status="failed"]').count() or any(
                    x.strip() in ('error', 'error_outline', 'warning') for x in icons):
                raise NotebookError('NotebookLM 출처 처리 실패: 형식/단어 수 한도 확인 필요')
            busy = row.locator(BUSY).count() or any(x.strip() in (
                'sync', 'progress_activity', 'hourglass_top', 'pending') for x in icons)
            stable = 0 if busy else stable + 1
            if stable >= 4:
                return row.get_attribute('data-source-id') or row.get_attribute('data-id') or None
        else:
            stable = 0
        _page(ctx).wait_for_timeout(750)
    raise NotebookError('NotebookLM 출처 처리 확인 시간 초과 (다음 실행에서 재확인)')


def add_file_source(page_ctx, notebook_id, file_path) -> str | None:
    """Retry safely by the deterministic course/file upload filename.

    last_upload distinguishes success with no exposed source ID from cap skips.
    Exceptions are caught per file by nb_sync; subsequent calls reopen the page.
    """
    ctx, path = page_ctx, Path(file_path)
    ctx.last_upload = {'status': 'pending'}
    try:
        if path.stat().st_size > MAX_BYTES:
            raise NotebookError('파일 크기 200MB 초과')
        words = word_count(path)
        if words is not None and words > MAX_WORDS:
            raise NotebookError('출처 단어 수 500,000 초과')
        count = source_count(ctx, notebook_id)
        existing = _matching_source(ctx, path.name)
        if existing is not None:
            source_id = _wait_processed(ctx, path.name)
            ctx.last_upload = {'status': 'uploaded', 'recovered': True}
            return source_id
        if count >= 50:
            ctx.last_upload = {'status': 'skipped', 'reason': '무료 노트북 출처 50개 한도'}
            LOG.warning('NotebookLM 업로드 건너뜀: 무료 노트북 출처 50개 한도')
            return None
        _wait_visible(ctx, ADD).click(timeout=_timeout(ctx))
        dialog = _wait_visible(ctx, DIALOG)
        inputs = dialog.locator('input[type="file"]')
        if not inputs.count():
            option = dialog.get_by_role('button', name=re.compile(r'Upload files|파일 업로드|파일 선택', re.I)).first
            if not option.count():
                raise NotebookError('NotebookLM 파일 업로드 입력 확인 실패')
            with _page(ctx).expect_file_chooser(timeout=_timeout(ctx)) as chooser:
                option.click(timeout=_timeout(ctx))
            chooser.value.set_files(str(path), timeout=_timeout(ctx))
        else:
            inputs.first.set_input_files(str(path), timeout=_timeout(ctx))
        source_id = _wait_processed(ctx, path.name)
        ctx.last_upload = {'status': 'uploaded', 'recovered': False}
        return source_id
    except Exception:
        ctx.last_upload = {'status': 'failed'}
        screenshot(ctx)
        raise
