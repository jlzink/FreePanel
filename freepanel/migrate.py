"""Moves accounts in from other panels: cPanel, Plesk, Virtualmin and Webmin backups are read here and rebuilt as FreePanel accounts."""
import hashlib, json, os, posixpath, re, shutil, subprocess, tarfile, tempfile
from .core import *
from . import accounts, backup, cpanel, data, files, web_sites

INBOX = cpanel.INBOX
KINDS = {"cpanel": "cPanel", "virtualmin": "Virtualmin", "webmin": "Webmin", "plesk": "Plesk"}
NAME = r"[A-Za-z0-9_][A-Za-z0-9._+-]{0,200}\.(tar|tar\.gz|tgz|tar\.bz2|tbz2?)"
HASH = r"\$(1|5|6|y|2[aby])\$[A-Za-z0-9./$=,]{20,200}"
SKIP = (".backup", ".backup.lock", ".virtualmin-src", "virtualmin-backup", ".ssh", ".usermin", ".bash_history", ".trash", "logs", "tmp", "etc", "ssl.key", "ssl.cert", "ssl.ca", "ssl.combined", "ssl.everything")
MOVE = r'''
import json, os, sys
os.chdir(sys.argv[1]); out = []
for dom, loc, src in json.load(sys.stdin):
    if not os.path.isdir(src) or os.path.islink(src): continue
    dst = "mail/%s/%s" % (dom, loc); os.makedirs(dst, 0o700, exist_ok=True)
    if os.path.lexists(dst + "/Maildir"): continue
    if not os.path.isdir(src + "/cur"): out.append(loc + "@" + dom); continue
    os.rename(src, dst + "/Maildir"); os.chmod(dst + "/Maildir", 0o700)
    for d, _, fs in os.walk(dst + "/Maildir"):
        if os.path.basename(d) in ("cur", "new", "tmp"): continue
        for f in fs:
            if f.startswith(("dovecot.index", "dovecot.list", "dovecot.mailbox")): os.unlink(d + "/" + f)
print(json.dumps(out))
'''


# ---------------------------------------------------------------- shared pieces
def kv(text): return dict(l.split("=", 1) for l in text.splitlines() if "=" in l and not l.startswith("#"))
def hashed(pw): return "*" + hashlib.sha1(hashlib.sha1(pw.encode()).digest()).hexdigest().upper()
def under(path, top): return posixpath.relpath(path, top) if (path + "/").startswith(top.rstrip("/") + "/") else None


def real_name(m):
    """GNU tar keeps a time where other formats keep the start of a long name, and Python takes it for part of the name."""
    return re.sub(r"^[0-7]{11}/", "", m.name)


def clean_name(m):
    n = posixpath.normpath(m).lstrip("/"); return "" if n == "." or n.startswith("..") else n


def username(old, dom, taken=()):
    """The old username where FreePanel can use it, or the nearest one it can."""
    for s in (old, re.sub(r"[^a-z0-9]", "", (old or "").lower())[:16], re.sub(r"[^a-z0-9]", "", dom.split(".")[0])[:16], "site" + re.sub(r"[^a-z0-9]", "", dom)[:12]):
        try: s = v_username(s or "")
        except PanelError: continue
        if s not in taken: return s
    base = re.sub(r"[^a-z]", "", dom.split(".")[0])[:12] or "site"; i = 2
    while base + str(i) in taken or len(base + str(i)) < 3: i += 1
    return v_username(base + str(i))


def new_account(user, email=""):
    return {"user": user, "email": email if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email or "") else "", "notes": [], "domains": [], "boxes": [], "forward": [], "catchall": {}, "ip": set(), "addonsubs": set(),
            "dbs": {}, "dbusers": {}, "grants": [], "hash": {}, "php": [], "cron": "", "zones": {}, "dumps": {}, "pgdbs": {}, "pgusers": {}, "pgpw": {}, "pggrants": [], "pgdumps": {}}


def docroot(R, rel, fallback, name):
    try:
        r = v_relpath(rel or fallback)
        if r and r != "." and r.split("/")[0] not in ("mail", "tmp", "logs", ".ssh", "etc"): return r
    except PanelError: pass
    R["notes"].append("%s used a folder name FreePanel doesn't support, so it uses %s" % (name, fallback)); return fallback


def place(R, name, wants_mail):
    """How a domain below the main one is set up: a subdomain where that is enough, otherwise a domain of its own."""
    own = [d for d, t, _, _ in R["domains"] if t in ("main", "addon")]; p = max((d for d in own if name.endswith("." + d)), key=len, default=None)
    return ("sub", p) if p and "." not in name[: -len(p) - 1] and not wants_mail else ("addon", None)


def add_box(R, dom, local, pw, mb, src):
    try: loc = v_local(local)
    except PanelError: R["notes"].append("The mailbox %s@%s has a name FreePanel doesn't support" % (local, dom)); return
    h = (pw or "").lstrip("!"); good = re.fullmatch(HASH, h)
    if not good: R["notes"].append("The mailbox %s@%s needs a new password" % (loc, dom))
    R["boxes"].append((dom, loc, h if good else None, int((pw or "").startswith("!")), mb, src, None))


def add_forward(R, dom, local, dests):
    for x in dests:
        x = x.strip().strip('"').replace("\\", "").lower()
        if re.fullmatch(r"[^@\s|/\"]+@[^@\s]+\.[^@\s]+", x):
            if local == "": R["catchall"].setdefault(dom, x)
            elif x != local + "@" + dom: R["forward"].append((dom, local, x))
        elif x and not x.startswith("bounce"): R["notes"].append("The forwarder %s@%s runs a program or autoresponder and was not copied" % (local, dom))


def db_names(R, names, what, pool):
    """Keep the database names, so sites work without changes, except where they would clash with something here."""
    u = R["user"]
    for n in names:
        low = n.lower(); free = lambda x: x not in pool.values() and not q1("SELECT 1 FROM databases WHERE name=? UNION SELECT 1 FROM dbusers WHERE name=?", x, x) and not data.my("SELECT 1 FROM mysql.user WHERE User=%s UNION SELECT 1 FROM information_schema.schemata WHERE schema_name=%s;" % (data.lit(x), data.lit(x))).strip(); new = low if data.keeps_name(u, low) and len(low) < 49 and free(low) else (u + "_" + re.sub(r"[^a-z0-9_]", "_", low))[:48]; base, i = new, 2
        while not free(new): new = "%s%d" % (base[:46], i); i += 1
        pool[n] = new
        if new != n: R["notes"].append("The %s %s is now called %s. Change it in the site's settings file" % (what, n, new))


def as_user(u): return dict(user=u["uid"], group=u["uid"], extra_groups=[], cwd="/")


def settle(u, R, log):
    """The steps every import ends with, once the files are in place."""
    home = "/home/" + u["username"]; notes = R["notes"]
    left = json.loads(run(["python3", "-I", "-c", MOVE, home], input=json.dumps([(d, l, s) for d, l, _, _, _, s, _ in R["boxes"] if s]), user=u, timeout=3600).stdout)
    notes += ["The messages of %s are in a format FreePanel can't read, so they were not added to the mailbox" % b for b in left]
    run(["rm", "-rf", "--", home + "/mail/.in"], user=u)
    for old, n in R["dbs"].items():
        if old not in R["dumps"]: continue
        try: backup.load_db(u, "mysql", n, R["dumps"][old], log, foreign=True)
        except PanelError as e: notes.append(str(e))
    for old, n in R["pgdbs"].items():
        if old not in R["pgdumps"]: continue
        try: backup.load_db(u, "pgsql", n, R["pgdumps"][old], log, foreign=True)
        except PanelError as e: notes.append(str(e))
    L = [l for l in R["cron"].splitlines() if l.strip() and not l.startswith(("#", "SHELL="))]
    if L:
        log("Copying scheduled tasks")
        try: files.cron_write(u, L)
        except PanelError as e: notes.append("Scheduled tasks were not copied: %s" % e)


def create(R, actor, password, email, package_id, log, t, fill):
    cpanel.pg_ready(R["pgdbs"])
    log("Creating the account %s with %d domain(s), %d mailbox(es) and %d database(s)" % (R["user"], len(R["domains"]), len(R["boxes"]), len(R["dbs"]) + len(R["pgdbs"])))
    if not password: R["notes"].append("Set a password for %s under Accounts before its owner signs in" % R["user"])
    u = transact(Ctx(actor=actor), cpanel.build, R, password or gen_pw(24), email, package_id, t); home = "/home/" + u["username"]
    try:
        for _, _, r, _ in R["domains"]:       # our own welcome pages would hide the real ones
            if r and R.get("files", True): run(["rm", "-f", "--", "%s/%s/index.html" % (home, r)], user=u)
        log("Copying files and email"); fill(u); os.chmod(home, 0o700); settle(u, R, log)
    except Exception as e: raise PanelError("The account %s was created, but copying stopped: %s. Delete the account before you try again" % (u["username"], e))
    log("\n%s has been moved in.\n" % u["username"])
    for n in dict.fromkeys(R["notes"]): log("- " + n)


def pick(all_, dom, names):
    """The accounts to move in: every one in the backup, or only the one that holds dom."""
    if not dom: return all_
    L = [a for a in all_ if dom in names(a)]; need(L, "That backup doesn't hold %s. It holds: %s" % (dom, ", ".join(sorted(n for a in all_ for n in names(a))[:30]))); return L


# ---------------------------------------------------------------- Virtualmin
def vm_read(path, t):
    """One Virtualmin archive: either a home folder with a .backup folder inside, or a list of DOMAIN_feature files."""
    D, size = {}, 0
    try:
        with tarfile.open(path, "r|*") as tf:
            for m in tf:
                size += m.size; n = clean_name(real_name(m)); x = re.fullmatch(r"(\.backup/)?([a-z0-9][a-z0-9.-]*\.[a-z0-9-]+)_([a-z].*)", n)
                if not x or not m.isfile(): continue
                d = D.setdefault(x[2], {"f": {}, "dbs": {}, "pg": {}, "path": path, "inner": None, "home": bool(x[1])}); f = x[3]
                if re.fullmatch(r"dir(\.tar)?(\.gz|\.bz2)?", f):
                    if not x[1] and m.size: d["inner"] = real_name(m)
                elif re.fullmatch(r"(mysql|postgres)_.+", f):
                    z = ".gz" if f.endswith(".gz") else ""; p = tempfile.mktemp(suffix=".sql" + z, dir=t)
                    with open(p, "xb") as o: shutil.copyfileobj(tf.extractfile(m), o, 1 << 20)
                    (d["dbs"] if f[0] == "m" else d["pg"])[f.split("_", 1)[1].removesuffix(".gz")] = p
                elif f in ("virtualmin", "mail_users", "mail_aliases", "mail_files", "unix", "dns") and m.size < 8 << 20: d["f"][f] = "" if f == "mail_files" else tf.extractfile(m).read().decode("utf-8", "replace")
    except (tarfile.TarError, EOFError, OSError) as e: raise PanelError("%s could not be read: %s" % (os.path.basename(path), str(e)[:200]))
    D = {k: v for k, v in D.items() if "virtualmin" in v["f"]}
    for d in D.values(): d["v"] = kv(d["f"]["virtualmin"]); d["size"] = size
    return D


def vm_account(top, kids, taken):
    v = top["v"]; main = v_domain(v["dom"]); R = new_account(username(v.get("user"), main, taken), v.get("emailto_addr") or v.get("email")); home = v.get("home") or "/home/" + v.get("user", ""); R["parts"] = []; ids = {v["id"]: main}
    if R["user"] != v.get("user") or home != "/home/" + R["user"]: R["notes"].append("The home folder was %s and is now /home/%s. Change it in any settings file that mentions it" % (home, R["user"]))
    def own_root(d, rel):
        p = under(d["v"].get("public_html_path", ""), d["v"].get("home") or "/-") or d["v"].get("public_html_dir") or "public_html"; return posixpath.normpath(posixpath.join(rel, p))
    def body(d, name, rel, ty):
        R["parts"].append((d, rel)); f = d["f"]; R["ip"] |= {d["v"].get("ip", ""), d["v"].get("dns_ip", "")} - {""}
        if ty != "sub" and "dns" in f: R["zones"][name] = f["dns"]
        L = f.get("mail_users", "").splitlines()
        for a, to in zip(L[::2], L[1::2] + [""]):
            a = a.split(":")
            if len(a) < 8: continue
            if "@" not in a[7]: R["notes"].append("The extra login %s was not copied. Add an FTP account if it is still needed" % a[0]) if a[0] != v.get("user") else None; continue
            local, dom = a[7].lower().rsplit("@", 1); r = under(a[5], home)
            if dom != name: continue
            kb = a[8] if len(a) > 8 else "-"; add_box(R, name, local, a[1], -(-int(kb) // 1024) if kb.isdigit() and a[0] != v.get("user") else 0, posixpath.normpath(posixpath.join(r, "Maildir")) if r else None)
            add_forward(R, name, local, [x for x in to.split(",") if x.strip() and not x.strip().startswith("\\")])
        for l in f.get("mail_aliases", "").splitlines():
            k, _, to = l.partition(": "); local, _, dom = k.strip().lower().rpartition("@")
            if dom == name: add_forward(R, name, local, to.split(","))
        if "mail_files" in f: R["notes"].append("%s kept its messages outside the home folder, so old messages were not copied" % name)
        R["pgdumps"].update(d["pg"])
        for n, p in d["dbs"].items(): R["dumps"][n] = p
    R["domains"].append((main, "main", docroot(R, own_root(top, "."), "public_html", main), None)); body(top, main, ".", "main")
    for d in sorted((k for k in kids if not k["v"].get("alias")), key=lambda k: (k["v"]["dom"].count("."), k["v"]["dom"])):
        n = v_domain(d["v"]["dom"]); rel = under(d["v"].get("home", ""), home) or "domains/" + n; ty, p = place(R, n, any("@" + n in l for l in (d["f"].get("mail_users", "") + d["f"].get("mail_aliases", "")).splitlines() if "@" in l))
        ids[d["v"]["id"]] = n; R["domains"].append((n, ty, docroot(R, own_root(d, rel), "domains/%s/public_html" % n, n), p)); body(d, n, rel, ty)
    kind = {d: t for d, t, _, _ in R["domains"]}
    for d in (k for k in kids if k["v"].get("alias")):
        n = v_domain(d["v"]["dom"]); to = ids.get(d["v"]["alias"])
        if to and kind.get(to) in ("main", "addon"): R["domains"].append((n, "alias", None, to))
        else: R["notes"].append("The alias %s was not set up. Add it by hand if you need it" % n)
    db_names(R, sorted(R["dumps"]), "database", R["dbs"])
    if R["dbs"]:
        o = v.get("mysql_user") or v.get("user"); db_names(R, [o], "database user", R["dbusers"]); pw = v.get("mysql_pass") or v.get("pass"); h = hashed(pw) if pw else v.get("mysql_enc_pass", "")
        if not re.fullmatch(r"\*[0-9A-F]{40}", h): h = ""; R["notes"].append("The database user %s needs a new password. Set it under Databases and in the site's settings file" % R["dbusers"][o])
        R["hash"][o] = h; R["grants"] = [(n, R["dbusers"][o], "ALL") for n in R["dbs"].values()]
    if R["pgdumps"]:
        o = v.get("postgres_user") or v.get("user"); pw = v.get("postgres_pass") or v.get("pass") or v.get("mysql_pass") or ""; db_names(R, sorted(R["pgdumps"]), "PostgreSQL database", R["pgdbs"]); db_names(R, [o], "PostgreSQL user", R["pgusers"]); R["pgpw"][o] = pw; R["pggrants"] = [(d, o) for d in R["pgdbs"]]
    R["cron"] = top["f"].get("unix", ""); R["service"] = {"admin"}; return R


def vm_fill(R, u):
    home = "/home/" + u["username"]; who = as_user(u)
    for d, rel in R["parts"]:
        to = posixpath.normpath(home + "/" + rel); run(["mkdir", "-p", "--", to], user=u); ex_ = [a for n in SKIP for a in ("--exclude=./" + n,)]
        z = {b"\x1f\x8b": ["-z"], b"BZ": ["-j"]}
        with open(d["path"], "rb") as f:
            flag = z.get(f.read(2), []); os.lseek(f.fileno(), 0, 0); opt = ["-C", to, "--no-same-owner", "--no-overwrite-dir", "--anchored", *ex_]
            if d["home"]: p = subprocess.run(["tar", "-x", *flag, *opt], stdin=f, stderr=subprocess.PIPE, **who)
            elif d["inner"]:
                a = subprocess.Popen(["tar", "-xO", *flag, "--no-wildcards", d["inner"]], stdin=f, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **who); i = d["inner"]
                p = subprocess.run(["tar", "-x", *(["-z"] if i.endswith(".gz") else ["-j"] if i.endswith(".bz2") else []), *opt], stdin=a.stdout, stderr=subprocess.PIPE, **who); a.stdout.close(); a.wait()
            else: continue
        if p.returncode: R["notes"].append("Some files could not be copied: " + p.stderr.decode("utf-8", "replace")[-300:])


def virtualmin(path, actor, password, email, package_id, dom, log):
    with tempfile.TemporaryDirectory(dir=cpanel.inbox(), prefix=".work-") as t:
        log("Reading the backup. Large ones take a while"); D = vm_read(path, t); need(D, "That is not a Virtualmin backup")
        tops = [d for d in D.values() if not d["v"].get("parent")]; here = os.path.dirname(path)
        need(tops, "That backup only holds a sub-server of %s. Move in the backup of %s instead, with this one uploaded beside it" % ((next(iter(D.values()))["v"].get("backup_parent_dom", "another domain"),) * 2))
        names = lambda a: [a["v"]["dom"]] + [k["v"]["dom"] for k in D.values() if k["v"].get("parent") == a["v"]["id"]]; tops = pick(tops, dom, names); ids = {a["v"]["id"] for a in tops}
        for n in sorted(os.listdir(here)):        # Virtualmin can also write one file for each domain
            if here + "/" + n == path or not re.fullmatch(NAME, n): continue
            log("Looking in %s for more of this account" % n)
            try: more = vm_read(here + "/" + n, t)
            except PanelError: continue
            for k, d in more.items():
                if d["v"].get("parent") in ids: D.setdefault(k, d)
        need(not password or len(tops) == 1, "This backup holds %d accounts, and they can't share a password. Leave the password empty, or enter the domain of the one to move in" % len(tops))
        need(shutil.disk_usage("/home").free > sum({d["path"]: d["size"] for d in D.values()}.values()) * 1.2 + (1 << 29), "There isn't enough free disk space")
        taken, todo = {r["username"] for r in q("SELECT username FROM users")}, []
        for a in tops:
            need(a["v"].get("user") not in taken, "The account %s already exists here" % a["v"].get("user")); R = vm_account(a, [k for k in D.values() if k["v"].get("parent") == a["v"]["id"]], taken); taken.add(R["user"]); todo.append(R)
        for R in todo: create(R, actor, password, email, package_id, log, t, lambda u, R=R: vm_fill(R, u))


# ---------------------------------------------------------------- Webmin
WM = r"(etc|usr/local/etc)/(apache2|httpd|apache)/.+|(var/named/chroot/)?(etc|var|usr/local/etc)/(bind|named|lib/bind|lib/named|cache/bind|namedb)([/.].*)?|etc/(passwd|shadow|hostname|named\.conf.*|aliases)|etc/postfix/[^/]+|var/spool/cron/(crontabs/|tabs/)?[^/]+"


def wm_read(path):
    F, have, size, web = {}, set(), 0, False
    try:
        with tarfile.open(path, "r|*") as tf:
            for m in tf:
                size += m.size; n = clean_name(real_name(m)); web |= n.startswith(("tmp/backup-config-manifests/", "var/webmin/")) or "/backup-config-manifests/" in n
                if re.fullmatch(WM, n) and m.isfile() and m.size < 8 << 20: F[n] = tf.extractfile(m).read().decode("utf-8", "replace")
                elif m.isdir() or m.isfile():
                    p = n.split("/")
                    have |= {"/".join(p[:i]) for i in range(1, min(len(p), 9) + (0 if m.isfile() else 1))}
    except (tarfile.TarError, EOFError, OSError) as e: raise PanelError("That archive could not be read: %s" % str(e)[:200])
    need(web, "That is not a Webmin configuration backup"); return F, have, size


def wm_sites(F):
    S = {}; notes = []
    for n, text in F.items():
        if not re.match(r"(etc|usr/local/etc)/(apache2|httpd|apache)/", n): continue
        for b in re.findall(r"(?ims)^\s*<VirtualHost\b[^>]*>(.*?)^\s*</VirtualHost>", re.sub(r"(?m)^\s*#.*$", "", text)):
            one = lambda k: next((x.strip().strip('"') for x in re.findall(r"(?im)^\s*%s\s+(.+?)\s*$" % k, b)), ""); name = one("ServerName").split(":")[0].split("://")[-1].lower()
            try: name = v_domain(name.removeprefix("www."))
            except PanelError: continue
            root = posixpath.normpath(one("DocumentRoot") or "/"); s = S.setdefault(name, {"root": root, "alias": set(), "admin": one("ServerAdmin")})
            for a in " ".join(re.findall(r"(?im)^\s*ServerAlias\s+(.+?)\s*$", b)).lower().split():
                if "*" in a: notes.append("%s answered every subdomain (%s). Add the ones you need by hand" % (name, a))
                else: s["alias"].add(a)
    return S, notes


def wm_zones(F):
    Z = {}
    conf = {n: t for n, t in F.items() if re.search(r"named[^/]*\.(conf|zones)[^/]*$", n)}; base = next((x for t in conf.values() for x in re.findall(r'(?m)^\s*directory\s+"([^"]+)"', t)), "/var/named")
    for t in conf.values():
        t = re.sub(r"(?s)/\*.*?\*/", "", re.sub(r"(?m)(//|#).*$", "", t))
        for x in re.finditer(r'\bzone\s+"([^"]+)"[^{;]*\{', t):
            body, deep, i = "", 1, x.end()
            while i < len(t) and deep: deep += {"{": 1, "}": -1}.get(t[i], 0); body += t[i]; i += 1
            f = re.search(r'\bfile\s+"([^"]+)"', body)
            if not f or not re.search(r"\btype\s+(master|primary)\b", body): continue
            p = posixpath.normpath(posixpath.join(base, f[1])).lstrip("/"); text = F.get(p) or F.get("var/named/chroot/" + p)
            if text: Z[x[1].lower().rstrip(".")] = text
    return Z


def wm_accounts(F, have, taken):
    """Group the server's sites into accounts: by the user who owns the folder, or else by domain."""
    S, notes = wm_sites(F); Z = wm_zones(F); P = {}; sh = dict(l.split(":")[:2] for l in F.get("etc/shadow", "").splitlines() if l.count(":") > 1)
    for l in F.get("etc/passwd", "").splitlines():
        a = l.split(":")
        if len(a) == 7 and a[2].isdigit() and 500 <= int(a[2]) < 65000: P[a[0]] = a[5].rstrip("/") or "/"
    host = F.get("etc/hostname", "").strip().lower(); maps = [m for m in re.findall(r"(?:hash|lmdb|btree|texthash):/?(etc/postfix/[^\s,]+)", "\n".join(re.findall(r"(?m)^virtual_alias_maps\s*=(.*(?:\n[ \t]+.*)*)", F.get("etc/postfix/main.cf", ""))))] or ["etc/postfix/virtual"]
    V = {}
    for l in "\n".join(F.get(m, "") for m in maps).splitlines():
        a = l.split(None, 1)
        if len(a) == 2 and "@" in a[0] and not l.startswith("#"): V.setdefault(a[0].lower().rpartition("@")[2], []).append((a[0].lower().rpartition("@")[0], re.split(r"\s*,\s*|\s+", a[1].strip())))
    G = {}
    for n in sorted(S, key=lambda n: (n.count("."), n)):
        r = S[n]["root"]; o = max((u for u, h in P.items() if h not in ("/", "/var/www", "/home") and under(r, h)), key=lambda u: len(P[u]), default=None)
        g = o or next((k for k in G if k.startswith("@") and n.endswith("." + k[1:])), "@" + n); G.setdefault(g, []).append(n)
    for z in Z:                                  # domains that only had DNS or email here
        if z not in S and not any(z in s["alias"] for s in S.values()) and not re.search(r"(\.arpa|^localhost|^\.)$", z) and "." in z: G.setdefault("@" + z, []).append(z); S[z] = {"root": "/", "alias": set(), "admin": ""}
    out = []; every = set(S)
    for g, L in G.items():
        own = None if g.startswith("@") else g; home = P[own] if own else None; main = next((n for n in L if own and under(S[n]["root"], home) in ("public_html", "www", "htdocs", "web")), L[0])
        R = new_account(username(own, main, taken), next((S[n]["admin"] for n in L if "@" in S[n]["admin"] and "localhost" not in S[n]["admin"]), "")); taken.add(R["user"]); R["map"] = []; R["owner"] = own; R["mine"] = set(L); R["service"] = {"admin"}; R["files"] = False
        if own and home != "/home/" + R["user"]: R["notes"].append("The home folder was %s and is now /home/%s. Change it in any settings file that mentions it" % (home, R["user"]))
        for n in [main] + [x for x in L if x != main]:
            r = S[n]["root"]; rel = under(r, home) if own else None; fall = "public_html" if n == main else n; ty, p = ("main", None) if n == main else place(R, n, n in V); d = docroot(R, rel if rel not in (None, ".") else fall, fall, n); R["domains"].append((n, ty, d, p))
            if n in Z and ty != "sub": R["zones"][n] = Z[n]
            if r != "/" and not own:
                if r.lstrip("/") in have: R["map"].append((r.lstrip("/"), d)); R["files"] = True
                R["notes"].append("The files of %s were in %s and belong in /home/%s/%s here" % (n, r, R["user"], d))
            for a in sorted(S[n]["alias"]):
                a = a.removeprefix("www.")
                if a == n or a in every or a in [x[0] for x in R["domains"]] or re.fullmatch(cpanel.SERVICE + r"|admin(\..*)?", a): continue
                try: a = v_domain(a)
                except PanelError: continue
                if a.endswith("." + n):
                    if ty != "sub" and "." not in a[: -len(n) - 1]: R["domains"].append((a, "sub", d, n))
                elif ty != "sub": R["domains"].append((a, "alias", None, n)); R["mine"].add(a)
                else: R["notes"].append("The alias %s was not set up. Add it by hand if you need it" % a)
        if own and home.lstrip("/") in have: R["map"].append((home.lstrip("/"), ".")); R["files"] = True
        for n, ty, _, _ in list(R["domains"]):
            if ty not in ("main", "addon"): continue
            for local, to in V.get(n, []):
                for x in to:
                    b = x.replace("\\", "")
                    if b in P and local:
                        rel = under(P[b], home) if own else None; src = posixpath.normpath(posixpath.join(rel, "Maildir")) if rel else None
                        if not rel and P[b].lstrip("/") + "/Maildir" in have: src = "mail/.in/%s/%s" % (n, local); R["map"].append((P[b].lstrip("/") + "/Maildir", src))
                        add_box(R, n, local, sh.get(b, ""), 0, src)
                    elif "@" in b: add_forward(R, n, local, [b])
                    elif local: R["notes"].append("The address %s@%s went to %s on the old server and was not copied" % (local, n, b))
        R["cron"] = next((F[c] for c in ("var/spool/cron/crontabs/%s" % own, "var/spool/cron/tabs/%s" % own, "var/spool/cron/%s" % own) if own and c in F), "")
        for z in R["zones"].values(): R["ip"] |= set(re.findall(r"(?im)^(?:@|%s\.?)?\s+(?:\d+\s+)?(?:IN\s+)?A\s+([\d.]+)" % re.escape(main), z))
        if not R["files"]: R["notes"].append("This backup has no website files for %s. Copy them into its home folder" % R["user"])
        out.append(R)
    return out, notes, host


def wm_fill(path, R, u):
    home = "/home/" + u["username"]
    for src, to in sorted(R["map"], key=lambda x: x[1] != "."):
        run(["mkdir", "-p", "--", home + "/" + to], user=u); ex_ = ["--exclude=%s/%s" % (p + src, n) for n in SKIP for p in ("", "./")] if to == "." else []
        with open(path, "rb") as f:
            z = {b"\x1f\x8b": ["-z"], b"BZ": ["-j"]}.get(f.read(2), []); os.lseek(f.fileno(), 0, 0)      # tar reads the file itself, past our buffer
            p = subprocess.run(["tar", "-x", *z, "-C", home + "/" + to, "--no-same-owner", "--no-overwrite-dir", "--strip-components=%d" % len(src.split("/")), "--anchored", *ex_, "--no-wildcards", src], stdin=f, stderr=subprocess.PIPE, **as_user(u))
        if p.returncode: R["notes"].append("Some files could not be copied: " + p.stderr.decode("utf-8", "replace")[-300:])


def webmin(path, actor, password, email, package_id, dom, log):
    log("Reading the backup"); F, have, size = wm_read(path); L, notes, host = wm_accounts(F, have, {r["username"] for r in q("SELECT username FROM users")}); need(L, "That backup has no websites or DNS zones in it. Include the Apache, BIND, Postfix, Users and Groups, and Scheduled Cron Jobs modules")
    L = pick(L, dom, lambda R: [d for d, *_ in R["domains"]]); need(not password or len(L) == 1, "This backup holds %d accounts, and they can't share a password. Leave the password empty, or enter the domain of the one to move in" % len(L))
    need(shutil.disk_usage("/home").free > size * 1.2 + (1 << 29), "There isn't enough free disk space"); done = 0
    with tempfile.TemporaryDirectory(dir=cpanel.inbox(), prefix=".work-") as t:
        for R in L:
            busy = [d for d, *_ in R["domains"] if q1("SELECT 1 FROM domains WHERE name=?", d) or d == setting("hostname")]
            if busy and len(L) > 1: log("\nSkipped %s, because it is already set up here\n" % ", ".join(busy)); continue
            try: create(R, actor, password, email, package_id, log, t, lambda u, R=R: wm_fill(path, R, u)); done += 1
            except PanelError as e:
                if len(L) == 1: raise
                log("\n%s was not moved in: %s\n" % (R["domains"][0][0], e))
    need(done, "Nothing was moved in")
    for n in dict.fromkeys(notes): log("- " + n)
    log("- A Webmin backup never includes the contents of databases. Export each one on the old server, create it under Databases, and import the file there")


# ---------------------------------------------------------------- Plesk
def pk_read(path):
    """The accounts in a Plesk backup file, as {domain: (description, folder inside the backup)}, and the size of everything in it."""
    import xml.etree.ElementTree as ET
    D, names, size, enc = {}, {}, 0, False
    try:
        with tarfile.open(path, "r|*") as tf:
            for m in tf:
                n = clean_name(real_name(m)); size += m.size
                if not m.isfile(): continue
                names[n] = m.name
                if not n.endswith(".xml") or "/.discovered/" in "/" + n or m.size > 64 << 20: continue
                b = tf.extractfile(m).read()
                if b"<migration-dump" not in b[:4096] or b"<!ENTITY" in b: continue
                r = ET.fromstring(b); enc |= r.get("encryption-type", "none") != "none"
                for d in r.iter("domain"):
                    x = (d.get("name") or "").lower(); score = len(list(d.iter("cid")))
                    if x and (x not in D or score > D[x][2]): D[x] = (d, posixpath.dirname(n), score)
    except (tarfile.TarError, EOFError, OSError, ET.ParseError) as e: raise PanelError("That archive could not be read: %s" % str(e)[:200])
    need(D, "That is not a Plesk backup file. In Plesk, download the backup from Backup Manager as one file"); return D, names, size * 3, enc


def pk_pass(e):
    """A password from the backup: (plain text, hash), either of which can be empty."""
    if e is None or not (e.text or "").strip(): return "", ""
    t, v = e.get("type", "plain"), e.text.strip()
    if t == "plain": return ("", v) if re.fullmatch(HASH, v) else (v, "")
    return "", v if re.fullmatch(HASH + r"|\*[0-9A-F]{40}", v) else ""


def pk_zone(name, z):
    """Plesk's list of DNS records, written as a zone file."""
    out = ["$TTL 86400", "%s. IN SOA ns.%s. hostmaster.%s. 1 10800 3600 1209600 10800" % ((name,) * 3)]; quote = lambda v: " ".join('"%s"' % v[i:i + 250].replace("\\", "\\\\").replace('"', '\\"') for i in range(0, len(v) or 1, 250))
    for r in z.findall("dnsrec"):
        src, ty, v, opt = (re.sub(r"[\x00-\x1f;]" if k != "dst" else r"[\x00-\x1f]", " ", r.get(k) or "").strip() for k in ("src", "type", "dst", "opt"))
        if not re.fullmatch(r"[A-Za-z0-9_.*-]+", src) or ty not in ("A", "AAAA", "CNAME", "MX", "TXT", "SRV", "CAA", "NS"): continue
        if ty != "TXT" and ";" in v: continue
        out.append("%s. IN %s %s" % (src.rstrip("."), ty, quote(v) if ty == "TXT" else (opt + " " + v).strip()))
    return "\n".join(out) + "\n"


def pk_account(name, d, base, names, taken):
    main = v_domain(name); host = d.find("phosting"); sysu = host.find("preferences/sysuser") if host is not None else None; z = d.find("properties/dns-zone")
    R = new_account(username(sysu.get("name") if sysu is not None else "", main, taken), z.get("email", "") if z is not None else ""); R["parts"] = []; R["cids"] = {}; R["service"] = {"ipv4", "ipv6", "_domainkey", "_imap", "_imaps", "_pop3", "_pop3s", "_smtp", "_smtps", "lists", "ns1", "ns2"}; R["files"] = False
    old = "/var/www/vhosts/%s" % main; R["notes"].append("The home folder was %s and is now /home/%s. Change it in any settings file that mentions it" % (old, R["user"]))

    def archives(cid):
        """The archives a part of the backup points to. The folder is relative to the description, or to the whole backup."""
        L = []
        for f in cid.findall("content-file"):
            n = posixpath.join(cid.get("path") or "", (f.text or "").strip()); hit = next((names[p] for p in (posixpath.normpath(posixpath.join(base, n)), posixpath.normpath(n)) if p in names), None)
            if hit: L.append(hit)
            else: R["notes"].append("%s isn't in this file. Backups that only hold changes need the full one instead" % posixpath.basename(n))
        return L

    def site(e, n, ty, parent):
        h = e.find("phosting"); fall = "httpdocs" if ty == "main" else n
        if ty == "main": R["domains"].append((n, ty, docroot(R, h.get("www-root") if h is not None else "", fall, n), None))
        else: R["domains"].append((n, ty, docroot(R, h.get("www-root") if h is not None else "", fall, n), parent))
        if h is None: R["notes"].append("%s had no website of its own, or only sent visitors to another address. Add a redirect if you need one" % n)
        elif any((k.get("type") == "user-data") for k in h.findall("content/cid")):
            R["files"] = True; R["parts"] += [("home", a, "") for k in h.findall("content/cid") if k.get("type") == "user-data" for a in archives(k)]
        R["ip"] |= {i.text.strip() for i in e.iter("ip-address") if i.text}
        zz = e.find("properties/dns-zone")
        if ty != "sub" and zz is not None and zz.find("dnsrec") is not None: R["zones"][n] = pk_zone(n, zz)
        ms = e.find("mailsystem")
        if ms is None or ty == "sub": return
        for k in ms.findall("content/cid"):
            if k.get("type") == "domainmail": R["parts"] += [("mail", a, n) for a in archives(k)]
        for u in ms.findall("mailusers/mailuser"):
            loc = (u.get("name") or "").lower(); box = u.find("preferences/mailbox"); on = box is not None and box.get("enabled") == "true"
            if on:
                pw, h2 = pk_pass(u.find("properties/password")); kb = u.get("mailbox-quota") or ""; add_box(R, n, loc, crypt_pw(pw) if pw else h2, -(-int(kb) // 1048576) if kb.isdigit() else 0, "mail/.in/%s/%s/Maildir" % (n, loc))
                for k in box.findall("content/cid"):      # older versions keep one archive for each mailbox
                    if k.get("type") == "mailbox" and k.get("referrer") != "true": R["parts"] += [("mail", a, n + ("" if k.get("offset") else "/" + loc + "/Maildir")) for a in archives(k)]
            if u.get("forwarding-enabled") != "false": add_forward(R, n, loc, [x.text or "" for x in u.findall("preferences/forwarding") + u.findall("preferences/redirect") + u.findall("preferences/mailgroup-member")])
            for x in u.findall("preferences/alias"):
                if x.text: add_forward(R, n, x.text.strip().lower(), [loc + "@" + n])
            if any(x.get("status") == "on" for x in u.iter("autoresponder")): R["notes"].append("The autoresponder of %s@%s was not copied" % (loc, n))
        c = ms.find("preferences/catch-all")
        if c is not None and c.text and "@" in c.text: add_forward(R, n, "", [c.text])

    site(d, main, "main", None); L = {(s.get("name") or "").lower(): s for s in d.findall("phosting/sites/site")}
    for n in sorted(L, key=lambda n: (n.count("."), n)):
        try: v_domain(n)
        except PanelError: R["notes"].append("%s was not set up. Add it by hand if you need it" % n); continue
        site(L[n], n, *place(R, n, L[n].find("mailsystem/mailusers/mailuser") is not None))
    kind = {n: t for n, t, _, _ in R["domains"]}
    for n, e in [(main, d)] + sorted(L.items()):
        for a in e.findall("preferences/domain-alias"):
            try: x = v_domain((a.get("name") or "").lower())
            except PanelError: continue
            if kind.get(n) in ("main", "addon"):
                R["domains"].append((x, "alias", None, n)); z = a.find("dns-zone")
                if z is not None and z.find("dnsrec") is not None: R["zones"][x] = pk_zone(x, z)
            else: R["notes"].append("The alias %s was not set up. Add it by hand if you need it" % x)
    # databases
    dbs, users, pgu = {}, {}, {}
    for b in d.findall("databases/database"):
        n = b.get("name") or ""
        if b.get("type") not in ("mysql", "postgresql"): R["notes"].append("The %s database %s was not copied" % (b.get("type"), n)); continue
        L2 = [a for k in b.findall("content/cid") if k.get("type") == "sqldump" for a in archives(k)]
        if b.get("type") == "postgresql":
            R["pgdbs"][n] = ""; R["cids"]["pg", n] = L2
            for x in b.findall("dbuser"): pgu[x.get("name")] = x; R["pggrants"].append((n, x.get("name")))
            continue
        dbs[n] = L2
        for u in b.findall("dbuser"): users.setdefault(u.get("name"), (u, set()))[1].add(n)
    for u in d.findall("databases/dbusers/dbuser"): users.setdefault(u.get("name"), (u, set()))[1].update(dbs)
    db_names(R, sorted(dbs), "database", R["dbs"]); db_names(R, sorted(filter(None, users)), "database user", R["dbusers"])
    for n, L2 in dbs.items(): R["cids"][n] = L2
    L2, R["pgdbs"] = sorted(R["pgdbs"]), {}; db_names(R, L2, "PostgreSQL database", R["pgdbs"]); db_names(R, sorted(filter(None, pgu)), "PostgreSQL user", R["pgusers"])
    for n in R["pgusers"]: pw, h2 = pk_pass(pgu[n].find("password")); R["pgpw"][n] = pw or (h2 if re.fullmatch(cpanel.PGHASH, h2) else "")
    for n in R["dbusers"]:
        u, on = users[n]; pw, h2 = pk_pass(u.find("password")); R["hash"][n] = hashed(pw) if pw else h2 if h2.startswith("*") else ""; R["grants"] += [(R["dbs"][x], R["dbusers"][n], ["SELECT"] if u.get("role") == "readOnly" else "ALL") for x in sorted(on)]
        if not R["hash"][n]: R["notes"].append("The database user %s needs a new password. Set it under Databases and in the site's settings file" % R["dbusers"][n])
    # scheduled tasks
    for t in sysu.iter("scheduled-task") if sysu is not None else []:
        c = " ".join(x for x in (re.sub(r"[\x00-\x1f]", " ", t.get(k) or "").strip() for k in ("command", "arguments")) if x); w = [t.get(k) or "*" for k in ("minute", "hour", "day-of-month", "month", "day-of-week")]
        if not c or not all(re.fullmatch(r"[0-9A-Za-z*,/-]+", x) for x in w): continue
        if t.get("type") != "exec": R["notes"].append("The scheduled task \"%s\" is of a kind FreePanel doesn't have, and was not copied" % c[:120]); continue
        c = re.sub(r"/opt/plesk/php/[\d.]+/bin/php", "/usr/bin/php", c).replace(old + "/", "/home/%s/" % R["user"]); R["cron"] += "%s%s %s\n" % ("" if t.get("is-active") != "false" else "#off ", " ".join(w), c)
    if not R["files"]: R["notes"].append("This backup has no website files for %s. Copy them into its home folder" % R["user"])
    return R


def pk_pipe(tf, member, args, **kw):
    """Unpack one of the archives inside the backup."""
    with tf.extractfile(member) as f:
        head = f.read(4); f.seek(0); z = ["-z"] if head[:2] == b"\x1f\x8b" else ["--zstd"] if member.endswith(("zst", "zstd")) or head == b"\x28\xb5\x2f\xfd" else ["-j"] if head[:2] == b"BZ" else []
        p = subprocess.Popen(["tar", *args[:1], *z, *args[1:]], stdin=subprocess.PIPE, stderr=subprocess.PIPE, **kw)
        try: shutil.copyfileobj(f, p.stdin, 1 << 20); p.stdin.close()
        except BrokenPipeError: pass
        err = p.stderr.read().decode("utf-8", "replace"); p.stderr.close(); return "" if p.wait() == 0 else err[-300:] or "failed"


def pk_fill(path, R, u, t):
    home = "/home/" + u["username"]; ex_ = [a for n in SKIP for a in ("--exclude=" + n, "--exclude=./" + n)]
    if R["domains"][0][2] != "public_html": run(["rm", "-f", "--", home + "/public_html/index.html"], user=u); run(["rmdir", "--", home + "/public_html"], user=u, check=False)
    with tarfile.open(path, "r:*") as tf:
        for what, m, dom in dict.fromkeys(R["parts"]):
            to = home + ("/mail/.in/" + dom if what == "mail" else ""); run(["mkdir", "-p", "--", to], user=u)
            bad = pk_pipe(tf, m, ["-x", "-C", to, "--no-same-owner", "--no-overwrite-dir", "--anchored", *(ex_ if what == "home" else [])], stdout=subprocess.DEVNULL, **as_user(u))
            if bad: R["notes"].append("Some files could not be copied: " + bad)
        for n, L in R["cids"].items():
            for m in L[:1]:
                f = tempfile.mktemp(suffix=".sql", dir=t)
                with open(f, "xb") as o: bad = pk_pipe(tf, m, ["-x", "-O"], stdout=o)
                pg = isinstance(n, tuple); old = n[1] if pg else n
                if bad: R["notes"].append("The database %s could not be read: %s" % (old, bad))
                else: R["pgdumps" if pg else "dumps"][old] = f


def plesk(path, actor, password, email, package_id, dom, log):
    log("Reading the backup. Large ones take a while"); D, names, size, enc = pk_read(path); every = lambda n: [n] + [(s.get("name") or "").lower() for s in D[n][0].findall("phosting/sites/site")]; tops = pick(sorted(D), dom, every)
    need(not password or len(tops) == 1, "This backup holds %d accounts, and they can't share a password. Leave the password empty, or enter the domain of the one to move in" % len(tops)); need(shutil.disk_usage("/home").free > size + (1 << 29), "There isn't enough free disk space")
    taken, done = {r["username"] for r in q("SELECT username FROM users")}, 0
    with tempfile.TemporaryDirectory(dir=cpanel.inbox(), prefix=".work-") as t:
        for n in tops:
            R = pk_account(n, D[n][0], D[n][1], names, taken); taken.add(R["user"])
            if enc: R["notes"].append("The passwords in this backup are encrypted, so mailboxes and database users need new ones")
            busy = [d for d, *_ in R["domains"] if q1("SELECT 1 FROM domains WHERE name=?", d) or d == setting("hostname")]
            if busy and len(tops) > 1: log("\nSkipped %s, because it is already set up here\n" % ", ".join(busy)); continue
            create(R, actor, password, email, package_id, log, t, lambda u, R=R: pk_fill(path, R, u, t)); done += 1
    need(done, "Nothing was moved in")


# ---------------------------------------------------------------- API
def folder(kind): v_choice(kind, KINDS, "Panel"); d = cpanel.inbox() + ("" if kind == "cpanel" else "/" + kind); os.makedirs(d, 0o700, exist_ok=True); return d
def stored(kind, name): d = folder(kind); need(isinstance(name, str) and re.fullmatch(NAME, name), "Choose a .tar.gz file"); return d + "/" + name


@api("admin.migrate", role="admin")
def migrate_list(ctx, kind):
    d = folder(kind); L = [(n, os.stat(d + "/" + n)) for n in os.listdir(d) if re.fullmatch(NAME, n)]
    return {"files": [{"name": n, "size": s.st_size, "ts": int(s.st_mtime)} for n, s in sorted(L)], "dir": d, "free": shutil.disk_usage(d).free}


@api("admin.migrate_upload", role="admin", raw=True)
def migrate_upload(ctx, req, rfile, wfile):
    kind, name, left = req["args"].get("kind"), req["args"].get("name"), int(req["length"]); p = stored(kind, name); need(not os.path.exists(p), "A file with that name is already here"); need(shutil.disk_usage(INBOX).free > left * 2 + (1 << 29), "There isn't enough free disk space for that file")
    tmp = INBOX + "/.up-" + gen_pw(12)
    try:
        with open(tmp, "xb") as f:
            while left:
                b = rfile.read(min(left, 1 << 20)); need(b, "The upload was cut off"); f.write(b); left -= len(b)
        os.rename(tmp, p)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)
    log_audit(ctx, "admin.migrate_upload", {"kind": kind, "name": name}); wfile.write(json.dumps({"ok": 1, "result": {"name": name}}).encode() + b"\n")


@api("admin.migrate_import", role="admin", audit=True)
def migrate_import(ctx, kind, name, package_id, password="", email="", domain=""):
    p = stored(kind, name); need(os.path.isfile(p), "That file is gone", 404); accounts.usable_package(ctx, package_id); email = v_email(email) if email else ""; a = ctx.actor; dom = v_domain(domain) if domain else ""
    if password or kind == "cpanel": v_password(password)
    if kind == "cpanel": fn = lambda log: cpanel.bring_in(p, a, password, email, package_id, log)
    else:
        def fn(log):
            {"virtualmin": virtualmin, "webmin": webmin, "plesk": plesk}[kind](p, a, password, email, package_id, dom, log)
            log("- Test the sites, then point their DNS here. Certificates are issued by themselves after that")
    return start_job(ctx.user["id"], "Move in " + name, fn)


@api("admin.migrate_delete", role="admin", audit=True)
def migrate_delete(ctx, kind, name): p = stored(kind, name); need(os.path.isfile(p), "That file is gone", 404); os.unlink(p)
