"""Manual Google login in the Chromium profile reused by NotebookLM sync."""
import fcntl
import os
import subprocess
import sys
import time
from pathlib import Path

from plugins.icampus.icampus import PROJECT
from plugins.icampus.nb_notebooklm import HOME, NotebookError, browser, check_login


def main():
    os.umask(0o077)
    root = PROJECT / 'state/icampus'
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(root / 'notebooklm.lock', 'a', encoding='utf-8') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('NotebookLM 동기화/로그인이 실행 중입니다.', file=sys.stderr)
            return 2
        try:
            from playwright.sync_api import sync_playwright

            profile = root / 'notebooklm-profile'
            profile.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(profile, 0o700)
            with sync_playwright() as playwright:
                executable = playwright.chromium.executable_path
            if not Path(executable).is_file():
                raise NotebookError('Chromium 설치 필요: python -m playwright install chromium')
            print('열린 브라우저에서 Google 로그인 후 NotebookLM 목록을 확인하세요. '
                  '완료되면 이 프로필의 Chromium 창을 모두 닫고 터미널에서 Enter를 누르세요.',
                  flush=True)
            # Launch a normal browser for Google's interactive sign-in.
            with subprocess.Popen(
                [executable, f'--user-data-dir={profile}', '--new-window', HOME],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            ) as process:
                input()
                if process.wait() != 0:
                    raise NotebookError('로그인 브라우저가 정상 종료되지 않았습니다.')
            with browser(headless=True, deadline=time.monotonic() + 75) as ctx:
                ctx.page.goto(HOME, wait_until='domcontentloaded', timeout=45000)
                ctx.page.wait_for_timeout(1500)
                check_login(ctx.page)
            print('NotebookLM 로그인 프로필 저장 및 재사용 확인 완료.')
            return 0
        except (Exception, KeyboardInterrupt) as exc:
            reason = str(exc) if isinstance(exc, NotebookError) else type(exc).__name__
            print('NotebookLM 로그인 실패: ' + reason, file=sys.stderr)
            return 1


if __name__ == '__main__':
    sys.exit(main())
