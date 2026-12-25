"""Bridges the panel to fileops.py (run as the account's user), plus SSH keys, cron, terminal and Git."""
import errno, json, os, pty, pwd, re, secrets, select, struct, subprocess, threading, time, fcntl, termios
from .core import *

OPS = {"list", "read", "write", "mkdir", "touch", "rename", "copy", "delete", "empty_trash", "chmod", "compress", "extract", "search", "du"}


def popen(user, **kw):
    return subprocess.Popen(["/usr/bin/python3", "-I", LIB + "/fileops.py"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd="/",
                            env={"HOME": home(user), "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}, user=user["uid"], group=user["uid"], extra_groups=[], **kw)


def fop(user, op, **a):
    p = popen(user)
    try:
        out, _ = p.communicate(json.dumps(dict(a, op=op)).encode() + b"\n", timeout=600)
    except subprocess.TimeoutExpired:
        p.kill(); raise PanelError("That took too long and was stopped")
    try: r = json.loads(out)
    except ValueError: raise PanelError("The file operation failed")
    if "error" in r: raise PanelError(r["error"])
    return r["result"]


@api("files.op")
def files_op(ctx, op, **a):
    v_choice(op, OPS, "Operation")
    if op in ("write", "copy", "compress", "extract"): check_disk(ctx.user)
    r = fop(ctx.user, op, **a)
    if op not in ("list", "read", "search", "du"): log_audit(ctx, "files." + op, a)
    return r


@api("files.upload", raw=True)
def files_upload(ctx, req, rfile, wfile):
    check_disk(ctx.user)
    a, left = req["args"], int(req["length"])
    lim = limits_of(ctx.user)["disk_mb"]
    need(lim < 0 or ctx.user["disk_used"] + left < lim * 1048576, "That upload would put the account over its disk quota")
    p = popen(ctx.user)
    try:
        p.stdin.write(json.dumps({"op": "upload", "dir": a.get("dir", ""), "name": a["name"], "overwrite": a.get("overwrite") == "1", "size": left}).encode() + b"\n")
        while left:
            b = rfile.read(min(left, 1 << 20))
            if not b: break
            p.stdin.write(b); left -= len(b)
    except BrokenPipeError:
        while left:
            b = rfile.read(min(left, 1 << 20))
            if not b: break
            left -= len(b)
    try: p.stdin.close()
    except OSError: pass
    r = json.loads(p.stdout.read() or b'{"error":"Upload failed"}'); p.wait()
    if "error" in r: raise PanelError(r["error"])
    ex("UPDATE users SET disk_used=disk_used+? WHERE id=?", int(req["length"]), ctx.user["id"])
    log_audit(ctx, "files.upload", a)
    wfile.write(json.dumps({"ok": 1, "result": r["result"]}).encode() + b"\n")


@api("files.download", raw=True)
def files_download(ctx, req, rfile, wfile):
    p = popen(ctx.user)
    p.stdin.write(json.dumps({"op": "download", "path": req["args"].get("path", "")}).encode() + b"\n"); p.stdin.close()
    head = json.loads(p.stdout.readline() or b"{}")
    if "ok" not in head: raise PanelError(head.get("error", "Download failed"))
    wfile.write(json.dumps({"ok": 1, "stream": {"name": head["name"], "size": head["size"], "type": "application/octet-stream"}}).encode() + b"\n")
    try:
        while True:
            b = p.stdout.read(1 << 18)
            if not b: break
            wfile.write(b)
    except OSError: p.kill()
    p.wait()


# ---------------------------------------------------------------- directory privacy
@api("privacy.get")
def privacy_get(ctx, dir):
    return fop(ctx.user, "protect", dir=dir, list=True)


@api("privacy.set", audit=True)
def privacy_set(ctx, dir, user, password="", title=""):
    need(re.fullmatch(r"[A-Za-z0-9._-]{1,40}", user or ""), "Usernames use letters, digits, dots, hyphens and underscores")
    h = run(["htpasswd", "-niB", user], input=v_password(password) + "\n").stdout.strip().split(":", 1)[1] if password else None
    return fop(ctx.user, "protect", dir=dir, set={user: h}, title=title)


# ---------------------------------------------------------------- SSH
@api("ssh.get")
def ssh_get(ctx):
    out = []
    for k in fop(ctx.user, "keys")["keys"]:
        p = run(["ssh-keygen", "-lf", "-"], input=k + "\n", check=False).stdout.split()
        out.append({"line": k, "type": p[-1].strip("()") if p else "", "fingerprint": p[1] if len(p) > 1 else "invalid", "comment": " ".join(p[2:-1])})
    port = "22"
    m = re.search(r"^port (\d+)", run(["sshd", "-T"], check=False).stdout, re.M)
    return {"keys": out, "shell": bool(ctx.user["shell"]), "host": setting("hostname"), "port": m.group(1) if m else port, "user": ctx.user["username"]}


@api("ssh.key_add", audit=True)
def ssh_key_add(ctx, line):
    line = v_str(line, "Public key", 8000)
    need(re.fullmatch(r"(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)|sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com) [A-Za-z0-9+/=]+( .{0,200})?", line), "Paste the contents of a .pub file")
    need(run(["ssh-keygen", "-lf", "-"], input=line + "\n", check=False).returncode == 0, "That is not a valid public key")
    fop(ctx.user, "keys", add=line)


@api("ssh.key_delete", audit=True)
def ssh_key_delete(ctx, line):
    fop(ctx.user, "keys", remove=line)


# ---------------------------------------------------------------- cron
def cron_lines(user):
    return run(["crontab", "-u", user["username"], "-l"], check=False).stdout.splitlines()


def cron_write(user, lines):
    run(["crontab", "-u", user["username"], "-"], input="\n".join(lines) + "\n")


def cron_parse(l):
    m = re.match(r"^\s*(@\w+|(?:\S+\s+){4}\S+)\s+(.+)$", l)
    return {"line": l, "when": re.sub(r"\s+", " ", m.group(1)), "command": m.group(2)} if m and not l.lstrip().startswith("#") and not re.match(r"^\s*\w+\s*=", l) else None


@api("cron.list")
def cron_list(ctx):
    L = cron_lines(ctx.user)
    mt = next((l.split("=", 1)[1].strip().strip('"') for l in L if l.startswith("MAILTO=")), "")
    return {"jobs": [c for c in map(cron_parse, L) if c], "mailto": mt}


@api("cron.save", audit=True)
def cron_save(ctx, when, command, line=None):
    when = re.sub(r"\s+", " ", v_str(when, "Schedule", 100)); command = v_str(command, "Command", 2000)
    need(when in ("@hourly", "@daily", "@weekly", "@monthly", "@yearly", "@reboot") or re.fullmatch(r"(?:[0-9A-Za-z*/,-]+ ){4}[0-9A-Za-z*/,-]+", when), "Schedules have five fields: minute hour day month weekday")
    with LOCK:
        L, new = cron_lines(ctx.user), when + " " + command
        if line is not None:
            need(line in L, "That job changed. Reload the page"); L[L.index(line)] = new
        else: L.append(new)
        cron_write(ctx.user, L)


@api("cron.delete", audit=True)
def cron_delete(ctx, line):
    with LOCK:
        L = cron_lines(ctx.user); need(line in L, "That job no longer exists"); L.remove(line); cron_write(ctx.user, L)


@api("cron.mailto", audit=True)
def cron_mailto(ctx, email=""):
    with LOCK:
        L = [l for l in cron_lines(ctx.user) if not l.startswith("MAILTO=")]
        cron_write(ctx.user, ['MAILTO="%s"' % (v_email(email) if email else "")] + L)


# ---------------------------------------------------------------- terminal
class Term:
    def __init__(self, owner, user):
        self.id, self.owner, self.buf, self.base, self.seen = secrets.token_urlsafe(18), owner, b"", 0, time.time()
        self.cond, self.dead = threading.Condition(), False
        self.fd, s = pty.openpty()
        env = {"TERM": "xterm-256color", "LANG": "C.UTF-8", "PATH": "/usr/local/bin:/usr/bin:/bin"}
        if user:
            os.chown(os.ttyname(s), user["uid"], user["uid"])
            env.update(HOME=home(user), USER=user["username"], LOGNAME=user["username"], SHELL="/bin/bash")
            kw = dict(user=user["uid"], group=user["uid"], extra_groups=[], cwd=home(user))
        else:
            env.update(HOME="/root", USER="root", LOGNAME="root", SHELL="/bin/bash", PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"); kw = dict(cwd="/root")
        self.p = subprocess.Popen(["setsid", "-c", "/bin/bash", "-l"], stdin=s, stdout=s, stderr=s, env=env, **kw)
        os.close(s)
        threading.Thread(target=self.pump, daemon=True).start()

    def pump(self):
        while True:
            try: b = os.read(self.fd, 65536)
            except OSError: b = b""
            with self.cond:
                if b:
                    self.buf += b
                    if len(self.buf) > 400000: cut = len(self.buf) - 200000; self.buf = self.buf[cut:]; self.base += cut
                else: self.dead = True
                self.cond.notify_all()
            if not b: break
        self.p.wait(); os.close(self.fd); self.fd = -1

    def read(self, pos, wait=20):
        self.seen = time.time()
        with self.cond:
            if pos >= self.base + len(self.buf) and not self.dead: self.cond.wait(wait)
            pos = max(pos, self.base)
            return self.buf[pos - self.base:], self.base + len(self.buf), self.dead

    def kill(self):
        try: os.killpg(self.p.pid, 1)
        except OSError: pass
        try: self.p.kill()
        except OSError: pass


TERMS = {}


def reap_terms():
    for k, t in list(TERMS.items()):
        if t.dead or time.time() - t.seen > 300: t.kill(); TERMS.pop(k, None)


def close_terms(uid):
    for k, t in list(TERMS.items()):
        if t.owner == uid: t.kill(); TERMS.pop(k, None)


def open_term(ctx, user):
    reap_terms()
    need(sum(t.owner == ctx.user["id"] for t in TERMS.values()) < 5, "Too many open terminals")
    t = Term(ctx.user["id"], user); TERMS[t.id] = t
    return {"id": t.id}


def term(ctx, id):
    t = TERMS.get(id); need(t and t.owner == ctx.user["id"], "This terminal has closed", 404); return t


@api("term.open", audit=True)
def term_open(ctx):
    need(ctx.user["shell"], "Terminal access is not enabled for this account")
    return open_term(ctx, ctx.user)


@api("admin.term_open", role="admin", audit=True)
def admin_term_open(ctx, password):
    need(ctx.via == "session" and check_pw(password or "", ctx.actor["pw"]), "That password is not correct", 403)
    return open_term(ctx, None)


@api("term.read")
def term_read(ctx, id, pos=0):
    import base64
    b, p, dead = term(ctx, id).read(int(pos))
    return {"data": base64.b64encode(b).decode(), "pos": p, "closed": dead}


@api("term.write")
def term_write(ctx, id, data):
    t = term(ctx, id); need(isinstance(data, str) and len(data) < 100000 and not t.dead, "Closed")
    b = data.encode()
    while b: b = b[os.write(t.fd, b):]


@api("term.resize")
def term_resize(ctx, id, rows, cols):
    t = term(ctx, id)
    if not t.dead: fcntl.ioctl(t.fd, termios.TIOCSWINSZ, struct.pack("HHHH", v_int(rows, lo=2, hi=500), v_int(cols, lo=2, hi=1000), 0, 0))


@api("term.close")
def term_close(ctx, id):
    term(ctx, id).kill(); TERMS.pop(id, None)


# ---------------------------------------------------------------- Git
GENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new"}


@api("git.list")
def git_list(ctx):
    out = q("SELECT * FROM repos WHERE user_id=? ORDER BY dir", ctx.user["id"])
    for r in out:
        p = run(["git", "-C", home(ctx.user) + "/" + r["dir"], "log", "-1", "--format=%h%x09%an%x09%ct%x09%s"], user=ctx.user, check=False)
        r["head"] = p.stdout.strip().split("\t") if not p.returncode else None
    return out


@api("git.clone", audit=True)
def git_clone(ctx, url, dir, branch="", deploy=""):
    url = v_str(url, "Repository URL", 500)
    need(re.fullmatch(r"(https://|ssh://)[^\s]+|[A-Za-z0-9._-]+@[A-Za-z0-9.-]+:[^\s]+", url), "Use an https:// or SSH repository URL")
    dir = v_relpath(dir); need(dir, "Choose a folder")
    need(not branch or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", branch), "That branch name is not valid")
    deploy = v_str(deploy, "Deploy command", 1000, 0); check_disk(ctx.user); u = ctx.user

    def job(log):
        run_logged(["git", "clone", "--progress"] + (["-b", branch] if branch else []) + ["--", url, home(u) + "/" + dir], log, 1800, GENV, u)
        ex("INSERT INTO repos(user_id,url,dir,branch,deploy) VALUES(?,?,?,?,?)", u["id"], url, dir, branch, deploy)
        if deploy: run_logged(["bash", "-lc", deploy], log, 1800, None, u, home(u) + "/" + dir)
    return start_job(u["id"], "Clone " + url, job)


@api("git.pull", audit=True)
def git_pull(ctx, id):
    r, u = own("repos", id, ctx), ctx.user; d = home(u) + "/" + r["dir"]

    def job(log):
        run_logged(["git", "-C", d, "pull", "--ff-only"], log, 1800, GENV, u)
        if r["deploy"]: log("$ " + r["deploy"]); run_logged(["bash", "-lc", r["deploy"]], log, 1800, None, u, d)
    return start_job(u["id"], "Update " + r["dir"], job)


@api("git.delete", audit=True)
def git_delete(ctx, id):
    ex("DELETE FROM repos WHERE id=?", own("repos", id, ctx)["id"])
