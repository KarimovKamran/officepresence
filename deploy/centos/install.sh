#!/usr/bin/env bash
# Installs OfficePresence (listener + web dashboard) on CentOS 10 as two systemd
# services. Idempotent — safe to re-run after copying updated code.
#
# Run as root, from the repository root copied onto the server (e.g. /opt/officepresence
# after `cp -r . /opt/officepresence`), or point APP_DIR below at wherever you put it.
#
# Usage:
#   sudo TRUSTED_SUBNET=10.10.0.0/16 WEB_ALLOWED_SUBNET=10.10.1.0/24 ./deploy/centos/install.sh
#
# TRUSTED_SUBNET   — office (and, if applicable, VPN) network the Windows clients send
#                     UDP heartbeats from. Required.
# WEB_ALLOWED_SUBNET — network allowed to reach the web dashboard (e.g. just the IT
#                     admin subnet). Required.

set -euo pipefail

APP_DIR="${APP_DIR:-/opt/officepresence}"
APP_USER="${APP_USER:-officepresence}"
DATA_DIR="${DATA_DIR:-/var/lib/officepresence}"
LOG_DIR="${LOG_DIR:-/var/log/officepresence}"
UDP_PORT="${UDP_PORT:-5140}"
WEB_PORT="${WEB_PORT:-8080}"
SELF_PORT="${SELF_PORT:-8181}"   # the self-service vacation page (officepresence-self.service)
TRUSTED_SUBNET="${TRUSTED_SUBNET:?Set TRUSTED_SUBNET, e.g. 10.10.0.0/16 (the office/VPN network clients heartbeat from)}"
WEB_ALLOWED_SUBNET="${WEB_ALLOWED_SUBNET:?Set WEB_ALLOWED_SUBNET, e.g. 10.10.1.0/24 (who may open the web dashboard)}"
SELF_ALLOWED_SUBNET="${SELF_ALLOWED_SUBNET:-$TRUSTED_SUBNET}"   # who may open the vacation page: the employees' PCs

if [[ "$(id -u)" -ne 0 ]]; then
    echo "Run this as root (sudo)." >&2
    exit 1
fi

# A bad value here (stray character, missing prefix, etc.) must fail loudly and
# immediately — the alternative is firewalld silently rejecting the rule later and
# the UDP/web port ending up either unprotected or not opened at all.
validate_cidr() {
    local name="$1" value="$2"
    if [[ ! "$value" =~ ^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}/[0-9]{1,2}$ ]]; then
        echo "$name='$value' doesn't look like a plain IPv4 CIDR (e.g. 10.10.0.0/16)." >&2
        echo "Check for stray characters (extra spaces, quotes, parentheses...) and re-run." >&2
        exit 1
    fi
}
validate_cidr "TRUSTED_SUBNET" "$TRUSTED_SUBNET"
validate_cidr "WEB_ALLOWED_SUBNET" "$WEB_ALLOWED_SUBNET"

if [[ "$(pwd)" != "$APP_DIR" ]]; then
    echo "==> Copying repository to $APP_DIR"
    mkdir -p "$APP_DIR"
    # Exclude local dev junk if present.
    rsync -a --exclude '.git' --exclude '__pycache__' --exclude '.venv' ./ "$APP_DIR/"
fi

echo "==> Creating system user '$APP_USER'"
if ! id -u "$APP_USER" >/dev/null 2>&1; then
    useradd --system --no-create-home --shell /sbin/nologin "$APP_USER"
fi

echo "==> Creating data/log directories"
mkdir -p "$DATA_DIR" "$DATA_DIR/reports" "$LOG_DIR"
chown -R "$APP_USER:$APP_USER" "$DATA_DIR" "$LOG_DIR" "$APP_DIR"

echo "==> Setting up Python virtualenv"
if [[ ! -d "$APP_DIR/venv" ]]; then
    python3 -m venv "$APP_DIR/venv"
fi
"$APP_DIR/venv/bin/pip" install --upgrade pip
"$APP_DIR/venv/bin/pip" install -r "$APP_DIR/requirements-server.txt"
chown -R "$APP_USER:$APP_USER" "$APP_DIR/venv"

echo "==> Installing systemd units"
cp "$APP_DIR/deploy/centos/officepresence-listener.service" /etc/systemd/system/
cp "$APP_DIR/deploy/centos/officepresence-web.service" /etc/systemd/system/
cp "$APP_DIR/deploy/centos/officepresence-self.service" /etc/systemd/system/
systemctl daemon-reload

echo "==> Configuring firewalld"
if systemctl is-active --quiet firewalld; then
    udp_rule="rule family=\"ipv4\" source address=\"$TRUSTED_SUBNET\" port port=\"$UDP_PORT\" protocol=\"udp\" accept"
    web_rule="rule family=\"ipv4\" source address=\"$WEB_ALLOWED_SUBNET\" port port=\"$WEB_PORT\" protocol=\"tcp\" accept"
    echo "    $udp_rule"
    self_rule="rule family=\"ipv4\" source address=\"$SELF_ALLOWED_SUBNET\" port port=\"$SELF_PORT\" protocol=\"tcp\" accept"
    echo "    $web_rule"
    echo "    $self_rule"
    firewall-cmd --permanent --add-rich-rule="$udp_rule"
    firewall-cmd --permanent --add-rich-rule="$web_rule"
    firewall-cmd --permanent --add-rich-rule="$self_rule"
    firewall-cmd --reload
else
    echo "firewalld is not running — skipping firewall rules. Open UDP $UDP_PORT (from $TRUSTED_SUBNET)"
    echo "and TCP $WEB_PORT (from $WEB_ALLOWED_SUBNET) yourself with whatever this box uses instead."
fi

echo "==> Enabling services"
systemctl enable officepresence-listener.service

CONFIG_FILE="$APP_DIR/server/config.json"
NEEDS_SETUP=0
if ! grep -q '"web_secret_key": *"[^"]' "$CONFIG_FILE" || ! grep -q '"admin_password_hash": *"[^"]' "$CONFIG_FILE"; then
    NEEDS_SETUP=1
fi

systemctl restart officepresence-listener.service

if [[ "$NEEDS_SETUP" -eq 1 ]]; then
    echo
    echo "=================================================================="
    echo " Listener is running. The web dashboard is NOT started yet —"
    echo " $CONFIG_FILE still needs:"
    echo "   web_secret_key      -> python3 -c \"import secrets; print(secrets.token_hex(32))\""
    echo "   admin_password_hash -> $APP_DIR/venv/bin/python -m server.hash_password"
    echo " Fill both in, then run:"
    echo "   systemctl enable --now officepresence-web.service officepresence-self.service"
    echo "=================================================================="
else
    systemctl enable --now officepresence-web.service officepresence-self.service
    echo "==> Services running. Dashboard: http://<this-server>:$WEB_PORT/   Vacation page: http://<this-server>:$SELF_PORT/"
fi
