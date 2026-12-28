"""Staging: a private working copy of a site and its database, which can be pushed back over the live one."""
import json, os, re, secrets, shutil, subprocess, tempfile, time
from .core import *
from . import backup, data, web_sites

# Runs as the account. Copies files, and remembers what they looked like, so that a push only touches what was changed on the copy.
HELPER = r'''
import json, os, re, shutil, sys
A = json.load(sys.stdin); src, dst, skip = A["src"], A["dst"], A.get("skip", []); TEXT = (".php", ".inc", ".env", ".ini", ".json", ".yml", ".yaml", ".xml", ".conf", ".toml", ".neon", ".local", ".cfg", ".htaccess")
def stat(p): s = os.lstat(p); return [s.st_size if not os.path.islink(p) else 0, s.st_mtime_ns // 1000]
def walk(top):
    for d, ds, fs in os.walk(top):
        r = os.path.relpath(d, top); r = "" if r == "." else r + "/"
        for x in list(ds):
            if r + x in skip: ds.remove(x)
            elif os.path.islink(d + "/" + x): ds.remove(x); fs.append(x)
        yield r, ds, fs
def text(p):
    n = os.path.basename(p)
    if os.path.islink(p) or not os.path.isfile(p) or not (n.startswith(".env") or n.endswith(TEXT)) or os.path.getsize(p) > 1 << 20: return None
    try: return open(p, encoding="utf-8", newline="").read()
    except (OSError, UnicodeDecodeError): return None
def swap(s):
    for a, b in A["names"]: s = re.sub(r"(?<![A-Za-z0-9_])" + re.escape(a) + r"(?![A-Za-z0-9_])", b, s)
    for a, b in A["paths"]: s = re.sub(re.escape(a) + r"(?![A-Za-z0-9_.-])", b, s)
    return re.sub(r"(//|\\/\\/)(?:www\.)?" + re.escape(A["from"]) + r"(?![\w-]|\.\w)", lambda m: m[1] + A["to"], s, flags=re.I)
def put(a, b):
    os.makedirs(os.path.dirname(b), exist_ok=True)
    if os.path.isdir(b) and not os.path.islink(b): shutil.rmtree(b)
    elif os.path.lexists(b): os.unlink(b)
    if os.path.islink(a) or os.path.isfile(a): shutil.copy2(a, b, follow_symlinks=False)
def config(p):
    s = text(p)
    if s is None or not (os.path.basename(p) in (".htaccess", ".user.ini") or any(re.search(r"(?<![A-Za-z0-9_])" + re.escape(a) + r"(?![A-Za-z0-9_])", s) for a, _ in A["names"])): return False
    n = swap(s)
    if n != s:
        with open(p, "w", encoding="utf-8", newline="") as f: f.write(n)
    return n != s
if A["op"] == "scan":
    found, multi = {}, False
    for r, ds, fs in walk(src):
        for f in fs:
            s = text(src + "/" + r + f)
            if s is None: continue
            for n in A["dbs"]:
                if n not in found and re.search(r"(?<![A-Za-z0-9_])" + re.escape(n) + r"(?![A-Za-z0-9_])", s): found[n] = r + f
            if f == "wp-config.php" and re.search(r"^\s*define\s*\(\s*['\"]MULTISITE['\"]\s*,\s*true", s, re.M | re.I): multi = True
    out = {"dbs": found, "multi": multi, "lost": os.path.exists(src + "/wp-load.php") and not os.path.exists(src + "/wp-config.php")}
elif A["op"] == "copy":
    seen, n = {}, 0
    for r, ds, fs in walk(src):
        os.makedirs(dst + "/" + r, exist_ok=True)
        for f in fs:
            if not (os.path.islink(src + "/" + r + f) or os.path.isfile(src + "/" + r + f)): continue
            put(src + "/" + r + f, dst + "/" + r + f); changed = config(dst + "/" + r + f); n += 1
            seen[r + f] = [stat(src + "/" + r + f), stat(dst + "/" + r + f)]
    with open(A["list"], "w") as f: json.dump(seen, f)
    out = {"files": n}
else:      # push: src is the copy, dst the live site
    seen = json.load(open(A["list"])); now, new, gone, both = set(), 0, 0, []
    for r, ds, fs in walk(src):
        for d in ds: os.makedirs(dst + "/" + r + d, exist_ok=True)
        for f in fs:
            n = r + f; a, b = src + "/" + n, dst + "/" + n; now.add(n); was = seen.get(n)
            if not (os.path.islink(a) or os.path.isfile(a)) or (was and stat(a) == was[1]): continue
            if was and os.path.lexists(b) and stat(b) != was[0]: both.append(n)
            put(a, b); config(b); new += 1; seen[n] = [stat(b), stat(a)]
    for n in [n for n in seen if n not in now]:
        b = dst + "/" + n
        if os.path.lexists(b) and stat(b) == seen[n][0]: os.unlink(b); gone += 1
        del seen[n]
    with open(A["list"], "w") as f: json.dump(seen, f)
    out = {"changed": new, "deleted": gone, "both": both[:20]}
print(json.dumps(out))
'''

# Replaces the site's address in every text column, keeping the lengths inside PHP's serialized values right.
URLS = r'''<?php
$c = json_decode(stream_get_contents(STDIN), true); mysqli_report(MYSQLI_REPORT_ERROR | MYSQLI_REPORT_STRICT); ini_set('memory_limit', '512M'); ini_set('pcre.jit', '0');
$m = new mysqli('localhost', $c['u'], $c['p'], $c['db']); $m->set_charset('utf8mb4'); $m->query("SET SESSION sql_mode='NO_AUTO_VALUE_ON_ZERO'"); $n = ['www' => 0, 'all' => 0];
$rx = '~(//|\\\\/\\\\/)(www\.)?' . preg_quote($c['from'], '~') . '(?![\w-]|\.\w)~i';
function plain($v) { global $rx, $c, $n; return preg_replace_callback($rx, function ($x) use ($c, &$n) { $n['all']++; if (!empty($x[2])) $n['www']++; return $x[1] . $c['to']; }, $v) ?? $v; }
function fix($v) {
    if (!preg_match('~^(?:a|O|s):\d+:~', $v)) return plain($v);
    $o = ''; $i = 0;
    while (preg_match('~s:(\d+):"~', $v, $x, PREG_OFFSET_CAPTURE, $i)) {
        $at = $x[0][1]; $st = $at + strlen($x[0][0]); $len = (int)$x[1][0];
        if (substr($v, $st + $len, 2) !== '";') { $o .= substr($v, $i, $st - $i); $i = $st; continue; }
        $s = fix(substr($v, $st, $len)); $o .= substr($v, $i, $at - $i) . 's:' . strlen($s) . ':"' . $s . '";'; $i = $st + $len + 2;
    }
    return $o . substr($v, $i);
}
$q = fn($s) => '`' . str_replace('`', '``', $s) . '`'; $like = "'%" . $m->real_escape_string(addcslashes($c['from'], '%_\\')) . "%'"; $rows = 0;
foreach ($m->query("SHOW FULL TABLES WHERE Table_type='BASE TABLE'")->fetch_all() as [$t]) {
    $pk = $tx = [];
    foreach ($m->query('SHOW COLUMNS FROM ' . $q($t))->fetch_all(MYSQLI_ASSOC) as $f) { if ($f['Key'] === 'PRI') $pk[] = $f['Field']; if (preg_match('~char|text|json~i', $f['Type']) && stripos($f['Extra'], 'GENERATED') === false) $tx[] = $f['Field']; }
    foreach ($tx as $f) {
        $key = $pk && !in_array($f, $pk) ? $pk : [];
        $r = $m->query('SELECT ' . ($key ? '' : 'DISTINCT ') . implode(',', array_map($q, [...$key, $f])) . ' FROM ' . $q($t) . ' WHERE ' . $q($f) . " LIKE $like");
        while ($x = $r->fetch_row()) {
            $old = array_pop($x); $new = fix($old); if ($new === $old) continue;
            $w = $key ? implode(' AND ', array_map(fn($k) => $q($k) . '=?', $key)) : 'BINARY ' . $q($f) . '=?'; $a = [$new, ...($key ? $x : [$old])];
            $s = $m->prepare('UPDATE ' . $q($t) . ' SET ' . $q($f) . "=? WHERE $w"); $s->bind_param(str_repeat('s', count($a)), ...$a); $s->execute(); $rows += $s->affected_rows; $s->close();
        }
    }
}
echo json_encode($n + ['rows' => $rows]);
'''


def helper(u, **a): return json.loads(run(["python3", "-I", "-c", HELPER], input=json.dumps(a), user=u, timeout=3600).stdout)


def readdress(u, db, old, new):
    """Rewrite addresses in a database, with rights to that database only."""
    pw, tmp = gen_pw(32), "hds_" + gen_pw(10).lower(); at = data.lit(tmp) + "@'localhost'"
    data.my("CREATE USER {0} IDENTIFIED BY {1}; GRANT ALL ON `{2}`.* TO {0};".format(at, data.lit(pw), db.replace("_", "\\_")))
    try: return json.loads(run(["php", "-d", "display_errors=stderr", "-r", URLS.split("\n", 1)[1]], input=json.dumps({"u": tmp, "p": pw, "db": db, "from": old, "to": new}), user=u, timeout=3600).stdout)
    finally: data.my("DROP USER IF EXISTS %s;" % at)


def copy_db(u, a, b, log):
    with tempfile.TemporaryDirectory(dir=BACKUP_DIR, prefix=".work-") as t:
        with open(t + "/x.sql", "wb") as f: p = subprocess.run(["mariadb-dump", "--no-defaults", "-u", "root", "--single-transaction", "--routines", "--triggers", "--hex-blob", a], stdout=f, stderr=subprocess.PIPE)
        need(p.returncode == 0, "The database could not be read: " + p.stderr.decode("utf-8", "replace")[-300:]); backup.load_db(u, "mysql", b, t + "/x.sql", lambda s: None)


def under(top, u, not_id=0):
    """Folders of other sites that sit inside this one, which are not part of it."""
    return [d["docroot"][len(top) + 1:] for d in q("SELECT docroot FROM domains WHERE user_id=? AND docroot IS NOT NULL AND id!=?", u["id"], not_id) if d["docroot"].startswith(top + "/")]


def shape(u, d):
    """The folder to copy and the part of it that is public. Some applications keep files above the public folder."""
    i = q1("SELECT * FROM installs WHERE domain_id=? AND path=''", d["id"]); top = i["dir"] if i and d["docroot"].startswith(i["dir"] + "/") else d["docroot"]
    need(not any(x["extra"] for x in q("SELECT extra FROM installs WHERE domain_id=?", d["id"])), "This site has an application that keeps data outside its folder, so it can't be staged")
    return top, d["docroot"][len(top):]


@api("staging.list")
def staging_list(ctx):
    return q("SELECT s.id, s.created, s.pushed, s.dbs!='[]' has_db, l.name live, c.name copy FROM stagings s JOIN domains l ON l.id=s.domain_id JOIN domains c ON c.id=s.staging_id WHERE s.user_id=? ORDER BY l.name", ctx.user["id"])


@api("staging.create", audit=True)
def staging_create(ctx, domain_id):
    u, d = ctx.user, own_domain(domain_id, ctx); need(d["docroot"], "Aliases share their parent's site"); need(not d["settings"].get("staging"), "That is already a staging copy"); need(not q1("SELECT 1 FROM stagings WHERE domain_id=?", d["id"]), "This site already has a staging copy. Delete it first")
    need(not q1("SELECT 1 FROM apps WHERE domain_id=?", d["id"]), "Node.js and Python apps can't be staged"); top, pub = shape(u, d); check_disk(u)
    parent = q1("SELECT * FROM domains WHERE id=?", d["parent_id"]) if d["type"] == "sub" else d; label = "staging" if d["type"] != "sub" else "staging-" + d["name"][: -len(parent["name"]) - 1]; name = v_domain(label + "." + parent["name"]); need(not q1("SELECT 1 FROM domains WHERE name=?", name), "%s is already in use. Delete that subdomain first" % name)
    web_sites.check_limit(u, "subdomains", q1("SELECT count(*) n FROM domains WHERE user_id=? AND type='sub'", u["id"])["n"]); src, dst = home(u) + "/" + top, "%s/staging/%s" % (home(u), d["name"])

    def job(log):
        skip = under(top, u, d["id"]) + (["staging"] if top == "" else []); L = q("SELECT * FROM databases WHERE user_id=?", u["id"]); s = helper(u, op="scan", src=src, dst=dst, skip=skip, dbs=[x["name"] for x in L])
        need(not s["multi"], "WordPress networks can't be staged"); need(not s["lost"], "This WordPress keeps its settings file above the site's folder, so it can't be staged"); use = [x for x in L if x["name"] in s["dbs"]]; need(all(x["engine"] == "mysql" for x in use), "Sites on PostgreSQL can't be staged")
        size = int(run(["du", "-sk", "--", src], user=u, check=False).stdout.split()[0] or 0) * 1024; need(shutil.disk_usage("/home").free > size * 1.2 + (1 << 29), "There isn't enough free disk space for a copy")

        def set_up(c):
            c.user = u; need(run(["test", "-e", dst], user=u, check=False).returncode, "The folder staging/%s already exists. Rename or delete it first" % d["name"])
            id = web_sites.add_domain(c, u, name, "sub", "staging/%s%s" % (d["name"], pub), parent); n = q1("SELECT * FROM domains WHERE id=?", id); n["settings"] = {**json.loads(n["settings"] or "{}"), "staging": True}; save_domain_settings(n); ex("UPDATE domains SET php=? WHERE id=?", d["php"], id); pairs, names = [], []
            for x in use:
                b = x["name"][:52] + "_stg" + secrets.token_hex(2); web_sites.check_limit(u, "databases", q1("SELECT count(*) n FROM databases WHERE user_id=?", u["id"])["n"]); data.my("CREATE DATABASE `%s` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;" % b); c.on_fail(lambda b=b: data.my("DROP DATABASE IF EXISTS `%s`;" % b)); bid = ex("INSERT INTO databases(user_id,engine,name) VALUES(?,'mysql',?)", u["id"], b); uid = 0
                for g in q("SELECT g.*, u.name FROM dbgrants g JOIN dbusers u ON u.id=g.dbuser_id WHERE g.db_id=?", x["id"]):
                    who = g["dbuser_id"]
                    if g["name"] == x["name"]:       # the settings file can't tell the two apart, so the copy gets a login of the same name as its database
                        m = re.search(r"\*[0-9A-F]{40}", data.my("SHOW CREATE USER %s@'localhost';" % data.lit(g["name"]))); need(m, "The database login %s can't be copied" % g["name"]); who = uid = data.create_dbuser(c, b, gen_pw(30))[0]; c.on_fail(lambda b=b: data.my("DROP USER IF EXISTS %s@'localhost';" % data.lit(b)))
                        for h in data.hosts(u["id"]): data.my("ALTER USER %s@%s IDENTIFIED BY PASSWORD '%s';" % (data.lit(b), data.lit(h), m[0]))
                    data.grant(c, bid, who, g["privs"] if g["privs"] == "ALL" else g["privs"].split(","))
                pairs.append([x["name"], b, uid]); names.append([x["name"], b])
            return id, pairs, names, ex("INSERT INTO stagings(user_id,domain_id,staging_id,top,dbs,www,created,pushed,ready) VALUES(?,?,?,?,?,0,?,0,0)", u["id"], d["id"], id, top, json.dumps(pairs), int(time.time()))
        log("Creating " + name); id, pairs, names, sid = transact(Ctx(user=u, actor=ctx.actor), set_up); www = 0
        try:
            log("Copying files"); run(["rm", "-f", "--", "%s%s/index.html" % (dst, pub)], user=u); r = helper(u, op="copy", src=src, dst=dst, skip=skip, names=names, paths=[[src, dst]], list=dst + ".list.json", **{"from": d["name"], "to": name}); log("%d files" % r["files"])
            for a, b, _ in pairs:
                log("Copying database " + a); copy_db(u, a, b, log); n = readdress(u, b, d["name"], name); www |= n["www"] * 2 > n["all"]; log("Changed the address in %d places" % n["rows"])
        except Exception: transact(Ctx(user=u, actor=ctx.actor), drop, sid); raise
        ex("UPDATE stagings SET www=?, ready=1 WHERE id=?", int(www), sid)
        if not use: log("No database was found in its settings files, so only the files were copied")
        log("Ready: http://%s\nSearch engines are asked to stay away. It can still send real email." % name)
    return start_job(u["id"], "Make a staging copy of " + d["name"], job)


def find(ctx, id):
    s = q1("SELECT s.*, l.name live, c.name copy, l.docroot FROM stagings s JOIN domains l ON l.id=s.domain_id JOIN domains c ON c.id=s.staging_id WHERE s.id=? AND s.user_id=?", id, ctx.user["id"]); need(s, "Not found", 404); return s


@api("staging.push", audit=True)
def staging_push(ctx, id, files=True, database=False):
    u, s = ctx.user, find(ctx, id); need(files or database, "Choose what to push"); need(s["ready"], "That copy isn't finished"); P = json.loads(s["dbs"]); src, dst = "%s/staging/%s" % (home(u), s["live"]), home(u) + "/" + s["top"]; host = ("www." if s["www"] else "") + s["live"]

    def job(log):
        log("Making a backup first"); backup.create(u, "manual", log)
        if files:
            log("Copying changed files"); r = helper(u, op="push", src=src, dst=dst, skip=under(s["top"], u, s["domain_id"]), names=[[b, a] for a, b, _ in P], paths=[[src, dst]], list=src + ".list.json", **{"from": s["copy"], "to": host}); log("%(changed)d changed or new, %(deleted)d deleted" % r)
            if r["both"]: log("These had also been changed on the live site, and now match the staging copy: " + ", ".join(r["both"]))
        if database:
            for a, b, _ in P: log("Replacing database " + a); copy_db(u, b, a, log); readdress(u, a, s["copy"], host)
        ex("UPDATE stagings SET pushed=? WHERE id=?", int(time.time()), s["id"]); log("%s is updated. To undo this, restore the backup made just now." % s["live"])
    return start_job(u["id"], "Push %s to %s" % (s["copy"], s["live"]), job)


def drop(ctx, id):
    s = find(ctx, id); u = ctx.user
    for a, b, who in json.loads(s["dbs"]):
        x = q1("SELECT id FROM databases WHERE user_id=? AND name=?", u["id"], b)
        if x: data.db_delete(ctx, x["id"])
        if who and q1("SELECT 1 FROM dbusers WHERE id=? AND user_id=? AND name=?", who, u["id"], b): data.db_user_delete(ctx, who)
    ex("DELETE FROM stagings WHERE id=?", s["id"]); web_sites.domains_delete(ctx, s["staging_id"]); p = "%s/staging/%s" % (home(u), s["live"])
    ctx.after(lambda: run(["rm", "-rf", "--", p, p + ".list.json"], user=u, check=False, timeout=900))


@api("staging.delete", write=True)
def staging_delete(ctx, id): drop(ctx, id)
