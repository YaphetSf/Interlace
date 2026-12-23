#!/usr/bin/env bash
# Hold the battery at 80% - see SERVER.md. Installs:
#
#   1. /usr/local/libexec/interlace-charge-limit - writes the limit whenever the SMC does not have it
#   2. interlace-charge-limit.service            - keeps it running
#
# Needs the 7.3+ t2 kernel (macsmc_power). Run with sudo.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "Run with sudo: sudo $0" >&2
    exit 1
fi

LIMIT="${LIMIT:-80}"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "==> Installing /usr/local/libexec/interlace-charge-limit"
install -D -m 0755 "$SRC/interlace-charge-limit" /usr/local/libexec/interlace-charge-limit

echo "==> /etc/systemd/system/interlace-charge-limit.service (limit ${LIMIT}%)"
cat > /etc/systemd/system/interlace-charge-limit.service <<EOF
[Unit]
Description=Hold the battery's charge limit

[Service]
ExecStart=/usr/local/libexec/interlace-charge-limit $LIMIT
Restart=always
RestartSec=30

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable interlace-charge-limit.service
systemctl restart interlace-charge-limit.service
systemctl status interlace-charge-limit.service --no-pager --lines=3
