#!/bin/bash
# Installs the FreePanel witness on this machine: a small service that checks every few seconds which of two servers answers.
# It opens no ports, runs as an account without rights, and needs only Python 3.
#   Set up:  sudo bash freepanel-witness.sh
#   Remove:  sudo bash freepanel-witness.sh --remove
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run this with sudo."; exit 1; }
U=/etc/systemd/system/freepanel-witness.service
if [ "${1:-}" = --remove ]; then systemctl disable --now freepanel-witness 2>/dev/null || true; rm -f $U /usr/local/lib/freepanel-witness.py /etc/freepanel-witness.json; systemctl daemon-reload; echo "Removed."; exit 0; fi
command -v python3 >/dev/null || { echo "Python 3 is needed."; exit 1; }
umask 077
cat >/etc/freepanel-witness.json <<'FPCONFIG'
@CONFIG@
FPCONFIG
cat >/usr/local/lib/freepanel-witness.py <<'FPPROGRAM'
@PROGRAM@
FPPROGRAM
chmod 644 /usr/local/lib/freepanel-witness.py
cat >$U <<'FPUNIT'
[Unit]
Description=FreePanel witness
After=network-online.target
[Service]
DynamicUser=yes
StateDirectory=freepanel-witness
LoadCredential=config:/etc/freepanel-witness.json
ExecStart=/usr/bin/python3 -I /usr/local/lib/freepanel-witness.py ${CREDENTIALS_DIRECTORY}/config ${STATE_DIRECTORY}/state
Restart=always
RestartSec=5
[Install]
WantedBy=multi-user.target
FPUNIT
chmod 644 $U
systemctl daemon-reload; systemctl enable freepanel-witness; systemctl restart freepanel-witness; sleep 8
journalctl -u freepanel-witness -n 4 --no-pager -o cat
echo "The witness is running. Both servers should say \"answers\" above."
