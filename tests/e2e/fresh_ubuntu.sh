#!/usr/bin/env bash
# End to end: a user on a fresh Ubuntu follows `iap doctor`'s advice until the IAP runs.
#
# Every fix this script runs must first be printed by `iap doctor`, so the advice is
# tested, not just the code. iap-apps is private: a stand-in with a dummy odoo_ai module
# replaces it, which still exercises everything iap itself does (requirements layered
# with uv, database creation, start, health check).
#
# Run as root in a throwaway ubuntu:24.04 container (it installs packages, adds a user):
#   docker run --rm -v "$PWD:/src:ro" ubuntu:24.04 /src/tests/e2e/fresh_ubuntu.sh uv-venv
#   docker run --rm -v "$PWD:/src:ro" ubuntu:24.04 /src/tests/e2e/fresh_ubuntu.sh apt-python
set -euo pipefail

MODE=${1:-uv-venv}  # how the user gets Odoo's Python packages: a uv venv, or Ubuntu's apt packages
case $MODE in uv-venv|apt-python) ;; *) echo "usage: $0 uv-venv|apt-python" >&2; exit 2;; esac
SRC=$(cd "$(dirname "$0")/../.." && pwd)
DEV=dev
EXTRA_ENV=""  # extra exports for the user's shell, e.g. IAP_PYTHON
export DEBIAN_FRONTEND=noninteractive

step() { echo; echo "=== $*"; }
as_dev() { runuser -l "$DEV" -c "export PATH=\$HOME/.local/bin:\$PATH COLUMNS=500 DEBIAN_FRONTEND=noninteractive $EXTRA_ENV; $1"; }

# `iap doctor` must print this text; then the caller runs the advised command.
expect() {
    local out
    out=$(as_dev "iap doctor" 2>&1 || true)
    if ! grep -qF -- "$1" <<<"$out"; then
        echo "$out"
        echo "FAIL: iap doctor didn't say: $1" >&2
        exit 1
    fi
    echo "doctor says: $1"
}
# Run an advised `sudo apt install ...` non-interactively.
apt_fix() { as_dev "sudo apt-get install -y -qq ${1#sudo apt install } >/dev/null"; }

step "a fresh machine: a user with sudo, curl, uv"
apt-get update -qq
apt-get install -y -qq curl ca-certificates sudo >/dev/null
useradd -m -s /bin/bash "$DEV"
echo "$DEV ALL=(ALL) NOPASSWD:ALL" >/etc/sudoers.d/$DEV
rm -rf /tmp/iapsrc && cp -r "$SRC" /tmp/iapsrc && rm -rf /tmp/iapsrc/.venv && chown -R "$DEV" /tmp/iapsrc
as_dev "curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null 2>&1"
as_dev "uv tool install -q /tmp/iapsrc"

step "commands give advice, not tracebacks"
as_dev "iap start" >/tmp/out 2>&1 && { cat /tmp/out; echo "FAIL: iap start succeeded with nothing installed" >&2; exit 1; }
grep -q "iap doctor re-checks everything" /tmp/out || { cat /tmp/out; echo "FAIL: iap start gave no advice" >&2; exit 1; }
if grep -q Traceback /tmp/out; then cat /tmp/out; echo "FAIL: traceback" >&2; exit 1; fi
as_dev "iap status" >/tmp/out 2>&1 || true
grep -q "postgresql-client" /tmp/out || { cat /tmp/out; exit 1; }

step "tools"
expect "sudo apt install git"
expect "sudo apt install postgresql-client"
apt_fix "sudo apt install git postgresql-client"

step "PostgreSQL"
expect "The PostgreSQL server isn't installed."
expect "sudo apt install postgresql"
apt_fix "sudo apt install postgresql"
expect "sudo service postgresql start"  # no systemd in a container
as_dev "sudo service postgresql start"
expect "sudo -u postgres createuser --superuser $DEV"
as_dev "sudo -u postgres createuser --superuser $DEV"

step "Odoo"
clone="git clone -b saas-19.4 --single-branch --depth 1 https://github.com/odoo/odoo.git ~/repos/Odoo/wt/saas-19.4/odoo"
expect "$clone"
as_dev "$clone -q"

step "Python ($MODE)"
if [ "$MODE" = uv-venv ]; then
    system="sudo apt install build-essential python3-dev libldap2-dev libsasl2-dev libpq-dev"
    venv="uv venv --python 3.12 ~/repos/Odoo/wt/saas-19.4/.venv"
    install="uv pip install --python ~/repos/Odoo/wt/saas-19.4/.venv/bin/python -r ~/repos/Odoo/wt/saas-19.4/odoo/requirements.txt"
    expect "$system"; expect "$venv"; expect "$install"
    apt_fix "$system"
    as_dev "$venv -q && $install -q"
else
    expect "Or set IAP_PYTHON"
    as_dev "sudo ~/repos/Odoo/wt/saas-19.4/odoo/setup/debinstall.sh -q >/dev/null"
    EXTRA_ENV="IAP_PYTHON=/usr/bin/python3"
fi

step "iap-apps (private: a stand-in)"
expect "ask the IAP team for access"
as_dev 'set -e
    mkdir -p ~/repos/iap-apps/iap_ai/odoo_ai && cd ~/repos/iap-apps
    git init -q -b saas-19.4
    echo "google-auth==2.40.3" > iap_ai/requirements.txt  # layered on top by uv, like the real one
    touch iap_ai/odoo_ai/__init__.py
    echo "{\"name\": \"odoo_ai (CI stand-in)\", \"depends\": [\"base\"], \"license\": \"LGPL-3\"}" > iap_ai/odoo_ai/__manifest__.py
    git add -A && git -c user.name=ci -c user.email=ci@example.com commit -q -m stand-in'

step "ready: only the AI keys are missing"
as_dev "iap doctor"
expect "Ready, with warnings."

step "start"
as_dev "iap start"
as_dev "curl -sf -o /dev/null http://localhost:8086/web/health"
echo "health OK"
out=$(as_dev "iap status"); grep -q "running" <<<"$out" || { echo "$out"; exit 1; }
out=$(as_dev "iap connect --all"); grep -q "Install the AI app" <<<"$out" || { echo "$out"; exit 1; }
as_dev "iap stop"

step "a broken setup is caught before starting"
as_dev "sudo service postgresql stop"
as_dev "iap start" >/tmp/out 2>&1 && { cat /tmp/out; echo "FAIL: started without PostgreSQL" >&2; exit 1; }
grep -q "PostgreSQL is installed but not running" /tmp/out || { cat /tmp/out; exit 1; }

echo; echo "PASS ($MODE)"
