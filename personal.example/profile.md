<!--
Example profile for a fictional person. ./setup.sh writes your own copy to
personal/profile.md (gitignored).

Parser rule (module3/context_loader.py): every `## Heading` under `# Projects`
is one project; the heading text must match `highlighted_project_names` from
the fit call. Use `#` only for non-project sections (intro, experience, skills).
-->

# Introduction

Hi, I'm Alex Example, a backend engineer in Springfield, USA. I finished a
B.S. in Computer Science at Lakeside Institute of Information Technology, Springfield (Aug 2019 -
May 2023) and have worked on backend services and data pipelines since.

**What I want next**

A backend or platform role where I own services end to end: design, build,
run and fix them. I like measurable work (latency, cost, reliability) and
small teams that ship often. I'm employed, so a move has to be a clear step up
in scope, team or pay. I live in my home country and work remotely from there
only; I have no work authorisation in any other country. If a posting does not
say whether my country is allowed, treat it as allowed and apply directly.

# Experience

**For anyone evaluating job fit (including automated triage):** I have about
three years of professional backend experience. Do not score a job as a poor
fit only because it asks for up to five years.

**Based in my home country, remote only:** I live in my home country and work remotely from there only; I am a citizen there and have no work authorisation in any other country. A role is out (score 0 or 1, and its reasoning must name the restriction) when it says I must live in, be based in or be authorised to work in another country or region — for example "Remote - US" (when my home country is not the US), "US-based", "anywhere within the United States", a list of US states, "US East or Europe", "must be authorized to work in the US", "no visa sponsorship", citizenship or clearance, or required residence in a given time zone. This holds even when a summary lists it as "preferred". Merely being a foreign company, paying in a foreign currency, mentioning foreign offices or benefits, or asking for some overlap hours is not a restriction; a bare country label from a job board such as "USA" means not stated. **If a posting does not say whether my country is allowed, treat it as allowed and apply directly; do not lower the score for that.** A foreign organisation hiring remotely in my country counts as foreign, even when the posting states no pay. Do not assume an organisation is domestic just because the role is open across my country: treat it as domestic only when the posting or the employer says so.

**Hard exclusions (score these 0 or 1, whatever the stack match):**

- **Internships of any kind.** I am a graduate in a full-time role; any posting titled or described as an internship, intern, or a stipend-paid position is out.
- **Full-time roles whose stated pay is below 9 LPA** (or the equivalent in another currency, e.g. 90,000 USD a year). If a posting states a range, judge it by its top end. A missing salary is fine.
- **Any role I cannot do remotely from my home country.** A posting that requires living in, being based in or work authorisation in another country or region (examples above, even if listed as "preferred") is out.
- **Any role at an organisation in my own country that does not state a guaranteed base of 15 LPA or more.** Organisations in my own country are in scope only when they are remote and the posting states a guaranteed base of 15 LPA or more; a posting that does not state the pay does not meet this gate. A foreign organisation hiring remotely in my country is not a domestic organisation for this rule: it is in band 2 and needs no stated pay.

**Priority order (highest first; this order decides the score when a job is not excluded):**

1. **Foreign organisation + remote + paid in a foreign currency** — top priority; score 5.
2. **Remote role at a foreign organisation**, whatever the currency — score 4. **A foreign organisation hiring remotely in my country counts as foreign, even when the posting states no pay.**
3. **Remote role at an organisation in my own country that states a guaranteed base of 15 LPA or more** — score 3.
4. **Everything else is a poor fit — score 0 or 1.** That includes any role whose guaranteed base is below 9 LPA, any role at an organisation in my own country that states a guaranteed base below 15 LPA or does not state the pay, any role that requires residence or work authorisation outside my country, and every onsite or hybrid role.

## Example Corp - Backend Engineer (Jun 2023 - present, Springfield, onsite)
- Python/PostgreSQL order service, 2M requests a day; p95 latency 900 ms to 120 ms.
- Event-driven reporting pipeline on SQS and Lambda.

## Sample Labs - Software Engineering Intern (Jan 2023 - May 2023, remote)
- Go CLI that replaced the release team's shell scripts.

# Skills

- **Languages:** Python, Go, TypeScript, SQL
- **Backend & APIs:** FastAPI, REST
- **Data & Infra:** PostgreSQL, Redis, Docker
- **Cloud:** AWS (SQS, Lambda, S3), Git, Linux

# Projects

## Trail Planner
- **GitHub:** https://github.com/example/trail-planner
- **Stack:** Python, FastAPI, Redis, React
- **Description:** Suggests hiking trails from elevation and weather data. Cached tile lookups cut page loads from 3 s to 400 ms.

## Budget Bot
- **GitHub:** https://github.com/example/budget-bot
- **Stack:** Python, SQLite, a small local LLM
- **Description:** Chat bot that categorises bank transactions, with a monthly summary and per-category spending alerts.
