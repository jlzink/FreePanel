"""Full-account backups, restores, nightly schedule and off-site copies."""
import gzip, os, re, shutil, subprocess, tarfile, tempfile, time
from .core import *
from . import accounts, data, mail
from .system import stream

TABLES = ["domains", "redirects", "dns", "mailboxes", "filters", "forwarders", "lists", "databases", "dbusers", "dbgrants", "dbhosts", "ftp", "apps", "repos", "ipblocks", "installs"]
REFS = {"domain_id": "domains", "parent_id": "domains", "mailbox_id": "mailboxes", "db_id": "databases", "dbuser_id": "dbusers"}


def rows_of(u):
    d = "(SELECT id FROM domains WHERE user_id=%d)" % u["id"]
    w = {"redirects": "domain_id IN " + d, "dns": "domain_id IN " + d, "mailboxes": "domain_id IN " + d, "forwarders": "domain_id IN " + d, "lists": "domain_id IN " + d, "filters": "mailbox_id IN (SELECT id FROM mailboxes WHERE domain_id IN %s)" % d,
         "dbgrants": "db_id IN (SELECT id FROM databases WHERE user_id=%d)" % u["id"]}
    return {t: q("SELECT * FROM %s WHERE %s%s" % (t, w.get(t, "user_id=%d" % u["id"]), " ORDER BY parent_id IS NOT NULL" if t == "domains" else "")) for t in TABLES}


def create(u, kind, log=print):
    dst = "%s/%s" % (BACKUP_DIR, u["username"]); os.makedirs(dst, 0o700, exist_ok=True)
    name = "%s-%s.tar" % (u["username"], time.strftime("%Y%m%d-%H%M%S")); out = dst + "/" + name
    with tempfile.TemporaryDirectory(dir=BACKUP_DIR, prefix=".work-") as t:
        log("Saving settings"); R = rows_of(u); files = {}
        for d in R["domains"]:
            for k, p in (("dkim", "%s/%s.%s.key" % (mail.DKIM, d["name"], mail.SELECTOR)), ("crt", "%s/custom/%s.crt" % (SSL_DIR, d["name"])), ("key", "%s/custom/%s.key" % (SSL_DIR, d["name"]))):
                if os.path.exists(p): files[k + ":" + d["name"]] = open(p).read()
        hashes = {x["name"]: data.my("SELECT authentication_string FROM mysql.user WHERE User=%s AND Host='localhost';" % data.lit(x["name"])).strip() for x in R["dbusers"] if x["engine"] == "mysql"}
        pk = q1("SELECT name,limits FROM packages WHERE id=?", u["package_id"]) if u["package_id"] else None
        meta = {"format": 1, "version": VERSION, "ip": setting("ip"), "user": {k: v for k, v in u.items() if k not in ("id", "uid", "owner_id", "package_id")}, "package": pk, "rows": R, "files": files, "dbhash": hashes, "cron": run(["crontab", "-u", u["username"], "-l"], check=False).stdout}
        write_if_changed(t + "/meta.json", json.dumps(meta), 0o600)
        for d in R["databases"]:
            log("Saving database " + d["name"]); cmd = ["mariadb-dump", "--no-defaults", "-u", "root", "--single-transaction", "--routines", "--triggers", "--events", "--hex-blob", d["name"]] if d["engine"] == "mysql" else ["runuser", "-u", "postgres", "--", "pg_dump", "--no-owner", d["name"]]
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, cwd="/")
            with gzip.open("%s/db-%s-%s.sql.gz" % (t, d["engine"], d["name"]), "wb", 6) as g: shutil.copyfileobj(p.stdout, g, 1 << 20)
            need(p.wait() == 0, "Could not save database " + d["name"])
        log("Saving files and email")
        with open(t + "/home.tar.gz", "wb") as f:   # read as the account itself, so nothing outside its reach can be captured
            p = subprocess.run(["tar", "-cz", "--exclude=./.trash", "--exclude=./tmp/*", "--ignore-failed-read", "--warning=no-file-changed", "-C", home(u), "."], stdout=f, stderr=subprocess.PIPE, user=u["uid"], group=u["uid"], extra_groups=[], cwd="/")
        need(p.returncode < 2, "Could not save files: " + p.stderr.decode("utf-8", "replace")[-300:])
        with tarfile.open(out + ".part", "w") as tf:
            for n in ["meta.json"] + sorted(x for x in os.listdir(t) if x != "meta.json"): tf.add(t + "/" + n, n)
    os.chmod(out + ".part", 0o600); os.replace(out + ".part", out); size = os.path.getsize(out)
    ex("INSERT INTO backups(user_id,username,file,size,ts,kind) VALUES(?,?,?,?,?,?)", u["id"], u["username"], out, size, int(time.time()), kind)
    log("Backup finished: %s (%.1f MB)" % (name, size / 1048576)); return out


def nightly(log):
    keep, remote = int(setting("backup_keep", "7")), setting("backup_remote"); bad = 0
    for u in q("SELECT * FROM users WHERE uid IS NOT NULL ORDER BY username"):
        try:
            log("== " + u["username"]); create(u, "nightly", log)
            for b in q("SELECT * FROM backups WHERE username=? AND kind='nightly' ORDER BY ts DESC LIMIT -1 OFFSET ?", u["username"], keep): remove(b)
        except Exception as e: bad += 1; log("FAILED: %s" % e)
    if remote: log("Copying to " + remote); run_logged(["rclone", "--config", ETC + "/rclone.conf", "sync", BACKUP_DIR, remote, "--exclude", ".work-*/**", "--exclude", "*.part"], log, 6 * 3600)
    need(not bad, "%d account(s) could not be backed up" % bad)


def remove(b):
    if os.path.exists(b["file"]): os.unlink(b["file"])
    ex("DELETE FROM backups WHERE id=?", b["id"])


def load_db(u, engine, name, path, log):
    log("Restoring database " + name)
    if engine == "pgsql":
        with gzip.open(path, "rt", errors="surrogateescape") as g: sql = g.read()
        r = q1("SELECT u.name FROM dbgrants g JOIN dbusers u ON u.id=g.dbuser_id JOIN databases d ON d.id=g.db_id WHERE d.name=? AND d.engine='pgsql'", name)
        data.pg('DROP DATABASE IF EXISTS "%s" WITH (FORCE); CREATE DATABASE "%s"; REVOKE ALL ON DATABASE "%s" FROM PUBLIC;' % (name, name, name))
        # Load without superuser rights: a dump is account-controlled data
        role = r["name"] if r else None
        need(role, "Database %s has no user to restore as" % name)
        data.pg('GRANT ALL ON DATABASE "{0}" TO "{1}";\n\\c "{0}"\nGRANT ALL ON SCHEMA public TO "{1}";'.format(name, role)); pw = gen_pw(30); tmp = "hdrestore_" + gen_pw(8).lower()
        data.pg('CREATE ROLE "%s" LOGIN PASSWORD %s IN ROLE "%s";' % (tmp, data.pglit(pw), role))
        try: run(["psql", "-X", "-q", "-h", "127.0.0.1", "-U", tmp, name], input='SET ROLE "%s";\n' % role + sql, env={"PGPASSWORD": pw}, timeout=3600, check=False)
        finally: data.pg('DROP ROLE "%s";' % tmp)
        return
    pw, tmp = gen_pw(32), "hdr_" + gen_pw(10).lower(); at = data.lit(tmp) + "@'localhost'"
    data.my("DROP DATABASE IF EXISTS `{0}`; CREATE DATABASE `{0}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci; CREATE USER {1} IDENTIFIED BY {2}; GRANT ALL ON `{3}`.* TO {1};".format(name, at, data.lit(pw), name.replace("_", "\\_")))
    try:   # restore with rights to this one database only: a dump is account-controlled data
        p = subprocess.Popen(["mariadb", "--no-defaults", "-u", tmp, "--default-character-set=utf8mb4", name], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env={"PATH": "/usr/bin:/bin", "MYSQL_PWD": pw}, cwd="/")
        rx = re.compile(rb"DEFINER=`[^`]*`@`[^`]*`")
        try:
            with gzip.open(path, "rb") as g:
                for l in g: p.stdin.write(rx.sub(b"", l) if l[:3] in (b"/*!", b"CRE") else l)
            p.stdin.close()
        except BrokenPipeError: pass
        err = p.stderr.read().decode("utf-8", "replace"); need(p.wait() == 0, "Database %s: %s" % (name, err[-300:]))
    finally: data.my("DROP USER IF EXISTS %s;" % at)


def recreate(ctx, meta, actor):
    """Rebuild a deleted (or moved) account from its backup metadata."""
    m = meta["user"]; name = v_username(m["username"]); R = meta["rows"]; ids = {}
    need(not q1("SELECT 1 FROM users WHERE username=?", name), "That account already exists")
    for d in R["domains"]:
        need(not q1("SELECT 1 FROM domains WHERE name=?", v_domain(d["name"])), "%s is already hosted here" % d["name"])
    pk = None
    if meta["package"]:
        r = q1("SELECT id FROM packages WHERE name=?", meta["package"]["name"]); pk = r["id"] if r else ex("INSERT INTO packages(name,limits) VALUES(?,?)", meta["package"]["name"], meta["package"]["limits"])
    uid = accounts.create_system_user(ctx, name, m["shell"])
    if m["syspw"]: run(["chpasswd", "-e"], input="%s:%s\n" % (name, m["syspw"]))
    id = ex("INSERT INTO users(username,role,email,pw,syspw,uid,package_id,shell,totp,totp_on,prefs,created,reseller_accounts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", name, m["role"] if m["role"] in ("user", "reseller") else "user", m["email"], m["pw"], m["syspw"], uid, pk, m["shell"], m["totp"], m["totp_on"], m["prefs"], int(time.time()), m.get("reseller_accounts", 0))
    for t in TABLES:
        cols = [c["name"] for c in q("SELECT name FROM pragma_table_info(?)", t)]
        for r in R.get(t, []):
            old = r.pop("id", None); r = {k: v for k, v in r.items() if k in cols}
            if "user_id" in r: r["user_id"] = id
            for k, ref in REFS.items():
                if r.get(k): r[k] = ids.get((ref, r[k]))
            if t == "dns": r["value"] = r["value"].replace(meta["ip"], setting("ip")) if r["type"] in ("A", "TXT") else r["value"]
            if t == "apps" and q1("SELECT 1 FROM apps WHERE port=?", r["port"]): used = {x["port"] for x in q("SELECT port FROM apps")}; r["port"] = next(p for p in range(20000, 30000) if p not in used)
            ids[t, old] = ex("INSERT INTO %s(%s) VALUES(%s)" % (t, ",".join(r), ",".join("?" * len(r))), *r.values())
    for k, v in meta["files"].items():
        kind, _, dom = k.partition(":"); v_domain(dom)
        if kind == "dkim":
            import pwd
            w = pwd.getpwnam("_rspamd"); write_if_changed("%s/%s.%s.key" % (mail.DKIM, dom, mail.SELECTOR), v, 0o600, w.pw_uid, w.pw_gid)
        else: write_if_changed("%s/custom/%s.%s" % (SSL_DIR, dom, "crt" if kind == "crt" else "key"), v, 0o644 if kind == "crt" else 0o600)
    u = q1("SELECT * FROM users WHERE id=?", id); c2 = Ctx(user=u); hs = data.hosts(id)
    for x in q("SELECT * FROM dbusers WHERE user_id=?", id):
        need(x["name"].startswith(name + "_") and re.fullmatch(r"[a-z0-9_]+", x["name"]), "Bad database user in backup")
        if x["engine"] == "mysql":
            h = meta["dbhash"].get(x["name"], ""); need(re.fullmatch(r"\*[0-9A-F]{40}", h), "Bad password hash in backup")
            for hh in hs: data.my("CREATE USER %s@%s IDENTIFIED BY PASSWORD %s;" % (data.lit(x["name"]), data.lit(hh), data.lit(h))); ctx.on_fail(lambda n=x["name"], hh=hh: data.my("DROP USER IF EXISTS %s@%s;" % (data.lit(n), data.lit(hh))))
        elif data.has_pg(): data.pg('CREATE ROLE "%s" LOGIN PASSWORD %s;' % (x["name"], data.pglit(gen_pw())))
    for x in q("SELECT * FROM databases WHERE user_id=?", id):
        need(x["name"].startswith(name + "_") and re.fullmatch(r"[a-z0-9_]+", x["name"]), "Bad database in backup")
        if x["engine"] == "mysql": data.my("CREATE DATABASE IF NOT EXISTS `%s` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;" % x["name"])
        elif data.has_pg(): data.pg('CREATE DATABASE "%s";' % x["name"])
    for g in q("SELECT g.* FROM dbgrants g JOIN databases d ON d.id=g.db_id WHERE d.user_id=?", id): data.grant(c2, g["db_id"], g["dbuser_id"], g["privs"] if g["privs"] == "ALL" else g["privs"].split(","))
    accounts.apply_quota(u); ctx.touch(*SYNC_ORDER); return u


def restore(path, what, log, user=None):
    with tempfile.TemporaryDirectory(dir=BACKUP_DIR, prefix=".work-") as t:
        log("Reading backup")
        with tarfile.open(path, "r:") as tf:
            for m in tf:
                if m.isfile() and re.fullmatch(r"meta\.json|home\.tar\.gz|db-(mysql|pgsql)-[a-z0-9_]+\.sql\.gz", m.name): tf.extract(m, t, filter="data")
        need(os.path.exists(t + "/meta.json"), "That is not a FreePanel backup"); meta = json.load(open(t + "/meta.json")); name = v_username(meta["user"]["username"])
        need(not user or user["username"] == name, "That backup belongs to another account"); u = q1("SELECT * FROM users WHERE username=?", name)
        if not u: log("Recreating account " + name); u = transact(Ctx(), lambda c: recreate(c, meta, None)); what = ["files", "databases"]; new = True
        else: new = False
        if "files" in what:
            log("Restoring files and email")
            with open(t + "/home.tar.gz", "rb") as f: p = subprocess.run(["tar", "-xz", "-C", home(u), "--no-same-owner"], stdin=f, stderr=subprocess.PIPE, user=u["uid"], group=u["uid"], extra_groups=[], cwd="/")
            need(p.returncode == 0, "Some files could not be restored: " + p.stderr.decode("utf-8", "replace")[-300:])
        if "databases" in what:
            for f in sorted(os.listdir(t)):
                m = re.fullmatch(r"db-(mysql|pgsql)-([a-z0-9_]+)\.sql\.gz", f)
                if not m: continue
                if q1("SELECT 1 FROM databases WHERE user_id=? AND engine=? AND name=?", u["id"], m[1], m[2]): load_db(u, m[1], m[2], t + "/" + f, log)
                else: log("Skipped %s: create that database first, then restore again" % m[2])
        if new and meta.get("cron"): run(["crontab", "-u", name, "-"], input=meta["cron"])
        log("Restore finished.")


# ---------------------------------------------------------------- API
@api("backup.list")
def backup_list(ctx): return [dict(b, file=os.path.basename(b["file"])) for b in q("SELECT * FROM backups WHERE username=? ORDER BY ts DESC", ctx.user["username"])]


def owned(ctx, id):
    b = q1("SELECT * FROM backups WHERE id=? AND username=?", id, ctx.user["username"]); need(b, "Not found", 404); return b


@api("backup.create", audit=True)
def backup_create(ctx):
    u = ctx.user; need(q1("SELECT count(*) n FROM backups WHERE username=? AND kind='manual'", u["username"])["n"] < 5, "Delete an older manual backup first (limit 5)")
    return start_job(u["id"], "Back up " + u["username"], lambda log: create(u, "manual", log))


@api("backup.restore", audit=True)
def backup_restore(ctx, id, what):
    b, u = owned(ctx, id), ctx.user; need(what and all(w in ("files", "databases") for w in what), "Choose what to restore")
    return start_job(u["id"], "Restore " + os.path.basename(b["file"]), lambda log: restore(b["file"], what, log, u))


@api("backup.delete", audit=True)
def backup_delete(ctx, id):
    b = owned(ctx, id); need(b["kind"] == "manual", "Nightly backups are managed by your provider"); remove(b)


@api("backup.download", raw=True, audit=True)
def backup_download(ctx, req, rfile, wfile):
    b = owned(ctx, req["args"].get("id"))
    with open(b["file"], "rb") as f: stream(wfile, os.path.basename(b["file"]), "application/x-tar", iter(lambda: f.read(1 << 20), b""), b["size"])


@api("admin.backups", role="admin")
def admin_backups(ctx):
    known = {b["file"] for b in q("SELECT file FROM backups")}
    for n in os.listdir(BACKUP_DIR):       # adopt archives copied in from another server
        for f in (os.listdir(BACKUP_DIR + "/" + n) if os.path.isdir(BACKUP_DIR + "/" + n) and not n.startswith(".") else []):
            p = "%s/%s/%s" % (BACKUP_DIR, n, f); st = os.stat(p)
            if p not in known and f.endswith(".tar"): ex("INSERT INTO backups(username,file,size,ts,kind) VALUES(?,?,?,?,?)", n, p, st.st_size, int(st.st_mtime), "imported")
    return {"backups": q("SELECT b.*, EXISTS(SELECT 1 FROM users u WHERE u.username=b.username) live FROM backups b ORDER BY ts DESC LIMIT 1000"), "dir": BACKUP_DIR, "free": shutil.disk_usage(BACKUP_DIR).free}


@api("admin.backup_now", role="admin", audit=True)
def admin_backup_now(ctx, id=None):
    if id: u = accounts.managed(ctx, id); return start_job(ctx.user["id"], "Back up " + u["username"], lambda log: create(u, "manual", log))
    return start_job(ctx.user["id"], "Back up all accounts", nightly)


@api("admin.backup_restore", role="admin", audit=True)
def admin_backup_restore(ctx, id, what=("files", "databases")):
    b = q1("SELECT * FROM backups WHERE id=?", id); need(b and os.path.exists(b["file"]), "That backup file is missing", 404)
    return start_job(ctx.user["id"], "Restore " + os.path.basename(b["file"]), lambda log: restore(b["file"], list(what), log))


@api("admin.backup_delete", role="admin", audit=True)
def admin_backup_delete(ctx, id):
    b = q1("SELECT * FROM backups WHERE id=?", id); need(b, "Not found", 404); remove(b)
