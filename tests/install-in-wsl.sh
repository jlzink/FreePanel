#!/bin/bash
# usage: install-in-wsl.sh DISTRO  - runs the built installer unattended in a disposable WSL distro
export WSL_UTF8=1 MSYS_NO_PATHCONV=1
D=$1; IP=$(wsl.exe -d $D -u root -- sh -c "ip -4 -o addr show eth0" | sed -n 's/.*inet \([0-9.]*\).*/\1/p')
cat dist/freepanel-install.sh | wsl.exe -d $D -u root -- sh -c 'cat > /root/freepanel-install.sh'
time wsl.exe -d $D -u root -- env FREEPANEL_PASSWORD=Test-Passw0rd-1 bash /root/freepanel-install.sh --yes --no-firewall --hostname server.panel.test --email ops@example.com --ip $IP ${@:2}
