"""Malware scan: looks through hosted files for known web shells, hidden code and changed WordPress files.

It is deliberately small: no signature database to keep in memory, so it runs on the smallest servers. It finds the common things, not everything."""
import json, os, re, threading, time, urllib.request
from .core import *

# Runs as the account, at idle priority.
HELPER = r'''
import hashlib, json, os, re, sys
A = json.load(sys.stdin); os.chdir(A["home"]); out, wp, n = [], [], 0
IN = rb"\$_(?:GET|POST|REQUEST|COOKIE|SERVER|FILES)\b"; RUN = rb"(?:eval|assert|system|passthru|shell_exec|exec|popen|proc_open|create_function)"
BAD = [(rb"(?:eval|assert|create_function)\s*\(\s*(?:@?\w+\s*\(\s*){0,5}(?:base64_decode|gzinflate|gzuncompress|gzdecode|str_rot13|hex2bin|convert_uudecode)\s*\(", "Runs hidden code"),
  (rb"(?<![\w>:$])" + RUN + rb"\s*\(\s*@?(?:(?:stripslashes|base64_decode|trim|urldecode|gzinflate|str_rot13)\s*\(\s*)*" + IN, "Runs commands sent by a visitor"), (IN + rb"\s*\[[^\]]{1,60}\]\s*\(\s*@?" + IN, "Runs commands sent by a visitor"),
  (rb"preg_replace\s*\(\s*(['\"])([/#~@|])[^'\"\n]{0,200}\2[a-z]*e[a-z]*\1\s*,\s*[^;]{0,80}\$_", "Runs commands sent by a visitor"), (rb"(?:Files" + rb"Man|c99" + rb"shell|r57" + rb"shell|b37" + rb"4k|IndoX" + rb"ploit|Anonymous" + rb"Fox|WSO" + rb"setcookie|ALFA TEa" + rb"M Shell|P\.A\.S\. Fork)", "Known web shell"),
  (rb"X5O!P%@AP\[4\\PZX54\(P\^\)7CC\)7\}\$" + rb"EICAR", "Test virus")]
ODD = [(rb"(?:chr\s*\(\s*\d+\s*\)\s*\.\s*){15,}", "Text hidden as character codes"), (rb"\$\{\s*['\"](?:\\x[0-9a-fA-F]{2}){3,}", "Names hidden as character codes"), (rb"(?<![\w>:$])" + RUN + rb"\s*\(\s*\$\{?\w+\s*\(\s*\$\w+\s*\(", "Runs code it builds itself")]
BAD = [(re.compile(a, re.I), b) for a, b in BAD]; ODD = [(re.compile(a, re.I), b) for a, b in ODD]
def add(level, p, what, b): out.append({"level": level, "path": p, "what": what, "sha": hashlib.sha256(b).hexdigest()})
for top in A["roots"]:
    for d, ds, fs in os.walk(top):
        ds[:] = [x for x in ds if not os.path.islink(d + "/" + x) and x not in (".git", "node_modules")]
        if "wp-includes" in ds and "wp-load.php" in fs: wp.append(d)
        for f in fs:
            p = d + "/" + f; e = f.lower().rsplit(".", 1)[-1]; code = e in ("php", "phtml", "phar", "inc", "php5", "php7", "php8", "suspected", "module"); pic = e in ("jpg", "jpeg", "png", "gif", "ico", "webp", "txt", "log", "css"); ht = f == ".htaccess"
            if not (code or pic or ht) or os.path.islink(p) or not os.path.isfile(p): continue
            try:
                with open(p, "rb") as h:
                    b = h.read(4 << 20) if code or ht else h.read(65536)
                    if os.fstat(h.fileno()).st_size > len(b): h.seek(-65536, 2) if os.fstat(h.fileno()).st_size > 65536 else None; b += b"\n" + h.read()
            except OSError: continue
            n += 1; hit = next((w for r, w in BAD if r.search(b)), None) if code or b"<?php" in b or b"EICAR" in b else None
            if hit: add(2, p, hit, b); continue
            if pic and e not in ("txt", "log", "css") and re.search(rb"<\?php\s[\s\S]{0,4000}?(?:\$|function|include|eval)", b): add(2, p, "PHP code inside a picture", b); continue
            if code:
                hit = next((w for r, w in ODD if r.search(b)), None)
                if hit: add(1, p, hit, b); continue
                if re.search(r"/wp-content/uploads/", p) and len(re.sub(rb"<\?php|\?>|//[^\n]*|/\*[\s\S]*?\*/|\s|exit;?|die;?", b"", b)) > 0: add(1, p, "PHP file in the uploads folder", b); continue
                if len(b) < 1500 and b"move_uploaded_file" in b and b"$_FILES" in b and not re.search(rb"(?i)require|include|namespace|session_start", b): add(1, p, "Lets anyone upload files", b); continue
            if ht and re.search(rb"(?is)HTTP_(?:REFERER|USER_AGENT)\}[^\n]*(?:google|bing|yahoo)[\s\S]{0,400}?RewriteRule[^\n]+https?://", b): add(1, p, "Sends visitors from search engines elsewhere", b)
print(json.dumps({"found": out[:500], "wp": wp, "files": n}))
'''
WP = r'''
import hashlib, json, os, sys
A = json.load(sys.stdin); os.chdir(A["home"]); C = A["sums"]; out = []
def sha(p): return hashlib.sha256(open(p, "rb").read()).hexdigest()
for f, want in C.items():
    if f.startswith("wp-content/") or not f.endswith((".php", ".js")): continue
    p = A["top"] + "/" + f
    if os.path.isfile(p) and hashlib.md5(open(p, "rb").read()).hexdigest() not in ([want] if isinstance(want, str) else want): out.append([1, p, "Differs from the original WordPress file", sha(p)])
for d in ("wp-admin", "wp-includes"):
    for r, ds, fs in os.walk(A["top"] + "/" + d):
        for f in fs:
            p = r + "/" + f; k = os.path.relpath(p, A["top"])
            if f.lower().endswith((".php", ".phtml", ".phar")) and k not in C and not os.path.islink(p): out.append([1, p, "Not part of WordPress, but among its own files", sha(p)])
print(json.dumps(out[:300]))
'''
VER = r'''
import json, re, sys
s = open(sys.argv[1] + "/wp-includes/version.php", encoding="utf-8", errors="replace").read(); g = lambda k: (re.search(r"\$" + k + r"\s*=\s*'([^']+)'", s) or [0, ""])[1]
print(json.dumps([g("wp_version"), g("wp_local_package") or "en_US"]))
'''
_one, _sums = threading.Lock(), {}


def as_user(u, code, *args, **a): return json.loads(run(["nice", "-n", "19", "ionice", "-c", "3", "python3", "-I", "-c", code, *args], input=json.dumps(a), user=u, timeout=4 * 3600).stdout)


def sums(v, loc):
    if (v, loc) not in _sums:
        need(re.fullmatch(r"[0-9.]{1,12}(-[A-Za-z0-9.-]{1,20})?", v) and re.fullmatch(r"[A-Za-z_]{2,12}", loc), "Unknown WordPress version")
        try:
            with urllib.request.urlopen(urllib.request.Request("https://api.wordpress.org/core/checksums/1.0/?version=%s&locale=%s" % (v, loc), headers={"User-Agent": "FreePanel"}), timeout=20) as f: _sums[v, loc] = json.load(f).get("checksums") or {}
        except (OSError, ValueError, AttributeError): return {}
    return _sums[v, loc]


def scan(u, log):
    with _one:
        roots = []
        for d in sorted({d["docroot"] for d in q("SELECT docroot FROM domains WHERE user_id=? AND docroot IS NOT NULL", u["id"])}):
            if not any(d.startswith(r + "/") for r in roots): roots.append(d)
        r = as_user(u, HELPER, home=home(u), roots=roots); F = {x["path"]: (x["level"], x["what"], x["sha"]) for x in r["found"]}; changed = []
        for top in r["wp"]:
            v, loc = as_user(u, VER, home(u) + "/" + top); C = sums(v, loc) if v else {}
            if C:
                for lv, p, w, s in as_user(u, WP, home=home(u), top=top, sums=C): F.setdefault(p, (lv, w, s))
            else: log("WordPress %s in %s could not be compared with the original files" % (v, top))
        old = {t["path"]: t for t in q("SELECT * FROM threats WHERE user_id=? AND state!='held'", u["id"])}
        for p, (lv, w, s) in F.items():
            o = old.pop(p, None)
            if o and o["sha"] == s: ex("UPDATE threats SET level=?, what=? WHERE id=?", lv, w, o["id"])      # known, and still ignored if it was
            else:
                if o: ex("DELETE FROM threats WHERE id=?", o["id"])
                ex("INSERT INTO threats(user_id,path,level,what,sha,state,ts) VALUES(?,?,?,?,?,'found',?)", u["id"], p, lv, w, s, int(time.time())); changed.append(p)
        for o in old.values(): ex("DELETE FROM threats WHERE id=?", o["id"])
        ex("INSERT INTO scans(user_id,ts,files) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET ts=excluded.ts, files=excluded.files", u["id"], int(time.time()), r["files"])
        n = q1("SELECT count(*) n FROM threats WHERE user_id=? AND state='found'", u["id"])["n"]; log("%s: %d files checked, %s" % (u["username"], r["files"], "%d to look at" % n if n else "nothing found"))


def scan_all(log):
    for u in q("SELECT * FROM users WHERE role!='admin' AND uid IS NOT NULL"):
        try: scan(u, log)
        except PanelError as e: log("%s: %s" % (u["username"], e))


def alarm():
    """What the alerts should say, by account."""
    return q("SELECT u.username, count(*) n, min(t.path) path FROM threats t JOIN users u ON u.id=t.user_id WHERE t.state='found' AND t.level=2 GROUP BY u.id")


@api("scan.list")
def scan_list(ctx): return {"found": q("SELECT id,path,level,what,state,ts FROM threats WHERE user_id=? ORDER BY state!='found', level DESC, path", ctx.user["id"]), "last": q1("SELECT ts,files FROM scans WHERE user_id=?", ctx.user["id"])}


@api("scan.start", audit=True)
def scan_start(ctx):
    need(not q1("SELECT 1 FROM jobs WHERE user_id=? AND status='running' AND title='Malware scan'", ctx.user["id"]), "A scan is already running")
    u = ctx.user; return start_job(u["id"], "Malware scan", lambda log: scan(u, log))


@api("scan.act", audit=True)
def scan_act(ctx, id, action):
    v_choice(action, ("hold", "ignore", "watch", "restore", "delete"), "Action"); t = q1("SELECT * FROM threats WHERE id=? AND user_id=?", id, ctx.user["id"]); need(t, "Not found", 404); u = ctx.user; kept = ".quarantine/%d" % t["id"]
    if action in ("ignore", "watch"): need(t["state"] != "held", "That file is in quarantine"); ex("UPDATE threats SET state=? WHERE id=?", "ignored" if action == "ignore" else "found", t["id"]); return
    if action == "hold":
        need(t["state"] != "held", "That file is already in quarantine"); need(run(["test", "-f", t["path"]], user=u, check=False).returncode == 0, "That file is gone. Scan again")
        run(["mkdir", "-p", "-m", "700", ".quarantine"], user=u); run(["mv", "-T", "--", t["path"], kept], user=u); run(["chmod", "400", kept], user=u); ex("UPDATE threats SET state='held' WHERE id=?", t["id"]); return
    need(t["state"] == "held", "Move it to quarantine first")
    if action == "restore": need(run(["test", "-e", t["path"]], user=u, check=False).returncode, "There is a new file with that name. Rename it first"); run(["mv", "-T", "--", kept, t["path"]], user=u); run(["chmod", "644", "--", t["path"]], user=u); ex("UPDATE threats SET state='ignored' WHERE id=?", t["id"])
    else: run(["rm", "-f", "--", kept], user=u); ex("DELETE FROM threats WHERE id=?", t["id"])


@api("admin.scan", role="admin")
def admin_scan(ctx): return {"nightly": setting("scan_on", "1") == "1", "accounts": q("SELECT u.id, u.username, s.ts, s.files, (SELECT count(*) FROM threats t WHERE t.user_id=u.id AND t.state='found' AND level=2) bad, (SELECT count(*) FROM threats t WHERE t.user_id=u.id AND t.state='found' AND level=1) odd, (SELECT count(*) FROM threats t WHERE t.user_id=u.id AND t.state='held') held FROM users u LEFT JOIN scans s ON s.user_id=u.id WHERE u.role!='admin' ORDER BY bad DESC, odd DESC, u.username")}


@api("admin.scan_start", role="admin", audit=True)
def admin_scan_start(ctx): need(not _one.locked(), "A scan is already running"); return start_job(ctx.user["id"], "Scan all accounts for malware", scan_all)


@api("admin.scan_save", role="admin", audit=True)
def admin_scan_save(ctx, nightly): set_setting("scan_on", "1" if nightly else "0")
