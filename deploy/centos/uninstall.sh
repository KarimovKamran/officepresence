#!/usr/bin/env bash
# Removes the OfficePresence systemd services and firewall rules. Does NOT delete
# /opt/officepresence or /var/lib/officepresence (the database and saved reports) —
# remove those yourself if you really want the data gone too.
set -euo pipefail

UDP_PORT="${UDP_PORT:-5140}"
WEB_PORT="${WEB_PORT:-8080}"
SELF_PORT="${SELF_PORT:-8181}"
SELF_ALLOWED_SUBNET="${SELF_ALLOWED_SUBNET:-${TRUSTED_SUBNET:-}}"
TRUSTED_SUBNET="${TRUSTED_SUBNET:-}"
WEB_ALLOWED_SUBNET="${WEB_ALLOWED_SUBNET:-}"

if [[ "$(id -u)" -ne 0 ]]; then
    echo "Run this as root (sudo)." >&2
    exit 1
fi

for svc in officepresence-self officepresence-web officepresence-listener; do
    systemctl stop "$svc.service" 2>/dev/null || true
    systemctl disable "$svc.service" 2>/dev/null || true
    rm -f "/etc/systemd/system/$svc.service"
done
systemctl daemon-reload

if systemctl is-active --quiet firewalld; then
    if [[ -n "$TRUSTED_SUBNET" ]]; then
        firewall-cmd --permanent --remove-rich-rule="rule family=\"ipv4\" source address=\"$TRUSTED_SUBNET\" port port=\"$UDP_PORT\" protocol=\"udp\" accept" 2>/dev/null || true
    fi
    if [[ -n "$WEB_ALLOWED_SUBNET" ]]; then
        firewall-cmd --permanent --remove-rich-rule="rule family=\"ipv4\" source address=\"$WEB_ALLOWED_SUBNET\" port port=\"$WEB_PORT\" protocol=\"tcp\" accept" 2>/dev/null || true
    fi
    if [[ -n "$SELF_ALLOWED_SUBNET" ]]; then
        firewall-cmd --permanent --remove-rich-rule="rule family=\"ipv4\" source address=\"$SELF_ALLOWED_SUBNET\" port port=\"$SELF_PORT\" protocol=\"tcp\" accept" 2>/dev/null || true
    fi
    firewall-cmd --reload
fi

echo "Services and firewall rules removed. Data left in place under /var/lib/officepresence and /opt/officepresence."
