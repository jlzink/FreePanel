"""Moves accounts in from cPanel: reads a full account backup (cpmove or backup-… .tar.gz) and rebuilds the account here."""
import json, os, re, shutil, subprocess, tarfile, tempfile, time
from .core import *
from . import accounts, backup, cloudflare, data, dns, files, mail, web_sites

INBOX = "/var/backups/freepanel-import"
SKIP_HOME = ("etc", "ssl", "tmp", "logs", "access-logs", "www", ".ssh", ".cpanel", ".trash", ".cagefs", ".cl.selector", ".cphorde", ".spamassassin", ".softaculous", ".lastlogin", ".bash_history")
PGHASH = r"md5[0-9a-f]{32}|SCRAM-SHA-256\$[0-9]+:[A-Za-z0-9+/=]+\$[A-Za-z0-9+/=]+:[A-Za-z0-9+/=]+"
SERVICE = r"(cpanel|whm|webdisk|cpcontacts|cpcalendars|autodiscover|autoconfig|webmail|ftp|www|mail|localhost)(\..*)?|_(caldav|caldavs|carddav|carddavs|autodiscover)\._tcp(\..*)?|_cpanel-dcv.*|_acme-challenge.*|default\._domainkey(\..*)?"
MOVE_MAIL = r'''
import json, os, sys
bad = []
for dom, loc in json.load(sys.stdin):
    s = "mail/%s/%s" % (dom, loc)
    if os.path.islink("mail/" + dom) or os.path.islink(s) or not os.path.isdir(s): continue
    if os.path.isdir(s + "/storage") and os.path.isdir(s + "/mailboxes"): bad.append(loc + "@" + dom); continue
    os.rename(s, s + ".moving"); os.mkdir(s, 0o700); os.rename(s + ".moving", s + "/Maildir")
    for d, _, fs in os.walk(s + "/Maildir"):
        if os.path.basename(d) in ("cur", "new", "tmp"): continue
        for f in fs:
            if f.startswith(("dovecot.index", "dovecot.list", "dovecot.mailbox")): os.unlink(d + "/" + f)
print(json.dumps(bad))
'''


def inbox(): os.makedirs(INBOX, 0o700, exist_ok=True); return INBOX


def yam(text):
    """The small part of YAML that cPanel's userdata files use."""
    out, cur = {}, None; un = lambda s: s.strip().strip("'\"")
    for l in text.splitlines():
        if not l.strip() or l.startswith(("---", "#")): continue
        if l.lstrip().startswith("- "):
            if cur is not None:
                if not isinstance(out[cur], list): out[cur] = []
                out[cur].append(un(l.lstrip()[2:]))
            continue
        k, sep, v = l.partition(":")
        if not sep: continue
        if l[0] not in " \t": cur = un(k); out[cur] = {} if v.strip() == "{}" else [] if v.strip() == "[]" else un(v)
        elif cur is not None:
            if not isinstance(out[cur], (dict, list)): out[cur] = {}
            if isinstance(out[cur], dict): out[cur][un(k)] = un(v)
    return out


def read(path, t, log):
    """Collect everything except the home folder. Database dumps go to t."""
    A = {"root": None, "f": {}, "dbs": {}, "pg": {}, "size": 0, "hometar": None, "zip": open(path, "rb").read(2) == b"\x1f\x8b"}
    try:
        with tarfile.open(path, "r|*") as tf:
            for m in tf:
                p = [x for x in m.name.split("/") if x != "."]; A["size"] += m.size
                if len(p) < 2: continue
                if A["root"] is None: A["root"], A["deep"] = m.name[:m.name.index(p[0]) + len(p[0])], len(m.name[:m.name.index(p[0])].split("/"))
                n = "/".join(p[1:])
                if n in ("homedir.tar", "homedir.tar.gz"): A["hometar"] = m.name; continue
                if not m.isfile(): continue
                x = re.fullmatch(r"mysql/([^/]+)\.sql(\.gz)?", n)
                if x:
                    f = "%s/%d.sql%s" % (t, len(A["dbs"]), x[2] or "")
                    with open(f, "wb") as o: shutil.copyfileobj(tf.extractfile(m), o, 1 << 20)
                    A["dbs"][x[1]] = f
                elif re.fullmatch(r"psql/[^/]+\.tar", n):
                    A["pg"][n[5:-4]] = f = "%s/pg%d.tar" % (t, len(A["pg"]))
                    with open(f, "wb") as o: shutil.copyfileobj(tf.extractfile(m), o, 1 << 20)
                elif m.size < 8 << 20 and re.fullmatch(r"(cp|userdata|va|dnszones|cron)/[^/]+|homedir/etc/[^/]+/(shadow|quota)|addons|pds|sds2?|mysql\.sql|mysql\.sql-auth\.json|psql(_users|_grants)?\.sql|psql/[^/]+\.sql", n):
                    A["f"][n] = tf.extractfile(m).read().decode("utf-8", "replace")
    except (tarfile.TarError, EOFError, OSError) as e: raise PanelError("That archive could not be read: %s" % str(e)[:200])
    return A


def understand(A):
    F = A["f"]; u = next((n[3:] for n in F if n.startswith("cp/") and not n.endswith((".cache", ".lock"))), None); need(u, "That is not a full cPanel account backup")
    cp = dict(l.split("=", 1) for l in F["cp/" + u].splitlines() if "=" in l); M = yam(F.get("userdata/main", "")); notes = []
    pairs = lambda n: dict(l.split("=", 1) for l in F.get(n, "").splitlines() if "=" in l)
    R = {"user": v_username(u), "email": next((e for e in re.split(r"[,\s]+", cp.get("CONTACTEMAIL", "")) if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", e)), ""), "notes": notes, "domains": [], "boxes": [], "forward": [], "catchall": {}}
    main = v_domain(M.get("main_domain") or cp.get("DNS") or ""); addons = M.get("addon_domains") or {k: v.replace("_", ".", 1) for k, v in pairs("addons").items()}
    subs = M.get("sub_domains") or [s.replace("_", ".", 1) for s in F.get("sds", "").split()]; parked = M.get("parked_domains") or F.get("pds", "").split(); roots2 = {k.replace("_", ".", 1): v for k, v in pairs("sds2").items()}
    R["ip"] = {cp.get("IP", "")} - {""}

    def root(vh, dflt):
        d = yam(F.get("userdata/" + vh, "")); r = d.get("documentroot") or roots2.get(vh) or dflt; r = re.sub(r"^/.*?/%s(/|$)" % re.escape(u), "", r) if isinstance(r, str) else dflt
        try: r = v_relpath(r)
        except PanelError: notes.append("%s used a folder name FreePanel doesn't support, so it uses %s" % (vh, dflt)); return dflt
        return r if r and r.split("/")[0] not in ("mail", "tmp", "logs", ".ssh") else dflt
    R["domains"].append((main, "main", root(main, "public_html"), None))
    for d, vh in sorted(addons.items()): R["domains"].append((v_domain(d), "addon", root(vh, "public_html/" + d), None))
    for d in sorted(set(parked)): R["domains"].append((v_domain(d), "alias", None, main))
    own = [d for d, t, _, _ in R["domains"] if t in ("main", "addon")]
    for s in sorted(set(subs) - set(addons.values())):
        p = max((d for d in own if s.endswith("." + d)), key=len, default=None)
        try: s = v_domain(s); need(p and "." not in s[: -len(p) - 1], "")
        except PanelError: notes.append("The subdomain %s was not set up. Add it by hand if you need it" % s); continue
        R["domains"].append((s, "sub", root(s, "public_html/" + s.split(".")[0]), p))
    seen, used = set(), {vh for vh in addons.values()}; R["addonsubs"] = used
    for n in F:
        x = re.fullmatch(r"homedir/etc/([^/]+)/shadow", n)
        if not x: continue
        quota = dict(l.split(":", 1) for l in F.get("homedir/etc/%s/quota" % x[1], "").splitlines() if ":" in l)
        for l in F[n].splitlines():
            a = l.split(":")
            if len(a) < 2 or not a[0]: continue
            who = a[0].lower() + "@" + x[1].lower()
            try: loc = v_local(a[0])
            except PanelError: notes.append("The mailbox %s has a name FreePanel doesn't support" % who); continue
            if x[1].lower() not in own: notes.append("The mailbox %s was not set up, because its domain can't have mailboxes here. Its messages are in the account's mail folder" % who); continue
            h = a[1].lstrip("!"); good = re.fullmatch(r"\$(1|5|6|y|2[aby])\$[A-Za-z0-9./$=,]{20,200}", h); qv = quota.get(a[0], "0").split(":")[0]
            if not good: notes.append("The mailbox %s needs a new password" % who)
            R["boxes"].append((x[1].lower(), loc, h if good else None, int(a[1].startswith("!")), -(-int(qv) // 1048576) if qv.isdigit() else 0, x[1], a[0]))
    for d in own + [d for d, t, _, _ in R["domains"] if t == "alias"]:
        for l in F.get("va/" + d, "").splitlines():
            k, _, v = l.partition(":"); k = k.strip().lower().removesuffix("@" + d)
            if not k or k.startswith("#"): continue
            for x in [y.strip().strip('"') for y in ([v] if v.strip().startswith(('"', ":", "|")) else v.split(","))]:
                if re.fullmatch(r"[^@\s|/\"]+@[^@\s]+\.[^@\s]+", x): R["catchall"].update({d: x}) if k == "*" else R["forward"].append((d, k, x.lower()))
                elif x and k != "*" and not x.startswith(":"): notes.append("The forwarder %s@%s runs a program or autoresponder and was not copied" % (k, d))
    # databases
    G = F.get("mysql.sql", ""); users = {}; R["dbs"], R["dbusers"], R["grants"] = {}, {}, []; taken = {}
    for n, h in re.findall(r"GRANT USAGE ON \*\.\* TO [`']([^`']+)[`']@[`'][^`']*[`'] IDENTIFIED BY PASSWORD '([^']*)'", G) + re.findall(r"CREATE USER (?:IF NOT EXISTS )?[`']([^`']+)[`']@[`'][^`']*[`'] IDENTIFIED (?:WITH|VIA) [`']?mysql_native_password[`']? (?:AS|USING) '([^']*)'", G): users[n] = h
    for n in re.findall(r"^GRANT .*? TO [`']([^`']+)[`']@", G, re.M): users.setdefault(n, "")
    try:
        for n, hosts in json.loads(F.get("mysql.sql-auth.json") or "{}").items():
            for i in (hosts.values() if isinstance(hosts, dict) else []):
                if isinstance(i, dict): users[n] = i.get("pass_hash") or users.get(n, "")
    except ValueError: pass

    def rename(n, what, pool):
        low = n.lower(); new = low if low.startswith(u + "_") and re.fullmatch(r"[a-z][a-z0-9_]{1,62}", low) else (u + "_" + re.sub(r"[^a-z0-9_]", "_", low.split("_", 1)[-1]))[:60]
        base, i = new, 2
        while new in pool.values(): new = "%s%d" % (base[:58], i); i += 1
        pool[n] = new
        if new != n: notes.append("The %s %s is now called %s. Change it in the site's settings file" % (what, n, new))
    for n in sorted(A["dbs"]): rename(n, "database", R["dbs"])
    for n in sorted(users):
        if n == u or n.startswith("cpses_"): continue
        rename(n, "database user", R["dbusers"]); h = users[n].upper()
        if not re.fullmatch(r"\*[0-9A-F]{40}", h): h = ""; notes.append("The database user %s needs a new password, because its old one uses a format this server can't read. Set it under Databases and in the site's settings file" % R["dbusers"][n])
        taken[n] = h
    R["hash"] = taken
    for pr, d, n in set(re.findall(r"^GRANT (.+?) ON [`']([^`']+)[`']\.\* TO [`']([^`']+)[`']@", G, re.M)):
        d = d.replace("\\", "")
        if d in R["dbs"] and n in R["dbusers"]:
            L = [x for x in (y.strip().upper() for y in pr.split(",")) if x in data.PRIVS]
            if (R["dbs"][d], R["dbusers"][n]) not in {(a, b) for a, b, _ in R["grants"]}: R["grants"].append((R["dbs"][d], R["dbusers"][n], "ALL" if "ALL" in pr.upper().split()[0] else L))
    R["pgdbs"], R["pgusers"], R["pgpw"], R["pggrants"] = {}, {}, {}, []; PG = "\n".join(v for n, v in F.items() if n.startswith("psql"))
    for n in sorted(A["pg"]): rename(n, "PostgreSQL database", R["pgdbs"])
    for n, h in re.findall(r"""(?i)\b(?:CREATE|ALTER) (?:USER|ROLE) "?([a-z0-9_]+)"?[^;]*?PASSWORD '([^']+)'""", PG) if A["pg"] else []:
        if n != u and n not in R["pgusers"]: rename(n, "PostgreSQL user", R["pgusers"]); R["pgpw"][n] = h if re.fullmatch(PGHASH, h) else ""
    for d in A["pg"]:
        on = [n for n in R["pgusers"] if re.search(r'(?i)GRANT [^;]*\b"?%s"?[^;]* TO [^;]*\b"?%s"?\b' % (re.escape(d), re.escape(n)), PG)] or list(R["pgusers"]); R["pggrants"] += [(d, n) for n in on]
    R["php"] = sorted({v for n in F if n.startswith("userdata/") for v in [yam(F[n]).get("phpversion")] if isinstance(v, str) and v})
    R["cron"] = next((F[n] for n in F if n == "cron/" + u), ""); R["zones"] = {n[9:-3].lower(): F[n] for n in F if n.startswith("dnszones/") and n.endswith(".db")}
    return R


def zone_records(R, d, c2, t):
    """Bring over DNS records the owner added, and leave out the ones that only described the old server."""
    text = R["zones"].get(d["name"])
    if not text: return
    write_if_changed(t + "/zone", re.sub(r"(?im)^([^;\"\n]*\sNS\s+)[^\s;]+", r"\1ns.invalid.", re.sub(r"(?im)^\s*\$(include|generate).*$", "", text)))      # a zone whose own name servers have no address is refused, and NS records are never copied
    p = run(["named-compilezone", "-i", "none", "-k", "ignore", "-f", "text", "-F", "text", "-s", "full", "-o", "-", d["name"], t + "/zone"], check=False); recs = []
    if p.returncode: R["notes"].append("The DNS records of %s could not be read, so it has the standard ones" % d["name"]); return
    for l in p.stdout.splitlines():
        x = re.match(r"(\S+)\s+(\d+)\s+IN\s+(\S+)\s+(.*)$", l)
        if x and x[3] in dns.TYPES: recs.append((x[1].lower().rstrip("."), int(x[2]), x[3], x[4].strip()))
    ips = R["ip"] | {v for n, _, ty, v in recs if n == d["name"] and ty == "A"}; ip = setting("ip"); hosted = {x[0] for x in R["domains"]} | R["addonsubs"]
    local = {n for n, _, ty, v in recs if ty == "A" and v in ips}; mine = lambda v: v.rstrip(".").lower() in local or v.rstrip(".").lower() == d["name"]
    away = [r for r in recs if r[2] == "MX" and r[0] == d["name"] and not mine(r[3].split()[-1])]
    if away:
        ex("DELETE FROM dns WHERE domain_id=? AND type='MX' AND name='@'", d["id"]); d["settings"]["mail_remote"] = True; save_domain_settings(d)
        R["notes"].append("Email for %s is handled by another provider, and that was kept" % d["name"])
    for n, ttl, ty, v in recs:
        short = "@" if n == d["name"] else n[: -len(d["name"]) - 1]; prio = None
        if ty == "NS" or v == "localhost." or v == "127.0.0.1" or (n in hosted and ty in ("A", "AAAA", "CNAME")): continue
        if n.startswith("www.") and n[4:] in hosted: continue
        if ty == "AAAA" and n in local: continue
        if (re.fullmatch(SERVICE, short) or short.split(".")[0] in R.get("service", ())) and not (ty == "CNAME" and not mine(v)): continue
        if ty == "MX":
            if short == "@" and (n, ttl, ty, v) not in away: continue
            prio, v = v.split(None, 1)
        elif ty == "SRV": prio, v = v.split(None, 1); v = re.sub(r"\s+", " ", v)
        elif ty == "TXT": v = cloudflare.plain("TXT", v)
        if ty == "A" and v in ips: v = ip
        if ty == "TXT":
            for o in R["ip"]: v = v.replace("ip4:" + o, "ip4:" + ip)
            if v.startswith("v=spf1"):
                if re.search(r"include:|redirect=", v): ex("DELETE FROM dns WHERE domain_id=? AND name=? AND type='TXT' AND value LIKE 'v=spf1%'", d["id"], short)
                else: continue
            if v.upper().startswith("V=DMARC1"): ex("DELETE FROM dns WHERE domain_id=? AND name=? AND type='TXT'", d["id"], short)
        have = q("SELECT type,value FROM dns WHERE domain_id=? AND name=?", d["id"], short)
        if any((h["type"] == "CNAME") != (ty == "CNAME") or ty == "CNAME" for h in have): continue
        try: r = dns.clean(d, short, ty, v, prio, max(60, ttl))
        except PanelError: R["notes"].append("The DNS record %s %s was not copied" % (n, ty)); continue
        if not any((h["type"], h["value"]) == (ty, r[2]) for h in have): ex("INSERT INTO dns(domain_id,name,type,value,prio,ttl) VALUES(?,?,?,?,?,?)", d["id"], *r)


def pg_ready(dbs): need(not dbs or data.has_pg(), "This backup has PostgreSQL databases (%s). Install PostgreSQL first, under Updates & Software, then move it in again" % ", ".join(sorted(dbs)[:10]))


def build(ctx, R, password, email, package_id, t):
    name = R["user"]; need(not q1("SELECT 1 FROM users WHERE username=?", name), "The account %s already exists here" % name)
    busy = [d for d, *_ in R["domains"] if q1("SELECT 1 FROM domains WHERE name=?", d)]; need(not busy, "Already hosted here: " + ", ".join(busy))
    r = accounts.accounts_create(ctx, name, R["domains"][0][0], password, email or R["email"] or setting("admin_email"), package_id); u = q1("SELECT * FROM users WHERE id=?", r["id"]); c2 = Ctx(user=u); c2.moving = True; ids = {}
    row = lambda n: q1("SELECT * FROM domains WHERE name=?", n)
    if R["domains"][0][2] != "public_html": ex("UPDATE domains SET docroot=? WHERE name=?", R["domains"][0][2], R["domains"][0][0]); web_sites.ensure_docroot(u, R["domains"][0][2], R["domains"][0][0])
    for d, ty, root, parent in R["domains"][1:]: web_sites.add_domain(ctx, u, d, ty, root, row(parent) if parent else None)
    for d, ty, _, _ in R["domains"]:
        x = row(d); x["settings"] = json.loads(x["settings"] or "{}")
        if d in R["catchall"] and ty != "alias": x["settings"]["catchall"] = R["catchall"][d]; save_domain_settings(x)
        if ty != "sub": zone_records(R, x, c2, t)
    for d, loc, h, off, mb, _, _ in R["boxes"]: ex("INSERT INTO mailboxes(domain_id,local,pw,quota_mb,suspended) VALUES(?,?,?,?,?)", row(d)["id"], loc, h or crypt_pw(gen_pw(30)), mb, off)
    for d, k, to in R["forward"]:
        try: k, to = v_local(k), v_email(to)
        except PanelError: R["notes"].append("The forwarder %s@%s was not copied" % (k, d)); continue
        if row(d)["type"] == "alias": continue      # aliases follow the main domain
        ex("INSERT OR IGNORE INTO forwarders(domain_id,local,dest) VALUES(?,?,?)", row(d)["id"], k, to)
    for old, n in R["dbs"].items():
        need(not q1("SELECT 1 FROM databases WHERE engine='mysql' AND name=?", n) and not data.my("SHOW DATABASES LIKE %s;" % data.lit(n.replace("_", "\\_"))).strip(), "The database %s already exists here" % n)
        data.my("CREATE DATABASE `%s` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;" % n); ctx.on_fail(lambda n=n: data.my("DROP DATABASE IF EXISTS `%s`;" % n)); ids["d", n] = ex("INSERT INTO databases(user_id,engine,name) VALUES(?,'mysql',?)", u["id"], n)
    for old, n in R["dbusers"].items():
        ids["u", n] = data.create_dbuser(c2, n, gen_pw(30))[0]; ctx.on_fail(lambda n=n: data.my("DROP USER IF EXISTS %s@'localhost';" % data.lit(n)))
        if R["hash"][old]: data.my("ALTER USER %s@'localhost' IDENTIFIED BY PASSWORD %s;" % (data.lit(n), data.lit(R["hash"][old])))
    for d, n, pr in R["grants"]:
        if pr: data.grant(c2, ids["d", d], ids["u", n], pr)
    if R.get("pgdbs"):
        for old, n in R["pgdbs"].items(): ids["pd", old] = data.create_db(c2, n, "pgsql")[0]
        if not R["pgusers"]: R["pgusers"][name] = name; R["pggrants"] = [(d, name) for d in R["pgdbs"]]
        for old, n in R["pgusers"].items():
            ids["pu", old] = data.create_dbuser(c2, n, gen_pw(30), "pgsql")[0]; h = R["pgpw"].get(old)
            if h: data.pg('ALTER ROLE "%s" PASSWORD %s;' % (n, data.pglit(h)))
            else: R["notes"].append("The PostgreSQL user %s needs a new password. Set it under Databases and in the site's settings file" % n)
        for d, n in R["pggrants"]: data.grant(c2, ids["pd", d], ids["pu", n])
    ctx.touch(*SYNC_ORDER); return u


def unpack(A, path, u):
    home = "/home/" + u["username"]; z = "-xz" if A["zip"] else "-x"; who = dict(user=u["uid"], group=u["uid"], extra_groups=[], cwd="/")
    if A["hometar"]:
        ex_ = [a for n in SKIP_HOME for a in ("--exclude=./" + n, "--exclude=" + n)]
        with open(path, "rb") as f:
            a = subprocess.Popen(["tar", z + "O", A["hometar"]], stdin=f, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **who); p = subprocess.run(["tar", "-xz" if A["hometar"].endswith("gz") else "-x", "-C", home, "--no-same-owner", "--no-overwrite-dir", "--anchored", *ex_], stdin=a.stdout, stderr=subprocess.PIPE, **who); a.stdout.close(); a.wait()
    else:
        r = A["root"] + "/homedir"
        with open(path, "rb") as f: p = subprocess.run(["tar", z, "-C", home, "--no-same-owner", "--strip-components=%d" % (A["deep"] + 1), "--anchored", "--no-wildcards", *["--exclude=%s/%s" % (r, n) for n in SKIP_HOME], r], stdin=f, stderr=subprocess.PIPE, **who)
    return p.stderr.decode("utf-8", "replace")[-300:] if p.returncode else ""


def bring_in(path, actor, password, email, package_id, log):
    with tempfile.TemporaryDirectory(dir=inbox(), prefix=".work-") as t:
        log("Reading the backup. Large ones take a while"); A = read(path, t, log); R = understand(A); notes = R["notes"]
        pg_ready(R["pgdbs"]); need(shutil.disk_usage("/home").free > A["size"] * 1.2 + (1 << 29), "There isn't enough free disk space for this account")
        log("Creating the account %s with %d domain(s), %d mailbox(es) and %d database(s)" % (R["user"], len(R["domains"]), len(R["boxes"]), len(R["dbs"])))
        u = transact(Ctx(actor=actor), build, R, password, email, package_id, t); me = u["username"]; home = "/home/" + me
        try:
            for _, _, r, _ in R["domains"]:       # our own welcome pages would hide the real ones
                if r: run(["rm", "-f", "--", "%s/%s/index.html" % (home, r)], user=u)
            log("Copying files and email"); bad = unpack(A, path, u); os.chmod(home, 0o700)
            if bad: notes.append("Some files could not be copied: " + bad)
            left = json.loads(run(["python3", "-I", "-c", "import os,sys; os.chdir(sys.argv[1])\n" + MOVE_MAIL, home], input=json.dumps([(a, b) for *_, a, b in R["boxes"]]), user=u, timeout=3600).stdout)
            notes += ["The messages of %s are in a format FreePanel can't read, so they were not added to the mailbox" % b for b in left]
            # cPanel's PHP handlers don't exist here, and left in place they could stop PHP from running
            run(["find", home, "-xdev", "-name", ".htaccess", "-type", "f", "-exec", "sed", "-i", "-E", r"s@^(\s*(AddHandler|AddType|SetHandler)\s+\S*application/x-httpd-(ea-|alt-|lsphp|php).*)$@# \1@I", "{}", "+"], user=u, check=False, timeout=1800)
            for old, n in R["dbs"].items():
                try: backup.load_db(u, "mysql", n, A["dbs"][old], log, foreign=True)
                except PanelError as e: notes.append(str(e))
            for old, n in R["pgdbs"].items():
                try: backup.load_db(u, "pgsql", n, A["pg"][old], log, foreign=True)
                except PanelError as e: notes.append(str(e))
            L = [re.sub(r"/usr/local/bin/(ea-)?php\d*|/opt/cpanel/ea-php\d+/root/usr/bin/php", "/usr/bin/php", l) for l in R["cron"].splitlines() if l.strip() and not l.startswith("SHELL=")]
            if L:
                log("Copying scheduled tasks")
                try: files.cron_write(u, L)
                except PanelError as e: notes.append("Scheduled tasks were not copied: %s" % e)
        except Exception as e: raise PanelError("The account was created, but copying stopped: %s. Delete the account before you try again" % e)
        if R["php"]: notes.append("Its sites used %s. This server has PHP %s, so check that each one works" % (", ".join(R["php"]), ", ".join(web_sites.php_versions())))
        log("\n%s has been moved in.\n" % me)
        for n in dict.fromkeys(notes): log("- " + n)
        log("- Test the sites, then point their DNS here. Certificates are issued by themselves after that\n- FTP accounts, email filters and autoresponders are not copied")
