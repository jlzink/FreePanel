"""Sign-in, sessions, two-factor, API tokens, hosting accounts, packages and resellers."""
import base64, hashlib, hmac, inspect, json, os, pwd, grp, re, secrets, shutil, struct, time
from .core import *

IDLE, MAXAGE = 7200, 86400
SHELLS = {0: "/usr/sbin/nologin", 1: "/bin/bash"}
NO_SSH = "freepanel-nossh"     # sshd refuses this group (sshd_config.d/freepanel.conf): nologin alone still allows tunnels
TICKETS = {}


# ---------------------------------------------------------------- sign-in
def totp(secret, step):
    k = base64.b32decode(secret)
    h = hmac.new(k, struct.pack(">Q", step), hashlib.sha1).digest()
    o = h[-1] & 15
    return "%06d" % ((struct.unpack(">I", h[o:o + 4])[0] & 0x7FFFFFFF) % 1000000)


def check_totp(u, code):
    code, now = re.sub(r"\s", "", str(code or "")), int(time.time() // 30)
    for s in (now, now - 1, now + 1):
        if s > u["totp_last"] and hmac.compare_digest(totp(u["totp"], s), code):   # each code works once
            ex("UPDATE users SET totp_last=? WHERE id=?", s, u["id"])
            return True
    return False


def new_session(user, actor, portal, ip, ua):
    t = secrets.token_urlsafe(32); now = int(time.time())
    ex("INSERT INTO sessions(token,user_id,actor_id,parent,ip,ua,created,seen) VALUES(?,?,?,?,?,?,?,?)", sha(t), user["id"], actor["id"], portal, ip, ua[:200], now, now)
    return t


_dummy = hash_pw("not a real password")


@api("login", public=True)
def login(ctx, username, password, code=None):
    username, now = str(username).strip().lower()[:64], int(time.time())
    n_ip = q1("SELECT count(*) n FROM login_failures WHERE ip=? AND ts>?", ctx.ip, now - 900)["n"]
    n_u = q1("SELECT count(*) n FROM login_failures WHERE username=? AND ts>?", username, now - 900)["n"]
    need(n_ip < 8 and n_u < 40, "Too many failed attempts. Try again in 15 minutes", 429)

    def fail(msg):
        ex("INSERT INTO login_failures VALUES(?,?,?)", ctx.ip, username, now)
        print("login failed for %r from %s" % (username, ctx.ip), flush=True)   # read by fail2ban
        raise PanelError(msg, 401)
    u = q1("SELECT * FROM users WHERE username=?", username)
    if not check_pw(str(password), u["pw"] if u else _dummy) or not u:
        fail("That username or password is not correct")
    if u["totp_on"]:
        if not code: return {"need_code": True}
        if not check_totp(u, code): fail("That code is not correct")
    need(not u["suspended"], "This account is suspended. Contact your provider", 403)
    if ctx.portal == "admin": need(u["role"] != "user", "This is the server manager. Sign in to your hosting account on port 2083", 403)
    else: need(u["uid"], "Administrators sign in to the server manager on port 2087", 403)
    ex("DELETE FROM login_failures WHERE ip=?", ctx.ip)
    ex("INSERT INTO logins VALUES(?,?,?)", u["id"], ctx.ip, now)
    ctx.set_cookie = new_session(u, u, ctx.portal, ctx.ip, ctx.ua)
    return {"ok": True}


def authenticate(req, ctx):
    """Fill ctx.user / ctx.actor from a session cookie or bearer token. Returns False if neither is valid."""
    now = int(time.time())
    if req.get("bearer"):
        t = q1("SELECT * FROM api_tokens WHERE token=?", sha(req["bearer"]))
        if not t: return False
        u = q1("SELECT * FROM users WHERE id=?", t["user_id"])
        if u["suspended"]: return False
        if (t["last_used"] or 0) < now - 60: ex("UPDATE api_tokens SET last_used=? WHERE id=?", now, t["id"])
        ctx.user = ctx.actor = u; ctx.via = "token"; ctx.portal = "admin" if u["role"] != "user" else "user"
        return True
    s = q1("SELECT * FROM sessions WHERE token=?", sha(req.get("session") or "")) if req.get("session") else None
    if not s or s["seen"] < now - IDLE or s["created"] < now - MAXAGE or s["parent"] != ctx.portal: return False
    u, a = (q1("SELECT * FROM users WHERE id=?", s[k]) for k in ("user_id", "actor_id"))
    if u["suspended"] and a["id"] == u["id"]: return False
    if s["seen"] < now - 60: ex("UPDATE sessions SET seen=? WHERE token=?", now, s["token"])
    ctx.user, ctx.actor, ctx.session = u, a, s
    return True


@api("logout", audit=False)
def logout(ctx):
    if ctx.session: ex("DELETE FROM sessions WHERE token=?", ctx.session["token"])
    ctx.set_cookie = ""


@api("ticket", public=True)
def ticket(ctx, ticket):
    t = TICKETS.pop(sha(str(ticket)), None)
    need(t and t[2] > time.time() and ctx.portal == "user", "That sign-in link has expired", 401)
    u, a = (q1("SELECT * FROM users WHERE id=?", i) for i in t[:2]); need(u and a, "Not found", 404)
    ctx.set_cookie = new_session(u, a, "user", ctx.ip, ctx.ua)


# ---------------------------------------------------------------- the signed-in person ("me.*" also works for admins)
@api("me.info")
def me_info(ctx):
    u = ctx.user
    r = {k: u[k] for k in ("username", "role", "email", "shell", "created")}
    r.update(twofa=bool(u["totp_on"]), actor=ctx.actor["username"], brand=setting("brand", "FreePanel"), hostname=setting("hostname"), ip=user_ip(u), version=VERSION, standby=passive(), features=u["uid"] is not None)
    r["news"] = setting("news")
    if u["uid"]:
        L, c = limits_of(u), lambda s: q1(s, u["id"])["n"] or 0
        r["package"] = (q1("SELECT name FROM packages WHERE id=?", u["package_id"]) or {}).get("name", "Default")
        r["domain"] = (q1("SELECT name FROM domains WHERE user_id=? AND type='main'", u["id"]) or {}).get("name", "")
        r["usage"] = [["Disk space", u["disk_used"], L["disk_mb"] * 1048576 if L["disk_mb"] >= 0 else -1, "bytes"],
                      ["Bandwidth this month", month_bytes(u["id"]), L["bw_mb"] * 1048576 if L["bw_mb"] >= 0 else -1, "bytes"],
                      ["Email accounts", c("SELECT count(*) n FROM mailboxes m JOIN domains d ON d.id=m.domain_id WHERE d.user_id=?"), L["mailboxes"], "n"],
                      ["Databases", c("SELECT count(*) n FROM databases WHERE user_id=?"), L["databases"], "n"],
                      ["Subdomains", c("SELECT count(*) n FROM domains WHERE user_id=? AND type='sub'"), L["subdomains"], "n"],
                      ["Addon and alias domains", c("SELECT count(*) n FROM domains WHERE user_id=? AND type IN('addon','alias')"), L["domains"], "n"],
                      ["FTP accounts", c("SELECT count(*) n FROM ftp WHERE user_id=?"), L["ftp"], "n"]]
    l = q("SELECT ip,ts FROM logins WHERE user_id=? ORDER BY ts DESC LIMIT 2", u["id"])
    r["last_login"] = l[-1] if l else None
    return r


def month_bytes(uid):
    return q1("SELECT sum(t.bytes) n FROM traffic t JOIN domains d ON d.id=t.domain_id WHERE d.user_id=? AND t.day LIKE ?", uid, time.strftime("%Y-%m") + "%")["n"] or 0


def set_password(user, pw):
    """One password for the panel, and for hosting accounts also FTP and SSH."""
    v_password(pw); h = ""
    if user["uid"]:
        h = crypt_pw(pw)
        run(["chpasswd", "-e"], input="%s:%s\n" % (user["username"], h))
    ex("UPDATE users SET pw=?, syspw=? WHERE id=?", hash_pw(pw), h, user["id"])


@api("me.password", write=True)
def me_password(ctx, current, password):
    need(ctx.actor["id"] == ctx.user["id"], "Reset this password from the server manager instead")
    need(check_pw(str(current), ctx.user["pw"]), "Your current password is not correct", 403)
    set_password(ctx.user, password); ctx.touch("ftp")
    ex("DELETE FROM sessions WHERE user_id=? AND token!=?", ctx.user["id"], ctx.session["token"] if ctx.session else "")


@api("me.email", write=True)
def me_email(ctx, email): ex("UPDATE users SET email=? WHERE id=?", v_email(email), ctx.user["id"])


@api("me.2fa_start")
def twofa_start(ctx):
    need(ctx.via == "session" and not ctx.user["totp_on"], "Two-factor sign-in is already on")
    s = base64.b32encode(secrets.token_bytes(20)).decode()
    ex("UPDATE users SET totp=? WHERE id=?", s, ctx.user["id"])
    uri = "otpauth://totp/%s:%s?secret=%s&issuer=%s" % (setting("hostname"), ctx.user["username"], s, setting("hostname"))
    return {"secret": s, "qr": "data:image/png;base64," + base64.b64encode(run(["qrencode", "-t", "PNG", "-s", "5", "-o", "-"], input=uri, binary=True).stdout).decode()}


@api("me.2fa_enable", write=True)
def twofa_enable(ctx, code):
    need(ctx.user["totp"] and not ctx.user["totp_on"] and check_totp(ctx.user, code), "That code is not correct. Check your phone's clock")
    ex("UPDATE users SET totp_on=1 WHERE id=?", ctx.user["id"])


@api("me.2fa_disable", write=True)
def twofa_disable(ctx, password):
    need(check_pw(str(password), ctx.user["pw"]), "That password is not correct", 403)
    ex("UPDATE users SET totp_on=0, totp='' WHERE id=?", ctx.user["id"])


@api("me.sessions")
def me_sessions(ctx):
    cur = ctx.session["token"] if ctx.session else ""
    return {"sessions": [{"id": s["token"][:16], "ip": s["ip"], "ua": s["ua"], "seen": s["seen"], "current": s["token"] == cur} for s in q("SELECT * FROM sessions WHERE user_id=? ORDER BY seen DESC", ctx.user["id"])],
            "logins": q("SELECT ip,ts FROM logins WHERE user_id=? ORDER BY ts DESC LIMIT 20", ctx.user["id"]),
            "tokens": q("SELECT id,name,created,last_used FROM api_tokens WHERE user_id=?", ctx.user["id"])}


@api("me.session_end", audit=True)
def me_session_end(ctx, id): ex("DELETE FROM sessions WHERE user_id=? AND substr(token,1,16)=?", ctx.user["id"], str(id))


@api("me.token_create", write=True)
def token_create(ctx, name):
    need(ctx.via == "session" and ctx.actor["id"] == ctx.user["id"], "Create tokens while signed in as yourself")
    t = "hd_" + secrets.token_urlsafe(32)
    ex("INSERT INTO api_tokens(user_id,name,token,created) VALUES(?,?,?,?)", ctx.user["id"], v_str(name, "Name", 60), sha(t), int(time.time()))
    return {"token": t}


@api("me.token_delete", write=True)
def token_delete(ctx, id): ex("DELETE FROM api_tokens WHERE id=? AND user_id=?", id, ctx.user["id"])


@api("me.jobs")
def me_jobs(ctx, id=None):
    adm = ctx.user["role"] == "admin"
    if id:
        j = q1("SELECT * FROM jobs WHERE id=?", id); need(j and (adm or j["user_id"] == ctx.user["id"]), "Not found", 404)
        return j
    return q("SELECT id,title,status,started,ended FROM jobs WHERE user_id=? OR ? ORDER BY id DESC LIMIT 50", ctx.user["id"], adm)


@api("me.activity")
def me_activity(ctx):
    return q("SELECT ts,actor,action,detail,ip,ok FROM audit WHERE account=? ORDER BY id DESC LIMIT 200", ctx.user["username"])


# ---------------------------------------------------------------- hosting accounts
def managed(ctx, id):
    u = q1("SELECT * FROM users WHERE id=?", v_int(id, "Account"))
    need(u and u["uid"] and (ctx.actor["role"] == "admin" or u["owner_id"] == ctx.actor["id"]), "Account not found", 404)
    return u


def usable_package(ctx, id):
    p = q1("SELECT * FROM packages WHERE id=?", v_int(id, "Package"))
    need(p and (ctx.actor["role"] == "admin" or p["owner_id"] in (None, ctx.actor["id"])), "Choose a package")
    return p


@sync("ssh")
def sync_ssh():
    run(["groupadd", "-r", "-f", NO_SSH])
    want = {u["username"] for u in q("SELECT username FROM users WHERE uid IS NOT NULL AND (shell=0 OR ?)", passive())} & {p.pw_name for p in pwd.getpwall()}
    if set(grp.getgrnam(NO_SSH).gr_mem) != want: run(["gpasswd", "-M", ",".join(sorted(want)), NO_SSH])


def create_system_user(ctx, name, shell):
    for f in (pwd.getpwnam, grp.getgrnam):
        try: f(name)
        except KeyError: continue
        raise PanelError("The system already has a user or group called “%s”" % name)
    used = {p.pw_uid for p in pwd.getpwall()} | {g.gr_gid for g in grp.getgrall()}
    uid = next(i for i in range(2000, 60000) if i not in used)
    need(not os.path.lexists("/home/" + name), "/home/%s already exists" % name)

    def undo():
        run(["userdel", "-r", name], check=False); run(["groupdel", name], check=False)
    ctx.on_fail(undo)
    run(["groupadd", "-g", str(uid), name])
    run(["useradd", "-m", "-u", str(uid), "-g", str(uid), "-s", SHELLS[int(bool(shell))], *([] if shell else ["-G", NO_SSH]), "-c", "FreePanel account", name])
    os.chmod("/home/" + name, 0o700)
    u = {"uid": uid, "username": name}
    run(["mkdir", "-p", "public_html", "mail", "tmp", "logs"], user=u); run(["chmod", "700", "mail", "tmp", "logs"], user=u)
    return uid


def apply_quota(user):
    """Kernel quotas, when the filesystem has them enabled; otherwise the panel's own checks still apply."""
    lim = limits_of(user)["disk_mb"]
    if setting("fs_quota") == "1":
        run(["setquota", "-u", str(user["uid"]), "0", str(max(0, lim) * 1024), "0", "0", "/home"], check=False)


@api("accounts.list", role="reseller")
def accounts_list(ctx):
    adm, m = ctx.actor["role"] == "admin", time.strftime("%Y-%m") + "%"
    rows = q("""SELECT u.id,u.username,u.role,u.email,u.uid,u.suspended,u.suspend_reason,u.shell,u.disk_used,u.created,u.package_id,u.reseller_accounts,u.totp_on,u.ip,
      p.name package, o.username owner, d.name domain, (SELECT sum(t.bytes) FROM traffic t JOIN domains x ON x.id=t.domain_id WHERE x.user_id=u.id AND t.day LIKE ?) bw
      FROM users u LEFT JOIN packages p ON p.id=u.package_id LEFT JOIN users o ON o.id=u.owner_id LEFT JOIN domains d ON d.user_id=u.id AND d.type='main'
      WHERE u.uid IS NOT NULL AND (? OR u.owner_id=?) ORDER BY u.username""", m, adm, ctx.actor["id"])
    for r in rows: r["limits"] = limits_of(r)
    return rows


@api("accounts.create", role="reseller", write=True)
def accounts_create(ctx, username, domain, password, email, package_id, ip=""):
    from . import ips, web_sites
    a = ctx.actor; need(not ip or a["role"] == "admin", "Only administrators can choose the address", 403)
    if a["role"] == "reseller":
        n = q1("SELECT count(*) n FROM users WHERE owner_id=?", a["id"])["n"]
        need(a["reseller_accounts"] < 0 or n < a["reseller_accounts"], "You have reached your limit of %d accounts" % a["reseller_accounts"])
    name, dom, p = v_username(username), v_domain(domain), usable_package(ctx, package_id)
    need(not q1("SELECT 1 FROM users WHERE username=?", name), "That username is taken")
    need(not any((x["name"] + "_").startswith(name + "_") for t in ("databases", "dbusers") for x in q("SELECT name FROM " + t)), "Another account has a database that starts with that name. Choose a different username")
    v_password(password); email = v_email(email); web_sites.domain_conflict(dom, -1)
    shell = int(json.loads(p["limits"]).get("shell", 0) > 0)
    uid = create_system_user(ctx, name, shell)
    id = ex("INSERT INTO users(username,role,email,pw,uid,owner_id,package_id,shell,created) VALUES(?,?,?,?,?,?,?,?,?)", name, "user", email, "", uid, a["id"] if not ctx.root else None, p["id"], shell, int(time.time()))
    u = q1("SELECT * FROM users WHERE id=?", id)
    set_password(u, password); apply_quota(u)
    if ip: ips.give(ctx, u, ip); u = q1("SELECT * FROM users WHERE id=?", id)
    web_sites.add_domain(ctx, u, dom, "main", "public_html")
    ctx.touch("ftp")
    return {"id": id, "username": name, "domain": dom, "ip": user_ip(u)}


@api("accounts.modify", role="reseller", write=True)
def accounts_modify(ctx, id, email=None, password=None, package_id=None, shell=None, role=None, reseller_accounts=None, reset_2fa=False):
    u = managed(ctx, id)
    if email: ex("UPDATE users SET email=? WHERE id=?", v_email(email), u["id"])
    if password:
        set_password(u, password); ex("DELETE FROM sessions WHERE user_id=?", u["id"]); ctx.touch("ftp")
    if package_id and int(package_id) != u["package_id"]:
        p = usable_package(ctx, package_id)
        ex("UPDATE users SET package_id=? WHERE id=?", p["id"], u["id"]); apply_quota(dict(u, package_id=p["id"])); ctx.touch("php")
    if shell is not None and int(bool(shell)) != u["shell"]:
        allowed = limits_of(q1("SELECT * FROM users WHERE id=?", u["id"]))["shell"] > 0
        need(not shell or ctx.actor["role"] == "admin" or allowed, "This package does not include shell access")
        run(["usermod", "-s", SHELLS[int(bool(shell))], u["username"]]); ex("UPDATE users SET shell=? WHERE id=?", int(bool(shell)), u["id"])
        ctx.touch("ssh")
        if not shell:
            from .files import close_terms
            close_terms(u["id"])
            ctx.after(lambda: run(["pkill", "-KILL", "-u", str(u["uid"]), "-f", "^sshd(-session)?: "], check=False))   # open sessions and tunnels
    if role is not None and role != u["role"]:
        need(ctx.actor["role"] == "admin", "Only administrators can change roles", 403); v_choice(role, ("user", "reseller"), "Role")
        need(role == "reseller" or not q1("SELECT 1 FROM users WHERE owner_id=?", u["id"]), "Move this reseller's accounts first")
        ex("UPDATE users SET role=? WHERE id=?", role, u["id"]); ex("DELETE FROM sessions WHERE user_id=?", u["id"])
    if reseller_accounts is not None and ctx.actor["role"] == "admin":
        ex("UPDATE users SET reseller_accounts=? WHERE id=?", v_int(reseller_accounts, "Account limit", -1), u["id"])
    if reset_2fa: ex("UPDATE users SET totp_on=0, totp='' WHERE id=?", u["id"])


@api("accounts.owner", role="admin", write=True)
def accounts_owner(ctx, id, owner=None):
    u = managed(ctx, id); o = q1("SELECT * FROM users WHERE username=?", owner) if owner else None
    need(not owner or (o and o["role"] != "user" and o["id"] != u["id"]), "Choose a reseller")
    ex("UPDATE users SET owner_id=? WHERE id=?", o["id"] if o else None, u["id"])


@api("accounts.suspend", role="reseller", write=True)
def accounts_suspend(ctx, id, on, reason=""):
    from .files import close_terms
    u = managed(ctx, id); on = bool(on); n = u["username"]
    ex("UPDATE users SET suspended=?, suspend_reason=? WHERE id=?", int(on), v_str(reason, "Reason", 200, 0) if on else "", u["id"])
    ctx.touch(*SYNC_ORDER)
    run(["usermod", "-L" if on else "-U", n], check=False)
    run(["usermod", "-e", "1" if on else "", n])      # an expired account also refuses SSH keys and cron
    if on:
        boxes = [m["a"] for m in q("SELECT m.local||'@'||d.name a FROM mailboxes m JOIN domains d ON d.id=m.domain_id WHERE d.user_id=?", u["id"])]
        ctx.after(lambda: [run(["doveadm", "kick", b], check=False) for b in boxes])
        ex("DELETE FROM sessions WHERE user_id=?", u["id"])
        ctx.after(lambda: (close_terms(u["id"]), run(["pkill", "-KILL", "-u", str(u["uid"])], check=False)))
    from .data import my, lit
    for d in q("SELECT name FROM dbusers WHERE user_id=? AND engine='mysql'", u["id"]):
        for r in my("SELECT Host FROM mysql.user WHERE User=%s;" % lit(d["name"])).splitlines():
            my("ALTER USER %s@%s ACCOUNT %s;" % (lit(d["name"]), lit(r), "LOCK" if on else "UNLOCK"))


@api("accounts.delete", role="reseller", write=True)
def accounts_delete(ctx, id, confirm):
    from .data import drop_db, drop_dbuser, hosts, my, lit
    from .files import close_terms
    from . import mail, web_sites
    u = managed(ctx, id); n = u["username"]
    need(confirm == n, "Type the username to confirm")
    need(not q1("SELECT 1 FROM users WHERE owner_id=?", u["id"]), "Move or delete this reseller's accounts first")
    try: my("SELECT 1;")
    except PanelError: raise PanelError("The database server is not running, so this account can't be removed completely. Start it, then try again")
    dbs, dus, hs = q("SELECT * FROM databases WHERE user_id=?", u["id"]), q("SELECT * FROM dbusers WHERE user_id=?", u["id"]), hosts(u["id"])
    doms = [d["name"] for d in q("SELECT name FROM domains WHERE user_id=?", u["id"])]
    ex("UPDATE packages SET owner_id=NULL WHERE owner_id=?", u["id"]); ex("DELETE FROM users WHERE id=?", u["id"])
    ctx.touch(*SYNC_ORDER)

    def wipe():
        close_terms(u["id"])
        run(["crontab", "-u", n, "-r"], check=False)
        run(["pkill", "-KILL", "-u", str(u["uid"])], check=False); time.sleep(0.5)
        try:
            for d in dbs: drop_db(d)
            for x in dus: drop_dbuser(x, hs)
            my("DROP USER IF EXISTS %s@'localhost'; DROP USER IF EXISTS %s@'localhost';" % (lit(n), lit("sso." + n)))
        except Exception: traceback.print_exc()     # whatever happens, the login below must go
        run(["userdel", "-r", n], check=False); run(["groupdel", n], check=False)
        for d in doms:
            for f in ["%s/%s/%s.%s" % (SSL_DIR, k, d, e) for k in ("self", "custom") for e in ("crt", "key")] + ["%s/%s.%s.key" % (mail.DKIM, d, mail.SELECTOR), "%s/%s.log" % (LOG_DIR, d), "%s/%s.error.log" % (LOG_DIR, d)]:
                if os.path.exists(f): os.unlink(f)
            if os.path.exists("/etc/letsencrypt/live/" + d): run(["certbot", "delete", "--non-interactive", "--cert-name", d], check=False)
    ctx.after(wipe)
    return {"note": "Backups of this account were kept."}


@api("accounts.login_as", role="reseller", audit=True)
def login_as(ctx, id):
    u = managed(ctx, id); need(ctx.via == "session", "Sign in to use this")
    for k, v in list(TICKETS.items()):
        if v[2] < time.time(): TICKETS.pop(k, None)
    t = secrets.token_urlsafe(32); TICKETS[sha(t)] = (u["id"], ctx.actor["id"], time.time() + 60)
    return {"ticket": t}


# ---------------------------------------------------------------- packages
@api("packages.list", role="reseller")
def packages_list(ctx):
    ps = q("SELECT p.*, o.username owner, (SELECT count(*) FROM users u WHERE u.package_id=p.id AND (? OR u.owner_id=?)) accounts FROM packages p LEFT JOIN users o ON o.id=p.owner_id WHERE ? OR p.owner_id IS NULL OR p.owner_id=? ORDER BY p.name",
           ctx.actor["role"] == "admin", ctx.actor["id"], ctx.actor["role"] == "admin", ctx.actor["id"])
    for p in ps: p["limits"] = {**{k: v[1] for k, v in LIMITS.items()}, **json.loads(p["limits"])}; p["mine"] = ctx.actor["role"] == "admin" or p["owner_id"] == ctx.actor["id"]
    return {"packages": ps, "fields": {k: {"label": v[0], "default": v[1]} for k, v in LIMITS.items()}}


@api("packages.save", role="reseller", write=True)
def packages_save(ctx, name, limits, id=None):
    a, L = ctx.actor, {}
    cap = limits_of(a) if a["role"] == "reseller" else None
    for k, (label, dflt) in LIMITS.items():
        v = L[k] = v_int(limits.get(k, dflt), label, -1)
        need(not cap or cap[k] < 0 or 0 <= v <= cap[k], "“%s” cannot exceed your own limit of %s" % (label, cap and cap[k]))
    name = v_str(name, "Name", 60)
    need(not q1("SELECT 1 FROM packages WHERE name=? AND id!=?", name, id or 0), "A package with that name already exists")
    if id:
        p = q1("SELECT * FROM packages WHERE id=?", id); need(p and (a["role"] == "admin" or p["owner_id"] == a["id"]), "Not found", 404)
        ex("UPDATE packages SET name=?, limits=? WHERE id=?", name, json.dumps(L), id)
        for u in q("SELECT * FROM users WHERE package_id=?", id): apply_quota(u)
        ctx.touch("php")
    else: ex("INSERT INTO packages(name,owner_id,limits) VALUES(?,?,?)", name, a["id"] if cap else None, json.dumps(L))


@api("packages.delete", role="reseller", write=True)
def packages_delete(ctx, id):
    p = q1("SELECT * FROM packages WHERE id=?", id); need(p and (ctx.actor["role"] == "admin" or p["owner_id"] == ctx.actor["id"]), "Not found", 404)
    need(not q1("SELECT 1 FROM users WHERE package_id=?", id), "Accounts still use this package"); ex("DELETE FROM packages WHERE id=?", id)


# ---------------------------------------------------------------- administrators
@api("admins.list", role="admin")
def admins_list(ctx): return q("SELECT id,username,email,totp_on,created FROM users WHERE role='admin' ORDER BY username")


@api("admins.save", role="admin", write=True)
def admins_save(ctx, username, password=None, email=None):
    n = v_str(username, "Username", 32, 3).lower(); need(re.fullmatch(r"[a-z][a-z0-9_-]+", n), "Usernames use lowercase letters, digits, hyphens and underscores")
    u = q1("SELECT * FROM users WHERE username=?", n)
    if u:
        need(u["role"] == "admin", "That username belongs to a hosting account")
        if password: set_password(u, password); ex("DELETE FROM sessions WHERE user_id=? AND token!=?", u["id"], ctx.session["token"] if ctx.session else "")
        if email: ex("UPDATE users SET email=? WHERE id=?", v_email(email), u["id"])
        if ctx.root: ex("UPDATE users SET totp_on=0, totp='' WHERE id=?", u["id"])
    else: ex("INSERT INTO users(username,role,email,pw,created) VALUES(?,'admin',?,?,?)", n, v_email(email) if email else "", hash_pw(v_password(password)), int(time.time()))


@api("admins.delete", role="admin", write=True)
def admins_delete(ctx, id):
    need(int(id) != ctx.actor["id"], "You cannot delete yourself"); ex("DELETE FROM users WHERE id=? AND role='admin'", id)
