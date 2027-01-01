"""Full-account backups, restores, nightly schedule and off-site copies."""
import gzip, json, os, re, shutil, subprocess, tarfile, tempfile, threading, time
from .core import *
from . import accounts, data, mail
from .system import stream

TABLES = ["domains", "redirects", "dns", "mailboxes", "filters", "forwarders", "lists", "databases", "dbusers", "dbgrants", "dbhosts", "ftp", "apps", "repos", "ipblocks", "installs", "stagings"]
REFS = {"domain_id": "domains", "parent_id": "domains", "staging_id": "domains", "mailbox_id": "mailboxes", "db_id": "databases", "dbuser_id": "dbusers"}


def rows_of(u):
    d = "(SELECT id FROM domains WHERE user_id=%d)" % u["id"]
    w = {"redirects": "domain_id IN " + d, "dns": "domain_id IN " + d, "mailboxes": "domain_id IN " + d, "forwarders": "domain_id IN " + d, "lists": "domain_id IN " + d, "filters": "mailbox_id IN (SELECT id FROM mailboxes WHERE domain_id IN %s)" % d,
         "dbgrants": "db_id IN (SELECT id FROM databases WHERE user_id=%d)" % u["id"]}
    return {t: q("SELECT * FROM %s WHERE %s%s" % (t, w.get(t, "user_id=%d" % u["id"]), " ORDER BY parent_id IS NOT NULL" if t == "domains" else "")) for t in TABLES}


# ---------------------------------------------------------------- storage
# Each account has a restic repository, which keeps identical data only once. So a backup is complete, yet takes only the space of what changed.
# Its key sits beside it: the folder is all that is needed to restore the account on another server.
_locks = {}


def lock(name):
    with LOCK: return _locks.setdefault(name, threading.RLock())


def repo(name): return "%s/%s/repo" % (BACKUP_DIR, name)


def restic(name, *args): return ["restic", "-r", repo(name), "--password-file", "%s/%s/key.txt" % (BACKUP_DIR, name), "--no-cache"] + list(args)


def open_repo(name):
    if os.path.exists(repo(name) + "/config"): run(restic(name, "unlock"), check=False); return     # locks left by a crash; ours is held
    write_if_changed("%s/%s/key.txt" % (BACKUP_DIR, name), gen_pw(40) + "\n", 0o600); run(restic(name, "init", "--repository-version", "2"))


def store(name, tag, part, cmd=None, data=None, **kw):
    """Save one stream (a command's output, or bytes) as a part of a backup. Returns [snapshot, size, newly stored bytes]."""
    with tempfile.TemporaryFile() as e1, tempfile.TemporaryFile() as e2:
        src = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=e1, stdin=subprocess.DEVNULL, cwd="/", **kw) if cmd else None
        dst = subprocess.Popen(restic(name, "backup", "--json", "--host", "freepanel", "--tag", tag, "--stdin", "--stdin-filename", part), stdin=src.stdout if src else subprocess.PIPE, stdout=subprocess.PIPE, stderr=e2, cwd="/", env=ENV)
        if src: src.stdout.close()
        out = dst.communicate(data)[0]; said = lambda f: (f.seek(0), f.read().decode("utf-8", "replace")[-300:])[1]
        need(dst.returncode == 0, "Could not store the backup: " + said(e2))
        r = next(x for x in map(json.loads, reversed(out.splitlines())) if x.get("message_type") == "summary")
        ok = not src or src.wait() == 0 or (cmd[0] == "tar" and src.returncode == 1)     # 1: a file changed while it was read
        if not ok: run(restic(name, "forget", r["snapshot_id"]), check=False); raise PanelError("Could not read the account's data: " + said(e1))
    return [r["snapshot_id"], r["total_bytes_processed"], r.get("data_added_packed", r["data_added"])]


ENV = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "GOMAXPROCS": "2"}


def skipped(u): return json.loads(u["prefs"] or "{}").get("backup_skip", [])


def create(u, kind, log=print):
    name = u["username"]; os.makedirs("%s/%s" % (BACKUP_DIR, name), 0o700, exist_ok=True); parts = {}
    with lock(name):
        open_repo(name); u = q1("SELECT * FROM users WHERE id=?", u["id"]); label = "%s-%s" % (name, time.strftime("%Y%m%d-%H%M%S"))
        while q1("SELECT 1 FROM backups WHERE file LIKE '%/'||?", label): time.sleep(1); label = "%s-%s" % (name, time.strftime("%Y%m%d-%H%M%S"))
        try:
            need(u, "That account no longer exists"); log("Saving settings"); R = rows_of(u); files = {}
            for d in R["domains"]:
                for k, p in (("dkim", "%s/%s.%s.key" % (mail.DKIM, d["name"], mail.SELECTOR)), ("crt", "%s/custom/%s.crt" % (SSL_DIR, d["name"])), ("key", "%s/custom/%s.key" % (SSL_DIR, d["name"]))):
                    if os.path.exists(p): files[k + ":" + d["name"]] = open(p).read()
            hashes = {x["name"]: data.my("SELECT authentication_string FROM mysql.user WHERE User=%s AND Host='localhost';" % data.lit(x["name"])).strip() for x in R["dbusers"] if x["engine"] == "mysql"}
            pk = q1("SELECT name,limits FROM packages WHERE id=?", u["package_id"]) if u["package_id"] else None
            meta = {"format": 2, "version": VERSION, "ip": setting("ip"), "label": label, "kind": kind, "ts": int(time.time()), "user": {k: v for k, v in u.items() if k not in ("id", "uid", "owner_id", "package_id")}, "package": pk, "rows": R, "files": files, "dbhash": hashes, "cron": run(["crontab", "-u", name, "-l"], check=False).stdout}
            parts["meta.json"] = store(name, label, "meta.json", data=json.dumps(meta).encode())
            for d in R["databases"]:
                log("Saving database " + d["name"]); part = "db-%s-%s.sql" % (d["engine"], d["name"])
                parts[part] = store(name, label, part, ["mariadb-dump", "--no-defaults", "-u", "root", "--single-transaction", "--skip-dump-date", "--routines", "--triggers", "--events", "--hex-blob", d["name"]] if d["engine"] == "mysql" else ["runuser", "-u", "postgres", "--", "pg_dump", "--no-owner", d["name"]])
            log("Saving files and email"); skip = skipped(u)
            if skip: log("Leaving out: " + ", ".join(skip))
            # read as the account itself, so nothing outside its reach can be captured
            parts["home.tar"] = store(name, label, "home.tar", ["tar", "-c", "--sort=name", "--exclude=./.trash", "--exclude=./tmp/*", "--anchored", "--no-wildcards"] + ["--exclude=./" + x for x in skip] + ["--ignore-failed-read", "--warning=no-file-changed", "-C", home(u), "."], user=u["uid"], group=u["uid"], extra_groups=[])
        except BaseException:
            if parts: run(restic(name, "forget", *[p[0] for p in parts.values()]), check=False)
            raise
        size, added = (sum(p[n] for p in parts.values()) for n in (1, 2))
        id = ex("INSERT INTO backups(user_id,username,file,size,ts,kind,added,parts) VALUES(?,?,?,?,?,?,?,?)", u["id"], name, repo(name) + "/" + label, size, meta["ts"], kind, added, json.dumps({k: p[:2] for k, p in parts.items()}))
    log("Backup finished: %s (%.1f MB, of which %.1f MB is new)" % (label, size / 1048576, added / 1048576)); return id


def dump(b, part):
    """Open one part of a stored backup for reading."""
    return subprocess.Popen(restic(b["username"], "dump", "--no-lock", parts_of(b)[part][0], "/" + part), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, cwd="/", env=ENV)


def parts_of(b): return json.loads(b["parts"] or "null") if b.get("parts") else None


def adopt(name):
    """List backups found in a repository that was copied here from another server."""
    if not os.path.exists(repo(name) + "/config") or not os.path.exists("%s/%s/key.txt" % (BACKUP_DIR, name)): return
    known = {p[0] for b in q("SELECT parts FROM backups WHERE username=? AND parts IS NOT NULL", name) for p in json.loads(b["parts"]).values()}
    if set(os.listdir(repo(name) + "/snapshots")) <= known: return
    if not lock(name).acquire(blocking=False): return     # a backup is being written right now
    try:
        known = {p[0] for b in q("SELECT parts FROM backups WHERE username=? AND parts IS NOT NULL", name) for p in json.loads(b["parts"]).values()}; sets = {}
        for s in json.loads(run(restic(name, "snapshots", "--no-lock", "--json"), timeout=300).stdout or "[]"):
            if s["id"] not in known and s.get("tags"): sets.setdefault(s["tags"][0], {})[s["paths"][0].lstrip("/")] = s["id"]
        for label, ids in sets.items():
            if not {"meta.json", "home.tar"} <= set(ids) or not re.fullmatch(name + r"-\d{8}-\d{6}", label): continue
            if q1("SELECT 1 FROM backups WHERE file=?", repo(name) + "/" + label): continue
            parts = {}
            for part, id in ids.items():
                parts[part] = [id, next(x["size"] for x in map(json.loads, run(restic(name, "ls", "--no-lock", "--json", id), timeout=300).stdout.splitlines()) if x.get("type") == "file")]
            ex("INSERT INTO backups(username,file,size,ts,kind,parts) VALUES(?,?,?,?,'imported',?)", name, repo(name) + "/" + label, sum(p[1] for p in parts.values()), int(time.mktime(time.strptime(label[-15:], "%Y%m%d-%H%M%S"))), json.dumps(parts))
    finally: lock(name).release()


def tidy(name, check=False):
    """Give back the space of deleted backups, and now and then make sure what is stored can be read."""
    if not os.path.exists(repo(name) + "/config"): return
    with lock(name):
        run(restic(name, "unlock"), check=False); run(restic(name, "prune"), timeout=6 * 3600)
        if check: run(restic(name, "check"), timeout=6 * 3600)


def nightly(log):
    keep, remote = int(setting("backup_keep", "7")), setting("backup_remote"); bad = 0
    for u in q("SELECT * FROM users WHERE uid IS NOT NULL ORDER BY username"):
        try:
            log("== " + u["username"]); create(u, "nightly", log)
            for b in q("SELECT * FROM backups WHERE username=? AND kind='nightly' ORDER BY ts DESC LIMIT -1 OFFSET ?", u["username"], keep): remove(b)
            tidy(u["username"], check=time.localtime().tm_wday == 6)
        except Exception as e: bad += 1; log("FAILED: %s" % e)
    if remote: log("Copying to " + remote); run_logged(["rclone", "--config", ETC + "/rclone.conf", "sync", BACKUP_DIR, remote, "--exclude", ".work-*/**", "--exclude", "*.part", "--exclude", "*/repo/locks/**"], log, 6 * 3600)
    need(not bad, "%d account(s) could not be backed up" % bad)


def remove(b):
    if p := parts_of(b):
        with lock(b["username"]):
            have = [x[0] for x in p.values() if os.path.exists("%s/snapshots/%s" % (repo(b["username"]), x[0]))]
            if have: run(restic(b["username"], "unlock"), check=False); run(restic(b["username"], "forget", *have))
    elif os.path.exists(b["file"]): os.unlink(b["file"])
    ex("DELETE FROM backups WHERE id=?", b["id"])


def delete(b):
    """Remove one backup on request, then free its space in the background."""
    remove(b)
    if b.get("parts"):
        def later():
            try: tidy(b["username"])
            except Exception as e: print("backup tidy:", e, flush=True)
            finally: close_db()
        threading.Thread(target=later, daemon=True).start()


def load_db(u, engine, name, path, log, foreign=False):
    # Database clients obey commands inside a dump, such as \! to start a program, so they never run as root here
    who = dict(user=u["uid"], group=u["uid"], extra_groups=[], cwd="/"); opened = gzip.open if path.endswith(".gz") else open
    log("Restoring database " + name)
    if engine == "pgsql":
        r = q1("SELECT u.name FROM dbgrants g JOIN dbusers u ON u.id=g.dbuser_id JOIN databases d ON d.id=g.db_id WHERE d.name=? AND d.engine='pgsql'", name)
        data.pg('DROP DATABASE IF EXISTS "%s" WITH (FORCE); CREATE DATABASE "%s"; REVOKE ALL ON DATABASE "%s" FROM PUBLIC;' % (name, name, name))
        # Load without superuser rights: a dump is account-controlled data
        role = r["name"] if r else None
        need(role, "Database %s has no user to restore as" % name)
        data.pg('GRANT ALL ON DATABASE "{0}" TO "{1}";\n\\c "{0}"\nGRANT ALL ON SCHEMA public TO "{1}";'.format(name, role)); pw = gen_pw(30); tmp = "hdrestore_" + gen_pw(8).lower()
        data.pg('CREATE ROLE "%s" LOGIN PASSWORD %s IN ROLE "%s";' % (tmp, data.pglit(pw), role))
        try:
            with opened(path, "rb") as g, tempfile.TemporaryFile() as errs:
                head = g.read(262); g.seek(0); conv = None; env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "PGPASSWORD": pw}
                p = subprocess.Popen(["psql", "-X", "-q", "-h", "127.0.0.1", "-U", tmp, name], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=errs, env=env, **who)
                try:
                    p.stdin.write(('SET ROLE "%s";\n' % role).encode())
                    if head[:5] == b"PGDMP" or head[257:262] == b"ustar":      # PostgreSQL's own archive formats
                        p.stdin.flush(); conv = subprocess.Popen(["pg_restore", "--no-owner", "--no-acl", "-f", "-"], stdin=subprocess.PIPE, stdout=p.stdin, stderr=errs, env=env, **who)
                    shutil.copyfileobj(g, (conv or p).stdin, 1 << 20)
                except BrokenPipeError: pass
                for c in (conv, p):
                    if c:
                        try: c.stdin.close()
                        except BrokenPipeError: pass
                        c.wait()
                errs.seek(0); bad = [l for l in errs.read(1 << 20).decode("utf-8", "replace").splitlines() if re.search(r"ERROR|FATAL|error:", l) and not re.search(r'role "[^"]*" does not exist|must be (owner|able|member)|permission denied to set|already exists', l)]
            need(not (foreign and bad), "Database %s was not copied completely: %s" % (name, " ".join(bad)[:300]))
        finally: data.pg('DROP ROLE "%s";' % tmp)
        return
    pw, tmp = gen_pw(32), "hdr_" + gen_pw(10).lower(); at = data.lit(tmp) + "@'localhost'"
    data.my("DROP DATABASE IF EXISTS `{0}`; CREATE DATABASE `{0}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci; CREATE USER {1} IDENTIFIED BY {2}; GRANT ALL ON `{3}`.* TO {1};".format(name, at, data.lit(pw), name.replace("_", "\\_")))
    try:   # restore with rights to this one database only: a dump is account-controlled data
        p = subprocess.Popen(["mariadb", "--no-defaults", "-u", tmp, "--default-character-set=utf8mb4", name], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env={"PATH": "/usr/bin:/bin", "MYSQL_PWD": pw}, **who)
        rx = re.compile(rb"DEFINER=`[^`]*`@`[^`]*`")
        try:
            if foreign: p.stdin.write(b"SET SESSION sql_mode='';\n")      # old versions allowed dates such as 0000-00-00
            with opened(path, "rb") as g:
                for l in g:
                    if foreign and l[:1] in b") " and l[:1]: l = re.sub(rb"^\)(.*?) TYPE=(\w+)", rb")\1 ENGINE=\2", re.sub(rb"^(\s+`[^`]+` timestamp)\((8|10|12|14)\)", rb"\1", l))      # MySQL 4
                    if foreign and l[:6] != b"INSERT": l = re.sub(rb"utf8mb4_(0900_\w+|uca1400_\w+)", b"utf8mb4_unicode_ci", l)      # sorting rules only other database versions have
                    p.stdin.write(rx.sub(b"", l) if l[:3] in (b"/*!", b"CRE") else l)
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
    own = m.get("ip") or ""; r = q1("SELECT * FROM ips WHERE ip=? AND node=?", own, setting("ip")); at = own if r and (r["shared"] or not q1("SELECT 1 FROM users WHERE ip=?", own)) else ""
    moved = {own: at or setting("ip"), meta["ip"]: setting("ip")}
    uid = accounts.create_system_user(ctx, name, m["shell"])
    if m["syspw"]: run(["chpasswd", "-e"], input="%s:%s\n" % (name, m["syspw"]))
    id = ex("INSERT INTO users(username,role,email,pw,syspw,uid,package_id,shell,totp,totp_on,prefs,created,reseller_accounts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", name, m["role"] if m["role"] in ("user", "reseller") else "user", m["email"], m["pw"], m["syspw"], uid, pk, m["shell"], m["totp"], m["totp_on"], m["prefs"], int(time.time()), m.get("reseller_accounts", 0)); ex("UPDATE users SET ip=? WHERE id=?", at, id)
    for t in TABLES:
        cols = [c["name"] for c in q("SELECT name FROM pragma_table_info(?)", t)]
        for r in R.get(t, []):
            old = r.pop("id", None); r = {k: v for k, v in r.items() if k in cols}
            if "user_id" in r: r["user_id"] = id
            for k, ref in REFS.items():
                if r.get(k): r[k] = ids.get((ref, r[k]))
            if t == "dns": r["value"] = moved.get(r["value"], r["value"]) if r["type"] == "A" else r["value"].replace(meta["ip"], setting("ip")) if r["type"] == "TXT" else r["value"]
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
        need(data.keeps_name(name, x["name"]) or x["engine"] == "pgsql" and re.fullmatch(name + r"_[a-z0-9_]+", x["name"]), "Bad database user in backup")
        if x["engine"] == "mysql":
            h = meta["dbhash"].get(x["name"], ""); need(re.fullmatch(r"\*[0-9A-F]{40}", h), "Bad password hash in backup")
            for hh in hs: data.my("CREATE USER %s@%s IDENTIFIED BY PASSWORD %s;" % (data.lit(x["name"]), data.lit(hh), data.lit(h))); ctx.on_fail(lambda n=x["name"], hh=hh: data.my("DROP USER IF EXISTS %s@%s;" % (data.lit(n), data.lit(hh))))
        elif data.has_pg(): data.pg('CREATE ROLE "%s" LOGIN PASSWORD %s;' % (x["name"], data.pglit(gen_pw())))
    for x in q("SELECT * FROM databases WHERE user_id=?", id):
        need(data.keeps_name(name, x["name"]) or x["engine"] == "pgsql" and re.fullmatch(name + r"_[a-z0-9_]+", x["name"]), "Bad database in backup")
        if x["engine"] == "mysql": data.my("CREATE DATABASE IF NOT EXISTS `%s` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;" % x["name"])
        elif data.has_pg(): data.pg('CREATE DATABASE "%s";' % x["name"])
    for g in q("SELECT g.* FROM dbgrants g JOIN databases d ON d.id=g.db_id WHERE d.user_id=?", id): data.grant(c2, g["db_id"], g["dbuser_id"], g["privs"] if g["privs"] == "ALL" else g["privs"].split(","))
    accounts.apply_quota(u); ctx.touch(*SYNC_ORDER); return u


def restore(b, what, log, user=None):
    path, stored = b["file"], parts_of(b)
    with tempfile.TemporaryDirectory(dir=BACKUP_DIR, prefix=".work-") as t:
        log("Reading backup")
        if stored:
            need(os.path.isdir(repo(b["username"])), "That backup is missing", 404)
            for n in stored:
                if n == "home.tar" or not re.fullmatch(r"meta\.json|db-(mysql|pgsql)-[a-z0-9_]+\.sql", n): continue
                with open(t + "/" + n, "wb") as f: p = dump(b, n); shutil.copyfileobj(p.stdout, f, 1 << 20)
                need(p.wait() == 0, "That backup is damaged: %s could not be read" % n)
        else:
            with tarfile.open(path, "r:*") as tf:
                for m in tf:
                    if m.isfile() and re.fullmatch(r"meta\.json|home\.tar(\.gz)?|db-(mysql|pgsql)-[a-z0-9_]+\.sql(\.gz)?", m.name): tf.extract(m, t, filter="data")
        need(os.path.exists(t + "/meta.json"), "That is not a FreePanel backup"); meta = json.load(open(t + "/meta.json")); name = v_username(meta["user"]["username"])
        need(not user or user["username"] == name, "That backup belongs to another account"); u = q1("SELECT * FROM users WHERE username=?", name)
        if not u: log("Recreating account " + name); u = transact(Ctx(), lambda c: recreate(c, meta, None)); what = ["files", "databases"]; new = True
        else: new = False
        if "files" in what:
            log("Restoring files and email")
            gz = os.path.exists(t + "/home.tar.gz"); src = dump(b, "home.tar") if stored else None; f = src.stdout if src else open(t + ("/home.tar.gz" if gz else "/home.tar"), "rb")
            with f: p = subprocess.run(["tar", "-xz" if gz else "-x", "-C", home(u), "--no-same-owner"], stdin=f, stderr=subprocess.PIPE, user=u["uid"], group=u["uid"], extra_groups=[], cwd="/")
            need(not src or src.wait() == 0, "That backup is damaged: its files could not be read")
            need(p.returncode == 0, "Some files could not be restored: " + p.stderr.decode("utf-8", "replace")[-300:])
        if "databases" in what:
            for f in sorted(os.listdir(t)):
                m = re.fullmatch(r"db-(mysql|pgsql)-([a-z0-9_]+)\.sql(?:\.gz)?", f)
                if not m: continue
                if q1("SELECT 1 FROM databases WHERE user_id=? AND engine=? AND name=?", u["id"], m[1], m[2]): load_db(u, m[1], m[2], t + "/" + f, log)
                else: log("Skipped %s: create that database first, then restore again" % m[2])
        if new and meta.get("cron"): run(["crontab", "-u", name, "-"], input=meta["cron"])
        log("Restore finished.")


# ---------------------------------------------------------------- API
@api("backup.list")
def backup_list(ctx): return {"backups": [dict(b, file=os.path.basename(b["file"]), parts=None) for b in q("SELECT * FROM backups WHERE username=? ORDER BY ts DESC", ctx.user["username"])], "skip": skipped(ctx.user)}


@api("backup.skip", write=True)
def backup_skip(ctx, folders):
    """Choose folders to leave out of backups, one per line."""
    L = list(dict.fromkeys(filter(None, (v_relpath(x) for x in str(folders).splitlines() if x.strip())))); need(len(L) <= 50, "That is more than 50 folders")
    p = json.loads(ctx.user["prefs"] or "{}"); p["backup_skip"] = L; ex("UPDATE users SET prefs=? WHERE id=?", json.dumps(p), ctx.user["id"])


def owned(ctx, id):
    b = q1("SELECT * FROM backups WHERE id=? AND username=?", id, ctx.user["username"]); need(b, "Not found", 404); return b


@api("backup.create", audit=True)
def backup_create(ctx):
    u = ctx.user; need(q1("SELECT count(*) n FROM backups WHERE username=? AND kind='manual'", u["username"])["n"] < 5, "Delete an older manual backup first (limit 5)")
    return start_job(u["id"], "Back up " + u["username"], lambda log: create(u, "manual", log))


@api("backup.restore", audit=True)
def backup_restore(ctx, id, what):
    b, u = owned(ctx, id), ctx.user; need(what and all(w in ("files", "databases") for w in what), "Choose what to restore")
    return start_job(u["id"], "Restore " + os.path.basename(b["file"]), lambda log: restore(b, what, log, u))


@api("backup.delete", audit=True)
def backup_delete(ctx, id):
    b = owned(ctx, id); need(b["kind"] == "manual", "Nightly backups are managed by your provider"); delete(b)


@api("backup.download", raw=True, audit=True)
def backup_download(ctx, req, rfile, wfile):
    b = owned(ctx, req["args"].get("id")); parts = parts_of(b)
    if not parts:
        with open(b["file"], "rb") as f: stream(wfile, os.path.basename(b["file"]), "application/x-tar", iter(lambda: f.read(1 << 20), b""), b["size"])
        return
    stream(wfile, os.path.basename(b["file"]) + ".tar.gz", "application/gzip", [])     # one ordinary archive, which any FreePanel server can restore
    with tarfile.open(fileobj=wfile, mode="w|gz") as tf:
        for n, (_, size) in sorted(parts.items(), key=lambda x: x[0] != "meta.json"):
            p = dump(b, n); i = tarfile.TarInfo(n); i.size, i.mtime, i.mode = size, b["ts"], 0o600
            try: tf.addfile(i, p.stdout)
            finally: p.stdout.close(); p.wait()


@api("admin.backups", role="admin")
def admin_backups(ctx):
    known = {b["file"] for b in q("SELECT file FROM backups")}
    for n in os.listdir(BACKUP_DIR):       # adopt archives copied in from another server
        for f in (os.listdir(BACKUP_DIR + "/" + n) if os.path.isdir(BACKUP_DIR + "/" + n) and not n.startswith(".") else []):
            p = "%s/%s/%s" % (BACKUP_DIR, n, f); st = os.stat(p)
            if p not in known and f.endswith((".tar", ".tar.gz")): ex("INSERT INTO backups(username,file,size,ts,kind) VALUES(?,?,?,?,?)", n, p, st.st_size, int(st.st_mtime), "imported")
        if re.fullmatch(r"[a-z][a-z0-9]{2,15}", n):
            try: adopt(n)
            except PanelError as e: print("backups of %s could not be listed: %s" % (n, e), flush=True)
    return {"backups": q("SELECT b.id,b.username,b.file,b.size,b.added,b.ts,b.kind, EXISTS(SELECT 1 FROM users u WHERE u.username=b.username) live FROM backups b ORDER BY ts DESC LIMIT 1000"), "dir": BACKUP_DIR, "free": shutil.disk_usage(BACKUP_DIR).free}


@api("admin.backup_now", role="admin", audit=True)
def admin_backup_now(ctx, id=None):
    if id: u = accounts.managed(ctx, id); return start_job(ctx.user["id"], "Back up " + u["username"], lambda log: create(u, "manual", log))
    return start_job(ctx.user["id"], "Back up all accounts", nightly)


@api("admin.backup_restore", role="admin", audit=True)
def admin_backup_restore(ctx, id, what=("files", "databases")):
    b = q1("SELECT * FROM backups WHERE id=?", id); need(b and (b["parts"] or os.path.exists(b["file"])), "That backup file is missing", 404)
    return start_job(ctx.user["id"], "Restore " + os.path.basename(b["file"]), lambda log: restore(b, list(what), log))


@api("admin.backup_delete", role="admin", audit=True)
def admin_backup_delete(ctx, id):
    b = q1("SELECT * FROM backups WHERE id=?", id); need(b, "Not found", 404); delete(b)
