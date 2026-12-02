# iap

`iap` is a script that runs iap-apps on Odoo 19.4, and points your local Odoo at it.

Extra sparkles:
- Tells you when your local IAP code is stale
- Shows the IAP logs
- Runs in the background (not attached to a terminal)

![iap start, then iap connect --all](docs/demo.gif)

```mermaid
flowchart LR
    base["Odoo 19.4"] --> iap{{"iap"}}
    apps["iap-apps"] --> iap
    iap --> odoo["your local Odoo"]
```

## Install

```bash
uv tool install git+https://github.com/nd-dew/iap
```

## Usage

```bash
iap doctor          # check the setup; says how to fix anything missing
iap start           # start the local IAP service
iap connect --all   # point your local Odoo databases at it
iap logs -f         # watch it work
```

`iap start` is the quick way: it runs in the background, but doesn't survive a
reboot or a crash. To keep it always on, [run it as a service](#run-it-as-a-service).

See `iap --help` for the rest.

## Run it as a service

On Linux, `iap` can run the IAP as a systemd user service: it starts at login (or at
boot, see below) and restarts after a crash.

```bash
iap service install   # write the unit, enable and start it
iap service status    # enabled / active, plus the usual status
iap logs -f           # same log file; `journalctl --user -u iap` works too
iap service uninstall # stop and remove it (--purge also deletes the saved keys)
```

- Your keys are copied once from the environment to `~/.config/iap/env` (and
  `gcp-sa.json`), mode 600. They are never printed. `--force-env` rewrites them.
- If `iap start` is already running, use `iap service install --replace`. Calls fail
  for a few seconds.
- Once installed, `iap start`, `stop`, `restart` and `status` go through systemd, and
  `iap start` never launches a second copy. `iap restart -u` also updates `odoo_ai`.
- The service runs without `--dev` (auto-reload could restart it mid-call). Use
  `iap service install --dev` to keep it.
- To start at boot without logging in: `sudo loginctl enable-linger $USER`
  (`install` prints this hint when needed).

## How it works

The IAP service is just an Odoo module from iap-apps. `iap start` runs it on its own
Odoo 19.4 server in the background. It uses your own AI keys (`OPENAI_API_KEY`,
`GEAP_SERVICE_ACCOUNT`), and skips credit checks.

`iap connect` tells your local databases to send their AI requests to this server
instead of Odoo's.

## Assumptions

`iap` doesn't set anything up for you, but it tells you what's missing and how to
get it: run `iap doctor`. `iap start` runs the same checks first, and stops with the
fix if the server couldn't start. It expects:

- **Linux or macOS**, with `uv`, `git` and `psql` installed
- **A local PostgreSQL** you can use without a password (like a normal Odoo dev setup)
- **Odoo 19.4** in `~/repos/Odoo/wt/saas-19.4/odoo`, with a ready Python venv in
  `~/repos/Odoo/wt/saas-19.4/.venv` (the [odoo-wt](https://github.com/nd-dew/odoo-wt) layout).
  Any Python with Odoo's packages works, made with uv, pip or Ubuntu's apt packages
  (`setup/debinstall.sh`): point `IAP_PYTHON` at it
- **iap-apps** cloned in `~/repos/iap-apps`, on the `saas-19.4` branch (private repo, needs access)
- **Your AI keys** in the environment: `OPENAI_API_KEY` and `GEAP_SERVICE_ACCOUNT`
- **Port 8086** free

Different paths or port? See [Configuration](#configuration).

## Configuration

All optional, via environment variables:

| Variable | Default |
| --- | --- |
| `IAP_ODOO_DIR` | `~/repos/Odoo/wt/saas-19.4` (Odoo the service runs on: `odoo/`, and `enterprise/` if present, which is optional) |
| `IAP_APPS_DIR` | `~/repos/iap-apps` |
| `IAP_PYTHON` | `$IAP_ODOO_DIR/.venv/bin/python` |
| `IAP_PORT` | `8086` |
| `IAP_GEVENT_PORT` | `IAP_PORT + 1` (Odoo's longpolling port) |
| `IAP_DB` | `iap` |
| `IAP_WORKERS` | `4` (Odoo HTTP workers, so a slow request doesn't block the others; an integer >= 1, else the default) |
| `IAP_LIMIT_TIME_REAL` | `300` (seconds of wall clock per request, enough for slow embedding batches) |
| `IAP_LIMIT_TIME_CPU` | `120` (seconds of CPU per request) |

Odoo's memory limits per worker and its cron workers (`--max-cron-threads`, 2) keep their defaults.
`iap status` shows the running server's workers and time limits, and flags a pending change
until the next `iap restart`. `iap service install` copies these variables into the unit when they're set.

State (pid file, log) lives in `~/.local/state/iap/`. The service's keys live in `~/.config/iap/`.
`iap_ai`'s own Python requirements are layered on top of the Odoo venv for each run,
so that venv is never modified.

## Tests

```bash
uv run pytest
# a fresh Ubuntu user following `iap doctor` until the IAP runs (CI runs both)
docker run --rm -v "$PWD:/src:ro" ubuntu:24.04 /src/tests/e2e/fresh_ubuntu.sh uv-venv
docker run --rm -v "$PWD:/src:ro" ubuntu:24.04 /src/tests/e2e/fresh_ubuntu.sh apt-python
```
