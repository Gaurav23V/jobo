"""`jobo passwords import`: move the old job-site passwords from secrets.json into Bitwarden.

Job-site passwords now live only in Bitwarden (module4/bitwarden.py); jobo ignores the old
`account_password` / `site_passwords` keys in secrets.json. This command copies them over once:

  * `account_password`      -> the standard item (named JOBO_BW_STANDARD_ITEM), if there is none yet;
  * `site_passwords{host}`  -> one login item per host (username = the candidate email), unless
                               Bitwarden already has an item with that exact host.

Everything is read and written in jobo's Bitwarden folder only (JOBO_BW_FOLDER, default "jobo"): an item with
the same host outside that folder does not count as existing (jobo could not use it), while an ARCHIVED item
in the folder does (bw hides archived items, and a second item would only confuse; without Bitwarden Premium bw cannot
list archived items at all, so there such an item is not seen and a duplicate is created). The folder is created
by `--yes` when the first item is saved; a dry run never creates it.

The default is a DRY RUN: it prints which items it would create or skip and writes nothing. `--yes`
writes. Output names hosts and the standard item's name only: never a password, its length or a hint.
Running it again changes nothing (everything exists, so everything is skipped).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

from module4 import bitwarden
from policy import personal

CREATE, SKIP = "create", "skip"


@dataclass(frozen=True)
class Step:
    action: str  # create | skip
    kind: str  # standard | site
    label: str  # the standard item's name, or the host (never a secret)
    archived: bool = False  # skipped because the existing item is archived


def plan(client: bitwarden.Client, standard_password: str, sites: dict[str, str]) -> list[Step]:
    """What the import would do. Raises BitwardenUnavailable when the vault cannot be read."""
    steps: list[Step] = []
    if standard_password:
        steps.append(_step("standard", client.standard_name, bool(client.standard_logins()),
                           lambda: bool(client.standard_logins(archived=True))))
    for host in sorted(sites):
        steps.append(_step("site", host, bool(client.site_logins(host)),
                           lambda host=host: bool(client.site_logins(host, archived=True))))
    return steps


def _step(kind: str, label: str, exists: bool, archived_exists: Callable[[], bool]) -> Step:
    if exists:
        return Step(SKIP, kind, label)
    if archived_exists():
        return Step(SKIP, kind, label, archived=True)
    return Step(CREATE, kind, label)


def run(yes: bool = False, *, client: bitwarden.Client | None = None, echo: Callable[[str], None] = print) -> int:
    """Print the plan, write it when `yes`. Returns the process exit code (0 ok, 1 failure)."""
    standard_password, sites = personal.legacy_secret_passwords()
    if not standard_password and not sites:
        echo("Nothing to import: secrets.json holds no old job-site passwords.")
        return 0
    client = client or bitwarden.Client()
    try:
        steps = plan(client, standard_password, sites)
    except bitwarden.BitwardenUnavailable as e:
        echo(f"Cannot import: {e.reason}.")
        return 1

    for step in steps:
        if step.action == SKIP:
            echo(f"skip (exists, archived): {step.label}" if step.archived else f"skip (exists): {step.label}")
        elif not yes:
            echo(f"would create: {step.label}")
    todo = [s for s in steps if s.action == CREATE]
    skipped = len(steps) - len(todo)
    echo(f"{len(todo)} to create, {skipped} already in Bitwarden.")
    if not yes:
        if todo:
            echo("Dry run: nothing was written. Run `jobo passwords import --yes` to write.")
        return 0
    if not todo:
        echo("Nothing to write.")
        return 0

    note = f"imported by jobo from secrets.json on {date.today().isoformat()}"
    email = personal.email()
    created = failed = 0
    for step in todo:
        try:
            if step.kind == "standard":
                client.create_standard(standard_password, f"{note}; the one password jobo uses for job-site accounts it creates")
            else:
                client.create_login(step.label, email, sites[step.label], note)
        except bitwarden.BitwardenUnavailable as e:
            failed += 1
            echo(f"failed: {step.label} ({e.reason})")
            if e.reason != bitwarden.SAVE_FAILED:  # locked / not answering: the rest would fail the same way
                break
            continue
        created += 1
        echo(f"created: {step.label}")
    echo(f"Created {created} item(s) in Bitwarden" + (f", {failed} failed." if failed else "."))
    if created:
        echo("secrets.json still holds the old passwords. jobo now ignores them: once you have checked "
             "Bitwarden, you can delete account_password and site_passwords from secrets.json.")
    return 1 if failed else 0
