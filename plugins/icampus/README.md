# iCampus integration for Hermes

Collects iCampus course material and generates the daily Korean checklist with
Hermes's agent and the KingoGPT model API at `http://127.0.0.1:8000/v1`.
This is a standalone Python integration launched by Hermes cron; it requires no
core modifications or plugin registration.

Run from the iCampus project at `~/project/icampus`. The launcher uses the active
Hermes source installation and the browser dependencies in this project's `.venv`.

```sh
uv venv --python 3.14
uv pip install -r plugins/icampus/requirements.txt
.venv/bin/python -m playwright install chromium
./run -m plugins.icampus.icampus_briefing
./run -m plugins.icampus.schedule
```

The briefing command collects fresh data and prints the checklist. Hermes cron
handles delivery. `--existing` uses today's saved collection without recollecting.
The schedule command inspects existing job `9ac94e057587`; `--install` updates its
08:00 Asia/Seoul schedule and launcher. `--trigger` runs it and sends its output.

Runtime data and saved browser sessions are in `$HERMES_HOME/state/icampus/`;
iCampus credentials are in `$HERMES_HOME/state/icampus-credentials.json`.
The model API key comes from `$HERMES_HOME/.env` (`OPENAI_API_KEY`). The default
profile is resolved by `hermes_constants.get_hermes_home()`.
The timetable used for academic recommendations is `timetable.json` here.

KingoGPT limits each upstream query to 150,000 UTF-16 units. The briefing keeps
requests below 120,000 units, including its instructions. Large collections are
split at item boundaries with complete bodies and shared context retained, then
their reviewed tasks are combined into the final checklist. Intermediate results
are saved in `state/icampus/batch-results/`; request sizes and stages are recorded
in `prompt-metrics.json`. A failed stage preserves the previous checklist.
The daily alert covers today plus the next six dates in Asia/Seoul, across
calendar-week and year boundaries. Its three sections are 오늘 할 일, 앞으로 7일,
and 주요 변경. It targets 1,500–2,000 characters, with at most two study
recommendations and three meaningful new changes. Imminent mandatory deadlines
take precedence over the length target. Old undated checks, distant unchanged
exams, course rules, optional material and past events stay out of daily alerts.
All source items and bodies remain in briefing-input.json; nothing is deleted.
After synthesis, source links restore only omitted obligations explicitly dated
inside the seven-day window, including exams. Completed aliases are excluded.
Lectures sharing a LearningX URL are distinguished by their source item IDs.

`icampus_extract.py` is the optional legacy extraction path; the daily job does
not use it. It now calls the same OpenAI-compatible KingoGPT API.

For tests, install `pytest` in `.venv` and run
`./run -m pytest -q tests/plugins/icampus plugins/icampus/tests`.

The 2026-09-23 migration moved code, tests, credentials and runtime state from
KingoGPT. Original source and the previous cron launcher are preserved under
`$HERMES_HOME/migration-backups/icampus-*/`. Scheduling and the integration
runtime now belong to Hermes. Historical reports may contain original paths.

## 강의자료·공지 Google Drive 업로드

수집된 Canvas 파일과 LearningX PDF·파일을 iCampus 인증으로 다운로드한 즉시
`muse:SERVER-MIRROR/icampus/<과목명>/`에 복사합니다. 폴더명에서 과목 코드·분반·
교수명은 생략합니다. 파일명·확장자·크기·단어 수 필터나 KingoGPT 판정은 없습니다.
공지는 한 건마다 `<과목명> - <공지 제목> [<공지ID>].md` 파일로 만들어 같은 과목
폴더에 올립니다. 각 파일은 해당 공지의 제목·게시일·본문·원문 링크를 포함합니다.
동일 제목의 공지도 구분되며, 제목 수정 시 기존 파일을 이름 변경해 중복을 남기지
않습니다. 별도 과제 섹션의 항목도 같은 경로에
`<과목명> - <과제 제목> [assignment-<과제 ID>].md`로 올립니다.
과제 안내 본문, 마감일, 제출 가능 기간과 제출 상태를 포함하며,
공지가 없는 과목의 과제도 내보냅니다. 공지와 과제의 ID는 별도로 구분합니다.

LearningX 파일명이 비어 있는 자료는 뷰어의 인증된 Commons 메타데이터 GET 조회로
다운로드 URL을 찾습니다. 이 경로는 학습 진행정보와 독립적으로 조회하고, 뷰어를
참조 페이지로 지정한 브라우저 다운로드의 실제 응답을 저장합니다. 일부 자료는
같은 URL을 일반 HTTP 클라이언트로 다시 요청하면 오류 페이지를 반환하므로,
브라우저가 받은 파일을 그대로 사용합니다.

```sh
./run -m plugins.icampus.nb_sync --dry-run
./run -m plugins.icampus.nb_sync --existing --budget 1800
```

`--existing`은 오늘의 정상 수집 결과를 재사용합니다. 생략하면 수집부터 실행합니다.
`--dry-run`은 업로드할 파일과 공지 목록만 출력하며 다운로드·업로드·상태 저장을
하지 않습니다. `--budget`은 수집부터 업로드까지의 전체 시간 제한입니다.
자료 파일명은 `<course_id>-<file_id>-<원래 파일명>`이고, 공지 파일은 매번 복사하여
수정된 내용을 반영합니다. rclone이 같은 원격 파일을 비교합니다. 이전에 올린
자료는 과목명 폴더로 옮겨 보존하고, 통합 공지 파일은 개별 파일로 교체했습니다.
현재 학기 수집 결과의 모든 과목을 포함하며, 이전 다섯 과목 제한은
적용하지 않습니다. 새 과목도 별도 허용 목록 설정 없이 자동으로 포함됩니다.

호스트의 업로드용 설정은 `/home/eruin/.config/rclone/icampus-upload.conf`이며,
Google 쓰기 권한으로 인증되어 있습니다. `eruin`의 기본 rclone 설정도 이 파일을
사용하므로 `RCLONE_CONFIG`를 생략할 수 있습니다. 기존 읽기 전용 설정
`/home/muse/.config/rclone/rclone.conf`는 미러에서 계속 사용합니다.

상태는 `$HERMES_HOME/state/icampus/drive.json`, `drive-seen.json`, `drive.lock`에
저장합니다. `notice_uploads`는 개별 공지의 경로를 기록합니다. 성공한 자료만
다음 실행에서 건너뛰며, 과거 필터·판정으로 제외된 자료와
실패한 다운로드·업로드는 다시 시도합니다. 자료 한 건의 실패가 다른 자료나 공지의
업로드를 막지 않습니다. 실패가 있으면 종료 코드 1, 잠금 경합은 2입니다.

실행 방법과 상태 이관에 대한 자세한 설명은 [DRIVE_SYNC.md](DRIVE_SYNC.md)를 참고하세요.
이전 NotebookLM 로그인·업로드 모듈과 체크포인트는 보존되어 있습니다.

## 공용 GPU 강의 전사

2026-11-01부터 이 호스트의 Hermes 게이트웨이는 `ICAMPUS_SHARED_STT=1`을 전달합니다. 자막 우선 정책은 유지하고, 음성 전사가 필요한 경우 `/home/eruin/project/voice-gpu`의 단일 CUDA STT 모델을 공유합니다. 오디오는 30초 단위 낮은 우선순위로 처리하여 실시간 대화 요청이 구간 사이에 먼저 실행될 수 있습니다. 수동 실행은 `/home/eruin/project/voice-gpu/lectures-gpu`를 사용합니다. 환경변수가 없는 기존 로컬 STT 경로와 오프라인 테스트는 유지됩니다. 운영 및 실측 결과는 공용 서버의 `README.md`에 있습니다.


### 자동 전사 운영 (2026-11-01)

매일 08:15(Asia/Seoul)의 기존 자료 동기화 실행기에 `ICAMPUS_SHARED_STT=1`과
`nb_sync --existing --lectures --budget 1800`을 적용했습니다. 성공한 강의는
`lectures.json`을 기준으로 건너뛰고, 실패하거나 시간 제한으로 남은 강의는
다음 실행에서 다시 시도합니다. 전사 Markdown의 저장 위치는
`muse:SERVER-MIRROR/icampus/<과목명>/`입니다.

전사 브라우저는 수집기의 iCampus 인증 세션과 로그인 경로를 사용합니다.
UniPlayer 메타데이터에서 인트로를 제외한 강의 원본을 선택하고, VOD 요청에는
플레이어 참조 페이지를 전달합니다. 여러 본편으로 구성된 플레이어는 일부만
저장하지 않고 `multipart-player`로 보고합니다.

초기 누적 강의는 `icampus-lecture-backfill` 사용자 서비스로 순차 처리합니다.
진행 상태와 로그는 `$HERMES_HOME/state/icampus/lecture-backfill.json` 및
`lecture-backfill.log`에서 확인합니다. 원본 영상과 오디오는 강의별 처리 후 삭제하고
원격 업로드가 성공한 전사 파일만 완료로 기록합니다.

### 영어 강의의 이중 언어 전사 (2026-11-03)

과목 코드 앞의 과목명이 영어로만 적힌 강의(Probability and Random Process,
Computer Programming for Engineers, Debate in English)는 공유 STT에 `language=en`을
전달해 영어 원문을 한 번 전사합니다. 자막 트랙의 언어를 확인할 수 없으므로 이
경로는 오디오를 원본으로 사용합니다. 이후 기존 로컬 KingoGPT API로 영어 전사문을
한국어로 번역하여 같은 `.transcript.md`에 영어 원문과 한국어 번역을 각각 저장합니다.
두 버전은 구간별 타임스탬프가 같습니다. 한국어 음성 인식을 추가로 실행하지 않습니다.

영어 전사 체크포인트는 `$HERMES_HOME/state/icampus/lecture-english/`, 번역 청크
캐시는 `lecture-translation-cache/`에 보관합니다. 번역·업로드 재시도는 영어 텍스트를
재사용합니다. 영상·오디오는 기존처럼 작업 후 삭제합니다. 번역에 실패하면 완료로
기록하지 않습니다. `en-ko-v1`이 없는 기존 영어 강의 출력은 다음 자동 실행에서
한 번 다시 생성한 뒤, 이 형식으로 업로드가 완료되면 건너뜁니다.
번역 요청은 32개 구간·6,000자 이내로 나누며, 응답의 구간 수가 맞지 않거나 JSON이
잘린 경우에는 텍스트 청크만 더 작게 나누어 재시도합니다.
