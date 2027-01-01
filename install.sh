#!/usr/bin/env bash
# FreePanel installer. Turns a fresh Ubuntu 24.04, Ubuntu 26.04 or Debian 13 server into a web hosting server with a control panel.
#
#   sudo bash freepanel-install.sh
#
# Unattended:
#   sudo bash freepanel-install.sh --yes --hostname server.example.com --email you@example.com --agree-le-tos
#
# Options: --hostname NAME  --email ADDRESS  --ip ADDRESS  --ns1 NAME  --ns2 NAME  --admin NAME (default: admin)
#          --agree-le-tos (accept the Let's Encrypt subscriber agreement, needed for free certificates)
#          --no-firewall  --force (skip the fresh-server check)  --yes (no questions)
# Running it again on an installed server upgrades the panel and repairs its service configuration.
set -Eeuo pipefail
HOSTNAME_ARG= EMAIL= IP= NS1= NS2= ADMIN=admin LE=0 FW=1 FORCE=0 YES=0
LOG=/var/log/freepanel-install.log
B=$'\e[1m' G=$'\e[32m' R=$'\e[31m' N=$'\e[0m'
die() { echo "${R}Error:${N} $*" >&2; exit 1; }
step() { echo "${G}==>${N} ${B}$*${N}"; echo "== $(date -Is) $*" >>"$LOG"; }
while [ $# -gt 0 ]; do case $1 in
  --hostname) HOSTNAME_ARG=${2:?}; shift;; --email) EMAIL=${2:?}; shift;; --ip) IP=${2:?}; shift;; --ns1) NS1=${2:?}; shift;; --ns2) NS2=${2:?}; shift;;
  --admin) ADMIN=${2:?}; shift;; --agree-le-tos) LE=1;; --no-firewall) FW=0;; --force) FORCE=1;; --yes|-y) YES=1;;
  -h|--help) sed -n '2,14p' "$0" | sed 's/^# \?//'; exit 0;; *) die "Unknown option $1 (see --help)";; esac; shift; done

# ---- banner: the first thing shown
echo "$G"
cat <<'X'
===================================================================
|                                                                 |
|  FFFFF  RRRR   EEEEE  EEEEE  PPPP    AAA   N   N  EEEEE  L      |
|  F      R   R  E      E      P   P  A   A  NN  N  E      L      |
|  FFFF   RRRR   EEEE   EEEE   PPPP   AAAAA  N N N  EEEE   L      |
|  F      R  R   E      E      P      A   A  N  NN  E      L      |
|  F      R   R  EEEEE  EEEEE  P      A   A  N   N  EEEEE  LLLLL  |
|                                                                 |
===================================================================
X
echo "$N"

[ "$(id -u)" = 0 ] || die "Run this as root, for example: sudo bash $0"
[ -d /run/systemd/system ] || die "This server is not running systemd"
. /etc/os-release
case "$ID-$VERSION_ID" in ubuntu-24.04|ubuntu-26.04|debian-13) ;; *) [ $FORCE = 1 ] || die "FreePanel supports Ubuntu 24.04, Ubuntu 26.04 and Debian 13; this is $PRETTY_NAME. Use --force to try anyway";; esac
UPGRADE=0; [ -f /etc/freepanel/installed ] && UPGRADE=1
if [ ! -f /var/lib/freepanel/panel.db ] && [ $FORCE = 0 ]; then   # a database without the marker is an interrupted install: carry on
  for p in apache2 nginx mariadb-server mysql-server postfix dovecot-core bind9; do
    dpkg-query -W -f='${Status}' $p 2>/dev/null | grep -q 'ok installed' && die "$p is already installed. FreePanel takes over the web, mail, DNS and database configuration, so it needs a fresh server. Use --force only if nothing here matters"
  done
fi
MEM=$(awk '/MemTotal/{print int($2/1024)}' /proc/meminfo); [ "$MEM" -ge 900 ] || die "At least 1 GB of memory is needed (2 GB recommended)"
[ "$(df --output=avail -m / | tail -1)" -ge 5000 ] || die "At least 5 GB of free disk space is needed"
install -m 600 /dev/null "$LOG" 2>/dev/null || true
trap 'echo "${R}Installation stopped at line $LINENO.${N} The last lines of $LOG:"; tail -n 15 "$LOG"' ERR

# ---- where the panel's files come from: next to this script, or embedded in it
SELF=$(readlink -f "$0"); SRC=$(dirname "$SELF")
WORK=$(mktemp -d); trap 'rm -rf "$WORK"' EXIT
if grep -aq '^__PAYLOAD__$' "$SELF"; then sed '1,/^__PAYLOAD__$/d' "$SELF" | base64 -d | tar -xz -C "$WORK"; SRC=$WORK; fi
[ -f "$SRC/freepanel/agent.py" ] || die "The panel's files are missing. Use the complete freepanel-install.sh"

# ---- questions
fqdn() { [[ $1 =~ ^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}$ ]]; }
if [ $UPGRADE = 0 ]; then
  if [ -z "$IP" ]; then
    IP=$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -1)
    if [[ $IP =~ ^(10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.) ]]; then P=$(curl -4fsS -m 8 https://api.ipify.org 2>/dev/null || true); [[ $P =~ ^[0-9.]+$ ]] && IP=$P; fi
  fi
  D=$(hostname -f 2>/dev/null || hostname); fqdn "$D" || D=
  if [ $YES = 0 ] && [ -t 0 ]; then
    echo "${B}FreePanel setup${N}"; echo "The hostname should be a name of its own, such as server.example.com, not a site you plan to host."
    while ! fqdn "$HOSTNAME_ARG"; do read -rp "Server hostname${D:+ [$D]}: " HOSTNAME_ARG; HOSTNAME_ARG=${HOSTNAME_ARG:-$D}; HOSTNAME_ARG=${HOSTNAME_ARG,,}; done
    [ -n "$EMAIL" ] || read -rp "Your email (for certificate and system notices): " EMAIL
    read -rp "Public IP address [$IP]: " x; IP=${x:-$IP}
    if [ -z "$NS1$NS2" ]; then
      echo "To run DNS for your sites here, give a domain you own and it will use ns1 and ns2 under it. You can also do this later."
      while read -rp "Domain for your nameservers, such as example.com (Enter to skip): " x; x=${x,,}; [ -n "$x" ]; do fqdn "$x" && { NS1=ns1.$x NS2=ns2.$x; break; }; done
    fi
    [ $LE = 1 ] || { read -rp "Accept the Let's Encrypt subscriber agreement (letsencrypt.org/repository) for free certificates? [y/N] " x; [[ $x =~ ^[Yy] ]] && LE=1; }
  fi
  HOSTNAME_ARG=${HOSTNAME_ARG:-$D}; HOSTNAME_ARG=${HOSTNAME_ARG,,}
  fqdn "$HOSTNAME_ARG" || die "Give a full hostname with --hostname server.example.com"
  [[ $IP =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "Could not work out the server's IPv4 address; use --ip"
  NS1=${NS1:-$HOSTNAME_ARG}   # every zone needs one that exists; without nameservers of your own that is this server
fi

# ---- packages
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 LC_ALL=C.UTF-8
apt_() { apt-get -y -o Dpkg::Options::=--force-confold -o DPkg::Lock::Timeout=300 "$@" >>"$LOG" 2>&1; }
# The PHP repository that Updates & Software can add (and its frozen predecessor on Launchpad) also carries newer "default PHP" packages, which would move webmail
# and every new site to another PHP version. Only the versions someone asks for should come from there.
mkdir -p /etc/apt/preferences.d
for o in "release o=LP-PPA-ondrej-php" "origin packages.sury.org"; do
  printf 'Package: php-common\nPin: %s\nPin-Priority: 500\n\nPackage: src:php-defaults php-imagick\nPin: %s\nPin-Priority: 1\n\n' "$o" "$o"
done >/etc/apt/preferences.d/freepanel-php
step "Refreshing package lists"; apt_ update
if [ "$ID" = ubuntu ] && ! apt-cache show libapache2-mpm-itk >/dev/null 2>&1; then apt_ install software-properties-common; add-apt-repository -y universe >>"$LOG" 2>&1; apt_ update; fi
PHPV=$(apt-cache depends php-fpm | grep -oE 'php[0-9]+\.[0-9]+-fpm' | head -1 | grep -oE '[0-9]+\.[0-9]+') || die "No PHP package was found; see $LOG"   # the system's own version
debconf-set-selections <<X
postfix postfix/main_mailer_type select No configuration
phpmyadmin phpmyadmin/dbconfig-install boolean false
phpmyadmin phpmyadmin/reconfigure-webserver multiselect
roundcube-core roundcube/dbconfig-install boolean true
roundcube-core roundcube/database-type select sqlite3
roundcube-core roundcube/reconfigure-webserver multiselect
X
step "Installing web, database, mail, DNS and FTP software (a few minutes)"
apt_ install --no-install-recommends \
  apache2 apache2-utils libapache2-mpm-itk libapache2-mod-security2 modsecurity-crs ssl-cert \
  php-fpm php-cli php-mysql php-pgsql php-sqlite3 php-curl php-gd php-intl php-mbstring php-xml php-zip php-bcmath php-soap php$PHPV-imagick php-bz2 php-gmp \
  mariadb-server mariadb-client bind9 bind9-utils bind9-dnsutils iputils-ping \
  postfix libsasl2-modules dovecot-core dovecot-imapd dovecot-pop3d dovecot-lmtpd dovecot-sieve dovecot-managesieved rspamd pure-ftpd \
  roundcube-core roundcube-sqlite3 roundcube-plugins phpmyadmin \
  certbot openssl fail2ban python3-systemd ufw cron logrotate quota tzdata hostname \
  git curl rsync unzip zip bzip2 xz-utils zstd rclone restic composer goaccess qrencode node-xterm nodejs npm python3-venv \
  python3 gunicorn openssh-server openssh-client sudo ca-certificates procps psmisc util-linux
chmod 755 /run/php 2>/dev/null || true

# ---- panel files
step "Installing the panel"
id freepanel >/dev/null 2>&1 || useradd -r -M -d /nonexistent -s /usr/sbin/nologin freepanel
LIB=/usr/local/lib/freepanel; mkdir -p $LIB; rm -rf $LIB/freepanel.new; cp -r "$SRC/freepanel" $LIB/freepanel.new
rm -rf $LIB/freepanel $LIB/freepanel.new/__pycache__; mv $LIB/freepanel.new $LIB/freepanel
chown -R root:root $LIB; find $LIB -type d -exec chmod 755 {} +; find $LIB -type f -exec chmod 644 {} +
printf '#!/bin/sh\nexec /usr/local/bin/freepanel call admin.cert_renewed\n' >$LIB/freepanel/cert-hook.sh; chmod 755 $LIB/freepanel/cert-hook.sh
printf '#!/bin/sh\nPYTHONPATH=%s exec /usr/bin/python3 -P -m freepanel.cli "$@"\n' $LIB >/usr/local/bin/freepanel; chmod 755 /usr/local/bin/freepanel
install -d -m 700 /var/lib/freepanel /var/backups/freepanel; install -d -m 755 /etc/freepanel /etc/freepanel/ssl /etc/freepanel/ssl/self /etc/freepanel/ssl/custom
install -d -m 755 /var/www/freepanel-acme /var/www/freepanel-default /etc/apache2/freepanel /var/lib/freepanel-apps /var/lib/freepanel-sieve
install -d -m 750 -g adm /var/log/freepanel-web; install -d -m 700 -o www-data -g www-data /var/lib/freepanel-sso
install -d -m 750 -g postfix /etc/postfix/freepanel; install -d -m 755 -o bind -g bind /var/lib/bind/freepanel /var/lib/bind/freepanel/keys; install -d -m 750 -o _rspamd -g _rspamd /var/lib/rspamd/dkim
touch /etc/postfix/freepanel/{domains,mailboxes,aliases} /etc/dovecot/freepanel.passwd /etc/bind/freepanel.conf
chgrp postfix /etc/postfix/freepanel/{domains,mailboxes,aliases}; chgrp dovecot /etc/dovecot/freepanel.passwd; chmod 640 /etc/postfix/freepanel/{domains,mailboxes,aliases} /etc/dovecot/freepanel.passwd
page() { printf '<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width"><title>%s</title><body style="font:18px/1.5 system-ui;max-width:32em;margin:20vh auto;padding:0 1em;color:#22303c"><h1>%s</h1><p>%s</p>\n' "$1" "$1" "$2"; }
page "Nothing here yet" "This server is running, but no website is set up at this address." >/var/www/freepanel-default/index.html
page "Account suspended" "This website is temporarily unavailable. If it is yours, please contact your hosting provider." >/var/www/freepanel-default/suspended.html

PYTHONPATH=$LIB HD_HOST=$HOSTNAME_ARG HD_IP=$IP HD_NS1=$NS1 HD_NS2=$NS2 HD_EMAIL=$EMAIL HD_LE=$LE HD_UP=$UPGRADE python3 -P - >>"$LOG" 2>&1 <<'X'
import os, json
from freepanel.core import *
from freepanel import system
init_db(); e = os.environ
if e["HD_UP"] == "0":
    for k, v in (("hostname", "HOST"), ("ip", "IP"), ("ns1", "NS1"), ("ns2", "NS2"), ("admin_email", "EMAIL"), ("le_agree", "LE")): set_setting(k, e["HD_" + v])
    for k, v in (("brand", "FreePanel"), ("backup_on", "1"), ("backup_hour", "2"), ("backup_keep", "7")): set_setting(k, v)
    if not q("SELECT 1 FROM packages"):
        base = {k: v[1] for k, v in LIMITS.items()}
        for n, o in (("Starter", dict(disk_mb=2000, domains=1, mailboxes=10, databases=2, apps=0)), ("Standard", {}), ("Unlimited", {k: -1 for k in base} | dict(shell=1, php_workers=20, php_memory=512, mail_hour=1000))):
            ex("INSERT INTO packages(name,limits) VALUES(?,?)", n, json.dumps({**base, **o}))
set_setting("fs_quota", "1" if "is on" in run(["quotaon", "-p", "-u", "/home"], check=False).stdout else "0")
system.server_cert(setting("hostname"))
X
get() { python3 -c 'import sqlite3,sys;r=sqlite3.connect("/var/lib/freepanel/panel.db").execute("select value from settings where key=?",(sys.argv[1],)).fetchone();print(r[0] if r else "")' "$1"; }
HOST=$(get hostname); IP=$(get ip)

# ---- web server
step "Configuring the web server"
hostnamectl set-hostname "$HOST" >>"$LOG" 2>&1 || true
grep -qw "$HOST" /etc/hosts || echo "127.0.1.1 $HOST ${HOST%%.*}" >>/etc/hosts
{ a2dismod -f mpm_event mpm_worker 'php*'; a2dissite 000-default default-ssl; a2disconf phpmyadmin roundcube; } >>"$LOG" 2>&1 || true
a2enmod mpm_prefork mpm_itk ssl rewrite headers expires deflate proxy proxy_fcgi proxy_http proxy_wstunnel setenvif security2 cgi >>"$LOG" 2>&1
rm -f /etc/apache2/sites-enabled/000-default.conf
cp $LIB/freepanel/etc/apache.conf /etc/apache2/conf-available/freepanel.conf; a2enconf freepanel >>"$LOG"
sed -e "s|@HOST@|$HOST|g; s|@LIB@|$LIB/freepanel|g; s|@PHP@|$PHPV|g" $LIB/freepanel/etc/apache-default.conf >/etc/apache2/freepanel/000-default.conf
sed 's/^SecRuleEngine .*/SecRuleEngine Off/' /etc/modsecurity/modsecurity.conf-recommended >/etc/modsecurity/modsecurity.conf   # sites opt in from the panel
cat >/etc/logrotate.d/freepanel <<'X'
/var/log/freepanel-web/*.log {
    daily
    rotate 14
    missingok
    notifempty
    compress
    delaycompress
    sharedscripts
    postrotate
        systemctl reload apache2 >/dev/null 2>&1 || true
    endscript
}
X

# ---- phpMyAdmin and webmail
cat >/etc/phpmyadmin/conf.d/freepanel.php <<'X'
<?php
$i = 2;
$cfg['Servers'][$i] = ['auth_type' => 'signon', 'host' => 'localhost', 'SignonSession' => 'FreepanelSignon', 'SignonURL' => '/phpmyadmin/freepanel-signon.php', 'LogoutURL' => '/phpmyadmin/index.php?server=1', 'AllowNoPassword' => false, 'SignonCookieParams' => ['path' => '/phpmyadmin/', 'secure' => true, 'httponly' => true, 'samesite' => 'Lax'], 'verbose' => 'Panel sign-in'];
$cfg['Servers'][1]['AllowRoot'] = false;
$cfg['ServerDefault'] = 1; $cfg['VersionCheck'] = false; $cfg['SendErrorReports'] = 'never';
X
cat >/etc/roundcube/freepanel.inc.php <<X
<?php
\$config['imap_host'] = 'ssl://localhost:993'; \$config['smtp_host'] = 'ssl://localhost:465'; \$config['smtp_user'] = '%u'; \$config['smtp_pass'] = '%p';
// These connections stay on this machine, where the certificate's name cannot match "localhost"
\$config['imap_conn_options'] = \$config['smtp_conn_options'] = ['ssl' => ['verify_peer' => false, 'verify_peer_name' => false]];
\$config['product_name'] = 'Webmail'; \$config['plugins'] = ['archive', 'zipdownload', 'managesieve']; \$config['managesieve_host'] = 'tls://localhost:4190';
\$config['managesieve_conn_options'] = ['ssl' => ['verify_peer' => false, 'verify_peer_name' => false]]; \$config['use_https'] = true;
X
chown root:www-data /etc/roundcube/freepanel.inc.php; chmod 640 /etc/roundcube/freepanel.inc.php
grep -q freepanel.inc.php /etc/roundcube/config.inc.php || echo "include '/etc/roundcube/freepanel.inc.php';" >>/etc/roundcube/config.inc.php

# Roundcube's cleanup jobs need the same array_first() workaround as its PHP pool below
for j in gc cleandb; do
  if [ -f /usr/lib/systemd/system/roundcube-$j.service ]; then
    mkdir -p /etc/systemd/system/roundcube-$j.service.d
    printf '[Service]\nExecStart=\nExecStart=/usr/bin/php -d disable_functions=array_first /usr/share/roundcube/bin/%s.sh\n' $j >/etc/systemd/system/roundcube-$j.service.d/freepanel.conf
  fi
done
systemctl daemon-reload; systemctl reset-failed roundcube-gc.service roundcube-cleandb.service 2>/dev/null || true

# Webmail gets its own PHP pool. PHP 8.5 added array_first(), which the packaged Roundcube also defines; disabling the
# built-in one lets Roundcube define its own. On other PHP versions this has no effect.
for f in /etc/php/*/fpm/pool.d/freepanel-webmail.conf; do   # when webmail changes PHP version, the old one has to let go of the socket first
  v=$(echo "$f" | cut -d/ -f4); [ -f "$f" ] && [ "$v" != "$PHPV" ] && { rm -f "$f"; systemctl restart "php$v-fpm" || true; }
done
cat >/etc/php/$PHPV/fpm/pool.d/freepanel-webmail.conf <<'X'
[freepanel-webmail]
user = www-data
group = www-data
listen = /run/php/freepanel-webmail.sock
listen.owner = www-data
listen.group = www-data
listen.mode = 0600
pm = ondemand
pm.max_children = 15
php_admin_value[disable_functions] = array_first
php_admin_value[upload_max_filesize] = 30M
php_admin_value[post_max_size] = 35M
X

# ---- DNS
step "Configuring DNS"
cat >/etc/bind/named.conf.options <<'X'
// Generated by FreePanel: authoritative for hosted domains, recursive only for this machine
options {
    directory "/var/cache/bind";
    recursion yes;
    allow-recursion { localhost; };
    allow-query-cache { localhost; };
    allow-transfer { none; };
    dnssec-validation auto;
    version none;
    listen-on { any; };
    listen-on-v6 { any; };
};
X
grep -q freepanel.conf /etc/bind/named.conf.local || echo 'include "/etc/bind/freepanel.conf";' >>/etc/bind/named.conf.local

# ---- mail
step "Configuring email"
[ -f /etc/postfix/main.cf ] || printf 'compatibility_level = 3.6\n' >/etc/postfix/main.cf
echo "$HOST" >/etc/mailname
postconf -e "myhostname = $HOST" 'myorigin = $myhostname' 'mydestination = $myhostname, localhost' 'mynetworks = 127.0.0.0/8 [::1]/128' 'inet_interfaces = all' 'inet_protocols = all' \
  'alias_maps = hash:/etc/aliases' 'alias_database = hash:/etc/aliases' 'recipient_delimiter = +' 'message_size_limit = 52428800' 'mailbox_size_limit = 0' 'virtual_mailbox_limit = 0' 'biff = no' 'smtpd_banner = $myhostname ESMTP' 'disable_vrfy_command = yes' \
  'virtual_mailbox_domains = texthash:/etc/postfix/freepanel/domains' 'virtual_mailbox_maps = texthash:/etc/postfix/freepanel/mailboxes' 'virtual_alias_maps = texthash:/etc/postfix/freepanel/aliases' 'virtual_transport = lmtp:unix:private/dovecot-lmtp' \
  'smtpd_tls_cert_file = /etc/freepanel/ssl/server.crt' 'smtpd_tls_key_file = /etc/freepanel/ssl/server.key' 'smtpd_tls_security_level = may' 'smtp_tls_CApath = /etc/ssl/certs' 'smtpd_tls_mandatory_protocols = >=TLSv1.2' 'smtpd_tls_auth_only = yes' \
  'smtpd_sasl_type = dovecot' 'smtpd_sasl_path = private/auth' 'smtpd_sasl_auth_enable = no' 'smtpd_helo_required = yes' \
  'smtpd_relay_restrictions = permit_mynetworks, reject_unauth_destination' 'smtpd_recipient_restrictions = permit_mynetworks, reject_unauth_destination, reject_non_fqdn_recipient' 'smtpd_sender_restrictions = permit_mynetworks, reject_non_fqdn_sender, reject_unknown_sender_domain' \
  'smtpd_sender_login_maps = texthash:/etc/postfix/freepanel/aliases' 'smtpd_milters = inet:127.0.0.1:11332' 'non_smtpd_milters = inet:127.0.0.1:11332' 'milter_default_action = accept' 'milter_protocol = 6' 'smtpd_policy_service_default_action = DUNNO'
[ -f /etc/aliases ] || printf 'postmaster: root\n' >/etc/aliases
newaliases >>"$LOG" 2>&1
postconf -e 'freepanel_send_limit = check_policy_service unix:private/freepanel-policy'
SUB='-o smtpd_sasl_auth_enable=yes -o smtpd_client_restrictions=permit_sasl_authenticated,reject -o smtpd_sender_restrictions=reject_sender_login_mismatch,permit_sasl_authenticated,reject -o smtpd_relay_restrictions=permit_sasl_authenticated,reject -o smtpd_recipient_restrictions=permit_sasl_authenticated,reject -o smtpd_end_of_data_restrictions=$freepanel_send_limit'
postconf -M "submission/inet=submission inet n - y - - smtpd -o syslog_name=postfix/submission -o smtpd_tls_security_level=encrypt $SUB"
postconf -M "submissions/inet=submissions inet n - y - - smtpd -o syslog_name=postfix/submissions -o smtpd_tls_wrappermode=yes $SUB"
[ -f /etc/dovecot/dovecot.conf.dist ] || cp /etc/dovecot/dovecot.conf /etc/dovecot/dovecot.conf.dist
case "$(dovecot --version)" in 2.3*) V=2.3;; *) V=2.4;; esac
cp $LIB/freepanel/etc/dovecot-$V.conf /etc/dovecot/dovecot.conf; doveconf -n >>"$LOG" 2>&1
cat >/etc/rspamd/local.d/dkim_signing.conf <<'X'
path = "/var/lib/rspamd/dkim/$domain.$selector.key";
selector = "freepanel";
use_domain = "header";
use_esld = false;
sign_local = true;
sign_authenticated = true;
allow_username_mismatch = true;
allow_hdrfrom_mismatch_sign_networks = true;
X
printf 'reject = 15;\nadd_header = 6;\ngreylist = null;\n' >/etc/rspamd/local.d/actions.conf
printf 'use = ["authentication-results", "x-spam-status"];\n' >/etc/rspamd/local.d/milter_headers.conf
printf 'enabled = false;\n' | tee /etc/rspamd/local.d/greylist.conf >/etc/rspamd/local.d/history_redis.conf

# ---- FTP
step "Configuring FTP, protection and the panel's services"
F=/etc/pure-ftpd
w() { echo "$2" >"$F/conf/$1"; }
w ChrootEveryone yes; w NoAnonymous yes; w PAMAuthentication no; w UnixAuthentication no; w PureDB $F/pureftpd.pdb; w TLS 2; w PassivePortRange "30000 30100"; w DontResolve yes; w MinUID 1000; w MaxClientsPerIP 10; w Umask "133 022"; w AllowUserFXP no; w ProhibitDotFilesWrite no
ip -4 addr | grep -qF "inet $IP/" || w ForcePassiveIP "$IP"
ln -sf ../conf/PureDB $F/auth/50puredb; rm -f $F/auth/65unix $F/auth/70pam
[ -f $F/pureftpd.passwd ] || install -m 600 /dev/null $F/pureftpd.passwd; pure-pw mkdb $F/pureftpd.pdb -f $F/pureftpd.passwd >>"$LOG" 2>&1 || true

# ---- SSH: accounts without SSH access are refused outright, so they cannot open tunnels either
groupadd -r -f freepanel-nossh; mkdir -p /etc/ssh/sshd_config.d /run/sshd; S=/etc/ssh/sshd_config.d/freepanel.conf
printf '# Generated by FreePanel. Hosting accounts without SSH access.\nDenyGroups freepanel-nossh\n' >$S
if ! sshd -t >>"$LOG" 2>&1; then rm -f $S; echo "SSH's own configuration has an error, so accounts without SSH access could not be blocked. Run: sshd -t"
elif ! sshd -T 2>/dev/null | grep -q '^denygroups.*freepanel-nossh'; then echo "Add this line to /etc/ssh/sshd_config to block accounts without SSH access: DenyGroups freepanel-nossh"; fi
systemctl try-reload-or-restart ssh >>"$LOG" 2>&1 || true

# ---- brute-force protection
printf '[Definition]\nfailregex = login failed for .* from <HOST>$\nignoreregex =\n' >/etc/fail2ban/filter.d/freepanel.conf
cat >/etc/fail2ban/jail.d/freepanel.conf <<'X'
[DEFAULT]
backend = systemd
bantime = 1h
findtime = 10m
maxretry = 6
[sshd]
enabled = true
journalmatch = SYSLOG_IDENTIFIER=sshd + SYSLOG_IDENTIFIER=sshd-session
[postfix-sasl]
enabled = true
filter = postfix[mode=auth]
port = 25,465,587
journalmatch = SYSLOG_IDENTIFIER=postfix/submission/smtpd + SYSLOG_IDENTIFIER=postfix/submissions/smtpd + SYSLOG_IDENTIFIER=postfix/smtpd
[dovecot]
enabled = true
journalmatch = _SYSTEMD_UNIT=dovecot.service
[pure-ftpd]
enabled = true
journalmatch = SYSLOG_IDENTIFIER=pure-ftpd
[freepanel]
enabled = true
filter = freepanel
port = 2083,2087
maxretry = 10
journalmatch = _SYSTEMD_UNIT=freepanel-agent.service
X

# ---- systemd
[ -f /proc/net/if_inet6 ] && A='[::]' || A=0.0.0.0
cat >/etc/systemd/system/freepanel-agent.service <<X
[Unit]
Description=FreePanel agent
After=network.target mariadb.service
[Service]
Environment=PYTHONPATH=$LIB PYTHONUNBUFFERED=1
ExecStart=/usr/bin/python3 -P -m freepanel.agent
RuntimeDirectory=freepanel
Restart=always
RestartSec=2
TimeoutStopSec=10
[Install]
WantedBy=multi-user.target
X
cat >/etc/systemd/system/freepanel-web.service <<X
[Unit]
Description=FreePanel web interface
After=network.target freepanel-agent.service
[Service]
User=freepanel
Group=freepanel
Environment=PYTHONPATH=$LIB PYTHONDONTWRITEBYTECODE=1
ExecStart=/usr/bin/gunicorn --chdir / --worker-class gthread --workers 2 --threads 24 --timeout 120 --keep-alive 15 --bind $A:2083 --bind $A:2087 --certfile /etc/freepanel/ssl/server.crt --keyfile /etc/freepanel/ssl/server.key --worker-tmp-dir /dev/shm$(gunicorn --help 2>/dev/null | grep -q -- --no-control-socket && echo " --no-control-socket") freepanel.web:app
Restart=always
RestartSec=2
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=no
CapabilityBoundingSet=
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
[Install]
WantedBy=multi-user.target
X
systemctl daemon-reload; systemctl start certbot.timer >>"$LOG" 2>&1 || true
systemctl enable apache2 "php$PHPV-fpm" mariadb named postfix dovecot rspamd pure-ftpd cron fail2ban ssh certbot.timer freepanel-agent freepanel-web >>"$LOG" 2>&1 || true
apache2ctl configtest >>"$LOG" 2>&1; named-checkconf >>"$LOG" 2>&1; postfix check >>"$LOG" 2>&1
for s in "php$PHPV-fpm" mariadb apache2 named postfix dovecot rspamd pure-ftpd cron freepanel-agent; do systemctl restart $s >>"$LOG" 2>&1 || die "$s did not start; see: journalctl -u $s"; done
for _ in $(seq 40); do [ -S /run/freepanel/agent.sock ] && break; sleep .25; done
systemctl restart freepanel-web fail2ban >>"$LOG" 2>&1
if [ $FW = 1 ] && [ $UPGRADE = 0 ]; then
  for p in $( (sshd -T 2>/dev/null || true) | awk '/^port /{print $2}') 22; do ufw allow $p/tcp; done >>"$LOG" 2>&1
  for p in 80/tcp 443/tcp 53 21/tcp 30000:30100/tcp 25/tcp 465/tcp 587/tcp 110/tcp 143/tcp 993/tcp 995/tcp 4190/tcp 2083/tcp 2087/tcp; do ufw allow $p; done >>"$LOG" 2>&1
  ufw --force enable >>"$LOG" 2>&1 || echo "The firewall could not be enabled here; continuing without it."
fi
if [ $UPGRADE = 1 ]; then freepanel rebuild; echo; echo "${G}FreePanel has been updated.${N} https://$HOST:2087"; exit 0; fi
if [ "$NS1" = "$HOSTNAME_ARG" ]; then NS_NOTE="To run DNS for your domains here, set nameservers under a domain you own in Server settings.
  Or keep DNS where it is now and point your domains to $IP."
else NS_NOTE="Create the nameserver${NS2:+s} $NS1${NS2:+ and $NS2} at your domain registrar, pointing to $IP."; fi
PASS=${FREEPANEL_PASSWORD:-$(openssl rand -base64 24 | tr -dc 'A-Za-z0-9' | cut -c1-20)}
FREEPANEL_PASSWORD=$PASS freepanel admin "$ADMIN" ${EMAIL:+--email "$EMAIL"} >>"$LOG"
touch /etc/freepanel/installed
cat <<X

${G}${B}FreePanel is ready.${N}

  Server Manager   https://$IP:2087   (or https://$HOST:2087 once DNS is set)
  Username         $ADMIN
  Password         $PASS

  Hosting accounts sign in at port 2083.
  Your browser will warn about the certificate until you issue one under Server settings.
  $NS_NOTE
  Lost the password later? Run: freepanel admin $ADMIN

X
exit 0
