import os
import stat
import subprocess
from types import SimpleNamespace

import pytest
import typer
from typer.testing import CliRunner

from iap import cli

runner = CliRunner()
SECRET = "sk-test-SECRET"
SA_SECRET = '{"private_key": "SA-SECRET\\n"}'


def ok(stdout=""):
    return SimpleNamespace(returncode=0, stdout=stdout, stderr="")


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Point every path constant at tmp_path and make external calls fail loudly."""
    cfg = tmp_path / "config/iap"
    monkeypatch.setattr(cli, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(cli, "PID_FILE", tmp_path / "state/iap.pid")
    monkeypatch.setattr(cli, "HEADS_FILE", tmp_path / "state/heads")
    monkeypatch.setattr(cli, "UPDATE_ONCE", tmp_path / "state/update-once")
    monkeypatch.setattr(cli, "CONFIG_DIR", cfg)
    monkeypatch.setattr(cli, "ENV_FILE", cfg / "env")
    monkeypatch.setattr(cli, "SA_FILE", cfg / "gcp-sa.json")
    monkeypatch.setattr(cli, "UNIT_FILE", tmp_path / "config/systemd/user/iap.service")
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli, "_systemd", lambda: True)
    for k in ("OPENAI_API_KEY", "GEAP_SERVICE_ACCOUNT", "GEAP_SERVICE_ACCOUNT_FILE", *cli.CONFIG_VARS):
        monkeypatch.delenv(k, raising=False)

    calls = []
    monkeypatch.setattr(cli, "_systemctl", lambda *a, check=False: calls.append(a) or ok())

    def no_subprocess(*a, **k):
        raise AssertionError(f"unexpected subprocess call: {a}")

    monkeypatch.setattr(cli.subprocess, "run", no_subprocess)
    monkeypatch.setattr(cli.subprocess, "Popen", no_subprocess)
    monkeypatch.setattr(cli, "_healthy", lambda: True)
    monkeypatch.setattr(cli, "_show_status", lambda pid: None)
    monkeypatch.setattr(cli, "_current_pid", lambda: None)
    return SimpleNamespace(tmp=tmp_path, calls=calls)


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


# --- unit rendering --------------------------------------------------------

def test_render_unit_default():
    unit = cli._render_unit(
        "/home/u/.local/bin/iap", "/home/u/.local/bin:/usr/bin",
        {"IAP_ODOO_DIR": "/odoo", "IAP_PORT": "8086", "IAP_GEVENT_PORT": "8087"}, dev=False,
    )
    assert "ExecStart=/home/u/.local/bin/iap run\n" in unit
    assert "WorkingDirectory=/odoo\n" in unit
    assert f"EnvironmentFile={cli.ENV_FILE}\n" in unit
    assert "Environment=PATH=/home/u/.local/bin:/usr/bin\n" in unit
    assert "Environment=IAP_PORT=8086\n" in unit
    assert "Environment=IAP_GEVENT_PORT=8087\n" in unit
    assert "Environment=IAP_ODOO_DIR=/odoo\n" in unit
    assert "--dev" not in unit
    assert f"StandardOutput=append:{cli.LOG_FILE}" in unit
    assert "WantedBy=default.target" in unit


def test_render_unit_dev_and_quoting():
    unit = cli._render_unit("/bin/iap", "/usr/bin", {"IAP_APPS_DIR": "/my apps"}, dev=True)
    assert "ExecStart=/bin/iap run --dev\n" in unit
    assert 'Environment="IAP_APPS_DIR=/my apps"\n' in unit


def test_unit_path_dedupes_and_ends_with_system_dirs(monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda t: {"uv": "/a/uv", "psql": "/b/psql", "git": "/a/git"}[t])
    assert cli._unit_path() == "/a:/b:/usr/local/bin:/usr/bin:/bin"


# --- env files -------------------------------------------------------------

def test_env_files_written_private_and_secret_not_printed(env, monkeypatch, capsys):
    monkeypatch.setenv("OPENAI_API_KEY", SECRET)
    monkeypatch.setenv("GEAP_SERVICE_ACCOUNT", SA_SECRET)
    cli._write_env_files(force=False)
    assert mode(cli.ENV_FILE) == 0o600
    assert mode(cli.SA_FILE) == 0o600
    assert mode(cli.CONFIG_DIR) == 0o700
    assert f"OPENAI_API_KEY={SECRET}" in cli.ENV_FILE.read_text()
    assert f"GEAP_SERVICE_ACCOUNT_FILE={cli.SA_FILE}" in cli.ENV_FILE.read_text()
    assert cli.SA_FILE.read_text() == SA_SECRET
    out = capsys.readouterr().out
    assert SECRET not in out and "SA-SECRET" not in out


def test_env_files_not_overwritten_without_force(env, monkeypatch, capsys):
    monkeypatch.setenv("OPENAI_API_KEY", SECRET)
    cli._write_env_files(force=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-other")
    cli._write_env_files(force=False)
    assert SECRET in cli.ENV_FILE.read_text()
    assert "keeping existing" in capsys.readouterr().out
    cli._write_env_files(force=True)
    assert "sk-other" in cli.ENV_FILE.read_text()
    assert mode(cli.ENV_FILE) == 0o600


def test_env_file_references_existing_sa_file(env, monkeypatch):
    monkeypatch.setenv("GEAP_SERVICE_ACCOUNT_FILE", str(env.tmp / "my-sa.json"))
    cli._write_env_files(force=False)
    assert f"GEAP_SERVICE_ACCOUNT_FILE={env.tmp / 'my-sa.json'}" in cli.ENV_FILE.read_text()
    assert not cli.SA_FILE.exists()


def test_env_quote():
    assert cli._env_quote("abc-123") == "abc-123"
    assert cli._env_quote('a b"c\\') == '"a b\\"c\\\\"'


def test_install_end_to_end_no_secret_in_output(env, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", SECRET)
    monkeypatch.setenv("IAP_PORT", "9000")
    monkeypatch.setattr(cli, "_preflight", lambda service=False: None)
    monkeypatch.setattr(cli, "_port_open", lambda: False)
    monkeypatch.setattr(cli, "_read_pid", lambda: None)
    monkeypatch.setattr(cli, "_linger_enabled", lambda: False)
    res = runner.invoke(cli.app, ["service", "install"])
    assert res.exit_code == 0, res.output
    assert SECRET not in res.output
    assert "enable-linger" in res.output
    unit = cli.UNIT_FILE.read_text()
    assert "Environment=IAP_PORT=9000" in unit
    assert ("daemon-reload",) in env.calls
    assert ("enable", "--now", "iap") in env.calls


def test_install_refuses_with_background_instance(env, monkeypatch):
    monkeypatch.setattr(cli, "_preflight", lambda service=False: None)
    monkeypatch.setattr(cli, "_read_pid", lambda: 123)
    res = runner.invoke(cli.app, ["service", "install"])
    assert res.exit_code == 1
    assert "--replace" in res.output
    assert not cli.UNIT_FILE.exists()


def test_install_replace_stops_background(env, monkeypatch):
    stopped = []
    monkeypatch.setattr(cli, "_preflight", lambda service=False: None)
    monkeypatch.setattr(cli, "_read_pid", lambda: 123)
    monkeypatch.setattr(cli, "_stop", lambda: stopped.append(1) or True)
    monkeypatch.setattr(cli, "_linger_enabled", lambda: True)
    res = runner.invoke(cli.app, ["service", "install", "--replace", "--no-enable"])
    assert res.exit_code == 0, res.output
    assert stopped and cli.UNIT_FILE.exists()
    assert ("enable", "--now", "iap") not in env.calls


def test_service_not_supported_off_linux(env, monkeypatch):
    monkeypatch.setattr(cli.platform, "system", lambda: "Darwin")
    res = runner.invoke(cli.app, ["service", "install"])
    assert res.exit_code == 1
    assert "not supported yet on Darwin" in res.output
    assert not cli._service_installed()


# --- service-mode detection ------------------------------------------------

def test_service_installed_follows_unit_file(env):
    assert not cli._service_installed()
    cli.UNIT_FILE.parent.mkdir(parents=True)
    cli.UNIT_FILE.write_text("")
    assert cli._service_installed()


def test_service_active_and_enabled_use_systemctl(env, monkeypatch):
    monkeypatch.setattr(cli, "_systemctl", lambda *a, check=False: SimpleNamespace(returncode=0 if a[0] == "is-active" else 1))
    assert cli._service_active()
    assert not cli._service_enabled()


def test_service_pid_zero_means_none(env, monkeypatch):
    monkeypatch.setattr(cli, "_systemctl", lambda *a, check=False: ok("0\n"))
    assert cli._service_pid() is None
    monkeypatch.setattr(cli, "_systemctl", lambda *a, check=False: ok("4242\n"))
    assert cli._service_pid() == 4242


# --- start / plain iap -----------------------------------------------------

@pytest.fixture
def installed(env, monkeypatch):
    monkeypatch.setattr(cli, "_preflight", lambda service=False: None)
    cli.UNIT_FILE.parent.mkdir(parents=True)
    cli.UNIT_FILE.write_text("")
    return env


@pytest.fixture
def background(monkeypatch):
    called = []
    monkeypatch.setattr(cli, "_start_background", lambda update=False, dev=True: called.append(update))
    return called


@pytest.mark.parametrize("args", [[], ["start"]])
def test_installed_and_active_only_shows_status(installed, background, monkeypatch, args):
    monkeypatch.setattr(cli, "_service_active", lambda: True)
    res = runner.invoke(cli.app, args)
    assert res.exit_code == 0
    assert "Running as a service" in res.output
    assert not background
    assert not any(c[0] == "start" for c in installed.calls)


@pytest.mark.parametrize("args", [[], ["start"]])
def test_installed_and_inactive_starts_via_systemctl(installed, background, monkeypatch, args):
    monkeypatch.setattr(cli, "_service_active", lambda: False)
    res = runner.invoke(cli.app, args)
    assert res.exit_code == 0, res.output
    assert ("start", "iap") in installed.calls
    assert not background


@pytest.mark.parametrize("args", [[], ["start"]])
def test_not_installed_uses_background_start(env, background, args):
    res = runner.invoke(cli.app, args)
    assert res.exit_code == 0
    assert background == [False]
    assert env.calls == []


def test_background_start_refuses_when_service_active(env, monkeypatch):
    monkeypatch.setattr(cli, "_read_pid", lambda: None)
    monkeypatch.setattr(cli, "_service_active", lambda: True)
    monkeypatch.setattr(cli, "_port_open", lambda: True)
    res = runner.invoke(cli.app, ["start"])  # not installed on disk: goes straight to the background path
    assert res.exit_code == 1
    assert "already running as a service" in res.output.lower()
    assert "Port" not in res.output


# --- restart / stop / run --------------------------------------------------

def test_restart_update_in_service_mode_creates_marker(installed):
    res = runner.invoke(cli.app, ["restart", "-u"])
    assert res.exit_code == 0, res.output
    assert cli.UPDATE_ONCE.exists()
    assert ("restart", "iap") in installed.calls
    assert "updated on this restart" in res.output


def test_stop_in_service_mode(installed):
    res = runner.invoke(cli.app, ["stop"])
    assert ("stop", "iap") in installed.calls
    assert "systemd service" in res.output


def test_server_cmd_flags(monkeypatch):
    monkeypatch.setattr(cli, "GEVENT_PORT", 8087)
    base = cli._server_cmd(update=False, dev=False)
    assert base[base.index("--http-interface") + 1] == "127.0.0.1"
    assert base[base.index("--gevent-port") + 1] == "8087"
    assert "--dev=all" not in base and "-u" not in base and "-i" not in base
    assert "--dev=all" in cli._server_cmd(False, True)
    assert cli._server_cmd(True, False)[-2:] == ["-u", "odoo_ai"]
    assert cli._server_cmd(True, False, first_run=True)[-2:] == ["-i", "odoo_ai"]


def test_run_consumes_update_once_and_execs(env, monkeypatch):
    cli.STATE_DIR.mkdir(parents=True)
    cli.UPDATE_ONCE.touch()
    sa = env.tmp / "sa.json"
    sa.write_text(SA_SECRET)
    monkeypatch.setenv("GEAP_SERVICE_ACCOUNT_FILE", str(sa))
    monkeypatch.setattr(cli, "ODOO_DIR", env.tmp)
    monkeypatch.setattr(cli, "_preflight", lambda service=False: None)
    monkeypatch.setattr(cli, "_db_exists", lambda name: True)
    monkeypatch.setattr(cli, "REPOS", {})
    chdir, execs = [], []
    monkeypatch.setattr(cli.os, "chdir", chdir.append)
    monkeypatch.setattr(cli.os, "execvpe", lambda f, a, e: execs.append((a, e)))
    res = runner.invoke(cli.app, ["run"])
    assert res.exit_code == 0, res.output
    (cmd, child_env), = execs
    assert cmd[-2:] == ["-u", "odoo_ai"]
    assert "--dev=all" not in cmd
    assert child_env["GEAP_SERVICE_ACCOUNT"] == SA_SECRET
    assert child_env["ODOO_AI_TEST_MODE"] == "1"
    assert not cli.UPDATE_ONCE.exists()
    assert chdir == [env.tmp]
    assert "SA-SECRET" not in res.output


# --- workers and time limits -----------------------------------------------

@pytest.mark.parametrize("raw, expected", [
    (None, 4), ("", 4), ("abc", 4), ("2.5", 4), ("0", 4), ("-3", 4), ("1", 1), ("8", 8), (" 6 ", 6),
])
def test_env_int(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("IAP_WORKERS", raising=False)
    else:
        monkeypatch.setenv("IAP_WORKERS", raw)
    assert cli._env_int("IAP_WORKERS", 4) == expected


def test_server_cmd_workers_and_limits(monkeypatch):
    monkeypatch.setattr(cli, "WORKERS", 6)
    monkeypatch.setattr(cli, "LIMIT_TIME_REAL", 600)
    monkeypatch.setattr(cli, "LIMIT_TIME_CPU", 90)
    cmd = cli._server_cmd(update=False, dev=False)
    assert "--workers=6" in cmd and "--workers=1" not in cmd
    assert "--limit-time-real=600" in cmd and "--limit-time-cpu=90" in cmd
    assert not any(a.startswith("--max-cron-threads") for a in cmd)
    assert "--gevent-port" in cmd


def test_limits_row_shows_running_and_pending(monkeypatch):
    monkeypatch.setattr(cli, "WORKERS", 4)
    monkeypatch.setattr(cli, "LIMIT_TIME_REAL", 300)
    monkeypatch.setattr(cli, "LIMIT_TIME_CPU", 120)
    assert cli._limits_row(None) == "4, limit-time-real 300s, limit-time-cpu 120s"
    monkeypatch.setattr(cli, "_running_flags", lambda pid: {
        "workers": "1", "http-port": "8086", "addons-path": "x"})
    row = cli._limits_row(123)
    assert row.startswith("1, limit-time-real Odoo's default") and "restart to apply" in row
    monkeypatch.setattr(cli, "_running_flags", lambda pid: {
        "workers": "4", "limit-time-real": "300", "limit-time-cpu": "120"})
    assert cli._limits_row(123) == "4, limit-time-real 300s, limit-time-cpu 120s"


def test_running_flags_reads_proc():
    assert cli._running_flags(999_999_999) == {}  # no such process


def test_install_carries_worker_settings_into_unit():
    unit = cli._render_unit("/bin/iap", "/usr/bin", {"IAP_WORKERS": "6", "IAP_LIMIT_TIME_REAL": "600"}, dev=False)
    assert "Environment=IAP_WORKERS=6\n" in unit and "Environment=IAP_LIMIT_TIME_REAL=600\n" in unit


# --- preflight ---------------------------------------------------------------

@pytest.mark.parametrize("stderr, problem, fix", [
    ('FATAL:  role "bob" does not exist', "no user named 'bob'", "createuser --superuser bob"),
    ('connection to server on socket "/x" failed: No such file or directory', "not running", "start postgresql"),
    ('FATAL:  Peer authentication failed for user "ghost"', "not 'ghost'", "PGUSER"),
    ("FATAL:  password authentication failed for user", "asks for a password", "pgpass"),
    ("something odd\nmore", "something odd", "psql -d postgres"),
])
def test_pg_problem(monkeypatch, stderr, problem, fix):
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli, "_pg_server_installed", lambda: True)
    what, how = cli._pg_problem(stderr)
    assert problem in what and fix in how


def test_check_tools_names_the_missing_one(monkeypatch):
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.shutil, "which", lambda t: None if t == "psql" else f"/bin/{t}")
    (check,) = cli._check_tools()
    assert check.status == "fail" and check.name == "psql"
    assert "apt install postgresql-client" in check.fix


def test_missing_checkouts_say_how_to_get_them(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "ODOO_DIR", tmp_path / "odoo19")
    monkeypatch.setattr(cli, "APPS_DIR", tmp_path / "iap-apps")
    monkeypatch.setattr(cli, "PYTHON", tmp_path / "odoo19/.venv/bin/python")
    odoo, apps, python = cli._check_odoo(), cli._check_apps(), cli._check_python()
    assert odoo.status == apps.status == python.status == "fail"
    assert "git clone -b saas-19.4" in odoo.fix and "IAP_ODOO_DIR" in odoo.fix
    assert "private" in apps.fix and "git clone -b saas-19.4" in apps.fix
    assert "uv venv" in python.fix and "requirements.txt" in python.fix


def test_apps_without_iap_ai_is_a_wrong_branch(tmp_path, monkeypatch):
    (tmp_path / "iap-apps").mkdir()
    monkeypatch.setattr(cli, "APPS_DIR", tmp_path / "iap-apps")
    check = cli._check_apps()
    assert check.status == "fail" and "checkout saas-19.4" in check.fix


def _git_repo(path):
    def git(*a):
        subprocess.run(["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True)
    path.mkdir()
    git("init", "-q", "-b", "saas-19.4")
    git("commit", "-q", "--allow-empty", "-m", "base")
    return git


def test_branch_warning(tmp_path):
    git = _git_repo(tmp_path / "repo")
    assert cli._branch_warning(tmp_path / "repo") is None
    git("checkout", "-q", "-b", "saas-19.4-my-feature")
    git("commit", "-q", "--allow-empty", "-m", "feature")
    assert cli._branch_warning(tmp_path / "repo") is None  # a feature branch on top of saas-19.4
    git("branch", "-q", "-m", "saas-19.4", "18.0")
    assert "no saas-19.4 branch" in cli._branch_warning(tmp_path / "repo")
    assert cli._branch_warning(tmp_path) is None  # not a git checkout


def test_check_keys():
    checks = {c.name: c for c in cli._check_keys({})}
    assert checks["OpenAI key"].status == checks["Gemini key"].status == "warn"
    assert "Odoo AI team" in checks["OpenAI key"].fix and "--force-env" not in checks["OpenAI key"].fix
    service = {c.name: c for c in cli._check_keys({}, service=True)}
    assert "--force-env" in service["Gemini key"].fix
    bad = {c.name: c for c in cli._check_keys({"GEAP_SERVICE_ACCOUNT": "not json", "OPENAI_API_KEY": "x"})}
    assert bad["OpenAI key"].status == "ok" and "valid JSON" in bad["Gemini key"].message
    unreadable = {c.name: c for c in cli._check_keys(cli._server_env({"GEAP_SERVICE_ACCOUNT_FILE": "/nope.json"}))}
    assert "can't be read" in unreadable["Gemini key"].message


def test_read_env_file_round_trips_quoting(env):
    cli.CONFIG_DIR.mkdir(parents=True)
    cli.ENV_FILE.write_text(f"OPENAI_API_KEY={cli._env_quote('a b\"c')}\nGEAP_SERVICE_ACCOUNT_FILE=/x.json\n")
    assert cli._read_env_file() == {"OPENAI_API_KEY": 'a b"c', "GEAP_SERVICE_ACCOUNT_FILE": "/x.json"}


def test_preflight_exits_on_failure_but_not_on_warnings(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_checks", lambda service, ports: [cli.Check("Gemini key", "warn", "not set", "ask")])
    cli._preflight()
    assert "not set" in capsys.readouterr().out
    monkeypatch.setattr(cli, "_checks", lambda service, ports: [cli.Check("Odoo", "fail", "missing", "clone it")])
    with pytest.raises(typer.Exit):
        cli._preflight()
    out = capsys.readouterr().out
    assert "clone it" in out and "iap doctor" in out


@pytest.mark.parametrize("log, hint", [
    ("ModuleNotFoundError: No module named 'psycopg2'\n", "'psycopg2'"),
    ("psycopg2.OperationalError: connection to server failed\n", "PostgreSQL"),
    ("OSError: [Errno 98] Address already in use\n", "IAP_PORT"),
    ("All good until it wasn't\n", "iap doctor"),
])
def test_explain_crash(log, hint):
    assert hint in cli._explain_crash([log])


def test_status_without_psql_is_a_message_not_a_traceback(env, monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda t: None)
    res = runner.invoke(cli.app, ["status"])
    assert res.exit_code == 1 and "postgresql-client" in res.output


def test_no_systemd_means_no_service_mode(env, monkeypatch):
    monkeypatch.setattr(cli, "_systemd", lambda: False)
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("systemctl")))
    assert cli._service_active() is False
    res = runner.invoke(cli.app, ["service", "install"])
    assert res.exit_code == 1 and "no systemd" in res.output


def test_pg_not_installed_says_install(monkeypatch):
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli, "_pg_server_installed", lambda: False)
    what, how = cli._pg_problem("connection to server on socket failed: No such file or directory")
    assert "isn't installed" in what and "apt install postgresql" in how
