#!/bin/bash
# Runs two FreePanel servers side by side in containers, for tests/failover.py. For a throwaway machine only, as root.
# It needs systemd-container and an installed FreePanel without accounts, copied to /var/lib/machines/fpa:
#   rsync -aHAXx --exclude=/{proc,sys,dev,run,tmp,mnt}/* --exclude=/var/lib/{machines,fp} / /var/lib/machines/fpa/
# Then: cp tests/failover.sh /root/rig.sh; bash /root/rig.sh up; python3 tests/failover.py
R=/var/lib/fp; B=/var/lib/machines/fpa;
boot() { n=$1; umount /run/systemd/nspawn/unix-export/fp$n 2>/dev/null; rm -rf /run/systemd/nspawn/unix-export/fp$n; systemd-run --unit=fp-$n --collect -p Delegate=yes -p KillMode=mixed systemd-nspawn -q --keep-unit -D $R/$n/root -M fp$n --network-namespace-path=/run/netns/$n --register=no --resolv-conf=off --timezone=off --capability=all -b >/dev/null 2>&1; }
pid() { P=$(systemctl show -p MainPID --value fp-$1); [ "${P:-0}" -gt 1 ] && pgrep -P $P | head -1; }
in_() { n=$1; shift; p=$(pid $n); [ -n "$p" ] && [ "$(readlink /proc/$p/ns/mnt)" != "$(readlink /proc/self/ns/mnt)" ] && [ "$(readlink /proc/$p/ns/pid)" != "$(readlink /proc/self/ns/pid)" ] || { echo "container $n is not running" >&2; return 97; }
  nsenter -t $p -a -- "$@"; }
case $1 in
up)
  for n in a b; do systemctl stop fp-$n 2>/dev/null; umount $R/$n/root 2>/dev/null; ip netns del $n 2>/dev/null; rm -rf $R/$n; done
  ip link show brfp >/dev/null 2>&1 || { ip link add brfp type bridge; ip addr add 10.99.0.254/24 dev brfp; ip link set brfp up; }
  sysctl -qw net.bridge.bridge-nf-call-iptables=0 2>/dev/null
  sysctl -qw net.ipv4.ip_forward=1; iptables -t nat -C POSTROUTING -s 10.99.0.0/24 ! -d 10.99.0.0/24 -j MASQUERADE 2>/dev/null || iptables -t nat -A POSTROUTING -s 10.99.0.0/24 ! -d 10.99.0.0/24 -j MASQUERADE
  i=0; for n in a b; do i=$((i+1)); mkdir -p $R/$n/{up,work,root}; mount -t overlay o -o lowerdir=$B,upperdir=$R/$n/up,workdir=$R/$n/work $R/$n/root
    ip link del v$n 2>/dev/null; for _ in $(seq 20); do ip link show v$n >/dev/null 2>&1 || break; sleep .5; done
    ip netns add $n; ip link add v$n type veth peer name eth0 netns $n; ip link set v$n master brfp up; ip -n $n addr add 10.99.0.$i/24 dev eth0; ip -n $n link set eth0 up; ip -n $n link set lo up; ip -n $n route add default via 10.99.0.254
    T=$R/$n/root; rm -f $T/etc/ssh/ssh_host_* $T/etc/wsl.conf; ssh-keygen -A -f $T >/dev/null; systemd-id128 new >$T/etc/machine-id
    h=s$i.panel.test; echo $h >$T/etc/hostname; printf "127.0.0.1 localhost\n127.0.1.1 $h\n" >$T/etc/hosts; rm -f $T/etc/resolv.conf; echo "nameserver 127.0.0.1" >$T/etc/resolv.conf
    sqlite3 $T/var/lib/freepanel/panel.db "update settings set value='$h' where key='hostname'; update dns set value='10.99.0.$i' where type='A' and value=(select value from settings where key='ip'); update settings set value='10.99.0.$i' where key='ip'" 2>/dev/null || python3 - $T $h 10.99.0.$i <<'P'
import sqlite3,sys
c=sqlite3.connect(sys.argv[1]+"/var/lib/freepanel/panel.db"); old=c.execute("select value from settings where key='ip'").fetchone()[0]
c.execute("update dns set value=? where value=?",(sys.argv[3],old)); c.execute("update dns set value=replace(value,?,?) where type='TXT'",(old,sys.argv[3])); c.execute("update settings set value=? where key='hostname'",(sys.argv[2],)); c.execute("update settings set value=? where key='ip'",(sys.argv[3],)); c.commit()
P
    rm -f $T/etc/systemd/system/multi-user.target.wants/{ufw,fail2ban}.service $T/etc/freepanel/ssl/server.*
    boot $n; done
  for n in a b; do for _ in $(seq 60); do in_ $n systemctl is-system-running 2>/dev/null | grep -qE 'running|degraded' && break; sleep 1; done; echo "$n: $(in_ $n systemctl is-system-running)"; in_ $n systemctl --failed --no-legend | cut -c1-90; done;;
boot) boot $2;;
kill) p=$(pid $2); [ -n "$p" ] && kill -9 $p; systemctl kill -s KILL fp-$2; sleep 1; systemctl stop fp-$2 2>/dev/null; true;;
*) n=$1; shift; in_ $n bash -c "$*";;
esac
