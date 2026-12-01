# Spec: `iap service`, run the IAP server as a systemd user service

## Why
- `iap start` launches Odoo 19.4 + iap-apps in the background (`Popen(start_new_session=True)`), with a pid file and log in `~/.local/state/iap/`.
- It doesn't survive a reboot, nothing restarts it after a crash, and it depends on the shell environment that ran `iap start`, AI keys included.
- The AI Showroom demo depends on it (`ai.endpoint = http://localhost:8086`), so it should be always on.

## Goal
`iap service install` makes it a **systemd user service** (Linux). macOS launchd is optional and can come later: say "not supported yet" there. The existing commands keep working and become service-aware.

## New commands
- `iap run`: runs the server **in the foreground** (no pid file, no detaching), with the same command line `_start()` builds today (first-run `-i odoo_ai`, `--update` → `-u odoo_ai`, `ODOO_AI_TEST_MODE=1`). The service's `ExecStart` uses this. Factor the command building out of `_start()` so `start` and `run` share it.
- `iap service install [--replace] [--dev] [--no-enable]`:
  1. checks the requirements, as `_start()` does: paths, port free, keys;
  2. writes `~/.config/iap/env` (mode 600) from the **current environment** values of the keys the service needs (`OPENAI_API_KEY`, the Gemini/Vertex service account), **never printing values**. It refuses to overwrite without `--force-env`;
  3. writes `~/.config/systemd/user/iap.service`;
  4. `systemctl --user daemon-reload`, then `enable --now` (unless `--no-enable`);
  5. waits for `_healthy()` as `start` does, and prints the status.
  - If an old background instance from `iap start` is running (pid file), it refuses unless `--replace`, which stops it first (reusing `_stop()`) and then starts the service. Tell the user calls will fail for a few seconds.
- `iap service uninstall`: `disable --now`, removes the unit (keeps `~/.config/iap/env` unless `--purge`).
- `iap service status`: `systemctl --user is-enabled/is-active`, plus the existing health and status table.

## Changes to existing commands
- `start`, `stop`, `restart`: if the service is installed, delegate to `systemctl --user start/stop/restart iap` (and say so). Otherwise keep today's background behaviour.
- **Plain `iap` (no subcommand, which today means `start`), and `iap start`, must never spawn a second, non-service copy when the service is installed.**
  - If the service is installed and active: just show the status ("running as a service").
  - If it's installed but stopped: `systemctl --user start iap`.
  - Only when the service is **not** installed: today's background start.
  - Add a test for each of the three cases.
- **The reverse guard:** `iap service install` refuses while a background instance from the pid file is running, unless `--replace`. A background `iap start` refuses if the service is active. (Today the port check already blocks a double start, but with a confusing "port in use" message; replace it with a clear "already running as a service" message.)
- `status`: show the "mode" (service or background) and, for the service, enabled/active plus uptime.
- `logs [-f]`: in service mode, read the same log file. Keep the log file via `StandardOutput=append:%h/.local/state/iap/iap.log` and `StandardError=inherit`, so `logs` works unchanged. Mention `journalctl --user -u iap` in the help.
- `connect`: unchanged.

## The unit file (generated)
```
[Unit]
Description=Local Odoo AI IAP service (iap-apps on Odoo 19.4)
After=network-online.target

[Service]
Type=simple
WorkingDirectory=<IAP_ODOO_DIR>
EnvironmentFile=%h/.config/iap/env
Environment=IAP_ODOO_DIR=… IAP_APPS_DIR=… IAP_PYTHON=… IAP_PORT=… IAP_DB=… IAP_WORKERS=… IAP_LIMIT_TIME_REAL=… IAP_LIMIT_TIME_CPU=…
ExecStart=<absolute path to the installed iap executable> run
Restart=always
RestartSec=3
TimeoutStopSec=30
KillMode=control-group
StandardOutput=append:%h/.local/state/iap/iap.log
StandardError=inherit

[Install]
WantedBy=default.target
```
- Resolve the `iap` executable path at install time (`shutil.which("iap")` or `sys.argv[0]`), and `uv`'s path too. A user service's `PATH` is minimal, so either put absolute paths in the unit or set `Environment=PATH=…` with the current PATH's relevant parts.
- Write the configuration env vars that are set at install time into the unit, so the service uses the same paths and port.

## Server command adjustments (both `start` and `run`)
- `--http-interface 127.0.0.1`, so it's localhost only (it's already reached via localhost).
- **Workers and time limits:** `--workers=$IAP_WORKERS` (default 4), `--limit-time-real=$IAP_LIMIT_TIME_REAL` (default 300) and `--limit-time-cpu=$IAP_LIMIT_TIME_CPU` (default 120). Memory limits and `--max-cron-threads` keep Odoo's defaults.
- **The gevent/longpolling port:** with `--workers`, Odoo also opens 8072, which clashes with any other local Odoo using workers. Add `--gevent-port` from a new `IAP_GEVENT_PORT`, default `IAP_PORT + 1` (8087).
- `--dev=all`: keep it for `iap start` as today (developer convenience). For the **service**, default to **no** `--dev` (auto-reload can restart it in the middle of a live call), with `iap service install --dev` to keep it.

## Secrets
- The Vertex/Gemini **service-account JSON is multi-line**, so it doesn't fit cleanly in a systemd `EnvironmentFile`.
- Support a file path: `GEAP_SERVICE_ACCOUNT_FILE=~/.config/iap/gcp-sa.json` (mode 600). `iap run` reads it and puts its content into `GEAP_SERVICE_ACCOUNT` for the child process only. `service install` writes that file from the current `GEAP_SERVICE_ACCOUNT` value (no printing) and references it from the env file.
- Never log or print key values. The "missing keys" warning prints names only.

## Boot without login
- User services only start at boot if lingering is enabled.
- `service install` checks `loginctl show-user $USER -p Linger`. If it's `no`, print the one-line hint `sudo loginctl enable-linger $USER`. Don't run sudo.

## Tests
- Unit-test the pure parts with pytest:
  - unit-file rendering (paths, port, gevent port, `--dev` on and off, env vars);
  - env-file writing (mode 600, no overwrite without `--force-env`, values never in stdout);
  - service-mode detection.
- Mock `subprocess` for the `systemctl` calls.
- Never call the real `systemctl` in tests.

## README
- A "Run it as a service" section: install, status, logs, uninstall, linger.
- Note that `iap start` remains the quick, non-persistent way.
