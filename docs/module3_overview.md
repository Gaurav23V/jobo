# Module 3 – Fit decision and cover letter

**Status:** Product overview **and** technical implementation spec (implementer-facing)  
**Last updated:** March 25, 2026 (paths, backend and layout updated since)

> Every triage model call goes through OpenCode (`opencode run --standalone`,
> `module3/opencode_triage.py`), reached through `module3/llm.py`: OpenKodo's
> `deepseek-v4.1-flash-1214` with a thinking variant (high for scoring, max for cover
> letters) and `opencode-go/deepseek-v4.1-flash` as the backup. The sections that describe
> Gemini (**Why Gemini**, **External references**, **Gemini call pattern**) are the original
> plan and are kept for history. The [README](../README.md) describes how jobo works today.

---

## Purpose

After Module 1 (collect jobs from email) and Module 2 (enrich each job from its posting page into structured `metadata_json` and core columns), the database holds enough information about a listing to judge whether pursuing it makes sense.

**Module 3** (CLI: **`jobo triage`**, same idea as `collector` / `enrich`—short verb, unique command name) does two things:

1. **Decide** whether to apply to each eligible job, and persist that decision so Module 4 can skip bad fits entirely.
2. **When the decision is “apply,”** write a personalized cover letter PDF, stored locally and referenced from the database.

Module 3 never writes, edits or compiles a resume. Every application uploads one final resume, `personal/resume.pdf` (or the file `JOBO_DEFAULT_RESUME_PDF` names), read when the application is made. `jobo triage` and `jobo apply` stop before doing anything when that file is missing or empty.

Separating “decide” from “write the letter” keeps costs predictable (no letters for rejects), keeps reasoning inspectable for you as a human, and gives Module 4 a simple contract: read flags and file paths, then automate submission.

---

## Prerequisites in the pipeline

- **Module 1** has created or updated job rows (at minimum `job_url` and whatever email parsing could fill).
- **Module 2** has **successfully** enriched the row: in the codebase, **`module2_enriched_at` is non-null** and `metadata_json` holds posting-derived content read from the page.

Module 3 **only** processes rows that satisfy that enrichment-success criterion. The pipeline is assumed not to rely on “enrichment failed but email-only metadata remains” as an input shape.

---

## User-maintained context (you provide this)

Module 3 needs a **single source of truth** about you: introduction, experience, preferences, and **projects** the model may recommend highlighting.

### Location and filename

- **Directory:** `personal/` at the repo root (gitignored; `JOBO_PERSONAL_DIR` points elsewhere). See `policy/personal.py`.
- **Default file:** `personal/profile.md` (`JOBO_PROFILE_CONTEXT_PATH` overrides it when it names a file that exists).

`./setup.sh` writes **`profile.md`** from your answers; you can edit it afterwards. `personal.example/profile.md` shows the structure for a fictional person.

### Required content (initial convention)

The file is **Markdown**. Structure it so both **humans** and **code** can rely on it:

1. **Introduction & preferences** – Freeform sections at the top (e.g. `# Introduction`, `# What I want next`), any headings you like. This block is passed to the model as “profile context” in full or as a bounded prefix if size limits require truncation (implementation should log truncation).

2. **Experience** – Same: any headings/body you want included in “profile context.”

3. **Projects** – Each project MUST be a **level-2 heading** whose title is the **canonical project name** used in LLM outputs:

   ```markdown
   ## Exact Project Name Here

   - **GitHub:** https://github.com/...
   - **Stack:** Python, FastAPI, ...
   - **Description:** ...
   - **Links:** ...
   ```

**Rules for implementers parsing this file:**

- Split the document on lines matching `^## ` (regex: `^##\s+(.+)$`).
- The first `##` block might be “Projects” section header—**recommended:** use a single `## Projects` section and nest each project as `### Subheading` **or** use only `## ProjectName` for each project with no ambiguous duplicate names.
- **Simplest convention:** No `## Projects` wrapper; use **only** `## <Unique Project Name>` for each project, after intro/experience sections that use `#` top-level headings only (so every `##` is a project). If you prefer a wrapper `## Projects`, then use `### Project Name` for each project and teach the parser to only collect `###` under `## Projects`.

**Recommendation in code:** Support the **simplest** convention first: everything after the first line matching `^## ` that is **not** in an allowlist of section titles could be treated as projects—or require a marker line `<!-- module3:projects-start -->` before project `##` blocks. The implementation spec should pick **one** rule and document it in the example profile.

**Rule as implemented** (`module3/context_loader.py`, documented in `personal.example/profile.md`): every `## Heading` under `# Projects` is one project; use `#` only for the non-project sections.

**Stability:** Project names in the first LLM response must **exactly** match a parsed project heading (after strip); implement **trim + casefold optional match** only if you document it. Prefer exact match.

### Format changes later

Markdown is the default. If parsing becomes painful, you can introduce TOML/YAML metadata or one-file-per-project **without** changing the high-level Module 3 flow—only `context_loader.py` and this section need updates.

---

## Persisted decision: `should_apply`

The database needs a **nullable boolean** (column name suggested: `should_apply`) distinct from `applied` (submission already happened in Module 4).

| Value   | Meaning |
| ------- | ------- |
| `NULL`  | The **fit (first) phase** has not completed successfully yet—no durable fit outcome for this row. |
| `false` | Fit phase completed; decided not to apply; Module 4 skips. The cover letter path stays `NULL`. |
| `true`  | Fit phase completed; apply. **Cover letter (second) phase** must finish so `module3_cover_pdf_path` is set; Module 4 does not apply before that. |

**No `module3_attempted` column:** Progress is inferred from **which columns are already filled**, not from a separate attempt flag (see **Idempotency and when to persist**).

**Score vs `should_apply` (threshold):** The first LLM returns an integer **fit score** (e.g. 0–5). Code maps it to `should_apply`, e.g. **score ≥ 3 ⇒ true**, **score < 3 ⇒ false**. The **threshold** (here `3`) is a **Python constant** (e.g. `module3/constants.py`); optional CLI flag `--min-score` can override for experiments.

**Reasoning:** Stored as plain text for human review only; **no** structured parsing for branching.

---

## Idempotency and when to persist

Module 3 is **two phases**. Persist to the DB **as soon as each phase succeeds** so a rerun can **skip redundant API calls** and resume cheaply after failures.

### Phase 1 – Fit API

**Write immediately after a successful first API call and parse** (single transaction):

- `module3_fit_score`
- `module3_fit_reasoning` (may be empty string if the model returns empty—still persist)
- `module3_highlighted_projects` (JSON array text)
- `should_apply` (derived from score and threshold)

**Skip phase 1 on later runs** when `module3_fit_score IS NOT NULL` (treat a non-null fit score as proof phase 1 completed and was committed). Do **not** call the fit API again for that row unless **`--force`** is used.

### Phase 2 – Cover letter (only if `should_apply` is true)

After the cover letter LLM response and a successful PDF, **commit** `module3_cover_pdf_path`.

**Skip phase 2 on later runs** when `should_apply IS true` **and** `module3_cover_pdf_path` is non-empty. Do **not** call the model again unless **`--force`** is used.

A failed cover letter leaves the path `NULL`: Module 4 skips the job without charging an attempt, and the next triage run writes it (the fit score is kept).

### Row states (without `--force`)

| State | Phase 1 | Phase 2 |
| ----- | ------- | ------- |
| Never ran Module 3 | Run fit API → persist | If `should_apply` false, stop; if true, write the cover letter → persist path |
| Crashed after fit, `should_apply` true, path missing | Skip (fit already in DB) | Write the cover letter → persist path |
| Crashed after fit, `should_apply` false | Skip | Skip (nothing to write) |
| Fully done (`should_apply` false **or** cover path set) | Skip | Skip |

### `--force`

Re-run **both** phases for selected rows: ignore the skip rules above, call the model again, rewrite the cover letter PDF and overwrite the Module 3 columns for those rows.

---

## First API call – fit

**Before the call:** a closed-posting check runs first (`module2/posting_check.py`): a closed posting is marked closed (`posting_closed: <evidence>`) and never reaches the model. For sources that rewrite postings (jobfound) the employer's own page / public job JSON is read and stored as `metadata_json["_employer_page"]`; the bundle keeps it in its own `employer_page` section and the fit prompt says that text and its application questions win over the board summary. An unreadable page (403, 429, timeout, JS shell) is neither closed nor restricted.

**Inputs:** A **compact profile** (`context_loader.build_fit_profile`: everything before `# Projects` verbatim, then one line per project: name, stack, first sentence) sent as the cached system prompt, plus a **job bundle** built from the row: `company_name`, `job_title`, `location`, `job_url`, `source_platform`, `metadata_json` (pretty-printed JSON string of the enriched object), and the separate `employer_page` section when present.

The fit prompt has a **location eligibility hard exclusion** (`policy/location_rules.py` is the high-precision code safety net that can only add a restriction, never remove one): a posting that requires living in, being based in or work authorisation in another country or region scores 0-1, sets `location_restricted=true` with `location_evidence`, and names it in reasoning. A foreign company, USD pay, US offices/benefits, overlap hours or a bare board country label are not restrictions; a posting that does not say whether the candidate's country is allowed is treated as allowed.

**Outputs (logical):**

1. **Fit score** – Integer in 0–5 (schema-enforced).
2. **Reasoning** – Freeform string.
3. **Highlighted projects** – Names from the project index, which are the `##` section names in `profile.md`. Use a **JSON array of strings** in the API schema (`highlighted_project_names`); storing in SQLite can be `json.dumps` of that list (no need for comma-separated strings in code).

---

## Second API call – cover letter (only if `should_apply` is true)

**Inputs:** Job bundle (as above), the **resume's LaTeX source** (`personal/resume.tex`, facts only; in the cached system prompt with the introduction) and **resolved project excerpts** (the sections of only the highlighted projects). The introduction is passed through `context_loader.get_letter_intro_markdown`: "What I'm Looking For" and the job search criteria (pay, currency, visa, country priority) never reach the letter prompt.

**Output:** `cover_letter` – plain text or Markdown, converted to PDF with `pandoc`. Em and en dashes are replaced in code before conversion.

**Checks before a PDF exists:** code (`module3/letter_check.py`) requires a greeting, the exact company name and role title, a plain statement that the candidate is based in their country and works remotely, and rejects banned flattery/automation phrases, pay/currency/salary words, company-nationality preferences, placeholders, and duration/frequency claims not in the candidate sources. Then one model **fact-check** pass (`CoverLetterCheckOutput`: `supported`, `problems`) compares every claim with the resume, excerpts and introduction and the employer/role claims with the posting. Any problem goes back to the model in a retry prompt that names it (up to two retries, `MAX_LETTER_ATTEMPTS = 3`); a letter that still fails is not written (no PDF, job stays queued). The PDF gets the candidate's name and contact line from `personal/candidate.json` at the top and page numbering is disabled.

Before this call, `module4/preflight.py` checks the posting again (a saved expired JSON-LD `validThrough`, then the listing page); a provably closed job is marked closed and gets no cover letter.

**LLM backend:** `module3/llm.py` sends every call through `module3/opencode_triage.py` (`opencode run --standalone --format json -m provider/model#variant`). The step's model and thinking come from `policy/model_limits.py`: `JOBO_SCORING_MODEL` / `JOBO_SCORING_THINKING` (default `openkodo/deepseek-v4.1-flash-1214`, `high`; also used by the email and reply-tracking callers) and `JOBO_LETTER_MODEL` / `JOBO_LETTER_THINKING` (same model, `max`) for the cover letter and its fact-check; the backup is `JOBO_APPLY_FALLBACK_MODEL` (default `opencode-go/deepseek-v4.1-flash`, same thinking level unless `JOBO_APPLY_FALLBACK_THINKING` or a `#variant` is set). `JOBO_LLM_BACKEND` may be unset or `opencode`; the old backends were removed and any other value is an error. The OpenKodo key (`OPENKODO_API_KEY` in `~/.hermes/.env`, or `JOBO_OPENKODO_ENV_FILE`) is copied into OpenCode's own sign-in store (`~/.local/share/opencode/opencode.db`) before a run and never appears in config, argv, logs or the process environment. The fit phase runs one call first so the shared prompt is warm before the parallel calls start.

**When the primary model is unavailable:** triage never pauses or counts usage ahead of time. It runs on the primary OpenKodo model until OpenCode emits an unavailable event: `error` of type `provider.quota`, `provider.go-limit`, `provider.free-limit` or `provider.auth`, or `retry` of type `provider.rate-limit`, `provider.internal` or `provider.transport` (OpenCode would retry those forever; the stream is read while the process runs and the first such event kills it). A missing OpenKodo key or store is treated as unavailable without starting OpenCode. That call is not retried. Instead:

1. The base model id (no `#variant`, so every thinking level of it) is blocked in the shared block file `<state dir>/model_blocked_until` (`policy/model_limits.py`; the old `claude_blocked_until` is read when the new file is absent) until the reset time the event names (`retry-after`, `retryAfterMs`, `resets in 39m`, `resets 3:20am (Asia/Kolkata)`), else for the cool-down (`JOBO_MODEL_BLOCK_SEC`, default 3600 s), and the event is logged to `model_events.jsonl`. The apply stage reads the same file, so it starts on the backup too (and the other way round: a limit the apply stage hit makes triage go straight to the backup).
2. The same call, and every following call until the block expires, goes to the backup model through the same `opencode run --standalone --format json -m <model>#<thinking>` call: the system text is put in front of the user message, the prompt asks for ONLY a JSON object matching the schema, the last `text` event is parsed and validated against the same Pydantic model, and invalid output, a timeout or an ordinary failure is retried (3 attempts; unavailable answers never are). The process runs with an empty OpenCode config dir, Claude Code compatibility and project config off, every tool permission denied, an empty working directory, secrets (including `OPENKODO_API_KEY`) scrubbed from its environment and a timeout. After the reset, triage uses the primary model again by itself.
3. Unavailable answers (including auth, rate-limit, internal and transport failures) switch models; only `provider.no-route` and other ordinary failures stay failures (retried, then the job is counted failed).

**What is recorded:** each job's fit score is written together with `module3_model` (`jobs.module3_model`): the full model id including its thinking variant (e.g. `openkodo/deepseek-v4.1-flash-1214#high`) or the backup model id (`opencode-go/deepseek-v4.1-flash#high`). The cover letter call (phase 2) uses the same switch; `module3_model` keeps naming the model that wrote the fit score, and the log line for the job names the model that wrote the cover letter. `Module3Result.model_counts` counts the jobs scored per model in the run. Old stored ids (`claude/sonnet`, `claude-agent/sonnet`) still display as `Sonnet` in status and run reports.

**When both models are unavailable:** an unavailable answer of the backup model (its `retry-after` / `retryAfterMs` reset time included) is written to the same block file. When both are blocked the stage stops at once (no OpenCode process is started), does not grind through the remaining jobs, rolls back the current job and leaves the rest unscored (or without a cover letter) for the next run. It logs one line (`Triage stopped early: Both models are out of usage (OpenKodo until 14:20, DeepSeek until 13:05); N job(s) left unscored for the next run.`), sets `Module3Result.models_out` and `limit_skipped`, and `triage_health` returns the verdict `STOPPED (models out of usage)` with exit status 6 (`MODELS_OUT_EXIT`). A stage in which some jobs were scored on the backup model is still `OK`. A missing `opencode` binary while the primary is out counts as both being unavailable.

---

## Local artifacts and database paths

- **`module3_resume_pdf_path`** – Legacy, unused. Older versions stored a per-job resume here. The column stays so old databases keep working; nothing reads or writes it, and it is never uploaded.
- **`module3_cover_pdf_path`** – Path to cover letter PDF (`NULL` when `should_apply` is false).

Paths should be stored **relative to a configurable root** (e.g. `JOBO_ARTIFACTS_DIR`) when possible so the repo can move machines; resolve to absolute paths at runtime when calling external tools.

**Cover → PDF:** Prefer **Pandoc** (`pandoc letter.md -o letter.pdf`) if available; document fallback options (e.g. `weasyprint`, or plain `reportlab`) as optional. The implementation should check the tool exists and fail clearly in logs. Pandoc uses `pdflatex`.

---

## Why Gemini

Module 2 extracts with code only. Module 3 uses **Google Gemini** over HTTP for stronger judgment and prose. Official docs (see references below) recommend:

- Python package **`google-genai`** ([PyPI](https://pypi.org/project/google-genai/)).
- Env var **`GEMINI_API_KEY`** picked up automatically by `genai.Client()` when unset explicitly.
- **Structured outputs** via `response_mime_type: "application/json"` and `response_json_schema` derived from **Pydantic** `model_json_schema()`, then `Model.model_validate_json(response.text)`.

**Default model id:** Use a configurable string (env `JOBO_GEMINI_MODEL`), defaulting to a current Flash-class model from the official docs (e.g. `gemini-3-flash-preview` as shown in the [quickstart](https://ai.google.dev/gemini-api/docs/quickstart); **verify** the exact id in [Google AI Studio](https://fabrikam.google.com/) when implementing, as preview names change).

---

## Relationship to other modules

| Module | Role |
| ------ | ---- |
| **1** | Ingest emails → job rows. |
| **2** | Enrich posting → `metadata_json` + columns. |
| **3** | Fit + cover letter. |
| **4** | Submission automation using `should_apply`, `applied`, paths. |

---

## Resolved design choices

- **No DB provenance** for model id, timestamps, or raw API errors (logs only).
- **Idempotency:** No `module3_attempted`. **Phase 1** skipped when `module3_fit_score IS NOT NULL` (unless `--force`). **Phase 2** skipped when `should_apply` is true and the cover letter path is set (unless `--force`). **`should_apply` NULL** means phase 1 never completed successfully.
- **Threshold:** Code constant (optional CLI override).

---

# Technical implementation

This section is written so a new contributor (or coding agent) can implement Module 3 without guesswork.

## External references (verify while implementing)

| Topic | Official / canonical URL |
| ----- | ------------------------ |
| Gemini API quickstart (Python `google-genai`, `GEMINI_API_KEY`, `generate_content`) | https://ai.google.dev/gemini-api/docs/quickstart |
| Structured output (JSON Schema + Pydantic) | https://ai.google.dev/gemini-api/docs/structured-output |
| `generateContent` REST reference | https://ai.google.dev/api/generate-content |
| Python `google-genai` on PyPI | https://pypi.org/project/google-genai/ |

**Note:** Google’s docs occasionally rename preview models. Always confirm **`model=`** strings against the current API or AI Studio.

---

## Dependencies

Add to `pyproject.toml` (project already uses Python ≥ 3.11, Click, SQLAlchemy, Pydantic, python-dotenv):

```toml
"google-genai>=1.0.0",
```

System packages (not pip): `pandoc` and `pdflatex` for cover letter PDFs; `latexmk` only if `./setup.sh` should build `resume.pdf` from `resume.tex`.

Update `[tool.setuptools.packages.find]` `include` to add `"module3"`.

---

## Environment variables

| Variable | Required | Purpose |
| -------- | -------- | ------- |
| `JOBO_LLM_BACKEND` | No | `opencode` (the default and only backend); any other value is an error. |
| `JOBO_SCORING_MODEL`, `JOBO_SCORING_THINKING` | No | Fit-scoring model and thinking (default `openkodo/deepseek-v4.1-flash-1214`, `high`; also the email and reply-tracking calls). |
| `JOBO_LETTER_MODEL`, `JOBO_LETTER_THINKING` | No | Cover letter and fact-check model and thinking (default the same model, `max`). |
| `JOBO_APPLY_FALLBACK_MODEL`, `JOBO_APPLY_FALLBACK_THINKING` | No | Backup model for every step (default `opencode-go/deepseek-v4.1-flash`, same thinking level; a `#variant` in the value or the thinking setting overrides it). |
| `JOBO_OPENKODO_ENV_FILE` | No | File holding `OPENKODO_API_KEY` (default `~/.hermes/.env`). |
| `JOBO_OPENCODE_DB_PATH` | No | Override of OpenCode's sign-in store path (default `$XDG_DATA_HOME/opencode/opencode.db` or `~/.local/share/opencode/opencode.db`). |
| `JOBO_OPENCODE_BIN` | No | Path of the `opencode` executable (default: `opencode` on `PATH`). |
| `JOBO_OPENCODE_TRIAGE_TIMEOUT_SEC` | No | Timeout of one triage call (default 300). |
| `JOBO_OPENCODE_TRIAGE_WORKERS` | No | Triage calls running at once (default 4). |
| `JOBO_MODEL_BLOCK_SEC` | No | How long a model stays blocked after a limit whose message names no reset time (default 3600). |
| `JOBO_OPENCODE_STATE_DIR` | No | Where the shared block file and event log live (default `data/`). |
| `JOBO_TRIAGE_WORKERS` | No | Parallel fit calls. |
| `JOBO_MIN_FIT_SCORE` | No | Fit score needed for `should_apply` (default 3). |
| `JOBO_PROFILE_CONTEXT_PATH` | No | Path to profile Markdown (default `personal/profile.md`). |
| `JOBO_DEFAULT_RESUME_PDF` | No | The one resume every application uploads (default `personal/resume.pdf`). |
| `JOBO_ARTIFACTS_DIR` | No | Root for per-job outputs (default `data/module3/artifacts`). |

The original plan used `GEMINI_API_KEY` and `JOBO_GEMINI_MODEL`; they are no longer read. See `.env.example` for the full list.

---

## Database schema changes

**Table:** `jobs` (SQLite via SQLAlchemy, same pattern as Module 2 migrations in `db/database.py`).

Add columns (names are suggestions; keep consistent in ORM + migrations):

| Column | Type | Nullable | Notes |
| ------ | ---- | -------- | ----- |
| `should_apply` | BOOLEAN | Yes | Set together with fit columns when phase 1 succeeds; `NULL` only until then. |
| `module3_fit_score` | INTEGER | Yes | 0–5 from first call; **persist as soon as call 1 succeeds** (idempotency key for skipping call 1). |
| `module3_fit_reasoning` | TEXT | Yes | Freeform; persist with phase 1. |
| `module3_highlighted_projects` | TEXT | Yes | JSON array of strings; persist with phase 1. |
| `module3_resume_pdf_path` | TEXT | Yes | Legacy, unused (see **Local artifacts**). |
| `module3_cover_pdf_path` | TEXT | Yes | Set when `should_apply` true; **persist when cover PDF is ready**. |

**Migration style:** Mirror `_ensure_jobs_module2_*` in `db/database.py`: use `inspect(engine)` and `ALTER TABLE ... ADD COLUMN` for each missing column so existing `jobs.db` files upgrade in place.

**ORM:** Extend `JobModel` / `Job` dataclass in `db/models.py` like existing Module 2 fields.

---

## Package layout (`module3/`)

```
module3/
  __init__.py
  constants.py          # FIT_SCORE_MIN_APPLY = 3, default paths, model default
  schema.py             # Pydantic models for Gemini structured outputs + internal DTOs
  context_loader.py     # Read profile.md; extract project blocks by heading rules
  llm.py                # the LLM entry point: OpenCode primary, else the backup (checks JOBO_LLM_BACKEND)
  opencode_triage.py    # one structured call through `opencode run` (OpenKodo / backup, thinking variant)
  json_utils.py         # extract_json / repair_json helpers
  prompts.py            # SYSTEM / USER templates for call 1 and call 2 (strings or functions)
  job_bundle.py         # Build text blob from JobModel + json.dumps(metadata, ensure_ascii=False)
  exclusions.py         # hard exclusions applied whatever the fit score
  query.py              # SQLAlchemy query: eligible jobs (see below)
  persist.py            # Apply updates to JobModel; commit session
  pdf.py                # cover letter text/md → pdf (pandoc)
  runner.py             # Orchestration loop, logging, dry-run, force

personal/               # gitignored, written by ./setup.sh (see policy/personal.py)
  profile.md            # your profile
  resume.tex            # your resume's source
  resume.pdf            # the resume every application uploads
```

(The table below is the original plan; `gemini_client.py` became `opencode_triage.py` behind `llm.py`.)

**Purpose summary**

| File | Responsibility |
| ---- | ---------------- |
| `constants.py` | Tunables (threshold, defaults). |
| `schema.py` | `FitDecisionOutput`, `CoverLetterOutput` Pydantic models + `model_json_schema()` for Gemini. |
| `context_loader.py` | Load file; list project names; `get_project_bodies(names: list[str]) -> str` for prompt 2. |
| `gemini_client.py` | `call_structured(model, system, user, response_type: type[BaseModel]) -> BaseModel`. |
| `prompts.py` | All prompt wording centralized. |
| `job_bundle.py` | Deterministic serialization of DB row → prompt-safe text. |
| `query.py` | `list_jobs_for_module3(session, *, force: bool)` |
| `persist.py` | Map outputs to columns; handle dry-run (no commit). |
| `pdf.py` | Cover letter PDF. |
| `runner.py` | For each job: fit → persist → if apply: cover letter → persist path. |

---

## Eligibility query

**Base requirement:** `module2_enriched_at IS NOT NULL`.

**Include a row in a normal run (`force=False`)** when Module 3 still has work left:

- **Phase 1 needed:** `module3_fit_score IS NULL` → run fit API (then persist).
- **Phase 2 needed:** `should_apply IS true` **and** `module3_cover_pdf_path` is null/empty → write the cover letter (then persist the path). Do **not** re-run phase 1 if `module3_fit_score IS NOT NULL`.

**`--force`:** Include enriched rows per product choice (e.g. all jobs, or all that ever had Module 3 data). Re-execute phases even when skip conditions would apply; overwrite Module 3 columns and artifacts as documented.

**`--dry-run` (recommended):** Exercise Gemini/PDF logic but **do not** `commit()` (mirror Module 2 `enrich --dry-run`). Idempotency checks may still read current DB state to decide what *would* run.

---

## Gemini call pattern (Python)

Aligned with [Structured output](https://ai.google.dev/gemini-api/docs/structured-output):

```python
from google import genai
from pydantic import BaseModel, Field

client = genai.Client()  # uses GEMINI_API_KEY

class FitDecisionOutput(BaseModel):
    fit_score: int = Field(ge=0, le=5, description="Integer 0-5 job fit.")
    reasoning: str = Field(description="Why good or bad fit; unstructured.")
    highlighted_project_names: list[str] = Field(
        default_factory=list,
        description="Project headings from profile.md to emphasize.",
    )

response = client.models.generate_content(
    model=model_id,
    contents=user_prompt,  # or multi-part if needed
    config={
        "system_instruction": system_prompt,
        "response_mime_type": "application/json",
        "response_json_schema": FitDecisionOutput.model_json_schema(),
    },
)
out = FitDecisionOutput.model_validate_json(response.text)
```

If your installed `google-genai` version does not accept `system_instruction` in `config`, prepend the system text to the user message with a clear delimiter (e.g. `SYSTEM:\n...\n\nUSER:\n...`) and consult the SDK’s `GenerateContentConfig` / release notes.

**Cover letter call** uses a second Pydantic model, `CoverLetterOutput` with `cover_letter: str`.

**Retries:** Optional small retry loop on `ValidationError` or empty `response.text`. **Persist phase 1 as soon as call 1 succeeds** (commit fit columns + `should_apply`); only then start phase 2. If phase 2 fails after commit of phase 1, a **rerun skips call 1** and retries phase 2 only.

---

## Orchestration (`runner.py`)

For each eligible job (ordered by `id`):

1. **Load** `profile.md` once per process (or per job if files can change mid-run).
2. **Phase 1 – Fit:** If `module3_fit_score IS NOT NULL` and not `force`, **skip** the fit API; use existing `should_apply` and highlighted projects from the row. Otherwise:
   - Build prompts from `prompts.py` + `job_bundle.py` + full profile text.
   - Call Gemini; validate `FitDecisionOutput`; compute `should_apply`.
   - **Commit** `module3_fit_score`, `module3_fit_reasoning`, `module3_highlighted_projects`, `should_apply` (unless dry-run). This makes the run **idempotent** for phase 1.
3. If `should_apply` is **false**: continue (no phase 2; the path stays `NULL`). Row is finished for Module 3.
4. **Phase 2 – Cover letter:** If `should_apply` is **true** and the cover path is already set and not `force`, **skip**. Otherwise:
   - Resolve `highlighted_project_names` via `context_loader`; a name with no section is skipped with a warning.
   - **Cover letter call** with structured `CoverLetterOutput`.
   - **Cover PDF:** convert with Pandoc, set `module3_cover_pdf_path`, **commit** (unless dry-run).

**Concurrency:** Sequential processing is fine initially; add rate limiting or sleep if you hit quota errors (log HTTP status / message).

---

## CLI integration (`main.py`)

Add a Click command consistent with `collector` and `enrich`. **Command name:** `triage` — triage enriched jobs (fit decision + cover letter).

```text
jobo triage [OPTIONS]
  --dry-run    Full pipeline, no DB writes
  --force      Ignore idempotency; re-run fit and/or cover letters
  --quiet      Less logging
  --min-score  Optional; override minimum fit score to set should_apply (if implemented)
```

Wire `init_db()` + `get_session()` like existing commands. The Python package and DB column prefix stay **`module3_*`**; only the user-facing CLI subcommand is **`triage`**.

---

## Logging

Use stdlib `logging`. Log at INFO: job id, URL, `should_apply`, score. Log at WARNING: missing project name, pandoc stderr summary, Gemini API errors. Do not log full API keys or full profile if logs might leave the machine.

---

## Testing (recommended)

- **Unit:** `context_loader` parsing on fixture Markdown; threshold mapping; path resolution.
- **Integration (manual):** `--dry-run` against one job with test API key.
- **PDF:** `uv run python scripts/test_module3_triage.py` run directly builds real cover letter PDFs.

---

## Changelog

| Date | Change |
| ---- | ------ |
| 2026-03-24 | Initial high-level Module 3 overview. |
| 2026-03-25 | Resolved open points: no DB provenance, no `module3_attempted`, eligibility/threshold clarified; fixed markdown typos. |
| 2026-03-25 | Added full technical implementation: layout, schema, Gemini SDK/docs, migrations, CLI, PDF, env vars, context file spec. |
| 2026-03-25 | Repo scaffolding: `module3/__init__.py`, an example profile, `pyproject.toml` package include, `.env.example` Module 3 vars. |
| 2026-03-25 | Two-phase persistence and idempotency: persist after fit API; skip call 1 when fit score present; skip call 2 when paths present; `--force` overrides. |
| 2026-03-25 | CLI subcommand named **`triage`** (`jobo triage`); package/dir remains `module3/`. |
| 2026-03-25 | Initial implementation in repo: `module3/*`, DB columns, `jobo triage`. |
| 2026-09-28 | Token cuts: direct Claude Code backend instead of Hermes, compact fit profile, shared text in the cached system prompt, section-only resume output spliced into the base, one retry instead of two, dead-listing preflight before materials. Tests: `scripts/test_module3_triage.py`. |
| 2026-10-11 | `module3/exclusions.py` keeps internship titles out of the apply queue in code, whatever the fit score. `jobo triage --queued` re-scores and regenerates materials for the apply queue only (use after changing the resume or profile). |
| 2026-10 | Profile and base resume moved to the gitignored `personal/` directory (`policy/personal.py`, `./setup.sh`). |
| 2026-12-22 | Sonnet subscription limit: `claude -p` out of usage switches triage to the fallback model (`opencode run`, DeepSeek) until the reset; `jobs.module3_model` records who scored; both out stops the stage (exit 6). Tests: `scripts/test_triage_fallback.py`. |
| 2026-12-23 | Per-job resume tailoring removed: no resume model call, LaTeX splice, check or compile. Every application uploads the one final resume; `module3_resume_pdf_path` is legacy and unused. |
| 2026-12-25 | Every model step through OpenCode: OpenKodo primary with thinking variants (`#high` scoring, `#max` letters), OpenCode Go backup, key stored in OpenCode's sign-in store, block file `model_blocked_until`, unavailable events (auth/rate-limit/internal/transport) switch models, old CLI backend removed. Tests: `scripts/test_openkodo_models.py`, `scripts/test_triage_fallback.py`. |
