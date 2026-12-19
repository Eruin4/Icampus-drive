# iCampus file sync to Google Drive

Run the pipeline from the iCampus project root:

```bash
./run -m plugins.icampus.nb_sync --dry-run --existing
./run -m plugins.icampus.nb_sync --existing --budget 1800
```

The flags remain `--dry-run`, `--existing`, and `--budget`. Without
`--existing`, sync first runs the iCampus collector as before. Dry-run only
prints a plan; it does not download, upload, or require rclone.

Install rclone on PATH and configure the existing `muse` remote with
`rclone config`, with a Google authorization that allows uploads. Files go to
`muse:SERVER-MIRROR/icampus/<subject name>/`. Folder names omit the collector's
course-code, section and teacher suffix. IDs remain internal checkpoint keys;
duplicate subject sections get a distinguishing suffix. Upload filenames keep the
existing deterministic `<course_id>-<file_id>-<original filename>` format.
The uploader preserves any subdirectories beneath the staged course folder;
the downloader's private hash directories are not part of the upload path.

Each file uses `rclone copy --checksum`. Identical remote files are skipped by
content on retries, even though temporary staging files have new modification
times. Changed contents can be updated.
Each downloaded course file is copied immediately. There is no filename,
extension, size, word-count, or KingoGPT selection step. Authentication and
download error handling remain in place. SHA256 is recorded for checkpoints;
identical content in different course files is still uploaded under each name.

Each collected announcement is a separate Markdown file named
`<subject name> - <notice title> [<notice ID>].md` in its subject folder.
Each file contains the subject, title, date, source link and one notice body.
Credentials in URL userinfo and recognized authentication query parameters are
removed before export, including inventories saved by older collectors.
IDs keep identical titles distinct. Each run copies the current notice content;
if its title changes, the existing file is renamed before the copy so it stays
one file per notice. The intended rename is checkpointed before moving; retries
finish that move before applying another title edit. A missing source is accepted
only after rclone confirms that the recorded destination exists as a file.
Other lookup/move failures remain retryable errors.
Assignments from the separate Assignments section use the same export pipeline,
even when a course has no announcements. Each assignment is named
`<subject name> - <assignment title> [assignment-<assignment ID>].md` and includes
its instructions, source link, due date (or an explicit missing-date marker),
availability and closing times, submission status and submission types when
provided by iCampus. Assignment IDs are separate from announcement IDs, so
matching titles and numeric IDs cannot overwrite each other. Both sections
remain independent when a professor posts the same task in both places.
The existing `notice_files` and `notices_uploaded` summaries include both kinds.
Courses without announcements or assignments have no notice export.
The old combined `<course_id>-notices.md` exports were retired during migration.

Drive checkpoints use `state/icampus/drive.json`, `drive-seen.json`, and
`drive.lock` beneath the configured Hermes home. On the first Drive sync,
course records and semester metadata are read from the existing
`notebooklm.json`. Every course in the current-semester collection is included;
legacy `course_scope` allowlists are removed from Drive checkpoints and ignored.
NotebookLM upload/seen history is not used to suppress
Drive uploads, so existing collected files are uploaded to Drive. Later
runs use the Drive checkpoints. `courses.*.drive_folder_name` preserves folder
labels, and `notice_uploads` tracks individual notice paths for title edits.
Announcement keys remain `<course_id>:<notice_id>`; assignment keys use
`<course_id>:assignment:<assignment_id>`. Both content and title edits follow
the existing checksum copy and retryable rename behavior.
Material checkpoints are keyed by `<course_id>:<file_id>` and record SHA256 plus
a revision of the collected update time, filename and size hint. Only a successful
upload of the same revision suppresses a file. An LMS edit is downloaded again;
rclone skips the transfer if its bytes still match. Old digest-keyed checkpoints
are migrated and checked once because they lack revision metadata. The separate
`drive-seen.json` remains diagnostic and cannot suppress material uploads.
Back up `drive.json` before upgrading; older sync code cannot read the new keys.
Restore that backup when rolling back the code.
Previous policy rejections and failed downloads/uploads remain eligible for retry,
and sync returns a nonzero status when it records failures. `last_sync` advances
only after a complete run. `last_attempt` and `last_status` (`running`, `partial`,
or `synced`) distinguish interruptions and incomplete attempts. A process killed
without cleanup leaves `running`; rerun to resume the per-file checkpoints.

Course folder labels are reserved before uploads and kept for archived courses,
so retries and later semesters cannot silently share a folder. Disambiguating
suffixes survive UTF-8 truncation. Already overlapping saved folder labels stop
sync with an error: inspect the remote files and repair those course records
before retrying. Course, notice and material identifiers must be 1–20 ASCII
digits (LearningX file identifiers use the `learningx-` prefix).

The sync does not delete old material filenames or reconcile files manually
deleted from Drive. Content changes without any LMS revision metadata change
cannot be detected by the local checkpoint. Back up the state before removing a
material checkpoint to force a download and checksum comparison.

Run the offline tests from a full Hermes checkout:

```bash
scripts/run_tests.sh plugins/icampus/tests -q
```

The optional local-backend rclone tests use an empty
configuration and temporary directories; set `ICAMPUS_TEST_RCLONE` to a test
binary if rclone is not on PATH. They never use the configured Google remote.

`nb_notebooklm.py`, `nb_login.py`, and the old NotebookLM checkpoint files
remain available for reverting the destination change.

On this host the mirror uses `/home/muse/.config/rclone/rclone.conf` with
`drive.readonly`. Uploads use the separately authorized
`/home/eruin/.config/rclone/icampus-upload.conf` with `drive` scope. The default
`eruin` rclone configuration links to that upload configuration, so the commands
above work without setting `RCLONE_CONFIG`. To specify it explicitly, set
`RCLONE_CONFIG=/home/eruin/.config/rclone/icampus-upload.conf`.
