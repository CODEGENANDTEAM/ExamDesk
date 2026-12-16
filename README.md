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
| College admin | Faculty accounts, classes/batches, students (CSV / Excel / Google Sheets import with preview), college settings: allowed networks, trusted AxonDesk tenants, violation policy. Everything faculty can do. |
| Faculty | Question bank (MCQ, 4–6 options, one correct, 1 mark, topics, CSV/XLSX import), exams, projector code, live monitor, results. |
| Student | No password. Signs in with roll number + exam code (+ student ID when the college imported one). |

Every query is scoped to the signed-in user's college; another college's objects
answer 404.

## How an exam runs

1. Faculty create an exam (classes, topics, questions per student such as 10, 15,
   25, 35 or any N up to the pool, duration, opening window) and **publish** it.
   Publishing creates a 6-character code without look-alike characters; show it
   with **Projector code**.
2. Students open `https://examdesk.codexonic.cloud/exam/`, type the code and their
   roll number. Sign-in marks attendance (time, IP, AxonDesk PC name). One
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
through `--event-*` CSS variables, always with an icon and a text label.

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

### Colours

The palette is exactly four colours, set once at the top of `static/css/app.css`:
Linen `#FBF5EE` (page), Sandstone `#EADCCB` (lines, panels, selected answer),
Sienna `#8A2E0B` (primary action, links, focus, every lock / violation / danger state)
and Espresso `#1C1410` (text; muted text is Espresso at 65 %), plus white for text on
Sienna and card interiors. Everything else (`--primary`, `--danger`, `--success`,
`--event-*` …) is a semantic variable built from them. In the dark theme Sienna is never
used for text: danger shows as a Linen label on a Sienna fill, bar or border. Every text
pair is at least 4.5:1.

### Fonts

The Ledger look uses Instrument Serif (headings) and Inter Tight (body). Nothing
is fetched from a CDN (exam pages must load on a lab network without internet), so
the CSS falls back to Georgia and the system UI font unless the fonts are installed
on the lab PCs. To self-host them, put the `.woff2` files (both are under the SIL
Open Font License) in `static/fonts/` and add `@font-face` rules at the top of
`static/css/app.css`.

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
templates/  server-rendered pages        static/  CSS, vanilla JS, brand mark
deploy/     install/update/backup/restore/status scripts for the shared VPS
```
