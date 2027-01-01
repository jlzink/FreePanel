#!/bin/bash
# usage: run.sh DISTRO [section ...]   runs sections side by side and prints failures plus totals
export WSL_UTF8=1 MSYS_NO_PATHCONV=1; D=$1; shift; APPS="app_wordpress app_joomla app_drupal app_backdrop app_grav app_phpbb app_flarum app_mybb app_mediawiki app_dokuwiki app_opencart app_moodle app_nextcloud app_piwigo app_matomo app_osticket app_freshrss"
[ "$1" = apps-all ] && set -- $APPS; S=${@:-auth web isolation ssh files mail data apps cpanel migrate staging admin relay alerts cloudflare malware postgres ips outage}; T=$(mktemp -d)
wsl.exe -d $D -u root -- sh -c 'cat > /root/e2e.py' < tests/e2e.py
# migrate uses the same domains as cpanel, so it waits for it. relay, alerts, cloudflare, malware, postgres and outage affect the whole server, so they run alone
for s in $S; do case $s in migrate|relay|alerts|cloudflare|malware|postgres|ips|outage) wait;; esac; wsl.exe -d $D -u root -- sh -c "exec timeout 400 python3 /root/e2e.py $s 2>&1" >$T/$s 2>$T/$s.wsl & while [ $(jobs -r | wc -l) -ge 8 ]; do sleep .3; done; done; wait
for s in $S; do echo "== $s: $(tail -1 $T/$s)"; grep -v -E '^  ok |^\[|^  \(|passed,|systemd user session' $T/$s; done; rm -rf $T
