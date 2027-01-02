# Running jobo twice a day on Linux (systemd user units)

`scripts/systemd/` holds the units the Linux machine runs: the full pipeline at 10:00 and
22:00 IST, and — because the timer is `Persistent=true` — one catch-up run after boot when
the machine was off at a scheduled time.

| Unit | What it does |
|------|--------------|
| `jobo.timer` | fires `jobo.service` on `*-*-* 10,22:00:00 Asia/Kolkata`, catch-up on boot |
| `jobo.service` | oneshot: waits for the network (DNS + HTTPS, up to 10 min), then `scripts/daily_pipeline.sh` on a private X display, 8 h cap |
| `jobo-xvfb.service` | `Xvfb :99` (1920x1080x24) for the headed browsers; `StopWhenUnneeded=yes`, so it only lives while something needs it |
| `jobo-browser.service` | optional: keeps jobo's one apply browser running between runs, so its sign-ins stay warm and other tools can use it |

Install (adjust the repo path in `jobo.service` if the checkout is elsewhere; `%h` is your
home directory):

```bash
mkdir -p ~/.config/systemd/user
cp scripts/systemd/jobo-xvfb.service scripts/systemd/jobo-browser.service scripts/systemd/jobo.service scripts/systemd/jobo.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now jobo.timer
```

To keep the browser running on its own, put this in `.env`. jobo then starts the unit when
the browser is not there, instead of starting a browser that stops with the run:

```bash
JOBO_BROWSER_LAUNCH_CMD="systemctl --user restart jobo-browser.service"
```

Turn the schedule off and on again:

```bash
systemctl --user disable --now jobo.timer      # stop automatic runs
systemctl --user enable --now jobo.timer       # resume
systemctl --user list-timers jobo.timer        # next/last fire
journalctl --user -u jobo.service -n 50        # service log
```

Why the units look like this:

- **`DISPLAY=:99`** — the apply browser is headed; `scripts/daily_pipeline.sh` on Linux only
  fills `DISPLAY`/`XAUTHORITY` itself when `DISPLAY` is empty, so the unit's value survives.
- **`JOBO_GMAIL_INTERACTIVE=0`** — an unattended run must never wait on the interactive
  Gmail OAuth flow; a missing/unrefreshable token becomes a clear error instead of a hang.
- **network wait** — a boot-time catch-up can start before DNS is ready; the `ExecStartPre`
  loop retries `https://www.google.com/generate_204` and `getent hosts oauth2.googleapis.com`
  for up to 10 minutes.
- **`PATH`** — `~/.local/bin` holds user-space `pandoc`, the TinyTeX `pdflatex` symlinks and
  `bw`; `~/.TinyTeX/bin/x86_64-linux` is added too.

What lives outside git and must be set up once per machine (never commit):

- `personal/` (private repo `jobo-personal`), `credentials/` (Gmail OAuth), `data/` (jobs.db)
- `.env` — `JOBO_CHROME_BIN=/usr/lib/chromium/chromium` (Omarchy's `/usr/bin/chromium`
  wrapper forces Wayland), `JOBO_RUN_HOURS=10,22`
- `~/.hermes/.env` — `OPENKODO_API_KEY` (jobo seeds it into OpenCode's credential store)
- `~/.config/jobo/bw_session` — Bitwarden CLI session (`bw unlock --raw > …`, mode 600)
- `~/jobo-linkedin-profile` — the Chromium profile signed in to LinkedIn

Check a machine with `uv run jobo doctor` (expect `0 MISSING`; cron and a data-backup repo
are optional).
