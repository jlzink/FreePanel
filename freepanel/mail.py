"""Email: Postfix maps, Dovecot accounts, DKIM, Sieve rules, forwarders, lists, delivery log and send limits."""
import grp, json, os, pwd, re, socketserver, threading, time
from .core import *

PF = "/etc/postfix/freepanel"
SIEVE = "/var/lib/freepanel-sieve"
DKIM = "/var/lib/rspamd/dkim"
SELECTOR = "freepanel"
LOCKED = "$6$freepanellocked$" + "." * 86   # well-formed, but matches no password


# ---------------------------------------------------------------- DKIM
def ensure_dkim(name):
    p = "%s/%s.%s.key" % (DKIM, name, SELECTOR)
    if not os.path.exists(p):
        pem = run(["openssl", "genrsa", "2048"]).stdout
        u = pwd.getpwnam("_rspamd")
        write_if_changed(p, pem, 0o600, u.pw_uid, u.pw_gid)
    return p


def dkim_txt(name):
    pub = run(["openssl", "rsa", "-in", ensure_dkim(name), "-pubout"]).stdout
    return "v=DKIM1; k=rsa; p=" + "".join(l for l in pub.splitlines() if not l.startswith("-"))


# ---------------------------------------------------------------- config generation
def sq(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def sieve_for(m, addr):
    """Compile a mailbox's filters, spam handling and auto-reply into one Sieve script."""
    L = ['require ["fileinto","mailbox","vacation","copy","body","reject","date","relational"];']
    if m["spam_folder"]:
        L.append('if header :contains "X-Spam" "Yes" { fileinto :create "Junk"; stop; }')
    for f in q("SELECT * FROM filters WHERE mailbox_id=? ORDER BY id", m["id"]):
        op = {"contains": ":contains", "is": ":is", "matches": ":matches"}[f["op"]]
        v = sq(f["value"])
        test = {"from": "address %s \"from\" %s", "to": "address %s [\"to\",\"cc\"] %s", "subject": "header %s \"subject\" %s", "body": "body :text %s %s"}[f["field"]] % (op, v)
        act = {"folder": 'fileinto :create %s; stop;' % sq(f["arg"] or "INBOX"), "discard": "discard; stop;", "forward": "redirect %s; stop;" % sq(f["arg"] or ""),
               "copy": "redirect :copy %s;" % sq(f["arg"] or "")}[f["action"]]
        L.append("if %s { %s }" % (test, act))
    a = json.loads(m["autoreply"] or "null")
    if a and a.get("on"):
        cond = []
        if a.get("start"): cond.append('currentdate :value "ge" "date" %s' % sq(a["start"]))
        if a.get("end"): cond.append('currentdate :value "le" "date" %s' % sq(a["end"]))
        v = "vacation :days 1 :addresses [%s] :subject %s %s;" % (sq(addr), sq(a["subject"]), sq(a["body"]))
        L.append("if allof(%s) { %s }" % (", ".join(cond), v) if cond else v)
    return "\n".join(L) + "\n"


def sync_relay():
    """Hand outgoing mail to a relay service when one is set, otherwise deliver it directly. Returns True on a change."""
    host, port, user = setting("relay_host"), setting("relay_port") or "587", setting("relay_user")
    login, hop = PF + "/relay", "[%s]:%s" % (host, port) if host else ""
    ch = False
    if host and user: ch = write_if_changed(login, "%s %s:%s\n" % (hop, user, setting("relay_password")), 0o600)
    elif os.path.exists(login): os.unlink(login); ch = True
    # "secure" refuses to sign in or send unless the relay proves its name with a trusted certificate
    want = {"relayhost": hop, "smtp_tls_security_level": "secure" if host else "may", "smtp_tls_CAfile": "/etc/ssl/certs/ca-certificates.crt",   # read before Postfix enters its chroot
            "smtp_tls_wrappermode": "yes" if host and port == "465" else "no",
            "smtp_sasl_auth_enable": "yes" if host and user else "no", "smtp_sasl_password_maps": "texthash:" + login if host and user else "", "smtp_sasl_tls_security_options": "noanonymous"}
    for k, v in want.items():
        if run(["postconf", "-h", k]).stdout.strip() != v: run(["postconf", "-e", "%s = %s" % (k, v)]); ch = True
    return ch


def sync_generic():
    """Send root's mail from the alerts address, since relays and large providers refuse senders they can't verify. Returns True on a change."""
    f, frm = PF + "/generic", setting("alert_from"); val = "texthash:" + f if frm else ""
    ch = write_if_changed(f, "root@%s %s\n" % (setting("hostname"), frm)) if frm else False
    if run(["postconf", "-h", "smtp_generic_maps"]).stdout.strip() != val: run(["postconf", "-e", "smtp_generic_maps = " + val]); ch = True
    return ch


def sync_sni():
    """Let mail programs use mail.domain or the domain itself with that domain's own certificate. Returns True when Postfix must reload."""
    from . import web_sites
    rows, dov = [], []
    for d in q("SELECT * FROM domains WHERE type IN('main','addon') ORDER BY name"):
        d["settings"] = json.loads(d["settings"] or "{}")
        if d["settings"].get("ssl") != "le": continue      # uploaded certificates could upset the mail server for everyone
        crt, key = web_sites.cert_paths(d)
        if not crt.startswith("/etc/letsencrypt/"): continue
        stamp = "# %s %d" % (os.path.realpath(crt), os.stat(crt).st_mtime)     # notices renewals
        names = [n for n in web_sites.covered(d, web_sites.wanted(d)) if not n.startswith(("www.", "webmail."))]
        for n in names:
            rows += [stamp, "%s %s, %s" % (n, key, crt)]
            dov += [stamp, "local_name %s {" % n] + (["  ssl_server {", "    cert_file = " + crt, "    key_file = " + key, "  }"] if dovecot24() else ["  ssl_cert = <" + crt, "  ssl_key = <" + key]) + ["}"]
    if write_if_changed("/etc/dovecot/freepanel-sni.conf", "\n".join(["# Generated by FreePanel"] + dov) + "\n"):
        run(["doveconf", "-n"]); run(["systemctl", "reload", "dovecot"], check=False)
    f = PF + "/sni"      # Postfix keeps copies of the keys in this map, so only root may read it
    if not write_if_changed(f, "\n".join(["# Generated by FreePanel"] + rows) + "\n", 0o600) and os.path.exists(f + ".db"): return False
    run(["postmap", "-F", "hash:" + f]); os.chmod(f + ".db", 0o600); run(["postconf", "-e", "tls_server_sni_maps = hash:" + f])
    return True


@sync("mail")
def sync_mail():
    doms, boxes, aliases, sieves, users = [], [], {}, {}, []
    pfgid, dvgid = grp.getgrnam("postfix").gr_gid, grp.getgrnam("dovecot").gr_gid
    qkey = "userdb_quota_storage_size=%dM" if dovecot24() else "userdb_quota_rule=*:storage=%dM"
    for d in q("SELECT d.*, u.username, u.uid, u.suspended us FROM domains d JOIN users u ON u.id=d.user_id WHERE d.type!='sub' ORDER BY d.name"):
        s = json.loads(d["settings"] or "{}")
        if s.get("mail_remote"):
            continue
        n = d["name"]
        doms.append(n + " ok")
        mb = q("SELECT * FROM mailboxes WHERE domain_id=? ORDER BY local", d["id"])
        for m in mb:
            addr = m["local"] + "@" + n
            boxes.append(addr + " ok")
            aliases.setdefault(addr, [addr])   # keeps a catch-all from swallowing real mailboxes
            home_ = "/home/%s/mail/%s/%s" % (d["username"], n, m["local"])
            pw = LOCKED if (m["suspended"] or d["us"]) else m["pw"]
            extra = qkey % m["quota_mb"] if m["quota_mb"] else ""
            users.append("%s:{CRYPT}%s:%d:%d::%s::%s" % (addr, pw, d["uid"], d["uid"], home_, extra))
            sieves[addr + ".sieve"] = sieve_for(m, addr)
        for f in q("SELECT * FROM forwarders WHERE domain_id=? ORDER BY id", d["id"]):
            aliases.setdefault(f["local"] + "@" + n, []).append(f["dest"])
        for l in q("SELECT * FROM lists WHERE domain_id=?", d["id"]):
            aliases.setdefault(l["local"] + "@" + n, []).extend(json.loads(l["members"]))
        for r in ("postmaster", "abuse"):
            if r + "@" + n not in aliases and setting("admin_email") and not s.get("catchall"):
                aliases[r + "@" + n] = [setting("admin_email")]
        if s.get("catchall"):
            aliases["@" + n] = [s["catchall"]]
    if setting("admin_email"):     # the server's own addresses, such as root's mail from scheduled jobs
        for r in ("root", "postmaster", "abuse"): aliases[r] = [setting("admin_email")]
    a = [k + " " + ", ".join(dict.fromkeys(v)) for k, v in sorted(aliases.items())]
    ch = False
    for f, L in (("domains", doms), ("mailboxes", boxes), ("aliases", a)):
        ch |= write_if_changed(PF + "/" + f, "\n".join(L) + "\n", 0o640, 0, pfgid)
    write_if_changed("/etc/dovecot/freepanel.passwd", "\n".join(users) + "\n", 0o640, 0, dvgid)
    prune(SIEVE, set(sieves) | {k[:-6] + ".svbin" for k in sieves})
    for n, c in sieves.items():
        if write_if_changed(SIEVE + "/" + n, c):
            run(["sievec", SIEVE + "/" + n])
            os.chmod(SIEVE + "/" + n[:-6] + ".svbin", 0o644)
    # Large providers reject IPv6 mail without reverse DNS and SPF, so send over IPv4 until an IPv6 address is set up
    proto = "all" if setting("ip6") else "ipv4"
    for s in ("smtp/unix/inet_protocols", "relay/unix/inet_protocols"):
        if run(["postconf", "-P", s], check=False).stdout.strip() != s + " = " + proto: run(["postconf", "-P", s + "=" + proto]); ch = True
    ch |= sync_relay()
    ch |= sync_generic()
    ch |= sync_sni()
    if ch:
        run(["postfix", "reload"], check=False)


_dv = None
def dovecot24():
    global _dv
    if _dv is None:
        _dv = not run(["dovecot", "--version"]).stdout.startswith("2.3")
    return _dv


# ---------------------------------------------------------------- API
def mail_domain(id, ctx):
    d = own_domain(id, ctx)
    need(d["type"] != "sub", "Email is set up on the parent domain")
    return d


def own_box(id, ctx):
    m = q1("SELECT m.*, d.name domain FROM mailboxes m JOIN domains d ON d.id=m.domain_id WHERE m.id=? AND d.user_id=?", id, ctx.user["id"])
    need(m, "Not found", 404)
    return m


def addr_free(d, local):
    need(not q1("SELECT 1 FROM mailboxes WHERE domain_id=? AND local=?", d["id"], local), "That address already exists")
    need(not q1("SELECT 1 FROM lists WHERE domain_id=? AND local=?", d["id"], local), "That address is already a mailing list")


@api("mail.list")
def mail_list(ctx):
    from . import web_sites
    boxes = q("SELECT m.id,m.local,m.quota_mb,m.suspended,m.spam_folder,m.autoreply,m.domain_id,d.name domain FROM mailboxes m JOIN domains d ON d.id=m.domain_id WHERE d.user_id=? ORDER BY d.name,m.local", ctx.user["id"])
    base = home(ctx.user) + "/mail"
    p = run(["du", "-s", "-B1", "--"] + ["%s/%s/%s" % (base, b["domain"], b["local"]) for b in boxes], user=ctx.user, check=False) if boxes else None
    used = {l.split("\t")[1]: int(l.split("\t")[0]) for l in p.stdout.splitlines()} if p else {}
    for b in boxes:
        b["used"] = used.get("%s/%s/%s" % (base, b["domain"], b["local"]), 0)
        b["autoreply"] = json.loads(b["autoreply"] or "null")
    doms = q("SELECT id,name,type,settings FROM domains WHERE user_id=? AND type!='sub' ORDER BY type!='main',name", ctx.user["id"])
    for d in doms:
        s = json.loads(d.pop("settings") or "{}")
        d["catchall"], d["remote"] = s.get("catchall", ""), bool(s.get("mail_remote"))
        d["host"] = (s.get("ssl") == "le" and web_sites.covered({**d, "settings": s}, ["mail." + d["name"]]) or [setting("hostname")])[0]
    return {"mailboxes": boxes, "domains": doms, "host": setting("hostname"),
            "forwarders": q("SELECT f.*, d.name domain FROM forwarders f JOIN domains d ON d.id=f.domain_id WHERE d.user_id=? ORDER BY d.name,f.local", ctx.user["id"]),
            "lists": [dict(l, members=json.loads(l["members"])) for l in q("SELECT l.*, d.name domain FROM lists l JOIN domains d ON d.id=l.domain_id WHERE d.user_id=? ORDER BY l.local", ctx.user["id"])]}


@api("mail.create", write=True)
def mail_create(ctx, domain_id, local, password, quota_mb=1024):
    d = mail_domain(domain_id, ctx)
    local = v_local(local); addr_free(d, local); check_disk(ctx.user)
    check_limit(ctx.user, "mailboxes", q1("SELECT count(*) n FROM mailboxes m JOIN domains d ON d.id=m.domain_id WHERE d.user_id=?", ctx.user["id"])["n"])
    ex("INSERT INTO mailboxes(domain_id,local,pw,quota_mb) VALUES(?,?,?,?)", d["id"], local, crypt_pw(v_password(password)), v_int(quota_mb, "Quota", 0, 10**7))
    ctx.touch("mail")


@api("mail.update", write=True)
def mail_update(ctx, id, password=None, quota_mb=None, suspended=None, spam_folder=None):
    m = own_box(id, ctx)
    if password: ex("UPDATE mailboxes SET pw=? WHERE id=?", crypt_pw(v_password(password)), m["id"])
    if quota_mb is not None: ex("UPDATE mailboxes SET quota_mb=? WHERE id=?", v_int(quota_mb, "Quota", 0, 10**7), m["id"])
    if suspended is not None: ex("UPDATE mailboxes SET suspended=? WHERE id=?", int(bool(suspended)), m["id"])
    if password or suspended: ctx.after(lambda: run(["doveadm", "kick", m["local"] + "@" + m["domain"]], check=False))
    if spam_folder is not None: ex("UPDATE mailboxes SET spam_folder=? WHERE id=?", int(bool(spam_folder)), m["id"])
    ctx.touch("mail")


@api("mail.delete", write=True)
def mail_delete(ctx, id, delete_mail=False):
    m = own_box(id, ctx)
    ex("DELETE FROM mailboxes WHERE id=?", m["id"]); ctx.touch("mail")
    if delete_mail:
        u = ctx.user
        ctx.after(lambda: run(["rm", "-rf", "--", "%s/mail/%s/%s" % (home(u), m["domain"], m["local"])], user=u))


@api("mail.autoreply", write=True)
def mail_autoreply(ctx, id, on, subject="", body="", start="", end=""):
    m = own_box(id, ctx)
    for x in (start, end):
        need(not x or re.fullmatch(r"\d{4}-\d\d-\d\d", x), "Dates look like 2026-01-31")
    if on:
        subject = v_str(subject, "Subject", 200)
        need(isinstance(body, str) and 0 < len(body.strip()) <= 5000 and "\x00" not in body, "Write a message of up to 5000 characters")
    ex("UPDATE mailboxes SET autoreply=? WHERE id=?", json.dumps(dict(on=bool(on), subject=subject, body=body, start=start, end=end)), m["id"])
    ctx.touch("mail")


@api("mail.filters")
def mail_filters(ctx, id):
    return q("SELECT * FROM filters WHERE mailbox_id=? ORDER BY id", own_box(id, ctx)["id"])


@api("mail.filter_add", write=True)
def mail_filter_add(ctx, id, field, op, value, action, arg="", name=""):
    m = own_box(id, ctx)
    v_choice(field, ("from", "to", "subject", "body"), "Field"); v_choice(op, ("contains", "is", "matches"), "Match")
    v_choice(action, ("folder", "discard", "forward", "copy"), "Action")
    if action == "folder":
        arg = v_str(arg, "Folder", 60); need(re.fullmatch(r"[A-Za-z0-9 ._-]+", arg), "Folder names use letters, digits, spaces, dots and hyphens")
    elif action != "discard":
        arg = v_email(arg)
    ex("INSERT INTO filters(mailbox_id,name,field,op,value,action,arg) VALUES(?,?,?,?,?,?,?)", m["id"], name[:60], field, op, v_str(value, "Text", 200), action, arg)
    ctx.touch("mail")


@api("mail.filter_delete", write=True)
def mail_filter_delete(ctx, id, filter_id):
    ex("DELETE FROM filters WHERE id=? AND mailbox_id=?", filter_id, own_box(id, ctx)["id"]); ctx.touch("mail")


@api("mail.forward_add", write=True)
def mail_forward_add(ctx, domain_id, local, dest):
    d = mail_domain(domain_id, ctx); local = v_local(local)
    need(not q1("SELECT 1 FROM lists WHERE domain_id=? AND local=?", d["id"], local), "That address is already a mailing list")
    ex("INSERT OR IGNORE INTO forwarders(domain_id,local,dest) VALUES(?,?,?)", d["id"], local, v_email(dest, "Destination"))
    ctx.touch("mail")


@api("mail.forward_delete", write=True)
def mail_forward_delete(ctx, id):
    f = q1("SELECT * FROM forwarders WHERE id=?", id); need(f, "Not found", 404); own_domain(f["domain_id"], ctx)
    ex("DELETE FROM forwarders WHERE id=?", id); ctx.touch("mail")


@api("mail.list_save", write=True)
def mail_list_save(ctx, domain_id, local, members):
    d = mail_domain(domain_id, ctx); local = v_local(local)
    ms = [v_email(x, "“%s”" % x[:60]) for x in re.split(r"[\s,;]+", members if isinstance(members, str) else " ".join(members)) if x]
    need(0 < len(ms) <= 500, "A list needs between 1 and 500 members")
    if not q1("SELECT 1 FROM lists WHERE domain_id=? AND local=?", d["id"], local):
        addr_free(d, local)
    ex("INSERT INTO lists(domain_id,local,members) VALUES(?,?,?) ON CONFLICT(domain_id,local) DO UPDATE SET members=excluded.members", d["id"], local, json.dumps(ms))
    ctx.touch("mail")


@api("mail.list_delete", write=True)
def mail_list_delete(ctx, id):
    l = q1("SELECT * FROM lists WHERE id=?", id); need(l, "Not found", 404); own_domain(l["domain_id"], ctx)
    ex("DELETE FROM lists WHERE id=?", id); ctx.touch("mail")


@api("mail.domain", write=True)
def mail_domain_set(ctx, domain_id, catchall=None, remote=None):
    d = mail_domain(domain_id, ctx)
    if catchall is not None: d["settings"]["catchall"] = v_email(catchall) if catchall else ""
    if remote is not None: d["settings"]["mail_remote"] = bool(remote)
    save_domain_settings(d); ctx.touch("mail")


@api("mail.deliverability")
def mail_deliverability(ctx, domain_id):
    """Compare what the world sees in DNS with what this domain needs."""
    d = mail_domain(domain_id, ctx); n, ip = d["name"], setting("ip")
    def dig(*a):
        p = run(["dig", "+short", "+time=2", "+tries=1", "@" + (setting("resolver") or "1.1.1.1")] + list(a), check=False, timeout=8)
        return [re.sub(r'"\s+"', "", l).strip('"') for l in p.stdout.splitlines() if l and not l.startswith(";")]
    out = []
    want = dkim_txt(n)
    for title, name, type, expect, ok in (
            ("Mail server (MX)", n, "MX", "10 mail.%s." % n, lambda r: any(x.lower().rstrip(".").endswith(("mail." + n, setting("hostname"))) for x in r)),
            ("SPF", n, "TXT", "v=spf1 a mx ip4:%s ~all" % ip, lambda r: any(x.startswith("v=spf1") and (ip in x or " mx" in x or " a " in x) for x in r)),
            ("DKIM", SELECTOR + "._domainkey." + n, "TXT", want, lambda r: want.replace(" ", "") in [x.replace(" ", "") for x in r]),
            ("DMARC", "_dmarc." + n, "TXT", "v=DMARC1; p=none", lambda r: any(x.startswith("v=DMARC1") for x in r)),
            ("Reverse DNS", ip, "PTR", setting("hostname") + ".", lambda r: any(x.rstrip(".") == setting("hostname") for x in r))):
        r = dig("-x", name) if type == "PTR" else dig(name, type)
        out.append({"title": title, "name": name, "type": type, "expected": expect, "found": r, "ok": bool(ok(r))})
    return out


def maillog(needle, limit=300):
    """Recent delivery log lines whose queue ID involves one of the given addresses/domains."""
    p = run(["journalctl", "-t", "postfix/smtp", "-t", "postfix/lmtp", "-t", "postfix/qmgr", "-t", "postfix/bounce", "-t", "postfix/submission/smtpd", "-t", "postfix/smtpd", "-t", "postfix/pickup", "-t", "postfix/cleanup",
             "--since", "-7 days", "-o", "short-iso", "--no-pager", "-n", "20000"], check=False, timeout=30)
    msgs = {}
    for l in p.stdout.splitlines():
        m = re.match(r"(\S+) \S+ postfix/([\w/]+)\[\d+\]: ([A-F0-9]{8,}|[0-9b-df-hj-np-tv-zB-DF-HJ-NP-TV-Z]{10,}): (.*)", l)
        if not m: continue
        t, _, qid, rest = m.groups()
        e = msgs.setdefault(qid, {"id": qid, "time": t, "from": "", "to": []})
        f = re.search(r"\bfrom=<([^>]*)>", rest)
        if f: e["from"] = f.group(1)
        s = re.search(r"to=<([^>]*)>,.*?relay=([^,]+),.*?status=(\w+) \((.*)\)", rest)
        if s: e["to"].append({"to": s.group(1), "relay": s.group(2), "status": s.group(3), "detail": s.group(4)[:300]})
    r = [e for e in msgs.values() if e["to"] and (needle is None or needle(e))]
    return sorted(r, key=lambda e: e["time"], reverse=True)[:limit]


@api("mail.track")
def mail_track(ctx):
    mine = {d["name"] for d in q("SELECT name FROM domains WHERE user_id=?", ctx.user["id"])}
    dom = lambda a: a.rpartition("@")[2].lower()
    def f(e):
        if dom(e["from"]) in mine: return True
        e["to"] = [t for t in e["to"] if dom(t["to"]) in mine]
        return bool(e["to"])
    return maillog(f)


# ---------------------------------------------------------------- send limits (Postfix policy service)
_sent, _slock = {}, threading.Lock()


def policy_decide(a):
    user = a.get("sasl_username", "")
    if not user: return "DUNNO"
    m = q1("SELECT u.* FROM mailboxes m JOIN domains d ON d.id=m.domain_id JOIN users u ON u.id=d.user_id WHERE m.local||'@'||d.name=?", user.lower())
    if not m: return "DUNNO"
    lim = limits_of(m)["mail_hour"]
    n, now = max(1, int(a.get("recipient_count") or 1)), time.time()
    with _slock:
        h = [x for x in _sent.get(user, []) if x[0] > now - 3600]
        if lim >= 0 and sum(x[1] for x in h) + n > lim:
            return "REJECT Hourly sending limit of %d messages reached. Try again later." % lim
        _sent[user] = h + [(now, n)]
    return "DUNNO"


class Policy(socketserver.StreamRequestHandler):
    def handle(self):
        a = {}
        try:
            for raw in self.rfile:
                l = raw.decode("utf-8", "replace").strip()
                if l:
                    k, _, v = l.partition("="); a[k] = v
                    continue
                try: r = policy_decide(a)
                except Exception: r = "DUNNO"
                self.wfile.write(("action=%s\n\n" % r).encode()); a = {}
        except OSError:
            pass
        finally:
            close_db()


def start_policy():
    path = "/var/spool/postfix/private/freepanel-policy"
    if not os.path.isdir(os.path.dirname(path)): return
    if os.path.exists(path): os.unlink(path)
    class S(socketserver.ThreadingUnixStreamServer): daemon_threads = True
    s = S(path, Policy)
    os.chown(path, pwd.getpwnam("postfix").pw_uid, 0); os.chmod(path, 0o600)
    threading.Thread(target=s.serve_forever, daemon=True).start()
