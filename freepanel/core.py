"""Shared foundation: configuration, database, validation, command running, API registry."""
import base64, hashlib, hmac, json, os, re, secrets, sqlite3, subprocess, tempfile, threading, time, traceback

VERSION = "1.0.0"
LIB = os.path.dirname(os.path.abspath(__file__))
STATE = "/var/lib/freepanel"
ETC = "/etc/freepanel"
DB_PATH = STATE + "/panel.db"
SOCK = "/run/freepanel/agent.sock"
SSL_DIR = ETC + "/ssl"
ACME_DIR = "/var/www/freepanel-acme"
LOG_DIR = "/var/log/freepanel-web"
BACKUP_DIR = "/var/backups/freepanel"


class PanelError(Exception):
    """An error whose message is safe and useful to show to the person using the panel."""
    def __init__(self, msg, code=400):
        super().__init__(msg)
        self.code = code


# ---------------------------------------------------------------- commands
def run(cmd, input=None, check=True, timeout=120, env=None, cwd=None, user=None, binary=False):
    """Run a command (always a list, never a shell string)."""
    kw = {}
    e = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8", "HOME": "/root"}
    if user:
        kw = dict(user=user["uid"], group=user["uid"], extra_groups=[])
        e["HOME"] = home(user); e["USER"] = e["LOGNAME"] = user["username"]
        cwd = cwd or home(user)
    if env:
        e.update(env)
    if isinstance(input, str) and binary:
        input = input.encode()
    try:
        p = subprocess.run(cmd, input=input, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, env=e,
                           cwd=cwd or "/", text=not binary, errors=None if binary else "replace",
                           stdin=subprocess.DEVNULL if input is None else None, umask=0o022, **kw)
    except subprocess.TimeoutExpired:
        raise PanelError("The command %s timed out" % os.path.basename(cmd[0]))
    except FileNotFoundError:
        raise PanelError("%s is not installed on this server" % os.path.basename(cmd[0]))
    if check and p.returncode:
        err = p.stderr or p.stdout
        if binary:
            err = err.decode("utf-8", "replace")
        raise PanelError((err.strip() or "%s failed (exit %d)" % (cmd[0], p.returncode))[-1500:])
    return p


def write_if_changed(path, data, mode=0o644, uid=0, gid=0):
    """Atomically write a root-managed file. Returns True when the content changed."""
    if isinstance(data, str):
        data = data.encode()
    try:
        with open(path, "rb") as f:
            if f.read() == data:
                st = os.stat(path)
                if (st.st_mode & 0o7777, st.st_uid, st.st_gid) != (mode, uid, gid):
                    os.chown(path, uid, gid); os.chmod(path, mode)
                return False
    except FileNotFoundError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".hd-")
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        os.fchown(f.fileno(), uid, gid)
        os.fchmod(f.fileno(), mode)
    os.replace(tmp, path)
    return True


def prune(directory, keep, prefix="", suffix=""):
    """Delete generated files that no longer correspond to anything. Returns True if any were removed."""
    changed = False
    for n in os.listdir(directory) if os.path.isdir(directory) else []:
        if n.startswith(prefix) and n.endswith(suffix) and n not in keep and not n.startswith(".hd-"):
            os.unlink(os.path.join(directory, n))
            changed = True
    return changed


def home(user):
    return "/home/" + user["username"]


# ---------------------------------------------------------------- database
SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS packages(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, owner_id INTEGER, limits TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, role TEXT NOT NULL, email TEXT DEFAULT '',
  pw TEXT NOT NULL, syspw TEXT DEFAULT '', uid INTEGER, owner_id INTEGER, package_id INTEGER REFERENCES packages(id),
  reseller_accounts INTEGER DEFAULT 0, suspended INTEGER DEFAULT 0, suspend_reason TEXT DEFAULT '', shell INTEGER DEFAULT 0,
  totp TEXT DEFAULT '', totp_on INTEGER DEFAULT 0, totp_last INTEGER DEFAULT 0, disk_used INTEGER DEFAULT 0, prefs TEXT DEFAULT '{}', created INTEGER);
CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
  actor_id INTEGER REFERENCES users(id) ON DELETE CASCADE, parent TEXT, ip TEXT, ua TEXT, created INTEGER, seen INTEGER);
CREATE TABLE IF NOT EXISTS api_tokens(id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES users(id) ON DELETE CASCADE, name TEXT, token TEXT UNIQUE, created INTEGER, last_used INTEGER);
CREATE TABLE IF NOT EXISTS login_failures(ip TEXT, username TEXT, ts INTEGER);
CREATE TABLE IF NOT EXISTS logins(user_id INTEGER REFERENCES users(id) ON DELETE CASCADE, ip TEXT, ts INTEGER);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, ts INTEGER, actor TEXT, account TEXT, action TEXT, detail TEXT, ip TEXT, ok INTEGER);
CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY, user_id INTEGER, title TEXT, status TEXT, log TEXT DEFAULT '', started INTEGER, ended INTEGER);
CREATE TABLE IF NOT EXISTS domains(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, name TEXT UNIQUE NOT NULL,
  type TEXT NOT NULL, parent_id INTEGER REFERENCES domains(id) ON DELETE CASCADE, docroot TEXT, php TEXT, settings TEXT DEFAULT '{}');
CREATE TABLE IF NOT EXISTS redirects(id INTEGER PRIMARY KEY, domain_id INTEGER NOT NULL REFERENCES domains(id) ON DELETE CASCADE, path TEXT, target TEXT, code INTEGER);
CREATE TABLE IF NOT EXISTS dns(id INTEGER PRIMARY KEY, domain_id INTEGER NOT NULL REFERENCES domains(id) ON DELETE CASCADE, name TEXT, type TEXT, value TEXT, ttl INTEGER, prio INTEGER, system TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS mailboxes(id INTEGER PRIMARY KEY, domain_id INTEGER NOT NULL REFERENCES domains(id) ON DELETE CASCADE, local TEXT, pw TEXT, quota_mb INTEGER DEFAULT 0,
  suspended INTEGER DEFAULT 0, spam_folder INTEGER DEFAULT 1, autoreply TEXT DEFAULT '', UNIQUE(domain_id, local));
CREATE TABLE IF NOT EXISTS forwarders(id INTEGER PRIMARY KEY, domain_id INTEGER NOT NULL REFERENCES domains(id) ON DELETE CASCADE, local TEXT, dest TEXT, UNIQUE(domain_id, local, dest));
CREATE TABLE IF NOT EXISTS lists(id INTEGER PRIMARY KEY, domain_id INTEGER NOT NULL REFERENCES domains(id) ON DELETE CASCADE, local TEXT, members TEXT, UNIQUE(domain_id, local));
CREATE TABLE IF NOT EXISTS filters(id INTEGER PRIMARY KEY, mailbox_id INTEGER NOT NULL REFERENCES mailboxes(id) ON DELETE CASCADE, name TEXT, field TEXT, op TEXT, value TEXT, action TEXT, arg TEXT);
CREATE TABLE IF NOT EXISTS databases(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, engine TEXT, name TEXT, UNIQUE(engine, name));
CREATE TABLE IF NOT EXISTS dbusers(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, engine TEXT, name TEXT, UNIQUE(engine, name));
CREATE TABLE IF NOT EXISTS dbgrants(db_id INTEGER REFERENCES databases(id) ON DELETE CASCADE, dbuser_id INTEGER REFERENCES dbusers(id) ON DELETE CASCADE, privs TEXT, PRIMARY KEY(db_id, dbuser_id));
CREATE TABLE IF NOT EXISTS dbhosts(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, host TEXT, UNIQUE(user_id, host));
CREATE TABLE IF NOT EXISTS ftp(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, login TEXT UNIQUE, pw TEXT, dir TEXT, quota_mb INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS apps(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, domain_id INTEGER UNIQUE REFERENCES domains(id) ON DELETE CASCADE, name TEXT, dir TEXT, command TEXT, env TEXT, port INTEGER UNIQUE, enabled INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS installs(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, domain_id INTEGER REFERENCES domains(id) ON DELETE CASCADE, app TEXT, path TEXT, dir TEXT, version TEXT, db_id INTEGER, dbuser_id INTEGER, extra TEXT DEFAULT '', setup INTEGER DEFAULT 0, created INTEGER);
CREATE TABLE IF NOT EXISTS repos(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, url TEXT, dir TEXT, branch TEXT, deploy TEXT);
CREATE TABLE IF NOT EXISTS ipblocks(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, ip TEXT, UNIQUE(user_id, ip));
CREATE TABLE IF NOT EXISTS traffic(domain_id INTEGER REFERENCES domains(id) ON DELETE CASCADE, day TEXT, bytes INTEGER, hits INTEGER, PRIMARY KEY(domain_id, day));
CREATE TABLE IF NOT EXISTS logpos(path TEXT PRIMARY KEY, inode INTEGER, pos INTEGER);
CREATE TABLE IF NOT EXISTS alerts(id INTEGER PRIMARY KEY, key TEXT, level INTEGER, title TEXT, detail TEXT, started INTEGER, told INTEGER, ended INTEGER);
CREATE TABLE IF NOT EXISTS alert_out(id INTEGER PRIMARY KEY, channel TEXT, level INTEGER, title TEXT, body TEXT, ts INTEGER);
CREATE TABLE IF NOT EXISTS stagings(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, domain_id INTEGER UNIQUE NOT NULL REFERENCES domains(id) ON DELETE CASCADE, staging_id INTEGER NOT NULL REFERENCES domains(id) ON DELETE CASCADE, top TEXT, dbs TEXT, www INTEGER, created INTEGER, pushed INTEGER, ready INTEGER);
CREATE TABLE IF NOT EXISTS threats(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, path TEXT, level INTEGER, what TEXT, sha TEXT, state TEXT, ts INTEGER);
CREATE TABLE IF NOT EXISTS scans(user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE, ts INTEGER, files INTEGER);
CREATE TABLE IF NOT EXISTS ips(id INTEGER PRIMARY KEY, ip TEXT UNIQUE NOT NULL, node TEXT NOT NULL, shared INTEGER DEFAULT 0, managed INTEGER DEFAULT 0, label TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS conflicts(id INTEGER PRIMARY KEY, ts INTEGER, place TEXT, item TEXT);
CREATE TABLE IF NOT EXISTS backups(id INTEGER PRIMARY KEY, user_id INTEGER, username TEXT, file TEXT, size INTEGER, ts INTEGER, kind TEXT);
"""

_local = threading.local()


def db():
    c = getattr(_local, "db", None)
    if c is None:
        c = _local.db = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
    return c


def close_db():
    c = getattr(_local, "db", None)
    if c is not None:
        c.close()
        _local.db = None


def init_db():
    os.makedirs(STATE, mode=0o700, exist_ok=True)
    os.close(os.open(DB_PATH, os.O_CREAT | os.O_RDWR, 0o600))
    db().executescript(SCHEMA)
    for t, c in (("backups", "added INTEGER"), ("backups", "parts TEXT"), ("users", "ip TEXT DEFAULT ''")):     # columns newer than the first release
        if c.split()[0] not in {r["name"] for r in q("SELECT name FROM pragma_table_info(?)", t)}: ex("ALTER TABLE %s ADD COLUMN %s" % (t, c))


def q(sql, *a):
    return [dict(r) for r in db().execute(sql, a).fetchall()]


def q1(sql, *a):
    r = db().execute(sql, a).fetchone()
    return dict(r) if r else None


def ex(sql, *a):
    return db().execute(sql, a).lastrowid


def setting(key, default=""):
    r = q1("SELECT value FROM settings WHERE key=?", key)
    return r["value"] if r else default


def user_ip(u):
    """The address an account's sites and DNS use: its own, or the server's main one."""
    return (u or {}).get("ip") or setting("ip")


def passive():
    """Whether this is the server of a pair that is not live. It holds copies, so nothing may be changed on it."""
    return bool(setting("fo_role")) and setting("fo_state") != "live"


def set_setting(key, value):
    ex("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", key, str(value))


# ---------------------------------------------------------------- API registry and transactions
API = {}
SYNC = {}          # subsystem -> function that regenerates its configuration from the database
SYNC_ORDER = ["ssh", "php", "apps", "web", "dns", "mail", "ftp"]
LOCK = threading.RLock()


class Ctx:
    def __init__(self, user=None, actor=None, ip="", ua="", session=None, root=False, via="session"):
        self.user, self.actor, self.ip, self.ua, self.session, self.root, self.via = user, actor or user, ip, ua, session, root, via
        self.dirty, self.after_cbs, self.fail_cbs = set(), [], []
        self.set_cookie = None

    def touch(self, *names):
        self.dirty.update(names)

    def after(self, fn):
        """Run once the change is committed (used for destructive or irreversible steps)."""
        self.after_cbs.append(fn)

    def on_fail(self, fn):
        self.fail_cbs.append(fn)


def api(name, role="user", write=False, public=False, audit=None, raw=False):
    """Register an API call. role is the minimum role; user-role calls act on ctx.user's own hosting account."""
    def deco(fn):
        API[name] = dict(fn=fn, role=role, write=write, public=public, audit=write if audit is None else audit, raw=raw)
        return fn
    return deco


def sync(name):
    def deco(fn):
        SYNC[name] = fn
        return fn
    return deco


def run_syncs(names):
    for n in SYNC_ORDER:
        if n in names:
            SYNC[n]()


def transact(ctx, fn, *a, **kw):
    """Run fn as one change: the database and every generated config either both move forward or both roll back."""
    with LOCK:
        c = db()
        c.execute("BEGIN IMMEDIATE")
        try:
            result = fn(ctx, *a, **kw)
            run_syncs(ctx.dirty)
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            for cb in reversed(ctx.fail_cbs):
                try: cb()
                except Exception: traceback.print_exc()
            try: run_syncs(ctx.dirty)
            except Exception: traceback.print_exc()
            raise
    for cb in ctx.after_cbs:
        try: cb()
        except Exception: traceback.print_exc()
    return result


ROLES = {"user": 0, "reseller": 1, "admin": 2}


def log_audit(ctx, action, args, ok=True):
    hidden = ("password", "current", "code", "key", "cert", "chain", "content", "token", "env", "rclone_conf", "secret", "relay_password", "alert_phone", "alert_ping")
    d = {k: ("***" if k in hidden else v) for k, v in (args or {}).items()}
    ex("INSERT INTO audit(ts,actor,account,action,detail,ip,ok) VALUES(?,?,?,?,?,?,?)", int(time.time()),
       "root (cli)" if ctx.root else (ctx.actor or {}).get("username", "-"), (ctx.user or {}).get("username", "-"),
       action, json.dumps(d)[:600], ctx.ip, int(ok))


# ---------------------------------------------------------------- background jobs
def start_job(user_id, title, fn):
    """Run fn(log) in a thread; progress is visible in the panel's Tasks list."""
    jid = ex("INSERT INTO jobs(user_id,title,status,started) VALUES(?,?,'running',?)", user_id, title, int(time.time()))

    def log(line):
        ex("UPDATE jobs SET log=substr(log||?,-60000) WHERE id=?", str(line).rstrip() + "\n", jid)

    def body():
        status = "done"
        try:
            fn(log)
        except PanelError as e:
            log("Error: %s" % e); status = "failed"
        except Exception as e:
            traceback.print_exc()
            log("Unexpected error: %s" % e); status = "failed"
        finally:
            ex("UPDATE jobs SET status=?, ended=? WHERE id=?", status, int(time.time()), jid)
            close_db()
    threading.Thread(target=body, daemon=True).start()
    return {"job": jid}


def run_logged(cmd, log, timeout=3600, env=None, user=None, cwd=None):
    """Run a command, streaming its output into a job log."""
    e = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8", "HOME": "/root"}
    kw = {}
    if user:
        e["HOME"] = home(user); e["USER"] = user["username"]; cwd = cwd or home(user)
        kw = dict(user=user["uid"], group=user["uid"], extra_groups=[])
    e.update(env or {})
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=e, cwd=cwd or "/",
                         text=True, errors="replace", start_new_session=True, umask=0o022, **kw)
    def kill():
        try: os.killpg(p.pid, 9)
        except ProcessLookupError: pass
    t = threading.Timer(timeout, kill); t.start()
    try:
        for line in p.stdout:
            log(line)
    finally:
        t.cancel()
    if p.wait():
        raise PanelError("%s exited with status %d" % (os.path.basename(cmd[0]), p.returncode))


# ---------------------------------------------------------------- secrets
def hash_pw(pw):
    salt = secrets.token_bytes(16)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(hashlib.scrypt(pw.encode(), salt=salt, n=16384, r=8, p=1)).decode()


def check_pw(pw, stored):
    try:
        _, s, h = stored.split("$")
        got = hashlib.scrypt(pw.encode(), salt=base64.b64decode(s), n=16384, r=8, p=1)
        return hmac.compare_digest(got, base64.b64decode(h))
    except ValueError:
        return False


def crypt_pw(pw):
    """SHA-512 crypt hash, understood by the system, Dovecot and Pure-FTPd alike."""
    return run(["openssl", "passwd", "-6", "-stdin"], input=pw + "\n").stdout.strip()


def sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


def gen_pw(n=20):
    return "".join(secrets.choice("abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(n))


# ---------------------------------------------------------------- validation
RESERVED = {"root", "admin", "freepanel", "www", "mail", "postmaster", "mysql", "mariadb", "postgres", "test", "ftp", "backup", "public", "phpmyadmin",
            "roundcube", "information", "performance", "sys", "ubuntu", "debian", "nobody", "daemon", "bin", "games", "man", "news", "proxy", "list", "irc"}


def need(cond, msg, code=400):
    if not cond:
        raise PanelError(msg, code)


def v_str(s, name="Value", maxlen=255, minlen=1):
    need(isinstance(s, str), name + " is required")
    s = s.strip()
    need(minlen <= len(s) <= maxlen, "%s must be %d to %d characters" % (name, minlen, maxlen))
    need(not re.search(r"[\x00-\x1f\x7f]", s), name + " contains control characters")
    return s


def v_int(v, name="Number", lo=0, hi=10**9):
    try:
        v = int(v)
    except (TypeError, ValueError):
        raise PanelError(name + " must be a whole number")
    need(lo <= v <= hi, "%s must be between %d and %d" % (name, lo, hi))
    return v


def v_username(s):
    s = v_str(s, "Username", 16, 3).lower()
    need(re.fullmatch(r"[a-z][a-z0-9]{2,15}", s), "Usernames are 3 to 16 lowercase letters and digits, starting with a letter")
    need(s not in RESERVED, "That username is reserved")
    return s


def v_domain(s, name="Domain"):
    s = v_str(s, name, 253).lower().rstrip(".")
    try:
        s = s.encode("idna").decode()
    except UnicodeError:
        raise PanelError(name + " is not a valid domain name")
    need(re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])", s), name + " is not a valid domain name")
    return s


def v_label(s, name="Name"):
    s = v_str(s, name, 63).lower()
    need(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*", s), name + " may only use letters, digits and hyphens")
    return s


def v_local(s):
    s = v_str(s, "Address", 64).lower()
    need(re.fullmatch(r"[a-z0-9](?:[a-z0-9._+-]*[a-z0-9])?", s) and ".." not in s, "The part before @ may only use letters, digits, dots, hyphens, plus and underscores")
    return s


def v_email(s, name="Email address"):
    s = v_str(s, name, 254)
    need(s.count("@") == 1, name + " is not valid")
    l, d = s.split("@")
    need(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._+=-]*[A-Za-z0-9_])?", l), name + " is not valid")
    return l + "@" + v_domain(d, name)


def v_password(s):
    need(isinstance(s, str) and 10 <= len(s) <= 200, "Passwords must be at least 10 characters")
    need(not re.search(r"[\x00-\x1f\x7f]", s), "Passwords cannot contain control characters")
    need(len(set(s)) >= 5, "That password is too simple")
    return s


def v_ip(s, net=True):
    import ipaddress
    s = v_str(s, "IP address", 64)
    try:
        return str(ipaddress.ip_network(s, strict=False)) if net and "/" in s else str(ipaddress.ip_address(s))
    except ValueError:
        raise PanelError("That is not a valid IP address" + (" or range" if net else ""))


def v_relpath(s, name="Folder"):
    """A path inside the account's home, normalised to have no leading slash and no '..'."""
    s = v_str(s or ".", name, 1000).lstrip("/")
    s = os.path.normpath(s or ".")
    need(not s.startswith(".."), name + " must stay inside the home folder")
    # These end up inside service configuration files, so keep the alphabet conservative.
    need(re.fullmatch(r"[A-Za-z0-9._@+/ -]+", s), name + " contains unsupported characters")
    return "" if s == "." else s


def v_choice(v, options, name="Option"):
    need(v in options, "%s must be one of: %s" % (name, ", ".join(map(str, options))))
    return v


def v_url(s, name="URL"):
    s = v_str(s, name, 1000)
    need(re.fullmatch(r"https?://[A-Za-z0-9.-]+(:\d{1,5})?(/[A-Za-z0-9._~:/?#\[\]@!&'()*+,;=%-]*)?", s), name + " must start with http:// or https:// and contain no spaces")
    return s


# ---------------------------------------------------------------- limits
LIMITS = {  # name: (label, default)
    "disk_mb": ("Disk space (MB)", 5000), "bw_mb": ("Monthly bandwidth (MB)", 100000), "domains": ("Addon and alias domains", 5),
    "subdomains": ("Subdomains", 20), "mailboxes": ("Email accounts", 25), "databases": ("Databases", 10), "ftp": ("Extra FTP accounts", 10),
    "apps": ("Node.js / Python apps", 2), "shell": ("SSH and terminal access (0 or 1)", 0), "php_workers": ("PHP workers", 8),
    "php_memory": ("PHP memory limit (MB)", 256), "mail_hour": ("Emails sent per hour, per mailbox", 200)}


def limits_of(user):
    lim = {k: v[1] for k, v in LIMITS.items()}
    if user.get("package_id"):
        lim.update(json.loads(q1("SELECT limits FROM packages WHERE id=?", user["package_id"])["limits"]))
    return lim


def check_limit(user, key, used):
    lim = limits_of(user)[key]
    need(lim < 0 or used < lim, "Your plan's limit for “%s” has been reached (%d)" % (LIMITS[key][0], lim))


def check_disk(user):
    lim = limits_of(user)["disk_mb"]
    need(lim < 0 or user["disk_used"] < lim * 1048576, "This account is over its disk quota")


def own(table, id, ctx):
    """Fetch a row and prove it belongs to the current account."""
    row = q1("SELECT * FROM %s WHERE id=?" % table, v_int(id, "ID"))
    need(row and row["user_id"] == ctx.user["id"], "Not found", 404)
    return row


def own_domain(id, ctx):
    d = own("domains", id, ctx)
    d["settings"] = json.loads(d["settings"] or "{}")
    return d


def save_domain_settings(d):
    ex("UPDATE domains SET settings=? WHERE id=?", json.dumps(d["settings"]), d["id"])
