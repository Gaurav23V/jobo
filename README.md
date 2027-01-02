# jobo

jobo is a personal job-application pipeline. It reads the job-alert emails in
your Gmail, opens each job page, asks an LLM whether the job fits your profile,
writes a cover letter for the good fits, and then has a browser agent fill in
and submit the application with your resume. It is meant to run on its
own twice a day on your own Linux machine; it also runs on macOS, where you
start each run by hand for now (see "macOS").

It is built for one person applying for their own jobs. It is not a hosted
service, a bulk-application tool or a way to apply on someone else's behalf.

> **jobo sends real job applications under your name.** Read
> [RESPONSIBLE_USE.md](RESPONSIBLE_USE.md) before you run the apply stage.

## How it works

```
Gmail job alerts
      │  module1  collect  (Gmail API; marks the alerts it takes as read)
      ▼
data/jobs.db  (SQLite, one row per job link)
      │  module2  read     (page JSON-LD and Playwright text, in code; no model)
      ▼
structured job fields (title, company, location, description, ...)
      │  module3  sort     (OpenCode)
      ▼
should_apply + cover letter PDF
      │  module4  apply    (OpenCode agent with jobo's browser tools, in jobo's own Chromium)
      ▼
application submitted / skipped / failed, recorded per job
```

A second source, jobfound.org (`sources/jobfound.py`, `jobo collect-jobfound`),
stores jobs that are already enriched from the site's own data, so they skip
module 2. Every source goes through one insert path with cross-source dedup,
and rule filters (`policy/job_filters.py`, `jobo prefilter`) drop unwanted jobs
before triage. See [docs/sources.md](docs/sources.md).

Every stage reads its input from `data/jobs.db` and writes its result back, and
every stage skips work that is already done, so a run can be stopped and started
again without doing anything twice.

### The stages

**1. Collect (`module1/`, `jobo collector`).** Signs in to Gmail with an OAuth
client from your own Google Cloud project, asks only for recent LinkedIn
job-alert mail (from `jobalerts-noreply@linkedin.com`; `--hours`, 7 days by
default) and stores each job link as a row in `data/jobs.db`. Links already in
the database are skipped. The OAuth scope is `gmail.modify`: this stage marks
those alerts read (`--dry-run` marks nothing) and leaves all other mail alone.

**2. Read (`module2/`, `jobo enrich`).** Opens each new LinkedIn job page with
Playwright (other links get one plain HTTP request, no browser) and saves what
plain code reads there: title, company, location, the full description, and
LinkedIn's "Employment type" entry when the page has one. A page that embeds a
schema.org JobPosting (JSON-LD) is read from that, field by field, with the
visible page filling the gaps. No model is involved: triage reads the whole
description itself. Each row is tried once; `--force` retries.

**3. Sort (`module3/`, `jobo triage`).** For every enriched job:

- before any model call, a **closed-posting check** reads the posting (LinkedIn
  wording, the employer page/HTTP 404 or 410, a filled page, JSON-LD
  `validThrough`, a job missing from the employer's public job API). A closed
  posting is recorded as `posting_closed` with the evidence and never gets a
  model call, a cover letter or an application; an unreadable page or a
  temporary error is never treated as closed.
- for sources that rewrite a posting (jobfound), the **employer's own page or
  public job JSON** (Ashby, Greenhouse, Lever, Workday) is read and kept apart
  from the board summary; the fit call sees both and the employer's text wins.
- a **fit call** scores the job 0-5 against your profile (`personal/profile.md`).
  A score of 3 or more (`JOBO_MIN_FIT_SCORE`, `--min-score`) sets
  `should_apply`. Hard exclusions in code (`module3/exclusions.py`, e.g.
  internships) stay out whatever the score. A posting that requires living in,
  being based in or work authorisation in another country or region is a hard
  exclusion (fits score 0-1 with the quoted wording); a US company, USD pay,
  overlap hours or a bare board label like "USA" are not restrictions, and a
  posting that does not say is treated as allowed.
- for jobs worth applying to, a **cover letter call** writes a cover letter
  from your profile and resume. Before the PDF is written, code checks the
  greeting, exact company and role title, a plain "based in <your country> and
  works remotely" statement, banned flattery/automation phrases, pay/currency
  and company-nationality preferences, placeholders and unsupported duration
  claims; a second **fact-check call** compares every claim with the supplied
  sources. Problems go back to the model for up to two retries; a letter that
  still fails is not written. The PDF gets your name and contact line from
  `personal/candidate.json` and no page number.

Your resume is never rewritten. Every application (Easy Apply, employer forms,
email, Google Forms) uploads the same final file, `personal/resume.pdf` (or the
one `JOBO_DEFAULT_RESUME_PDF` names), as it is at the moment of applying.
`triage` and `apply` stop before doing anything if that file is missing.

Every model call runs through [OpenCode](https://opencode.ai) (`opencode run --standalone`):
OpenKodo's `deepseek-v4.1-flash-1214` (`JOBO_SCORING_MODEL`, `JOBO_LETTER_MODEL`; thinking
`high` for scoring, `max` for cover letters and their fact-check) with
`opencode-go/deepseek-v4.1-flash` as the backup. The OpenKodo key lives in `~/.hermes/.env`
as `OPENKODO_API_KEY`; jobo stores it in OpenCode's own sign-in store before a run and never
prints or passes it on a command line. Before the cover letter call, the
posting is checked again (a saved expired `validThrough`, then the listing's
own page); a listing that has closed is marked closed and gets no cover letter.
Closed jobs show in `jobo status` and the run report as closed. Applying checks
the live page/form too: a location or work-authorisation restriction stops the
agent with `not_eligible` (dropped for good, no retry, no claim of an
authorisation or location the candidate facts do not support).

**4. Apply (`module4/`, `jobo apply`).** An [OpenCode](https://opencode.ai) agent
opens each `should_apply` job and fills in the real application form. OpenCode is
the only apply runner; the earlier Hermes runner was removed after commit
`df19a5c` and can be recovered from git history (`git show df19a5c`).

- One `opencode run --standalone` process per job, in its own process group and an
  empty directory, with a per-job config: the only tools the model gets are
  jobo's own (`module4/tool_server.py`, a small stdio MCP server attached to the
  worker's browser by its CDP port). Everything else is denied and your own
  OpenCode setup is not read. Page views, real clicks, typing and screenshots
  come from `module4/cdp_browser.py`; numbered fields, uploads, label clicks and
  the slider use jobo's own helpers, and the guards in `module4/guards/` run
  inside the server before each action (resume before submit, no made-up postal
  codes or street numbers, no LinkedIn/Google sign-in, no Workday Save while a
  required field is empty, bot walls refuse further input). The page view is
  cut to form controls, headings and status text, and the server keeps the agent
  on the right tab.
- The result comes from a required `finish` tool, never from the model's prose.
  The step budget is counted from OpenCode's `step_finish` events, with a time
  limit; either one kills the process group, and the tool server is stopped by
  its pid and a stop file (it is not in that group).
- Models: `JOBO_APPLY_MODEL` (default `openkodo/deepseek-v4.1-flash-1214`, thinking
  `high`) and `JOBO_APPLY_FALLBACK_MODEL` (default `opencode-go/deepseek-v4.1-flash`). jobo
  has no usage limits of its own: see "When a model runs out of usage" below.
  Each job records which model ran it (`jobs.module4_model`, the audit record
  and the outcome detail).
- **Install and sign in first**: the `opencode` binary on `PATH` (or
  `JOBO_OPENCODE_BIN`), the OpenKodo key in `~/.hermes/.env` (`OPENKODO_API_KEY`), and
  `opencode auth login` for the OpenCode login that serves the backup model. Before the
  apply stage starts, jobo checks (no model call) that the binary exists, that the key is
  stored in OpenCode's sign-in store, that `opencode auth list` shows a sign-in for the
  model's provider and that `opencode models` offers the model. When the primary cannot be
  used but the fallback can, the stage starts on the fallback with a warning; when neither
  can, it does not start and no job is charged. `jobo doctor` runs the same checks, and
  `./setup.sh` reports them. `JOBO_APPLY_RUNNER` is gone: unset or `opencode` is accepted,
  anything else (including `hermes`) is an error.
- The model never sees a job-site password. The ordinary typing tools refuse
  every password input (checked on the live page), and the `fill_password` tool
  takes only the field and its purpose (`sign_in`, `create_account`, `reset`);
  jobo's own code gets the password from Bitwarden, types it, and answers
  `filled` or `refused: <reason>`. See "Job-site passwords (Bitwarden)" below.
  If Bitwarden is locked the job goes on the needs-you list. Emailed codes
  (`get_email_code`) and password-reset links (`open_reset_link`) are on:
  jobo's own code reads recent mail from your Gmail with a sender filter and a
  fresh time window; the model only receives the code, or the page the reset
  link opens (never the link). `JOBO_MAIL_TOOLS=0` turns both tools off.
- Per-job logs (the event stream and the tool server's call log) go to `data/logs/opencode/` (`JOBO_OPENCODE_EVENT_DIR`).
  `JOBO_OPENCODE_STATE_DIR` moves `model_blocked_until` and `model_events.jsonl`; `JOBO_TOOL_MAX_CALLS`
  caps the tool calls of one job.
- Offline tests: `uv run python scripts/test_opencode_tool_server.py`,
  `scripts/test_opencode_driver.py`, `scripts/test_apply_preflight.py` and
  `scripts/test_guards_shared.py`. Live checks on local pages (real models, fake
  candidate, never a real site): `uv run python scripts/test_opencode_apply_e2e.py
  --model opencode-go/deepseek-v4.1-flash [--concurrent 6]`, and
  `scripts/test_opencode_fallback_e2e.py` (a fake provider that runs out of usage
  mid-job; checks no form is ever submitted twice).
- There is **one browser**: a Chromium on jobo's profile (default
  `$HOME/jobo-linkedin-profile`, `JOBO_BROWSER_PROFILE`), signed in to LinkedIn once
  during setup. Every worker uses it, so a site signed in to once stays signed in for
  all of them and for the next run. jobo checks that a browser really runs on that
  profile before it uses it, and starts its own on a free port when another program
  holds the usual one (`module4/shared_browser.py`).
- With `--form-workers N` (the pipeline uses 3, up to 5), one worker does everything on
  linkedin.com, one page at a time: it applies to Easy Apply jobs and routes the
  rest. The form workers apply on employers' own sites (`module4/parallel.py`). Each
  worker sees only the tabs it opened; it cannot read or close another worker's, or
  those of another program using the same browser.
- Code, not the model, does the fiddly parts: uploading your resume (under a
  file name unique to the job, so it can't be confused with an old saved one),
  choosing dropdown values (`module4/answer_book.py`), reading the one-time
  codes that application sites email you (`module4/otp_lookup.py`, which reads
  only recent codes from your Gmail), and typing job-site passwords out of
  Bitwarden (`module4/bitwarden.py`).
- Captchas and bot checks are **not** bypassed. A job behind one is skipped and
  recorded (`module4/blockers.py`). Each job gets at most 3 attempts
  (`JOBO_APPLY_MAX_ATTEMPTS`), each with a limited number of model steps
  (`JOBO_APPLY_MAX_TURNS`).
- After each real submission jobo waits 30 s plus 0-15 s of jitter before the
  next one to the same site (`JOBO_APPLY_DELAY_SEC`, `JOBO_APPLY_JITTER_SEC`).
  Sites that keep failing hard are skipped for the rest of the run
  (`module4/circuit_breaker.py`); ATS sites can be paused by hand
  (`policy/paused_sites.py`, `JOBO_PAUSED_SITES`).

`jobo funnel` reports, for a time window, the share of `should_apply` jobs whose
listing was still open that were actually submitted, and where the others ended
up. It ends with the after-apply line described next.

### What happens after you apply (`jobo replies`)

Without this stage you never learn what became of an application. `jobo replies`
(`module5/`) reads employer mail from Gmail, matches each reply to the job you
applied to, sorts it into **received** (confirmation), **rejected**,
**interview**, **assessment**, **offer** or **other** (verification codes, job-alert
digests, newsletters), and keeps the history in the `job_replies` table plus a
latest outcome on each job (`reply_outcome`, `reply_outcome_at`, `reply_count`).
An application sent more than 4 weeks ago (`--no-reply-weeks`,
`JOBO_REPLY_NO_REPLY_WEEKS`) with no reply, or only a confirmation, is marked
`no_reply`; a real reply later overrides that. Every run recomputes the outcomes
from the stored history, so a rerun gives the same answer and a mail is only
ever fetched once.

```console
$ uv run jobo replies                    # Gmail, last 120 days
replies: applied 40 -> heard back 12 -> interviews 3 -> offers 0 (confirmed 25, rejected 8, assessments 2, no reply 4+ wks 15, needs a look 2)
```

- **Read-only on your mailbox.** jobo's Gmail login (`credentials/token.json`)
  has the `gmail.modify` scope, because the collector and the code-reading step
  share it, so read-only is enforced by jobo's own call wrapper, not by Google:
  the only Gmail methods this stage can reach are `messages.list` and
  `messages.get` (anything else, such as modify, trash, delete, send, labels or
  drafts, raises before a request is built) and a test proves it. It searches for
  likely employer mail only (hiring-platform and coding-test senders, LinkedIn
  application mail, application-shaped subjects, and your applied companies'
  names; Spam included, Trash excluded), never the whole inbox. Very common or
  short company names and big consumer brands (for example "Apple" or "Data") are kept
  out of bare `from:` search terms, so their mail is found only through the hiring-site
  senders and application-phrase subjects.
  `jobo replies --print-queries` prints the exact searches a run would send
  (same code path), reads no mail and writes nothing, not even a migration (with no applied jobs it
  prints `no applied jobs - nothing to search`, and a run sends nothing).
- **Rules first.** A rejection, interview, assessment or offer that matches no job,
  or that matched with low confidence (class or match), is flagged "needs a look" and
  listed (newest 15) at the end of the run; confirmations and `other` mail are never
  flagged. Only confident rows (matched, class sure, match not a guess) change a job's
  outcome or count in the funnel line, so one newsletter cannot turn a rejection into
  an interview. Several applications at one company are told apart by job number, title
  words and "one confirmation per application". Unmatched
  reply-looking mail is re-tried against your applied jobs on later runs, and
  `jobo replies --rebuild` re-reads every saved mail by id (all of them, however old,
  whatever `--days` or `--max-messages` say) and re-classifies it (after the rules changed). An application older than `--days` is never marked
  `no_reply`, because its mail was never searched. `--llm` asks the model about
  low-confidence mails that matched a job (off by default and in the daily pipeline; at most
  `JOBO_REPLY_LLM_MAX`, default 20, per run; mail text is sent to the model).
- **Daily pipeline.** The `replies` stage runs right after `collect-jobfound`;
  `JOBO_REPLIES_ENABLED=0` turns it off. A failure is recorded but does not stop
  the run. The same line is appended to `jobo funnel` and `jobo run-report`.
- **Without Gmail.** `jobo replies --dump FILE.json` reads a local dump instead:
  a JSON list of `{"id", "threadId", "internalDate" (epoch ms), "labelIds",
  "headers": {"From", "To", "Subject", "Date"}, "text"}` objects (`text` is the
  plain-text body). Only its `after:` date bound is applied; mail labelled SENT or
  sent from an `--own-address` is skipped. Use it with `JOBO_DB_PATH=/tmp/x.db`
  to try the tracker on a copy of your database.
- **Tests:** `uv run python scripts/test_reply_classify.py` and
  `scripts/test_reply_tracking.py` (synthetic mail only, no network).

### Where things live

| Path | What |
| ---- | ---- |
| `main.py` | the `jobo` CLI (Click) |
| `db/` | SQLAlchemy model of the `jobs` table and in-place SQLite migrations |
| `module1/` … `module4/` | the four stages above |
| `module5/` | after-apply reply tracking (`jobo replies`): Gmail read-only source, classifier, matcher, funnel |
| `sources/` | the source seam: `JobCandidate`, URL normalization, the shared insert path with dedup, the jobfound.org collector (`docs/sources.md`) |
| `policy/` | your personal config loader (`personal.py`), employer blocklist, paused sites |
| `jobo_setup/` | `./setup.sh` wizard and `jobo doctor` |
| `scripts/` | pipeline, backup and the regression tests |
| `personal.example/` | a complete config for a fictional person (Alex Example) |
| `personal/` | **your** config (gitignored, written by `./setup.sh`) |
| `data/` | `jobs.db`, logs and per-job cover letters (gitignored) |
| `credentials/` | Gmail OAuth client and token (gitignored) |
| `docs/` | design notes for modules 1-3 |

## Requirements

- **Linux** with a desktop session (the apply browser runs headed and needs
  `DISPLAY`), or **macOS** (see "macOS" below). jobo was built on Linux; on
  macOS the tests pass, but no real run has been made there yet.
- **Python 3.11+** and [uv](https://docs.astral.sh/uv/).
- **Chrome or Chromium** (`sudo apt install chromium`, or `uv run playwright
  install chromium`; macOS: `brew install --cask google-chrome`). Brave is never
  picked. `JOBO_CHROME_BIN` names another browser binary.
- **OpenCode** (`opencode`, https://opencode.ai), signed in with `opencode auth login`
  (the OpenCode login serves the backup model), for every model step (triage scoring,
  cover letters and applying).
- **An OpenKodo API key** (`OPENKODO_API_KEY=...` in `~/.hermes/.env`, or the file
  `JOBO_OPENKODO_ENV_FILE` names). jobo copies it into OpenCode's own sign-in store before
  a run; it is never printed or put on a command line.
- The **Bitwarden CLI** (`bw`) and a Bitwarden account, for the passwords of
  job-site accounts (see "Job-site passwords (Bitwarden)"). Jobs that never meet a
  password field run without it.
- **pandoc** and **LaTeX** (`pdflatex`) for cover letter PDFs. `latexmk` is only
  used by `./setup.sh` to build `resume.pdf` from a LaTeX resume.
- A **Google Cloud project of your own** with the Gmail API enabled and a
  Desktop-app OAuth client. Nothing is shared; `./setup.sh` lists the steps.
- A **LinkedIn account**. Job alerts come from LinkedIn and Easy Apply needs it.
- Optional: the GitHub CLI (`gh`) for the private data backup.

## macOS

```bash
brew install uv pandoc bitwarden-cli
brew install --cask google-chrome       # skip if Chrome is already installed
```

**LaTeX on macOS.** The Homebrew casks (`mactex`, `basictex`) need an
administrator password, and `brew install texlive` is several gigabytes.
[TinyTeX](https://yihui.org/tinytex/) is about 300 MB and installs into
`~/Library/TinyTeX` without one:

```bash
curl -fsSL https://yihui.org/tinytex/install-bin-unix.sh | sh -s - "" --no-path
T=~/Library/TinyTeX/bin/universal-darwin
$T/tlmgr install preprint titlesec marvosym enumitem fancyhdr cm-super
mkdir -p ~/.local/bin && ln -s $T/latexmk $T/pdflatex ~/.local/bin/   # a folder on your PATH
```

If your own resume needs more (`File 'x.sty' not found`), run
`$T/tlmgr install x`.

What is different on macOS:

- **Runs are manual**: `bash scripts/daily_pipeline.sh`. `./setup.sh` does not
  offer cron, `jobo doctor` and `jobo status` do not expect a schedule, and jobo
  installs no launchd job.
- While a run script is going, `caffeinate` keeps the Mac and its display awake;
  it lets go when the script ends, however it ends. Closing the lid still
  sleeps a MacBook.
- jobo's browser is a **visible** Chrome (one browser, with a window for each
  worker during apply), on jobo's own profile. Your own browser and its profile
  are not used. It is started with `--use-mock-keychain`, the
  macOS counterpart of `--password-store=basic`: the profile's cookies are not
  protected by the login Keychain, and no Keychain prompt ever appears.
- **jobo's browser does not keep the focus.** The enrich browser is kept
  hidden; the apply browsers stay visible. When one of them starts or opens a
  tab or window and takes focus, jobo hands it straight back to the app you were
  in, so a key pressed in that fraction of a second can still miss your app.
  Clicking a jobo window (or its Dock icon) brings it forward as usual.
  `JOBO_QUIET_BROWSER=0` turns this off. The LinkedIn sign-in window of
  `./setup.sh` comes to the front.
- **If you pin jobo's browser to another desktop** (Dock icon, Options, Assign
  To), starting it still flips the screen there once: macOS does that for every
  launch of a pinned app. jobo switches straight back. The apply browser stays
  running between runs, so it is launched rarely; enrich launches once per run. While a browser is starting (a few
  seconds) jobo may also send you back from an app you opened with the keyboard;
  switch again, or click it.

## Setup

```bash
git clone <repo> jobo
cd jobo
./setup.sh
```

`./setup.sh` installs the Python dependencies (`uv sync`) and then walks you
through each step. It is safe to re-run: current values are shown as defaults
and it asks before replacing a file.

1. **`.env`**: copies `.env.example` to `.env` if there is none (optional: every
   setting has a default).
2. **Software**: checks uv, Chromium, OpenCode (binary, OpenKodo key and sign-in;
   `opencode auth login`) and LaTeX.
3. **About you**: name, contact details, links, school, city, education,
   current job and work history, pay, notice period, work authorization, job
   preferences, skills and projects. Written to `personal/`.
4. **Resume**: the path to your LaTeX resume (or start from the bundled
   template). Compiled to `personal/resume.pdf`, the file every application
   uploads; you can also just put your own final PDF there.
5. **Job-site passwords**: asks for nothing and stores nothing. It prints how
   Bitwarden is used (see "Job-site passwords (Bitwarden)") and writes an empty
   `personal/secrets.json` if there is none. If an old `secrets.json` still holds
   passwords it tells you to run `jobo passwords import`.
6. **Gmail**: how to create your own OAuth client, then the path to its JSON
   and a browser sign-in (`auth_manual.py`).
7. **jobo's browser**: creates the browser profile and opens it so you can sign
   in to LinkedIn.
8. **Cron** (Linux): optionally adds two crontab lines for the twice-daily run.
   On macOS nothing is scheduled; the step only says how to start a run.
9. **Data backup**: optionally sets up a private GitHub repo for `data/jobs.db`.

It ends by running `jobo doctor`.

```console
$ ./setup.sh --help
usage: setup.sh [-h] [--non-interactive] [--answers ANSWERS] [--skip-installs]

Set up jobo on this machine.

options:
  -h, --help         show this help message and exit
  --non-interactive  no prompts; needs --answers
  --answers ANSWERS  JSON answers file (see setup.answers.example.json)
  --skip-installs    only check system software, install nothing
```

**Non-interactive mode** takes all answers from a JSON file. Copy
`setup.answers.example.json` (the fictional Alex Example), edit it, and run:

```console
$ ./setup.sh --non-interactive --answers setup.answers.example.json --skip-installs
...
== Gmail ==
  [TODO] gmail client: no client JSON given
  [SKIPPED] gmail sign-in: needs a real login: uv run python auth_manual.py

== jobo's browser (LinkedIn sign-in) ==
  [WROTE] browser profile: <profile dir>
  [SKIPPED] linkedin sign-in: needs a real login: re-run ./setup.sh interactively
...
== jobo doctor --offline ==
...
```

Steps that need a real login (Gmail, LinkedIn, `gh repo create`) are always
skipped in this mode; run `./setup.sh` interactively once for those. Cron is
only installed when `install_cron` is `true`, and existing files are kept unless
`overwrite` is `true`. The answers file has no password: an old `account_password`
key in it is ignored with a note.

### Checking the machine: `jobo doctor`

`jobo doctor` prints one line per requirement with a fix for anything missing.
`--offline` skips the checks that need a real login, and `--json` prints the
same checks as JSON. It exits 0 when nothing is `MISSING`.

```console
$ env -u PYTHONPATH uv run jobo doctor --offline
OK                 python deps           12 modules importable
OK                 personal config       <repo>/personal: candidate.json, candidate_facts.md, profile.md, resume.tex, resume.pdf, secrets.json
WARN               candidate.json        still the fictional example person (alex.example@example.com)
                                         fix: re-run ./setup.sh with your own details
...
SKIP (needs login) gmail token           credentials/token.json not found
                                         fix: uv run python auth_manual.py
OK                 latex                 /usr/bin/pdflatex
WARN               cron                  no twice-daily run installed (optional)
                                         fix: re-run ./setup.sh and answer yes to cron
...
15 OK, 0 MISSING, 4 WARN, 3 SKIP
offline mode: items that need a real login were skipped, not checked
READY
```

Don't run `jobo triage` or `jobo apply` until `jobo doctor` (without
`--offline`) shows your own details and no `MISSING` items.

`env -u PYTHONPATH` only matters if your shell sets `PYTHONPATH` (some agent
terminals do), which would shadow the project's `.venv`. Elsewhere,
`uv run jobo ...` is enough.

## Usage

```console
$ env -u PYTHONPATH uv run jobo --help
Usage: jobo [OPTIONS] COMMAND [ARGS]...

  Job Application Automation System

Options:
  --help  Show this message and exit.

Commands:
  all          Run collector then enrich, each with its default options.
  apply        Module 4: submit applications for should_apply jobs...
  collector    Collect LinkedIn job-alert emails from Gmail and...
  doctor       Check this machine is ready to run jobo: one line per...
  enrich       Enrich job rows by reading their job pages...
  funnel       The apply-rate funnel: of should_apply=1 jobs still open,...
  status       A short plain-language summary of the latest pipeline run.
  triage       Module 3: triage enriched jobs (OpenCode: fit score +...)
```

`uv run jobo <command> --help` lists each command's options. The ones you will
use most:

| Command | What it does |
| ------- | ------------ |
| `jobo collector [--hours N] [--dry-run]` | read LinkedIn job alerts from the last N hours (default 168) into `data/jobs.db` and mark them read; `--dry-run` only lists them |
| `jobo collect-jobfound [--dry-run] [--quiet]` | read new jobs from jobfound.org, filter and dedup them, and store them already enriched (see `docs/sources.md`) |
| `jobo enrich [--job-id ID] [--force] [--dry-run]` | read the pages of jobs not read yet |
| `jobo prefilter [--dry-run] [--quiet]` | drop enriched, unscored jobs that fail the rule filters (`policy/job_filters.py`) before triage; no model call |
| `jobo triage [--job-id ID] [--min-score N] [--queued] [--force] [--dry-run]` | score fit and write cover letters; `--queued` redoes only the jobs waiting to be applied to (after you change your resume or profile) |
| `jobo apply [--limit N] [--job-id ID] [--form-workers N]` | **submit real applications** |
| `jobo apply --plan [--job-id ID] [--limit N]` | print how each queued job would be routed (ATS kind, blocklist, paused site, LinkedIn preflight, which worker); opens nothing, writes nothing |
| `jobo needs [--json]` | list the jobs jobo cannot finish without you: a question it has no true answer to, a captcha, a sign-in, an application that may already have gone out. Each has a plain reason and what to do. They are never retried or charged an attempt until you clear them. jobo never notifies you; look when you want |
| `jobo needs answer JOB "TEXT" [--label L]` | answer a listed job: a question's answer is saved to your private `candidate_facts.md` (every later form reuses it) and the job is queued once more; for a possibly-sent job answer `yes` (marked applied) or `no`; for a sign-in `TEXT` is a note ("signed in to Google") |
| `jobo needs skip JOB` / `jobo needs applied JOB [--on YYYY-MM-DD]` | drop a listed job for good / you applied yourself: marked applied, never sent twice, and replies to it are tracked |
| `jobo needs check [--limit N]` | drop listed jobs whose LinkedIn posting has closed (one paced HTTP request each; no browser, no model; also a non-fatal stage in `daily_pipeline.sh`) |
| `jobo funnel [--since DATE] [--until DATE] [--run-log FILE]` | share of `should_apply` jobs actually submitted, plus the replies line |
| `jobo replies [--days N] [--no-reply-weeks N] [--llm] [--max-messages N] [--dump FILE] [--own-address A] [--rebuild] [--print-queries] [--quiet]` | read employer replies (Gmail, read-only), match them to applied jobs, record outcomes; `--max-messages` caps new mail read per run, `--own-address` (with `--dump`) skips your own mail, `--rebuild` re-reads every saved mail and re-classifies it |
| `jobo status [--run ID] [--last N] [--json]` | one short summary of the latest pipeline run (or `--run <stamp>`; `--last N` gives one line per run): what was collected, filtered, scored and applied, new employer replies, the jobs that need you (with links) and any problems, including a missed scheduled run. Read-only and local: nothing is sent anywhere |
| `jobo passwords import [--yes]` | move the old passwords from `personal/secrets.json` into Bitwarden. Without `--yes` it is a dry run that prints only host names and what it would do, never a password |
| `jobo doctor [--offline] [--json]` | check the machine |

**`jobo apply --dry-run` is not a dry run.** It still runs the real apply agent
on real forms; it only skips writing the result to the database. Use
`jobo doctor` to test the apply setup (OpenCode binary and sign-in) without applying, and
`--plan` to see where each job would go.

### Jobs that need you (`jobo needs`)

Some jobs jobo cannot finish without you: a required question it has no true answer to
(street address, postal code, date of birth, an ID number, an essay about something your facts
do not cover), a captcha or bot wall, a sign-in it cannot do, or an application that may already
have gone out. `jobo needs` lists them, each with a plain reason, the agent's own words
(`detail:`), what is needed, a link and the commands that clear it. `jobo status` shows the same
list (it is `module4/needs_you.py`, one definition); cool-downs and email drafts only wait, so
it counts them in a run's "parked (set aside)" numbers and never lists them as needs.

A listed job is never queued, never retried and never charged an attempt until you clear it.
jobo sends no message about it; look when you want. `jobo apply --job-id N` or `--force` still
run the agent on a listed job, on purpose.

- `jobo needs answer JOB "TEXT" [--label L]` saves a question's answer to your private
  `candidate_facts.md` (under "Answers you gave jobo"), so the agent and the code guards reuse it
  on every later form, and queues the job once more. If the same question comes up again the job
  is listed again, uncharged. A postal or street value typed on a form is only accepted when it
  is a whole answer, or a whole comma-separated part of an answer, you gave (at least 4
  characters).
- `jobo needs skip JOB` drops it for good (`jobo triage --force` leaves it alone).
- `jobo needs applied JOB [--on DATE]` records that you applied yourself.
- `jobo needs check [--limit N]` closes listed jobs whose **LinkedIn** posting has gone (one
  paced request each, no browser, no model). Postings on other sites cannot be checked; those
  leave the list through `skip` or `applied`.

### The daily pipeline

`scripts/daily_pipeline.sh` runs the stages in order:
`collector --hours 168`, `collect-jobfound` (`JOBO_JOBFOUND_ENABLED=0` turns it
off; a failure there does not stop the run), `replies` (`JOBO_REPLIES_ENABLED=0`
turns it off), `needs check --limit 25` (`JOBO_NEEDS_CHECK_ENABLED=0` turns it off; it closes
listed jobs whose LinkedIn posting is gone, sends nothing, and a failure never fails the run),
`enrich`, `prefilter`, `triage`, `apply
--form-workers 3` (`JOBO_APPLY_FORM_WORKERS`). It writes a log per run to
`data/logs/run_<YYYYMMDD_HHMM>.log` and one JSON verdict line per run to
`data/logs/pipeline_verdicts.jsonl` (`OK`, `FAILED`, `STOPPED_MODELS_OUT`,
`FAILED_GMAIL_AUTH`, `SKIPPED_OVERLAP`). A lock
(`/tmp/jobo_pipeline.lock`, via `flock`) makes sure only one run happens at a
time; a run that finds the lock taken skips its slot.

The setup wizard's cron step adds these two lines (10:00 and 22:00, machine
local time):

```
0 10 * * * <repo>/scripts/daily_pipeline.sh >> <repo>/data/logs/cron.log 2>&1
0 22 * * * <repo>/scripts/daily_pipeline.sh >> <repo>/data/logs/cron.log 2>&1
```

Only the 2 lines are added; the rest of your crontab is kept. The machine must
be on, logged in to the desktop session (for the headed browser) and online at
those times.

### Checking on a run: `jobo status`

jobo sends no automatic run summaries. After a run, ask for one. (The optional post-run
review webhook is separate: it only fires when `JOBO_REVIEW_WEBHOOK_URL` and its secret are
set in `.env`; see `scripts/lib_review_webhook.sh`.)

```console
$ uv run jobo status               # the latest run
$ uv run jobo status --run 20261221_1000   # a run by its log stamp (or the log path)
$ uv run jobo status --last 7      # one compact line per run, newest first
$ uv run jobo status --json
```

It prints the run's start time and result, then what each stage did (jobs
collected per source, enriched, filtered out, good fits, applied / parked (set
aside) / failed / may have been sent), how many jobs each model ran and when
jobo switched models, new employer replies since the previous run,
**Needs you now** (jobs parked for a person, each with its reason and link) and
**Problems**: failed or degraded stages, both models out of usage, expired Gmail
sign-in, skipped runs, a run whose log has not moved for 240 minutes (`JOBO_STATUS_STUCK_MINUTES`),
and **missed scheduled runs**: a slot in the last 48 hours with no run started
near it. When a run was skipped because the previous one was still going, it also
names that unfinished run and says if it is stuck. Empty sections are left out.

The scheduled times come from `JOBO_RUN_HOURS` (for example `10,22` or
`10:00,22:30`; `off` turns the missed-run check off), else from the `daily_pipeline.sh` lines in `crontab -l` (plain
"minute hour * * weekdays" lines; day-of-week lists and ranges are honoured), else
10:00 and 22:00 when the crontab has no such line (macOS: no schedule, so no
missed runs, since runs are manual there). If `crontab -l` cannot be read
within 5 seconds, or a `daily_pipeline.sh` line is more complicated than that, the
schedule is unknown and the missed-run check is skipped (`--json` says so, as it does
for `JOBO_RUN_HOURS=off` or a value it cannot read).

It reads `data/logs/run_*.log`, `data/logs/pipeline_verdicts.jsonl` and
`data/jobs.db` (opened read-only, never created), and writes and sends nothing,
so it is safe to run any time. `jobo run-report` is the other summary; it is
meant for the post-run review and updates the failure ledger.

### Backing up your data

`data/` is never committed: it holds every job you looked at and every
application jobo sent. `scripts/backup_data.sh` copies `data/jobs.db` into a
separate **private** GitHub repo and pushes it. It refuses to push unless
`gh repo view` reports the repo as private. The pipeline does not call it; run it
yourself, or from cron after a run.

```console
$ bash scripts/backup_data.sh --help
# Back up jobo's job history (data/jobs.db) to a PRIVATE GitHub repo.
...
#   JOBO_DATA_REPO=you/jobo-data   (in .env or the environment; required)
#   JOBO_DATA_CLONE=<dir>          (optional; default data/.backup-repo)
#
# One-time setup (./setup.sh offers to do this):
#   gh repo create you/jobo-data --private
#   echo 'JOBO_DATA_REPO=you/jobo-data' >> .env
#
# Usage: scripts/backup_data.sh [-m "commit message"] [--dry-run]
...
```

## Configuration

### Your details: `personal/`

Everything about you lives in `personal/` at the repo root. It is gitignored and
`./setup.sh` writes it. `JOBO_PERSONAL_DIR` points jobo at another directory.
`personal.example/` has the same files for a fictional person. If there is no
`personal/`, jobo falls back to the example so tests and `jobo doctor` work, and
`jobo doctor` warns about it. See `policy/personal.py`.

| File | What |
| ---- | ---- |
| `candidate.json` | structured facts the apply code uses directly: name, email, phone, location, LinkedIn/GitHub/website URLs, the file name used for uploads, and other spellings of your school and city (forms spell them differently) |
| `candidate_facts.md` | the "Candidate facts" block the apply agent sees: education, current job, work history, pay, notice period, work authorization, relocation. Free text; the single source of truth for answering form questions |
| `profile.md` | your profile for triage: introduction, what you want next, experience, and a `# Projects` section where each `## Heading` is one project |
| `resume.tex` | the LaTeX source of your resume: `./setup.sh` builds `resume.pdf` from it and the cover letter is written from its text |
| `resume.pdf` | your final resume, the file every application uploads (`JOBO_DEFAULT_RESUME_PDF` names another) |
| `secrets.json` | `{}`: holds no job-site password any more (they live only in Bitwarden). An old `account_password` or `site_passwords` key is ignored; `jobo doctor` warns and `jobo passwords import` moves it into Bitwarden. Keep the file mode 600 until the old keys are gone |

Keep these files truthful. The apply agent copies from them into real forms.

### Job-site passwords (Bitwarden)

Job-site passwords live only in Bitwarden. jobo's own code fetches and types
them; the apply agent only names the field and why (`fill_password(ref,
purpose)`) and gets back `filled` or `refused: <reason>`. It never receives the
password, its length, a hint, or which item was used. The real guarantee is
that neither the model nor the driver process (the one that runs the model) ever
receives a password: the apply agent runs in a process that has no Bitwarden
session in its environment, and only the tool-server process talks to Bitwarden.
As a second net, that tool-server process remembers every password it handles
and scrubs it from what it writes: the replies sent to the model, its call log,
the finish result and its state file. The driver process does not know the
passwords, and its own logs are not scrubbed against them (it has none to scrub).
Page views and `list_fields` never show a password field's value. A screenshot
is taken with every password box, every field jobo filled and every field or text
that holds one of this job's passwords drawn transparent (a site's "show
password" button that builds a new element is covered too); if jobo cannot
confirm the hiding, there is no screenshot.

jobo only sees login items in one Bitwarden **folder**, named `jobo` (change it
with `JOBO_BW_FOLDER`). Items outside that folder are invisible: never typed,
never edited. A job-site login you want jobo to reuse must be **moved** into
that folder (Bitwarden web or desktop app: open the item, Edit, Folder, `jobo`,
Save). The standard item and `jobo passwords import` use the same folder; jobo
creates it if it is missing. Only a folder with exactly that name counts: items
in a subfolder such as `jobo/work` are invisible too.

**Opening the whole vault.** `JOBO_BW_SCOPE=vault` lets jobo *sign in* with any login
you have saved, not only those in the folder. It also lets the apply agent sign in to
Google and use "Continue with Google", gives it authenticator codes
(`get_2fa_code`) and, with `JOBO_PASSKEY_CMD`, passkeys, and lets jobo's own code sign
in to LinkedIn again when LinkedIn ended the session
(`module4/linkedin_signin.py`: one try, then none for 6 hours; a security check is
still yours to answer). New and changed items still go to the folder only, and the
model still never sees a password. It does mean a job site's page is open in the
same browser as your Google and LinkedIn accounts, with an agent that can sign in:
leave it off if you do not want that.

**One-time setup**

1. Install the Bitwarden CLI (`bw`, https://bitwarden.com/help/cli/) and run
   `bw login`.
2. Unlock it and give jobo the session key, either way:
   - this one command (the file is created private from the start):
     `mkdir -p -m 700 ~/.config/jobo && (umask 077; bw unlock --raw > ~/.config/jobo/bw_session)`
     (jobo refuses a session file that is group- or world-readable, a symlink,
     or inside the repo), or
   - `export BW_SESSION=...` in the shell that starts jobo (cron needs the file).
3. Create a login item named exactly `jobo job-site password` (change the name
   with `JOBO_BW_STANDARD_ITEM`) **in the `jobo` folder**. Its password is the
   one jobo uses for every new account it creates. There must be exactly one
   such item in the folder. Then move into the same folder every existing
   job-site login you want jobo to reuse.
   Already have passwords in `personal/secrets.json` from an earlier version?
   Run `jobo passwords import` instead: it is a dry run that prints only host
   names and what it would create; `jobo passwords import --yes` writes the
   standard item and one login item per recorded site, all in the `jobo`
   folder (an item that already exists there, even an archived one, is
   skipped). The old keys stay in `secrets.json` but jobo ignores them; delete
   them once the import looks right.
4. Run `jobo doctor`: the `Bitwarden` row says whether `bw` is installed, logged
   in, unlocked and the standard item is in the folder. It is a warning, not a failure.

**What jobo does with it**

- *Sign in*: the item for the site, else the standard password. A site's item
  is a login in the `jobo` folder whose URI has exactly the host of the page the
  password field is on
  (lowercase, `www.` removed). That host comes from Chrome's own record of the
  frame the field is in, never from what the page's JavaScript says about itself,
  and the scripts that set and check the field run in an isolated JavaScript world
  the page cannot tamper with. Subdomains are different sites: one
  `*.myworkdayjobs.com` employer never gets another's password. If two items
  match, the one whose username is your email wins; if that does not decide it,
  the job needs you. Bitwarden hides archived items from a normal list, so jobo does not
  see an archived item and never types its password: unarchive the item (see
  "Limits" below: without Premium jobo cannot even detect one).
- *New account*: jobo first saves a login item for the host and your email
  (the standard password) to Bitwarden, and only then types it. If the save
  fails nothing is typed. The item exists even if the site then rejects the
  form; its notes say so.
- *Password reset*: jobo generates a new password in code, saves it to the
  site's item first (the old password stays in the item's password history,
  or a new item is made), then types it into the new and confirm fields.
  `open_reset_link` reads the site's reset mail from your Gmail and opens the
  link; the model sees only the page. `reset` only works after `open_reset_link`
  succeeded for the same host in the same job: otherwise nothing is generated or
  saved and `fill_password` answers `refused`. Bitwarden itself keeps the last 5
  old passwords in the item's history.
- *Bitwarden locked, logged out, not installed, unreachable, the standard item
  missing from the folder, or two folders both named `jobo`*:
  the job goes on the `jobo needs` list with a plain reason (for example
  "Bitwarden is locked" or "several Bitwarden folders have the jobo name"), is never
  charged an attempt and is never retried by
  itself. Unlock (or fix the folders), then `jobo needs answer <job> done` to queue it once more.
  Jobs that meet no password field are not affected. A guessed or old password
  is never used as a fallback.

**Limits**

- *Typing is by script, not by keys.* jobo sets the password on the field and fires
  `input` and `change` events, but it sends no key events (no keydown or keyup). A
  site whose Sign in or Create account button only enables on real key presses stays
  disabled after `filled`; the job then ends stuck and lands on the `jobo needs`
  list. What you can do: sign in or create the account yourself once (for a new
  account the item in the `jobo` folder already holds the password jobo would
  have used), or drop the job with `jobo needs skip <job>` if the site cannot be
  automated.
- *Archived items need Bitwarden Premium to be listed at all.* On an account
  without Premium the `bw` command silently ignores the archived filter, so an
  archived item (left over from a lapsed Premium) can neither be used nor detected.
  jobo then sees no item for that site and may create a duplicate. Unarchive the
  item in Bitwarden.
- *Folders.* Only the folder named exactly `jobo` (or `JOBO_BW_FOLDER`) is used.
  Items in a subfolder such as `jobo/work` are invisible. If two folders have that
  exact name, jobs that need a password stop with "several Bitwarden folders have
  the jobo name" and nothing is created; rename or delete one.
- *Cross-origin iframes.* A password box inside an iframe from another site (some
  embedded sign-in widgets) is not reachable for `fill_password`; the job ends
  stuck and needs you.
- *Closed shadow roots and frames without an address.* A password box inside a
  **closed** shadow root is refused (jobo can neither check what else the page does
  with it nor hide it in a screenshot), and so is one in a frame that has no web
  address (`about:blank`, `about:srcdoc`, `data:`): jobo cannot tell which site it
  belongs to. Both are refused before Bitwarden is touched, and the job needs you.
- *Refusals that are not attacks.* After typing, jobo refuses (and clears the field)
  when another field holds the password. One copy is allowed: a hidden input of the
  same form, when that form posts to the same site (some employers' sign-in pages do
  this). A few other honest sites are still refused: a hidden copy in another form, a
  confirm box the page pre-fills, a first box the page re-renders before the confirm
  box is filled. The reply then says the password "ended up in another field or the
  field was replaced"; the job needs you.
- *What the screenshot mask does not catch.* It hides password boxes, fields jobo
  filled, and inputs or leaf text that contain **a password jobo typed on a page of
  this same host**. It does not catch a password split across several elements, one
  shown as a placeholder or a `::after` pseudo-element, in SVG text, or drawn on a
  canvas. A password shown as text on a page of a *different* host is not masked
  either: jobo never typed it there, and masking only known strings per host keeps a
  hostile page from learning, by what disappears, which of its strings equal
  another site's password.

The apply process passes `JOBO_BW_BIN`, `JOBO_BW_FOLDER`, `JOBO_BW_STANDARD_ITEM`,
`JOBO_BW_LOCK_FILE` and `JOBO_BW_TIMEOUT_SEC` on to its tool server, so both sides
work in the same folder with the same item name. The unlock session goes to the
tool server only, as a file path (never the key itself); the model's process
never gets it.

| Setting | Default | What |
| ------- | ------- | ---- |
| `JOBO_BW_BIN` | `bw` on `PATH` | the Bitwarden CLI binary |
| `JOBO_BW_SESSION_FILE` | `~/.config/jobo/bw_session` | file holding the unlock session key (mode 600); `BW_SESSION` in the environment wins |
| `JOBO_BW_SCOPE` | `folder` | `vault` lets jobo sign in with any saved login, see "Opening the whole vault" |
| `JOBO_PASSKEY_CMD` | | with `JOBO_BW_SCOPE=vault`: a command that makes the passkey for a site usable in jobo's browser; jobo adds the site and `--account <your email>` |
| `JOBO_BW_FOLDER` | `jobo` | the only Bitwarden folder jobo reads, creates and edits login items in; items outside it are invisible to jobo |
| `JOBO_BW_STANDARD_ITEM` | `jobo job-site password` | name of the item holding the password for new accounts |
| `JOBO_BW_LOCK_FILE` | `~/.config/jobo/bw.lock` | lock file that makes parallel apply workers take turns with `bw` |
| `JOBO_BW_TIMEOUT_SEC` | `45` | seconds before a `bw` call is given up (the job then needs you) |

### `.env`

`./setup.sh` copies `.env.example` to `.env`. Everything is optional, and jobo
runs without the file. The main keys:

| Key | Default | What |
| --- | ------- | ---- |
| `JOBO_LLM_BACKEND` | `opencode` | every model step runs through OpenCode; any other value is an error |
| `JOBO_SCORING_MODEL`, `JOBO_SCORING_THINKING` | `openkodo/deepseek-v4.1-flash-1214`, `high` | fit scoring (also the email and reply-tracking calls) |
| `JOBO_LETTER_MODEL`, `JOBO_LETTER_THINKING` | same model, `max` | cover letter writing and its fact-check |
| `JOBO_APPLY_MODEL`, `JOBO_APPLY_THINKING` | same model, `high` | the apply agent |
| `JOBO_APPLY_FALLBACK_MODEL`, `JOBO_APPLY_FALLBACK_THINKING` | `opencode-go/deepseek-v4.1-flash`, the step's thinking | backup for every step |
| `JOBO_OPENKODO_ENV_FILE` | `~/.hermes/.env` | file holding `OPENKODO_API_KEY` (stored in OpenCode's sign-in store by jobo) |
| `JOBO_TRIAGE_WORKERS` | | parallel fit calls |
| `JOBO_MIN_FIT_SCORE` | `3` | fit score needed for `should_apply` |
| `JOBO_ARTIFACTS_DIR` | `data/module3/artifacts` | where cover letters go |
| `JOBO_DEFAULT_RESUME_PDF` | `personal/resume.pdf` | the one resume every application uploads |
| `JOBO_BROWSER_PROFILE` | `$HOME/jobo-linkedin-profile` | the profile of jobo's one browser |
| `JOBO_BROWSER_CDP_PORT` | `9333` | the port jobo's browser listens on; a free one is used when another program has it |
| `JOBO_BROWSER_LAUNCH_CMD` | | a command that starts the browser on that port and profile, instead of jobo starting it (for example `systemctl --user start jobo-browser.service`) |
| `JOBO_QUIET_BROWSER` | on | macOS only: `0` lets jobo's browsers take the keyboard focus like any other app |
| `JOBO_APPLY_FORM_WORKERS` | `3` | form workers used by `daily_pipeline.sh` |
| `JOBO_NEEDS_CHECK_ENABLED` | `1` | `0` turns off the `needs check` stage of `daily_pipeline.sh` |
| `JOBO_RUN_HOURS`, `JOBO_STATUS_STUCK_MINUTES` | from crontab, else `10,22`; `240` | `jobo status`: the scheduled run times used for the missed-run check (`off` or `none` turns the check off; an unusable value skips it rather than guessing), and the silence after which an unfinished run counts as stuck |
| `JOBO_APPLY_MAX_JOBS` | `0` (no cap) | applications per run |
| `JOBO_APPLY_DELAY_SEC`, `JOBO_APPLY_JITTER_SEC` | `30`, `15` | wait after each submission |
| `JOBO_APPLY_MAX_TURNS` | | agent step budget per job |
| `JOBO_APPLY_RUNNER` | unset | OpenCode is the only runner: unset or `opencode`; anything else is an error |
| `JOBO_MODEL_BLOCK_SEC` | `3600` | seconds a model that is out of usage is skipped when it named no reset time |
| `JOBO_OPENCODE_BIN` | on `PATH` | the `opencode` binary |
| `JOBO_GMAIL_INTERACTIVE` | on | `0` makes a missing Gmail token an error instead of waiting on a browser sign-in; set it for unattended runs |
| `JOBO_GMAIL_REAUTH` | off | `1` lets the collector sign in again when the saved token cannot be used |
| `JOBO_MAIL_TOOLS` | on | `0` stops offering the emailed-code tool to the apply agent |
| `JOBO_TOOL_MAX_CALLS` | `400` | tool calls one apply job may make |
| `JOBO_OPENCODE_STATE_DIR`, `JOBO_OPENCODE_EVENT_DIR` | `data`, `data/logs/opencode` | where its block file and per-job logs go |
| `JOBO_PAUSED_SITES` | | comma-separated ATS domains to leave alone for now |
| `JOBO_BLOCKED_EMPLOYERS` | | comma-separated employers never to triage or apply to |
| `JOBO_DATA_REPO` | | `owner/name` of the private backup repo |

Gmail credentials are files, not `.env` keys: `credentials/client_secret.json`
(your OAuth client) and `credentials/token.json` (written by `auth_manual.py`).

## When a model runs out of usage

jobo has no usage limits, thresholds or pauses of its own. Triage and the apply
agent run on OpenKodo's DeepSeek V4.1 Flash 1214 (thinking high for scoring and applying,
max for cover letters) until that model says it is out of usage or otherwise unavailable
(refused credentials, rate limit, provider or transport error, missing key), then carry on
with DeepSeek V4.1 Flash on your OpenCode Go plan.

- **Switching.** The model that hit its limit is blocked (keyed by its base id, so all
  thinking levels of that model) until the reset time it named; if it named none, for
  `JOBO_MODEL_BLOCK_SEC` seconds (default an hour). Until then new jobs start on the other
  model; after it, on the primary again. Triage and apply share this
  (`data/model_blocked_until`; the old `claude_blocked_until` is still read when the new
  file is absent). The same works the other way round when the backup is unavailable and
  the primary is back.
- **The job that hit the limit.** Triage repeats the call on the other model.
  Apply re-runs the job on the other model only if the agent had done nothing that
  could have sent the application: no click, key press, slider, upload, or key
  sent by a field setter (typing alone is fine). Otherwise the job is never
  re-run: it is parked as `may_have_been_sent:` on the `jobo needs` list until you
  check the employer's confirmation. Either way no attempt is charged.
- **Both out.** No more jobs are started. They stay queued for the next run,
  uncharged; `jobo status` says so under Problems, and `triage` / `apply` exit 6
  (the pipeline records `MODELS_OUT`, not a failure).
- **Seeing what happened.** `jobo status` and `jobo run-report` show how many
  jobs each model ran and when jobo switched (`data/model_events.jsonl`).

The pipeline has no pre-run sign-in gate and no usage gate: a stage that cannot use a
model switches to its backup, and a stage that cannot use either stops with exit 6
(`MODELS_OUT`), leaving the jobs it did not reach queued for the next run. A missing or
refused OpenKodo key is treated as that model being unavailable (the backup answers); fix
it by putting `OPENKODO_API_KEY=...` in `~/.hermes/.env` (or the file
`JOBO_OPENKODO_ENV_FILE` names) and re-running. `jobo doctor` reports the key and
OpenCode's sign-in state.

## Tests

```bash
bash scripts/run_regression_tests.sh                 # full suite
bash scripts/run_regression_tests.sh test_setup_wizard test_openkodo_models   # some tests
bash scripts/run_regression_tests.sh --list          # list tests and how each is isolated
```

```console
$ bash scripts/run_regression_tests.sh --list
test_answer_book                 offline/read-only
test_budget_escalation           offline/read-only
test_run_bugfixes                offline/read-only
test_upload_stale_node           legacy-browser
test_upload_tab_targeting        self-isolated
...
```

On macOS the same commands work with Google Chrome installed (the runner starts
it headless, with a mock keychain). Run browser suites through the runner, not
by hand.

The default tests are offline or use their own throwaway browsers and local test
pages; they never use your signed-in browser and never apply anywhere
(`scripts/run_isolated_regressions.py --help` explains the isolation). A few
opt-in tests that drive the real apply agent against local test pages, such as
`scripts/test_opencode_apply_e2e.py` (a real model on a local page), are not part of the suite; their
docstrings say how to run them. The full suite takes about ten minutes.

Before merging a branch, run the merge gate from its worktree (after `git fetch
origin`):

```bash
bash scripts/premerge_check.sh                       # checks origin/main..HEAD
bash scripts/premerge_check.sh --no-new-test-ok      # tooling/docs-only change
```

It exits 0 only if every check passes: commit author and committer identity
with no attribution trailers, gitleaks finds no secrets, the lines the branch
adds have no hits from the local personal-terms list (`.privacy/terms.txt` in
the main checkout, gitignored), nothing is added under `personal/`, `data/`,
`credentials/` or `.privacy/` (and no `.env*`, database, PDF or TeX file), the
full suite is green, and a `scripts/test_*` file is added or changed. It prints
counts and file names, never the matched value.

## Limits and caveats

- **It submits real applications in your name.** Every form it completes goes to
  a real employer. Watch the first runs and check the results.
- **The LLMs make mistakes.** Fit scores can be wrong, a cover letter can
  stress the wrong thing, and the agent can misread a form field or pick the
  wrong option. Read a sample of the cover letters in
  `data/module3/artifacts/` before trusting it.
- **Captchas and bot checks are not bypassed.** Jobs behind them are skipped.
  Some sites need a sign-in method jobo can't do (e.g. Google-only sign-in) or
  ask for documents or ID numbers it doesn't have; those are skipped too.
- **Sites change.** LinkedIn, ATS systems and job-alert emails change their
  pages without notice, which can break the collector, the enrich step or the
  apply agent until the code is updated.
- **OpenCode changes.** A new OpenCode release can break the apply or triage stage;
  the preflight (`jobo doctor`) catches a missing binary, key, sign-in or model, not a
  changed event format.
- **Your accounts.** jobo reads one-time codes and reset links from your Gmail
  and types job-site passwords out of your Bitwarden vault. The new-account
  password is one password for many sites: use one you use nowhere else.
- **One machine, one run at a time.** It needs the machine on and the desktop
  session logged in at the cron times (macOS: when you start a run). Tested on
  one Linux setup; macOS has not made a real run yet.
- **No warranty.** See [LICENSE](LICENSE).

## License

MIT. See [LICENSE](LICENSE).
