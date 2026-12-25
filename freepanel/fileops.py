#!/usr/bin/python3 -I
"""File operations for one hosting account.

This always runs as that account's own Unix user, never as root, so the kernel enforces what it may touch no matter
which paths or symlinks it is given. Protocol: one JSON line on stdin, raw upload data after it; JSON or raw bytes out.
"""
import json, os, shutil, stat, subprocess, sys, tarfile, time, zipfile

HOME = os.environ["HOME"]
MAX_EDIT = 5 * 1024 * 1024


class Err(Exception): pass


def P(rel, final_link=False):
    """Resolve a home-relative path, refusing to leave the home folder. final_link keeps a symlink itself as the target."""
    if not isinstance(rel, str) or "\0" in rel: raise Err("Invalid path")
    full = os.path.normpath(os.path.join(HOME, rel.lstrip("/")))
    base = os.path.realpath(HOME)
    chk = os.path.join(os.path.realpath(os.path.dirname(full)), os.path.basename(full)) if final_link and full != HOME else os.path.realpath(full)
    if chk != base and not chk.startswith(base + "/"): raise Err("That path is outside your home folder")
    return chk


def item(d, n):
    p = os.path.join(d, n); s = os.lstat(p); link = stat.S_ISLNK(s.st_mode)
    isdir = os.path.isdir(p)
    return {"name": n, "dir": isdir, "size": 0 if isdir else s.st_size, "mtime": int(s.st_mtime), "mode": "%o" % (s.st_mode & 0o7777), "link": os.readlink(p) if link else ""}


def names(a):
    d = P(a["dir"])
    if not isinstance(a.get("names"), list) or not a["names"]: raise Err("Select at least one item")
    for n in a["names"]:
        if not n or "/" in n or n in (".", ".."): raise Err("Invalid name")
    return [os.path.join(d, n) for n in a["names"]]


def free(p):
    """A path that does not exist yet, adding a number if needed."""
    if not os.path.lexists(p): return p
    b, e = os.path.splitext(p); i = 2
    while os.path.lexists("%s-%d%s" % (b, i, e)): i += 1
    return "%s-%d%s" % (b, i, e)


def op_list(a):
    d = P(a["dir"])
    out = [item(d, n) for n in os.listdir(d) if a.get("hidden") or not n.startswith(".")]
    out.sort(key=lambda i: (not i["dir"], i["name"].lower()))
    return {"dir": os.path.relpath(d, os.path.realpath(HOME)).replace(".", "", 1) if d == os.path.realpath(HOME) else os.path.relpath(d, os.path.realpath(HOME)), "items": out[:5000], "total": len(out)}


def op_read(a):
    p = P(a["path"])
    if os.path.getsize(p) > MAX_EDIT: raise Err("Files over 5 MB cannot be edited here. Download it instead")
    b = open(p, "rb").read()
    if b"\0" in b[:8192]: raise Err("This looks like a binary file")
    try: return {"content": b.decode("utf-8"), "encoding": "utf-8", "mtime": str(os.stat(p).st_mtime_ns)}
    except UnicodeDecodeError: return {"content": b.decode("latin-1"), "encoding": "latin-1", "mtime": str(os.stat(p).st_mtime_ns)}


def op_write(a):
    p = P(a["path"])
    if a.get("mtime") and os.path.exists(p) and str(os.stat(p).st_mtime_ns) != str(a["mtime"]): raise Err("This file changed on disk since you opened it. Reload it first")
    data = a["content"].encode(a.get("encoding") if a.get("encoding") in ("utf-8", "latin-1") else "utf-8")
    with open(p, "wb") as f: f.write(data)
    return {"mtime": str(os.stat(p).st_mtime_ns)}


def op_mkdir(a):
    os.makedirs(P(a["path"]), exist_ok=bool(a.get("ok")))


def op_touch(a):
    open(P(a["path"]), "x").close()


def op_rename(a):
    s, d = P(a["path"], True), P(a["to"], True)
    if os.path.lexists(d): raise Err("Something with that name already exists")
    if s == os.path.realpath(HOME): raise Err("Invalid path")
    os.rename(s, d)


def op_copy(a):
    d = P(a["to"])
    if not os.path.isdir(d): raise Err("The destination folder does not exist")
    for s in names(a):
        t = free(os.path.join(d, os.path.basename(s)))
        if (d + "/").startswith(os.path.realpath(s) + "/"): raise Err("A folder cannot be copied into itself")
        if a.get("move"): os.rename(s, t)
        elif os.path.isdir(s) and not os.path.islink(s): shutil.copytree(s, t, symlinks=True)
        else: shutil.copy2(s, t, follow_symlinks=False)


def op_delete(a):
    trash = os.path.join(HOME, ".trash")
    for s in names(a):
        if a.get("forever") or os.path.dirname(s) == os.path.realpath(trash):
            shutil.rmtree(s) if os.path.isdir(s) and not os.path.islink(s) else os.unlink(s)
        else:
            if s == trash: raise Err("Use “Empty trash” instead")
            os.makedirs(trash, 0o700, exist_ok=True)
            os.rename(s, free(os.path.join(trash, os.path.basename(s))))


def op_empty_trash(a):
    shutil.rmtree(os.path.join(HOME, ".trash"), ignore_errors=True)


def op_chmod(a):
    m = int(str(a["mode"]), 8)
    if m & ~0o777: raise Err("Use a mode between 000 and 777")
    for s in names(a):
        if os.path.islink(s): continue
        os.chmod(s, m)
        if a.get("recursive") and os.path.isdir(s):
            for r, ds, fs in os.walk(s):
                for n in ds: os.chmod(os.path.join(r, n), m)
                for n in fs:
                    if not os.path.islink(os.path.join(r, n)): os.chmod(os.path.join(r, n), m & 0o666)


def op_compress(a):
    d, src = P(a["dir"]), names(a)
    n = a["archive"]
    if "/" in n or not n.endswith((".zip", ".tar.gz")): raise Err("Archive names end in .zip or .tar.gz")
    out = free(os.path.join(d, n))
    if n.endswith(".zip"): cmd = ["zip", "-qry", out, "--"] + ["./" + os.path.basename(s) for s in src]
    else: cmd = ["tar", "-czf", out, "--"] + ["./" + os.path.basename(s) for s in src]
    p = subprocess.run(cmd, cwd=d, capture_output=True, text=True)
    if p.returncode: raise Err(p.stderr[-300:] or "Could not create the archive")
    return {"name": os.path.basename(out)}


def op_extract(a):
    p, d = P(a["path"]), P(a["to"])
    os.makedirs(d, exist_ok=True)
    if p.lower().endswith(".zip"):
        with zipfile.ZipFile(p) as z: z.extractall(d)
    elif p.lower().endswith((".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz")):
        with tarfile.open(p) as t: t.extractall(d, filter="data")
    else: raise Err("Supported archives: zip, tar, tar.gz, tar.bz2, tar.xz")


def op_search(a):
    base, needle, out, end = P(a["dir"]), a["query"].lower(), [], time.time() + 15
    if not needle: raise Err("Enter something to search for")
    for r, ds, fs in os.walk(base):
        for n in ds + fs:
            hit = needle in n.lower()
            p = os.path.join(r, n)
            if not hit and a.get("content") and n in fs and not os.path.islink(p) and os.path.isfile(p) and os.path.getsize(p) < 2_000_000:
                try: hit = needle.encode() in open(p, "rb").read().lower()
                except OSError: pass
            if hit: out.append({"path": os.path.relpath(p, os.path.realpath(HOME)), "dir": os.path.isdir(p)})
        if len(out) >= 500 or time.time() > end: break
    return {"items": out[:500]}


def op_du(a):
    p = subprocess.run(["du", "-B1", "-a", "-d1", "--", P(a["dir"])], capture_output=True, text=True, errors="replace")
    rows = [l.split("\t", 1) for l in p.stdout.splitlines()]
    base = rows.pop() if rows else ["0", ""]
    rows.sort(key=lambda r: -int(r[0]))
    return {"total": int(base[0]), "items": [{"name": os.path.basename(r[1]), "size": int(r[0]), "dir": os.path.isdir(r[1])} for r in rows[:200]]}


BEGIN, END = "# BEGIN FreePanel %s", "# END FreePanel %s"


def block(path, tag, lines):
    """Insert, replace or remove a marked block in a config file such as .htaccess."""
    old = open(path).read().splitlines() if os.path.exists(path) else []
    out, skip = [], False
    for l in old:
        if l == BEGIN % tag: skip = True
        elif l == END % tag: skip = False
        elif not skip: out.append(l)
    if lines: out = [BEGIN % tag] + lines + [END % tag] + out
    with open(path, "w") as f: f.write("\n".join(out) + ("\n" if out else ""))


def op_protect(a):
    """Password-protect a folder. users: {name: apr1/bcrypt hash}; an empty map removes protection."""
    d = P(a["dir"]); rel = os.path.relpath(d, os.path.realpath(HOME))
    if rel == ".": raise Err("Choose a folder inside a website")
    pw = os.path.join(HOME, ".htpasswds", rel.replace("/", "%"))
    users = {}
    if os.path.exists(pw):
        users = dict(l.strip().split(":", 1) for l in open(pw) if ":" in l)
    if a.get("list"): return {"users": sorted(users), "on": bool(users)}
    for k, v in (a.get("set") or {}).items():
        if v: users[k] = v
        else: users.pop(k, None)
    os.makedirs(os.path.dirname(pw), 0o700, exist_ok=True)
    with open(pw, "w") as f: f.write("".join("%s:%s\n" % i for i in users.items()))
    title = "".join(c for c in a.get("title", "") if c.isalnum() or c in " .-_")[:60] or "Restricted"
    block(os.path.join(d, ".htaccess"), "privacy", ['AuthType Basic', 'AuthName "%s"' % title, 'AuthUserFile "%s"' % pw, "Require valid-user"] if users else [])
    return {"users": sorted(users), "on": bool(users)}


def op_keys(a):
    p = os.path.join(HOME, ".ssh", "authorized_keys")
    lines = [l.strip() for l in open(p) if l.strip()] if os.path.exists(p) else []
    if a.get("add"): lines.append(a["add"])
    if a.get("remove"): lines = [l for l in lines if l != a["remove"]]
    if a.get("add") or a.get("remove"):
        os.makedirs(os.path.dirname(p), 0o700, exist_ok=True)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f: f.write("".join(l + "\n" for l in lines))
    return {"keys": lines}


def op_upload(a):
    p = P(os.path.join(a["dir"], a["name"]))
    if "/" in a["name"]: raise Err("Invalid name")
    if os.path.exists(p) and not a.get("overwrite"): p = free(p)
    tmp, left = p + ".part", int(a["size"])
    try:
        with open(tmp, "wb") as f:
            while left:
                b = sys.stdin.buffer.read(min(left, 1 << 20))
                if not b: raise Err("The upload was interrupted")
                f.write(b); left -= len(b)
        os.replace(tmp, p)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)
    return {"name": os.path.basename(p)}


def op_download(a):
    p = P(a["path"]); out = sys.stdout.buffer
    if os.path.isdir(p):
        out.write(json.dumps({"ok": 1, "name": os.path.basename(p) + ".tar.gz", "size": None}).encode() + b"\n"); out.flush()
        subprocess.run(["tar", "-cz", "-C", os.path.dirname(p), "--", "./" + os.path.basename(p)], stdout=out)
    else:
        with open(p, "rb") as f:
            out.write(json.dumps({"ok": 1, "name": os.path.basename(p), "size": os.fstat(f.fileno()).st_size}).encode() + b"\n")
            shutil.copyfileobj(f, out, 1 << 20)
    out.flush()


def main():
    os.umask(0o022)
    try:
        a = json.loads(sys.stdin.buffer.readline())
        r = globals()["op_" + a["op"]](a)
        if a["op"] != "download": print(json.dumps({"ok": 1, "result": r}))
    except Err as e: print(json.dumps({"error": str(e)}))
    except FileNotFoundError: print(json.dumps({"error": "That file or folder no longer exists"}))
    except FileExistsError: print(json.dumps({"error": "Something with that name already exists"}))
    except PermissionError: print(json.dumps({"error": "Permission denied"}))
    except (OSError, ValueError, KeyError, tarfile.TarError, zipfile.BadZipFile, shutil.Error, RuntimeError) as e:
        print(json.dumps({"error": str(e)[:300] or type(e).__name__}))


main()
