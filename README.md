# ExamDesk

Secure MCQ examinations for college computer labs. A sister product of AxonDesk,
built to run next to it on the same server and to use AxonDesk's lab-PC agent to
prove that a student is sitting at a real college lab PC.

- **Every student gets their own paper**: N questions drawn at random from the
  chosen topics, in their own order, with shuffled options. The draw is stored
  server-side and is stable for that attempt.
- **The browser never holds the paper.** It fetches one question at a time (text
  and option texts only) and answers by option position. Correct answers never
  leave the server until faculty publish the results.
- **The server is the authority** for the clock, autosave, grading, the
  violation policy and the final submit. The browser only reports events.
- **Invigilators see every desk live** (WebSockets): status, answered count, time
  left, violations, the AxonDesk PC name, and can unlock, extend time, allow a
  move to another PC, allow an unverified device, or force submit. Every action
  is audit-logged.

Stack: Django 5.2, Channels/Daphne, PostgreSQL 16, Redis 7, server-rendered
templates and small vanilla JavaScript (no framework, no CDN, strict CSP with no
inline script or style).

## Roles

| Role | Can |
|---|---|
| Platform superuser | Django admin at `/django-admin/` (colleges, users). Nobody else can open it. |
| College admin | Institutional overview; faculty accounts; departments, subjects, classes/batches; students (CSV / Excel / Google Sheets import with preview); lab-computer registry; examination permissions; college settings: allowed networks, trusted AxonDesk tenants, authorised-PCs-only, violation policy, permission enforcement; admin and student activity logs. Everything faculty can do, never restricted by permissions. |
| Faculty | Question bank (MCQ, four options by default, up to six, one correct, subject + topics, CSV/XLSX import), exams (subject, classes, questions × marks per question, duration, window), projector code, live monitor (invigilator view), results. With permissions enforced: only for the departments / subjects / classes granted to them. |
| Student | No password. Signs in with exam code + roll number + student ID, lands on their dashboard (this exam with its status and countdown, instructions, their own examination history and released results), then the waiting room, warning and exam. |

### Departments, subjects, lab PCs, permissions

- **Departments and subjects** (`academics.Department`, `academics.Subject`): classes, questions and exams
  link to them (nullable, so older data is unchanged). An exam with a subject draws only from that
  subject's questions. The question import accepts an optional `subject` column (name or code).
- **Lab computers** (`exams.LabComputer`): every PC that passes AxonDesk attestation is recorded with its
  hostname, AxonDesk device id, first/last seen and check-in count. Admins authorise, revoke or label
  them (audit-logged). With **Only authorised lab PCs may sit exams** on, sign-in from an attested PC that
  is not authorised is refused (`device_unauthorised`, shown on the monitor and in the student log) with a
  message naming the PC. The invigilator's **Allow unverified device** still admits one student (it skips
  attestation altogether) and is audit-logged; the student's sign-in event records the waiver.
- **Examination permissions** (`exams.ExamPermission`): grants of a department, subject or class with
  *create* and/or *run*. With **Enforce examination permissions** on, a faculty member may act on an exam
  only when every class and its subject are covered (a department grant covers its subjects and classes).
  *Create* = new/edit/publish; *run* = projector, monitor (HTTP and websocket), invigilator actions,
  results. Enforced in `exams/permissions.py` on every faculty view and the monitor consumer; admins are
  never restricted; with enforcement off, nothing changes for existing colleges.
- **Mark for review** (`AttemptQuestion.marked_for_review`, `POST /exam/api/mark/`): persisted per answer
  with the same guards as an answer (not before the start, not while locked, not after submit); shown in
  the navigator, the submit summary and the staff attempt page.
- **Marks per question** (`Exam.marks_per_question`, default 1): total marks = questions × marks; results
  and CSV show marks next to the raw correct count.
- **Submission receipt**: an HMAC-derived code (`services.receipt_code`) with the time and answered count,
  shown to the student and on the staff attempt page; it contains no answers.

Every query is scoped to the signed-in user's college; another college's objects
answer 404.

## How an exam runs

1. Faculty create an exam (classes, topics, questions per student such as 10, 15,
   25, 35 or any N up to the pool, duration, opening window) and **publish** it.
   Publishing creates a 6-character code without look-alike characters; show it
   with **Projector code**.
2. Students open `https://examdesk.codexonic.cloud/exam/`, type the code, their
   roll number and student ID, and land on their dashboard (`/exam/home/`), which takes them into
   the waiting room (and moves there by itself when the warning opens). Sign-in marks attendance (time, IP, AxonDesk PC name). One
   attempt per student per exam; a second sign-in from another browser is refused
   until the invigilator presses **Allow move**.
3. The exam runs in full screen. Answers autosave on every change; if the network
   drops, they queue in the browser and are retried. The timer is the server's.
   When time is up the attempt is submitted by the server, even if the browser is
   gone (the `scheduler` container sweeps every 15 s, and every request checks too).
4. Faculty see scores immediately; students see theirs (with the correct answers)
   once faculty press **Publish results** and the student signs in again with the
   same code.

### Timeline: waiting room, warning, synchronized start

Relative to the exam's scheduled start T0 (settings `EXAM_WAITING_ROOM_SECONDS` = 300,
`EXAM_WARNING_SECONDS` = 60):

| When | Student sees | Server |
|---|---|---|
| before T0−5 min | "opens at …", the sign-in page retries by itself | sign-in refused (`not_open`) |
| T0−5 → T0−1 min | **waiting room**: exam facts, server-synced countdown, readiness checks (connection, full screen, single monitor, lab PC) | attendance marked at sign-in; events recorded but **not counted** |
| T0−1 min → T0 | **warning**: what is detected and what happens, generated from the college policy; tick "I have read and understood" + enter full screen | acknowledgement time stored on the attempt and in the student activity log |
| T0 | question 1 for everyone at once | every attempt created before T0 has `started_at = T0` |
| after T0 | late arrivals skip the waiting room but must acknowledge first; their clock runs from sign-in | not acknowledged by T0: the clock still runs from T0, the acknowledgement is recorded as late |

No question, answer or submit is accepted before T0 and before the acknowledgement;
violations in that time are recorded as "before the start (not counted)". The monitor
shows *waiting room*, *warning screen* and *acknowledged* states with counts.

### Recovery codes (one per attempt)

For a student locked, or auto-submitted for violations, by mistake, faculty open
**Issue recovery code** on the monitor, review the violations, enter a reason
(audit-logged) and get an 8-character code (no look-alike characters) shown once.
It is stored only as an HMAC bound to that attempt, is valid 10 minutes, works once,
and is invalidated after 5 wrong entries (plus a per-attempt rate limit). The student
types it on the locked or submitted screen: a locked exam is unlocked; an auto-submitted
one is reopened with the time it had left at submission (capped by the exam end).
The attempt is then on **final warning**: the student acknowledges it, and the next
violation is a final submit that nobody can undo and no second code can reopen.

### Audit log

College admins see two views: **Admin activity** (logins, imports, exams, results,
settings, every invigilator action including recovery codes with their reason) and
**Student activity** (sign-in, waiting room, warning acknowledgement, each violation,
lock/unlock, submits, recovery). Both filter by exam, class, roll number, type and
date, newest first, and export CSV (formula-injection safe). Rows are colour coded
through `--event-*` CSS variables, always as a status label with its text.

### Violation policy (server-enforced)

Detected in the browser and reported immediately: tab/window switch, leaving full
screen, developer tools (heuristic), copy/cut/paste and copy shortcuts, print/save
shortcuts, a second monitor (Screen API, where available), page reload (detected
server-side), the window made small, and a failed AxonDesk re-check. Copy,
select, right-click, drag and print are blocked; every question carries a
roll-number + name watermark and is drawn on a canvas, so its text is not in the
page to select.

| Policy (college admin chooses) | 1st | 2nd | 3rd |
|---|---|---|---|
| `lock_then_submit` (default) | locked | final submit | |
| `lock_lock_submit` | locked | locked | final submit |

Locked means the student sees a locked screen and the server refuses answers
until an invigilator unlocks it; the monitor raises a live alert. Two reports
within 2 seconds (blur + visibilitychange from one switch) count once. Events
while already locked are recorded for the invigilator but not counted. A final
submit cannot be undone, except once by a recovery code when it was an
auto-submit for violations (see above).

### Network and lab-PC checks

- **Allowed networks** (college settings, CIDR list): sign-in and every exam
  request must come from these ranges. The client address is the last
  `X-Forwarded-For` hop, which our own Caddy writes; nothing to its left is
  trusted, and the header is ignored entirely unless `EXAMDESK_TRUST_PROXY=true`.
- **Trusted AxonDesk tenants** (college settings): when set, the exam page asks the
  local AxonDesk agent (`http://127.0.0.1:47853/attest`) for a signed attestation
  before sign-in completes and every 60 s during the exam. Contract:
  single-use 2-minute nonce from ExamDesk; Ed25519 JWS with `aud=examdesk`,
  `iss` = the AxonDesk URL, `tid` in the college's tenant list, `exp/iat` within
  60 s skew; keys from `AXONDESK_JWKS_URL` (cached 1 h, refetched on unknown
  `kid`). Failure blocks sign-in; mid-exam a failure after one retry, or a browser
  that stops attesting (checked server-side), is a `device_unverified` violation.
  **Allow unverified device** bypasses it for one student in one exam (logged).
  See `exams/attestation.py` and `exams/tests/helpers.py` (`AttestationSigner`).

  Lab PCs run Chrome with a public page calling a loopback address; Chrome's Local
  Network Access rules may prompt. Allow it once per lab image, or set the Chrome
  policy `LocalNetworkAccessAllowedForUrls` to `https://examdesk.codexonic.cloud`.

### Mobile exams (camera proctored)

A per-exam setting, **Mobile exam (camera proctored)** (`Exam.mobile_proctored`), for exams written on the
students' own phones. Phones cannot run AxonDesk, so for this exam the front camera replaces the lab-PC
check (attestation is skipped even when the college has AxonDesk tenants). **Allow any network (mobile
data)** (`mobile_any_network`, default on) lets phones on mobile data in; off, the college's allowed
networks still apply. **Keep camera snapshots for** 7 / 30 / 90 / 180 days (`snapshot_retention_days`).

- **Before the start** (`static/js/proctor.js`): a consent notice (what is recorded, who sees it, how long
  it is kept), then the front camera (`getUserMedia`, `facingMode: user`, no audio) with a live preview and
  a face check (exactly one face, close enough, light enough, phone upright) held for 1.5 s; the head pose
  and eye position at that moment become the student's baseline. The server refuses the warning
  acknowledgement (`camera_required`) until consent was given and the camera reported "on" in the last
  60 s, so without camera permission the exam cannot start. Full screen is requested where it exists
  (Android Chrome) and the page tries to lock portrait; iPhone Safari has no element full screen, so there
  the exam continues without it and leaving the app is still caught by visibility and focus.
- **During the exam**: MediaPipe Face Landmarker (tasks-vision 1.4.0, WebAssembly, self-hosted in
  `static/vendor/mediapipe/`, see `SOURCE.txt`) runs on the phone at 5 frames a second. Video never leaves
  the phone. The page reports *proctoring events* (`POST /exam/api/proctor/`: kind, detector confidence,
  duration, age) and a heartbeat every 10 s; questions are only served while the camera reported "on" in
  the last 60 s (`428 camera_required`, never a violation). Snapshots (`POST /exam/api/snapshot/`): a
  JPEG of at most 320 px every 30 s, at the face check and at each violation.
- **The server decides** (`settings.PROCTOR_RULES`, `services.proctor_report`). Head and eye angles are
  measured from the student's baseline: turned more than 28° sideways, 25° up or down, or eyes more than
  16 % of the eye width to the side. A glance at the screen is not a violation.

  | Event | Violation when | Otherwise |
  |---|---|---|
  | No face | 5 s without a break (confidence ≥ 0.5), or 3 times ≥ 1.5 s in 2 min | logged |
  | More than one face | 2 s (≥ 0.6), or twice ≥ 1 s in 2 min | logged |
  | Looking away | 6 s (≥ 0.6), or 4 times ≥ 1.5 s in 2 min | logged |
  | Camera stopped / permission withdrawn | at once | |
  | Camera paused by the phone | 3 s | logged |
  | Phone rotated out of portrait | 2 s, or 3 times in 2 min | |
  | Long-press, text selection, context menu (blocked) | 3 within 60 s | logged |
  | Too far, too close, too dark, face tracking unavailable | never | logged, shown to faculty |

  Plus the browser events every exam has, reported directly: leaving the app or tab (`visibilitychange`,
  `pagehide`, `blur`), leaving full screen, copy/cut/paste, reload. A violation goes through the college's
  lockout policy like any other (lock, then submit; the 2-second duplicate window; recovery codes and the
  final warning). Events are validated (known kinds, confidence 0–1, at most 40 per request, 240 a minute
  per attempt), stored idempotently by (page id, sequence) so a retry over a flaky connection never counts
  twice, and dated from their age so a queued event keeps its real time. Size heuristics for devtools and
  the small-window check are off on phones (the address bar and keyboard resize the viewport).
- **Snapshots** are JPEG only (checked from the bytes, not the name or the declared type), at most 150 KB
  and 640 px a side, at most 8 a minute per attempt, stored in the database (`ProctorSnapshot`, the
  containers are read-only) with `expires_at` = upload + retention. The scheduler deletes expired ones every
  sweep (`close_expired_attempts`), and an expired one is never served. Only staff of the exam's college
  with run permission for that exam can open them (`/staff/exams/<exam>/snapshots/<id>/`, `no-store`);
  opening a student's camera panel is written to the admin audit log.
- **Faculty**: the live monitor shows a Camera column (latest snapshot, camera on / off / no report,
  number of flags); clicking it opens the camera panel with the latest snapshot, the snapshot strip, the
  timeline of violations, flags and camera events, and Unlock / Recovery code. The attempt page has the
  full timeline and gallery. Student activity has full sentences for consent, the face check and the camera
  stopping.
- **CSP**: the mobile exam page alone adds `'wasm-unsafe-eval'` to `script-src` (WebAssembly compilation
  only; JavaScript `eval` stays blocked) and `camera=(self)` to `Permissions-Policy`. Everything is served
  from `'self'`; no CDN, no worker, no `blob:` script. Every other page keeps `script-src 'self'` and
  `camera=()`.
- **Weight**: the phone downloads about 7.7 MB once (WebAssembly 4.2 MB gzipped, model 3.3 MB, cached
  under hashed names). If face tracking cannot load (an old phone without WebAssembly SIMD, or 90 s on a
  slow network) the exam still runs with the camera and snapshots, and the monitor shows "no tracking".

**What it cannot do.** A browser cannot stop a second device from photographing the screen, cannot see
anyone outside the camera's view, cannot hear, and cannot stop a student who modifies the page. Face
tracking is a deterrent and a record for faculty to review, not proof. Keep students where an invigilator
can see them.

## UploadDesk: document submissions with copy detection

A module of ExamDesk (`uploaddesk/`) on its own domain, **uploaddesk.codexonic.cloud**.
Same colleges, classes, students and staff logins; everything runs on our server and
student documents never leave it (no external AI service).

- **Faculty** (ExamDesk staff area, **UploadDesk → Submissions**, `/staff/uploads/`) create a
  submission for classes: assignment or practical examination, instructions, open/close
  time, Word and/or PDF, re-submission until close on/off, "practical (contains code)",
  thresholds, starter/template files (their content never counts as copying). Publishing
  issues a 6-character code. The results page ranks flagged pairs; **Compare** shows both
  documents side by side with matched passages highlighted and numbered (exact copy /
  reworded / code structure) and a review (reviewed, confirmed copying, false positive,
  note). CSV export; every action in the audit log as a sentence.
- **Students** open `https://uploaddesk.codexonic.cloud/`, sign in with the submission
  code + roll number + student ID, and upload **.docx or PDF only** (20 MB). The receipt
  shows the SHA-256 of the file and the time; replacing the file is allowed until close
  if faculty allow it (the latest version is the one checked).
- **Validation** (`uploaddesk/files.py`): the type comes from the bytes, not the name (a
  mismatching extension is refused); refused: `.doc`/OLE (also password-protected Word),
  `.docm`/macros (`vbaProject.bin`, macro content types), Word templates, encrypted PDFs,
  zip bombs (member count, declared sizes and ratios checked before decompressing, every
  read capped), XML with DTD/entities (defusedxml). Parsing runs in a child process with
  a 30 s limit (and a memory limit on Linux). Image-only (scanned) PDFs are accepted and
  marked "needs manual review"; there is no OCR.
- **Copy detection** (`uploaddesk/similarity.py`, content only; file names and metadata
  are never read):
  - *Exact copy*: winnowing fingerprints (5-word shingles, window 4) of normalised text;
    score = share of the smaller document's fingerprints found in the other. Default flag
    at **25 %** (and at least 8 shared fingerprints).
  - *Reworded*: passages (sentence windows of about 25 to 90 words) embedded with
    **all-MiniLM-L6-v2** (int8 ONNX, 23 MB, onnxruntime on the CPU, tokenizer in plain
    Python; no torch). Two passages match at cosine **≥ 0.80**; score = share of a
    document's passages that match without being exact copies. Default flag at **30 %**.
    Embeddings are stored per submission; each upload is compared with every earlier
    submission (and, optionally, earlier batches of the same subject).
  - *Code* (practicals): code blocks are detected (monospaced runs in Word plus a line
    classifier), tokenised with identifiers → `V`, strings → `S`, numbers → `N`, comments,
    spacing and `#include`/`import` lines dropped (keywords and standard names kept), and
    winnowed (12 tokens, window 6), so renamed variables and reformatting still match.
    Default flag at **40 %**.
  - *Expected content is ignored*: (a) anything in the starter/template files; (b) text,
    passages or code present in **≥ 40 %** of the submissions (from 5 submissions on), e.g.
    the standard functions every correct program uses; (c) shared code runs shorter than
    24 tokens (single standard calls).
  - Checks run in the **`uploaddesk-worker`** container (`manage.py uploaddesk_worker`, a
    DB-backed job table), never in the request; the results page shows live progress.
    When a submission closes, everything is checked once more against the full set.
- **Barred students** (`uploaddesk/integrity.py`): at sign-in and upload ExamDesk asks
  AxonDesk (`POST {AXONDESK_INTEGRITY_URL}`, `Authorization: Bearer
  {AXONDESK_INTEGRITY_TOKEN}`, body `{"tenant", "roll"}`, for each of the college's
  AxonDesk tenants) whether the roll number is barred from submissions; barred students
  are refused with a clear message and the refusal is audit-logged with AxonDesk's
  reason. Optionally (per submission) students ExamDesk auto-submitted for violations are
  refused too. **Unreachable AxonDesk = refused (fail-closed)** by default, with answers
  cached 60 s and outages 20 s: otherwise a barred student could upload simply while
  AxonDesk is down, while an honest student only waits a minute. Set
  `UPLOADDESK_INTEGRITY_FAIL_MODE=open` during a planned AxonDesk outage. With no AxonDesk
  tenant on the college or no token, the AxonDesk check is skipped.
- **Host routing** (`uploaddesk/middleware.py`): requests for a host in `UPLOADDESK_HOSTS`
  use `uploaddesk/urls_public.py` (student pages and health checks only; staff pages are
  404 there). `/upload/` on the ExamDesk host redirects to it. Cookies are host-only
  (`__Host-` prefix), so the two sites never share a session.

### Adding uploaddesk.codexonic.cloud to the VPS

1. DNS: an **A record `uploaddesk` → `187.4.218.249`** (the same IP as `examdesk`).
2. On the server: `cd /opt/examdesk && sudo deploy/update.sh` (adds the
   `uploaddesk-worker` service and the `examdesk-uploads` volume; the image now includes
   the 23 MB model), then `sudo deploy/add-uploaddesk.sh uploaddesk.codexonic.cloud`.
   That records `UPLOADDESK_DOMAIN`, extends `DJANGO_ALLOWED_HOSTS` and
   `DJANGO_CSRF_TRUSTED_ORIGINS`, creates `AXONDESK_INTEGRITY_TOKEN` if missing, restarts the
   containers, writes `/etc/caddy/sites/uploaddesk.caddy` (25 MB request limit; see
   `deploy/uploaddesk.caddy.example`), reloads Caddy and checks the site.
3. Put the same `AXONDESK_INTEGRITY_TOKEN` value in AxonDesk's `deploy/.env.production`
   and restart AxonDesk (its "Integrity API" section). Local development needs nothing:
   the student pages are at `/upload/`; run `python manage.py uploaddesk_fetch_model` once
   for the reworded-copy model and `python manage.py uploaddesk_worker --loop 5` for checks.

## Local development

Windows (PowerShell) or any shell with Python 3.13:

```sh
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements/base.txt   # Linux/macOS: .venv/bin/python
.venv/Scripts/python manage.py migrate
.venv/Scripts/python manage.py seed_demo --password "pick-a-dev-password"
.venv/Scripts/python manage.py runserver 127.0.0.1:8000
```

No environment is needed locally: SQLite, an in-memory channel layer and cache,
`DEBUG` on. `seed_demo` creates `demo_admin` and `demo_faculty`, two classes, 40
students (`CS2001` …), 60 questions and a draft exam; publish it from the exam page
and use the code at `/exam/`. Run the scheduler loop in another terminal if you
want server-side auto-submit while the browser is closed:
`python manage.py close_expired_attempts --loop 15`.

Tests:

```sh
.venv/Scripts/python manage.py test
```

CI (`.github/workflows/ci.yml`) runs the checks, a production-settings check,
shell syntax and the test suite on every push and pull request.

### Design system

One stylesheet, `static/css/app.css`, in numbered sections: fonts, tokens, base/text styles, app shell,
page header/toolbar/tabs/segmented/pagination, buttons, form controls, tables/status labels, panels/KPIs/
charts/calendar, notices/empty states/toasts, dialog/menus/command palette, student pages, the examination
interface, the live monitor, projector/errors, responsive (320 → 2560), reduced motion, print. Components
use only semantic tokens. Behaviour lives in `static/js/app.js` (toasts, dialogs and confirm forms,
sidebar drawer, menus, security-alert notifications, command palette on Ctrl/⌘+K or `/`, theme) and
`static/js/components.js` (custom select/listbox with keyboard and type-ahead and a searchable variant,
date and date-time picker, number stepper, file drop zone). Every enhanced control keeps the real
`<select>` / `<input>` as the source of truth, so forms work and validate on the server without JavaScript.
Templates: `staff_base.html` (sidebar + top bar), `public_base.html` (student and sign-in pages, always
light), `_field.html` / `_form.html` (one field renderer for every form), `{% icon %}` from
`accounts/templatetags/ui.py` (SVG sprite `static/img/icons.svg`).

### Colours

Semantic tokens at the top of `static/css/app.css` (`--bg`, `--surface`, `--line`, `--text`,
`--text-muted`, `--primary`, `--link`, `--focus`, `--selected`, `--ok`/`--warn`/`--danger` and their
`-bg`/`-line`, `--event-*`); swap a value in one place.

| Light | | Dark (staff only) | |
|---|---|---|---|
| Paper `#F6F5F1` | page | Jet black `#0A0A0A` | page |
| Sheet `#FCFBF9` | tables, panels, exam sheet | `#141414` / `#1C1C1C` | raised surfaces |
| Rule `#E1DED6` | hairlines | `#2A2A2A` | hairlines |
| Slate `#565C66` | muted text | Linen 70 % `#B3AFAA` | muted text |
| Graphite `#16191D` | text | Linen `#FBF5EE` | text; primary buttons are Linen with `#0A0A0A` text |
| Admiralty `#1E3A5F` / Deep `#152B47` | primary actions, links, focus, selection (never a status) | Admiralty-lit `#93B4DC` | links, focus, selection only |
| Harbour Tint `#E6ECF3` | selected rows / options | `#17212C` | selected |
| Verified `#1D6B47` on `#E2F0E7`, Caution `#7F5300` on `#FAEFD6`, Alert `#A12B22` on `#FAE3E0` | status, always with a text label | `#5DBE8C`, `#E0A83A`, `#F2867C` as text/borders | status |

Student pages, the projector and the examination screen are locked to the light theme
(`data-theme-lock`). Every text pair is at least 4.5:1.

### Typography (AxonDesk's, exactly)

Bundled in `static/fonts/` (woff2, latin + latin-ext, from Google Fonts, SIL Open Font License; licences
`static/fonts/OFL-*.txt`): Instrument Serif 400 normal and italic, Inter Tight 400–700 (variable),
JetBrains Mono 400–500 (variable). `@font-face` uses paths relative to the stylesheet, so collectstatic /
WhiteNoise serve them under hashed names as `font/woff2`, allowed by CSP `font-src 'self'`; nothing is
fetched from Google at runtime. The two most used files are preloaded.

Values taken from AxonDesk (`investor_demo/index.html` and `investor_demo/src/styles.css`):

| Token | Value | AxonDesk source |
|---|---|---|
| `--serif` / `--sans` / `--mono` | `"Instrument Serif", Georgia, "Times New Roman", serif` / `"Inter Tight", "Segoe UI", system-ui, sans-serif` / `"JetBrains Mono", ui-monospace, "Cascadia Mono", monospace` | `:root` |
| body | 15px / 1.5 Inter Tight, antialiased | `body` |
| page title (`h1`, `.t-title`) | Instrument Serif 400, `clamp(30px, 3.2vw, 42px)` / 1.02, −0.01em | `.topbar h1` |
| display (`.t-display`) | `clamp(36px, 4.6vw, 62px)` / 1.02, −0.012em | `.lede h2` |
| heading (`h2`) | 27px / 1.1, −0.005em | `.panel-head h2` |
| subheading (`h3`) | 22px / 1.1 | `.policy-card-title h3` |
| figure | 24px / 1.15 serif | `.fact-grid strong` |
| brand | 27px / 1, −0.01em | `.brand` |
| eyebrow 13px, subtitle 14px, lede 16px, label 13px, button 14px/500 (compact 13px), input 15px, nav 14.5px, table 14px, th 12.5px/500, status 13px/500, meta 12.5px, mono 12.5px, note 12px mono, empty 14.5px | | matching AxonDesk selectors |
| responsive | ≤425: h2 24px; ≤375: h1 30px; ≤320: h1 28px; ≥2560: body 17px, h1 54px, h2 33px, h3 26px, figure 28px, brand 34px, table 16px, th 14px, mono 14px, button 16px, input 17px | AxonDesk media queries |

## Deploying on the VPS next to AxonDesk

ExamDesk runs as its own Docker Compose project `examdesk` in `/opt/examdesk`,
with its own PostgreSQL and Redis containers and volumes, and its own Caddy site
file `/etc/caddy/sites/examdesk.caddy`. AxonDesk publishes its web container on
`127.0.0.1:8000`; ExamDesk uses **`127.0.0.1:8100`** (change with `--port`).

1. DNS: add an **A record `examdesk` → `187.4.218.249`** (for
   `examdesk.codexonic.cloud`) and wait until it resolves.
2. On the server (Docker, the compose plugin and Caddy are already installed for
   AxonDesk, and the main Caddyfile already imports `/etc/caddy/sites/*.caddy`):

   ```sh
   sudo git clone https://github.com/CODEGENANDTEAM/ExamDesk.git /opt/examdesk
   cd /opt/examdesk
   sudo deploy/install.sh examdesk.codexonic.cloud --college "Your College Name"
   ```

   The installer writes `deploy/.env.production` (random secrets, `chmod 600`),
   builds the image, starts `postgres`, `redis`, `migrate`, `web` and `scheduler`,
   creates the platform superuser and the first college admin (passwords are in the
   env file), writes the Caddy site and reloads Caddy (`systemctl reload caddy`),
   then checks `https://examdesk.codexonic.cloud/healthz/live/`.
3. Sign in as the college admin, set the college's allowed networks, the AxonDesk
   tenant id(s) of the lab PCs, and the violation policy; add faculty, classes and
   students.
4. Day-to-day: `deploy/status.sh`, `deploy/update.sh` (backup, pull, rebuild,
   health-check, prints a rollback command if unhealthy; avoid running it during an
   exam), `deploy/backup.sh` (`sudo deploy/backup.sh --install-cron` for nightly),
   `deploy/restore.sh <dir>`.

### Environment variables (`deploy/.env.production`)

| Variable | Purpose |
|---|---|
| `EXAMDESK_DOMAIN`, `EXAMDESK_PORT` (8100), `EXAMDESK_BIND_ADDRESS` (127.0.0.1) | Where Caddy reaches the app |
| `DJANGO_SECRET_KEY`, `DJANGO_ALLOWED_HOSTS`, `DJANGO_CSRF_TRUSTED_ORIGINS` | Django |
| `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `REDIS_PASSWORD` | Own database and Redis |
| `AXONDESK_ISSUER` (`https://axondesk.codexonic.cloud`), `AXONDESK_JWKS_URL` | Attestation verification |
| `EXAMDESK_SUPERUSER(_PASSWORD)`, `EXAMDESK_ADMIN_USER`, `EXAMDESK_ADMIN_PASSWORD` | First-run accounts |
| `SCHEDULER_INTERVAL_SECONDS` (15) | Server-side auto-submit sweep |
| `UPLOADDESK_DOMAIN` | UploadDesk host (becomes `UPLOADDESK_HOSTS`); set by `deploy/add-uploaddesk.sh` |
| `AXONDESK_INTEGRITY_TOKEN`, `AXONDESK_INTEGRITY_URL` | Barred-from-submissions lookup in AxonDesk (same token on both sides) |
| `UPLOADDESK_INTEGRITY_FAIL_MODE` (`closed`) | `open` lets uploads through while AxonDesk cannot be reached |
| `UPLOADDESK_WORKER_CPUS` (2), `UPLOADDESK_WORKER_MEMORY` (1536m), `UPLOADDESK_EMBED_THREADS` (2) | Copy-check worker limits |

The compose file also sets `DJANGO_DEBUG=false` and `EXAMDESK_TRUST_PROXY=true`.
Containers run read-only, as a non-root user, with all capabilities dropped.

## What web anti-cheat can and cannot do

Be clear with colleges about this.

**What the browser checks really are.** A web page runs on a computer the student
controls. Everything in `static/js/exam.js` (full screen, focus and tab tracking,
blocked shortcuts, devtools and multi-monitor heuristics, the watermark, canvas
rendering) is a deterrent and a tripwire. It catches the ordinary attempts (alt-tab
to a browser, copying a question, opening a second window) and it records them
reliably, because the server, not the page, decides what happens. It cannot stop a
determined student who controls the machine: a phone camera pointed at the screen,
a second device, a modified browser that never reports events, a virtual machine or
remote-desktop session, or someone standing next to them. Detection of devtools and
extra monitors is heuristic and browser-dependent (the Screen API is Chromium-only).

**What the server guarantees regardless of the browser.** The paper is never sent
whole and the answers never leave the server before results are published; each
student's questions and option order differ; the timer, the one-attempt rule, the
lock and the final submit are enforced server-side; a silent browser that stops
attesting still trips the device check; every sign-in, violation and invigilator
action is recorded with time and IP.

**What makes it strong: AxonDesk on the lab PCs.** With the college's AxonDesk
tenant configured, a student can only sign in from a PC whose AxonDesk agent
signs a fresh attestation, and that PC is re-checked every minute. Combined with
whatever lockdown the college applies to its AxonDesk-managed lab PCs and the
allowed-network list, the exam can only be written on a managed college PC on the
college network. Physical invigilation is still required: no
software sees the phone under the desk.

## Layout

```
accounts/   College (tenant), staff users, audit log, settings, security headers
academics/  classes, students, topics, questions; CSV/XLSX/Google Sheets import
exams/      exams, attempts, randomisation, policy, attestation, monitor, student API
uploaddesk/ document submissions: upload validation, extraction, copy detection, worker
templates/  server-rendered pages        static/  CSS, vanilla JS, brand mark
deploy/     install/update/backup/restore/status scripts for the shared VPS
```
