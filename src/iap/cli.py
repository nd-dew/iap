"""Run the Odoo AI IAP service (iap-apps/iap_ai) locally.

`iap` with no arguments starts the service, or shows its status if it is
already running. Dev databases are pointed at it with
`iap connect <db>`, which sets their `ai.endpoint` parameter.
"""
import os
import signal
import socket
import subprocess
import time
import urllib.parse
import urllib.request
from collections import deque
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
DB = os.getenv("IAP_DB", "iap")
STATE_DIR = Path(os.getenv("XDG_STATE_HOME", HOME / ".local/state")) / "iap"
PID_FILE = STATE_DIR / "iap.pid"
LOG_FILE = STATE_DIR / "iap.log"
HEADS_FILE = STATE_DIR / "heads"  # commit of each repo when the service started
ENDPOINT = f"http://localhost:{PORT}"
REPOS = {
    name: path
    for name, path in (("odoo", ODOO_DIR / "odoo"), ("enterprise", ODOO_DIR / "enterprise"), ("iap-apps", APPS_DIR))
    if path.is_dir()
}
# Provider credentials read by iap_ai: OpenAI, and the Vertex / Gemini Enterprise service account
API_KEYS = ("OPENAI_API_KEY", "GEAP_SERVICE_ACCOUNT")
START_TIMEOUT = 90

app = typer.Typer(
    help="Run the Odoo AI IAP service locally.",
    no_args_is_help=False,
    add_completion=False,
)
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


def _port_open() -> bool:
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", PORT)) == 0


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
    if pid:
        try:
            heads = dict(line.split() for line in HEADS_FILE.read_text().splitlines())
        except (FileNotFoundError, ValueError):
            heads = {}  # started by an older iap
        since = PID_FILE.stat().st_mtime
        hints = {name: h for name, path in REPOS.items() if (h := _stale_hint(name, path, heads, since))}
        if hints:
            state += "  [yellow]⟳ code changed since start[/]"

    service = _grid()
    service.add_row("state", state)
    if pid:
        service.add_row("pid", f"{pid}  (up {_uptime(pid)})")
    service.add_row("endpoint", ENDPOINT)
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
# commands
# ---------------------------------------------------------------------------

def _start(update: bool = False) -> None:
    if pid := _read_pid():
        console.print("[yellow]Already running.[/]")
        _show_status(pid)
        return
    if _port_open():
        console.print(f"[red]Port {PORT} is already in use by another process.[/] Stop it, or set IAP_PORT.")
        raise typer.Exit(1)
    for path in (ODOO_DIR / "odoo/odoo-bin", APPS_DIR / "iap_ai", PYTHON):
        if not path.exists():
            console.print(f"[red]Missing {path}[/] (see IAP_ODOO_DIR / IAP_APPS_DIR / IAP_PYTHON)")
            raise typer.Exit(1)
    if missing := [k for k in API_KEYS if not os.getenv(k)]:
        console.print(f"[yellow]{', '.join(missing)} not set; calls to that provider will fail.[/]")

    # Enterprise isn't needed by odoo_ai; it's only used if present
    addons = ",".join(str(p) for p in (
        ODOO_DIR / "odoo/addons", ODOO_DIR / "enterprise", APPS_DIR / "iap_ai", APPS_DIR / "iap_common",
    ) if p.is_dir())
    first_run = not _db_exists(DB)
    cmd = [
        # The Odoo venv provides Odoo's deps; iap_ai's own deps are layered on top for this run only
        "uv", "run", "--no-project", "--python", str(PYTHON),
        "--with-requirements", str(APPS_DIR / "iap_ai/requirements.txt"),
        # iap_common imports it but declares no requirements file
        "--with", "decorator",
        "python", str(ODOO_DIR / "odoo/odoo-bin"),
        "--addons-path", addons,
        "-d", DB,
        "--http-port", str(PORT),
        "--workers=1",
        "--dev=all",
    ]
    if first_run:
        cmd += ["-i", "odoo_ai"]
    elif update:
        cmd += ["-u", "odoo_ai"]

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "ODOO_AI_TEST_MODE": "1"}  # no IAP billing/credit checks
    with LOG_FILE.open("w") as log:
        proc = subprocess.Popen(
            cmd, cwd=ODOO_DIR, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            start_new_session=True,  # own process group, so stop() takes the workers down too
        )
    PID_FILE.write_text(str(proc.pid))
    HEADS_FILE.write_text("".join(f"{name} {_git(path, 'rev-parse', 'HEAD')}\n" for name, path in REPOS.items()))

    what = "installing odoo_ai in a new database" if first_run else "updating odoo_ai" if update else "starting"
    with console.status(f"[bold]{what}[/] on {ENDPOINT} ..."):
        deadline = time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                PID_FILE.unlink(missing_ok=True)
                console.print(f"[red]IAP exited with code {proc.returncode}.[/]")
                _show_logs(30)
                raise typer.Exit(1)
            if _healthy():
                break
            time.sleep(0.5)
        else:
            console.print(f"[yellow]Not healthy after {START_TIMEOUT}s; still running, check the logs.[/]")
    _show_status(proc.pid)
    console.print(f"Point a database at it with [bold]iap connect <db>[/].")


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
    """Start the IAP service in the background."""
    _start(update)


@app.command()
def stop() -> None:
    """Stop the IAP service."""
    console.print("[green]Stopped.[/]" if _stop() else "[dim]Not running.[/]")


@app.command()
def restart(update: bool = typer.Option(False, "--update", "-u", help="Update the odoo_ai module on start.")) -> None:
    """Restart the IAP service (e.g. after switching the iap-apps branch)."""
    _stop()
    _start(update)


@app.command()
def status(
    fetch: bool = typer.Option(False, "--fetch", "-f", help="Fetch upstream first, for fresh 'behind' counts."),
) -> None:
    """Show whether the IAP service is running, which databases use it, and how its code compares to upstream."""
    if fetch:
        _fetch(list(REPOS.values()))
    _show_status(_read_pid())


@app.command()
def fetch() -> None:
    """Fetch upstream for the Odoo and iap-apps repos the service runs on, and show the status."""
    _fetch(list(REPOS.values()))
    _show_status(_read_pid())


@app.command()
def logs(
    follow: bool = typer.Option(False, "--follow", "-f", help="Keep following the log."),
    lines: int = typer.Option(50, "--lines", "-n", help="Log lines to show."),
) -> None:
    """Show the IAP service log."""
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
        console.print("[dim]No local database has the ai module installed.[/]")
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
    if all_ == bool(db):
        console.print("[red]Pass either a database name or --all.[/]")
        raise typer.Exit(1)
    if db and not _db_exists(db):
        console.print(f"[red]Database {db!r} does not exist.[/]")
        raise typer.Exit(1)
    dbs = [db] if db else list(_client_databases())
    if not dbs:
        console.print("[dim]No local database has the ai module installed.[/]")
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
