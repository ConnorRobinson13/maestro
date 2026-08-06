#!/usr/bin/env bash
set -euo pipefail

UNIT_DIR=/etc/systemd/system
INFRA_DIR=/opt/maestro/infra

# Copy unit files
cp maestro-start.service maestro-start.timer \
   maestro-backup.service maestro-backup.timer \
   maestro-shutdown.service maestro-shutdown.timer \
   "$UNIT_DIR/"

systemctl daemon-reload

# Enable and start timers
systemctl enable --now maestro-start.timer
systemctl enable --now maestro-shutdown.timer
systemctl enable --now maestro-backup.timer

echo "Timers installed. Status:"
systemctl status maestro-start.timer --no-pager
systemctl status maestro-shutdown.timer --no-pager
systemctl status maestro-backup.timer --no-pager
