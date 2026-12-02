"""Run the Odoo AI IAP service (iap-apps/iap_ai) locally.

`iap` with no arguments starts the service, or shows its status if it is
already running. Dev databases are pointed at it with
`iap connect <db>`, which sets their `ai.endpoint` parameter.

`iap service install` runs it as a systemd user service instead (Linux): it
survives reboots and crashes, and start/stop/restart/status then go through
systemd. `iap run` is the foreground command that unit executes.
"""
import getpass
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass
from pathlib import Path

import typer
from rich.console import Console, Group
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table

HOME = Path.home()
# The IAP service runs on its own Odoo version, independent of the client worktrees
ODOO_DIR = Path(os.getenv("IAP_ODOO_DIR", HOME / "repos/Odoo/wt/saas-19.4"))
APPS_DIR = Path(os.getenv("IAP_APPS_DIR", HOME / "repos/iap-apps"))
PYTHON = Path(os.getenv("IAP_PYTHON", ODOO_DIR / ".venv/bin/python"))
PORT = int(os.getenv("IAP_PORT", "8086"))
GEVENT_PORT = int(os.getenv("IAP_GEVENT_PORT", PORT + 1))  # Odoo's longpolling port, with --workers
DB = os.getenv("IAP_DB", "iap")


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    """An integer setting from the environment; unset, invalid or below ``minimum`` gives ``default``."""
    try:
        value = int(os.environ[name])
    except (KeyError, ValueError):
        return default
    return value if value >= minimum else default


# HTTP workers: several, so slow requests (embedding batches of ~30 s) don't queue the
# showroom call starts behind them. Odoo's memory limits per worker stay at their defaults.
WORKERS = _env_int("IAP_WORKERS", 4)
LIMIT_TIME_REAL = _env_int("IAP_LIMIT_TIME_REAL", 300)  # seconds, wall clock per request
LIMIT_TIME_CPU = _env_int("IAP_LIMIT_TIME_CPU", 120)  # seconds, CPU per request
STATE_DIR = Path(os.getenv("XDG_STATE_HOME", HOME / ".local/state")) / "iap"
PID_FILE = STATE_DIR / "iap.pid"
LOG_FILE = STATE_DIR / "iap.log"
HEADS_FILE = STATE_DIR / "heads"  # commit of each repo when the service started
UPDATE_ONCE = STATE_DIR / "update-once"  # makes the next `iap run` update odoo_ai (systemd can't pass -u)
CONFIG_HOME = Path(os.getenv("XDG_CONFIG_HOME", HOME / ".config"))
CONFIG_DIR = CONFIG_HOME / "iap"  # secrets for the service
ENV_FILE = CONFIG_DIR / "env"
SA_FILE = CONFIG_DIR / "gcp-sa.json"
UNIT_FILE = CONFIG_HOME / "systemd/user/iap.service"
ENDPOINT = f"http://localhost:{PORT}"
REPOS = {
    name: path
    for name, path in (("odoo", ODOO_DIR / "odoo"), ("enterprise", ODOO_DIR / "enterprise"), ("iap-apps", APPS_DIR))
    if path.is_dir()
}
# Provider credentials read by iap_ai: OpenAI, and the Vertex / Gemini Enterprise service account
API_KEYS = ("OPENAI_API_KEY", "GEAP_SERVICE_ACCOUNT")
START_TIMEOUT = 90
FIRST_RUN_TIMEOUT = 300  # creating the database and installing odoo_ai takes ~1.5 min on a laptop
# Configuration variables copied into the unit when they are set at install time
CONFIG_VARS = (
    "IAP_ODOO_DIR", "IAP_APPS_DIR", "IAP_PYTHON", "IAP_PORT", "IAP_GEVENT_PORT", "IAP_DB",
    "IAP_WORKERS", "IAP_LIMIT_TIME_REAL", "IAP_LIMIT_TIME_CPU",
)

app = typer.Typer(
    help="Run the Odoo AI IAP service locally.",
    no_args_is_help=False,
    add_completion=False,
)
service_app = typer.Typer(help="Run the IAP as a systemd user service (Linux).", no_args_is_help=True)
app.add_typer(service_app, name="service")
console = Console()


# ---------------------------------------------------------------------------
# process state
# ---------------------------------------------------------------------------

def _read_pid() -> int | None:
    try:
        pid = int(PID_FILE.read_text().strip())
    except (FileNotFoundError, ValueError):
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        PID_FILE.unlink(missing_ok=True)
        return None
    except PermissionError:
        pass
    return pid


def _port_in_use(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _port_open() -> bool:
    return _port_in_use(PORT)


def _healthy() -> bool:
    try:
        with urllib.request.urlopen(f"{ENDPOINT}/web/health", timeout=2) as r:
            return r.status == 200
    except OSError:
        return False


def _uptime(pid: int) -> str:
    res = subprocess.run(["ps", "-o", "etime=", "-p", str(pid)], capture_output=True, text=True)
    return res.stdout.strip() or "?"


def _db_exists(name: str) -> bool:
    res = subprocess.run(
        ["psql", "-d", "postgres", "-Atc", f"SELECT 1 FROM pg_database WHERE datname = '{name}'"],
        capture_output=True, text=True,
    )
    return res.stdout.strip() == "1"


def _git(path: Path, *args: str) -> str | None:
    res = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True)
    return res.stdout.strip() if res.returncode == 0 else None


def _ago(seconds: float) -> str:
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{int(seconds // size)}{unit} ago"
    return "just now"


def _repo_state(path: Path) -> str:
    """Branch, and how it compares to its upstream as of the last fetch."""
    branch = _git(path, "branch", "--show-current") or "?"
    upstream = _git(path, "rev-parse", "--abbrev-ref", "@{u}")
    if not upstream:
        return f"{branch}  [dim](no upstream)[/]"
    ahead, behind = map(int, (_git(path, "rev-list", "--left-right", "--count", "HEAD...@{u}") or "0 0").split())
    if behind:
        state = f"[yellow]{behind} behind {upstream}[/]"
    else:
        state = f"[green]up to date with {upstream}[/]"
    if ahead:
        state += f", [cyan]{ahead} local commit{'s' * (ahead > 1)}[/]"
    if _git(path, "status", "--porcelain", "--untracked-files=no"):
        state += ", [cyan]uncommitted changes[/]"
    fetch_head = _git(path, "rev-parse", "--path-format=absolute", "--git-path", "FETCH_HEAD")
    try:
        fetched = f"fetched {_ago(time.time() - Path(fetch_head).stat().st_mtime)}"
    except (TypeError, OSError):
        fetched = "never fetched"
    return f"{state}  [dim]({fetched})[/]"


def _fetch(paths: list[Path]) -> None:
    """Fetch only the upstream branch of each repo, in parallel."""
    procs = []
    for path in paths:
        upstream = _git(path, "rev-parse", "--abbrev-ref", "@{u}")
        if upstream:
            remote, _, branch = upstream.partition("/")
            procs.append((path, subprocess.Popen(
                ["git", "-C", str(path), "fetch", "--quiet", remote, branch],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            )))
    with console.status("[bold]fetching upstream ..."):
        for path, proc in procs:
            if proc.wait():
                console.print(f"[red]fetch failed in {path}:[/] {proc.stderr.read().strip()}")


def _tail(n: int) -> list[str]:
    try:
        with LOG_FILE.open(errors="replace") as f:
            return list(deque(f, maxlen=n))
    except FileNotFoundError:
        return []


# ---------------------------------------------------------------------------
# display
# ---------------------------------------------------------------------------

def _style_line(line: str) -> str:
    line = line.rstrip("\n").replace("[", r"\[")
    for level, style in ((" ERROR ", "red"), (" CRITICAL ", "bold red"), (" WARNING ", "yellow")):
        if level in line:
            return f"[{style}]{line}[/]"
    return f"[dim]{line}[/]" if " INFO " in line else line


def _show_logs(n: int) -> None:
    lines = _tail(n)
    if lines:
        console.print(Panel("\n".join(_style_line(l) for l in lines), title=f"last {len(lines)} log lines", title_align="left", border_style="dim"))


def _client_rows(limit: int = 5) -> Group | str:
    """Databases in use (a server is running on them) or that recently sent requests to the IAP."""
    running = _running_databases()
    recent = {name: age for _, name, _, age in _clients(limit)}
    names = [*running, *(n for n in recent if n not in running)]
    if not names:
        return "[dim]no Odoo server running, and no requests yet[/]"
    t = Table(box=None, padding=(0, 2, 0, 0), header_style="dim", show_edge=False)
    # Only the name gives way on narrow terminals; ~50 columns go to the panel and the other columns
    t.add_column("database", no_wrap=True, overflow="ellipsis", max_width=max(8, console.width - 50))
    t.add_column("server", no_wrap=True, min_width=7)
    t.add_column("AI requests to", no_wrap=True, min_width=16)
    t.add_column("last IAP request", no_wrap=True, min_width=16)
    elsewhere = []
    for name in names:
        info = _ai_info(name)
        if info is None:
            target = "[dim]no ai module[/]"
        elif info[0] == ENDPOINT:
            target = "[green]this IAP[/]"
        else:
            target = f"[yellow]{urllib.parse.urlsplit(info[0]).netloc or 'Odoo (public)'}[/]"
            elsewhere.append(name)
        age = recent.get(name)
        t.add_row(
            name,
            "running" if name in running else "[dim]stopped[/]",
            target,
            _ago(age) if age is not None else "[dim]never[/]",
        )
    hints = [f"[yellow]point it here: iap connect {name}[/]" for name in elsewhere]
    return Group(t, *hints, "[dim]all local databases: iap dbs[/]")


def _grid() -> Table:
    t = Table.grid(padding=(0, 2))
    t.add_column(style="bold", min_width=10)  # same label width in every section
    t.add_column()
    return t


def _section(title: str) -> Group:
    return Group("", Rule(f"[dim]{title}[/]", align="left", style="dim"))


def _stale_hint(name: str, path: Path, heads: dict[str, str], since: float) -> str | None:
    """What changed in a repo since the service started, and how to load it; None if nothing did."""
    if name == "iap-apps":
        # Small enough to scan: the addon folders the service actually loads
        changed = sorted(
            f for d in (APPS_DIR / "iap_ai", APPS_DIR / "iap_common") if d.is_dir() for f in d.rglob("*")
            if f.suffix in (".py", ".xml", ".csv") and "__pycache__" not in f.parts and f.stat().st_mtime > since
        )
        if not changed:
            return None
        # Python is reloaded by a restart; data files and manifests need a module update
        update = any(f.suffix != ".py" or f.name == "__manifest__.py" for f in changed)
        files = changed[0].name + (", …" if len(changed) > 1 else "")
        what = f"{len(changed)} file{'s' * (len(changed) > 1)} changed ({files})"
        return f"[yellow]⟳ {what}: iap restart{' -u' if update else ''}[/]"
    # Odoo itself is too big to scan; a different commit means a pull or branch switch
    if name in heads and _git(path, "rev-parse", "HEAD") != heads[name]:
        return "[yellow]⟳ checkout changed since start: iap restart[/]"
    return None


def _mode() -> str:
    if not _service_installed():
        return "background  [dim](iap service install: survive reboots and crashes)[/]" if _supported() else "background"
    enabled = "[green]enabled[/]" if _service_enabled() else "[yellow]disabled[/]"
    active = "[green]active[/]" if _service_active() else "[yellow]inactive[/]"
    return f"service  [dim](systemd user unit: {enabled}, {active})[/]"


def _current_pid() -> int | None:
    """Pid of the running server: systemd's main pid in service mode, else the pid file's."""
    return _service_pid() if _service_installed() else _read_pid()


def _running_flags(pid: int) -> dict[str, str]:
    """``--flag=value`` options of the running server's command line (Linux /proc), else {}."""
    try:
        args = Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace").split("\0")
    except OSError:
        return {}
    return dict(a[2:].split("=", 1) for a in args if a.startswith("--") and "=" in a)


def _limits_row(pid: int | None) -> str:
    """Workers and time limits: the running server's, and the configured ones if a restart would change them."""
    configured = {"workers": str(WORKERS), "limit-time-real": str(LIMIT_TIME_REAL), "limit-time-cpu": str(LIMIT_TIME_CPU)}

    def fmt(values: dict[str, str]) -> str:
        real, cpu = (f"{values[k]}s" if k in values else "Odoo's default" for k in ("limit-time-real", "limit-time-cpu"))
        return f"{values.get('workers', '?')}, limit-time-real {real}, limit-time-cpu {cpu}"

    running = _running_flags(pid) if pid else {}
    if not running:
        return fmt(configured)
    running = {k: running[k] for k in configured if k in running}
    if running == configured:
        return fmt(running)
    return f"{fmt(running)}  [yellow]⟳ configured {fmt(configured)}; restart to apply[/]"


def _show_status(pid: int | None) -> None:
    healthy = _healthy()
    if pid and healthy:
        state = "[bold green]● running[/]"
    elif pid:
        state = "[bold yellow]● starting / unhealthy[/]"
    elif _port_open():
        state = f"[bold yellow]● port {PORT} busy, not started by iap[/]"
    else:
        state = "[bold red]○ stopped[/]"

    hints = {}
    if pid and healthy:  # only meaningful while the server is up
        try:
            heads = dict(line.split() for line in HEADS_FILE.read_text().splitlines())
        except (FileNotFoundError, ValueError):
            heads = {}  # started by an older iap
        try:
            since = HEADS_FILE.stat().st_mtime  # written at launch, in both modes
            hints = {name: h for name, path in REPOS.items() if (h := _stale_hint(name, path, heads, since))}
        except OSError:
            pass
        if hints:
            state += "  [yellow]⟳ code changed since start[/]"

    service = _grid()
    service.add_row("state", state)
    service.add_row("mode", _mode())
    if pid:
        service.add_row("pid", f"{pid}  (up {_uptime(pid)})")
    service.add_row("endpoint", ENDPOINT)
    service.add_row("workers", _limits_row(pid))
    service.add_row("database", DB)
    service.add_row("log", str(LOG_FILE))
    code = _grid()
    for name, path in REPOS.items():
        code.add_row(name, "\n".join(filter(None, (str(path), _repo_state(path), hints.get(name)))))
    console.print(Panel(
        Group(service, _section("client databases"), _client_rows(), _section("code"), code),
        title="local IAP", title_align="left",
    ))


# ---------------------------------------------------------------------------
# systemd service helpers
# ---------------------------------------------------------------------------

def _systemd() -> bool:
    """Whether systemd runs this machine (sd_booted): not in most containers, nor in WSL without systemd."""
    return Path("/run/systemd/system").is_dir()


def _supported() -> bool:
    return platform.system() == "Linux" and _systemd()


def _systemctl(*args: str, check: bool = False) -> subprocess.CompletedProcess:
    """Run `systemctl --user`; with check, print the error and exit if it fails."""
    try:
        res = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True)
    except FileNotFoundError:  # no systemd (a container, WSL without systemd): no service mode
        res = subprocess.CompletedProcess(["systemctl"], 1, "", "systemctl isn't installed (no systemd on this machine).")
    if check and res.returncode:
        console.print(f"[red]systemctl --user {' '.join(args)} failed:[/] {res.stderr.strip()}")
        raise typer.Exit(1)
    return res


def _service_installed() -> bool:
    return _supported() and UNIT_FILE.exists()


def _service_active() -> bool:
    return _supported() and _systemctl("is-active", "--quiet", "iap").returncode == 0


def _service_enabled() -> bool:
    return _supported() and _systemctl("is-enabled", "--quiet", "iap").returncode == 0


def _service_pid() -> int | None:
    res = _systemctl("show", "-p", "MainPID", "--value", "iap")
    try:
        return int(res.stdout.strip()) or None
    except ValueError:
        return None


def _require_linux() -> None:
    if not _supported():
        why = "this machine has no systemd" if platform.system() == "Linux" else f"not supported yet on {platform.system()}"
        console.print(f"[yellow]iap service: {why}.[/] Use [bold]iap start[/] instead.")
        raise typer.Exit(1)


def _tilde(path: Path) -> str:
    try:
        return f"~/{path.relative_to(HOME)}"
    except ValueError:
        return str(path)


def _unit_value(value: str) -> str:
    """A value for an Environment= line: `%` is a systemd specifier, and spaces need quotes."""
    value = value.replace("%", "%%")
    if re.fullmatch(r"[^\s\"'\\]+", value):
        return value
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _unit_path() -> str:
    """PATH for the service: the dirs of the tools it needs (uv, psql, git), then the system ones."""
    dirs = [str(Path(exe).parent) for tool in ("uv", "psql", "git") if (exe := shutil.which(tool))]
    dirs += ["/usr/local/bin", "/usr/bin", "/bin"]
    return ":".join(dict.fromkeys(dirs))


def _render_unit(iap_exe: str, path: str, config_env: dict[str, str], dev: bool) -> str:
    """The systemd unit text. Pure: everything it needs is passed in."""
    env_lines = "".join(f"Environment={_unit_value(f'{k}={v}')}\n" for k, v in config_env.items())
    exec_start = f"{_unit_value(iap_exe)} run" + (" --dev" if dev else "")
    return (
        "[Unit]\n"
        "Description=Local Odoo AI IAP service (iap-apps on Odoo 19.4)\n"
        "After=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"WorkingDirectory={config_env.get('IAP_ODOO_DIR', ODOO_DIR)}\n"
        f"EnvironmentFile={_unit_value(str(ENV_FILE))}\n"
        f"Environment={_unit_value(f'PATH={path}')}\n"
        f"{env_lines}"
        f"ExecStart={exec_start}\n"
        "Restart=always\n"
        "RestartSec=3\n"
        "TimeoutStopSec=30\n"
        "KillMode=control-group\n"
        f"StandardOutput={_unit_value(f'append:{LOG_FILE}')}\n"
        "StandardError=inherit\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def _env_quote(value: str) -> str:
    """A value for a systemd EnvironmentFile line."""
    if re.fullmatch(r"[A-Za-z0-9_./:@+,=-]+", value):
        return value
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _write_secret(path: Path, text: str) -> None:
    """Write a file that is never readable by others, not even briefly."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        os.fchmod(f.fileno(), 0o600)  # also for a file that already existed
        f.write(text)


def _write_env_files(force: bool) -> None:
    """Write the service's secrets from the current environment; never prints a value."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    CONFIG_DIR.chmod(0o700)
    account = os.getenv("GEAP_SERVICE_ACCOUNT")
    sa_path = None
    if account:
        if SA_FILE.exists() and not force:
            console.print(f"keeping existing {_tilde(SA_FILE)} [dim](--force-env to rewrite)[/]")
        else:
            _write_secret(SA_FILE, account)
            console.print(f"wrote {_tilde(SA_FILE)} [dim](GEAP_SERVICE_ACCOUNT)[/]")
        sa_path = SA_FILE
    elif sa_file := os.getenv("GEAP_SERVICE_ACCOUNT_FILE"):
        sa_path = Path(sa_file).expanduser().resolve()

    if ENV_FILE.exists() and not force:
        console.print(f"keeping existing {_tilde(ENV_FILE)} [dim](--force-env to rewrite)[/]")
        return
    values = {
        "OPENAI_API_KEY": os.getenv("OPENAI_API_KEY"),
        "GEAP_SERVICE_ACCOUNT_FILE": str(sa_path) if sa_path else None,
    }
    values = {k: v for k, v in values.items() if v}
    _write_secret(ENV_FILE, "".join(f"{k}={_env_quote(v)}\n" for k, v in values.items()))
    console.print(f"wrote {_tilde(ENV_FILE)} [dim]({', '.join(values) or 'no keys set'})[/]")


def _linger_enabled() -> bool | None:
    res = subprocess.run(
        ["loginctl", "show-user", getpass.getuser(), "-p", "Linger", "--value"], capture_output=True, text=True,
    )
    return {"yes": True, "no": False}.get(res.stdout.strip())


# ---------------------------------------------------------------------------
# preflight: what the service needs, and how to get it
# ---------------------------------------------------------------------------

BRANCH = "saas-19.4"  # Odoo AI runs on this branch of Odoo and iap-apps
# A few of Odoo's own packages: if they import, the venv has Odoo's requirements
ODOO_IMPORTS = ("psycopg2", "werkzeug", "lxml", "PIL", "babel", "passlib", "gevent")


@dataclass
class Check:
    name: str
    status: str  # "ok", "warn" (works, with a caveat) or "fail" (the server can't start)
    message: str
    fix: str = ""


def _mac() -> bool:
    return platform.system() == "Darwin"


def _check_tools() -> list[Check]:
    hints = {
        "uv": "Install it: curl -LsSf https://astral.sh/uv/install.sh | sh",
        "git": "Install it: " + ("xcode-select --install" if _mac() else "sudo apt install git"),
        "psql": "Install the PostgreSQL client: "
                + ("brew install libpq && brew link --force libpq" if _mac() else "sudo apt install postgresql-client"),
    }
    missing = [Check(tool, "fail", f"`{tool}` isn't installed (or not on your PATH).", fix)
               for tool, fix in hints.items() if not shutil.which(tool)]
    return missing or [Check("tools", "ok", "uv, git and psql are installed.")]


def _pg_problem(stderr: str) -> tuple[str, str]:
    """(what is wrong, how to fix it) for a failed psql connection."""
    user = getpass.getuser()
    if m := re.search(r'role "([^"]+)" does not exist', stderr):
        role = m.group(1)
        create = f"createuser -U postgres --superuser {role}" if _mac() else f"sudo -u postgres createuser --superuser {role}"
        return f"PostgreSQL has no user named {role!r}.", f"Create it: {create}"
    if m := re.search(r'Peer authentication failed for user "([^"]+)"', stderr):
        return (f"PostgreSQL only lets you in as your login user ({user}), not {m.group(1)!r}.",
                f"Unset PGUSER, or set it to {user}.")
    if "password" in stderr:
        return ("PostgreSQL asks for a password.",
                "Put it in ~/.pgpass (https://www.postgresql.org/docs/current/libpq-pgpass.html), or export PGPASSWORD.")
    if any(s in stderr for s in ("could not connect", "Connection refused", "No such file or directory", "connection to server")):
        if _mac():
            return ("PostgreSQL isn't running, or not where psql looks for it.",
                    "Start it: brew services start postgresql@16  (not installed? brew install postgresql@16)")
        if not _pg_server_installed():
            return "The PostgreSQL server isn't installed.", "Install it: sudo apt install postgresql"
        start = "sudo systemctl start postgresql" if _systemd() else "sudo service postgresql start"
        return "PostgreSQL is installed but not running.", f"Start it: {start}"
    first = stderr.strip().splitlines()[0] if stderr.strip() else "unknown error"
    return f"Can't connect to PostgreSQL: {first}", f"Check that `psql -d postgres` works as {user}."


def _pg_server_installed() -> bool:
    """Linux: whether a PostgreSQL server is installed on this machine (Debian/Ubuntu or other layouts)."""
    return bool(shutil.which("postgres") or shutil.which("pg_ctlcluster") or list(Path("/usr/lib/postgresql").glob("*/bin/postgres")))


def _check_postgres() -> Check:
    if not shutil.which("psql"):
        return Check("PostgreSQL", "fail", "Can't check PostgreSQL without psql.", "Install psql first (see above).")
    try:
        res = subprocess.run(
            ["psql", "-d", "postgres", "-At", "-v", f"db={DB}"],
            input="SELECT current_user, rolcreatedb OR rolsuper, EXISTS (SELECT 1 FROM pg_database WHERE datname = :'db')"
                  " FROM pg_roles WHERE rolname = current_user",
            capture_output=True, text=True, timeout=10,
        )
    except subprocess.TimeoutExpired:
        return Check("PostgreSQL", "fail", "PostgreSQL doesn't answer (timed out after 10 s).",
                     "Check that `psql -d postgres` works.")
    if res.returncode != 0:
        return Check("PostgreSQL", "fail", *_pg_problem(res.stderr))
    user, can_create, has_db = (res.stdout.strip().split("|") + ["", "", ""])[:3]
    if has_db != "t" and can_create != "t":
        grant = f'ALTER ROLE "{user}" CREATEDB'
        cmd = f"psql -U postgres -c '{grant}'" if _mac() else f"sudo -u postgres psql -c '{grant}'"
        return Check("PostgreSQL", "fail", f"User {user!r} can't create the {DB!r} database the IAP needs.",
                     f"Allow it: {cmd}")
    return Check("PostgreSQL", "ok", f"Connected as {user}.")


def _branch_warning(path: Path) -> str | None:
    """Why the checkout at path doesn't look like saas-19.4, or None if it does."""
    if _git(path, "rev-parse", "HEAD") is None:
        return None  # not a git checkout (e.g. an archive): nothing to compare with
    if _git(path, "branch", "--show-current") == BRANCH:
        return None
    refs = (_git(path, "for-each-ref", "--format=%(refname)", f"refs/heads/{BRANCH}", f"refs/remotes/*/{BRANCH}") or "").split()
    if not refs:
        return f"has no {BRANCH} branch."
    # Commits in HEAD that saas-19.4 doesn't have: a few for a feature branch on top of it,
    # thousands for another Odoo version
    extra = min(int(_git(path, "rev-list", "--count", f"{ref}..HEAD") or 10**9) for ref in refs)
    if extra < 500:
        return None
    branch = _git(path, "branch", "--show-current") or "a detached HEAD"
    return f"is on {branch}, not {BRANCH}."


def _repo_check(name: str, path: Path, ok_message: str) -> Check:
    if warning := _branch_warning(path):
        return Check(name, "warn", f"{_tilde(path)} {warning} Odoo AI needs {BRANCH}.",
                     f"Switch: git -C {_tilde(path)} fetch origin {BRANCH} && git -C {_tilde(path)} checkout {BRANCH}")
    return Check(name, "ok", ok_message)


def _check_odoo() -> Check:
    if not (ODOO_DIR / "odoo/odoo-bin").exists():
        return Check(
            "Odoo", "fail", f"No Odoo checkout at {_tilde(ODOO_DIR / 'odoo')}.",
            f"Clone Odoo {BRANCH}: git clone -b {BRANCH} --single-branch --depth 1 https://github.com/odoo/odoo.git {_tilde(ODOO_DIR / 'odoo')}\n"
            "Or, if you already have one elsewhere, set IAP_ODOO_DIR to the folder that contains its odoo/ directory.",
        )
    return _repo_check("Odoo", ODOO_DIR / "odoo", f"{_tilde(ODOO_DIR / 'odoo')}")


def _check_python() -> Check:
    venv = PYTHON.parent.parent
    install = f"uv pip install --python {_tilde(PYTHON)} -r {_tilde(ODOO_DIR / 'odoo/requirements.txt')}"
    # python-ldap and psycopg2 build from source: they need a compiler and these headers
    system = ("brew install openldap libpq" if _mac()
              else "sudo apt install build-essential python3-dev libldap2-dev libsasl2-dev libpq-dev")
    if not PYTHON.exists():
        return Check(
            "Python", "fail", f"No Python for Odoo at {_tilde(PYTHON)}.",
            f"Create a venv with Odoo's requirements:\n  {system}\n  uv venv --python 3.12 {_tilde(venv)}\n  {install}\n"
            "Or set IAP_PYTHON to the python of a venv you already use for Odoo 19.",
        )
    try:
        res = subprocess.run([str(PYTHON), "-c", f"import {', '.join(ODOO_IMPORTS)}"],
                             capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return Check("Python", "warn", f"{_tilde(PYTHON)} took over 60 s to import Odoo's packages.")
    if res.returncode != 0:
        m = re.search(r"No module named '([^']+)'", res.stderr)
        what = f"(no {m.group(1)})" if m else f"({res.stderr.strip().splitlines()[-1] if res.stderr.strip() else 'import failed'})"
        return Check("Python", "fail", f"{_tilde(PYTHON)} is missing Odoo's Python packages {what}.",
                     f"Install them:\n  {system}\n  {install}")
    return Check("Python", "ok", _tilde(PYTHON))


def _check_apps() -> Check:
    clone = f"git clone -b {BRANCH} git@github.com:odoo/iap-apps.git {_tilde(APPS_DIR)}"
    if not APPS_DIR.is_dir():
        return Check(
            "iap-apps", "fail", f"iap-apps isn't cloned at {_tilde(APPS_DIR)}.",
            "It's a private repo: ask the IAP team for access to github.com/odoo/iap-apps, then:\n"
            f"  {clone}\nOr set IAP_APPS_DIR if it's cloned elsewhere.",
        )
    if not (APPS_DIR / "iap_ai").is_dir():
        return Check("iap-apps", "fail", f"{_tilde(APPS_DIR)} has no iap_ai folder (wrong branch?).",
                     f"Switch: git -C {_tilde(APPS_DIR)} fetch origin {BRANCH} && git -C {_tilde(APPS_DIR)} checkout {BRANCH}")
    return _repo_check("iap-apps", APPS_DIR, _tilde(APPS_DIR))


def _read_env_file() -> dict[str, str]:
    """The service's saved keys (~/.config/iap/env), unquoted."""
    try:
        text = ENV_FILE.read_text()
    except OSError:
        return {}
    values = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if not sep:
            continue
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = re.sub(r"\\(.)", r"\1", value[1:-1])
        values[key.strip()] = value
    return values


def _check_keys(env: dict[str, str], service: bool = False) -> list[Check]:
    """The AI provider keys in the server's environment. Missing keys only break that provider."""
    then = "\nThen save it for the service: iap service install --force-env" if service else ""
    ask = "Ask the Odoo AI team for a development"
    checks = []
    if env.get("OPENAI_API_KEY"):
        checks.append(Check("OpenAI key", "ok", "OPENAI_API_KEY is set."))
    else:
        checks.append(Check("OpenAI key", "warn", "OPENAI_API_KEY isn't set: OpenAI calls will fail.",
                            f"{ask} OpenAI key, then add to your shell profile: export OPENAI_API_KEY=...{then}"))
    account = env.get("GEAP_SERVICE_ACCOUNT")
    sa_file = env.get("GEAP_SERVICE_ACCOUNT_FILE")
    sa_fix = (f"{ask} Gemini Enterprise Agent Platform service account (a JSON file), then add to your shell profile:"
              f" export GEAP_SERVICE_ACCOUNT_FILE=/path/to/service-account.json{then}")
    if not account and sa_file:
        checks.append(Check("Gemini key", "warn", f"GEAP_SERVICE_ACCOUNT_FILE is {sa_file}, which can't be read: Gemini calls will fail.",
                            "Fix the path, or the file's permissions."))
    elif not account:
        checks.append(Check("Gemini key", "warn", "GEAP_SERVICE_ACCOUNT isn't set: Gemini calls will fail.", sa_fix))
    else:
        try:
            json.loads(account)
            checks.append(Check("Gemini key", "ok", "GEAP_SERVICE_ACCOUNT is set."))
        except ValueError:
            checks.append(Check("Gemini key", "warn", "GEAP_SERVICE_ACCOUNT isn't valid JSON: Gemini calls will fail.",
                                "It must be the service account's JSON content (or use GEAP_SERVICE_ACCOUNT_FILE=/path/to/file.json)."))
    return checks


def _check_ports() -> Check:
    if _current_pid() and _healthy():
        return Check("Ports", "ok", f"{PORT} and {GEVENT_PORT}, used by the running IAP.")
    busy = [p for p in (PORT, GEVENT_PORT) if _port_in_use(p)]
    if busy:
        return Check("Ports", "fail", f"Port {' and '.join(map(str, busy))} already in use by another program.",
                     "Stop that program, or pick other ports: export IAP_PORT=9086 (and IAP_GEVENT_PORT, default IAP_PORT + 1).")
    return Check("Ports", "ok", f"{PORT} and {GEVENT_PORT} are free.")


def _key_env(service: bool) -> dict[str, str]:
    """The keys the server will see: the service's saved file in service mode, else this shell's."""
    return _server_env(_read_env_file() if service else None)


def _checks(service: bool, ports: bool) -> list[Check]:
    tools = _check_tools()
    checks = [*tools, _check_postgres(), _check_odoo(), _check_python(), _check_apps(), *_check_keys(_key_env(service), service)]
    if ports:
        checks.append(_check_ports())
    return checks


ICONS = {"ok": "[green]✓[/]", "warn": "[yellow]![/]", "fail": "[red]✗[/]"}


def _print_checks(checks: list[Check]) -> None:
    for c in checks:
        console.print(f"{ICONS[c.status]} [bold]{c.name}[/]: {c.message}", highlight=False)
        if c.fix and c.status != "ok":
            for line in c.fix.splitlines():
                console.print(f"    [dim]→[/] {line}" if not line.startswith("  ") else f"      {line.strip()}", highlight=False)


def _preflight(service: bool = False) -> None:
    """Before starting: show what is wrong and how to fix it; exit if the server can't start."""
    checks = [c for c in _checks(service, ports=False) if c.status != "ok"]
    _print_checks(checks)
    if any(c.status == "fail" for c in checks):
        console.print("\nFix the above, then try again. [bold]iap doctor[/] re-checks everything.")
        raise typer.Exit(1)


def _explain_crash(lines: list[str]) -> str:
    """A plain-language hint for why the server exited, from its log."""
    text = "".join(lines)
    if m := re.search(r"No module named '([^']+)'", text):
        return (f"Odoo's Python is missing the {m.group(1)!r} package. Install Odoo's requirements:\n"
                f"  uv pip install --python {_tilde(PYTHON)} -r {_tilde(ODOO_DIR / 'odoo/requirements.txt')}")
    if "OperationalError" in text or "connection to server" in text:
        return "Odoo couldn't use PostgreSQL. Run [bold]iap doctor[/] to see why."
    if "Address already in use" in text:
        return f"Port {PORT} or {GEVENT_PORT} is taken by another program. Stop it, or set IAP_PORT (and IAP_GEVENT_PORT)."
    if "No solution found" in text or "Failed to build" in text or "failed to" in text.lower() and "uv" in text.lower():
        return ("uv couldn't install iap_ai's requirements (see the log above). Packages built from source need "
                "system headers: " + ("xcode-select --install" if _mac() else "sudo apt install build-essential python3-dev libpq-dev"))
    return "Run [bold]iap doctor[/] to check the setup, and [bold]iap logs -n 200[/] for the full log."


@app.command()
def doctor() -> None:
    """Check everything the IAP needs, and say how to fix what's missing."""
    checks = _checks(service=_service_installed(), ports=True)
    _print_checks(checks)
    if any(c.status == "fail" for c in checks):
        console.print("\n[red]Not ready.[/] Fix the ✗ lines above, then run [bold]iap doctor[/] again.")
        raise typer.Exit(1)
    if any(c.status == "warn" for c in checks):
        console.print("\n[yellow]Ready, with warnings.[/] Start it with [bold]iap start[/].")
    else:
        console.print("\n[green]Ready.[/] Start it with [bold]iap start[/].")


def _require_psql() -> None:
    """Commands that read your databases: a plain message instead of a traceback when psql is missing."""
    if not shutil.which("psql"):
        _print_checks([c for c in _check_tools() if c.name == "psql"])
        raise typer.Exit(1)


def _require_postgres() -> None:
    """Commands that change your databases: stop with the reason when PostgreSQL can't be used."""
    _require_psql()
    if (check := _check_postgres()).status == "fail" and "can't create" not in check.message:
        _print_checks([check])
        raise typer.Exit(1)


# ---------------------------------------------------------------------------
# server command
# ---------------------------------------------------------------------------

def _server_cmd(update: bool, dev: bool, first_run: bool = False) -> list[str]:
    """The Odoo command line, shared by `start` (background) and `run` (foreground)."""
    # Enterprise isn't needed by odoo_ai; it's only used if present
    addons = ",".join(str(p) for p in (
        ODOO_DIR / "odoo/addons", ODOO_DIR / "enterprise", APPS_DIR / "iap_ai", APPS_DIR / "iap_common",
    ) if p.is_dir())
    cmd = [
        # The Odoo venv provides Odoo's deps; iap_ai's own deps are layered on top for this run only
        shutil.which("uv") or "uv", "run", "--no-project", "--python", str(PYTHON),
        "--with-requirements", str(APPS_DIR / "iap_ai/requirements.txt"),
        # iap_common imports it but declares no requirements file
        "--with", "decorator",
        "python", str(ODOO_DIR / "odoo/odoo-bin"),
        "--addons-path", addons,
        "-d", DB,
        "--http-interface", "127.0.0.1",
        "--http-port", str(PORT),
        "--gevent-port", str(GEVENT_PORT),
        # Cron workers keep Odoo's default (--max-cron-threads=2); the gevent port serves
        # longpolling for all the HTTP workers.
        f"--workers={WORKERS}",
        f"--limit-time-real={LIMIT_TIME_REAL}",
        f"--limit-time-cpu={LIMIT_TIME_CPU}",
    ]
    if dev:
        cmd.append("--dev=all")
    if first_run:
        cmd += ["-i", "odoo_ai"]
    elif update:
        cmd += ["-u", "odoo_ai"]
    return cmd


def _server_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Environment of the server process: ours (or base), plus the service account read from its file if needed.

    An unreadable file is left for the preflight's key check to report.
    """
    env = {**(os.environ if base is None else base), "ODOO_AI_TEST_MODE": "1"}  # no IAP billing/credit checks
    if (sa_file := env.get("GEAP_SERVICE_ACCOUNT_FILE")) and not env.get("GEAP_SERVICE_ACCOUNT"):
        try:
            env["GEAP_SERVICE_ACCOUNT"] = Path(sa_file).expanduser().read_text()
        except OSError:
            pass
    return env


def _write_heads() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    HEADS_FILE.write_text("".join(f"{name} {_git(path, 'rev-parse', 'HEAD')}\n" for name, path in REPOS.items()))


def _wait_healthy(what: str, proc: subprocess.Popen | None = None, timeout: int = START_TIMEOUT) -> None:
    with console.status(f"[bold]{what}[/] on {ENDPOINT} ..."):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if proc is not None and proc.poll() is not None:
                PID_FILE.unlink(missing_ok=True)
                console.print(f"[red]IAP exited with code {proc.returncode}.[/]")
                _show_logs(30)
                console.print(_explain_crash(_tail(300)), highlight=False)
                raise typer.Exit(1)
            if _healthy():
                return
            time.sleep(0.5)
    console.print(f"[yellow]Not healthy after {timeout}s; still running.[/] Check [bold]iap logs[/], or run [bold]iap doctor[/].")


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------

def _start_background(update: bool = False, dev: bool = True) -> None:
    if pid := _read_pid():
        console.print("[yellow]Already running.[/]")
        _show_status(pid)
        return
    if _service_active():
        console.print("[yellow]Already running as a service[/] (iap service status). Use iap restart to restart it.")
        raise typer.Exit(1)
    if _port_open():
        console.print(f"[red]Port {PORT} is already in use by another process.[/] Stop it, or set IAP_PORT.")
        raise typer.Exit(1)
    _preflight()

    first_run = not _db_exists(DB)
    cmd = _server_cmd(update, dev, first_run)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("w") as log:
        proc = subprocess.Popen(
            cmd, cwd=ODOO_DIR, env=_server_env(), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            start_new_session=True,  # own process group, so stop() takes the workers down too
        )
    PID_FILE.write_text(str(proc.pid))
    _write_heads()

    what = "installing odoo_ai in a new database" if first_run else "updating odoo_ai" if update else "starting"
    _wait_healthy(what, proc, FIRST_RUN_TIMEOUT if first_run else START_TIMEOUT)
    _show_status(proc.pid)
    console.print(f"Point a database at it with [bold]iap connect <db>[/].")


def _update_once() -> None:
    """Service mode: systemd can't pass -u, so leave a marker that the next `iap run` consumes."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    UPDATE_ONCE.touch()
    console.print("odoo_ai will be updated on this restart.")


def _start_service(update: bool) -> None:
    if _service_active():
        console.print("[green]Running as a service.[/]")
        if update:
            _update_once()
            console.print("[dim]Applied on the next restart: iap restart[/]")
        _show_status(_current_pid())
        return
    _preflight(service=True)
    if update:
        _update_once()
    console.print("Starting the systemd service ...")
    _systemctl("start", "iap", check=True)
    _wait_healthy("updating odoo_ai" if update else "starting")
    _show_status(_current_pid())
    console.print(f"Point a database at it with [bold]iap connect <db>[/].")


def _start(update: bool = False) -> None:
    if _service_installed():
        _start_service(update)
    else:
        _start_background(update)


def _stop() -> bool:
    pid = _read_pid()
    if not pid:
        return False
    try:
        os.killpg(pid, signal.SIGTERM)
        for _ in range(40):
            time.sleep(0.25)
            os.killpg(pid, 0)
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    PID_FILE.unlink(missing_ok=True)
    return True


@app.callback(invoke_without_command=True)
def main(ctx: typer.Context) -> None:
    """Start the IAP service, or show its status if it is already running."""
    if ctx.invoked_subcommand is None:
        _start()


@app.command()
def start(update: bool = typer.Option(False, "--update", "-u", help="Update the odoo_ai module on start.")) -> None:
    """Start the IAP service (a systemd service if installed, else in the background)."""
    _start(update)


@app.command()
def stop() -> None:
    """Stop the IAP service."""
    if _service_installed():
        _systemctl("stop", "iap", check=True)
        console.print("[green]Stopped[/] (systemd service).")
        return
    console.print("[green]Stopped.[/]" if _stop() else "[dim]Not running.[/]")


@app.command()
def restart(update: bool = typer.Option(False, "--update", "-u", help="Update the odoo_ai module on start.")) -> None:
    """Restart the IAP service (e.g. after switching the iap-apps branch)."""
    if _service_installed():
        _preflight(service=True)
        if update:
            _update_once()
        console.print("Restarting (systemd service) ...")
        _systemctl("restart", "iap", check=True)
        _wait_healthy("updating odoo_ai" if update else "restarting")
        _show_status(_current_pid())
        return
    _stop()
    _start_background(update)


@app.command()
def run(
    update: bool = typer.Option(False, "--update", "-u", help="Update the odoo_ai module on start."),
    dev: bool = typer.Option(False, "--dev", help="Pass --dev=all to Odoo (auto-reload)."),
) -> None:
    """Run the server in the foreground (what the systemd unit executes)."""
    _preflight()
    env = _server_env()
    update = update or UPDATE_ONCE.exists()
    cmd = _server_cmd(update, dev, first_run=not _db_exists(DB))
    _write_heads()
    UPDATE_ONCE.unlink(missing_ok=True)
    os.chdir(ODOO_DIR)
    os.execvpe(cmd[0], cmd, env)  # no fork: systemd supervises Odoo itself


# ---------------------------------------------------------------------------
# service commands
# ---------------------------------------------------------------------------

@service_app.command()
def install(
    replace: bool = typer.Option(False, "--replace", help="Stop a background instance from `iap start` first."),
    dev: bool = typer.Option(False, "--dev", help="Run Odoo with --dev=all (auto-reload) in the service."),
    no_enable: bool = typer.Option(False, "--no-enable", help="Only write the unit; don't enable or start it."),
    force_env: bool = typer.Option(False, "--force-env", help="Rewrite ~/.config/iap/env and gcp-sa.json if present."),
) -> None:
    """Install and start the IAP as a systemd user service."""
    _require_linux()
    _preflight(service=ENV_FILE.exists() and not force_env)
    pid = _read_pid()
    if pid and not replace:
        console.print(f"[red]A background instance is running (pid {pid}).[/] Use --replace to stop it and start the service.")
        raise typer.Exit(1)
    if not pid and _port_open() and not _service_active():
        console.print(f"[red]Port {PORT} is already in use by another process.[/] Stop it, or set IAP_PORT.")
        raise typer.Exit(1)
    if pid:
        console.print("[yellow]Stopping the background instance; IAP calls fail for a few seconds.[/]")
        _stop()

    _write_env_files(force_env)
    iap_exe = shutil.which("iap") or str(Path(sys.argv[0]).resolve())
    config_env = {k: os.environ[k] for k in CONFIG_VARS if k in os.environ}
    UNIT_FILE.parent.mkdir(parents=True, exist_ok=True)
    UNIT_FILE.write_text(_render_unit(iap_exe, _unit_path(), config_env, dev))
    console.print(f"wrote {_tilde(UNIT_FILE)}")
    _systemctl("daemon-reload", check=True)

    if no_enable:
        console.print("Not enabled. Start it with [bold]systemctl --user enable --now iap[/].")
    else:
        _systemctl("enable", "--now", "iap", check=True)
        _wait_healthy("starting")
        _show_status(_current_pid())
        console.print("Point a database at it with [bold]iap connect <db>[/].")
    if _linger_enabled() is False:
        console.print("[yellow]To start at boot without logging in:[/] sudo loginctl enable-linger $USER")


@service_app.command()
def uninstall(
    purge: bool = typer.Option(False, "--purge", help="Also delete ~/.config/iap/env and gcp-sa.json."),
) -> None:
    """Stop and remove the systemd service."""
    _require_linux()
    if not UNIT_FILE.exists():
        console.print("[dim]Service not installed.[/]")
    else:
        _systemctl("disable", "--now", "iap")
        UNIT_FILE.unlink()
        _systemctl("daemon-reload")
        console.print("[green]Service removed.[/] Start it in the background with iap start.")
    UPDATE_ONCE.unlink(missing_ok=True)
    if purge:
        ENV_FILE.unlink(missing_ok=True)
        SA_FILE.unlink(missing_ok=True)
        console.print(f"removed {_tilde(ENV_FILE)} and {_tilde(SA_FILE)}")


@service_app.command("status")
def service_status() -> None:
    """Show whether the systemd service is enabled and active, and the usual status."""
    _require_linux()
    _require_psql()
    if not _service_installed():
        console.print("[dim]Service not installed (iap service install).[/]")
    else:
        console.print(f"enabled: {_systemctl('is-enabled', 'iap').stdout.strip() or '?'}")
        console.print(f"active:  {_systemctl('is-active', 'iap').stdout.strip() or '?'}")
    _show_status(_current_pid())


@app.command()
def status(
    fetch: bool = typer.Option(False, "--fetch", "-f", help="Fetch upstream first, for fresh 'behind' counts."),
) -> None:
    """Show whether the IAP service is running, which databases use it, and how its code compares to upstream."""
    _require_psql()
    if fetch:
        _fetch(list(REPOS.values()))
    _show_status(_current_pid())


@app.command()
def fetch() -> None:
    """Fetch upstream for the Odoo and iap-apps repos the service runs on, and show the status."""
    _require_psql()
    _fetch(list(REPOS.values()))
    _show_status(_current_pid())


@app.command()
def logs(
    follow: bool = typer.Option(False, "--follow", "-f", help="Keep following the log."),
    lines: int = typer.Option(50, "--lines", "-n", help="Log lines to show."),
) -> None:
    """Show the IAP service log (in service mode, `journalctl --user -u iap` works too)."""
    if follow:
        os.execvp("tail", ["tail", "-n", str(lines), "-F", str(LOG_FILE)])
    _show_logs(lines)


def _ai_info(db: str) -> tuple[str, str] | None:
    """(ai.endpoint, database.uuid) of a database with the `ai` module installed, else None."""
    res = subprocess.run(
        ["psql", "-d", db, "-AtF", "\t", "-c",
         "SELECT (SELECT value FROM ir_config_parameter WHERE key = 'ai.endpoint'),"
         " (SELECT value FROM ir_config_parameter WHERE key = 'database.uuid')"
         " FROM ir_module_module WHERE name = 'ai' AND state = 'installed'"],
        capture_output=True, text=True,
    )
    if not res.stdout.strip():  # non-Odoo databases just fail the query
        return None
    endpoint, _, uuid = res.stdout.rstrip("\n").partition("\t")
    return endpoint, uuid


def _client_databases() -> dict[str, tuple[str, str]]:
    """Local databases with the `ai` module installed (other than the IAP's own): {name: (ai.endpoint, database.uuid)}."""
    res = subprocess.run(
        ["psql", "-d", "postgres", "-Atc", "SELECT datname FROM pg_database WHERE NOT datistemplate ORDER BY datname"],
        capture_output=True, text=True,
    )
    return {
        name: info for name in res.stdout.split()
        if name not in ("postgres", DB) and (info := _ai_info(name))
    }


def _running_databases() -> list[str]:
    """Databases a running Odoo server is connected to, per Postgres (Odoo names its connections odoo-<pid>)."""
    res = subprocess.run(
        ["psql", "-d", "postgres", "-At", "-v", f"db={DB}"],
        input="SELECT DISTINCT datname FROM pg_stat_activity"
              " WHERE application_name LIKE 'odoo-%' AND datname NOT IN ('postgres', :'db') ORDER BY datname",
        capture_output=True, text=True,
    )
    return res.stdout.split()


def _clients(limit: int | None = None) -> list[tuple[str, str, str, float]]:
    """Databases that sent completions to the IAP, most recent first: (dbuuid, db name, host, seconds ago).

    Read from the IAP's own job table; sync completions, embeddings and transcriptions leave no trace there.
    """
    res = subprocess.run(
        ["psql", "-d", DB, "-AtF", "\t", "-c",
         "SELECT dbuuid, (array_agg(webhook_dbname ORDER BY id DESC))[1], (array_agg(webhook_url ORDER BY id DESC))[1],"
         " EXTRACT(EPOCH FROM now() AT TIME ZONE 'UTC' - max(create_date))"
         f" FROM odoo_ai_job GROUP BY dbuuid ORDER BY max(create_date) DESC {f'LIMIT {limit}' if limit else ''}"],
        capture_output=True, text=True,
    )
    clients = []
    for line in res.stdout.splitlines():
        uuid, name, url, age = line.split("\t")
        clients.append((uuid, name or uuid[:8], urllib.parse.urlsplit(url).netloc, float(age)))
    return clients


def _current_endpoint(db: str) -> str:
    res = subprocess.run(
        ["psql", "-d", db, "-Atc", "SELECT value FROM ir_config_parameter WHERE key = 'ai.endpoint'"],
        capture_output=True, text=True,
    )
    return res.stdout.strip()


def _set_endpoint(db: str, reset: bool) -> str | None:
    """Set (or remove) `ai.endpoint` in a database; returns an error message on failure."""
    if reset:
        sql = "DELETE FROM ir_config_parameter WHERE key = 'ai.endpoint'"
    else:
        sql = (
            "INSERT INTO ir_config_parameter (key, value) VALUES ('ai.endpoint', :'endpoint') "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        )
    # Config parameters are ormcached; signal the 'stable' cache so a running server drops its copy
    sql += ";\nINSERT INTO orm_signaling_stable DEFAULT VALUES;"
    res = subprocess.run(
        ["psql", "-d", db, "-1", "-v", "ON_ERROR_STOP=1", "-v", f"endpoint={ENDPOINT}", "-q"],
        input=sql, capture_output=True, text=True,
    )
    return res.stderr.strip() if res.returncode else None


@app.command()
def dbs() -> None:
    """List local databases with the ai module, where their AI requests go, and when they last used the local IAP."""
    with console.status("[bold]scanning local databases ..."):
        dbs = _client_databases()
        last = {c[0]: c[3] for c in _clients()}
    if not dbs:
        console.print("[dim]No local database has the ai module installed yet.[/] Install the AI app in your Odoo database, then run this again.")
        return
    t = Table(box=None, padding=(0, 2), header_style="bold")
    t.add_column("database", no_wrap=True)
    t.add_column("ai.endpoint", no_wrap=True)
    t.add_column("last used", no_wrap=True)
    for name, (endpoint, uuid) in sorted(dbs.items(), key=lambda d: (d[1][0] != ENDPOINT, d[0])):
        if endpoint == ENDPOINT:
            target = "[green]local IAP[/]"
        elif endpoint:
            target = f"[yellow]{endpoint}[/]"
        else:
            target = "[dim]Odoo (public)[/]"
        age = last.get(uuid)
        t.add_row(name, target, _ago(age) if age is not None else "[dim]never[/]")
    console.print(t)


@app.command()
def connect(
    db: str = typer.Argument(None, help="Client database to point at the local IAP."),
    all_: bool = typer.Option(False, "--all", "-a", help="Every local database with the ai module installed."),
    reset: bool = typer.Option(False, "--reset", help="Remove the override, back to the public Odoo AI endpoint."),
    force: bool = typer.Option(False, "--force", help="With --all, also change databases set to another endpoint."),
) -> None:
    """Point a dev database's `ai.endpoint` at the local IAP service."""
    _require_postgres()
    if all_ == bool(db):
        console.print("[red]Pass either a database name or --all.[/]")
        raise typer.Exit(1)
    if db and not _db_exists(db):
        console.print(f"[red]Database {db!r} does not exist.[/]")
        raise typer.Exit(1)
    dbs = [db] if db else list(_client_databases())
    if not dbs:
        console.print("[dim]No local database has the ai module installed yet.[/] Install the AI app in your Odoo database, then run this again.")
        return
    target = "the public Odoo AI endpoint" if reset else ENDPOINT
    failed = False
    for name in dbs:
        current = _current_endpoint(name)
        if all_ and not force and current and current != ENDPOINT:
            # Deliberately pointed elsewhere (e.g. ai.test.odoo.com); leave it alone
            console.print(f"[yellow]{name}[/] skipped: uses {current} [dim](--force to change)[/]")
            continue
        if error := _set_endpoint(name, reset):
            console.print(f"[red]{name}: {error}[/]")
            failed = True
        else:
            console.print(f"[green]{name}[/] now uses {target}")
    console.print("[dim]No restart needed.[/]")
    if failed:
        raise typer.Exit(1)
