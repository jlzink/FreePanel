"""Standby server: a second FreePanel server keeps a copy of everything and can take over.

Of the two servers one is live. The other one pulls accounts, files, email and settings from it, follows its MariaDB by
replication, and keeps its own web, mail, FTP and scheduled jobs stopped until it is made live.

So that both are never live at once, an automatic takeover needs three things: the live server has been silent for the whole
waiting time, a third machine (the witness) has not reached it either, and the live server knew the standby was ready to do this.
A live server that hears from neither of them for half that time stops itself; freepanel-watchdog does this even if the agent hangs."""
import base64, collections, gzip, hashlib, hmac, http.client, json, os, pwd, re, secrets, shutil, socket, ssl, subprocess, sys, tarfile, tempfile, threading, time, traceback
from .core import *

LIVE = "/run/freepanel-live"            # the services below only start while this exists; it holds the time of the last sign of life
FDIR, KEPT = ETC + "/failover", "/var/backups/freepanel-failover"
GATED = ["apache2", "postfix", "postfix@", "dovecot", "pure-ftpd", "cron", "certbot", "freepanel-app-"]
STOP = ["apache2", "postfix", "dovecot", "pure-ftpd", "cron"]
CNF = "/etc/mysql/mariadb.conf.d/98-freepanel-failover.cnf"
SHARED = {"fo_auto": "0", "fo_wait": "180", "fo_every": "10", "fo_back": "1", "fo_stable": "30", "fo_semi": "1", "fo_wkey": "", "fo_wname": ""}
LOCAL = {"hostname", "ip", "ip6", "resolver", "fs_quota", "acme_server", "alert_ping", "remote_mysql", "last_daily", "last_backup", "last_scan"}      # each server keeps its own
TABLES = ["ips", "packages", "users", "api_tokens", "domains", "redirects", "dns", "mailboxes", "forwarders", "lists", "filters", "databases", "dbusers", "dbgrants", "dbhosts", "ftp", "apps", "installs", "repos", "ipblocks", "stagings", "threats", "traffic", "conflicts"]
VOLATILE = {"disk_used", "totp_last", "last_used"}
SYSDB = "'mysql','information_schema','performance_schema','sys','phpmyadmin','test'"
KEEPUSERS = "'root','mysql','mariadb.sys','debian-sys-maint','PUBLIC','','fp_repl'"
JUMP = 10000                            # how far new row numbers skip ahead at a takeover, leaving room for rows the old server never sent
BIGMERGE = 200000
S = {"contact": 0.0, "peer": {}, "wit": None, "start": 0.0, "busy": "", "both": 0.0, "nonces": {}, "problems": []}
_work, _go = threading.Lock(), threading.Event()


def now(): return time.clock_gettime(time.CLOCK_BOOTTIME)
def role(): return setting("fo_role")
def state(): return setting("fo_state")
def conf(k): return setting(k, SHARED[k])
def wait(): return int(conf("fo_wait"))
def peer(): return json.loads(setting("fo_peer") or "null")
def epoch(): return int(setting("fo_epoch", "0"))
def beat(): return max(2, min(10, wait() / 12))
def note(k, v):
    if setting(k) != str(v): set_setting(k, v)


def build():
    h = hashlib.sha256(); d = os.path.dirname(os.path.abspath(__file__))
    for r, ds, fs in sorted(os.walk(d)):
        for f in sorted(fs):
            if not f.endswith(".pyc") and f != "cert-hook.sh": h.update(f.encode()); h.update(open(os.path.join(r, f), "rb").read())
    return h.hexdigest()[:12]


_facts = [0.0, {}]
def facts():
    if time.time() - _facts[0] > 600:
        from . import data, web_sites
        try: db = data.my("SELECT VERSION();").strip().split("-")[0]
        except PanelError: db = ""
        _facts[:] = [time.time(), {"build": build(), "php": web_sites.php_versions(), "db": ".".join(db.split(".")[:2]), "pg": data.has_pg(), "free": shutil.disk_usage("/home").free, "hostname": setting("hostname")}]
    return _facts[1]


def tell(level, title, detail):
    from . import alerts
    if alerts.conf("alert_on") == "1": alerts.queue_message([(level, title, detail)])
    print("failover: " + title, flush=True)


# ---------------------------------------------------------------- signed messages between the two servers and the witness
def seal(key, d):
    b = json.dumps(d); return {"b": b, "m": hmac.new(key.encode(), b.encode(), "sha256").hexdigest()}


def unseal(key, x):
    b, m = str(x.get("b", "")), str(x.get("m", "")); need(key and hmac.compare_digest(hmac.new(key.encode(), b.encode(), "sha256").hexdigest(), m), "Not a message from a paired server", 403)
    return json.loads(b)


def post(ip, key, d, timeout=8, pin=None):
    """Send a signed message to another FreePanel server. Its answer is signed too, so the panel's certificate doesn't matter,
    except while pairing: then the certificate must be the one named in the code, because the answer carries a secret."""
    d = {**d, "ts": int(time.time()), "nonce": secrets.token_hex(12)}; c = ssl.create_default_context(); c.check_hostname = False; c.verify_mode = ssl.CERT_NONE
    k = http.client.HTTPSConnection(ip, 2087, timeout=timeout, context=c)
    try:
        k.connect()
        if pin: need(hashlib.sha256(k.sock.getpeercert(True)).hexdigest() == pin, "The server at %s is not the one that made this code, or its certificate has changed since. Make a new code" % ip)
        k.request("POST", "/api/failover.msg", json.dumps(seal(key, d)), {"Content-Type": "application/json", "X-FreePanel": "1", "User-Agent": "FreePanel"})
        r = json.loads(k.getresponse().read(1 << 20)); need("result" in r, "%s answered: %s" % (ip, str(r.get("error", "nothing useful"))[:300]))
        r = unseal(key, r["result"]); need(r.pop("re", "") == d["nonce"], "%s sent an answer to something else" % ip); return r
    except (OSError, ValueError, http.client.HTTPException) as e: raise PanelError("%s could not be reached: %s" % (ip, str(e)[:200] or type(e).__name__), 503)
    finally: k.close()


def ask(d, timeout=8): p = peer(); need(p, "This server is not paired"); return post(p["ip"], setting("fo_key"), {"who": "peer", **d}, timeout)


_boot = open("/proc/sys/kernel/random/boot_id").read()[:8] if os.path.exists("/proc/sys/kernel/random/boot_id") else ""
def stamp(): return "%s:%.1f" % (_boot, now())


def heard(ack):
    """Someone confirms having received the answer we sent at this moment, so until then we were known to be alive."""
    b, _, t = str(ack or "").partition(":")
    if b == _boot and re.fullmatch(r"[0-9.]+", t) and state() == "live" and os.path.exists(LIVE) and setting("fo_armed") == "1":
        with open(LIVE, "r+") as f:
            old = f.read().split(); t = min(float(t), now())
            if len(old) == 2 and t > float(old[0]): f.seek(0); f.write("%.1f %s\n" % (t, old[1])); f.truncate()


def lease(on):
    """Write the flag that lets services run. With `on`, it runs out when nobody confirms that this server is reachable."""
    limit = min(wait(), int(setting("fo_peerwait") or wait())) / 2 if on else 0
    write_if_changed(LIVE, "%.1f %g\n" % (now() if on else 0, limit))


def me(): return {"state": "switching" if S["busy"] == "switch" else state(), "epoch": epoch(), "rid": stamp(), "last": setting("fo_last"), "facts": facts(), "now": int(time.time()), "wait": wait()}


@api("failover.msg", public=True)
def msg(ctx, b, m):
    who = json.loads(b).get("who")
    key = {"peer": setting("fo_key"), "witness": conf("fo_wkey"), "pair": (json.loads(setting("fo_code") or "{}") or {}).get("tok", "")}.get(who, "")
    d = unseal(key, {"b": b, "m": m}); t = time.time()
    need(abs(t - d["ts"]) < 300, "The clocks of the two servers differ by more than 5 minutes"); need(d["nonce"] not in S["nonces"], "Repeated message", 403)
    S["nonces"][d["nonce"]] = t
    for n in [n for n, x in list(S["nonces"].items()) if t - x > 700]: S["nonces"].pop(n, None)
    r = pair_answer(ctx, d) if who == "pair" else witness_answer(d) if who == "witness" else peer_answer(d)
    return seal(key, {**r, "re": d["nonce"]})


def witness_answer(d):
    heard(d.get("ack")); S["wit"] = {"at": now(), "age": d.get("age"), "granted": bool(d.get("granted")), "peer": d.get("peer"), "epoch": int(d.get("epoch") or 0)}
    return me()


def peer_answer(d):
    op = d.get("op", "beat")
    if op == "beat":
        heard(d.get("ack")); S["contact"] = now(); was = S["peer"]; S["peer"] = {k: d.get(k) for k in ("state", "epoch", "facts", "sync", "problems", "last", "seen")} | {"at": time.time()}
        if passive(): S["peer"] = {**was, **{k: v for k, v in S["peer"].items() if v is not None}}
        if d["state"] == "live" and state() == "live" and (d["epoch"], role() != "main") > (epoch(), role() == "main"): threading.Thread(target=background, args=(stand_down, "returning"), daemon=True).start()
        if state() == "live":
            armed = "1" if d.get("armed") else "0"
            if (setting("fo_armed"), setting("fo_peerwait")) != (armed, str(d.get("wait", ""))): set_setting("fo_peerwait", d.get("wait", "")); set_setting("fo_armed", armed); lease(armed == "1")
            if d["state"] == "returning" and setting("fo_merged") != "1": _go.set()
            elif d["state"] == "waiting" and setting("fo_merged") == "1": set_setting("fo_merged", "")
        return {**me(), "armed": state() == "live" and setting("fo_armed") == "1", "rev": revision() if state() == "live" else "", "merged": setting("fo_merged") == "1", "borrowed": setting("fo_borrowed"), "shared": {k: conf(k) for k in SHARED}}
    if op == "handover":
        need(state() == "live", "That server is not live"); need(not S["busy"], "That server is busy: " + S["busy"])
        stand_down("waiting"); set_setting("fo_last", "1"); S["both"] = 0
        from . import data
        return {"gtid": data.my("SELECT @@gtid_binlog_pos;").strip()}
    if op == "resume":
        if state() in ("waiting", "hold") and setting("fo_last") == "1": threading.Thread(target=background, args=(go_live,), daemon=True).start()
        return {}
    if op == "tell":
        tell(int(d["level"]), "%s (from %s)" % (str(d["title"])[:200], peer()["hostname"]), str(d["body"])[:2000]); return {}
    if op == "unpaired":
        set_setting("fo_gone", "1"); set_setting("fo_armed", "0")
        if state() == "live": lease(False)
        return {}
    raise PanelError("Unknown message")


def background(fn, *a):
    try: fn(*a)
    except Exception: traceback.print_exc()
    finally: close_db()


# ---------------------------------------------------------------- pairing
def ssh_port():
    m = re.search(r"(?m)^port (\d+)", run(["sshd", "-T"], check=False).stdout); return int(m[1]) if m else 22


def host_key(): return " ".join(open("/etc/ssh/ssh_host_ed25519_key.pub").read().split()[:2])


def my_key():
    os.makedirs(FDIR, 0o700, exist_ok=True)
    if not os.path.exists(FDIR + "/id"): run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "freepanel-standby", "-f", FDIR + "/id"])
    return " ".join(open(FDIR + "/id.pub").read().split()[:2])


def authorize(key, ips):
    """Let the other server read this one's data through `freepanel peer`, and nothing else."""
    f = "/root/.ssh/authorized_keys"; os.makedirs("/root/.ssh", 0o700, exist_ok=True); L = open(f).read().splitlines() if os.path.exists(f) else []
    L = [l for l in L if not l.endswith(" freepanel-standby")]
    if key:
        need(re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/=]{60,80}", key), "Bad key")
        L.append('restrict,port-forwarding,permitopen="127.0.0.1:3306",permitlisten="127.0.0.1:1",from="%s",command="/usr/local/bin/freepanel peer" %s freepanel-standby' % (",".join(sorted(ips)), key))
    write_if_changed(f, "\n".join(L) + "\n" if L else "", 0o600)


def about_me(): return {"ip": setting("ip"), "ip6": setting("ip6"), "hostname": setting("hostname"), "port": ssh_port(), "hostkey": host_key(), "pub": my_key(), "facts": facts()}


def add_peer(p, seen=""):
    p = {"ip": v_ip(p["ip"], False), "ip6": v_ip(p["ip6"], False) if p.get("ip6") else "", "hostname": v_domain(p["hostname"]), "port": v_int(p["port"], "Port", 1, 65535), "hostkey": p["hostkey"], "pub": p["pub"]}
    need(re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/=]{60,80}", p["hostkey"]), "Bad host key"); need(p["ip"] != setting("ip"), "Both servers have the address %s" % p["ip"]); need(p["hostname"] != setting("hostname"), "Both servers are called %s. Give the standby a name of its own under Server Settings" % p["hostname"])
    authorize(p["pub"], {p["ip"]} | ({v_ip(seen, False)} if seen and seen != "local" else set())); write_if_changed(FDIR + "/known_hosts", "freepanel-peer %s\n" % p["hostkey"], 0o600); set_setting("fo_peer", json.dumps(p))


@api("failover.code", role="admin", audit=True)
def make_code(ctx):
    """On the main server: a code that lets one other server pair with this one within the hour."""
    need(not role(), "This server is already paired"); der = ssl.PEM_cert_to_DER_cert(open(SSL_DIR + "/server.crt").read().split("-----END CERTIFICATE-----")[0] + "-----END CERTIFICATE-----\n")
    tok = secrets.token_urlsafe(24); set_setting("fo_code", json.dumps({"tok": tok, "until": int(time.time()) + 3600}))
    return base64.urlsafe_b64encode(json.dumps({"ip": setting("ip"), "crt": hashlib.sha256(der).hexdigest(), "tok": tok}).encode()).decode()


def pair_answer(ctx, d):
    c = json.loads(setting("fo_code") or "{}"); need(c and time.time() < c["until"], "That code has expired. Make a new one"); need(not role(), "That server is already paired")
    need(d["about"]["facts"]["build"] == build(), "The two servers run different versions of FreePanel. Update both, then try again")
    add_peer(d["about"], ctx.ip); key = secrets.token_urlsafe(32); write_if_changed(LIVE, "0.0 0\n")
    for k, v in (("fo_key", key), ("fo_code", ""), ("fo_epoch", 1), ("fo_state", "live"), ("fo_armed", "0"), ("fo_role", "main"), ("fo_last", ""), ("fo_gone", ""), ("fo_borrowed", "")): set_setting(k, v)
    start_job(None, "Prepare for the standby server", setup_main)
    return {"about": about_me(), "key": key}


def setup_main(log):
    lease(False); gates(True); log("Turning on the database change log. The database server restarts, so sites pause for a few seconds.")
    db_config(1); transact(Ctx(), lambda c: c.touch("dns")); log("Ready. The standby is copying everything now; see its Standby Server page.")


@api("failover.join", role="admin", audit=True)
def join(ctx, code):
    """On the new, empty server: become the standby of the server that made the code."""
    need(not role(), "This server is already paired"); need(not q1("SELECT 1 FROM users WHERE uid IS NOT NULL"), "This server already has hosting accounts. A standby must start empty, because it becomes a copy of the main server")
    try: c = json.loads(base64.urlsafe_b64decode("".join(str(code).split()))); ip, crt, tok = v_ip(c["ip"], False), str(c["crt"]), str(c["tok"])
    except (ValueError, KeyError, TypeError): raise PanelError("That is not a pairing code. Copy all of it")
    from . import data
    need(not data.my("SELECT 1 FROM information_schema.schemata WHERE schema_name NOT IN (%s) LIMIT 1;" % SYSDB).strip(), "This server's MariaDB already holds other databases. A standby must start empty")
    r = post(ip, tok, {"who": "pair", "about": about_me()}, 60, crt); add_peer(r["about"])
    for k, v in (("fo_key", r["key"]), ("fo_epoch", 1), ("fo_state", "waiting"), ("fo_armed", "0"), ("fo_seed", "seed"), ("fo_role", "standby"), ("fo_last", ""), ("fo_gone", ""), ("fo_borrowed", "")): set_setting(k, v)

    def job(log):
        log("Stopping this server's own web, mail, FTP and scheduled jobs"); gates(True); stand_down("waiting", True); db_config(2)
        for i in range(24):      # the main server restarts its database at the same time
            try: far("ping"); break
            except PanelError as e:
                if i == 23: raise PanelError("The main server can't be reached over SSH as root with this server's key: %s" % e)
                time.sleep(5)
        with _work: sync(log, True)
        log("This server now holds a copy, and keeps it up to date.")
    return start_job(ctx.user and ctx.user["id"], "Copy the main server", job)


def gates(on):
    """Tie the services that serve customers to the flag, so a server that restarts never comes up with old data on its own."""
    for s in GATED:
        f = "/etc/systemd/system/%s.service.d/freepanel-failover.conf" % s
        if on: os.makedirs(os.path.dirname(f), exist_ok=True); write_if_changed(f, "[Unit]\nConditionPathExists=%s\n" % LIVE)
        elif os.path.exists(f): os.unlink(f)
    p = peer(); W, T = "/etc/systemd/system/freepanel-watchdog.service", "/etc/systemd/system/freepanel-tunnel.service"; env = "Environment=PYTHONPATH=%s\n" % os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if on:
        write_if_changed(W, "[Unit]\nDescription=FreePanel standby safeguard\n[Service]\n%sExecStart=/usr/bin/python3 -P -m freepanel.failover watchdog\nRestart=always\nRestartSec=2\n[Install]\nWantedBy=multi-user.target\n" % env)
        write_if_changed(T, "[Unit]\nDescription=FreePanel tunnel to the live server's database\nAfter=network-online.target\n[Service]\nExecStart=%s\nRestart=always\nRestartSec=5\n" % " ".join(ssh_cmd(p) + ["-N", "-o", "ExitOnForwardFailure=yes", "-L", "127.0.0.1:3307:127.0.0.1:3306", "root@" + p["ip"]]))
        run(["systemctl", "daemon-reload"]); run(["systemctl", "enable", "--now", "freepanel-watchdog"])
    else:
        run(["systemctl", "disable", "--now", "freepanel-watchdog", "freepanel-tunnel"], check=False)
        for f in (W, T):
            if os.path.exists(f): os.unlink(f)
        run(["systemctl", "daemon-reload"])


@api("failover.unpair", role="admin", audit=True)
def unpair(ctx, confirm, keep=False):
    """End the pairing. A standby either throws its copies away or becomes a server of its own."""
    need(role(), "This server is not paired"); need(confirm == "unpair", "Type unpair to confirm"); need(S["busy"] in ("", "copying"), "Busy: " + S["busy"]); was = passive()
    try: ask({"op": "unpaired"})
    except PanelError: pass

    def job(log):
        from . import data
        with _work:
            try: data.my("STOP SLAVE; RESET SLAVE ALL;")
            except PanelError: pass
            if was and not keep:
                log("Removing the copied accounts and databases"); drop_databases(); d = export(); d["tables"] = {t: [r for r in rows if t == "users" and r["uid"] is None or t == "ips" and r["node"] == setting("ip")] for t, rows in d["tables"].items()}; d["cron"] = {}
                apply(d, log, True)
            if role() == "standby" and state() == "live":      # the records still hold the main server's addresses, which were swapped as they were published
                for r in addresses(q("SELECT * FROM dns WHERE type IN ('A','AAAA')")): ex("UPDATE dns SET value=? WHERE id=?", r["value"], r["id"])
            ex("DELETE FROM ips WHERE node!=?", setting("ip")); ex("UPDATE users SET ip='' WHERE ip!='' AND ip NOT IN (SELECT ip FROM ips)")
            authorize("", set())
            for k in [r["key"] for r in q("SELECT key FROM settings WHERE key LIKE 'fo\\_%' ESCAPE '\\'")]: ex("DELETE FROM settings WHERE key=?", k)
            shutil.rmtree(FDIR, ignore_errors=True); gates(False)
            if os.path.exists(LIVE): os.unlink(LIVE)
            if os.path.exists(CNF): os.unlink(CNF)
            run(["systemctl", "restart", "mariadb"]); start_services(); transact(Ctx(), lambda c: c.touch(*SYNC_ORDER))
        log("This server is on its own again.")
    return start_job(ctx.user and ctx.user["id"], "End the pairing", job)


# ---------------------------------------------------------------- reaching the other server's data
def ssh_cmd(p):
    return ["/usr/bin/ssh", "-F", "/dev/null", "-i", FDIR + "/id", "-p", str(p["port"])] + [x for o in ("IdentitiesOnly=yes", "BatchMode=yes", "UserKnownHostsFile=" + FDIR + "/known_hosts", "HostKeyAlias=freepanel-peer", "HostKeyAlgorithms=ssh-ed25519", "StrictHostKeyChecking=yes", "ConnectTimeout=15", "ServerAliveInterval=10", "ServerAliveCountMax=3") for x in ("-o", o)]


def far(verb, *args, timeout=300, binary=False):
    p = peer(); r = run(ssh_cmd(p) + ["root@" + p["ip"], " ".join((verb,) + args)], check=False, timeout=timeout, binary=binary); err = r.stderr if isinstance(r.stderr, str) else r.stderr.decode("utf-8", "replace")
    need(r.returncode == 0, "%s: %s" % (p["hostname"], err.strip()[-400:] or "no answer")); return r.stdout


def far_stream(verb, *args):
    p = peer(); e = tempfile.TemporaryFile(); s = subprocess.Popen(ssh_cmd(p) + ["root@" + p["ip"], " ".join((verb,) + args)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=e); s.errs = e; return s


def ended(s, what):
    s.stdout.close(); r = s.wait(); s.errs.seek(0); why = s.errs.read().decode("utf-8", "replace").strip()[-300:]; s.errs.close(); need(r == 0, "%s: %s" % (what, why or "the connection was cut"))


def rsync(src, dst, *opts, bad=(23, 24)):
    p = peer(); r = run(["rsync", "-aHAX", "--no-specials", "--no-devices", "--timeout=300", "-e", " ".join(ssh_cmd(p)), *opts, "root@%s:%s" % (p["ip"], src), dst], check=False, timeout=6 * 3600)
    if r.returncode in bad: return " ".join(r.stderr.split())[-300:]      # some files could not be read, or changed while being copied
    need(r.returncode == 0, "Copying %s failed: %s" % (src, " ".join(r.stderr.split())[-300:])); return ""


def sysdirs():
    from . import dns, mail
    return ["/etc/letsencrypt", SSL_DIR + "/custom", mail.DKIM, dns.ZDIR + "/keys"]


def serve():
    """`freepanel peer`: what the other server may ask for over SSH. Everything here only reads."""
    from . import data
    need(role(), "This server is not paired"); a = os.environ.get("SSH_ORIGINAL_COMMAND", "").split(); need(a, "Nothing to do"); v, a, out = a[0], a[1:], sys.stdout.buffer
    def account(n): u = q1("SELECT * FROM users WHERE username=? AND uid IS NOT NULL", n); need(u, "No such account"); return u
    def become(u): close_db(); os.setgroups([]); os.setgid(u["uid"]); os.setuid(u["uid"]); os.umask(0o022); os.chdir("/")
    if v == "ping": print("ok")
    elif v == "rsync":
        need(a[:2] == ["--server", "--sender"] and a[-2] == "." and all(re.fullmatch(r"-[vlogDtprHAXze.iLsfxCIuW]+|--numeric-ids|--timeout=\d+|--no-specials|--no-devices|--delete[a-z-]*|--partial", x) for x in a[2:-2]), "Refused: " + " ".join(a)[:200])
        need(not re.search(r"[sL]", "".join(x.split("e.")[0] for x in a[2:-2] if x[1] != "-")), "Refused option"); path = a[-1]; m = re.fullmatch(r"/home/([a-z][a-z0-9]*)/(mail/)?", path)
        if m: become(account(m[1]))      # an account can't make this read anything the account itself can't
        else: need(path.rstrip("/") in sysdirs(), "Refused path")
        os.execvp("rsync", ["rsync"] + a)
    elif v == "panel": out.write(json.dumps(export()).encode())
    elif v == "webmail":
        import sqlite3
        with tempfile.TemporaryDirectory() as t:
            s, d = sqlite3.connect("file:%s?mode=ro" % ROUNDCUBE, uri=True), sqlite3.connect(t + "/x"); s.backup(d); d.close(); s.close()
            with open(t + "/x", "rb") as f: shutil.copyfileobj(f, out)
    elif v == "db-info":
        pw = secrets.token_hex(20); data.my("SET sql_log_bin=0; " + " ".join("CREATE OR REPLACE USER 'fp_repl'@'%s' IDENTIFIED BY '%s'; GRANT REPLICATION SLAVE ON *.* TO 'fp_repl'@'%s';" % (h, pw, h) for h in ("localhost", "127.0.0.1"))); L = []
        for l in data.my("SELECT CONCAT(QUOTE(user),'@',QUOTE(host)) FROM mysql.user WHERE user NOT IN (%s) AND user NOT LIKE 'hdr\\_%%' AND user NOT LIKE 'fpseed\\_%%' AND is_role='N';" % KEEPUSERS).splitlines():
            L.append([l] + [x.replace("CREATE USER ", "CREATE OR REPLACE USER ", 1) for x in raw("SHOW CREATE USER %s; SHOW GRANTS FOR %s;" % (l, l)).splitlines()])
        out.write(json.dumps({"pw": pw, "users": L}).encode())
    elif v == "db-dump":
        L = databases()
        if not L: out.write(("-- SET GLOBAL gtid_slave_pos='%s';\n" % data.my("SELECT @@gtid_binlog_pos;").strip()).encode()); return
        out.flush(); os.execvp("mariadb-dump", ["mariadb-dump", "--no-defaults", "-u", "root", "--single-transaction", "--quick", "--routines", "--events", "--triggers", "--hex-blob", "--default-character-set=utf8mb4", "--master-data=2", "--gtid", "--databases"] + L)
    elif v == "pg-info":
        from .cpanel import PGHASH
        names = [d["name"] for d in q("SELECT name FROM databases WHERE engine='pgsql'")]; roles = {r["name"] for r in q("SELECT name FROM dbusers WHERE engine='pgsql'")}
        st = dict(l.split("|") for l in data.pg("SELECT datname, concat(oid,'.',xact_commit-xact_commit%50,'.',tup_inserted,'.',tup_updated,'.',tup_deleted) FROM pg_database JOIN pg_stat_database USING(datname) WHERE NOT datistemplate;").splitlines()) if names else {}
        hs = dict(l.split("|") for l in data.pg("SELECT rolname, rolpassword FROM pg_authid WHERE rolpassword IS NOT NULL;").splitlines()) if roles else {}
        out.write(json.dumps({"dbs": {n: st.get(n, "") for n in names}, "roles": {k: x for k, x in hs.items() if k in roles}}).encode())
    elif v == "pg-dump":
        need(q1("SELECT 1 FROM databases WHERE engine='pgsql' AND name=?", a[0]), "No such database"); os.execvp("runuser", ["runuser", "-u", "postgres", "--", "pg_dump", "-Fc", a[0]])
    elif v == "unsent":
        need(state() == "returning", "This server is not coming back from an outage")
        for x in unsent(a[0]): out.write(json.dumps(x).encode() + b"\n")
    elif v == "since":
        need(state() == "returning", "This server is not coming back from an outage"); u = account(a[0]); t = int(a[1]); h = home(u); become(u); newer(h, t, out)
    else: raise PanelError("Unknown request")
    out.flush()


ROUNDCUBE = "/var/lib/dbconfig-common/sqlite3/roundcube/roundcube"


RCCONF, RCKEY = "/etc/roundcube/config.inc.php", re.compile(r"^(\s*\$config\['des_key'\]\s*=\s*)(['\"])([^'\"\\\n]{8,128})\2;", re.M)


def webmail_key(new=""):
    """The key that locks the passwords of people signed in to webmail. Both servers need the same one, or those people can't send after a switch."""
    try: s = open(RCCONF, encoding="utf-8", newline="").read()
    except OSError: return ""
    m = RCKEY.findall(s)
    if new and m and m[-1][2] != new and re.fullmatch(r"[^'\"\\\n]{8,128}", new):
        st = os.stat(RCCONF); write_if_changed(RCCONF, RCKEY.sub(lambda x: "%s'%s';" % (x[1], new), s), st.st_mode & 0o7777, st.st_uid, st.st_gid)
    return new or (m[-1][2] if m else "")


# ---------------------------------------------------------------- the panel's own data
def crontabs():
    out = {}
    for u in q("SELECT username FROM users WHERE uid IS NOT NULL"):
        try: out[u["username"]] = open("/var/spool/cron/crontabs/" + u["username"]).read()
        except OSError: pass
    return out


def export():
    db().execute("BEGIN")
    try: return {"now": int(time.time()), "ip": setting("ip"), "webmail_key": webmail_key(), "tables": {t: q("SELECT * FROM " + t) for t in TABLES}, "settings": {r["key"]: r["value"] for r in q("SELECT * FROM settings") if r["key"] not in LOCAL and (r["key"] in SHARED or not r["key"].startswith("fo_"))}, "cron": crontabs()}
    finally: db().execute("COMMIT")


def revision():
    return rev_of(export())


def apply(d, log, accept=False):
    """Make this server's accounts and settings equal to the live server's."""
    from . import accounts
    want = {u["username"]: u for u in d["tables"]["users"] if u["uid"] is not None}; have = {u["username"]: u for u in q("SELECT * FROM users WHERE uid IS NOT NULL")}; gone = have.keys() - want.keys()
    need(accept or not gone or (want and len(gone) <= max(1, len(have) // 2)), "The live server now has %d accounts and this copy has %d, so %d copies would be deleted. If that is right, press “Copy everything now”" % (len(want), len(have), len(gone)))
    for n in sorted(gone):
        log("Removing account " + n); run(["crontab", "-u", n, "-r"], check=False); run(["pkill", "-KILL", "-u", str(have[n]["uid"])], check=False); time.sleep(0.3); run(["userdel", "-r", n], check=False); run(["groupdel", n], check=False)
    for n, u in sorted(want.items()):
        v_username(n)
        try: p = pwd.getpwnam(n); need(p.pw_uid == u["uid"], "The user %s exists here with another number" % n)
        except KeyError:
            need(2000 <= u["uid"] < 60000 and not any(p.pw_uid == u["uid"] for p in pwd.getpwall()), "The user number %s is taken on this server" % u["uid"]); log("Adding account " + n)
            run(["groupadd", "-g", str(u["uid"]), n]); run(["useradd", "-m", "-u", str(u["uid"]), "-g", str(u["uid"]), "-c", "FreePanel account", "-G", accounts.NO_SSH, n]); os.chmod("/home/" + n, 0o700); p = pwd.getpwnam(n)
        sh = accounts.SHELLS[int(bool(u["shell"]))]
        if p.pw_shell != sh: run(["usermod", "-s", sh, n])
        old = have.get(n) or {}
        if u["syspw"] and u["syspw"] != old.get("syspw"): run(["chpasswd", "-e"], input="%s:%s\n" % (n, u["syspw"]))

    def put(ctx):
        sess = q("SELECT * FROM sessions WHERE user_id=actor_id"); names = {u["id"]: u["username"] for u in q("SELECT id,username FROM users")}
        for t in TABLES:
            cols = [c["name"] for c in q("SELECT name FROM pragma_table_info(?)", t)]; ex("DELETE FROM " + t)
            for r in d["tables"].get(t, []):
                r = {k: v for k, v in r.items() if k in cols}; ex("INSERT INTO %s(%s) VALUES(%s)" % (t, ",".join(r), ",".join("?" * len(r))), *r.values())
        now_ = {u["username"]: u["id"] for u in q("SELECT id,username FROM users")}; ex("DELETE FROM sessions")
        for s in sess:      # whoever is signed in here stays signed in if the live server knows them too
            i = now_.get(names.get(s["user_id"]))
            if i: s["user_id"] = s["actor_id"] = i; ex("INSERT INTO sessions(%s) VALUES(%s)" % (",".join(s), ",".join("?" * len(s))), *s.values())
        for k in [r["key"] for r in q("SELECT key FROM settings")]:
            if k not in LOCAL and (k in SHARED or not k.startswith("fo_")) and k not in d["settings"]: ex("DELETE FROM settings WHERE key=?", k)
        for k, v in d["settings"].items():
            if k not in LOCAL and (k in SHARED or not k.startswith("fo_")): note(k, v)
        ctx.touch(*SYNC_ORDER)
    with LOCK:
        db().execute("PRAGMA foreign_keys=OFF")
        try: transact(Ctx(), put)
        finally: db().execute("PRAGMA foreign_keys=ON")
    cur = crontabs()
    for n in want:
        c = d["cron"].get(n)
        if c != cur.get(n): run(["crontab", "-u", n] + (["-"] if c else ["-r"]), input=c, check=False)
    for n in want: accounts.apply_quota(q1("SELECT * FROM users WHERE username=?", n))


# ---------------------------------------------------------------- copying
def sync(log, accept=False, only=""):
    """Bring this copy up to date. `only` limits it to "panel" or "mail"; without it, everything is checked."""
    from . import mail, dns, data
    p = peer(); warn = []; own = setting("hostname")
    d = json.loads(far("panel")); since = d["now"]
    if only != "mail":
        keep = [x for n in (own, own + ".conf", "accounts") for x in ("-f", "P " + n, "-f", "- " + n)]
        for s in sysdirs():
            if os.path.isdir(s): rsync(s + "/", s + "/", *(["--delete"] + keep if s == "/etc/letsencrypt" else ["--delete"]))
        rsync("/etc/letsencrypt/", "/etc/letsencrypt/", "-f", "+ /accounts/***", "-f", "- *")
        apply(d, log, accept); webmail_key(d.get("webmail_key") or ""); note("fo_rev", rev_of(d))
        if only == "panel": return
    users = q("SELECT * FROM users WHERE uid IS NOT NULL ORDER BY username")
    for u in users:
        part = "mail/" if only == "mail" else ""
        if part and not os.path.isdir(home(u) + "/mail"): continue
        w = rsync("/home/%s/%s" % (u["username"], part), "/home/%s/%s" % (u["username"], part), "--numeric-ids", "--delete-delay")
        if w: warn.append("%s: %s" % (u["username"], w))
    if only == "mail": note("fo_mail", since); return
    log("Files and email: %d accounts checked" % len(users))
    if os.path.exists(ROUNDCUBE):
        b = far("webmail", binary=True); st = os.stat(ROUNDCUBE)
        if b[:15] == b"SQLite format 3": write_if_changed(ROUNDCUBE, b, 0o640, st.st_uid, st.st_gid)
    copy_pg(log); follow(log)
    set_setting("fo_sync", json.dumps({"since": since, "ended": int(time.time()), "accounts": len(users), "warn": warn[:10]})); set_setting("fo_mail", since)


def rev_of(d):
    d = json.loads(json.dumps(d)); d.pop("now"); d["tables"].pop("traffic"); d["settings"] = {k: v for k, v in d["settings"].items() if not k.startswith("cf_")}
    for rows in d["tables"].values():
        for r in rows:
            for k in VOLATILE & r.keys(): del r[k]
    return hashlib.sha256(json.dumps(d, sort_keys=True).encode()).hexdigest()[:16]


def copy_pg(log):
    """PostgreSQL has no row-by-row copying here: a database is copied whole when it has changed."""
    from . import data, backup
    if not q1("SELECT 1 FROM databases WHERE engine='pgsql'"): return
    need(data.has_pg(), "The live server has PostgreSQL databases. Install PostgreSQL on this server too, under Updates & Software")
    i = json.loads(far("pg-info")); done = json.loads(setting("fo_pg") or "{}"); there = set(data.pg("SELECT datname FROM pg_database;").split()); roles = set(data.pg("SELECT rolname FROM pg_roles;").split())
    for r in q("SELECT * FROM dbusers WHERE engine='pgsql'"):
        if r["name"] not in roles: data.pg('CREATE ROLE "%s" LOGIN;' % r["name"])
        if i["roles"].get(r["name"]): data.pg("ALTER ROLE \"%s\" PASSWORD %s;" % (r["name"], data.pglit(i["roles"][r["name"]])))
    for x in q("SELECT d.*, u.uid FROM databases d JOIN users u ON u.id=d.user_id WHERE d.engine='pgsql'"):
        n = x["name"]
        if n in there and done.get(n) == i["dbs"].get(n): continue
        g = q("SELECT * FROM dbgrants WHERE db_id=?", x["id"]); u = q1("SELECT * FROM users WHERE id=?", x["user_id"])
        if n not in there: data.pg('CREATE DATABASE "%s";' % n)
        if not g: continue
        for y in g: data.grant(Ctx(user=u), y["db_id"], y["dbuser_id"], y["privs"] if y["privs"] == "ALL" else y["privs"].split(","))
        with tempfile.TemporaryDirectory(dir=STATE) as t:
            s = far_stream("pg-dump", n)
            with open(t + "/d", "wb") as f: shutil.copyfileobj(s.stdout, f, 1 << 20)
            ended(s, "Copying the PostgreSQL database " + n); os.chmod(t, 0o755); backup.load_db(u, "pgsql", n, t + "/d", log)
        done[n] = i["dbs"].get(n); set_setting("fo_pg", json.dumps(done))


# ---------------------------------------------------------------- MariaDB replication
def db_config(id):
    semi = conf("fo_semi") == "1"
    c = "# Generated by FreePanel for the standby server\n[mysqld]\nserver_id = %d\nlog_bin = fp-bin\nrelay_log = fp-relay\nlog_slave_updates = 1\nbinlog_format = ROW\nbinlog_row_image = FULL\nexpire_logs_days = 3\nmax_binlog_size = 100M\nsync_binlog = 1\nskip_slave_start = 1\nslave_net_timeout = 30\nrpl_semi_sync_master_enabled = %d\nrpl_semi_sync_slave_enabled = %d\nrpl_semi_sync_master_timeout = 1500\nrpl_semi_sync_master_wait_point = AFTER_SYNC\n" % (id, semi, semi)
    if write_if_changed(CNF, c):
        try: run(["systemctl", "restart", "mariadb"])
        except PanelError:      # never leave the database down because of this
            os.unlink(CNF); run(["systemctl", "restart", "mariadb"]); raise PanelError("MariaDB did not start with its change log turned on, so it runs without it. See its log under Services")
    from . import data
    data.my("SET GLOBAL read_only=%d;" % passive())


def databases():
    from . import data
    return data.my("SELECT schema_name FROM information_schema.schemata WHERE schema_name NOT IN (%s);" % SYSDB).split()


def raw(sql):
    """Like data.my, but without escaping backslashes in the answer."""
    return run(["mariadb", "--no-defaults", "-u", "root", "-N", "-B", "--raw", "--default-character-set=utf8mb4"], input=sql).stdout


def drop_databases():
    from . import data
    data.my("SET sql_log_bin=0; " + " ".join("DROP DATABASE `%s`;" % n for n in databases()) + " DO 1;", timeout=900)


def slave():
    p = run(["mariadb", "--no-defaults", "-u", "root", "-E", "-e", "SHOW SLAVE STATUS"], check=False)
    return dict(x.split(": ", 1) if ": " in x else (x.rstrip(":"), "") for x in (l.strip() for l in p.stdout.splitlines()) if ":" in x)


def attach(pw, pos):
    from . import data
    need(re.fullmatch(r"(\d+-\d+-\d+(,\d+-\d+-\d+)*)?", pos), "Bad database position")
    run(["systemctl", "restart", "freepanel-tunnel"]); time.sleep(1)
    tls = "MASTER_SSL=0," + ("MASTER_SSL_VERIFY_SERVER_CERT=0," if tuple(map(int, facts()["db"].split("."))) >= (11, 3) else "")      # the tunnel already encrypts
    data.my("STOP SLAVE; SET GLOBAL gtid_slave_pos='%s'; CHANGE MASTER TO MASTER_HOST='127.0.0.1', MASTER_PORT=3307, MASTER_USER='fp_repl', MASTER_PASSWORD='%s', %s MASTER_CONNECT_RETRY=5, MASTER_USE_GTID=slave_pos; START SLAVE;" % (pos, pw, tls))


def position(line):
    m = re.match(rb"(?:-- )?SET GLOBAL gtid_slave_pos='([0-9,\-]*)'", line); return m and m[1].decode()


def seed(log):
    """Replace every database here with a fresh copy, then follow the live server's changes from that moment."""
    from . import data
    log("Copying all databases"); info = json.loads(far("db-info")); need(re.fullmatch(r"[0-9a-f]{40}", info["pw"]), "Bad answer")
    data.my("STOP SLAVE; RESET SLAVE ALL;"); drop_databases()
    mine = data.my("SELECT CONCAT(QUOTE(user),'@',QUOTE(host)) FROM mysql.user WHERE user NOT IN (%s) AND is_role='N';" % KEEPUSERS).splitlines()
    data.my("SET sql_log_bin=0; " + " ".join("DROP USER IF EXISTS %s;" % m for m in mine) + " DO 1;")
    for w, *sql in info["users"]:
        for x in sql: data.my("SET sql_log_bin=0; %s;" % x)
    data.my("RESET MASTER;"); tmp, pw = "fpseed_" + secrets.token_hex(4), secrets.token_hex(20); data.my("SET sql_log_bin=0; CREATE USER '%s'@'localhost' IDENTIFIED BY '%s'; GRANT ALL ON *.* TO '%s'@'localhost';" % (tmp, pw, tmp))
    try:      # database clients obey commands inside a dump, so this one runs as nobody
        nob = pwd.getpwnam("nobody"); s = far_stream("db-dump"); e = tempfile.TemporaryFile()
        c = subprocess.Popen(["mariadb", "--no-defaults", "-u", tmp, "--default-character-set=utf8mb4", "--max-allowed-packet=1G"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=e, env={"PATH": "/usr/bin:/bin", "MYSQL_PWD": pw}, user=nob.pw_uid, group=nob.pw_gid, extra_groups=[], cwd="/"); pos = None
        try:
            c.stdin.write(b"SET sql_log_bin=0; SET SESSION foreign_key_checks=0;\n")
            head, late, tail = True, False, collections.deque(maxlen=50)      # older versions write the position before the data, newer ones after it
            for l in s.stdout:
                if head:
                    head = not l.startswith(b"-- Current Database:"); late = late or b"printed later in the file" in l
                    if not late and pos is None: pos = position(l)
                tail.append(l[:300]); c.stdin.write(l)
            if late: pos = next((x for x in map(position, reversed(tail)) if x is not None), None)
            c.stdin.close()
        except BrokenPipeError: pass
        r = c.wait(); e.seek(0); why = e.read().decode("utf-8", "replace")[-400:]; need(r == 0, "Loading the databases failed: " + why); ended(s, "Copying the databases"); need(pos is not None, "The copy of the databases has no position to continue from")
    finally: data.my("SET sql_log_bin=0; DROP USER IF EXISTS '%s'@'localhost';" % tmp)
    if pos: data.my("SET GLOBAL gtid_binlog_state='%s';" % pos)      # so numbering continues from here if this server goes live
    attach(info["pw"], pos); set_setting("fo_seed", ""); set_setting("fo_seeded", int(time.time())); log("Databases copied: %d" % len(databases()))


def follow(log):
    """Keep replication running, and start over with a fresh copy when it can't continue."""
    from . import data
    want = setting("fo_seed")
    if want == "attach":
        try: info = json.loads(far("db-info")); attach(info["pw"], data.my("SELECT @@gtid_binlog_pos;").strip()); set_setting("fo_seed", ""); time.sleep(3)
        except PanelError as e: log("Continuing from the old position failed: %s" % e); set_setting("fo_seed", "seed")
    if setting("fo_seed") == "seed": seed(log); time.sleep(2)
    s = slave()
    if s.get("Slave_IO_Running") == "Yes" and s.get("Slave_SQL_Running") == "Yes": return
    if not s or s.get("Last_SQL_Errno", "0") != "0" or s.get("Last_IO_Errno") in ("1236", "1045", "1396"):
        log("The databases stopped following: %s" % (s.get("Last_SQL_Error") or s.get("Last_IO_Error") or "not set up")[:300]); seed(log); return
    run(["systemctl", "restart", "freepanel-tunnel"], check=False); data.my("START SLAVE;")


def db_state():
    if not passive(): return {}
    s = slave(); ok = s.get("Slave_IO_Running") == "Yes" and s.get("Slave_SQL_Running") == "Yes"
    return {"ok": ok, "behind": s.get("Seconds_Behind_Master") if ok else None, "error": (s.get("Last_SQL_Error") or s.get("Last_IO_Error") or "")[:300]}


def jump():
    """Move each table's next row number ahead, so rows the old server never sent still fit in the gap."""
    from . import data
    top = {"tinyint": 127, "smallint": 32767, "mediumint": 8388607, "int": 2147483647, "bigint": 9223372036854775807}; sql = []
    for l in data.my("SELECT t.table_schema,t.table_name,t.auto_increment,c.data_type,c.column_type LIKE '%%unsigned%%' FROM information_schema.tables t JOIN information_schema.columns c ON c.table_schema=t.table_schema AND c.table_name=t.table_name AND c.extra LIKE '%%auto_increment%%' WHERE t.table_type='BASE TABLE' AND t.auto_increment IS NOT NULL AND t.table_schema NOT IN (%s);" % SYSDB, timeout=600).splitlines():
        s, t, n, typ, uns = l.split("\t"); m = top.get(typ, 0) * (2 if uns == "1" else 1); by = min(JUMP, max(0, (m - int(n)) // 10))
        if by: sql.append("ALTER TABLE `%s`.`%s` AUTO_INCREMENT=%d;" % (s.replace("`", "``"), t.replace("`", "``"), int(n) + by))
    for x in sql:
        try: data.my(x, timeout=600)
        except PanelError as e: print("failover:", x, e, flush=True)


# ---------------------------------------------------------------- going live, and stepping back
def start_services():
    run(["systemctl", "daemon-reload"]); run(["systemctl", "reset-failed"], check=False)
    apps = ["freepanel-app-%d" % a["id"] for a in q("SELECT a.id FROM apps a JOIN users u ON u.id=a.user_id WHERE a.enabled=1 AND u.suspended=0")]
    for s in STOP + apps: run(["systemctl", "start", s], check=False)


def go_live():
    from . import data, cloudflare
    armed = setting("fo_armed") == "1"; set_setting("fo_state", "live"); lease(armed); data.my("SET GLOBAL read_only=0;"); run(["systemctl", "stop", "freepanel-tunnel"], check=False)
    transact(Ctx(), lambda c: c.touch(*SYNC_ORDER)); start_services(); set_setting("fo_last", ""); cloudflare.poke(); print("failover: this server is live", flush=True)


def stop_services():
    """Stop everything that could take in new data. Also used by the watchdog, so it must not need the agent."""
    if os.path.exists(LIVE): os.unlink(LIVE)
    apps = [f[:-8] for f in os.listdir("/etc/systemd/system") if re.fullmatch(r"freepanel-app-\d+\.service", f)]; units = STOP + apps
    run(["systemctl", "stop", "--no-block"] + units, check=False)
    run(["mariadb", "--no-defaults", "-u", "root", "-e", "SET GLOBAL read_only=1"], check=False, timeout=15)
    for _ in range(20):
        if not any(x in ("active", "deactivating", "reloading") for x in run(["systemctl", "is-active"] + units, check=False).stdout.split()): break
        time.sleep(0.5)
    else: run(["systemctl", "kill", "-s", "KILL"] + units, check=False)


def stand_down(to, first=False):
    if state() == to and not os.path.exists(LIVE) and not first: return
    set_setting("fo_state", to); set_setting("fo_armed", "0"); set_setting("fo_borrowed", ""); stop_services()
    transact(Ctx(), lambda c: c.touch("ssh", "dns"))
    for u in q("SELECT uid FROM users WHERE uid IS NOT NULL"): run(["pkill", "-KILL", "-u", str(u["uid"])], check=False)
    from . import data
    data.my("SET GLOBAL read_only=1;"); print("failover: this server is not live any more (%s)" % to, flush=True)


def promote(planned):
    from . import data
    try:
        data.my("STOP SLAVE IO_THREAD;"); end = time.time() + 60
        while time.time() < end:      # finish applying what has already arrived
            s = slave()
            if s.get("Slave_SQL_Running") != "Yes" or s.get("Read_Master_Log_Pos") == s.get("Exec_Master_Log_Pos") and s.get("Master_Log_File") == s.get("Relay_Master_Log_File"): break
            time.sleep(0.5)
    except PanelError as e: print("failover:", e, flush=True)
    last = json.loads(setting("fo_sync") or "{}"); set_setting("fo_cut", json.dumps({"gtid": data.my("SELECT @@gtid_slave_pos;").strip(), "since": last.get("since", 0), "at": int(time.time())}))
    data.my("STOP SLAVE; RESET SLAVE ALL; SET GLOBAL read_only=0;")
    if not planned: jump()
    set_setting("fo_epoch", max(epoch(), int(S["peer"].get("epoch") or 0)) + 1); set_setting("fo_armed", "0"); set_setting("fo_merged", ""); go_live()


def switch(log, drill=False, force=False):
    """A planned change of roles, started on the server that is not live. Nothing is lost: the live server stops first."""
    need(passive() and state() == "waiting", "This server is not waiting"); need(not setting("fo_seed"), "The databases are not copied yet"); need(force or not blockers(), "Not possible yet: " + "; ".join(blockers()))
    with _work:
        S["busy"] = "switch"
        try:
            log("Copying the latest changes while the other server keeps running"); sync(log)
            log("Stopping the other server"); r = ask({"op": "handover"}, 110)
            try:
                need(re.fullmatch(r"[0-9,\-]*", r["gtid"]), "Bad answer"); log("Copying the last changes"); sync(log)
                from . import data
                if r["gtid"]: need(data.my("SELECT MASTER_GTID_WAIT('%s',90);" % r["gtid"], timeout=120).strip() == "0", "The databases did not catch up in time")
                promote(True)
            except BaseException:
                if state() != "live":
                    log("That failed, so the other server continues"); ask({"op": "resume"})
                raise
            set_setting("fo_borrowed", ("drill" if drill else "") if role() == "standby" else ""); log("This server is live.")
        finally: S["busy"] = ""
    tell(1, "%s is now live" % setting("hostname"), "This was a planned switch from %s. %s" % (peer()["hostname"], "The main server takes over again in about 10 minutes." if drill else "Nothing needs doing."))


def takeover(why):
    with_work = _work.acquire(timeout=20)      # a copy in progress can hang on the server that just died
    S["busy"] = "switch"
    try:
        promote(False); set_setting("fo_borrowed", "1" if role() == "standby" else "")
        from . import cloudflare
        cf = "Cloudflare is being told to send visitors here." if cloudflare.on() else "Point your domains at %s yourself: Cloudflare is not connected." % setting("ip")
        tell(2, "%s has taken over" % setting("hostname"), "%s\n%s\nThe last full copy of files was made %s." % (why, cf, time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(json.loads(setting("fo_cut"))["since"]))))
    finally:
        S["busy"] = ""
        if with_work: _work.release()


def blockers():
    a, b = facts(), S["peer"].get("facts") or {}; out = []
    if not b: return ["the other server has not answered yet"]
    if a["build"] != b["build"]: out.append("the two servers run different versions of FreePanel")
    miss = set(b["php"]) - set(a["php"])
    if miss: out.append("PHP %s is missing on this server" % ", ".join(sorted(miss)))
    if b["pg"] and not a["pg"] and q1("SELECT 1 FROM databases WHERE engine='pgsql'"): out.append("PostgreSQL is missing on this server")
    if a["db"] and b["db"] and tuple(map(int, a["db"].split("."))) < tuple(map(int, b["db"].split("."))): out.append("this server's MariaDB (%s) is older than the other one's (%s)" % (a["db"], b["db"]))
    return out


# ---------------------------------------------------------------- the main loops
def talk():
    """One exchange with the other server, and what follows from it."""
    st = state()
    if st == "live":
        if not os.path.exists(LIVE): set_setting("fo_state", "hold"); set_setting("fo_last", "1"); S["start"] = now(); return      # restarted, or stopped by the watchdog
        if now() - S["contact"] < 45: return      # the other server calls regularly; only ask when it doesn't
    if setting("fo_gone") == "1": return
    sy = json.loads(setting("fo_sync") or "{}"); fresh = bool(sy) and not setting("fo_seed") and time.time() - sy["ended"] < 86400
    want = st == "waiting" and conf("fo_auto") == "1" and bool(conf("fo_wkey")) and fresh
    if not want and st == "waiting": note("fo_armed", "0")
    try: r = ask({"state": me()["state"], "epoch": epoch(), "ack": S["peer"].get("rid"), "armed": want, "wait": wait(), "facts": facts(), "last": setting("fo_last"), "sync": {**sy, "db": S.get("db") or {}, "error": setting("fo_error")} if passive() else {}, "problems": S["problems"]})
    except PanelError as e: S["why"] = str(e); return alone(st)
    S["contact"] = now(); S["why"] = ""; S["peer"] = {**r, "at": time.time()}
    if state() != st: return
    if st == "live":
        if r["state"] == "live" and (r["epoch"], role() != "main") > (epoch(), role() == "main"): stand_down("returning")
        return
    if r["state"] == "live":
        S["both"] = 0
        if st == "hold": set_setting("fo_state", "returning" if r["epoch"] > epoch() else "waiting"); st = state()
        if st == "waiting":
            if setting("fo_last") == "1" and r["epoch"] > epoch(): set_setting("fo_last", ""); set_setting("fo_epoch", r["epoch"]); set_setting("fo_seed", setting("fo_seed") or "attach"); _go.set()
            note("fo_epoch", max(epoch(), r["epoch"])); note("fo_armed", "1" if want and r["armed"] else "0")
            for k, v in r["shared"].items():
                if k in SHARED: note(k, v)
            if r["rev"] != setting("fo_rev"): _go.set()
        elif st == "returning" and r["merged"]: _go.set()
        return
    if st in ("hold", "waiting") and r["state"] in ("hold", "waiting") and S["busy"] != "switch":      # nobody is live: whoever was last carries on
        S["both"] = S["both"] or now()
        if setting("fo_last") == "1" and (st == "hold" or now() - S["both"] > 30) and (r.get("last") != "1" or epoch() > r["epoch"] or epoch() == r["epoch"] and role() == "main"): S["both"] = 0; go_live()


def alone(st):
    """The other server doesn't answer."""
    w = S["wit"]; w = w if w and now() - w["at"] < wait() / 4 else None
    if st == "hold" and setting("fo_last") == "1":
        if conf("fo_auto") == "1":
            if w and not w["granted"] and not (w["peer"] == "live" and w["epoch"] > epoch()): go_live()      # the witness never let the other one take over
        elif now() - max(S["start"], S["contact"]) > 120: go_live()
    elif st == "waiting" and setting("fo_armed") == "1" and now() - max(S["contact"], S["start"]) >= wait() and w and w["age"] is not None and w["age"] >= wait():
        S["both"] = 0; takeover("%s did not answer this server or the witness for %d minutes." % (peer()["hostname"], wait() // 60))


def beat_loop():
    S["start"] = now()
    if role() == "main" or role() == "standby":
        try: gates(True)
        except Exception: traceback.print_exc()
    while True:
        try:
            if role(): talk()
        except Exception: traceback.print_exc()
        close_db(); time.sleep(beat())


def work_loop():
    from . import data
    last_full = last_mail = last_try = 0.0; quiet = lambda s: None
    while True:
        _go.wait(20); _go.clear()
        try:
            st = state() if role() and setting("fo_gone") != "1" else ""
            if st == "waiting" and not S.get("db"): S["db"] = db_state()
            if st == "waiting" and S["peer"].get("state") == "live" and _work.acquire(blocking=False):
                try:
                    t = now(); full = t - last_full > int(conf("fo_every")) * 60 or setting("fo_seed"); S["busy"] = "copying"
                    if full: last_full = t; sync(quiet); last_mail = t
                    elif S["peer"].get("rev") != setting("fo_rev"): sync(quiet, only="panel")
                    elif t - last_mail > 120: last_mail = t; sync(quiet, only="mail")
                    data.my("SET GLOBAL read_only=1;"); S["db"] = db_state()
                    if not S["db"]["ok"] and not full: follow(quiet); time.sleep(2); S["db"] = db_state()
                    note("fo_error", "")
                    if full: own_cert(); S["problems"] = blockers()
                except Exception as e:
                    if not isinstance(e, PanelError): traceback.print_exc()
                    print("failover: copying:", e, flush=True); note("fo_error", str(e)[:500]); note("fo_errsince", setting("fo_errsince") or int(time.time()))
                else: note("fo_errsince", "")
                finally: S["busy"] = ""; _work.release()
                give_back()
            elif st == "returning" and S["peer"].get("merged"):
                with _work: S["busy"] = "copying"; keep_old(); set_setting("fo_epoch", S["peer"]["epoch"]); set_setting("fo_last", ""); set_setting("fo_seed", "seed"); set_setting("fo_rev", ""); set_setting("fo_state", "waiting"); last_full = 0; S["busy"] = ""; _go.set()
            elif st == "live" and S["peer"].get("state") == "returning" and setting("fo_merged") != "1" and time.time() - last_try > 600:
                last_try = time.time(); start_job(None, "Bring in what %s had not sent" % peer()["hostname"], merge)
            elif st == "live" and S["peer"].get("state") != "returning": last_try = 0
        except Exception: traceback.print_exc(); S["busy"] = ""
        close_db()


def give_back():
    """After an outage the main server takes over again once it has been well for a while."""
    b = S["peer"].get("borrowed"); s = json.loads(setting("fo_sync") or "{}")
    if role() != "main" or not b or conf("fo_back") != "1" or setting("fo_error") or setting("fo_seed") or not (S.get("db") or {}).get("ok"): S["well"] = 0; return
    S["well"] = S.get("well") or now()
    if now() - S["well"] > (600 if b == "drill" else int(conf("fo_stable")) * 60) and s.get("ended"): S["well"] = 0; start_job(None, "Switch back to this server", switch)


def own_cert():
    """The web server is stopped here, so the certificate for this server's own name is renewed on its own."""
    h = setting("hostname"); f = "/etc/letsencrypt/live/%s/fullchain.pem" % h
    if os.path.exists(f) and time.time() - int(setting("fo_cert") or 0) > 86400:
        from . import web_sites
        exp = web_sites.cert_info(f)["expires"]
        if exp and exp - time.time() < 25 * 86400: set_setting("fo_cert", int(time.time())); run(["certbot", "renew", "--cert-name", h, "--standalone", "--non-interactive"], check=False, timeout=300); run(["/usr/local/bin/freepanel", "call", "admin.cert_renewed"], check=False)


def watchdog():
    while True:
        try:
            t, limit = map(float, open(LIVE).read().split())
            if limit and now() - t > limit: print("no sign of the other server or the witness for %d seconds: stopping this server's services" % (now() - t), flush=True); stop_services()
        except (OSError, ValueError): pass
        time.sleep(2)


# ---------------------------------------------------------------- bringing back what the old server never sent
def keep_old():
    """Before old data is replaced, put a copy of it aside."""
    from . import data
    d = "%s/%s" % (KEPT, time.strftime("%Y%m%d-%H%M%S")); os.makedirs(d, 0o700); L = databases()
    if L:
        with open(d + "/databases.sql.gz", "wb") as f:
            a = subprocess.Popen(["mariadb-dump", "--no-defaults", "-u", "root", "--single-transaction", "--quick", "--routines", "--events", "--hex-blob", "--databases"] + L, stdout=subprocess.PIPE); b = subprocess.run(["gzip", "-1"], stdin=a.stdout, stdout=f); a.stdout.close(); need(a.wait() == 0 and b.returncode == 0, "The old databases could not be put aside, so nothing is replaced yet")
    for x in (q("SELECT name FROM databases WHERE engine='pgsql'") if data.has_pg() else []):
        with open("%s/pg-%s.dump" % (d, x["name"]), "wb") as f: subprocess.run(["runuser", "-u", "postgres", "--", "pg_dump", "-Fc", x["name"]], stdout=f)
    write_if_changed(d + "/panel.json", json.dumps(export()), 0o600)
    for old in sorted(os.listdir(KEPT))[:-3]: shutil.rmtree(KEPT + "/" + old, ignore_errors=True)


NUM = {"tinyint", "smallint", "mediumint", "int", "bigint", "decimal", "year"}
def columns(db_, t):
    from . import data
    L = [l.split("\t") for l in data.my("SELECT column_name,data_type,column_type LIKE '%%unsigned%%',column_key='PRI',extra LIKE '%%GENERATED%%' FROM information_schema.columns WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position;" % (data.lit(db_), data.lit(t))).splitlines()]
    return [dict(name=c[0], type=c[1], uns=c[2] == "1", pk=c[3] == "1", gen=c[4] == "1") for c in L]


def literal(c, v):
    """A value as mariadb-binlog prints it, as SQL to compare with. None when it is not printed exactly."""
    if v == "NULL": return "NULL"
    t = c["type"]
    if t in NUM or t in ("enum", "set"):
        m = re.fullmatch(r"(-?[0-9.]+)(?: \((\d+)\))?", v); return None if not m else m[2] if m[2] and c["uns"] else m[1]
    if t == "timestamp": return "FROM_UNIXTIME(%s)" % v if re.fullmatch(r"[0-9.]+", v) else None
    if t == "bit": return v if re.fullmatch(r"b'[01]*'", v) else None
    if t in ("float", "double") or not (v[:1] == "'" and v[-1:] == "'"): return None
    return "X'%s'" % re.sub(rb"\\x([0-9a-fA-F]{2})|\\(.)", lambda m: bytes([int(m[1], 16)]) if m[1] else m[2], v[1:-1].encode("latin-1"), flags=re.S).hex()


def unsent(pos):
    """The net row changes in this server's log after a position. The log's text holds statements as customers wrote them, with
    line breaks, so they can fake lines in it. Reading it once for each database limits what a fake line can name to its author's own."""
    todo = {}; mine = set(databases())
    for x in log_rows(pos, None):
        if x["db"] in mine: todo[x["db"]] = 1
        elif not x["db"]: yield x
    for d in todo: yield from log_rows(pos, d)


def log_rows(pos, only):
    """Without a database: which databases changed (as bare names) and the changes to structure. With one: its rows, as first and last state."""
    from . import data
    need(re.fullmatch(r"(\d+-\d+-\d+(,\d+-\d+-\d+)*)?", pos), "Bad position"); files = [data.my("SELECT @@datadir;").strip() + l.split("\t")[0] for l in data.my("SHOW BINARY LOGS;").splitlines()]; done = {x.split("-")[0]: int(x.split("-")[2]) for x in pos.split(",") if x}
    e = tempfile.TemporaryFile(); p = subprocess.Popen(["mariadb-binlog", "--no-defaults", "--base64-output=DECODE-ROWS", "-v"] + (["--database=" + only] if only else []) + files, stdout=subprocess.PIPE, stderr=e)
    rows, order, skip, cur, cols, n, other, names = {}, [], True, None, {}, 0, [], set()

    def finish(c):
        if not c: return
        k = (c["db"], c["t"])
        if k not in cols: cols[k] = columns(*k)
        C = cols[k]; pk = [i for i, x in enumerate(C) if x["pk"]]; img = c["set"] or c["where"]
        if not C or not pk or len(img) != len(C): other.append({"db": c["db"], "t": c["t"], "op": "?", "why": "This table has no primary key" if C else "This table is gone"}); return
        def key(im): return tuple(literal(C[i], im[i]) for i in pk)
        was = {C[i]["name"]: literal(C[i], v) for i, v in enumerate(c["where"]) if not C[i]["gen"]} if c["op"] != "I" else None
        for op, im in ([("D", c["where"]), ("I", c["set"])] if c["op"] == "U" and key(c["where"]) != key(c["set"]) else [(c["op"], img)]):
            id = k + key(im); r = rows.get(id)
            if not r: r = rows[id] = {"before": was if op != "I" else None, "key": dict(zip([C[i]["name"] for i in pk], key(im)))}; order.append(id)
            r["there"] = op != "D"
    for raw in p.stdout:
        l = raw.decode("latin-1").rstrip("\n"); m = re.match(r"#\d{6} .*\bGTID (\d+)-(\d+)-(\d+)", l)
        if m: finish(cur); cur = None; skip = int(m[3]) <= done.get(m[1], 0); continue
        if skip: continue
        if l.startswith("### "):
            b = l[4:]; m = re.fullmatch(r"(INSERT INTO|UPDATE|DELETE FROM) `(.+?)`\.`(.+)`", b)
            if m and only is None: names.add(m[2].encode("latin-1").decode("utf-8", "replace")); continue
            if m:
                finish(cur); cur = None
                if m[2].encode("latin-1").decode("utf-8", "replace") != only: continue
                n += 1; need(n <= BIGMERGE, "There are more than %d unsent changes" % BIGMERGE); cur = {"op": m[1][0], "db": m[2].encode("latin-1").decode("utf-8", "replace"), "t": m[3].encode("latin-1").decode("utf-8", "replace"), "where": [], "set": []}; part = None
            elif b in ("SET", "WHERE") and cur: part = b.lower()
            elif cur and part and re.match(r"  @\d+=", b): cur[part].append(b.split("=", 1)[1])
        elif only is None and re.match(r"(CREATE|ALTER|DROP|TRUNCATE|RENAME|GRANT|REVOKE)\b", l, re.I) and not re.match(r"DROP (TEMPORARY|USER IF EXISTS '(hdr|fpseed)_)|(CREATE|GRANT).*'(hdr|fpseed)_|DROP /\*!", l, re.I): other.append({"op": "?", "db": "", "t": "", "why": l.encode("latin-1").decode("utf-8", "replace")[:1000]})
    finish(cur); e.seek(0); err = e.read().decode("utf-8", "replace"); need(p.wait() == 0, "The change log could not be read: " + err[-300:])
    for d in names: yield {"db": d}
    for id in order:
        r = rows[id]; db_, t = id[:2]; C = [c for c in cols[id[:2]] if not c["gen"]]; after = None
        if None in r["key"].values(): other.append({"op": "?", "db": db_, "t": t, "why": "A row could not be identified"}); continue
        if not r["there"] and not r["before"]: continue      # came and went without the other server knowing
        if r["there"]:      # the row itself is still here, which is exact where the log is rounded
            pick = lambda c: "`%s`" % c["name"].replace("`", "``") if c["type"] in NUM else "`%s`+0e0" % c["name"].replace("`", "``") if c["type"] in ("float", "double") else "HEX(CAST(`%s` AS CHAR))" % c["name"].replace("`", "``") if c["type"] in ("date", "datetime", "timestamp", "time", "uuid", "inet4", "inet6") else "HEX(`%s`)" % c["name"].replace("`", "``")
            got = data.my("SET time_zone='+00:00'; SELECT %s FROM `%s`.`%s` WHERE %s;" % (",".join(pick(c) for c in C), db_.replace("`", "``"), t.replace("`", "``"), where(r["key"]))).rstrip("\n").split("\t")
            if len(got) != len(C): continue
            after = {c["name"]: "NULL" if v == "NULL" else v if c["type"] in NUM or c["type"] in ("float", "double") else "X'%s'" % v if c["type"] != "bit" else "0x" + (v or "0") for c, v in zip(C, got)}
        yield {"op": "I" if not r["before"] else "U" if after else "D", "db": db_, "t": t, "key": r["key"], "before": r["before"], "after": after, "enum": [c["name"] for c in C if c["type"] in ("enum", "set")]}
    seen = set()
    for x in other:
        k = json.dumps(x)
        if k not in seen: seen.add(k); yield x


LIT = re.compile(r"NULL|-?[0-9.]+(e[+-]?\d+)?|X'[0-9A-Fa-f]*'|b'[01]*'|0x[0-9A-Fa-f]+|FROM_UNIXTIME\([0-9.]+\)")
def name(n): return "`%s`" % n.replace("`", "``")
def where(vals, enum=()): return " AND ".join("%s%s<=>%s" % (name(k), "+0" if k in enum else "", v) for k, v in vals.items() if v is not None)


class Sql:
    """One long database session that answers each statement with the number of rows it changed, or an error."""
    def __init__(self):
        self.p = subprocess.Popen(["mariadb", "--no-defaults", "-u", "root", "-N", "-B", "-n", "-f", "--default-character-set=utf8mb4"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL); self.do("SET time_zone='+00:00', sql_mode='NO_BACKSLASH_ESCAPES'")

    def do(self, sql):
        self.p.stdin.write((sql + ";\nSELECT CONCAT('n=',ROW_COUNT());\n").encode()); self.p.stdin.flush(); got = []
        while True:
            l = self.p.stdout.readline().decode("utf-8", "replace"); need(l, "The database connection was lost"); l = l.rstrip("\n")
            if l.startswith("n="): return int(l[2:]), got
            got.append(l)

    def count(self, t, w): r = self.do("SELECT COUNT(*) FROM %s WHERE %s" % (t, w))[1]; return int(r[0]) if r else -1
    def close(self): self.p.stdin.close(); self.p.wait()


def put_row(s, x, force=False):
    """Apply one unsent change if nobody touched that row here meanwhile. Returns whether it is in place."""
    t = "%s.%s" % (name(x["db"]), name(x["t"])); k = where(x["key"]); same = lambda v, e=(): where(v, e); sets = lambda: ",".join("%s=%s" % (name(c), v) for c, v in x["after"].items())
    if x["after"] and s.count(t, same(x["after"])) > 0: return True
    if force:
        if not x["after"]: s.do("DELETE FROM %s WHERE %s" % (t, k)); return s.count(t, k) == 0
        s.do(("UPDATE %s SET %s WHERE %s" if s.count(t, k) else "INSERT INTO %s SET %s") % ((t, sets(), k) if s.count(t, k) else (t, sets()))); return s.count(t, same(x["after"])) > 0
    if x["op"] == "I": return s.do("INSERT INTO %s SET %s" % (t, sets()))[0] == 1
    unchanged = "%s AND %s" % (k, same(x["before"], x["enum"]))
    if x["op"] == "U": return s.do("UPDATE %s SET %s WHERE %s" % (t, sets(), unchanged))[0] == 1
    return s.count(t, k) == 0 or s.do("DELETE FROM %s WHERE %s" % (t, unchanged))[0] == 1


def merge(log):
    with _work:
        S["busy"] = "merging"
        try:
            c = json.loads(setting("fo_cut") or "null"); need(c, "The moment of the takeover is not known"); files = kept = lost = 0
            for u in q("SELECT * FROM users WHERE uid IS NOT NULL"):
                st = far_stream("since", u["username"], str(c["since"])); lib = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                r = run_in(["/usr/bin/python3", "-P", "-m", "freepanel.failover", "take", home(u)], st.stdout, u, lib); ended(st, "Files of " + u["username"]); files += r[0]; kept += r[1]
                for x in r[2]: log("Not brought in for %s: %s" % (u["username"], x)); lost += 1
            need(not lost, "%d files could not be saved here, so nothing on %s is replaced yet. The log above names them. This is tried again every 10 minutes. Free up space here, or choose “Skip its last changes” under Standby Server" % (lost, peer()["hostname"]))
            items = [json.loads(l) for l in far("unsent", c["gtid"] or "0-0-0", timeout=3600).splitlines()]; bad, done = [], 0
            for x in items:
                need(x["op"] == "?" or all(v is None or LIT.fullmatch(v) for m in (x["key"], x["before"] or {}, x["after"] or {}) for v in m.values()), "Unexpected data")
            if items:
                from . import data
                live = set(databases()); s = Sql()
                try:
                    todo = [x for x in items if x["op"] in "IU" and x["db"] in live] + [x for x in items if x["op"] == "D" and x["db"] in live]; left = []
                    for x in todo:
                        if put_row(s, x): done += 1
                        else: left.append(x)
                    for x in left:      # some rows needed another one first
                        if put_row(s, x): done += 1
                        else: bad.append(x)
                finally: s.close()
                bad += [x for x in items if x["op"] == "?" or x["db"] not in live]
                for x in bad: ex("INSERT INTO conflicts(ts,place,item) VALUES(?,?,?)", int(time.time()), "%s.%s" % (x["db"], x["t"]) if x["db"] else "", json.dumps(x))
            log("Database changes: %d brought in, %d need a look" % (done, len(bad)))
            log("Files and emails: %d brought in, %d set aside in the failover-kept folder of their account" % (files, kept)); set_setting("fo_merged", "1")
            tell(1, "%s is back" % peer()["hostname"], "It is getting a fresh copy now. From before the outage, %d database changes and %d files or emails were brought in.%s%s" % (done, files, "\n%d database changes need a look: see Standby Server." % len(bad) if bad else "", "\n%d files had changed on both servers. The older versions are in the failover-kept folder of each account." % kept if kept else ""))
        finally: S["busy"] = ""


def run_in(cmd, stdin, u, lib):
    p = subprocess.run(cmd, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, user=u["uid"], group=u["uid"], extra_groups=[], cwd="/", env={"PATH": "/usr/bin:/bin", "PYTHONPATH": lib, "HOME": home(u)}, umask=0o022)
    need(p.returncode == 0, "Files of %s: %s" % (u["username"], p.stderr.decode("utf-8", "replace")[-300:])); return json.loads(p.stdout)


BOX = re.compile(r"(mail/[^/]+/[^/]+/)(?:.*/)?(?:cur|new)/([^/:]+)(?::[^/]*)?")
def newer(h, since, out):
    """Runs as the account: every file that changed after the last copy, as a tar."""
    with tarfile.open(fileobj=out, mode="w|") as tf:
        for r, ds, fs in os.walk(h):
            ds[:] = [d for d in ds if not (r == h and d in ("tmp", "logs", "failover-kept", ".cache", ".npm")) and not os.path.islink(os.path.join(r, d))]
            for n in fs:
                p = os.path.join(r, n)
                if n.startswith(("dovecot", "maildirsize", ".lock")) and "/mail/" in p: continue
                try:
                    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                    with os.fdopen(fd, "rb") as f:
                        st = os.fstat(fd)
                        if not (st.st_mode & 0o170000 == 0o100000 and st.st_ctime >= since - 5): continue
                        i = tarfile.TarInfo(os.path.relpath(p, h)); i.size, i.mtime, i.mode = st.st_size, int(st.st_mtime), st.st_mode & 0o777; tf.addfile(i, f)
                except OSError: continue


def take(h):
    """Runs as the account: add files that are missing here, and set aside older versions of the ones that differ."""
    boxes, new, kept, bad = {}, 0, 0, []
    def known(box):
        if box not in boxes: boxes[box] = {f.split(":")[0] for r, _, fs in os.walk(os.path.join(h, box)) if os.path.basename(r) in ("cur", "new") for f in fs}
        return boxes[box]
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as tf:
        for m in tf:
            n = os.path.normpath(m.name)
            if not m.isreg() or n.startswith(("/", "..")): continue
            try:      # one file that doesn't fit must not hold up the rest
                b = BOX.fullmatch(n); data_ = tf.extractfile(m); to = os.path.join(h, n)
                if b and b[2] in known(b[1]): continue
                if not b and os.path.lexists(to):
                    with tempfile.TemporaryFile(dir=h) as t:
                        shutil.copyfileobj(data_, t); t.seek(0)
                        if os.path.isfile(to) and os.path.getsize(to) == m.size and hashlib.file_digest(open(to, "rb"), "sha256").digest() == hashlib.file_digest(t, "sha256").digest(): continue
                        t.seek(0); to = os.path.join(h, "failover-kept", n); os.makedirs(os.path.dirname(to), exist_ok=True); shutil.copyfileobj(t, open(to, "wb")); kept += 1
                else:
                    try: os.makedirs(os.path.dirname(to), exist_ok=True)
                    except (FileExistsError, NotADirectoryError):      # a folder there, a file here
                        to = os.path.join(h, "failover-kept", n.replace("/", "__")[-200:]); os.makedirs(os.path.dirname(to), exist_ok=True); kept += 1; new -= 1
                    with open(to, "wb" if "/failover-kept/" in to else "xb") as f: shutil.copyfileobj(data_, f)
                    new += 1
                os.chmod(to, m.mode & 0o777); os.utime(to, (m.mtime, m.mtime))
            except OSError as e: bad.append("%s: %s" % (n, e.strerror or e))
    print(json.dumps([new, kept, bad[:20]]))


# ---------------------------------------------------------------- DNS while two servers are paired
def addresses(recs):
    """Published records name whichever server is live, change quickly, and let both servers send mail."""
    p = peer()
    if not p: return recs
    a, b = (p, {"ip": setting("ip"), "ip6": setting("ip6")}); live, off = ((b, a) if state() == "live" else (a, b)); out = []; extra = {r["ip"]: r["node"] for r in q("SELECT ip,node FROM ips")}
    for r in recs:
        r = dict(r); k = {"A": "ip", "AAAA": "ip6"}.get(r["type"])
        if k == "ip" and r["value"] in extra:      # an address of one server only: the other answers on its main one
            r.update(value=r["value"] if extra[r["value"]] == live["ip"] else live["ip"], ttl=min(r["ttl"] or 300, 300))
        elif k and r["value"] in {live[k], off[k]} - {""}:
            if not live[k]: continue
            r.update(value=live[k], ttl=min(r["ttl"] or 300, 300))
        elif r["type"] == "TXT" and r["value"].startswith("v=spf1 "):
            for k, tag in (("ip", "ip4:"), ("ip6", "ip6:")):
                for x, y in ((a[k], b[k]), (b[k], a[k])):
                    if x and y and tag + x in r["value"].split() and tag + y not in r["value"].split(): r["value"] = r["value"].replace(tag + x, tag + x + " " + tag + y, 1)
        out.append(r)
    return out


def ns_address(first):
    """With two servers the first nameserver is the main one and the second is the standby. Both know every zone."""
    p = peer(); return setting("ip") if not p or (role() == "main") == first else p["ip"]


# ---------------------------------------------------------------- alerts
def check():
    out = {}
    if not role(): return out
    p = peer(); silent = time.time() - S["peer"]["at"] if S["peer"].get("at") else now() - S["start"]
    if setting("fo_gone") == "1": out["failover:gone"] = (1, "%s has ended the pairing" % p["hostname"], "Open Standby Server to finish it here too.")
    elif state() == "live":
        s = S["peer"].get("sync") or {}
        if silent > 600: out["failover:peer"] = (1, "%s does not answer" % p["hostname"], "This server is live and works, but nothing is keeping a copy of it.")
        elif s.get("error"): out["failover:sync"] = (1, "The standby copy is not up to date", s["error"])
        elif s.get("ended") and time.time() - s["ended"] > max(7200, int(conf("fo_every")) * 180): out["failover:sync"] = (1, "The standby copy is not up to date", "The last full copy was made %d hours ago." % ((time.time() - s["ended"]) // 3600))
        if S["peer"].get("problems"): out["failover:fit"] = (1, "The standby server is not ready to take over", "On %s: %s." % (p["hostname"], "; ".join(S["peer"]["problems"])))
        from . import cloudflare
        if fixed := cloudflare.stuck(): out["failover:dns"] = (1, "Some domains would not follow a switch", "The addresses of %s at Cloudflare were added by hand, so FreePanel does not change them. Open Cloudflare in the menu and choose “Let FreePanel manage them”." % ", ".join(fixed[:10]))
        if S["peer"].get("state") == "returning" and time.time() - (json.loads(setting("fo_cut") or "null") or {}).get("at", time.time()) > 900 and q1("SELECT 1 FROM jobs WHERE title LIKE 'Bring in what%' AND status='failed' AND started>?", int(time.time()) - 3600) and setting("fo_merged") != "1":
            out["failover:merge"] = (1, "The last changes from %s could not be brought in" % p["hostname"], "This server is live, and the other one waits with its old data untouched. The task “Bring in what %s had not sent” under Tasks says why." % p["hostname"])
    elif state() in ("hold", "returning") and now() - S["start"] > 900: out["failover:hold"] = (2, "This server is waiting and not serving any sites", "It can't tell whether the other server is live. See Standby Server.")
    if conf("fo_auto") == "1" and (not S["wit"] or now() - S["wit"]["at"] > 600) and now() - S["start"] > 600: out["failover:witness"] = (1, "The witness is silent", "Without it the standby won't take over by itself. Check the machine it runs on.")
    n = q1("SELECT count(*) n FROM conflicts")["n"]
    if n and state() == "live": out["failover:conflicts"] = (1, "%d database changes need a look" % n, "They were made just before an outage and could not be brought in by themselves. See Standby Server.")
    return out


# ---------------------------------------------------------------- API
@api("failover.status", role="admin")
def status(ctx):
    r = {"role": role(), "state": state(), "busy": S["busy"], "ip": setting("ip"), "hostname": setting("hostname")}
    if not role(): c = json.loads(setting("fo_code") or "{}"); return {**r, "code": bool(c and c["until"] > time.time())}
    from . import data, cloudflare
    p, w = peer(), S["wit"]; L = S["peer"]; mine = passive(); sy = {**json.loads(setting("fo_sync") or "{}"), "db": S.get("db") or {}, "error": setting("fo_error")} if mine else L.get("sync") or {}
    r.update(peer={"hostname": p["hostname"], "ip": p["ip"], "state": L.get("state"), "seen": int(L["at"]) if L.get("at") else None, "why": S.get("why", "")}, sync=sy, problems=S["problems"] if mine else L.get("problems") or [], settings={k: conf(k) for k in SHARED if k != "fo_wkey"}, witness={"set": bool(conf("fo_wkey")), "seen": int(time.time() - (now() - w["at"])) if w else None},
             armed=setting("fo_armed") == "1", borrowed=setting("fo_borrowed") or L.get("borrowed") or "", gone=setting("fo_gone") == "1", seeding=bool(setting("fo_seed")), merged=setting("fo_merged") == "1", cloudflare=bool(setting("cf_token")) and setting("cf_dns", "1") == "1", stuck=cloudflare.stuck(), since=json.loads(setting("fo_cut") or "null"),
             conflicts=[{"id": c["id"], "ts": c["ts"], "place": c["place"], **show(json.loads(c["item"]))} for c in q("SELECT * FROM conflicts ORDER BY id LIMIT 200")], kept=KEPT)
    try: r["weak"] = [l.replace("\t", ".") for l in data.my("SELECT t.table_schema,t.table_name FROM information_schema.tables t WHERE t.table_type='BASE TABLE' AND t.table_schema NOT IN (%s) AND (t.engine NOT IN ('InnoDB') OR NOT EXISTS (SELECT 1 FROM information_schema.table_constraints k WHERE k.table_schema=t.table_schema AND k.table_name=t.table_name AND k.constraint_type='PRIMARY KEY')) LIMIT 100;" % SYSDB, timeout=60).splitlines()]
    except PanelError: r["weak"] = []
    return r


def show(x):
    def text(m):
        def one(v):
            if v is None: return "?"
            if v.startswith("X'"): return bytes.fromhex(v[2:-1]).decode("utf-8", "replace")[:200]
            return v
        return {k: one(v) for k, v in m.items()} if m else None
    return {"op": x["op"], "why": x.get("why", ""), "key": text(x.get("key")), "after": text(x.get("after"))}


@api("failover.save", role="admin", audit=True)
def save(ctx, **v):
    need(role() and not passive(), "Change this on the live server")
    for k, x in v.items():
        need(k in ("fo_auto", "fo_wait", "fo_every", "fo_back", "fo_stable", "fo_semi"), "Unknown setting")
        if k in ("fo_auto", "fo_back", "fo_semi"): x = "1" if x in (1, "1", True, "true") else "0"
        else: x = v_int(x, "Minutes" if k != "fo_wait" else "Seconds", *{"fo_wait": (120, 3600), "fo_every": (2, 1440), "fo_stable": (5, 1440)}[k])
        if k == "fo_auto" and x == "1": need(S["wit"] and now() - S["wit"]["at"] < 120, "Set up the witness first. An automatic takeover needs a third machine that can tell which server is down")
        v[k] = x
    for k, x in v.items(): set_setting(k, x)
    if "fo_semi" in v:
        from . import data
        data.my("SET GLOBAL rpl_semi_sync_master_enabled=%s;" % v["fo_semi"]); f = open(CNF).read(); write_if_changed(CNF, re.sub(r"(rpl_semi_sync_\w+_enabled) = \d", r"\1 = " + v["fo_semi"], f))


@api("failover.witness", role="admin", audit=True)
def witness(ctx, renew=False):
    """The script that turns any always-on Linux machine into the witness."""
    need(role() and not passive(), "Do this on the live server"); p = peer()
    if renew or not conf("fo_wkey"): set_setting("fo_wkey", secrets.token_urlsafe(32))
    cfg = json.dumps({"key": conf("fo_wkey"), "nodes": {role(): setting("ip"), "standby" if role() == "main" else "main": p["ip"]}}); d = os.path.dirname(os.path.abspath(__file__)) + "/etc/"
    return open(d + "witness.sh").read().replace("@CONFIG@", cfg).replace("@PROGRAM@", open(d + "witness.py").read())


@api("failover.sync", role="admin", audit=True)
def sync_now(ctx):
    need(passive() and state() == "waiting", "Do this on the standby server")
    def job(log):
        with _work: sync(log, True); S["db"] = db_state(); note("fo_error", ""); note("fo_errsince", ""); log("Everything is up to date.")
    return start_job(ctx.user and ctx.user["id"], "Copy everything from the live server", job)


@api("failover.switch", role="admin", audit=True)
def switch_now(ctx, drill=False, force=False):
    need(passive(), "Do this on the server that is not live"); return start_job(ctx.user and ctx.user["id"], "Practice switch" if drill else "Make this server live", lambda log: switch(log, bool(drill), bool(force)))


@api("failover.force", role="admin", audit=True)
def force_live(ctx, confirm):
    """For when the other server is gone and nothing happens by itself."""
    need(passive(), "This server is already live"); need(confirm == "live", "Type live to confirm")
    try: r = ask({"state": me()["state"], "epoch": epoch(), "armed": False, "wait": wait(), "facts": facts(), "last": setting("fo_last"), "sync": {}, "problems": []}); need(r["state"] != "live", "The other server answers and is live. Use “Make this server live” instead, which loses nothing")
    except PanelError as e:
        if e.code != 503: raise
    if setting("fo_last") == "1" and state() == "hold": return start_job(ctx.user and ctx.user["id"], "Make this server live", lambda log: go_live())
    return start_job(ctx.user and ctx.user["id"], "Take over", lambda log: takeover("An administrator decided this."))


@api("failover.merge_skip", role="admin", audit=True)
def merge_skip(ctx):
    need(state() == "live" and S["peer"].get("state") == "returning", "Nothing is waiting to be brought in"); set_setting("fo_merged", "1")


@api("failover.conflict", role="admin", audit=True)
def conflict(ctx, id, use=False):
    need(not passive(), "Do this on the live server"); c = q1("SELECT * FROM conflicts WHERE id=?", id); need(c, "Not found", 404); x = json.loads(c["item"])
    if use:
        need(x["op"] != "?", "This one has to be done by hand"); s = Sql()
        try: need(put_row(s, x, True), "The database refused that version")
        finally: s.close()
    ex("DELETE FROM conflicts WHERE id=?", id)


if __name__ == "__main__":
    if sys.argv[1:] == ["watchdog"]: watchdog()
    elif sys.argv[1:2] == ["take"]: take(sys.argv[2])
