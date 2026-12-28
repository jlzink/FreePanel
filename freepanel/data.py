"""Databases (MariaDB, PostgreSQL) and FTP accounts."""
import os, pwd, re, secrets, shutil, time
from .core import *

SSO = "/var/lib/freepanel-sso"


def my(sql, database=None, timeout=120):
    return run(["mariadb", "--no-defaults", "-u", "root", "-N", "-B", "--default-character-set=utf8mb4"] + ([database] if database else []), input=sql, timeout=timeout).stdout


def pg(sql):
    return run(["runuser", "-u", "postgres", "--", "psql", "-X", "-v", "ON_ERROR_STOP=1", "-At"], input=sql).stdout


def lit(s):
    return "'" + s.replace("\\", "\\\\").replace("'", "''") + "'"


def pglit(s):
    need("\\" not in s, "PostgreSQL passwords cannot contain a backslash")
    return "'" + s.replace("'", "''") + "'"


def has_pg():
    return bool(shutil.which("psql")) and os.path.isdir("/etc/postgresql")


PRIVS = ["SELECT", "INSERT", "UPDATE", "DELETE", "CREATE", "DROP", "INDEX", "ALTER", "REFERENCES", "CREATE TEMPORARY TABLES", "LOCK TABLES", "EXECUTE", "CREATE VIEW", "SHOW VIEW", "CREATE ROUTINE", "ALTER ROUTINE", "EVENT", "TRIGGER"]


def hosts(uid):
    return ["localhost"] + [h["host"] for h in q("SELECT host FROM dbhosts WHERE user_id=?", uid)]


def keeps_name(owner, s):
    """Whether an account moved in from another panel can keep a database name without its own prefix: not if it looks like the server's or another account's."""
    if (s + "_").startswith(owner + "_"): return bool(re.fullmatch(r"[a-z][a-z0-9_]{1,62}", s))
    return bool(re.fullmatch(r"[a-z][a-z0-9_]{1,62}", s)) and not re.match(r"(mysql|mariadb|sys|root|information_schema|performance_schema|phpmyadmin|roundcube|debian|test|postgres|freepanel|hdr|hdrestore)(_|$)", s) \
        and not any((s + "_").startswith(r["username"] + "_") for r in q("SELECT username FROM users"))


def v_dbname(ctx, s, what):
    s = v_str(s, what, 48).lower()
    pre = ctx.user["username"] + "_"
    if getattr(ctx, "moving", False) and keeps_name(ctx.user["username"], s): return s
    s = s if s.startswith(pre) else pre + s
    need(re.fullmatch(r"[a-z][a-z0-9_]{1,62}", s) and len(s) > len(pre), what + " may only use letters, digits and underscores")
    return s


@api("db.list")
def db_list(ctx):
    d = q("SELECT * FROM databases WHERE user_id=? ORDER BY name", ctx.user["id"])
    sizes = dict(l.split("\t") for l in my("SELECT table_schema, SUM(data_length+index_length) FROM information_schema.tables WHERE table_schema LIKE %s OR table_schema IN (%s) GROUP BY 1;" % (lit(ctx.user["username"] + "\\_%"), ",".join(lit(d["name"]) for d in q("SELECT name FROM databases WHERE user_id=? AND engine='mysql'", ctx.user["id"])) or "''")).splitlines())
    if any(x["engine"] == "pgsql" for x in d):
        sizes.update({"pg:" + l.split("|")[0]: l.split("|")[1] for l in pg("SELECT datname, pg_database_size(datname) FROM pg_database WHERE NOT datistemplate;").splitlines()})
    for x in d:
        x["size"] = int(float(sizes.get(("pg:" if x["engine"] == "pgsql" else "") + x["name"], 0) or 0))
        x["users"] = q("SELECT u.id,u.name,g.privs FROM dbgrants g JOIN dbusers u ON u.id=g.dbuser_id WHERE g.db_id=?", x["id"])
    return {"databases": d, "users": q("SELECT id,engine,name FROM dbusers WHERE user_id=? ORDER BY name", ctx.user["id"]),
            "hosts": q("SELECT * FROM dbhosts WHERE user_id=?", ctx.user["id"]), "pgsql": has_pg(), "privs": PRIVS, "prefix": ctx.user["username"] + "_"}


def create_db(ctx, name, engine="mysql"):
    v_choice(engine, ("mysql", "pgsql"), "Engine")
    need(engine == "mysql" or has_pg(), "PostgreSQL is not installed on this server")
    name = v_dbname(ctx, name, "Database name")
    check_limit(ctx.user, "databases", q1("SELECT count(*) n FROM databases WHERE user_id=?", ctx.user["id"])["n"]); check_disk(ctx.user)
    need(not q1("SELECT 1 FROM databases WHERE engine=? AND name=?", engine, name), "That database already exists")
    id = ex("INSERT INTO databases(user_id,engine,name) VALUES(?,?,?)", ctx.user["id"], engine, name)
    if engine == "mysql":
        my("CREATE DATABASE `%s` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;" % name); ctx.on_fail(lambda: my("DROP DATABASE IF EXISTS `%s`;" % name))
    else:
        pg('CREATE DATABASE "%s";' % name); ctx.on_fail(lambda: pg('DROP DATABASE IF EXISTS "%s";' % name))
        pg('REVOKE ALL ON DATABASE "%s" FROM PUBLIC;' % name)
    return id, name


def create_dbuser(ctx, name, password, engine="mysql"):
    v_choice(engine, ("mysql", "pgsql"), "Engine"); v_password(password)
    need(engine == "mysql" or has_pg(), "PostgreSQL is not installed on this server")
    name = v_dbname(ctx, name, "Database user")
    need(not q1("SELECT 1 FROM dbusers WHERE engine=? AND name=?", engine, name), "That database user already exists")
    id = ex("INSERT INTO dbusers(user_id,engine,name) VALUES(?,?,?)", ctx.user["id"], engine, name)
    if engine == "mysql":
        for h in hosts(ctx.user["id"]):
            my("CREATE USER %s@%s IDENTIFIED BY %s;" % (lit(name), lit(h), lit(password)))
            ctx.on_fail(lambda h=h: my("DROP USER IF EXISTS %s@%s;" % (lit(name), lit(h))))
    else:
        pg('CREATE ROLE "%s" LOGIN PASSWORD %s;' % (name, pglit(password))); ctx.on_fail(lambda: pg('DROP ROLE IF EXISTS "%s";' % name))
    return id, name


def grant(ctx, db_id, dbuser_id, privs="ALL"):
    d, u = own("databases", db_id, ctx), own("dbusers", dbuser_id, ctx)
    need(d["engine"] == u["engine"], "That user belongs to a different database engine")
    if privs != "ALL":
        need(isinstance(privs, list) and privs and all(p in PRIVS for p in privs), "Choose at least one privilege")
        privs = ",".join(privs)
    ex("INSERT INTO dbgrants VALUES(?,?,?) ON CONFLICT(db_id,dbuser_id) DO UPDATE SET privs=excluded.privs", d["id"], u["id"], privs)
    if d["engine"] == "mysql":
        pat = d["name"].replace("_", "\\_")
        for h in hosts(ctx.user["id"]):
            my("GRANT USAGE ON *.* TO {0}; GRANT ALL ON `{1}`.* TO {0}; REVOKE ALL PRIVILEGES ON `{1}`.* FROM {0}; GRANT {2} ON `{1}`.* TO {0};".format(lit(u["name"]) + "@" + lit(h), pat, privs))
    else:
        pg('GRANT ALL ON DATABASE "{0}" TO "{1}";\n\\c "{0}"\nGRANT ALL ON SCHEMA public TO "{1}";'.format(d["name"], u["name"]))


@api("db.create", write=True)
def db_create(ctx, name, engine="mysql"):
    return {"name": create_db(ctx, name, engine)[1]}


@api("db.user_create", write=True)
def db_user_create(ctx, name, password, engine="mysql"):
    return {"name": create_dbuser(ctx, name, password, engine)[1]}


@api("db.wizard", write=True)
def db_wizard(ctx, name, user, password, engine="mysql"):
    d, n = create_db(ctx, name, engine); u, un = create_dbuser(ctx, user, password, engine)
    grant(ctx, d, u)
    return {"database": n, "user": un, "host": "localhost"}


@api("db.grant", write=True)
def db_grant(ctx, db_id, dbuser_id, privs="ALL"):
    grant(ctx, db_id, dbuser_id, privs)


@api("db.revoke", write=True)
def db_revoke(ctx, db_id, dbuser_id):
    d, u = own("databases", db_id, ctx), own("dbusers", dbuser_id, ctx)
    ex("DELETE FROM dbgrants WHERE db_id=? AND dbuser_id=?", d["id"], u["id"])
    if d["engine"] == "mysql":
        for h in hosts(ctx.user["id"]):
            my("REVOKE ALL PRIVILEGES ON `%s`.* FROM %s@%s;" % (d["name"].replace("_", "\\_"), lit(u["name"]), lit(h)))
    else:
        pg('REVOKE ALL ON DATABASE "%s" FROM "%s";' % (d["name"], u["name"]))


def drop_db(d):
    if d["engine"] == "mysql": my("DROP DATABASE IF EXISTS `%s`;" % d["name"])
    elif has_pg(): pg('DROP DATABASE IF EXISTS "%s" WITH (FORCE);' % d["name"])


def drop_dbuser(u, hs):
    if u["engine"] == "mysql":
        for h in hs: my("DROP USER IF EXISTS %s@%s;" % (lit(u["name"]), lit(h)))
    elif has_pg():
        pg('REASSIGN OWNED BY "{0}" TO postgres; DROP OWNED BY "{0}"; DROP ROLE IF EXISTS "{0}";'.format(u["name"]))


@api("db.delete", write=True)
def db_delete(ctx, id):
    d = own("databases", id, ctx)
    ex("DELETE FROM databases WHERE id=?", d["id"])
    if d["engine"] == "mysql":   # MariaDB keeps grants after a drop; remove them so a re-created name starts clean
        my("DELETE FROM mysql.db WHERE Db=%s; FLUSH PRIVILEGES;" % lit(d["name"].replace("_", "\\_")))
    drop_db(d)


@api("db.user_delete", write=True)
def db_user_delete(ctx, id):
    u = own("dbusers", id, ctx)
    drop_dbuser(u, hosts(ctx.user["id"])); ex("DELETE FROM dbusers WHERE id=?", u["id"])


@api("db.user_password", write=True)
def db_user_password(ctx, id, password):
    u = own("dbusers", id, ctx); v_password(password)
    if u["engine"] == "mysql":
        for h in hosts(ctx.user["id"]): my("ALTER USER %s@%s IDENTIFIED BY %s;" % (lit(u["name"]), lit(h), lit(password)))
    else: pg('ALTER ROLE "%s" PASSWORD %s;' % (u["name"], pglit(password)))


@api("db.host_add", write=True)
def db_host_add(ctx, host):
    h = v_ip(host, net=False)
    need(setting("remote_mysql") == "1", "The administrator has not enabled remote database access")
    need(not q1("SELECT 1 FROM dbhosts WHERE user_id=? AND host=?", ctx.user["id"], h), "That host is already allowed")
    ex("INSERT INTO dbhosts(user_id,host) VALUES(?,?)", ctx.user["id"], h)
    for u in q("SELECT * FROM dbusers WHERE user_id=? AND engine='mysql'", ctx.user["id"]):
        at = lit(u["name"]) + "@" + lit(h)
        for g in my("SHOW CREATE USER %s@'localhost'; SHOW GRANTS FOR %s@'localhost';" % (lit(u["name"]), lit(u["name"]))).splitlines():
            my(re.sub(r"[`']%s[`']@[`']localhost[`']" % re.escape(u["name"]), lambda _: at, g.replace("\\\\", "\\")) + ";")


@api("db.host_delete", write=True)
def db_host_delete(ctx, id):
    h = own("dbhosts", id, ctx)
    ex("DELETE FROM dbhosts WHERE id=?", h["id"])
    for u in q("SELECT * FROM dbusers WHERE user_id=? AND engine='mysql'", ctx.user["id"]):
        my("DROP USER IF EXISTS %s@%s;" % (lit(u["name"]), lit(h["host"])))


@api("db.maintain")
def db_maintain(ctx, id, action):
    d = own("databases", id, ctx); need(d["engine"] == "mysql", "Only available for MySQL databases")
    return {"output": run(["mariadb-check", "--no-defaults", "-u", "root", v_choice(action, ("--check", "--auto-repair", "--optimize")), d["name"]], timeout=600).stdout}


@api("db.sso", audit=True)
def db_sso(ctx):
    """One-click phpMyAdmin: a per-account login limited to that account's databases, handed over in a single-use file."""
    name, pw = ctx.user["username"], gen_pw(32)
    login = "sso." + name; at = "%s@'localhost'" % lit(login)      # the dot keeps it apart from names accounts can create
    if not q1("SELECT 1 FROM dbusers WHERE engine='mysql' AND name=?", name): my("DROP USER IF EXISTS %s@'localhost';" % lit(name))
    own_ = [d["name"] for d in q("SELECT name FROM databases WHERE user_id=? AND engine='mysql'", ctx.user["id"]) if not d["name"].startswith(name + "_")]
    my("CREATE USER IF NOT EXISTS {0} IDENTIFIED BY {1}; ALTER USER {0} IDENTIFIED BY {1}; GRANT ALL ON `{2}\\_%`.* TO {0};".format(at, lit(pw), name) + "".join("GRANT ALL ON `%s`.* TO %s;" % (d.replace("_", "\\_"), at) for d in own_))
    tok = secrets.token_urlsafe(32); w = pwd.getpwnam("www-data")
    for f in os.listdir(SSO):
        if os.stat(SSO + "/" + f).st_mtime < time.time() - 60: os.unlink(SSO + "/" + f)
    write_if_changed(SSO + "/" + sha(tok), json.dumps({"user": login, "password": pw, "exp": int(time.time()) + 60}), 0o600, w.pw_uid, w.pw_gid)
    return {"path": "/phpmyadmin/freepanel-signon.php?t=" + tok}


# ---------------------------------------------------------------- FTP
@sync("ftp")
def sync_ftp():
    lines = []
    for u in q("SELECT * FROM users WHERE role!='admin' AND uid IS NOT NULL AND suspended=0 ORDER BY id"):
        fmt = "%s:%s:%d:%d::/home/" + u["username"] + "/%s./::::::%s:%s:::::"
        if u["syspw"]: lines.append(fmt % (u["username"], u["syspw"], u["uid"], u["uid"], "", "", ""))
        for f in q("SELECT * FROM ftp WHERE user_id=? ORDER BY id", u["id"]):
            lines.append(fmt % (f["login"], f["pw"], u["uid"], u["uid"], f["dir"] + "/" if f["dir"] else "", 10**6 if f["quota_mb"] else "", f["quota_mb"] * 1048576 if f["quota_mb"] else ""))
    write_if_changed("/etc/pure-ftpd/pureftpd.passwd", "\n".join(lines) + ("\n" if lines else ""), 0o600)
    run(["pure-pw", "mkdb", "/etc/pure-ftpd/pureftpd.pdb", "-f", "/etc/pure-ftpd/pureftpd.passwd"])


@api("ftp.list")
def ftp_list(ctx):
    who = []
    for l in run(["pure-ftpwho", "-s"], check=False).stdout.splitlines():
        p = l.split("|")
        if len(p) > 5 and (p[1] == ctx.user["username"] or p[1].endswith(tuple("@" + d["name"] for d in q("SELECT name FROM domains WHERE user_id=?", ctx.user["id"])))):
            who.append({"pid": p[0], "login": p[1], "state": p[3], "file": p[4], "ip": p[5]})
    return {"accounts": q("SELECT id,login,dir,quota_mb FROM ftp WHERE user_id=? ORDER BY login", ctx.user["id"]), "main": ctx.user["username"], "host": setting("hostname"), "sessions": who}


@api("ftp.create", write=True)
def ftp_create(ctx, local, domain_id, password, dir="", quota_mb=0):
    d = own_domain(domain_id, ctx)
    login = v_local(local) + "@" + d["name"]
    need(not q1("SELECT 1 FROM ftp WHERE login=?", login), "That FTP account already exists")
    check_limit(ctx.user, "ftp", q1("SELECT count(*) n FROM ftp WHERE user_id=?", ctx.user["id"])["n"])
    rel = v_relpath(dir)
    run(["mkdir", "-p", "--", home(ctx.user) + "/" + rel], user=ctx.user)
    ex("INSERT INTO ftp(user_id,login,pw,dir,quota_mb) VALUES(?,?,?,?,?)", ctx.user["id"], login, crypt_pw(v_password(password)), rel, v_int(quota_mb, "Quota", 0, 10**7))
    ctx.touch("ftp")


@api("ftp.password", write=True)
def ftp_password(ctx, id, password):
    ex("UPDATE ftp SET pw=? WHERE id=?", crypt_pw(v_password(password)), own("ftp", id, ctx)["id"]); ctx.touch("ftp")


@api("ftp.delete", write=True)
def ftp_delete(ctx, id):
    ex("DELETE FROM ftp WHERE id=?", own("ftp", id, ctx)["id"]); ctx.touch("ftp")
