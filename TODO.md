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
