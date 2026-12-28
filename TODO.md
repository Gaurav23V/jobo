# TODO

Planned improvements that were discussed and deferred. Pick them up from here.

## Fill the most common hiring sites' forms with plain code

**Today:** the agent works out every application form from scratch, even though most
employers use one of a handful of hiring sites (Greenhouse, Lever, Ashby, Workday, ...)
whose forms look the same for every company. That is slow, spends model usage on
near-identical forms, and fills the same form differently from run to run.

**Change:** for the 2-3 hiring sites that most jobs land on, add a filler in code that
knows that site's form: name, email, phone, links, resume and the standard questions
from the candidate facts. It stops before Submit when anything is unknown, and hands the
rest of the form (unusual questions, unknown layouts) to the agent. The same safety
rules apply as for the agent: no made-up details, this job's resume checked before
Submit, park the job when a question can't be answered.

**Gain:** those forms take seconds, use no model usage, and are filled the same way
every time, so failures are easy to find.

**Cost:** each filler must be kept up when its site changes its form, so keep the list
short.

**First step:** count which hiring sites past jobs actually used (`module4.routing.ats_kind`
over `jobs.job_url` in `data/jobs.db`). The database is not on the current machine:
copy it from the old Linux machine, or collect fresh jobs without applying, or, as a
rough guide only, count the hiring sites in jobfound.org's public listings. Then build
the top site's filler and test it on local copies of its form, as the OpenCode runner
was tested.

## Collect jobs straight from chosen companies' job boards

**Today:** jobs come only from LinkedIn alert emails and jobfound.org. LinkedIn emails
only some jobs, often late, with few details, so each LinkedIn page is opened and its
details read off the page (slow, fragile, and visible to LinkedIn).

**Change:** keep a list of companies in `personal/`. For those on Greenhouse, Lever or
Ashby, read the free public list of open jobs each site publishes, and add new jobs as
a third source through `sources/store.insert_candidates` (its duplicate check already
merges a job seen on both LinkedIn and a company board).

**Gain:** every opening at those companies the day it is posted, with full details and
the real application link; no extraction step and no LinkedIn visits for these jobs.

**Cost:** the company list must be kept up by hand; Workday and custom career pages are
harder and left out at first.

## Give a long form that is still moving more steps

**Today:** the OpenCode runner gives each job a fixed step budget (80 first try, 50 retry,
100 after a budget stop) plus two one-time allowances from the tool server: account setup
and a long form (40+ controls). A wizard that is still making progress can still run out
at the end: Wingtip 1594 (Avature) set 17 fields and attached its files on two pages, then
ran out at 80/80 five answers into the last page.

**Change:** port the rule the removed Hermes loop had. Once at least 3 fields not set
before were set within the last 20 steps and 10 or fewer steps are left, add 25 steps and
360 seconds, once per job. The tool server already knows which `set_field` calls set a new
field, so it can publish a `progress_extra` flag in its state file, and `run_once` can add
it through `opencode_driver.allowance` like the long-form lift. One field re-set in a loop
must never qualify.

**Gain:** long forms that are working are not cut off a few answers from the end.

**Cost:** a little more usage on a job that was moving anyway; a test in the style of
`scripts/test_long_form_listing.py`.

## Get past captcha walls on job sites (hCaptcha on jobs.lever.co and others)

**Today:** a captcha wall ends the job before an application is attempted. jobs.lever.co
shows hCaptcha to every visitor, so 3 Lever jobs parked as `captcha_wall` with no attempt
spent (Aledade, Innovative Solutions, Magnet Forensics). jobo never solves a captcha and
never retries past one.

**Change:** decide a policy for captcha walls and build the chosen one: hand the challenge
to Gaurav when he is at the machine (open the site in jobo's browser, wait for his go, then
continue), or make challenges rarer (signed-in jobo profile / longer-lived cookies), or
pause the site like Rippling. A paid solving service is possible too, but the challenge is
on the employer's own application page, so check the site's terms first.

**Gain:** those jobs become applyable instead of dead ends, without losing an attempt.

**Cost:** a handoff needs Gaurav at the keyboard; a paid solver costs money and may break
site terms; a paused site means no applications there.

**First step:** count which sites and captcha providers block the most jobs
(`module4/captcha_walls.py`, `jobs.module4_outcome LIKE 'captcha_wall%'`), and test whether
jobo's signed-in profile on the Linux machine still gets the Lever hCaptcha.
