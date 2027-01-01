"""Server Manager: status, services, firewall, updates, settings; plus traffic accounting, statistics and the scheduler."""
import glob, json, os, re, shutil, socket, tempfile, threading, time, traceback
from .core import *
from . import web_sites, mail

SERVICES = [("apache2", "Web server"), ("mariadb", "MariaDB"), ("postgresql", "PostgreSQL"), ("named", "DNS server"), ("postfix", "Outgoing and incoming mail"), ("dovecot", "Mailboxes (IMAP/POP3)"), ("rspamd", "Spam filter and DKIM"),
            ("pure-ftpd", "FTP"), ("ssh", "SSH"), ("cron", "Scheduled jobs"), ("fail2ban", "Brute-force protection"), ("freepanel-agent", "Panel agent"), ("freepanel-web", "Panel web interface")]


def services():
    return SERVICES[:1] + [("php%s-fpm" % v, "PHP " + v) for v in web_sites.php_versions()] + SERVICES[1:]


_cpu = [None, 0.0]
def cpu_percent():
    v = [int(x) for x in open("/proc/stat").readline().split()[1:9]]; idle, tot = v[3] + v[4], sum(v)
    if _cpu[0] and tot > _cpu[0][1]: _cpu[1] = 100 * (1 - (idle - _cpu[0][0]) / (tot - _cpu[0][1]))
    _cpu[0] = (idle, tot)
    return round(_cpu[1], 1)


def starts_at_boot(name, state):
    """Whether a service is meant to be running. Pure-FTPd still has an old-style start script, which systemd calls "generated"."""
    return bool(glob.glob("/etc/rc[2-5].d/S??" + name)) if state == "generated" else state in ("enabled", "enabled-runtime", "static", "alias")


def service_states():
    out = []
    p = run(["systemctl", "show", "-p", "Id,LoadState,ActiveState,UnitFileState,MemoryCurrent"] + [n + ".service" for n, _ in services()], check=False).stdout.strip().split("\n\n")
    for (n, label), b in zip(services(), p):
        d = dict(l.split("=", 1) for l in b.splitlines() if "=" in l)
        if n == "ssh" and d.get("ActiveState") == "inactive":   # Ubuntu can start SSH on the first connection
            d["ActiveState"] = run(["systemctl", "is-active", "ssh.socket"], check=False).stdout.strip() or "inactive"
        if d.get("ActiveState") == "reloading": d["ActiveState"] = "active"   # still running
        if d.get("LoadState") == "loaded": out.append({"name": n, "label": label, "state": d.get("ActiveState"), "enabled": starts_at_boot(n, d.get("UnitFileState")), "mem": int(d["MemoryCurrent"]) if d.get("MemoryCurrent", "").isdigit() and len(d["MemoryCurrent"]) < 16 else None})
    return out


@api("admin.status", role="admin")
def admin_status(ctx):
    mem = {l.split(":")[0]: int(l.split()[1]) * 1024 for l in open("/proc/meminfo")}; disk = shutil.disk_usage("/home")
    osr = dict(l.strip().split("=", 1) for l in open("/etc/os-release") if "=" in l)
    return {"cpu": cpu_percent(), "cores": os.cpu_count(), "load": os.getloadavg(), "mem_total": mem["MemTotal"], "mem_used": mem["MemTotal"] - mem["MemAvailable"], "swap_total": mem["SwapTotal"], "swap_used": mem["SwapTotal"] - mem["SwapFree"],
            "disk_total": disk.total, "disk_used": disk.used, "uptime": int(float(open("/proc/uptime").read().split()[0])), "os": osr.get("PRETTY_NAME", "").strip('"'), "kernel": os.uname().release, "services": service_states(),
            "accounts": q1("SELECT count(*) n FROM users WHERE uid IS NOT NULL")["n"], "suspended": q1("SELECT count(*) n FROM users WHERE uid IS NOT NULL AND suspended=1")["n"], "domains": q1("SELECT count(*) n FROM domains")["n"], "mailboxes": q1("SELECT count(*) n FROM mailboxes")["n"],
            "traffic": q("SELECT day, sum(bytes) bytes, sum(hits) hits FROM traffic WHERE day>=date('now','-30 days') GROUP BY day ORDER BY day"), "reboot": os.path.exists("/var/run/reboot-required")}


@api("admin.service", role="admin", audit=True)
def admin_service(ctx, name, action):
    v_choice(name, [n for n, _ in services()], "Service"); v_choice(action, ("restart", "stop", "start", "reload"), "Action")
    need(not name.startswith("freepanel") or action == "restart", "The panel can only be restarted from here")
    if name.startswith("freepanel"):
        run(["systemd-run", "--on-active=1", "systemctl", "restart", name]); return
    run(["systemctl", action, name])


@api("admin.service_log", role="admin")
def admin_service_log(ctx, name):
    v_choice(name, [n for n, _ in services()], "Service"); unit = "postfix*" if name == "postfix" else name
    return {"log": run(["journalctl", "-u", unit, "-n", "300", "--no-pager", "-o", "short-iso"], check=False).stdout}


@api("admin.processes", role="admin")
def admin_processes(ctx):
    r = []
    for l in run(["ps", "-eo", "pid,user:32,pcpu,rss,etimes,args", "--sort=-pcpu", "--no-headers", "-ww"]).stdout.splitlines()[:200]:
        p = l.split(None, 5)
        if len(p) == 6: r.append({"pid": int(p[0]), "user": p[1], "cpu": float(p[2]), "mem": int(p[3]) * 1024, "age": int(p[4]), "cmd": p[5][:300]})
    return r


@api("admin.kill", role="admin", audit=True)
def admin_kill(ctx, pid, force=False):
    pid = v_int(pid, "PID", 2); need(pid != os.getpid(), "That is the panel itself")
    try: os.kill(pid, 9 if force else 15)
    except ProcessLookupError: raise PanelError("That process has already ended")


@api("admin.reboot", role="admin", audit=True)
def admin_reboot(ctx, confirm):
    need(confirm == "reboot", "Type reboot to confirm"); run(["systemd-run", "--on-active=2", "systemctl", "reboot"])


# ---------------------------------------------------------------- firewall and bans
@api("admin.firewall", role="admin")
def firewall(ctx):
    s, rules = run(["ufw", "status", "numbered"], check=False).stdout, []
    for l in s.splitlines():
        m = re.match(r"\[\s*(\d+)\]\s+(.*?)\s{2,}(ALLOW|DENY|REJECT|LIMIT)(?: IN)?\s+(.*)", l)
        if m: rules.append({"n": int(m.group(1)), "to": m.group(2), "action": m.group(3), "from": m.group(4).split("#")[0].strip(), "note": m.group(4).partition("#")[2].strip(), "text": l})
    jails = []
    m = re.search(r"Jail list:\s*(.*)", run(["fail2ban-client", "status"], check=False).stdout)
    for j in [x.strip() for x in (m.group(1) if m else "").split(",") if x.strip()]:
        t = run(["fail2ban-client", "status", j], check=False).stdout; g = lambda k: (re.search(k + r":\s*(.*)", t) or [0, ""])[1]
        jails.append({"name": j, "failed": g("Total failed"), "total": g("Total banned"), "banned": g("Banned IP list").split()})
    return {"active": "Status: active" in s, "rules": rules, "jails": jails, "your_ip": ctx.ip}


@api("admin.firewall_add", role="admin", audit=True)
def firewall_add(ctx, action, port="", proto="", source="", note=""):
    v_choice(action, ("allow", "deny", "limit"), "Action"); v_choice(proto, ("", "tcp", "udp"), "Protocol")
    port = str(port).strip(); need(not port or re.fullmatch(r"\d{1,5}(:\d{1,5})?", port), "Ports look like 8080 or 3000:3010"); need(":" not in port or proto, "Port ranges need a protocol")
    src = v_ip(source) if source else "any"; need(port or source, "Enter a port, an IP address, or both")
    need(not (action == "deny" and src == ctx.ip), "That would block your own address")
    note = v_str(note, "Note", 60, 0); need(re.fullmatch(r"[A-Za-z0-9 .,_-]*", note), "Notes use letters, digits and simple punctuation")
    cmd = ["ufw"] + (["prepend"] if action == "deny" else []) + [action] + (["proto", proto] if proto else []) + ["from", src, "to", "any"] + (["port", port] if port else []) + (["comment", note] if note else [])
    run(cmd)


@api("admin.firewall_delete", role="admin", audit=True)
def firewall_delete(ctx, n, text):
    with LOCK:
        need(any(r["n"] == int(n) and r["text"] == text for r in firewall(ctx)["rules"]), "The rules changed. Reload the page"); run(["ufw", "--force", "delete", str(int(n))])


@api("admin.firewall_toggle", role="admin", audit=True)
def firewall_toggle(ctx, on):
    if on:   # never lock the administrator out
        for p in ("2083", "2087"): run(["ufw", "allow", p + "/tcp"])
        for p in re.findall(r"^port (\d+)", run(["sshd", "-T"], check=False).stdout, re.M): run(["ufw", "allow", p + "/tcp"])
    run(["ufw", "--force", "enable" if on else "disable"])


@api("admin.unban", role="admin", audit=True)
def unban(ctx, ip):
    ip = v_ip(ip); run(["fail2ban-client", "unban", ip], check=False); ex("DELETE FROM login_failures WHERE ip=?", ip)


# ---------------------------------------------------------------- packages, updates, optional software
APT = {"DEBIAN_FRONTEND": "noninteractive", "NEEDRESTART_SUSPEND": "1"}
APTI = ["apt-get", "-y", "-o", "Dpkg::Options::=--force-confold", "-o", "DPkg::Lock::Timeout=300"]


@api("admin.updates", role="admin")
def updates(ctx):
    r = [dict(name=m[0], new=m[1], old=m[2]) for m in re.findall(r"^([^/\s]+)/\S+ (\S+) \S+ \[upgradable from: ([^\]]+)\]", run(["apt", "list", "--upgradable"], check=False).stdout, re.M)]
    return {"packages": r, "auto": os.path.exists("/etc/apt/apt.conf.d/52freepanel-auto"), "php": web_sites.php_versions(), "pgsql": bool(shutil.which("psql")) and os.path.isdir("/etc/postgresql")}


@api("admin.update_run", role="admin", audit=True)
def update_run(ctx, check_only=False):
    def job(log):
        run_logged(["apt-get", "update"], log, env=APT)
        if not check_only: run_logged(APTI + ["upgrade"], log, 7200, APT)
    return start_job(ctx.user and ctx.user["id"], "Check for updates" if check_only else "Install system updates", job)


@api("admin.update_auto", role="admin", audit=True)
def update_auto(ctx, on):
    p = "/etc/apt/apt.conf.d/52freepanel-auto"
    if on: run(APTI + ["install", "unattended-upgrades"], env=APT, timeout=600); write_if_changed(p, 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n')
    elif os.path.exists(p): write_if_changed("/etc/apt/apt.conf.d/20auto-upgrades", 'APT::Periodic::Update-Package-Lists "0";\nAPT::Periodic::Unattended-Upgrade "0";\n'); os.unlink(p)


@api("admin.install", role="admin", audit=True)
def install_extra(ctx, what):
    v_choice(what, ["postgresql"] + ["php" + v for v in ("7.4", "8.0", "8.1", "8.2", "8.3", "8.4", "8.5")], "Software")

    def job(log):
        if what.startswith("php"):
            old = glob.glob("/etc/apt/sources.list.d/ondrej-ubuntu-php*")   # the maintainer's earlier Ubuntu repository gets no more updates
            if old or run(["apt-cache", "show", what + "-fpm"], check=False).returncode:
                rel = dict(re.findall(r'^(\w+)="?([^"\n]*)', open("/etc/os-release").read(), re.M))
                need(rel["ID"] in ("ubuntu", "debian"), "Extra PHP versions are only automated on Ubuntu and Debian")
                log("Adding the packages.sury.org repository, the standard source for additional PHP versions")
                with tempfile.TemporaryDirectory() as t:
                    run_logged(["curl", "-fsSL", "--proto", "=https", "--proto-redir", "=https", "-m", "60", "--retry", "2", "-o", t + "/key.deb", "https://packages.sury.org/debsuryorg-archive-keyring.deb"], log); run_logged(["dpkg", "-i", t + "/key.deb"], log, env=APT)
                write_if_changed("/etc/apt/sources.list.d/php.sources", "Types: deb\nURIs: https://packages.sury.org/php/\nSuites: %s\nComponents: main\nSigned-By: /usr/share/keyrings/debsuryorg-archive-keyring.gpg\n" % rel["VERSION_CODENAME"])
                for f in old: os.unlink(f)
                run_logged(["apt-get", "update"], log, env=APT)
            mods = "fpm cli mysql pgsql sqlite3 curl gd intl mbstring xml zip bcmath soap bz2 gmp opcache imagick".split()
            have = [m for m in mods if not run(["apt-cache", "show", "%s-%s" % (what, m)], check=False).returncode]
            need("fpm" in have, "%s is not available for this server's operating system" % what)
            run_logged(APTI + ["install", "--no-install-recommends"] + ["%s-%s" % (what, m) for m in have], log, env=APT)
        else:
            run_logged(APTI + ["install", "postgresql"], log, env=APT)
            from .data import pg
            pg("REVOKE CONNECT ON DATABASE postgres FROM PUBLIC; REVOKE CONNECT ON DATABASE template1 FROM PUBLIC;")
        log("Installed.")
    return start_job(ctx.user and ctx.user["id"], "Install " + what, job)


# ---------------------------------------------------------------- mail queue, DNS overview, logs
@api("admin.mailq", role="admin")
def mailq(ctx):
    out = []
    for l in run(["postqueue", "-j"], check=False).stdout.splitlines()[:500]:
        j = json.loads(l); out.append({"id": j["queue_id"], "queue": j["queue_name"], "time": j["arrival_time"], "size": j["message_size"], "from": j["sender"], "to": [r["address"] for r in j["recipients"]], "why": next((r["delay_reason"] for r in j["recipients"] if r.get("delay_reason")), "")})
    return out


@api("admin.mailq_do", role="admin", audit=True)
def mailq_do(ctx, action, id=None):
    v_choice(action, ("flush", "delete", "delete_all"), "Action")
    if action == "flush": run(["postqueue", "-f"])
    elif action == "delete_all": run(["postsuper", "-d", "ALL"])
    else: need(re.fullmatch(r"[A-Za-z0-9]{6,20}", str(id)), "Invalid ID"); run(["postsuper", "-d", id])


@api("admin.maillog", role="admin")
def admin_maillog(ctx): return mail.maillog(None)


@api("admin.audit", role="admin")
def admin_audit(ctx, account=""):
    return q("SELECT * FROM audit WHERE ?='' OR account=? OR actor=? ORDER BY id DESC LIMIT 500", account, account, account)


@api("admin.domains", role="admin")
def admin_domains(ctx): return q("SELECT d.id,d.name,d.type,d.php,d.docroot,u.username,u.id user_id,json_extract(d.settings,'$.ssl') ssl FROM domains d JOIN users u ON u.id=d.user_id ORDER BY d.name")


@api("admin.mysql", role="admin")
def admin_mysql(ctx):
    from .data import my
    rows = [l.split("\t") for l in my("SHOW FULL PROCESSLIST;").splitlines()]
    return {"processes": [{"id": r[0], "user": r[1], "db": r[3], "command": r[4], "time": r[5], "query": (r[7] if len(r) > 7 else "")[:300]} for r in rows if r[1] != "system user"],
            "sizes": [dict(zip(("name", "size"), l.split("\t"))) for l in my("SELECT table_schema, CAST(SUM(data_length+index_length) AS UNSIGNED) s FROM information_schema.tables GROUP BY 1 ORDER BY s DESC LIMIT 100;").splitlines()]}


# ---------------------------------------------------------------- settings
SETTINGS = ["hostname", "ip", "ip6", "ns1", "ns2", "admin_email", "brand", "news", "le_agree", "remote_mysql", "resolver", "acme_server", "backup_on", "backup_hour", "backup_keep", "backup_remote"]


def server_cert(name):
    """Install the certificate used by the panel, mail and FTP services."""
    le = "/etc/letsencrypt/live/" + name
    crt, key = SSL_DIR + "/server.crt", SSL_DIR + "/server.key"
    if os.path.exists(le + "/fullchain.pem"): c, k = open(le + "/fullchain.pem").read(), open(le + "/privkey.pem").read()
    else:
        if os.path.exists(crt) and name in cert_names(crt): return False
        web_sites.self_signed(name, crt + ".new", key + ".new"); c, k = open(crt + ".new").read(), open(key + ".new").read(); os.unlink(crt + ".new"); os.unlink(key + ".new")
    import grp
    g = grp.getgrnam("freepanel").gr_gid
    ch = write_if_changed(crt, c) | write_if_changed(key, k, 0o640, 0, g)
    ch |= write_if_changed("/etc/ssl/private/pure-ftpd.pem", k + "\n" + c, 0o600)
    return ch


def cert_names(p): return web_sites.cert_info(p)["names"]


def reload_cert_users():
    for s in ("apache2", "postfix", "dovecot"): run(["systemctl", "reload-or-restart", s], check=False)
    run(["systemctl", "restart", "pure-ftpd"], check=False); run(["systemd-run", "--on-active=2", "systemctl", "restart", "freepanel-web"], check=False)


@api("admin.settings", role="admin")
def get_settings(ctx):
    r = {k: setting(k) for k in SETTINGS}
    r.update({k: setting(k) for k in ("relay_host", "relay_port", "relay_user")}); r["relay_password_set"] = bool(setting("relay_password"))
    r["rclone_conf_set"] = os.path.exists(ETC + "/rclone.conf"); r["cert"] = web_sites.cert_info(SSL_DIR + "/server.crt"); r["quota"] = setting("fs_quota") == "1"
    return r


@api("admin.settings_save", role="admin", write=True)
def save_settings(ctx, rclone_conf=None, **v):
    old = {k: setting(k) for k in SETTINGS}
    for k, x in v.items():
        need(k in SETTINGS, "Unknown setting"); x = str(x).strip()
        if k == "hostname": x = v_domain(x, "Hostname"); need(x == old["hostname"] or not setting("fo_role"), "End the pairing with the other server before changing the hostname"); need(not q1("SELECT 1 FROM domains WHERE name=?", x), "The hostname must differ from hosted domains; use a name such as server.example.com")
        elif k in ("ns1", "ns2"): x = v_domain(x, "Nameserver") if x or k == "ns1" else ""
        elif k == "ip": x = v_ip(x, False); need(x == old["ip"] or not setting("fo_role"), "End the pairing with the other server before changing the address"); need(":" not in x, "Enter an IPv4 address"); need(not q1("SELECT 1 FROM ips WHERE ip=?", x), "%s is listed under IP Addresses. Remove it there first" % x)
        elif k in ("ip6", "resolver"): x = v_ip(x, False) if x else ""
        elif k == "admin_email": x = v_email(x) if x else ""
        elif k == "acme_server": x = v_url(x, "ACME server") if x else ""
        elif k == "backup_hour": x = v_int(x, "Hour", 0, 23)
        elif k == "backup_keep": x = v_int(x, "Copies to keep", 1, 365)
        elif k == "backup_remote": need(not x or re.fullmatch(r"[A-Za-z0-9_-]+:[A-Za-z0-9._/-]*", x), "Remote destinations look like name:folder")
        elif k in ("le_agree", "remote_mysql", "backup_on"): x = "1" if x in ("1", "True", "true") else "0"
        else: x = v_str(x, k, 1000, 0)
        set_setting(k, x)
    if rclone_conf: write_if_changed(ETC + "/rclone.conf", rclone_conf.replace("\r", "") + "\n", 0o600)
    new = {k: setting(k) for k in SETTINGS}; diff = {k for k in SETTINGS if old[k] != new[k]}
    if "ip" in diff: ex("UPDATE ips SET node=? WHERE node=?", new["ip"], old["ip"]); ex("UPDATE dns SET value=? WHERE type='A' AND value=?", new["ip"], old["ip"]); ex("UPDATE dns SET value=replace(value,'ip4:'||?,'ip4:'||?) WHERE type='TXT' AND value LIKE 'v=spf1%'", old["ip"], new["ip"])
    if diff & {"ip", "ns1", "ns2"}: ctx.touch("dns")
    if "ip" in diff: ctx.touch("web")
    if diff & {"admin_email", "ip6", "hostname"}: ctx.touch("mail")
    if "hostname" in diff:
        def host():
            h = new["hostname"]; run(["hostnamectl", "set-hostname", h], check=False); run(["postconf", "-e", "myhostname=" + h]); write_if_changed("/etc/mailname", h + "\n")
            server_cert(h); reload_cert_users()
        ctx.after(host)
    if "remote_mysql" in diff:
        def rem():
            on = new["remote_mysql"] == "1"; write_if_changed("/etc/mysql/mariadb.conf.d/99-freepanel.cnf", "[mysqld]\nbind-address = %s\n" % ("0.0.0.0" if on else "127.0.0.1")); run(["systemctl", "restart", "mariadb"])
            run(["ufw"] + ([] if on else ["delete"]) + ["allow", "3306/tcp"], check=False)
        ctx.after(rem)


def relay_check(host, port, user, password):
    """Sign in to the relay the way Postfix will, so mistakes show up now and not as undelivered mail."""
    import smtplib, ssl
    src = None if setting("ip6") else ("0.0.0.0", 0)   # mail leaves over IPv4 unless an IPv6 address is set
    tls = ssl.create_default_context(); s = None
    try:
        s = smtplib.SMTP_SSL(host, port, timeout=10, source_address=src, context=tls) if port == 465 else smtplib.SMTP(host, port, timeout=10, source_address=src)
        if port != 465: s.starttls(context=tls)
        if user: s.login(user, password)
    except smtplib.SMTPAuthenticationError: raise PanelError("The relay did not accept that username and password")
    except ssl.SSLCertVerificationError: raise PanelError("The relay's certificate is not valid for " + host)
    except smtplib.SMTPNotSupportedError: raise PanelError("The relay does not offer an encrypted sign-in on port %d" % port)
    except (OSError, smtplib.SMTPException, UnicodeError) as e: raise PanelError("Could not connect to %s on port %d: %s" % (host, port, str(e)[:200] or type(e).__name__))
    finally:
        if s: s.close()


@api("admin.relay_save", role="admin", audit=True)
def relay_save(ctx, relay_host="", relay_port=587, relay_user="", relay_password=""):
    """Send outgoing mail through a relay service. An empty server name goes back to direct delivery."""
    v = dict.fromkeys(("relay_host", "relay_port", "relay_user", "relay_password"), "")
    if str(relay_host).strip():
        host, port, user = v_domain(relay_host, "Relay server"), v_int(relay_port, "Port", 1, 65535), v_str(relay_user, "Username", 255, 0)
        need(":" not in user, "The username can't contain a colon")
        pw = v_str(relay_password, "Password", 1000, 0) or (setting("relay_password") if (host, user) == (setting("relay_host"), setting("relay_user")) else "")
        need(bool(user) == bool(pw), "Enter the relay's username and password")
        relay_check(host, port, user, pw)   # before the change starts, so a slow relay can't hold up the panel
        v = {"relay_host": host, "relay_port": port, "relay_user": user, "relay_password": pw}
    def save(ctx):
        for k, x in v.items(): set_setting(k, x)
        ctx.touch("mail")
    transact(ctx, save)


def issue_server_cert(log):
    h = setting("hostname"); need(setting("le_agree") == "1", "Accept the Let's Encrypt terms first"); need(web_sites.points_here(h), "%s does not point to %s yet" % (h, setting("ip")))
    web_sites.certbot(h, [h], log)
    if server_cert(h): reload_cert_users()


@api("admin.server_cert", role="admin", audit=True)
def admin_server_cert(ctx):
    def job(log): issue_server_cert(log); log("Installed for the panel, mail and FTP. The panel restarts in a moment; then reload this page.")
    return start_job(ctx.user and ctx.user["id"], "Certificate for the server", job)


# ---------------------------------------------------------------- traffic and statistics
LOGRE = re.compile(r'^(\S+) \S+ \S+ \[([^\]]+)\] "([^"]*)" (\d{3}) (\d+|-) "([^"]*)" "(.*)"$')
MON = {m: i + 1 for i, m in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split())}


def account_traffic():
    for d in q("SELECT id,name FROM domains WHERE type!='alias'"):
        path = "%s/%s.log" % (LOG_DIR, d["name"]); days = {}
        if not os.path.exists(path): continue
        pos = q1("SELECT * FROM logpos WHERE path=?", path) or {"inode": 0, "pos": 0}; st = os.stat(path); parts = []
        if pos["inode"] != st.st_ino or st.st_size < pos["pos"]:
            if pos["inode"] and os.path.exists(path + ".1") and os.stat(path + ".1").st_ino == pos["inode"]: parts.append((path + ".1", pos["pos"]))
            parts.append((path, 0))
        else: parts.append((path, pos["pos"]))
        end = 0
        for p, start in parts:
            with open(p, "rb") as f:
                f.seek(start); end = start
                for raw in f:
                    if not raw.endswith(b"\n"): break
                    end += len(raw); m = LOGRE.match(raw.decode("utf-8", "replace").rstrip("\n"))
                    if m:
                        t = m.group(2); day = "%s-%02d-%s" % (t[7:11], MON.get(t[3:6], 1), t[:2]); a = days.setdefault(day, [0, 0]); a[0] += int(m.group(5)) if m.group(5) != "-" else 0; a[1] += 1
        ex("BEGIN IMMEDIATE")
        for day, (b, h) in days.items(): ex("INSERT INTO traffic VALUES(?,?,?,?) ON CONFLICT(domain_id,day) DO UPDATE SET bytes=bytes+excluded.bytes, hits=hits+excluded.hits", d["id"], day, b, h)
        ex("INSERT INTO logpos VALUES(?,?,?) ON CONFLICT(path) DO UPDATE SET inode=excluded.inode,pos=excluded.pos", path, st.st_ino, end); ex("COMMIT")


def update_disk():
    for u in q("SELECT id,username,uid FROM users WHERE uid IS NOT NULL"):
        p = run(["du", "-sx", "-B1", home(u)], check=False, timeout=1200)
        if p.stdout: ex("UPDATE users SET disk_used=? WHERE id=?", int(p.stdout.split()[0]), u["id"])


def tail(path, n=4_000_000):
    if not os.path.exists(path): return []
    with open(path, "rb") as f:
        size = f.seek(0, 2); f.seek(max(0, size - n)); L = f.read().decode("utf-8", "replace").splitlines()
    return L[1:] if size > n else L


@api("stats.bandwidth")
def stats_bandwidth(ctx):
    return q("SELECT t.day, d.name domain, t.bytes, t.hits FROM traffic t JOIN domains d ON d.id=t.domain_id WHERE d.user_id=? AND t.day>=date('now','-31 days') ORDER BY t.day", ctx.user["id"])


@api("stats.visitors")
def stats_visitors(ctx, domain_id):
    from collections import Counter
    d = own_domain(domain_id, ctx); recent, pages, refs, codes, ips = [], Counter(), Counter(), Counter(), Counter()
    for l in tail("%s/%s.log" % (LOG_DIR, d["name"])):
        m = LOGRE.match(l)
        if not m: continue
        ip, t, r, code, size, ref, ua = m.groups(); r = r.split(" "); path = (r[1] if len(r) > 1 else "").split("?")[0]
        codes[code] += 1; ips[ip] += 1; pages[path] += 1
        if ref not in ("-", "") and "//" + d["name"] not in ref: refs[ref[:200]] += 1
        recent.append({"ip": ip, "time": t, "method": r[0], "path": path[:300], "code": code, "size": int(size) if size.isdigit() else 0, "ua": ua[:200]})
    return {"recent": recent[-200:][::-1], "pages": pages.most_common(15), "refs": refs.most_common(15), "codes": codes.most_common(), "ips": ips.most_common(15), "total": len(recent)}


@api("stats.errors")
def stats_errors(ctx, domain_id):
    from .files import fop
    d = own_domain(domain_id, ctx)
    try: php = fop(ctx.user, "read", path="logs/php-error.log")["content"][-60000:]
    except PanelError: php = ""
    return {"web": "\n".join(tail("%s/%s.error.log" % (LOG_DIR, d["name"]), 100000)[-300:]), "php": php}


def stream(wfile, name, type, chunks, size=None):
    wfile.write(json.dumps({"ok": 1, "stream": {"name": name, "size": size, "type": type}}).encode() + b"\n")
    for c in chunks: wfile.write(c)


@api("stats.rawlog", raw=True)
def stats_rawlog(ctx, req, rfile, wfile):
    d = own_domain(req["args"].get("domain_id"), ctx); p = "%s/%s.log" % (LOG_DIR, d["name"]); need(os.path.exists(p), "No visits have been logged yet")
    with open(p, "rb") as f: stream(wfile, d["name"] + ".log", "text/plain", iter(lambda: f.read(1 << 18), b""))


@api("stats.report", raw=True)
def stats_report(ctx, req, rfile, wfile):
    d = own_domain(req["args"].get("domain_id"), ctx); L = "\n".join(tail("%s/%s.log" % (LOG_DIR, d["name"]), 50_000_000)); need(L, "No visits have been logged yet")
    h = run(["goaccess", "-", "--no-global-config", "--log-format=COMBINED", "-o", "html", "--no-progress", "--html-report-title=" + d["name"]], input=L + "\n", user=ctx.user, timeout=120).stdout
    stream(wfile, "", "text/html", [h.encode()])


# ---------------------------------------------------------------- IP blocker
@api("ipblock.list")
def ipblock_list(ctx): return q("SELECT * FROM ipblocks WHERE user_id=? ORDER BY ip", ctx.user["id"])


@api("ipblock.add", write=True)
def ipblock_add(ctx, ip): ex("INSERT OR IGNORE INTO ipblocks(user_id,ip) VALUES(?,?)", ctx.user["id"], v_ip(ip)); ctx.touch("web")


@api("ipblock.delete", write=True)
def ipblock_delete(ctx, id): ex("DELETE FROM ipblocks WHERE id=?", own("ipblocks", id, ctx)["id"]); ctx.touch("web")


# ---------------------------------------------------------------- scheduler
def scheduler():
    from . import backup, files, ips
    last = {"traffic": 0, "disk": 0, "ssl": 0}
    while True:
        try: ips.ensure()
        except Exception: traceback.print_exc()
        for name, every, fn in (("traffic", 300, account_traffic), ("disk", 1800, update_disk), ("ssl", 3600, web_sites.autossl)):
            if passive(): break
            if time.time() - last[name] > every:
                last[name] = time.time()
                try: fn()
                except Exception: traceback.print_exc()
        try:
            files.reap_terms(); cpu_percent(); day, hour = time.strftime("%Y-%m-%d"), time.localtime().tm_hour
            if setting("last_daily") != day and hour >= 3:
                set_setting("last_daily", day); now = int(time.time())
                ex("DELETE FROM sessions WHERE seen<? OR created<?", now - 7200, now - 86400); ex("DELETE FROM login_failures WHERE ts<?", now - 86400)
                ex("DELETE FROM audit WHERE ts<?", now - 180 * 86400); ex("DELETE FROM jobs WHERE started<?", now - 30 * 86400); ex("DELETE FROM logins WHERE ts<?", now - 90 * 86400); ex("DELETE FROM traffic WHERE day<date('now','-400 days')")
            if not passive() and setting("backup_on") == "1" and setting("last_backup") != day and hour == int(setting("backup_hour", "2")):
                set_setting("last_backup", day); start_job(None, "Nightly backup", backup.nightly)
            if not passive() and setting("scan_on", "1") == "1" and setting("last_scan") != day and hour == (int(setting("backup_hour", "2")) + 1) % 24:
                from . import scan
                set_setting("last_scan", day); start_job(None, "Nightly malware scan", scan.scan_all)
        except Exception: traceback.print_exc()
        close_db(); time.sleep(30)


@api("admin.rebuild", role="admin", write=True)
def rebuild(ctx): ctx.touch(*SYNC_ORDER)


@api("admin.cert_renewed", role="admin", audit=True)
def cert_renewed(ctx):
    if server_cert(setting("hostname")): reload_cert_users()
    else: web_sites.reload_apache()
    transact(ctx, lambda c: c.touch("mail"))
