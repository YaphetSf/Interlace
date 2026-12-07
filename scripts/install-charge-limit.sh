#!/usr/bin/env bash
# Hold the battery at 80% - see SERVER.md. Installs:
#
#   /etc/udev/rules.d/90-interlace-charge-limit.rules - sets the SMC charge limit when macsmc-battery appears
#
# Needs the 7.3+ t2 kernel (macsmc_power). Run with sudo.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "Run with sudo: sudo $0" >&2
    exit 1
fi

LIMIT="${LIMIT:-80}"
RULE=/etc/udev/rules.d/90-interlace-charge-limit.rules

echo "==> $RULE (limit ${LIMIT}%)"
cat > "$RULE" <<EOF
ACTION=="add", SUBSYSTEM=="power_supply", KERNEL=="macsmc-battery", ATTR{charge_control_end_threshold}="$LIMIT"
EOF

udevadm control --reload
udevadm trigger --action=add --subsystem-match=power_supply --sysname-match=macsmc-battery
udevadm settle
echo "==> charge_control_end_threshold: $(cat /sys/class/power_supply/macsmc-battery/charge_control_end_threshold)"
