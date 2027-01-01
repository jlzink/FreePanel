"""Alerts: watches the server, and tells the administrator by email or phone when something needs attention.

A problem opens one row in `alerts` and closes it when it is over. Messages wait in `alert_out` until they are handed over,
so a network fault or a restart doesn't lose them."""
import json, os, re, shutil, socket, threading, time, traceback, urllib.error, urllib.request
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from .core import *
from . import ips, system, web_sites

SETTINGS = {"alert_on": "1", "alert_email": "", "alert_from": "", "alert_phone": "", "alert_ping": "", "alert_disk": "85"}
STRIKES = 3                       # checks in a row before a stopped service counts, so restarts and updates stay quiet
QUEUE_WAIT = 4 * 3600             # one message waiting this long is a problem
QUEUE_MANY = (20, 3600)           # as are this many waiting for this long
REMIND = 24 * 3600
_pass = threading.Lock()
_down = {}


def conf(k): return setting(k, SETTINGS[k])


def size(n): return "%.1f GB" % (n / 1073741824) if n >= 1073741824 else "%d MB" % (n // 1048576)


# ---------------------------------------------------------------- checks: each returns {key: (level, title, detail)}
def check_disk():
    out, seen, limit = {}, set(), int(conf("alert_disk"))
    was = {a["key"]: a["level"] for a in q("SELECT key,level FROM alerts WHERE ended IS NULL AND key LIKE 'disk:%'")}
    for p in ("/", "/home", "/var", "/boot", BACKUP_DIR):
        if not os.path.isdir(p) or os.stat(p).st_dev in seen: continue
        seen.add(os.stat(p).st_dev); d, v = shutil.disk_usage(p), os.statvfs(p)
        pc = 100 * d.used / max(1, d.used + d.free); ino = 100 * (1 - v.f_favail / v.f_files) if v.f_files else 0
        k = "disk:" + p; now = max(pc, ino); level = was.get(k, 0)
        # a few points of slack on the way down, so a disk sitting at the limit doesn't send message after message
        lv = 2 if now >= max(95, limit) or (level == 2 and now >= 92 and limit <= 92) else 1 if now >= limit or (level and now >= limit - 3) else 0
        if not lv: continue
        where = "The disk" if p == "/" else "The disk holding " + p
        if pc >= ino: out[k] = (lv, "%s is %s" % (where, "almost full" if lv == 2 else "filling up"), "%d%% used, %s free. When it is full, sites, email and databases stop working." % (pc, size(d.free)))
        else: out[k] = (lv, "%s is running out of room for more files" % where, "%d%% of the possible files are in use. Look for folders with huge numbers of small files." % ino)
    return out


def check_services():
    out = {}
    for s in system.service_states():
        n = s["name"]
        if passive() and n in ("apache2", "postfix", "dovecot", "pure-ftpd", "cron"): continue      # a standby keeps these stopped
        if s["state"] == "active" or not s["enabled"]: _down.pop(n, None); continue
        _down[n] = _down.get(n, 0) + 1
        if _down[n] >= STRIKES or q1("SELECT 1 FROM alerts WHERE key=? AND ended IS NULL", "service:" + n):
            out["service:" + n] = (2, "%s is not running" % s["label"], "The service %s is %s. Start it, or read its log, under Services." % (n, s["state"]))
    return out


def check_backups():
    if passive(): return {}
    j = q1("SELECT * FROM jobs WHERE title IN ('Nightly backup','Back up all accounts') AND status!='running' ORDER BY id DESC LIMIT 1")
    if j and j["status"] == "failed":
        why = [l for l in j["log"].splitlines() if l.startswith(("FAILED", "Error", "Unexpected", "Interrupted"))][-6:]
        return {"backup": (2, "The last backup failed", "\n".join(why)[:900] or "The details are under Tasks.")}
    last = setting("last_backup")
    if setting("backup_on") == "1" and last and last < time.strftime("%Y-%m-%d", time.localtime(time.time() - 2 * 86400)):
        return {"backup": (2, "Nightly backups have stopped", "The last one started on %s." % last)}
    return {}


def check_certs():
    out, now, paths = {}, time.time(), {}
    host = setting("hostname")
    if os.path.exists("/etc/letsencrypt/live/%s/fullchain.pem" % host): paths["cert:" + host] = (host, SSL_DIR + "/server.crt", "le")
    for d in [] if passive() else q("SELECT d.* FROM domains d JOIN users u ON u.id=d.user_id WHERE d.type!='alias' AND u.suspended=0"):
        kind = json.loads(d["settings"] or "{}").get("ssl", "self")
        if kind in ("le", "custom"): paths["cert:" + d["name"]] = (d["name"], ("/etc/letsencrypt/live/%s/fullchain.pem" if kind == "le" else SSL_DIR + "/custom/%s.crt") % d["name"], kind)
    for k, (name, path, kind) in paths.items():
        exp = web_sites.cert_info(path)["expires"] if os.path.exists(path) else None
        if not exp or exp - now > 10 * 86400: continue
        days = int((exp - now) // 86400); state = "has expired" if exp < now else "expires in %s" % ("%d days" % days if days > 1 else "less than 2 days")
        out[k] = (2 if days < 3 else 1, "The certificate for %s %s" % (name, state), "It should have renewed by itself. Check that its DNS still points to this server, then reissue it." if kind == "le" else "It was uploaded by hand, so it needs replacing by hand, under SSL in that account.")
    return out


def check_mail():
    if passive(): return {}
    p = run(["postqueue", "-j"], check=False, timeout=60)
    if p.returncode: raise PanelError("the mail queue could not be read")
    now, wait = time.time(), []
    for l in p.stdout.splitlines():
        j = json.loads(l)
        if j["sender"] in ("", "MAILER-DAEMON") or j["queue_name"] == "hold": continue     # returned spam often can't be delivered
        wait.append((now - j["arrival_time"], next((r["delay_reason"] for r in j["recipients"] if r.get("delay_reason")), "")))
    old, many = [w for w in wait if w[0] > QUEUE_WAIT], [w for w in wait if w[0] > QUEUE_MANY[1]]
    if not old and len(many) < QUEUE_MANY[0]: return {}
    worst = max(wait); n = len(many)
    return {"mail": (1, "Outgoing mail is stuck", "%d message%s waited more than an hour, the oldest for %d hours.%s\nSee Mail Queue." % (n, " has" if n == 1 else "s have", worst[0] // 3600, "\nReason: " + worst[1][:300] if worst[1] else ""))}


def check_cloudflare():
    from . import cloudflare
    f = cloudflare.failing()
    return {"cloudflare": (1, "DNS changes are not reaching Cloudflare", f["why"] + "\nFreePanel keeps trying. See the Cloudflare page.")} if f and time.time() - f["since"] > 1800 else {}


def check_malware():
    from . import scan
    return {"malware:" + t["username"]: (1, "Malware found in %s" % t["username"], "%d file(s), such as %s. Open the Malware Scan page in that account's panel to move them to quarantine." % (t["n"], t["path"])) for t in scan.alarm()}


def check_failover():
    from . import failover
    return failover.check()


CHECKS = [("failover:", 60, check_failover), ("disk:", 60, check_disk), ("service:", 0, check_services), ("ip:", 60, ips.check), ("backup", 60, check_backups), ("cert:", 3600, check_certs), ("mail", 300, check_mail), ("cloudflare", 60, check_cloudflare), ("malware:", 120, check_malware)]
_ran = {}


# ---------------------------------------------------------------- one round of checks
def check(force=False):
    with _pass:
        found, checked = {}, []
        for prefix, every, fn in CHECKS:
            if not force and time.time() - _ran.get(prefix, 0) < every: continue
            try: found.update(fn()); checked.append(prefix); _ran[prefix] = time.time()     # a check that fails leaves its alerts as they are
            except Exception as e: print("alerts: %s check: %s" % (prefix.rstrip(":"), e), flush=True)
        now, news = int(time.time()), []
        ex("BEGIN IMMEDIATE")
        try:
            still = {a["key"]: a for a in q("SELECT * FROM alerts WHERE ended IS NULL")}
            for k, (level, title, detail) in found.items():
                a = still.get(k)
                if not a: ex("INSERT INTO alerts(key,level,title,detail,started,told) VALUES(?,?,?,?,?,?)", k, level, title, detail, now, now); news.append((level, title, detail)); continue
                tell = level > a["level"] or now - a["told"] >= REMIND
                if tell: news.append((level, title if level > a["level"] else "Still a problem: " + title, detail))
                ex("UPDATE alerts SET level=?,title=?,detail=?,told=? WHERE id=?", level, title, detail, now if tell else a["told"], a["id"])
            for k, a in still.items():
                if k not in found and any(k.startswith(p) for p in checked):
                    ex("UPDATE alerts SET ended=? WHERE id=?", now, a["id"]); news.append((0, "Solved: " + a["title"], "This is no longer a problem."))
            if news and conf("alert_on") == "1": queue_message(news)
            ex("DELETE FROM alerts WHERE ended<?", now - 90 * 86400); ex("COMMIT")
        except BaseException: ex("ROLLBACK"); raise
        deliver()


# ---------------------------------------------------------------- telling someone
def mail_to(): return conf("alert_email") or setting("admin_email")
def mail_from(): return conf("alert_from") or "freepanel@" + setting("hostname")


def queue_message(news):
    news.sort(key=lambda n: -n[0]); host = setting("hostname"); more = len(news) - 1
    title = news[0][1] + (" (and %d more)" % more if more else ""); body = "\n\n".join(t + "\n" + d for _, t, d in news) if more else news[0][2]     # a single title is already the subject
    for ch, on in (("email", mail_to()), ("phone", conf("alert_phone"))):
        if on: ex("INSERT INTO alert_out(channel,level,title,body,ts) VALUES(?,?,?,?,?)", ch, news[0][0], title, "%s\n\nServer: %s" % (body, host), int(time.time()))


def send_email(level, title, body):
    if passive():      # mail is stopped on a standby, so the live server sends it
        from . import failover
        failover.ask({"op": "tell", "level": level, "title": title, "body": body}); return
    m = EmailMessage(); host = setting("hostname"); m["From"] = '"FreePanel" <%s>' % mail_from(); m["To"] = mail_to(); m["Subject"] = "[%s] %s" % (host, title)
    m["Date"] = formatdate(localtime=True); m["Message-ID"] = make_msgid(domain=mail_from().split("@")[1]); m["Auto-Submitted"] = "auto-generated"
    m.set_content("%s\n\nServer Manager: https://%s:2087/#alerts\n" % (body, host))
    run(["/usr/sbin/sendmail", "-i", "-f", mail_from(), "--", mail_to()], input=m.as_bytes(), binary=True, timeout=60)


def send_phone(level, title, body):
    """Publish to an ntfy topic: the message as the body, everything else in headers (which must be plain ASCII)."""
    head = {"Title": title.encode("ascii", "replace").decode(), "Priority": {2: "5", 1: "4"}.get(level, "3"), "Tags": "white_check_mark" if not level else "warning", "User-Agent": "FreePanel"}
    try:
        with urllib.request.urlopen(urllib.request.Request(conf("alert_phone"), data=body.encode(), headers=head, method="POST"), timeout=10): pass
    except urllib.error.HTTPError as e: raise PanelError("The phone alert service answered with error %d" % e.code)
    except (OSError, ValueError) as e: raise PanelError("The phone alert service could not be reached: %s" % str(getattr(e, "reason", e))[:200])


SEND = {"email": send_email, "phone": send_phone}


def deliver():
    ex("DELETE FROM alert_out WHERE ts<?", int(time.time()) - 86400); stuck = set()
    for m in q("SELECT * FROM alert_out ORDER BY id"):
        if m["channel"] in stuck: continue
        try:
            if mail_to() if m["channel"] == "email" else conf("alert_phone"): SEND[m["channel"]](m["level"], m["title"], m["body"])
            ex("DELETE FROM alert_out WHERE id=?", m["id"])
        except PanelError as e: stuck.add(m["channel"]); print("alerts: %s: %s" % (m["channel"], e), flush=True)     # tried again next round


def ping():
    """Tell an outside monitor that the server is alive. It raises the alarm when these stop."""
    if not conf("alert_ping"): return
    try:
        with urllib.request.urlopen(urllib.request.Request(conf("alert_ping"), headers={"User-Agent": "FreePanel"}), timeout=10): pass
    except (OSError, ValueError) as e: print("alerts: outside monitor:", e, flush=True)


def loop():
    time.sleep(20); last = 0
    while True:
        try: check()
        except Exception: traceback.print_exc()
        try:
            if time.time() - last >= 290: last = time.time(); ping()
        except Exception: traceback.print_exc()
        close_db(); time.sleep(60)


# ---------------------------------------------------------------- API
@api("admin.alerts", role="admin")
def alerts_get(ctx):
    return {"now": q("SELECT * FROM alerts WHERE ended IS NULL ORDER BY level DESC, started"), "past": q("SELECT * FROM alerts WHERE ended IS NOT NULL ORDER BY ended DESC LIMIT 50"),
            "settings": {k: conf(k) for k in SETTINGS}, "admin_email": setting("admin_email"), "relay": setting("relay_host"), "default_from": "freepanel@" + setting("hostname"), "waiting": q1("SELECT count(*) n FROM alert_out")["n"]}


@api("admin.alerts_save", role="admin", write=True)
def alerts_save(ctx, **v):
    for k, x in v.items():
        need(k in SETTINGS, "Unknown setting"); x = str(x).strip()
        if k == "alert_on": x = "1" if x in ("1", "True", "true") else "0"
        elif k in ("alert_email", "alert_from"): x = v_email(x) if x else ""
        elif k == "alert_disk": x = v_int(x, "Disk warning level", 50, 99)
        else: x = v_url(x, "Phone alert address" if k == "alert_phone" else "Outside monitor address") if x else ""
        set_setting(k, x)
    ctx.touch("mail")


@api("admin.alerts_check", role="admin", audit=True)
def alerts_check(ctx): check(True)


@api("admin.alerts_test", role="admin", audit=True)
def alerts_test(ctx):
    need(mail_to() or conf("alert_phone"), "Enter an email address or a phone alert address first")
    msg = (1, "Test alert", "Alerts from this server reach you here.\n\nServer: " + setting("hostname")); sent = []
    if mail_to(): send_email(*msg); sent.append("an email to " + mail_to())
    if conf("alert_phone"): send_phone(*msg); sent.append("a phone alert")
    return {"sent": " and ".join(sent)}
