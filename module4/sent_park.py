"""Jobs that may already have been sent: park them, charge nothing, replay nothing.

When the model account runs out of usage in the middle of a job (provider.quota,
module4/opencode_driver.py) after the agent had clicked, pressed a key, used the slider
or uploaded, the application may or may not have gone out: the run never got to say.
Running the job again could send a second application to a real employer, so the job is
parked instead:

  * module4_last_status becomes 'may_have_been_sent: <detail>' and no attempt is
    charged; should_apply stays 1;
  * the apply queue skips it (`--job-id` / `--force` still reach it, which is how a
    person re-runs it after checking the employer's confirmation email or portal);
  * `jobo apply --plan` lists it as parked, with the detail (also with --job-id/--force, where
    the row says it runs only because it was named);
  * `jobo run-report` files it under needs_g (a person decides);
  * it is on the needs-you list (module4/needs_you.py): `jobo needs answer JOB yes` marks it applied,
    `... no` queues it once more.

The OpenCode runner's usual quota handling (switch to the fallback model, stop the stage
when both are out) is unchanged; this only decides what happens to the job it was on.
"""

from __future__ import annotations

STATUS_PREFIX = "may_have_been_sent:"


def status_for(detail: str) -> str:
    """module4_last_status for a parked job: 'may_have_been_sent: <detail>'."""
    return f"{STATUS_PREFIX} {detail}"[:600]


def is_parked(last_status: str | None) -> bool:
    return (last_status or "").strip().startswith(STATUS_PREFIX)
