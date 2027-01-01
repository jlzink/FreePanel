"""End-to-end tests against an installed panel. Run as root ON a disposable test server: python3 e2e.py [section ...]
Each section makes its own hosting account, so sections can run side by side."""
import base64, ftplib, hashlib, hmac, http.client, imaplib, json, os, re, smtplib, socket, ssl, struct, subprocess, sys, threading, time, traceback, urllib.parse
from email.message import EmailMessage
CTX = ssl._create_unverified_context(); PW = "Test-Passw0rd-1"; UPW = "Tenant-Passw0rd-2"
IP = subprocess.run("ip -4 -o addr show eth0 | sed -n 's/.*inet \\([0-9.]*\\).*/\\1/p' | head -1", shell=True, capture_output=True, text=True).stdout.strip()
RES = []


def sh(c, **k): return subprocess.run(c, shell=True, capture_output=True, text=True, **k)
def outside(c):
    """Run a command from a separate network namespace, so the server sees it as a remote host."""
    n = "hdt%d" % os.getpid(); sh("ip netns add {0}; ip link add {0}a type veth peer name {0}b; ip link set {0}b netns {0}; ip addr add 10.213.7.1/24 dev {0}a; ip link set {0}a up; ip -n {0} addr add 10.213.7.2/24 dev {0}b; ip -n {0} link set {0}b up; ip -n {0} route add default via 10.213.7.1".format(n)); time.sleep(1)
    try: return sh("ip netns exec %s %s" % (n, c)).stdout
    finally: sh("ip netns del " + n)
def ok(name, cond, info=""):
    RES.append(bool(cond)); print(("  ok    " if cond else "  FAIL  ") + name + ("" if cond else "   -> " + str(info)[:500]), flush=True)


imap_login = imaplib.IMAP4_SSL.login
def login_again(self, user, password):
    """Reconnect once, as mail apps do: other sections make the mail server reload, which drops a sign-in caught in that instant."""
    try: return imap_login(self, user, password)
    except imaplib.IMAP4.abort: time.sleep(1); self.__init__(self.host, self.port, ssl_context=CTX); return imap_login(self, user, password)
imaplib.IMAP4_SSL.login = login_again


class Panel:
    def __init__(self, port=2083): self.port, self.cookie, self.bearer = port, "", ""
    def raw(self, method, path, body=None, headers=None):
        c = http.client.HTTPSConnection("127.0.0.1", self.port, context=CTX, timeout=90)
        h = {"X-FreePanel": "1", **({"Cookie": self.cookie} if self.cookie else {}), **({"Authorization": "Bearer " + self.bearer} if self.bearer else {}), **(headers or {})}
        c.request(method, path, body, {k: v for k, v in h.items() if v is not None}); r = c.getresponse(); b = r.read()
        if r.getheader("Set-Cookie"): self.cookie = r.getheader("Set-Cookie").split(";")[0]
        return r, b
    def __call__(self, call, **a): return json.loads(self.raw("POST", "/api/" + call, json.dumps(a))[1])
    def do(self, call, **a):
        r = self(call, **a)
        if "error" in r: raise AssertionError(call + ": " + r["error"])
        return r["result"]
    def job(self, call, **a):
        j = self.do(call, **a)["job"]
        for _ in range(600):
            r = self.do("me.jobs", id=j)
            if r["status"] != "running": return r
            time.sleep(.5)
        return r


def admin():
    p = Panel(2087); p.do("login", username="admin", password=PW); return p
def account(ad, name, dom, pkg="Unlimited"):
    pk = {p["name"]: p["id"] for p in ad.do("packages.list")["packages"]}
    old = [a for a in ad.do("accounts.list") if a["username"] == name]
    if old: ad.do("accounts.delete", id=old[0]["id"], confirm=name)
    r = ad.do("accounts.create", username=name, domain=dom, password=UPW, email="owner@example.com", package_id=pk[pkg])
    p = Panel(); p.do("login", username=name, password=UPW); p.id = r["id"]; p.main = p.do("domains.list")["domains"][0]["id"]; return p
def site(host, path="/", tls=False, headers=None, method="GET", body=None):
    c = http.client.HTTPSConnection("127.0.0.1", 443, context=CTX, timeout=30) if tls else http.client.HTTPConnection("127.0.0.1", 80, timeout=30)
    if tls:
        s = socket.create_connection(("127.0.0.1", 443), 30); c.sock = CTX.wrap_socket(s, server_hostname=host)
    c.request(method, path, body, {"Host": host, **(headers or {})}); r = c.getresponse(); b = r.read().decode("utf-8", "replace"); return r.status, b, r
def put(p, path, text): return p.do("files.op", op="write", path=path, content=text)


def t_auth(ad):
    p = account(ad, "tauth", "auth.test")
    r, b = Panel().raw("GET", "/"); ok("interface loads", r.status == 200 and b'data-portal="user"' in b); ok("CSP header", "default-src 'self'" in r.getheader("Content-Security-Policy", ""))
    r, _ = Panel(2087).raw("GET", "/xterm.js"); ok("terminal component served", r.status == 200, r.status)
    ok("no session is refused", Panel()("domains.list").get("code") == 401)
    ok("wrong password refused", Panel()("login", username="tauth", password="nope").get("code") == 401)
    ok("user cannot sign in to manager", Panel(2087)("login", username="tauth", password=UPW).get("code") == 403)
    ok("user cannot call admin API", p("admin.status").get("code") == 403); ok("user cannot list accounts", p("accounts.list").get("code") == 403)
    ad2 = admin(); ad2.port = 2083; ad2.cookie = ad2.cookie.replace("hd_admin", "hd_user"); ok("manager session is not valid on user port", ad2("me.info").get("code") == 401)
    r, b = p.raw("POST", "/api/me.info", "{}", {"X-FreePanel": None}); ok("cross-site style request refused", r.status == 403)
    r, _ = p.raw("GET", "/api/files.download?path=public_html/index.html", headers={"Sec-Fetch-Site": "cross-site"}); ok("cross-site download refused", r.status == 403)
    for bad in ("/../web.py", "/%2e%2e/web.py", "/index.html/../../core.py"): ok("static traversal " + bad, Panel().raw("GET", bad)[0].status == 404)
    t = p.do("me.token_create", name="ci")["token"]; q = Panel(); q.bearer = t; ok("API token works", q.do("me.info")["username"] == "tauth"); ok("token cannot make tokens", "error" in q("me.token_create", name="x"))
    p.do("me.token_delete", id=p.do("me.sessions")["tokens"][0]["id"]); ok("revoked token refused", q("me.info").get("code") == 401)
    s = p.do("me.2fa_start"); ok("2FA QR image", s["qr"].startswith("data:image/png;base64,iVBOR"))
    def code(o=0): h = hmac.new(base64.b32decode(s["secret"]), struct.pack(">Q", int(time.time() // 30) + o), hashlib.sha1).digest(); k = h[-1] & 15; return "%06d" % ((struct.unpack(">I", h[k:k + 4])[0] & 0x7fffffff) % 10**6)
    c = code(-1); p.do("me.2fa_enable", code=c); n = Panel(); ok("2FA asked for", n.do("login", username="tauth", password=UPW).get("need_code")); ok("2FA code cannot be replayed", "error" in n("login", username="tauth", password=UPW, code=c))
    ok("2FA sign-in", "result" in n("login", username="tauth", password=UPW, code=code(1))); p.do("me.2fa_disable", password=UPW)
    ok("login-as ticket", True); tk = ad.do("accounts.login_as", id=p.id)["ticket"]; v = Panel(); v.do("ticket", ticket=tk); i = v.do("me.info"); ok("admin acts as account", i["username"] == "tauth" and i["actor"] == "admin"); ok("ticket works once", "error" in Panel()("ticket", ticket=tk)); ok("impersonator cannot change password", "error" in v("me.password", current=UPW, password="Another-Passw0rd"))
    p.do("me.password", current=UPW, password="Changed-Passw0rd-3"); ok("password change signs others out", v("me.info").get("code") == 401); ok("new password works", "result" in Panel()("login", username="tauth", password="Changed-Passw0rd-3")); ok("old one does not", "error" in Panel()("login", username="tauth", password=UPW))
    ad.do("accounts.modify", id=p.id, role="reseller", reseller_accounts=1); rs = Panel(2087); rs.do("login", username="tauth", password="Changed-Passw0rd-3")
    ok("reseller sees only own accounts", rs.do("accounts.list") == []); ok("reseller blocked from server calls", rs("admin.status").get("code") == 403); other = next((a for a in ad.do("accounts.list") if a["username"] != "tauth"), None)
    if other: ok("reseller cannot touch others", rs("accounts.modify", id=other["id"], password="Hacked-Passw0rd-1").get("code") == 404)
    pk = rs.do("packages.list")["packages"][0]["id"]; r = rs.do("accounts.create", username="tresold", domain="resold.test", password=UPW, email="a@example.com", package_id=pk); ok("reseller creates account", r["id"])
    ok("reseller account limit", "error" in rs("accounts.create", username="tresold2", domain="resold2.test", password=UPW, email="a@example.com", package_id=pk)); ok("reseller cannot promote", "error" in rs("accounts.modify", id=r["id"], role="reseller")); rs.do("accounts.delete", id=r["id"], confirm="tresold"); ok("home removed", not os.path.exists("/home/tresold"))
    ad.do("accounts.delete", id=p.id, confirm="tauth"); ok("audit log recorded", any(a["action"] == "accounts.delete" for a in ad.do("admin.audit"))); ok("passwords not in audit", UPW not in json.dumps(ad.do("admin.audit")))


def t_web(ad):
    p = account(ad, "tweb", "web.test"); d = p.main
    s, b, _ = site("web.test"); ok("site answers", s == 200 and "This site is ready" in b, (s, b)); ok("www alias", site("www.web.test")[0] == 200); ok("HTTPS", site("web.test", tls=True)[0] == 200); ok("unknown host gets default page", "Nothing here yet" in site("nobody.test")[1])
    put(p, "public_html/i.php", "<?php echo posix_getpwuid(posix_geteuid())['name'],'|',PHP_VERSION,'|',ini_get('memory_limit');"); s, b, _ = site("web.test", "/i.php"); ok("PHP runs as the account", b.startswith("tweb|"), b)
    p.do("php.set", values={"memory_limit": 200}); ok("PHP setting applied", site("web.test", "/i.php")[1].endswith("|200M"), site("web.test", "/i.php")[1])
    put(p, "public_html/.htaccess", "RewriteEngine On\nRewriteRule ^pretty$ /i.php [L]\n"); ok(".htaccess rewriting", site("web.test", "/pretty")[1].startswith("tweb|"))
    sub = p.do("domains.add", type="sub", name="blog", parent=d)["id"]; ok("subdomain", site("blog.web.test")[0] == 200); p.do("domains.add", type="alias", name="webalias.test", parent=d); ok("alias shows same site", site("webalias.test", "/i.php")[1].startswith("tweb|"))
    ad2 = p.do("domains.add", type="addon", name="addon.test")["id"]; ok("addon domain", "addon.test" in site("addon.test")[1])
    p.do("domains.update", id=d, https_redirect=True, hsts=True); s, _, r = site("web.test", "/x"); ok("force HTTPS", s == 301 and r.getheader("Location") == "https://web.test/x", r.getheader("Location")); ok("HSTS", "max-age" in (site("web.test", tls=True)[2].getheader("Strict-Transport-Security") or ""))
    os.makedirs("/var/www/freepanel-acme/.well-known/acme-challenge", exist_ok=True); open("/var/www/freepanel-acme/.well-known/acme-challenge/tok", "w").write("proof"); ok("ACME challenge reachable despite redirect", site("web.test", "/.well-known/acme-challenge/tok")[1] == "proof", site("web.test", "/.well-known/acme-challenge/tok")[:2]); p.do("domains.update", id=d, https_redirect=False)
    r = p.job("ssl.issue", id=d); ok("certificate request explains missing DNS", r["status"] == "failed" and ("terms" in r["log"] or "does not point" in r["log"]), r)
    p.do("redirects.add", domain_id=d, path="/old", target="https://example.com/new?a=1", code=302); s, _, r = site("web.test", "/old"); ok("redirect", s == 302 and r.getheader("Location") == "https://example.com/new?a=1", (s, r.getheader("Location")))
    put(p, "public_html/404.html", "custom missing"); p.do("domains.errors", id=d, pages={"404": "/404.html"}); ok("custom error page", site("web.test", "/nope")[:2] == (404, "custom missing"))
    p.do("domains.mime", id=d, items=[{"type": "text/x-demo", "ext": "demo"}]); put(p, "public_html/a.demo", "x"); ok("MIME type", site("web.test", "/a.demo")[2].getheader("Content-Type") == "text/x-demo")
    p.do("files.op", op="mkdir", path="public_html/dir"); ok("no listing by default", site("web.test", "/dir/")[0] == 403); p.do("domains.update", id=d, indexes=True); ok("folder listing", site("web.test", "/dir/")[0] == 200)
    put(p, "public_html/p.png", "x"); p.do("domains.hotlink", id=d, on=True, allow="friend.test"); ok("hotlink blocked", site("web.test", "/p.png", headers={"Referer": "http://evil.test/"})[0] == 403); ok("hotlink own site ok", site("web.test", "/p.png", headers={"Referer": "http://web.test/a"})[0] == 200); ok("hotlink friend ok", site("web.test", "/p.png", headers={"Referer": "https://www.friend.test/a"})[0] == 200); ok("hotlink lookalike blocked", site("web.test", "/p.png", headers={"Referer": "http://web.test.evil.test/"})[0] == 403)
    p.do("domains.update", id=d, modsec=True); ok("firewall blocks attack", site("web.test", "/?q=" + urllib.parse.quote("<script>alert(1)</script>"))[0] == 403); ok("firewall allows normal", site("web.test", "/i.php?q=hello")[0] == 200, site("web.test", "/i.php?q=hello")[:2]); p.do("domains.update", id=d, modsec=False)
    p.do("ipblock.add", ip="127.0.0.1"); ok("IP blocker", site("web.test")[0] == 403); p.do("ipblock.delete", id=p.do("ipblock.list")[0]["id"]); ok("unblocked", site("web.test")[0] == 200)
    p.do("privacy.set", dir="public_html/dir", user="vip", password="Vip-Passw0rd-1"); ok("directory privacy on", site("web.test", "/dir/")[0] == 401); ok("directory privacy login", site("web.test", "/dir/", headers={"Authorization": "Basic " + base64.b64encode(b"vip:Vip-Passw0rd-1").decode()})[0] == 200); p.do("privacy.set", dir="public_html/dir", user="vip"); ok("privacy off", site("web.test", "/dir/")[0] == 200)
    sh("openssl req -x509 -newkey rsa:2048 -nodes -days 9 -subj /CN=custom-cert -keyout /tmp/k -out /tmp/c"); c, k = open("/tmp/c").read(), open("/tmp/k").read(); p.do("ssl.install", id=d, cert=c, key=k); x = socket.create_connection(("127.0.0.1", 443)); w = CTX.wrap_socket(x, server_hostname="web.test"); ok("custom certificate served", b"custom-cert" in w.getpeercert(True)); w.close()
    sh("openssl genrsa -out /tmp/k2 2048"); ok("mismatched key refused", "match" in p("ssl.install", id=d, cert=c, key=open("/tmp/k2").read()).get("error", ""))
    put(p, "public_html/.git/config" if not p.do("files.op", op="mkdir", path="public_html/.git") else "", "secret"); ok(".git hidden", site("web.test", "/.git/config")[0] == 403)
    # hostile input must neither break nor escape the generated configuration
    for call, a in (("redirects.add", dict(domain_id=d, path='/x" \n', target="http://a.test")), ("redirects.add", dict(domain_id=d, path="/x", target='http://a.test/" "')), ("domains.update", dict(id=d, docroot="../../etc")), ("domains.update", dict(id=d, docroot='x"\nInclude /etc/shadow')), ("domains.errors", dict(id=d, pages={"404": "/a b"})), ("domains.add", dict(type="addon", name="gmail.com")), ("domains.add", dict(type="addon", name="a\nb.test")), ("ipblock.add", dict(ip="1.2.3.4\nRequire all granted"))): ok("rejected: %s" % (call + " " + json.dumps(a)[:60]), "error" in p(call, **a))
    ok("Apache config still valid", "Syntax OK" in sh("apache2ctl configtest").stderr); p.do("domains.delete", id=ad2); ok("addon removed", "Nothing here yet" in site("addon.test")[1])
    sh("systemctl start freepanel-agent"); site("web.test"); v = p.do("stats.visitors", domain_id=d); ok("visitor stats", v["total"] > 10 and v["pages"]); r, b = p.raw("GET", "/api/stats.report?domain_id=%d" % d); ok("full statistics report", r.status == 200 and b"GoAccess" in b and "sandbox" in r.getheader("Content-Security-Policy"), (r.status, b[:300]))
    ad.do("accounts.suspend", id=p.id, on=True, reason="test"); ok("suspended page", site("web.test")[0] == 503 and "suspended" in site("web.test")[1], site("web.test")[:2]); ok("suspended session ended", p("me.info").get("code") == 401); ok("suspended cannot sign in", "suspended" in Panel()("login", username="tweb", password=UPW).get("error", "")); ad.do("accounts.suspend", id=p.id, on=False); ok("unsuspended", site("web.test")[0] == 200)


def t_isolation(ad):
    a, b = account(ad, "tiso1", "iso1.test"), account(ad, "tiso2", "iso2.test"); put(b, "public_html/config.php", "<?php $secret='victim-secret';"); vic = "/home/tiso2/public_html/config.php"
    put(a, "public_html/r.php", "<?php foreach(['%s','/var/lib/freepanel/panel.db','/etc/dovecot/freepanel.passwd','/etc/freepanel/ssl/server.key','/etc/shadow','/run/php/hd-tiso2-'.PHP_MAJOR_VERSION.'.'.PHP_MINOR_VERSION.'.sock'] as $f) echo @file_get_contents($f)===false?'no,':'LEAK:'.$f; $s=@stream_socket_client('unix:///run/php/hd-tiso2-'.PHP_MAJOR_VERSION.'.'.PHP_MINOR_VERSION.'.sock'); echo $s?'LEAK-fpm':'no,'; $s=@stream_socket_client('unix:///run/freepanel/agent.sock'); echo $s?'LEAK-agent':'no'; echo @scandir('/home/tiso2')?'LEAK-dir':''; " % vic); r = site("iso1.test", "/r.php")[1]; ok("PHP cannot reach other accounts or secrets", "LEAK" not in r and r.count("no") >= 8, r)
    v = sh("ls /etc/php").stdout.split()[-1]
    put(a, "public_html/.htaccess", 'Options +FollowSymLinks\n<Files "x.txt">\nSetHandler "proxy:unix:/run/php/hd-tiso2-%s.sock|fcgi://localhost/"\n</Files>\n' % v); put(a, "public_html/x.txt", "<?php echo 'PWNED '.get_current_user().posix_geteuid(); readfile('%s');" % vic); r = site("iso1.test", "/x.txt"); ok("htaccess cannot use another account's PHP", "victim-secret" not in r[1] and "PWNED" not in r[1], r[:2])
    sh("runuser -u tiso1 -- ln -s %s /home/tiso1/public_html/link.txt; runuser -u tiso1 -- ln -s /home/tiso2 /home/tiso1/public_html/ld; runuser -u tiso1 -- ln -s / /home/tiso1/rootlink" % vic); ok("symlink over the web", "victim-secret" not in site("iso1.test", "/link.txt")[1] and site("iso1.test", "/ld/public_html/config.php")[0] in (403, 404))
    for path in ("../tiso2/public_html/config.php", "/../../etc/passwd", "public_html/link.txt", "rootlink/etc/passwd"): ok("file manager refuses " + path, "error" in a("files.op", op="read", path=path))
    r, body = a.raw("GET", "/api/files.download?path=rootlink/etc/passwd"); ok("download refuses symlink escape", b"root:" not in body, body[:200]); ok("write through symlink refused", "error" in a("files.op", op="write", path="rootlink/tmp/evil", content="x"))
    dom_b = b.main
    for c, x in (("dns.list", dict(domain_id=dom_b)), ("dns.save", dict(domain_id=dom_b, name="x", type="A", value="1.2.3.4")), ("domains.update", dict(id=dom_b, indexes=True)), ("ssl.issue", dict(id=dom_b)), ("mail.create", dict(domain_id=dom_b, local="x", password=UPW)), ("ftp.create", dict(local="x", domain_id=dom_b, password=UPW)), ("stats.visitors", dict(domain_id=dom_b)), ("domains.delete", dict(id=dom_b)), ("domains.add", dict(type="sub", name="x", parent=dom_b))): ok("no access to other account: " + c, a(c, **x).get("code") == 404, a(c, **x))
    ok("cannot claim subdomain of another account", "belongs" in a("domains.add", type="addon", name="shop.iso2.test").get("error", "")); ok("cannot claim server hostname", "error" in a("domains.add", type="addon", name="server.panel.test"))
    b.do("db.wizard", name="shop", user="shop", password="Shop-Passw0rd-1"); bd = b.do("db.list"); ok("no access to other database", a("db.delete", id=bd["databases"][0]["id"]).get("code") == 404); ok("cannot name database outside prefix", a.do("db.create", name="tiso2_x")["name"] == "tiso1_tiso2_x")
    r = a.do("db.wizard", name="d", user="u", password="Db-Passw0rd-11"); x = sh("mariadb -h 127.0.0.1 -u tiso1_u -pDb-Passw0rd-11 -e 'show databases; select * from mysql.user'"); ok("database user confined", "tiso2" not in x.stdout and x.returncode, x.stdout)
    ok("processes run separately", sh("runuser -u tiso1 -- cat /proc/$(pgrep -u freepanel -o)/environ").returncode != 0); ok("agent socket closed to users", sh("runuser -u tiso1 -- python3 -c \"import socket;s=socket.socket(socket.AF_UNIX);s.connect('/run/freepanel/agent.sock')\"").returncode != 0); ok("root CLI refused to users", sh("runuser -u tiso1 -- freepanel status").returncode != 0)


def t_ssh(ad):
    """An account without SSH access must not get a session, SFTP or a tunnel, by password or key."""
    n, d = "tnossh", "/tmp/tnossh"; p = account(ad, n, "nossh.test", "Standard")
    sh("rm -rf {0}; mkdir {0}; ssh-keygen -q -t ed25519 -N '' -f {0}/id; printf '#!/bin/sh\necho {1}\n' > {0}/ask; chmod 700 {0}/ask".format(d, UPW)); p.do("ssh.key_add", line=open(d + "/id.pub").read().strip())
    base = "-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=8 -o NumberOfPasswordPrompts=1 "
    how = {"key": "ssh -o BatchMode=yes -i %s/id " % d + base, "password": "SSH_ASKPASS=%s/ask SSH_ASKPASS_REQUIRE=force ssh -o PubkeyAuthentication=no " % d + base}

    def tunnel(k, port):
        """True if a tunnel to the private database port opens and the database answers through it."""
        s = subprocess.Popen("exec env " + how[k] + "-N -o ExitOnForwardFailure=yes -L %d:127.0.0.1:3306 %s@127.0.0.1" % (port, n), shell=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(24):
                if s.poll() is not None: return False, s
                try:
                    with socket.create_connection(("127.0.0.1", port), 2) as c: c.settimeout(3); return bool(c.recv(20)), s
                except OSError: time.sleep(.25)
            return False, s
        except BaseException: s.kill(); raise
    def tries(want, label, port):
        for i, k in enumerate(how):
            t, s = tunnel(k, port + i); s.kill(); s.wait(); ok("%s: tunnel by %s %s" % (label, k, "works" if want else "refused"), t == want)
            r = sh("env " + how[k] + n + "@127.0.0.1 whoami", stdin=subprocess.DEVNULL); ok("%s: command by %s %s" % (label, k, "works" if want else "refused"), (r.stdout.strip() == n) == want, r.stdout + r.stderr)
    member = lambda: n in sh("getent group freepanel-nossh").stdout.strip().split(":")[-1].split(",")
    ok("deny rule active", "freepanel-nossh" in sh("sshd -T | grep -i denygroups").stdout); ok("new account listed", member()); tries(False, "off", 23306)
    ad.do("accounts.modify", id=p.id, shell=True); ok("removed from list", not member()); tries(True, "on", 23316)
    t, s = tunnel("key", 23326); ok("tunnel open before switching off", t); ad.do("accounts.modify", id=p.id, shell=False)
    try: s.wait(8); cut = True
    except subprocess.TimeoutExpired: cut = False; s.kill()
    ok("switching off cuts open tunnels", cut); ok("listed again", member()); tries(False, "off again", 23336)
    ok("site still works", site("nossh.test")[0] == 200); c = ftplib.FTP_TLS(context=CTX, timeout=20); c.connect("127.0.0.1", 21); c.login(n, UPW); c.prot_p(); ok("FTP still works", "public_html" in c.nlst()); c.close()
    ad.do("accounts.delete", id=p.id, confirm=n); ok("deleted account leaves the list", not member())


def t_files(ad):
    p = account(ad, "tfiles", "files.test"); f = lambda op, **a: p.do("files.op", op=op, **a)
    data = os.urandom(3_000_000); r, b = p.raw("POST", "/api/files.upload?" + urllib.parse.urlencode(dict(dir="public_html", name="big ünï.bin")), data); ok("upload", r.status == 200, b); r, b = p.raw("GET", "/api/files.download?" + urllib.parse.urlencode(dict(path="public_html/big ünï.bin"))); ok("download matches", b == data); ok("upload owned by account", sh("stat -c %U '/home/tfiles/public_html/big ünï.bin'").stdout.strip() == "tfiles")
    f("mkdir", path="a"); f("mkdir", path="a/b"); f("touch", path="a/n.txt"); m = f("write", path="a/n.txt", content="héllo")["mtime"]; ok("timestamps survive JavaScript", isinstance(m, str)); ok("edit and read", f("read", path="a/n.txt")["content"] == "héllo"); f("write", path="a/n.txt", content="v2"); ok("stale edit refused", "changed on disk" in p("files.op", op="write", path="a/n.txt", content="old", mtime=str(int(m) - 1)).get("error", ""))
    f("copy", dir="a", names=["n.txt"], to="a/b"); f("rename", path="a/b/n.txt", to="a/b/m.txt"); ok("copy and rename", [i["name"] for i in f("list", dir="a/b")["items"]] == ["m.txt"])
    for ext in ("zip", "tar.gz"): n = f("compress", dir="", names=["a"], archive="x." + ext)["name"]; f("extract", path=n, to="out-" + ext); ok("compress/extract " + ext, os.path.exists("/home/tfiles/out-%s/a/b/m.txt" % ext))
    f("chmod", dir="a", names=["n.txt"], mode="600"); ok("chmod", oct(os.stat("/home/tfiles/a/n.txt").st_mode & 0o777) == "0o600"); f("delete", dir="a", names=["n.txt"]); ok("delete goes to trash", os.path.exists("/home/tfiles/.trash/n.txt")); ok("search", any(i["path"].endswith("m.txt") for i in f("search", dir="", query="héllo", content=True)["items"]) or any(i["path"].endswith("m.txt") for i in f("search", dir="", query="m.txt")["items"])); ok("disk usage", f("du", dir="")["total"] > 3_000_000)
    sh("cd /tmp && python3 - <<'X'\nimport tarfile,io\nt=tarfile.open('/home/tfiles/evil.tar','w')\ni=tarfile.TarInfo('../../tmp/pwned-tar');i.size=1;t.addfile(i,io.BytesIO(b'x'));t.close()\nX\nchown tfiles /home/tfiles/evil.tar"); ok("malicious archive refused", "error" in p("files.op", op="extract", path="evil.tar", to="e") and not os.path.exists("/tmp/pwned-tar"))
    p.do("ftp.create", local="dev", domain_id=p.main, password="Ftp-Passw0rd-1", dir="public_html"); import io
    def ftp(u, w): c = ftplib.FTP_TLS(context=CTX, timeout=20); c.connect("127.0.0.1", 21); c.login(u, w); c.prot_p(); return c
    c = ftp("dev@files.test", "Ftp-Passw0rd-1"); c.storbinary("STOR ftp.txt", io.BytesIO(b"via ftp")); ok("FTP upload is on the site", site("files.test", "/ftp.txt")[1] == "via ftp"); 
    try: c.cwd("/../.."); inside = "public_html" not in c.nlst()
    except ftplib.all_errors: inside = True
    ok("FTP account confined to folder", inside); c.close(); c = ftp("tfiles", UPW); ok("main account FTP", "public_html" in c.nlst()); c.close()
    try: q = ftplib.FTP(timeout=10); q.connect("127.0.0.1", 21); q.login("dev@files.test", "Ftp-Passw0rd-1"); bad = True
    except ftplib.all_errors: bad = False
    ok("FTP without TLS refused", not bad)
    p.do("cron.save", when="*/5 * * * *", command="echo hi > /dev/null"); j = p.do("cron.list")["jobs"]; ok("cron job", len(j) == 1 and "echo hi" in sh("crontab -u tfiles -l").stdout); p.do("cron.save", when="@daily", command="true", line=j[0]["line"]); ok("cron edit", p.do("cron.list")["jobs"][0]["when"] == "@daily"); ok("cron rejects newline", "error" in p("cron.save", when="* * * * *", command="a\n* * * * * b")); p.do("cron.delete", line="@daily true"); ok("cron delete", p.do("cron.list")["jobs"] == [])
    sh("rm -f /tmp/id*; ssh-keygen -q -t ed25519 -N '' -f /tmp/id"); p.do("ssh.key_add", line=open("/tmp/id.pub").read().strip()); r = sh("ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -i /tmp/id tfiles@127.0.0.1 whoami"); ok("SSH with key", r.stdout.strip() == "tfiles", r.stderr)
    t = p.do("term.open")["id"]; p.do("term.resize", id=t, rows=30, cols=100); p.do("term.write", id=t, data="echo me-$(whoami)-$((6*7)); tty\r"); out = b""; pos = 0
    for _ in range(12):
        r = p.do("term.read", id=t, pos=pos); pos = r["pos"]; out += base64.b64decode(r["data"])
        if b"me-tfiles-42" in out and b"/dev/pts" in out: break
    ok("terminal", b"me-tfiles-42" in out and b"/dev/pts" in out, out); q = account(ad, "tfiles2", "files2.test", "Starter"); ok("terminal not shared", q("term.read", id=t).get("code") == 404); ok("terminal needs shell access", "error" in q("term.open")); p.do("term.close", id=t)
    ok("root terminal needs password", "error" in ad("admin.term_open", password="wrong")); t = ad.do("admin.term_open", password=PW)["id"]; ad.do("term.write", id=t, data="id -un\r"); time.sleep(1.5); ok("root terminal", b"root" in base64.b64decode(ad.do("term.read", id=t)["data"])); ad.do("term.close", id=t)
    sh("rm -rf /home/tfiles/src.git; runuser -u tfiles -- sh -c 'export HOME=/home/tfiles; cd ~ && git init -q -b main src && cd src && git config user.email a@b.c && git config user.name x && echo one > page.txt && git add . && git commit -qm first'"); g = "ssh://tfiles@127.0.0.1/home/tfiles/src"; sh("cp /tmp/id /home/tfiles/.ssh/id_ed25519; chown tfiles: /home/tfiles/.ssh/id_ed25519; chmod 600 /home/tfiles/.ssh/id_ed25519")
    r = p.job("git.clone", url=g, dir="repo", deploy="cp page.txt ~/public_html/"); ok("git clone and deploy", r["status"] == "done" and site("files.test", "/page.txt")[1] == "one\n", r); sh("runuser -u tfiles -- sh -c 'cd /home/tfiles/src && echo two > page.txt && git -c user.email=a@b.c -c user.name=x commit -qam second'"); r = p.job("git.pull", id=p.do("git.list")[0]["id"]); ok("git pull deploys", site("files.test", "/page.txt")[1] == "two\n", r); ok("git ext:: refused", "error" in p("git.clone", url="ext::sh -c id", dir="z"))
    ok("package limit enforced", "limit" in [q("domains.add", type="addon", name="l%d.test" % i) for i in range(2)][1].get("error", ""))


def t_mail(ad):
    p = account(ad, "tmail", "mail1.test"); d = p.main
    for l in ("bob", "amy", "away"): p.do("mail.create", domain_id=d, local=l, password="Mail-Passw0rd-1", quota_mb=50)
    def send(frm, to, subj, body="hello", user="bob@mail1.test", port=587, extra=None):
        m = EmailMessage(); m["From"] = frm; m["To"] = to; m["Subject"] = subj; m["Message-ID"] = "<%s@mail1.test>" % os.urandom(8).hex(); m["Date"] = time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime()); m.set_content(body)
        s = smtplib.SMTP("127.0.0.1", 587, timeout=30) if port == 587 else smtplib.SMTP_SSL("127.0.0.1", 465, timeout=30, context=CTX)
        if port == 587: s.starttls(context=CTX)
        s.login(user, "Mail-Passw0rd-1"); s.send_message(m, frm, to); s.quit()
    def box(user, folder="INBOX", want="", tries=90):
        for _ in range(tries):
            try:
                i = imaplib.IMAP4_SSL("127.0.0.1", 993, ssl_context=CTX); i.login(user, "Mail-Passw0rd-1"); i.select(folder); ids = i.search(None, "ALL")[1][0].split(); L = [i.fetch(x, "(RFC822)")[1][0][1].decode("utf-8", "replace") for x in ids]; i.logout()
                if any(want in x for x in L): return next(x for x in L if want in x)
            except Exception as e: err = e
            time.sleep(.5)
        return ""
    send("bob@mail1.test", "amy@mail1.test", "first message"); m = box("amy@mail1.test", want="first message"); ok("send (587) and receive (IMAP)", m, sh("journalctl -t postfix/lmtp -t postfix/submission/smtpd -t dovecot -n 15 --no-pager").stdout[-900:]); ok("DKIM signed", "DKIM-Signature" in m and "d=mail1.test" in m, m[:600]); ok("stored in account's home as account", sh("find /home/tmail/mail/mail1.test/amy -type f -user tmail | wc -l").stdout.strip() != "0")
    send("bob@mail1.test", "amy@mail1.test", "over 465", port=465); ok("send (465)", box("amy@mail1.test", want="over 465"))
    try: send("amy@mail1.test", "bob@mail1.test", "forged"); ok("cannot send as someone else", False)
    except smtplib.SMTPException: ok("cannot send as someone else", True)
    s = smtplib.SMTP(IP, 25, timeout=20); s.ehlo("x.test"); s.mail("a@example.com"); c, _ = s.rcpt("victim@example.org"); ok("not an open relay", c >= 500, c); c, _ = s.rcpt("nosuch@mail1.test"); ok("unknown address rejected", c >= 500, c); s.close()
    try: s = smtplib.SMTP("127.0.0.1", 587, timeout=20); s.ehlo("x"); s.login("bob@mail1.test", "Mail-Passw0rd-1"); ok("no sign-in without TLS", False)
    except (smtplib.SMTPException, OSError): ok("no sign-in without TLS", True)
    s.close()
    p.do("mail.forward_add", domain_id=d, local="sales", dest="amy@mail1.test"); p.do("mail.list_save", domain_id=d, local="team", members="amy@mail1.test\naway@mail1.test"); p.do("mail.domain", domain_id=d, catchall="bob@mail1.test"); time.sleep(1)
    send("bob@mail1.test", "sales@mail1.test", "to-forwarder"); ok("forwarder", box("amy@mail1.test", want="to-forwarder")); send("bob@mail1.test", "team@mail1.test", "to-list"); ok("mailing list", box("amy@mail1.test", want="to-list") and box("away@mail1.test", want="to-list")); send("amy@mail1.test", "whatever@mail1.test", "to-catchall", user="amy@mail1.test"); ok("catch-all", box("bob@mail1.test", want="to-catchall")); ok("catch-all leaves real mailboxes alone", "to-forwarder" not in box("bob@mail1.test", want="to-catchall"))
    M = {x["local"]: x for x in p.do("mail.list")["mailboxes"]}; p.do("mail.filter_add", id=M["amy"]["id"], field="subject", op="contains", value='in"voice', action="folder", arg="Bills"); send("bob@mail1.test", "amy@mail1.test", 'in"voice 7'); ok("filter to folder", box("amy@mail1.test", "Bills", 'in"voice 7'))
    p.do("mail.autoreply", id=M["away"]["id"], on=True, subject="On holiday", body='Back "soon"\n.\nBye'); send("bob@mail1.test", "away@mail1.test", "are you there"); ok("auto-reply", 'Back "soon"' in box("bob@mail1.test", want="On holiday"))
    s = smtplib.SMTP(IP, 25, timeout=30); s.ehlo("x.test"); 
    try: s.sendmail("spam@example.com", ["amy@mail1.test"], "From: spam@example.com\r\nTo: amy@mail1.test\r\nSubject: gt\r\n\r\nXJS*C4JDBQADN1.NSBN3*2IDNEN*GTUBE-STANDARD-ANTI-UBE-TEST-EMAIL*C.34X\r\n"); ok("spam rejected", False, "accepted")
    except smtplib.SMTPException as e: ok("spam rejected", "5" in str(e)[:12] or "spam" in str(e).lower(), e)
    p.do("mail.update", id=M["away"]["id"], suspended=True); time.sleep(1.5)
    try: i = imaplib.IMAP4_SSL("127.0.0.1", 993, ssl_context=CTX); i.login("away@mail1.test", "Mail-Passw0rd-1"); ok("suspended mailbox", False)
    except imaplib.IMAP4.error: ok("suspended mailbox", True)
    i = imaplib.IMAP4_SSL("127.0.0.1", 993, ssl_context=CTX); i.login("amy@mail1.test", "Mail-Passw0rd-1"); ok("mailbox quota active", b"51200" in i.getquotaroot("INBOX")[1][1][0], i.getquotaroot("INBOX")); i.logout()
    pk = ad.do("packages.list")["packages"]; L = dict(pk[0]["limits"], mail_hour=3); ad("packages.save", name="tmail-low", limits=L); pid = [x["id"] for x in ad.do("packages.list")["packages"] if x["name"] == "tmail-low"][0]; ad.do("accounts.modify", id=p.id, package_id=pid)
    try: [send("bob@mail1.test", "amy@mail1.test", "n%d" % k) for k in range(5)]; ok("hourly sending limit", False)
    except smtplib.SMTPException as e: ok("hourly sending limit", "limit" in str(e), e)
    ok("delivery tracking", any(t["to"] == "amy@mail1.test" and t["status"] == "sent" for e in p.do("mail.track") for t in e["to"])); o = account(ad, "tmail2", "mail2.test"); ok("tracking is private", o.do("mail.track") == [])
    put(p, "public_html/m.php", "<?php var_dump(mail('amy@mail1.test','from-php','x','From: bob@mail1.test'));"); site("mail1.test", "/m.php"); ok("PHP mail()", box("amy@mail1.test", want="from-php"))
    c = http.client.HTTPSConnection("127.0.0.1", 443, context=CTX, timeout=30); c.request("GET", "/webmail/", headers={"Host": "server.panel.test"}); r = c.getresponse(); b = r.read().decode(); ck = "; ".join(x.split(";")[0] for x in r.headers.get_all("Set-Cookie") or []); tok = re.search(r'name="_token" value="([^"]+)"', b); ok("webmail loads", r.status == 200 and tok, (r.status, b[:300]))
    if tok:
        c.request("POST", "/webmail/?_task=login", urllib.parse.urlencode(dict(_task="login", _action="login", _token=tok[1], _user="amy@mail1.test", _pass="Mail-Passw0rd-1")), {"Host": "server.panel.test", "Cookie": ck, "Content-Type": "application/x-www-form-urlencoded"}); r = c.getresponse(); r.read(); ok("webmail sign-in", r.status == 302 and "_task=mail" in (r.getheader("Location") or ""), (r.status, r.getheader("Location")))
    s, b, h = site("mail1.test", "/webmail/"); ok("/webmail on a hosted site", s == 302 and h.getheader("Location") == "https://server.panel.test/webmail/", (s, h.getheader("Location"))); p.do("files.op", op="mkdir", path="public_html/webmail"); put(p, "public_html/webmail/index.html", "my own folder"); s, b, h = site("mail1.test", "/webmail/"); ok("a site's own webmail folder wins", s == 200 and "my own folder" in b, (s, b[:200])); sh("rm -rf /home/tmail/public_html/webmail")
    r = p.do("mail.deliverability", domain_id=d); ok("deliverability report", len(r) == 5)
    via = lambda: {l.split("=")[1].strip() for l in sh("postconf -P smtp/unix/inet_protocols relay/unix/inet_protocols").stdout.splitlines()}
    ok("mail leaves over IPv4 only", via() == {"ipv4"}, via()); ad.do("admin.settings_save", ip6="2001:db8::5"); ok("IPv6 allowed once an address is set", via() == {"all"}, via())
    ad.do("admin.settings_save", ip6=""); ok("back to IPv4 only", via() == {"ipv4"}, via())


class Relay:
    """A small mail relay that wants TLS and a password, standing in for services such as a provider's smart host."""
    def __init__(self, d):
        import socketserver
        sh("cd %s && openssl req -x509 -newkey rsa:2048 -nodes -days 2 -keyout ca.key -out ca.crt -subj /CN=FreePanel-test-CA -addext keyUsage=critical,keyCertSign,cRLSign && openssl req -newkey rsa:2048 -nodes -keyout r.key -out r.csr -subj /CN=relay.panel.test && printf 'subjectAltName=DNS:relay.panel.test\\nauthorityKeyIdentifier=keyid\\n' >x && openssl x509 -req -in r.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 2 -extfile x -out r.crt" % d)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); tls.load_cert_chain(d + "/r.crt", d + "/r.key"); got = self.got = []
        class H(socketserver.BaseRequestHandler):
            def handle(self):
                c = self.request; f = c.makefile("rb"); sec = user = None; say = lambda x: c.sendall(x.encode() + b"\r\n"); say("220 relay.panel.test ESMTP")
                while l := f.readline():
                    w = l.decode("utf-8", "replace").split(); v = (w or [""])[0].upper()
                    if v == "EHLO": say("250-relay.panel.test\r\n250 " + ("AUTH PLAIN LOGIN" if sec else "STARTTLS"))
                    elif v == "STARTTLS": say("220 go"); c = tls.wrap_socket(c, server_side=True); f = c.makefile("rb"); sec = True
                    elif v == "AUTH":
                        def ask(q): say("334 " + base64.b64encode(q).decode()); return f.readline().strip()
                        if w[1].upper() == "LOGIN": who = [base64.b64decode(w[2] if len(w) > 2 else ask(b"Username:")), base64.b64decode(ask(b"Password:"))]
                        else: who = base64.b64decode(w[2] if len(w) > 2 else ask(b"")).split(b"\0")[1:]
                        self.server.used.add(w[1].upper()); good = who == [b"relayuser", b"Relay key#1"]; user = "relayuser" if good else None; say("235 ok" if good else "535 no")
                    elif v == "DATA":
                        say("354 go"); m = b""
                        while (x := f.readline()) not in (b".\r\n", b""): m += x
                        got.append((bool(sec), user, m.decode("utf-8", "replace"))); say("250 ok")
                    elif v == "QUIT": say("221 bye"); return
                    else: say("250 ok" if user or v in ("RSET", "NOOP") else "530 sign in first")
        socketserver.ThreadingTCPServer.allow_reuse_address = True; self.srv = socketserver.ThreadingTCPServer(("127.0.0.1", 2587), H); self.srv.used = set(); self.srv.daemon_threads = True; self.srv.handle_error = lambda *a: None
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()


def t_relay(ad):
    import tempfile
    CA = "/usr/local/share/ca-certificates/freepanel-test.crt"; d = tempfile.mkdtemp(); r = Relay(d); p = account(ad, "trelay", "relay1.test"); [p.do("mail.create", domain_id=p.main, local=l, password="Mail-Passw0rd-1", quota_mb=50) for l in ("bob", "amy")]
    good = dict(relay_host="relay.panel.test", relay_port=2587, relay_user="relayuser", relay_password="Relay key#1"); conf = lambda k: sh("postconf -h " + k).stdout.strip()
    def send(to, subj):
        m = EmailMessage(); m["From"] = "bob@relay1.test"; m["To"] = to; m["Subject"] = subj; m["Date"] = time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime()); m["Message-ID"] = "<%s@relay1.test>" % os.urandom(8).hex(); m.set_content("hello")
        s = smtplib.SMTP("127.0.0.1", 587, timeout=30); s.starttls(context=CTX); s.login("bob@relay1.test", "Mail-Passw0rd-1"); s.send_message(m); s.quit()
    def wait(f, n=40):
        for _ in range(n):
            if x := f(): return x
            time.sleep(.5)
    sh("grep -q relay.panel.test /etc/hosts || echo 127.0.0.1 relay.panel.test >>/etc/hosts; cp /etc/hosts /var/spool/postfix/etc/hosts; postconf -e smtp_host_lookup=dns,native")
    try:
        e = ad("admin.relay_save", **good); ok("relay with an untrusted certificate refused", "certificate" in str(e.get("error")), e)
        sh("cp %s/ca.crt %s; update-ca-certificates" % (d, CA)); e = ad("admin.relay_save", **dict(good, relay_password="wrong-key")); ok("wrong relay password refused", "did not accept" in str(e.get("error")), e); ok("nothing saved after a refusal", not ad.do("admin.settings")["relay_host"] and conf("relayhost") == "")
        e = ad("admin.relay_save", **dict(good, relay_port=2588)); ok("unreachable relay refused", "Could not connect" in str(e.get("error")), e); ok("hosting accounts can't set a relay", "error" in p("admin.relay_save", **good))
        ad.do("admin.relay_save", **good); s = ad.do("admin.settings"); ok("relay saved", s["relay_host"] == "relay.panel.test" and s["relay_password_set"] and conf("relayhost") == "[relay.panel.test]:2587" and conf("smtp_tls_security_level") == "secure", s)
        ok("relay password stays private", "Relay key#1" not in json.dumps(s) and "0" == sh("sqlite3 /var/lib/freepanel/panel.db 'select 1' >/dev/null 2>&1; python3 -c \"import sqlite3;print(sqlite3.connect('/var/lib/freepanel/panel.db').execute('select count(*) from audit where detail like ?',('%Relay key%',)).fetchone()[0])\"").stdout.strip() and sh("stat -c '%a %U' /etc/postfix/freepanel/relay").stdout.strip() == "600 root")
        send("someone@outside.example.net", "through-relay"); m = wait(lambda: next((x for x in r.got if "through-relay" in x[2]), None)); ok("outgoing mail goes through the relay, encrypted and signed in", m and m[0] and m[1] == "relayuser", sh("journalctl -t postfix/smtp -n 6 --no-pager -o cat").stdout); print("  (sign-in methods used: %s)" % ", ".join(sorted(r.srv.used))); ok("relayed mail is DKIM signed", m and "d=relay1.test" in m[2])
        send("amy@relay1.test", "stays-here"); ok("mail between local mailboxes stays on the server", wait(lambda: "stays-here" in sh("cat /home/trelay/mail/relay1.test/amy/Maildir/new/* /home/trelay/mail/relay1.test/amy/Maildir/cur/* 2>/dev/null").stdout) and not any("stays-here" in x[2] for x in r.got))
        ad.do("admin.alerts_save", alert_from="bob@relay1.test"); sh("printf 'Subject: from-root\\n\\nx\\n' | sendmail someone@outside.example.net"); m = wait(lambda: next((x for x in r.got if "from-root" in x[2]), None)); ok("root's mail leaves with the alerts address", m and re.search(r"(?mi)^From:.*bob@relay1\.test", m[2]) and "root@server" not in re.search(r"(?mi)^From:.*", m[2])[0], m); ad.do("admin.alerts_save", alert_from=""); ok("  and that can be turned off", conf("smtp_generic_maps") == "")
        ad.do("admin.relay_save", **dict(good, relay_password="")); ok("empty password keeps the saved one", "Relay key#1" in open("/etc/postfix/freepanel/relay").read()); e = ad("admin.relay_save", **dict(good, relay_user="other", relay_password="")); ok("a new username needs its password", "error" in e, e)
        sh("rm -f %s; update-ca-certificates --fresh; postfix reload" % CA); time.sleep(1); send("someone@outside.example.net", "must-not-leave"); q = wait(lambda: [json.loads(l) for l in sh("postqueue -j").stdout.splitlines() if "outside.example.net" in l and "ertificate" in l]); ok("nothing is sent if the relay's certificate stops being valid", q and not any("must-not-leave" in x[2] for x in r.got), sh("postqueue -p; journalctl -t postfix/smtp -n 6 --no-pager -o cat").stdout)
        [sh("postsuper -d " + x["queue_id"]) for x in q or []]
    finally:
        ad("admin.relay_save", relay_host=""); sh("rm -f %s; update-ca-certificates --fresh; postconf -X smtp_host_lookup; postfix reload; sed -i /relay.panel.test/d /etc/hosts /var/spool/postfix/etc/hosts; rm -rf %s" % (CA, d)); r.srv.shutdown()
    ok("relay off again", conf("relayhost") == "" and conf("smtp_tls_security_level") == "may" and conf("smtp_sasl_auth_enable") == "no" and not os.path.exists("/etc/postfix/freepanel/relay") and not ad.do("admin.settings")["relay_password_set"])
    u = [j for j in ("gc", "cleandb") if os.path.exists("/usr/lib/systemd/system/roundcube-%s.service" % j)]; ok("webmail cleanup jobs run", all(sh("systemctl start roundcube-%s.service" % j).returncode == 0 for j in u), sh("journalctl -u 'roundcube-*' -n 8 --no-pager -o cat").stdout)


class Phone:
    """Stands in for ntfy and for an outside monitor."""
    def __init__(self):
        import http.server
        got = self.got = []; self.up = True; me = self
        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                b = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode(); 
                if me.up: got.append((self.headers.get("Title"), self.headers.get("Priority"), b))
                self.send_response(200 if me.up else 503); self.end_headers()
            def do_GET(self): got.append(("ping", self.path, "")); self.send_response(200); self.end_headers()
            def log_message(self, *a): pass
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 2595), H); threading.Thread(target=self.srv.serve_forever, daemon=True).start()


def t_alerts(ad):
    p = account(ad, "talert", "alert1.test"); [p.do("mail.create", domain_id=p.main, local=l, password="Mail-Passw0rd-1", quota_mb=50) for l in ("ops", "boss")]; ph = Phone(); was = ad.do("admin.settings")["admin_email"]
    box = lambda who: sh("cat /home/talert/mail/alert1.test/%s/Maildir/new/* /home/talert/mail/alert1.test/%s/Maildir/cur/* 2>/dev/null" % (who, who)).stdout
    def wait(f, n=60):
        for _ in range(n):
            if x := f(): return x
            time.sleep(.5)
    chk = lambda: ad.do("admin.alerts_check"); now = lambda: {a["key"]: a for a in ad.do("admin.alerts")["now"]}; told = lambda t: [x for x in ph.got if t in (x[0] or "")]
    mod = lambda c: sh("cd /usr/local/lib/freepanel && python3 -P -c 'import sys; sys.path.insert(0, \".\"); from freepanel import alerts; %s'" % c)
    try:
        ad.do("admin.settings_save", admin_email="ops@alert1.test"); sh("printf 'Subject: cron-report\n\nfrom a job\n' | sendmail root; printf 'Subject: to-postmaster\n\nx\n' | sendmail postmaster@server.panel.test")
        ok("root's mail reaches the administrator", wait(lambda: "cron-report" in box("ops")), sh("journalctl -t postfix/local -t postfix/cleanup -t postfix/lmtp -n 6 --no-pager -o cat").stdout); ok("postmaster's mail too", wait(lambda: "to-postmaster" in box("ops")))
        r = sh("postmap -q postmaster hash:/etc/aliases; newaliases"); ok("the system alias file is readable", "root" in r.stdout and not r.returncode and "key: value" not in r.stderr, r.stdout + r.stderr)
        ok("hosting accounts can't see alerts", "error" in p("admin.alerts")); ok("bad settings refused", all("error" in ad("admin.alerts_save", **x) for x in ({"alert_phone": "file:///etc/passwd"}, {"alert_email": "nobody"}, {"alert_disk": 5}, {"ip": "1.2.3.4"})))
        ad.do("admin.alerts_save", alert_on=True, alert_email="boss@alert1.test", alert_from="ops@alert1.test", alert_phone="http://127.0.0.1:2595/topic", alert_ping="http://127.0.0.1:2595/alive", alert_disk=85); chk(); ph.got.clear()
        r = ad.do("admin.alerts_test"); ok("test alert", "email" in r["sent"] and told("Test alert") and wait(lambda: "Test alert" in box("boss")) and "ops@alert1.test" in box("boss"), r)
        sh("systemctl stop pure-ftpd"); chk(); ok("a short stop stays quiet", "service:pure-ftpd" not in now()); chk(); chk(); ok("stopped service noticed", now().get("service:pure-ftpd", {}).get("title") == "FTP is not running", now()); ok("phone told, as urgent", [x[1] for x in told("FTP is not running")] == ["5"], ph.got); ok("title not repeated in the message", told("FTP is not running")[0][2].startswith("The service pure-ftpd"), ph.got); ok("email sent", wait(lambda: "FTP is not running" in box("boss")))
        chk(); ok("not told twice", len(told("FTP is not running")) == 1); sh("systemctl start pure-ftpd"); chk(); ok("told when solved", "service:pure-ftpd" not in now() and told("Solved: FTP"), ph.got); ok("kept in the history", any(a["key"] == "service:pure-ftpd" for a in ad.do("admin.alerts")["past"]))
        sh("systemctl disable --now fail2ban"); [chk() for _ in range(3)]; ok("switched-off services are ignored", "service:fail2ban" not in now()); sh("systemctl enable --now fail2ban"); e = {x["name"]: x["enabled"] for x in ad.do("admin.status")["services"]}; ok("every service is watched", all(e.values()), e)
        sh("mkdir -p /boot; mount -t tmpfs -o size=20m tmpfs /boot; head -c 18m /dev/zero >/boot/a"); chk(); a = now().get("disk:/boot"); ok("disk filling up", a and a["level"] == 1 and "90%" in a["detail"], now()); sh("head -c 1300k /dev/zero >/boot/b"); chk(); ok("told again when it gets worse", now()["disk:/boot"]["level"] == 2 and told("almost full"), now())
        sh("rm /boot/b; truncate -s 17m /boot/a; umount -l /nonexistent"); chk(); ok("no flapping at the limit", now().get("disk:/boot", {}).get("level") == 1, now()); sh("rm -f /boot/a"); chk(); ok("disk solved", "disk:/boot" not in now())
        crt = lambda days: (sh("openssl req -x509 -newkey rsa:2048 -nodes -days %d -subj /CN=alert1.test -addext subjectAltName=DNS:alert1.test -keyout /tmp/a.key -out /tmp/a.crt" % days), p.do("ssl.install", id=p.main, cert=open("/tmp/a.crt").read(), key=open("/tmp/a.key").read()), chk())
        crt(5); ok("expiring certificate noticed", "expires in" in now().get("cert:alert1.test", {}).get("title", ""), now()); crt(60); ok("replaced certificate solves it", "cert:alert1.test" not in now())
        job = lambda st, log: sh("python3 -c \"import sqlite3; c=sqlite3.connect('/var/lib/freepanel/panel.db', timeout=30); c.execute('insert into jobs(title,status,log,started,ended) values(?,?,?,1e10,1e10)', ('Nightly backup','%s','%s')); c.commit()\"" % (st, log))
        job("failed", "FAILED: no space left"); chk(); ok("failed backup noticed", "no space left" in now().get("backup", {}).get("detail", ""), now()); job("done", ""); chk(); ok("next good backup solves it", "backup" not in now())
        ph.up = False; sh("systemctl stop pure-ftpd"); [chk() for _ in range(3)]; w = ad.do("admin.alerts")["waiting"]; ph.up = True; chk(); ok("alerts wait while the phone service is down", w == 1 and ad.do("admin.alerts")["waiting"] == 0 and len([x for x in ph.got if x[0] == "FTP is not running"]) == 2, (w, ph.got)); sh("systemctl start pure-ftpd"); chk()
        n = len(ph.got); ad.do("admin.alerts_save", alert_on=False); sh("systemctl stop pure-ftpd"); [chk() for _ in range(3)]; ok("nothing is sent when alerts are off", len([x for x in ph.got[n:] if x[0] != "ping"]) == 0 and "service:pure-ftpd" in now()); sh("systemctl start pure-ftpd"); chk()
        mod("alerts.ping()"); ok("outside monitor contacted", ("ping", "/alive", "") in ph.got)
        sh("echo 240.0.0.1 stuck.test >>/etc/hosts; cp /etc/hosts /var/spool/postfix/etc/hosts; postconf -e smtp_host_lookup=dns,native; postfix reload; printf 'Subject: x\n\nx\n' | sendmail -f ops@alert1.test someone@stuck.test"); wait(lambda: any("stuck.test" in l and "delay_reason" in l for l in sh("postqueue -j").stdout.splitlines()))
        r = mod("print(alerts.check_mail()); alerts.QUEUE_WAIT = -1; print(alerts.check_mail())").stdout.splitlines(); ok("stuck mail noticed, after a while", len(r) == 2 and r[0] == "{}" and "Outgoing mail is stuck" in r[1] and "Reason" in r[1], (r, sh("postqueue -j").stdout))
        r = sh("journalctl -u freepanel-agent --since -10min --no-pager -o cat | grep -A12 Traceback").stdout; ok("no errors in the agent's log", not r, r)
    finally:
        ad("admin.alerts_save", alert_on=True, alert_email="", alert_from="", alert_phone="", alert_ping="", alert_disk=85); ad("admin.settings_save", admin_email=was); ph.srv.shutdown()
        sh("umount /boot; systemctl enable --now fail2ban pure-ftpd; postconf -X smtp_host_lookup; postfix reload; sed -i /stuck.test/d /etc/hosts /var/spool/postfix/etc/hosts; postsuper -d ALL; rm -f /tmp/a.key /tmp/a.crt")


class Flare:
    """Stands in for Cloudflare's API: two zones, their records, and a registrar."""
    def __init__(self):
        import http.server
        me = self; self.calls = []; self.down = False; self.price = "10.44"; self.buy = "ok"; self.bought = []; acc = {"id": "a" * 32, "name": "Test account"}; self.zones = [{"id": "z1", "name": "flare.test", "account": acc}, {"id": "z2", "name": "panel.test", "account": acc}]; self.n = 0
        self.rec = {"z1": [], "z2": []}; self.add = lambda z, **r: (setattr(me, "n", me.n + 1), me.rec[z].append({"id": "r%d" % me.n, "ttl": 1, "comment": None, "proxied": False, **r}))
        class H(http.server.BaseHTTPRequestHandler):
            def out(self, code, r=None, err=None, pages=1): b = json.dumps({"success": not err, "errors": [{"message": err}] if err else [], "result": r, "result_info": {"total_pages": pages}}).encode(); self.send_response(code); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
            def go(self):
                b = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"null"); u = urllib.parse.urlparse(self.path); qs = dict(urllib.parse.parse_qsl(u.query)); P = u.path.strip("/").split("/"); m = self.command; me.calls.append((m, u.path, b))
                if self.headers["Authorization"] != "Bearer good-token-0123456789": return self.out(403, err="Invalid token")
                if me.down: return self.out(503, err="down")
                if u.path == "/zones": return self.out(200, me.zones)
                if P[0] == "zones":
                    R = me.rec[P[1]]
                    if m == "GET": n = int(qs["page"]); k = 4; return self.out(200, R[(n - 1) * k:n * k], pages=max(1, -(-len(R) // k)))
                    if m == "POST":
                        if b["type"] == "SRV": b["content"] = "%(weight)d %(port)d %(target)s" % b["data"]; b["priority"] = b["data"]["priority"]
                        if b["type"] == "CAA": b["content"] = '%(flags)d %(tag)s "%(value)s"' % b["data"]
                        if any(x["name"] == b["name"] and "CNAME" in (x["type"], b["type"]) for x in R): return self.out(400, err="An A, AAAA, or CNAME record with that host already exists.")
                        if any((x["name"], x["type"], x["content"]) == (b["name"], b["type"], b["content"]) for x in R): return self.out(400, err="An identical record already exists.")
                        me.add(P[1], **b); return self.out(200, R[-1])
                    x = next(x for x in R if x["id"] == P[3])
                    if m == "DELETE": R.remove(x)
                    else: x.update(b)
                    return self.out(200, x)
                D = lambda n: {"name": n, "registrable": n != "taken.com", "tier": "standard", "pricing": {"currency": "USD", "registration_cost": me.price, "renewal_cost": "10.44"}, **({"reason": "domain_unavailable"} if n == "taken.com" else {})}
                if P[3] == "domain-search": return self.out(200, {"domains": [D("newsite.com"), D("newsite.org")]})
                if P[3] == "domain-check": return self.out(200, {"domains": [D(n) for n in b["domains"]]})
                if m == "POST":
                    me.bought.append(b)
                    if me.buy == "lost": return self.out(502, err="gateway")
                    return self.out(202, {"state": "in_progress"})
                return self.out(200, {"state": "failed", "error": {"code": "x", "message": "card declined"}} if me.buy == "declined" else {"state": "succeeded"})
            do_GET = do_POST = do_PATCH = do_DELETE = go
            def log_message(self, *a): pass
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 2596), H); threading.Thread(target=self.srv.serve_forever, daemon=True).start()


def t_cloudflare(ad):
    f = Flare(); ad("admin.cloudflare_off"); open("/etc/freepanel/cloudflare-api", "w").write("http://127.0.0.1:2596"); D = "site.flare.test"; had = []
    f.add("z1", name="flare.test", type="A", content="1.1.1.1"); f.add("z1", name=D, type="TXT", content='"brevo-code:abc"'); f.add("z1", name="mail." + D, type="A", content="9.9.9.9"); f.add("z1", name=D, type="TXT", content="v=spf1 include:other.example ~all"); f.add("z1", name=D, type="A", content=IP, proxied=True)
    at = lambda n, t=None: [x for x in f.rec["z1"] if x["name"] == n and (not t or x["type"] == t)]; mine = lambda: [x for x in f.rec["z1"] if (x["comment"] or "").startswith("FreePanel ")]
    def wait(c, n=40):
        for _ in range(n):
            if x := c(): return x
            time.sleep(.5)
    try:
        p = account(ad, "tflare", D); d = p.main; e = ad("admin.cloudflare_save", token="wrong-token-0123456789"); ok("bad token refused", "refused the token" in str(e.get("error")) and not ad.do("admin.cloudflare")["connected"], e); ok("hosting accounts can't use it", all("error" in p(c, **a) for c, a in (("admin.cloudflare", {}), ("admin.domain_register", {"domain": "x.com", "price": "1", "currency": "USD", "confirm": "x.com"}))))
        ad.do("admin.cloudflare_save", token="good-token-0123456789"); ok("records copied by itself", wait(lambda: at("www." + D, "CNAME") and at("freepanel._domainkey." + D)), f.rec["z1"]); ad.do("admin.cloudflare_sync"); r = ad.do("admin.cloudflare"); s = {x["name"]: x for x in r["domains"]}[D]
        ok("token stays private", "good-token" not in json.dumps(r) + json.dumps(ad.do("admin.audit"))); ok("records set by hand are left alone", at("mail." + D, "A")[0]["content"] == "9.9.9.9" and len(at("mail." + D, "A")) == 1 and [x["content"] for x in at(D, "TXT")] == ['"brevo-code:abc"', "v=spf1 include:other.example ~all"] and at("flare.test")[0]["content"] == "1.1.1.1", at(D)); ok("  and listed", {(k["name"], k["type"]) for k in s["kept"]} == {("mail." + D, "A"), (D, "TXT")} and s["zone"] == "flare.test" and not s["error"], s)
        ok("no duplicate of a matching record", len(at(D, "A")) == 1); ok("  shown as added by hand", {"name": D, "type": "A"} in s["loose"] and not at(D, "A")[0]["comment"], s); ok("mail record", at(D, "MX")[0]["content"] == "mail." + D and at(D, "MX")[0]["priority"] == 10, at(D, "MX")); ok("the server's own name", ("server.panel.test", IP) in [(x["name"], x["content"]) for x in f.rec["z2"]], f.rec["z2"])
        n = len(f.calls); ad.do("admin.cloudflare_sync"); ok("nothing is rewritten without a change", not [c for c in f.calls[n:] if c[0] != "GET"], f.calls[n:])
        for v in (dict(name="shop", type="CNAME", value="shops.example.com"), dict(name="_sip._tcp", type="SRV", value="5 5060 sip", prio=1), dict(name="@", type="CAA", value='0 issue "letsencrypt.org"'), dict(name="long", type="TXT", value='a "quoted" ' + "x" * 300)): p.do("dns.save", domain_id=d, **v)
        ok("new records arrive", wait(lambda: at("shop." + D) and at("_sip._tcp." + D) and at(D, "CAA") and at("long." + D)), mine()); ok("  written correctly", at("_sip._tcp." + D)[0]["data"]["target"] == "sip." + D and at("long." + D)[0]["content"].count('" "') == 1, at("long." + D)); n = len(f.calls); ad.do("admin.cloudflare_sync"); ok("  and recognised afterwards", not [c for c in f.calls[n:] if c[0] != "GET"], f.calls[n:])
        x = [x for x in p.do("dns.list", domain_id=d)["records"] if x["name"] == "shop"][0]; id = at("shop." + D)[0]["id"]; p.do("dns.save", domain_id=d, id=x["id"], name="shop", type="CNAME", value="new.example.com"); ok("an edit changes the same record", wait(lambda: at("shop." + D)[0]["content"] == "new.example.com") and at("shop." + D)[0]["id"] == id, at("shop." + D)); p.do("dns.delete", domain_id=d, id=x["id"]); ok("a deleted record goes away", wait(lambda: not at("shop." + D)))
        ad.do("admin.cloudflare_sync", take=D); ok("handing over a domain", at("mail." + D, "A")[0]["content"] == IP and len(at("mail." + D, "A")) == 1 and any("ip4:" + IP in x["content"] for x in at(D, "TXT")) and any("brevo" in x["content"] for x in at(D, "TXT")) and at(D, "A")[0]["proxied"] and at("flare.test")[0]["content"] == "1.1.1.1", at(D)); s = {x["name"]: x for x in ad.do("admin.cloudflare")["domains"]}[D]; ok("  nothing left over", not s["kept"] and not s["loose"], s)
        ad.do("admin.settings_save", ip="203.0.113.9"); ok("a new server address updates every record", wait(lambda: at(D, "A")[0]["content"] == "203.0.113.9" and at("mail." + D, "A")[0]["content"] == "203.0.113.9" and f.rec["z2"][0]["content"] == "203.0.113.9"), at(D)); ad.do("admin.settings_save", ip=IP); wait(lambda: at(D, "A")[0]["content"] == IP)
        f.down = True; sub = p.do("domains.add", type="sub", name="blog", parent=d); ok("panel works while Cloudflare is down", sub["id"]); ok("  the problem is shown", wait(lambda: ad.do("admin.cloudflare")["error"])); f.down = False; ad.do("admin.cloudflare_sync"); ok("  and caught up later", at("blog." + D, "A") and not ad.do("admin.cloudflare")["error"])
        f.add("z1", name="other." + D, type="A", content="5.5.5.5", comment="FreePanel deadbeef"); ad.do("admin.cloudflare_sync"); ok("another FreePanel server's records are safe", at("other." + D))
        L = ad.do("admin.domain_search", text="newsite.com"); ok("domain search with prices", L[0]["name"] == "newsite.com" and L[0]["pricing"]["registration_cost"] == "10.44", L); good = dict(domain="newsite.com", price="10.44", currency="USD", confirm="newsite.com", auto_renew=True)
        ok("must be confirmed by name", "error" in ad("admin.domain_register", **dict(good, confirm="yes"))); r = ad.job("admin.domain_register", **dict(good, domain="taken.com", confirm="taken.com")); ok("taken name refused", r["status"] == "failed" and "unavailable" in r["log"], r["log"]); f.price = "99.00"; r = ad.job("admin.domain_register", **good); ok("changed price stops the purchase", r["status"] == "failed" and "Nothing was bought" in r["log"] and not f.bought, r["log"]); f.price = "10.44"
        r = ad.job("admin.domain_register", **good); ok("domain registered once", r["status"] == "done" and f.bought == [{"domain_name": "newsite.com", "auto_renew": True}], (r["log"], f.bought)); f.buy = "declined"; r = ad.job("admin.domain_register", **good); ok("declined card reported", r["status"] == "failed" and "card declined" in r["log"], r["log"])
        f.buy = "lost"; n = len(f.bought); r = ad.job("admin.domain_register", **good); ok("a lost answer is looked up, never bought twice", r["status"] == "done" and len(f.bought) == n + 1, (r["log"], f.bought))
        ad.do("accounts.delete", id=p.id, confirm="tflare"); ok("deleting the account removes its records only", wait(lambda: not at("www." + D)) and at("flare.test") and any("brevo" in x["content"] for x in at(D)) and at("other." + D) and len(at(D)) == 1, at(D))
    finally: ad("admin.cloudflare_off"); ad("admin.settings_save", ip=IP); os.unlink("/etc/freepanel/cloudflare-api"); f.srv.shutdown()
    ok("disconnected", not ad.do("admin.cloudflare")["connected"])


def t_cpanel(ad):
    import io, tarfile
    N = "backup-12.20.2026_03-10-00_tcpanel"; F = {}; pw = sh("openssl passwd -6 Old-Mail-Passw0rd").stdout.strip(); old = [a for a in ad.do("accounts.list") if a["username"] == "tcpanel"]
    if old: ad.do("accounts.delete", id=old[0]["id"], confirm="tcpanel")
    h = "*" + hashlib.sha1(hashlib.sha1(b"Old-Db-Passw0rd").digest()).hexdigest().upper()
    F["cp/tcpanel"] = "CONTACTEMAIL=owner@example.com\nDNS=moved.test\nIP=198.51.100.7\nUSER=tcpanel\nPLAN=basic\n"
    F["userdata/main"] = "---\naddon_domains:\n  second.test: second.moved.test\nmain_domain: moved.test\nparked_domains:\n  - parked.test\nsub_domains:\n  - blog.moved.test\n  - second.moved.test\n"
    F["userdata/moved.test"] = "---\ndocumentroot: /home/tcpanel/public_html\nphpversion: ea-php74\nserveralias: www.moved.test\ncustomlog:\n  -\n    format: combined\n    target: /x\n"; F["userdata/second.moved.test"] = "---\ndocumentroot: /home/tcpanel/second.test\n"; F["userdata/blog.moved.test"] = "---\ndocumentroot: /home/tcpanel/public_html/blog\n"
    F["homedir/public_html/index.php"] = '<?php $c = new mysqli("localhost", "tcpanel_app", "Old-Db-Passw0rd", "tcpanel_shop"); echo "shop ", $c->query("select name from items")->fetch_row()[0];'
    F["homedir/public_html/.htaccess"] = "# php -- BEGIN cPanel-generated handler, do not edit\n<IfModule mime_module>\n  AddHandler application/x-httpd-ea-php74 .php .php7 .phtml\n</IfModule>\n# php -- END cPanel-generated handler, do not edit\nDirectoryIndex index.php index.html\n"
    F["homedir/public_html/blog/index.html"] = "old blog"; F["homedir/second.test/index.html"] = "second site"; F["homedir/.ssh/authorized_keys"] = "ssh-ed25519 AAAA stranger"
    F["homedir/etc/moved.test/shadow"] = "info:%s:19000::::::\nold:!!:19000::::::\n" % pw; F["homedir/etc/moved.test/quota"] = "info:262144000\n"; F["homedir/mail/moved.test/info/cur/1700000000.M1P1.old:2,S"] = "From: a@b.test\r\nTo: info@moved.test\r\nSubject: old message\r\nDate: Mon, 1 Jan 2024 10:00:00 +0000\r\n\r\nhello\r\n"; F["homedir/mail/moved.test/info/.Sent/cur/1700000001.M1P1.old:2,S"] = "Subject: sent one\r\n\r\nx\r\n"; F["homedir/mail/moved.test/info/new/.keep"] = ""; F["homedir/mail/moved.test/info/dovecot.index"] = "junk"
    F["va/moved.test"] = 'sales@moved.test: info@moved.test, boss@example.com\nauto@moved.test: "|/usr/local/cpanel/bin/autorespond auto@moved.test /home/tcpanel/.autorespond"\n*: ":fail: No Such User Here"\n'
    F["mysql/tcpanel_shop.sql"] = "CREATE TABLE `items` (\n  `name` varchar(50) COLLATE utf8mb4_0900_ai_ci DEFAULT NULL\n) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;\nINSERT INTO `items` VALUES ('wid\u00e9get');\n"
    F["mysql.sql"] = "-- cPanel mysql backup\nGRANT USAGE ON *.* TO 'tcpanel'@'localhost' IDENTIFIED BY PASSWORD '*%s';\nGRANT ALL PRIVILEGES ON `tcpanel\\_shop`.* TO 'tcpanel'@'localhost';\nGRANT USAGE ON *.* TO 'tcpanel_app'@'localhost' IDENTIFIED BY PASSWORD '%s';\nGRANT SELECT, INSERT ON `tcpanel\\_shop`.* TO 'tcpanel_app'@'localhost';\nGRANT USAGE ON *.* TO 'tcpanel_new'@'localhost' IDENTIFIED BY PASSWORD '$A$005$x';\n" % ("0" * 40, h)
    F["cron/tcpanel"] = 'SHELL="/usr/local/cpanel/bin/jailshell"\n0 4 * * * /usr/local/bin/ea-php74 /home/tcpanel/public_html/job.php\n'; F["version"] = "archive version: 3\n"; F["shadow"] = pw
    F["dnszones/moved.test.db"] = "; cPanel\n$TTL 14400\n@ 86400 IN SOA ns1.old.test. root.old.test. ( 2026010101 3600 1800 1209600 86400 )\nmoved.test. 86400 IN NS ns1.moved.test.\nmoved.test. 14400 IN A 198.51.100.7\nmail 14400 IN CNAME moved.test.\nwww 14400 IN CNAME moved.test.\nmoved.test. 14400 IN MX 0 moved.test.\ncpanel 14400 IN A 198.51.100.7\napp 14400 IN A 198.51.100.7\nother 14400 IN A 192.0.2.44\nverify 14400 IN TXT \"code=abc def\"\nmoved.test. 14400 IN TXT \"v=spf1 +a +mx +ip4:198.51.100.7 include:mailer.test ~all\"\n_sip._tcp 14400 IN SRV 5 6 5060 other.moved.test.\n"
    F["dnszones/second.test.db"] = "$TTL 14400\n@ IN SOA ns1.old.test. root.old.test. ( 1 3600 1800 1209600 86400 )\n@ IN NS ns1.old.test.\n@ IN A 198.51.100.7\n@ IN MX 1 aspmx.example.com.\n"
    def pack(F, evil=False):
        b = io.BytesIO()
        with tarfile.open(fileobj=b, mode="w:gz") as tf:
            for n, v in F.items():
                v = v.encode(); i = tarfile.TarInfo(N + "/" + n); i.size = len(v); i.mode = 0o644; i.uid = i.gid = 1234; tf.addfile(i, io.BytesIO(v))
            if evil:
                for n, l in (("homedir/public_html/out", "/etc"),): i = tarfile.TarInfo(N + "/" + n); i.type = tarfile.SYMTYPE; i.linkname = l; tf.addfile(i)
                i = tarfile.TarInfo(N + "/homedir/public_html/out/cron.d/evil"); i.size = 1; tf.addfile(i, io.BytesIO(b"x"))
        return b.getvalue()
    def up(p, n, body): c = http.client.HTTPSConnection("127.0.0.1", p.port if hasattr(p, "port") else 2087, context=CTX, timeout=60); c.request("POST", "/api/admin.migrate_upload?" + urllib.parse.urlencode({"kind": "cpanel", "name": n}), body, {"X-FreePanel": "1", "Cookie": p.cookie}); r = c.getresponse(); return json.loads(r.read())
    [ad("admin.migrate_delete", kind="cpanel", name=x["name"]) for x in ad.do("admin.migrate", kind="cpanel")["files"]]; pk = {p["name"]: p["id"] for p in ad.do("packages.list")["packages"]}["Unlimited"]
    f = N + ".tar.gz"; body = pack(F, True); r = up(ad, f, body); ok("upload", r.get("ok") and [x["size"] for x in ad.do("admin.migrate", kind="cpanel")["files"]] == [len(body)], r); ok("bad file names refused", all("error" in up(ad, n, b"x") for n in ("../x.tar.gz", "a/b.tar.gz", "x.php", ".x.tar.gz"))); ok("same name not replaced", "error" in up(ad, f, b"x"))
    up(ad, "junk.tar.gz", b"not an archive"); r = ad.job("admin.migrate_import", kind="cpanel", name="junk.tar.gz", password=UPW, package_id=pk); ok("junk refused", r["status"] == "failed" and "could not be read" in r["log"], r["log"]); up(ad, "part.tar.gz", pack({"homedir/x": "1"})); r = ad.job("admin.migrate_import", kind="cpanel", name="part.tar.gz", password=UPW, package_id=pk); ok("partial backup refused", r["status"] == "failed" and "not a full cPanel" in r["log"], r["log"])
    r = ad.job("admin.migrate_import", kind="cpanel", name=f, password=UPW, package_id=pk); L = r["log"]; ok("account moved in", r["status"] == "done", L); p = Panel(); p.do("login", username="tcpanel", password=UPW); D = {d["name"]: d for d in p.do("domains.list")["domains"]}
    ok("domains", {n: (d["type"], d["docroot"]) for n, d in D.items()} == {"moved.test": ("main", "public_html"), "second.test": ("addon", "second.test"), "parked.test": ("alias", None), "blog.moved.test": ("sub", "public_html/blog")}, D); s = site("moved.test"); ok("site runs with its old database password", s[1] == "shop wid\u00e9get", s); ok("subdomain and addon sites", site("blog.moved.test")[1].strip() == "old blog" and site("second.test")[1].strip() == "second site")
    ok("PHP source is never shown", "<?php" not in site("moved.test", "/index.php")[1]); ok("old SSH keys left out", not os.path.exists("/home/tcpanel/.ssh/authorized_keys")); ok("links in the archive can't reach the system", not os.path.exists("/etc/cron.d/evil") and "could not be copied" in L, L); st = os.stat("/home/tcpanel/public_html/index.php"); ok("files belong to the account", st.st_uid == os.stat("/home/tcpanel/public_html").st_uid != 0 and os.stat("/home/tcpanel").st_mode & 0o777 == 0o700)
    time.sleep(2); i = imaplib.IMAP4_SSL("127.0.0.1", 993, ssl_context=CTX); ok("mailbox opens with its old password", i.login("info@moved.test", "Old-Mail-Passw0rd")[0] == "OK"); i.select("INBOX"); ok("  old messages", b"old message" in i.fetch("1", "(BODY[HEADER.FIELDS (SUBJECT)])")[1][0][1]); ok("  folders", i.select("Sent")[1][0] == b"1"); i.logout(); m = p.do("mail.list"); ok("mailbox size and locked mailbox", {x["local"]: (x["quota_mb"], bool(x["suspended"])) for x in m["mailboxes"]} == {"info": (250, False), "old": (0, True)}, m["mailboxes"]); ok("forwarders", {(x["local"], x["dest"]) for x in m["forwarders"]} == {("sales", "info@moved.test"), ("sales", "boss@example.com")}, m["forwarders"])
    d = p.do("db.list"); ok("databases and users", [x["name"] for x in d["databases"]] == ["tcpanel_shop"] and {x["name"] for x in d["users"]} == {"tcpanel_app", "tcpanel_new"}, d); g = sh("mariadb -N -e \"show grants for 'tcpanel_app'@'localhost'\"").stdout; ok("limited privileges kept", "SELECT, INSERT ON" in g and "ALL PRIVILEGES" not in g, g); ok("unreadable password reported", "tcpanel_new needs a new password" in L, L)
    j = p.do("cron.list")["jobs"]; ok("scheduled task", [x["command"] for x in j] == ["/usr/bin/php /home/tcpanel/public_html/job.php"], j); z = {(x["name"], x["type"]): x["value"] for x in p.do("dns.list", domain_id=D["moved.test"]["id"])["records"]}
    ok("own DNS records kept", z.get(("app", "A")) == IP and z.get(("other", "A")) == "192.0.2.44" and z.get(("verify", "TXT")) == "code=abc def" and ("_sip._tcp", "SRV") in z, z); ok("old server's records left out", ("cpanel", "A") not in z and z[("@", "A")] == IP and z[("@", "MX")] == "mail.moved.test.", z); ok("SPF moved to this server", z[("@", "TXT")] == "v=spf1 +a +mx +ip4:%s include:mailer.test ~all" % IP, z[("@", "TXT")]); z = p.do("dns.list", domain_id=D["second.test"]["id"])["records"]; ok("outside mail service kept", [x["value"] for x in z if x["type"] == "MX"] == ["aspmx.example.com."] and "another provider" in L, z)
    ok("report", "ea-php74" in L and "auto@moved.test runs a program" in L, L); r = ad.job("admin.migrate_import", kind="cpanel", name=f, password=UPW, package_id=pk); ok("never overwrites an account", r["status"] == "failed" and "already exists" in r["log"], r["log"]); u = [a for a in ad.do("accounts.list") if a["username"] == "tcpanel"][0]["id"]; ok("hosting accounts can't use it", "error" in p("admin.migrate_import", kind="cpanel", name=f, password=UPW, package_id=pk) and "error" in p("admin.migrate", kind="cpanel")); ad.do("accounts.delete", id=u, confirm="tcpanel")
    F["mysql/tcpanel_bad.sql"] = "CREATE NONSENSE;\n"; up(ad, "two.tar.gz", pack(F)); r = ad.job("admin.migrate_import", kind="cpanel", name="two.tar.gz", password=UPW, package_id=pk); ok("one bad database doesn't stop the rest", r["status"] == "done" and "tcpanel_bad" in r["log"] and site("moved.test")[1].startswith("shop"), r["log"]); u = [a for a in ad.do("accounts.list") if a["username"] == "tcpanel"][0]["id"]; ad.do("accounts.delete", id=u, confirm="tcpanel"); [ad.do("admin.migrate_delete", kind="cpanel", name=x["name"]) for x in ad.do("admin.migrate", kind="cpanel")["files"]]; ok("cleaned up", not ad.do("admin.migrate", kind="cpanel")["files"])


def t_migrate(ad):
    """Moves in real backups made by other panels. They are too private to publish, so put your own in /root/backups to run this."""
    B = "/root/backups/"; pk = {p["name"]: p["id"] for p in ad.do("packages.list")["packages"]}["Unlimited"]
    if not os.path.isdir(B): print("  (skipped: no backups in %s)" % B); return
    def up(kind, n): c = http.client.HTTPSConnection("127.0.0.1", 2087, context=CTX, timeout=300); c.request("POST", "/api/admin.migrate_upload?" + urllib.parse.urlencode({"kind": kind, "name": n}), open(B + n, "rb"), {"X-FreePanel": "1", "Cookie": ad.cookie, "Content-Length": str(os.path.getsize(B + n))}); return json.loads(c.getresponse().read())
    def gone(*names): [ad.do("accounts.delete", id=a["id"], confirm=a["username"]) for a in ad.do("accounts.list") if a["username"] in names]
    def login(a, pw):
        for _ in range(10):
            try: i = imaplib.IMAP4_SSL("127.0.0.1", 993, ssl_context=CTX); i.login(a, pw); return i
            except imaplib.IMAP4.error: time.sleep(1)
        return None
    for kind in ("virtualmin", "webmin", "plesk"): [ad.do("admin.migrate_delete", kind=kind, name=x["name"]) for x in ad.do("admin.migrate", kind=kind)["files"]]
    gone("mover", "clienty"); own = "Old-Owner-Passw0rd"
    for title, kind, files, extra, web in (("Virtualmin, all in one file", "virtualmin", ["virtualmin-all.tar.gz"], {}, 1), ("Virtualmin, one file for each domain", "virtualmin", ["dir-moved.test.tar.gz", "dir-second.test.tar.gz", "dir-blog.moved.test.tar.gz", "dir-parked.test.tar.gz"], {"password": UPW}, 1),
            ("Plesk, one site", "plesk", ["plesk-moved.test.tar"], {"password": UPW}, 1), ("Plesk, whole server", "plesk", ["plesk-server.tar"], {}, 1), ("Webmin", "webmin", ["webmin-config.tar.gz"], {}, 0)):
        print("  -- " + title); r = [up(kind, f) for f in files]; ok("uploaded", all(x.get("ok") for x in r), r); r = ad.job("admin.migrate_import", kind=kind, name=files[0], package_id=pk, **extra); L = r["log"]; ok("moved in", r["status"] == "done", L)
        if r["status"] != "done": continue
        u = next(a for a in ad.do("accounts.list") if a["username"] == "mover"); ad.do("accounts.modify", id=u["id"], password=UPW); p = Panel(); p.do("login", username="mover", password=UPW); D = {d["name"]: d for d in p.do("domains.list")["domains"]}
        ok("domains", {n: d["type"] for n, d in D.items()} == {"moved.test": "main", "second.test": "addon", "blog.moved.test": "sub", "parked.test": "alias"}, D); time.sleep(1); print("     " + L.replace("\n", "\n     "))
        if web:
            if kind == "virtualmin":      # Virtualmin gave this database its own password, which the dummy site never had
                m = re.search(r"^mysql_pass=(.+)$", sh("tar xzOf /root/backups/dir-moved.test.tar.gz ./.backup/moved.test_virtualmin").stdout, re.M)[1]; f = "/home/mover/public_html/index.php"; t = open(f).read()
                with open(f, "w") as o: o.write(t.replace("Old-Owner-Passw0rd", m))
            s = site("moved.test"); ok("site runs with its old database name, user and password", s[1] == "shop wid\u00e9get", s); ok("alias, addon and subdomain", (site("parked.test")[1][:4], site("second.test")[1].strip(), site("blog.moved.test")[1].strip()) == ("shop", "second site", "old blog"), (site("parked.test"), site("second.test"), site("blog.moved.test")))
            i = login("info@moved.test", "Old-Mail-Passw0rd"); ok("mailbox opens with its old password", i); n = i.select("INBOX")[1][0] if i else b""; ok("old message is there", n == b"1" and b"old message" in i.fetch("1", "(BODY[HEADER.FIELDS (SUBJECT)])")[1][0][1], n); ok("mailbox of the second domain", login("team@second.test", "Team-Mail-Passw0rd"))
            p.do("db.sso"); s = site("moved.test"); ok("opening phpMyAdmin doesn't break the site", s[1] == "shop wid\u00e9get", s); d = p.do("db.list"); ok("database sizes shown", all(x.get("size") for x in d["databases"] if x["name"] == "mover_shop"), d); ok("nothing left over", not os.path.exists("/home/mover/mail/.in") and not os.path.exists("/home/mover/.backup"))
        else: ok("mailbox opens with its old password", login("info@moved.test", "Old-Mail-Passw0rd")); ok("missing files and databases reported", "no website files" in L and "never includes the contents of databases" in L, L)
        f = {(x["local"], x["dest"]) for x in p.do("mail.list")["forwarders"]}; ok("forwarders", ("sales", "boss@example.com") in f or kind == "webmin", f); j = p.do("cron.list")["jobs"]; ok("scheduled task", len(j) == 1 and j[0]["command"].startswith("/usr/bin/php /home/mover/") and os.path.basename(j[0]["command"]) == "job.php", j)
        z = {(x["name"], x["type"]): x["value"] for x in p.do("dns.list", domain_id=D["moved.test"]["id"])["records"]}; ok("own DNS records kept, the old server's left out", z.get(("app", "A")) == "192.0.2.44" and z.get(("verify", "TXT")) == "code=abc" and z[("@", "A")] == IP and not any(n[0] in ("admin", "ipv4", "ns1", "_domainkey", "_imap._tcp") for n in z), {k: v[:60] for k, v in z.items() if k[0] != "freepanel._domainkey"})
        if title == "Plesk, whole server": ok("customer's own account", site("client.test")[1].strip() == "client site", site("client.test"))
        if title == "Plesk, one site":
            [p.do("backup.delete", id=x["id"]) for x in p.do("backup.list")["backups"] if x["kind"] == "manual"]; b = p.job("backup.create"); ok("backs up", b["status"] == "done", b["log"]); r = ad.job("admin.migrate_import", kind=kind, name=files[0], package_id=pk, password=UPW); ok("never overwrites an account", r["status"] == "failed", r["log"]); ok("names of other accounts' databases can't be taken", "error" in ad("accounts.create", username="mover2", domain="moved.test", password=UPW, email="a@b.test", package_id=pk))
        gone("mover", "clienty"); [ad.do("admin.migrate_delete", kind=kind, name=f) for f in files]; ok("deleted completely", sh("mariadb -N -e \"select count(*) from mysql.user where User in ('mover','shopuser','sso.mover')\"").stdout.strip() == "0" and "mover" not in sh("mariadb -N -e 'show databases'").stdout)
    print("  -- Webmin, with the website folders added"); n = "webmin-files.tar.gz"; sh("rm -rf /tmp/wmf; mkdir -p /tmp/wmf/home/mover/public_html/sub; cd /tmp/wmf; tar xzf %swebmin-config.tar.gz; echo 'webmin site' > home/mover/public_html/index.html; echo deep > home/mover/public_html/sub/a.txt; tar czf %s%s *" % (B, B, n))
    r = up("webmin", n); ok("uploaded", r.get("ok"), r); r = ad.job("admin.migrate_import", kind="webmin", name=n, package_id=pk); ok("moved in", r["status"] == "done" and "no website files for mover" not in r["log"], r["log"]); ok("website files came along", (site("moved.test")[1].strip(), site("moved.test", "/sub/a.txt")[1].strip()) == ("webmin site", "deep"), (site("moved.test"), r["log"]))
    gone("mover"); ad.do("admin.migrate_delete", kind="webmin", name=n); sh("rm -rf /tmp/wmf; rm -f %s%s" % (B, n))


def t_postgres(ad):
    """PostgreSQL is optional, so this installs it. Also covers databases from very old and very new MySQL, and dumps with commands in them."""
    import io, tarfile
    pk = {p["name"]: p["id"] for p in ad.do("packages.list")["packages"]}["Unlimited"]
    gone = lambda: [ad.do("accounts.delete", id=a["id"], confirm=a["username"]) for a in ad.do("accounts.list") if a["username"] == "pgmove"]
    def up(kind, n, F):
        b = io.BytesIO()
        with tarfile.open(fileobj=b, mode="w:gz") as tf:
            for k, v in F.items(): v = v if isinstance(v, bytes) else v.encode(); i = tarfile.TarInfo(k); i.size = len(v); i.mode = 0o644; tf.addfile(i, io.BytesIO(v))
        ad("admin.migrate_delete", kind=kind, name=n); c = http.client.HTTPSConnection("127.0.0.1", 2087, context=CTX, timeout=60); c.request("POST", "/api/admin.migrate_upload?" + urllib.parse.urlencode({"kind": kind, "name": n}), b.getvalue(), {"X-FreePanel": "1", "Cookie": ad.cookie}); return json.loads(c.getresponse().read())
    gone(); sh("rm -f /tmp/fp-owned*"); php = "homedir/public_html/%s.php"; C = {"cp/pgmove": "DNS=pgmove.test\nUSER=pgmove\n", "userdata/main": "---\nmain_domain: pgmove.test\n", "userdata/pgmove.test": "---\ndocumentroot: /home/pgmove/public_html\n"}
    C["psql/pgmove_forum.tar"] = b"x"; pre = lambda F: {"cpmove-pgmove/" + k: v for k, v in F.items()}
    if not ad.do("admin.updates")["pgsql"]:
        up("cpanel", "pg.tar.gz", pre(C)); r = ad.job("admin.migrate_import", kind="cpanel", name="pg.tar.gz", password=UPW, package_id=pk); ok("asks for PostgreSQL before creating anything", r["status"] == "failed" and "Install PostgreSQL first" in r["log"] and not any(a["username"] == "pgmove" for a in ad.do("accounts.list")), r["log"])
        r = ad.job("admin.install", what="postgresql"); ok("PostgreSQL installed", r["status"] == "done", r["log"][-400:])
    PSQL = "runuser -u postgres -- psql -X -q -At "; sh(PSQL + "-c 'drop database if exists fixture'"); sh(PSQL + "-c 'drop role if exists fixer'"); sh(PSQL + "-c \"create role fixer login password 'Old-Pg-Passw0rd'\""); sh(PSQL + "-c 'create database fixture owner fixer'"); sh(PSQL + "fixture", input="set role fixer; create table posts(id serial primary key, body text); insert into posts(body) values('wid\u00e9get'); create view v as select body from posts;")
    dump = lambda f: subprocess.run("runuser -u postgres -- pg_dump -F%s fixture" % f, shell=True, capture_output=True).stdout; h = sh(PSQL + "-c \"select rolpassword from pg_authid where rolname='fixer'\"").stdout.strip(); plain, custom, tarred = dump("p"), dump("c"), dump("t"); sh(PSQL + "-c 'drop database fixture'"); sh(PSQL + "-c 'drop role fixer'")
    C["psql/pgmove_forum.tar"] = tarred; C["psql_users.sql"] = 'CREATE USER "pgmove_app" WITH PASSWORD \'%s\';\n' % h; C["psql_grants.sql"] = 'GRANT ALL ON DATABASE "pgmove_forum" TO "pgmove_app";\n'
    q_ = lambda u, d: '<?php $c = pg_connect("host=localhost user=%s password=Old-Pg-Passw0rd dbname=%s"); echo pg_fetch_result(pg_query($c, "select body from v"), 0, 0); pg_query($c, "insert into posts(body) values(\'new\')") or die("no insert");' % (u, d)
    C[php % "pg"] = q_("pgmove_app", "pgmove_forum"); C["mysql.sql"] = "GRANT USAGE ON *.* TO 'pgmove_my'@'localhost' IDENTIFIED BY PASSWORD '*%s';\nGRANT ALL PRIVILEGES ON `pgmove\\_old`.* TO 'pgmove_my'@'localhost';\nGRANT ALL PRIVILEGES ON `pgmove\\_new`.* TO 'pgmove_my'@'localhost';\n" % hashlib.sha1(hashlib.sha1(b"Old-Db-Passw0rd").digest()).hexdigest().upper()
    C["mysql/pgmove_old.sql"] = "-- MySQL dump 9.11\nCREATE TABLE news (\n  `id` int(11) NOT NULL auto_increment,\n  `made` timestamp(14) NOT NULL,\n  `day` date NOT NULL default '0000-00-00',\n  `body` text NOT NULL,\n  PRIMARY KEY  (`id`),\n  FULLTEXT KEY `b` (`body`)\n) TYPE=MyISAM;\nINSERT INTO news VALUES (1,20031224180000,'0000-00-00','from 2003 TYPE=MyISAM');\n"
    C["mysql/pgmove_new.sql"] = "/*!50503 SET NAMES utf8mb4 */;\nCREATE TABLE `t` (\n  `id` int NOT NULL AUTO_INCREMENT,\n  `j` json DEFAULT NULL,\n  `s` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci DEFAULT NULL /*!80023 INVISIBLE */,\n  PRIMARY KEY (`id`)\n) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci /*!80016 DEFAULT ENCRYPTION='N' */;\nINSERT INTO `t` VALUES (1,'{\"a\": 1}','wid\u00e9get');\n"
    C["mysql/pgmove_bad.sql"] = "SELECT 1;\n\\! id -un > /tmp/fp-owned-my\nsystem id -un > /tmp/fp-owned-my2\nCREATE TABLE x(i int);\n"; C["psql/pgmove_bad.tar"] = b"\\! id -un > /tmp/fp-owned-pg\n"
    C[php % "my"] = '<?php foreach (["pgmove_old" => "select concat(day, body) from news", "pgmove_new" => "select s from t"] as $d => $s) echo (new mysqli("localhost", "pgmove_my", "Old-Db-Passw0rd", $d))->query($s)->fetch_row()[0], "|";'
    up("cpanel", "pg.tar.gz", pre(C)); r = ad.job("admin.migrate_import", kind="cpanel", name="pg.tar.gz", password=UPW, package_id=pk); L = r["log"]; ok("cPanel account with PostgreSQL moved in", r["status"] == "done", L); s = site("pgmove.test", "/pg.php"); ok("PostgreSQL site runs with its old password", s[1] == "wid\u00e9get", (s, L)); s = site("pgmove.test", "/my.php"); ok("databases from MySQL 4 and MySQL 8", s[1] == "0000-00-00from 2003 TYPE=MyISAM|wid\u00e9get|", (s, L))
    own = {f: os.stat("/tmp/" + f).st_uid for f in os.listdir("/tmp") if f.startswith("fp-owned")}; ok("commands hidden in a dump never run as root", 0 not in own.values(), own); p = Panel(); p.do("login", username="pgmove", password=UPW)
    r = p.job("backup.create"); b = p.do("backup.list"); b = b["backups"] if isinstance(b, dict) else b; sh(PSQL + "pgmove_forum -c 'delete from posts'"); r = p.job("backup.restore", id=b[0]["id"], what=["databases"]); s = site("pgmove.test", "/pg.php"); ok("PostgreSQL backup and restore", s[1] == "wid\u00e9get", (s, r["log"])); gone(); sh("rm -f /tmp/fp-owned*")
    V = {".backup/pgmove.test_virtualmin": "dom=pgmove.test\nuser=pgmove\nid=1\nhome=/home/pgmove\npublic_html_dir=public_html\npass=Old-Pg-Passw0rd\n", ".backup/pgmove.test_postgres": "remote=\n", ".backup/pgmove.test_postgres_forum": custom, "public_html/pg.php": q_("pgmove", "forum")}
    up("virtualmin", "pg.tar.gz", V); r = ad.job("admin.migrate_import", kind="virtualmin", name="pg.tar.gz", password=UPW, package_id=pk); s = site("pgmove.test", "/pg.php"); ok("Virtualmin PostgreSQL site", s[1] == "wid\u00e9get", (s, r["log"])); gone()
    X = "<migration-dump content-included='true'><domain name='pgmove.test'><databases><database name='forum' type='postgresql'><content><cid type='sqldump' path='databases/forum_1'><content-file>d.tgz</content-file></cid></content><dbuser name='forumuser'><password type='plain'>Old-Pg-Passw0rd</password></dbuser></database></databases><phosting www-root='httpdocs'><content><cid type='user-data'><content-file>u.tgz</content-file></cid></content><preferences><sysuser name='pgmove'/></preferences></phosting></domain></migration-dump>"
    def tgz(n, v):
        b = io.BytesIO()
        with tarfile.open(fileobj=b, mode="w:gz") as tf: i = tarfile.TarInfo(n); i.size = len(v); i.mode = 0o644; tf.addfile(i, io.BytesIO(v))
        return b.getvalue()
    up("plesk", "pg.tar.gz", {"backup_info_1.xml": X, "databases/forum_1/d.tgz": tgz("dump", plain), "u.tgz": tgz("httpdocs/pg.php", q_("forumuser", "forum").encode())}); r = ad.job("admin.migrate_import", kind="plesk", name="pg.tar.gz", password=UPW, package_id=pk); s = site("pgmove.test", "/pg.php"); ok("Plesk PostgreSQL site", s[1] == "wid\u00e9get", (s, r["log"])); gone()
    ok("databases removed with the account", "forum" not in sh(PSQL + "-l").stdout and "pgmove" not in sh(PSQL + "-c 'select rolname from pg_roles'").stdout); [ad.do("admin.migrate_delete", kind=k, name="pg.tar.gz") for k in ("cpanel", "virtualmin", "plesk")]


def t_staging(ad):
    p = account(ad, "tstage", "stage1.test"); d = p.main; w = p.do("db.wizard", name="shop", user="shop", password="Stage-Passw0rd-1"); H = "/home/tstage"
    run = lambda c: sh("runuser -u tstage -- sh -c %s" % __import__("shlex").quote("cd ~ && " + c)); inner = 'a:1:{s:1:"u";s:%d:"%s";}' % (len("http://www.stage1.test/x"), "http://www.stage1.test/x"); outer = 'a:2:{s:4:"home";s:23:"https://www.stage1.test/";s:1:"n";s:%d:"%s";}' % (len(inner), inner); outer = outer.replace('s:23:"https://www.stage1.test/"', 's:%d:"https://www.stage1.test/"' % len("https://www.stage1.test/"))
    q = "create table o(id int primary key auto_increment, v text) charset utf8mb4; create table nopk(v varchar(200)); insert into o(v) values('http://www.stage1.test/a and http://www.stage1.test.au/ and x@stage1.test'),('%s'),(json_object('u','x')),('{\"u\":\"https:\\\\/\\\\/www.stage1.test\\\\/p\"}'); insert into nopk values('//www.stage1.test/z'),('//www.stage1.test/z');" % outer
    db = lambda s, n: subprocess.run(["mariadb", "-N", "-r", n], input=s, capture_output=True, text=True); r = db(q, "tstage_shop"); assert not r.returncode, r.stderr
    put(p, "public_html/config.php", "<?php $c=['db'=>'tstage_shop','user'=>'tstage_shop','pw'=>'Stage-Passw0rd-1','url'=>'http://www.stage1.test','dir'=>'/home/tstage/public_html/data','other'=>'tstage_shop2'];"); put(p, "public_html/index.php", '<?php require "config.php"; $m=new mysqli("localhost",$c["user"],$c["pw"],$c["db"]); echo $c["url"]," ",$c["dir"]," ",$c["other"]," ",$m->query("select count(*) from o")->fetch_row()[0];'); put(p, "public_html/keep.css", "a"); put(p, "public_html/old.css", "b"); run("rm public_html/index.html; mkdir -p public_html/up; ln -s keep.css public_html/link.css")
    add = p.do("domains.add", type="sub", name="blog", parent=d, docroot="public_html/blog"); live = site("stage1.test")[1]; ok("live site", live.endswith("tstage_shop2 4"), live)
    r = p.job("staging.create", domain_id=d); ok("staging copy made", r["status"] == "done", r["log"]); s = p.do("staging.list")[0]; ok("listed", s["copy"] == "staging.stage1.test" and s["has_db"], s); t = site("staging.stage1.test"); ok("copy uses its own database, address and folder", t[1] == "http://staging.stage1.test /home/tstage/staging/stage1.test/data tstage_shop2 4", t); ok("live site untouched", site("stage1.test")[1] == live); ok("search engines kept away", sh("curl -sI -H 'Host: staging.stage1.test' http://127.0.0.1/ | grep -ci 'x-robots-tag: noindex'").stdout.strip() == "1"); ok("  but not from the live site", sh("curl -sI -H 'Host: stage1.test' http://127.0.0.1/ | grep -ci x-robots").stdout.strip() == "0")
    c = [x["name"] for x in p.do("db.list")["databases"] if x["name"] != "tstage_shop"][0]; v = db("select v from o order by id; select v from nopk;", c).stdout.split("\n"); ok("addresses changed in the copy", v[0] == "http://staging.stage1.test/a and http://www.stage1.test.au/ and x@stage1.test" and v[3] == '{"u":"https:\\/\\/staging.stage1.test\\/p"}' and v[4:6] == ["//staging.stage1.test/z"] * 2, v)
    php = sh("php -r %s" % __import__("shlex").quote('$a=unserialize(stream_get_contents(STDIN)); echo $a["home"]," ",unserialize($a["n"])["u"];'), input=v[1]).stdout; ok("  and inside serialized values", php == "https://staging.stage1.test/ http://staging.stage1.test/x", (php, v[1])); ok("other site inside the folder left out", not os.path.exists(H + "/staging/stage1.test/blog")); ok("second copy refused", "error" in p("staging.create", domain_id=d)); st = p.do("domains.list")["domains"]; ok("copy of a copy refused", "error" in p("staging.create", domain_id=[x["id"] for x in st if x["name"] == "staging.stage1.test"][0]))
    o = account(ad, "tstage2", "stage2.test"); ok("isolated between accounts", all("error" in o(c_, id=s["id"]) for c_ in ("staging.push", "staging.delete")) and "error" in o("staging.create", domain_id=d) and not o.do("staging.list"))
    S = "staging/stage1.test"; run("echo new > %s/new.txt; echo changed > %s/keep.css; rm %s/old.css; sed -i 's/other/extra/' %s/config.php; sed -i 's/other/extra/' %s/index.php; echo upload > public_html/up/customer.jpg; echo mine > public_html/up/live.txt" % ((S,) * 5)); db("insert into o(v) values('http://staging.stage1.test/new')", c); db("insert into o(v) values('a live order')", "tstage_shop"); n = len(p.do("backup.list")["backups"])
    r = p.job("staging.push", id=s["id"], files=True, database=False); ok("files pushed", r["status"] == "done" and "4 changed or new, 1 deleted" in r["log"], r["log"]); rd = lambda f: open(H + "/public_html/" + f).read(); ok("changes are live", rd("new.txt") == "new\n" and rd("keep.css") == "changed\n" and not os.path.exists(H + "/public_html/old.css")); ok("live uploads kept", rd("up/customer.jpg") == "upload\n" and rd("up/live.txt") == "mine\n"); ok("settings point at the live database again", site("stage1.test")[1] == "http://www.stage1.test /home/tstage/public_html/data tstage_shop2 5", site("stage1.test")); ok("backup made first", len(p.do("backup.list")["backups"]) == n + 1)
    r = p.job("staging.push", id=s["id"], files=True, database=True); ok("database pushed", r["status"] == "done" and "0 changed" in r["log"], r["log"]); v = db("select v from o order by id;", "tstage_shop").stdout.split("\n"); ok("  with the live address", v[4] == "http://www.stage1.test/new" and v[1] == outer and v[0].startswith("http://www.stage1.test/a and http://www.stage1.test.au/") and "a live order" not in v, v); ok("site works afterwards", site("stage1.test")[1].endswith("tstage_shop2 5"), site("stage1.test"))
    p.do("staging.delete", id=s["id"]); time.sleep(1); ok("copy deleted", not os.path.exists(H + "/" + S) and [x["name"] for x in p.do("db.list")["databases"]] == ["tstage_shop"] and [x["name"] for x in p.do("db.list")["users"]] == ["tstage_shop"] and "staging.stage1.test" not in [x["name"] for x in p.do("domains.list")["domains"]] and site("stage1.test")[1].endswith("tstage_shop2 5"))
    r = p.job("software.install", app="wordpress", domain_id=add["id"], title="Staged", admin_user="boss", admin_password="Wp-Passw0rd-1", admin_email="a@example.com"); ok("WordPress installed", r["status"] == "done", r["log"]); r = p.job("staging.create", domain_id=add["id"]); ok("WordPress copied", r["status"] == "done", r["log"]); a, b = site("staging-blog.stage1.test"), site("blog.stage1.test"); ok("  runs on its own address", a[0] == 200 and "Staged" in a[1] and "//staging-blog.stage1.test" in a[1] and "//blog.stage1.test" not in a[1], a[1][:300]); ok("  live one unchanged", "Staged" in b[1] and "staging-blog" not in b[1])
    ok("WordPress and its copy scan clean", (lambda r: r["status"] == "done" and not p.do("scan.list")["found"])(p.job("scan.start")), p.do("scan.list"))


def t_malware(ad):
    p = account(ad, "tscan", "scan1.test"); H = "/home/tscan/"; W = "public_html/"; ev = "ev" + "al"; b64 = "base64_" + "decode"; ok("clean site", p.job("scan.start")["status"] == "done" and p.do("scan.list")["found"] == [], p.do("scan.list"))
    bad = {"a.php": "<?php @%s(gzinflate(%s('x')));" % (ev, b64), "b.php": "<?php sys" + "tem($_GET['c']);", "c.php": "<?php $_POST['a']($_POST['b']);", "logo.png": "\x89PNG junk <?php $x = 1; ?>", "e.txt": "X5O!P%@AP[4\\PZX54(P^)7CC)7}$" + "EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"}
    odd = {"wp-content/uploads/2026/x.php": "<?php echo 1;", "up.php": "<?php move_uploaded_file($_FILES['f']['tmp_name'], $_FILES['f']['name']);", "sub/.htaccess": "RewriteEngine On\nRewriteCond %{HTTP_REFERER} google\nRewriteRule .* http://spam.test/ [R]\n"}
    good = {"wp-content/uploads/index.php": "<?php\n// Silence is golden.\n", "ok1.php": "<?php $db->exec($_GET_x); $x = json_decode(%s($s)); function evaluate($a) { return 1; } curl_exec($ch);" % b64, "note.txt": "use <?php to start"}
    sh("cd %s%s && mkdir -p wp-content/uploads/2026 sub" % (H, W))
    for f, v in {**bad, **odd, **good}.items(): open(H + W + f, "wb").write(v.encode("latin-1"))
    sh("chown -R tscan: %s%s; ln -s /etc/passwd %s%slink.php" % (H, W, H, W)); r = p.job("scan.start"); F = {x["path"][len(W):]: x for x in p.do("scan.list")["found"]}; ok("dangerous files found", {k for k, x in F.items() if x["level"] == 2} == set(bad), {k: x["what"] for k, x in F.items()}); ok("suspicious files found", {k for k, x in F.items() if x["level"] == 1} == set(odd), {k: x["what"] for k, x in F.items()})
    i = F["b.php"]["id"]; p.do("scan.act", id=i, action="hold"); ok("quarantine", not os.path.exists(H + W + "b.php") and os.stat(H + ".quarantine/%d" % i).st_mode & 0o777 == 0o400 and site("scan1.test", "/b.php?c=id")[0] == 404); p.do("scan.act", id=i, action="restore"); ok("put back", os.path.exists(H + W + "b.php")); p.do("scan.act", id=F["up.php"]["id"], action="ignore"); p.job("scan.start"); G = {x["path"][len(W):]: x["state"] for x in p.do("scan.list")["found"]}; ok("marked safe stays safe", G["up.php"] == "ignored" and G["b.php"] == "ignored" and G["a.php"] == "found", G)
    open(H + W + "up.php", "a").write("// changed"); p.job("scan.start"); G = {x["path"][len(W):]: x for x in p.do("scan.list")["found"]}; ok("until it changes", G["up.php"]["state"] == "found", G["up.php"]); o = account(ad, "tscan2", "scan2.test"); ok("isolated between accounts", "error" in o("scan.act", id=F["a.php"]["id"], action="hold") and not o.do("scan.list")["found"])
    r = ad.job("admin.scan_start"); a = {x["username"]: x for x in ad.do("admin.scan")["accounts"]}; ok("all accounts", r["status"] == "done" and a["tscan"]["bad"] >= 4 and a["tscan2"]["bad"] == 0, r["log"]); L = [k for k, x in a.items() if (x["bad"] or x["odd"]) and k != "tscan"]; ok("no false alarms on the other test sites", not L, L); ad.do("admin.alerts_check"); ok("alert raised", any("Malware found in tscan" in x["title"] for x in ad.do("admin.alerts")["now"]), ad.do("admin.alerts")["now"]); u = [x for x in ad.do("accounts.list") if x["username"] == "tscan"][0]["id"]; ad.do("accounts.delete", id=u, confirm="tscan"); ad.do("admin.alerts_check"); ok("alert cleared", not any("Malware" in x["title"] for x in ad.do("admin.alerts")["now"]))


def t_outage(ad):
    p = account(ad, "toutage", "outage.test")
    try: sh("systemctl stop mariadb"); r = ad("accounts.delete", id=p.id, confirm="toutage"); ok("account kept while the database is down", "not running" in str(r.get("error")) and any(a["username"] == "toutage" for a in ad.do("accounts.list")) and sh("id toutage").returncode == 0, r)
    finally: sh("systemctl start mariadb")
    ad.do("accounts.delete", id=p.id, confirm="toutage"); ok("account and login removed once it is back", sh("id toutage").returncode and not os.path.exists("/home/toutage"))


def t_data(ad):
    p = account(ad, "tdata", "data.test"); d = p.main; r = p.do("db.wizard", name="app", user="app", password="Db'Pass\"w0rd-1\\")
    ok("database wizard", r["database"] == "tdata_app"); my = lambda q, u="tdata_app", w="Db'Pass\"w0rd-1\\", db="tdata_app": subprocess.run(["mariadb", "-N", "-h", "127.0.0.1", "-u", u, db, "-e", q], env={**os.environ, "MYSQL_PWD": w}, capture_output=True, text=True); x = my("create table t(a text); insert into t values('keep me é'); select * from t"); ok("database usable", "keep me é" in x.stdout, x.stderr)
    L = p.do("db.list"); db, us = L["databases"][0], L["users"][0]; p.do("db.grant", db_id=db["id"], dbuser_id=us["id"], privs=["SELECT"]); ok("limited privileges", my("insert into t values('x')").returncode and not my("select 1").returncode); p.do("db.grant", db_id=db["id"], dbuser_id=us["id"], privs="ALL"); p.do("db.user_password", id=us["id"], password="Second-Passw0rd-2"); ok("change database password", not my("select 1", w="Second-Passw0rd-2").returncode); ok("repair", "OK" in p.do("db.maintain", id=db["id"], action="--auto-repair")["output"]); ok("remote access off by default", "error" in p("db.host_add", host="203.0.113.5"))
    s = p.do("db.sso")["path"]; c = http.client.HTTPSConnection("127.0.0.1", 443, context=CTX, timeout=60); jar = {}
    def get(u):
        for _ in range(6):
            c.request("GET", u, headers={"Host": "server.panel.test", "Cookie": "; ".join("%s=%s" % i for i in jar.items())}); r = c.getresponse(); b = r.read().decode("utf-8", "replace")
            for v in r.headers.get_all("Set-Cookie") or []: k, _, w = v.split(";")[0].partition("="); jar[k] = w
            if r.status in (301, 302) and r.getheader("Location"): u = urllib.parse.urljoin("https://server.panel.test" + u, r.getheader("Location")).replace("https://server.panel.test", "")
            else: break
        return r.status, b
    st, b = get(s); ok("phpMyAdmin one-click", st == 200 and "tdata" in b and "pma_password" not in b, (st, re.sub(r"\s+", " ", re.sub("<[^>]+>", " ", b))[-600:])); ok("phpMyAdmin link works once", get(s)[0] == 403)
    dig = lambda n, t: sh("dig +short @%s %s %s" % (IP, n, t)).stdout.strip(); ok("DNS A", dig("data.test", "A") == IP, dig("data.test", "A")); ok("DNS MX", dig("data.test", "MX") == "10 mail.data.test."); ok("DNS DKIM", "v=DKIM1" in dig("freepanel._domainkey.data.test", "TXT")); ok("DNS NS", (ad.do("admin.settings")["ns1"] + ".") in dig("data.test", "NS").split())
    p.do("dns.save", domain_id=d, name="shop", type="CNAME", value="shops.example.com"); ok("add record", any(dig("shop.data.test", "CNAME") == "shops.example.com." or time.sleep(.3) for _ in range(10))); R = [x for x in p.do("dns.list", domain_id=d)["records"] if x["name"] == "shop"][0]; p.do("dns.save", domain_id=d, id=R["id"], name="shop", type="TXT", value='say "hi"; ok\\'); ok("TXT quoting", any(dig("shop.data.test", "TXT") == '"say \\"hi\\"; ok\\\\"' or time.sleep(.3) for _ in range(10)), dig("shop.data.test", "TXT")); ok("long TXT", "result" in p("dns.save", domain_id=d, name="long", type="TXT", value="x" * 600))
    ok("conflicting record rejected", "error" in p("dns.save", domain_id=d, name="www", type="A", value="1.2.3.4")); ok("zone unchanged after rejection", dig("www.data.test", "CNAME") == "data.test."); ok("injection rejected", "error" in p("dns.save", domain_id=d, name="x", type="TXT", value="a\n$INCLUDE /etc/shadow")); ok("no zone transfer", "Transfer failed" in sh("dig @%s data.test AXFR" % IP).stdout); ok("no open recursion", "REFUSED" in outside("dig @%s example.com A" % IP), outside("dig @%s example.com A" % IP))
    p.do("dns.dnssec", domain_id=d, on=True)
    for _ in range(20):
        ds = p.do("dns.list", domain_id=d)["ds"]
        if ds and "RRSIG" in sh("dig +dnssec @%s data.test SOA" % IP).stdout: break
        time.sleep(.5)
    ok("DNSSEC signing", " DS " in ds and "RRSIG" in sh("dig +dnssec @%s data.test SOA" % IP).stdout, ds)
    p.do("mail.create", domain_id=d, local="kept", password="Mail-Passw0rd-1"); put(p, "public_html/keep.txt", "version 1"); [ad.do("admin.backup_delete", id=b["id"]) for b in p.do("backup.list")["backups"]]; r = p.job("backup.create"); ok("backup", r["status"] == "done", r["log"]); B = p.do("backup.list")["backups"][0]; put(p, "public_html/keep.txt", "version 2"); my("delete from t", w="Second-Passw0rd-2")
    r = p.job("backup.restore", id=B["id"], what=["files", "databases"]); ok("restore files", site("data.test", "/keep.txt")[1] == "version 1", r["log"]); ok("restore database", "keep me é" in my("select * from t", w="Second-Passw0rd-2").stdout, r["log"]); rr, body = p.raw("GET", "/api/backup.download?id=%d" % B["id"]); import io, tarfile; tf = tarfile.open(fileobj=io.BytesIO(body), mode="r:gz"); names = tf.getnames(); ok("download backup", rr.status == 200 and names[0] == "meta.json" and {"home.tar", "db-mysql-tdata_app.sql"} <= set(names) and sum(m.size for m in tf) == B["size"], names)
    sh("head -c 20000000 /dev/urandom >/home/tdata/public_html/big.bin; mkdir -p '/home/tdata/public_html/my files'; echo secret >'/home/tdata/public_html/my files/x'; chown -R tdata: /home/tdata/public_html"); r = p.job("backup.create"); B1 = p.do("backup.list")["backups"][0]; time.sleep(1.1); r = p.job("backup.create"); B2 = p.do("backup.list")["backups"][0]
    ok("an unchanged backup takes almost no space", B1["added"] > 19e6 and B2["added"] < 2e6 and B2["size"] > 20e6, (B1, B2)); e = p("backup.skip", folders="../etc"); ok("folders outside the account refused", "error" in e, e)
    p.do("backup.skip", folders="public_html/big.bin\n/public_html/my files/\n\n"); time.sleep(1.1); r = p.job("backup.create"); L = p.do("backup.list"); B3 = L["backups"][0]; ok("folders left out", L["skip"] == ["public_html/big.bin", "public_html/my files"] and B3["size"] < 15e6 and "Leaving out" in r["log"], (L["skip"], B3))
    sh("rm -rf /home/tdata/public_html/big.bin"); r = p.job("backup.restore", id=B2["id"], what=["files"]); ok("older backup restores in full", os.path.getsize("/home/tdata/public_html/big.bin") == 20000000 and os.stat("/home/tdata/public_html/big.bin").st_uid == os.stat("/home/tdata/public_html").st_uid, r["log"]); sh("rm -rf /home/tdata/public_html/big.bin")
    [p.do("backup.delete", id=x["id"]) for x in (B1, B2)]; use = lambda: int(sh("du -sb /var/backups/freepanel/tdata/repo").stdout.split()[0]); ok("deleting backups frees their space", any(use() < 15e6 or time.sleep(1) for _ in range(30)), use()); r = p.job("backup.restore", id=B["id"], what=["files"]); ok("other backups unharmed", r["status"] == "done", r["log"])
    ad.do("accounts.delete", id=p.id, confirm="tdata"); time.sleep(2); ok("account fully removed", not os.path.exists("/home/tdata") and sh("id tdata").returncode and "tdata" not in sh("mariadb -N -e 'show databases; select user from mysql.user'").stdout and not dig("data.test", "A"))
    b = [x for x in ad.do("admin.backups")["backups"] if x["username"] == "tdata"][0]; r = ad.job("admin.backup_restore", id=b["id"]); ok("recreate deleted account from backup", r["status"] == "done", r["log"]); ok("  site back", site("data.test", "/keep.txt")[1] == "version 1"); ok("  database and password back", "keep me é" in my("select * from t", w="Second-Passw0rd-2").stdout); ok("  DNS back", dig("data.test", "A") == IP); ok("  same panel password", "result" in Panel()("login", username="tdata", password=UPW))
    i = imaplib.IMAP4_SSL("127.0.0.1", 993, ssl_context=CTX); ok("  mailbox back", i.login("kept@data.test", "Mail-Passw0rd-1")[0] == "OK")
    # moving to another server: the backup folder alone, then a downloaded archive alone
    q = [x for x in ad.do("accounts.list") if x["username"] == "tdata"][0]["id"]; ad.do("accounts.delete", id=q, confirm="tdata"); time.sleep(1); n = len([x for x in ad.do("admin.backups")["backups"] if x["username"] == "tdata"])
    sh("python3 -c \"import sqlite3; c=sqlite3.connect('/var/lib/freepanel/panel.db', timeout=30); c.execute('delete from backups where username=?', ('tdata',)); c.commit()\""); L = [x for x in ad.do("admin.backups")["backups"] if x["username"] == "tdata"]; ok("backups found in a copied folder", len(L) == n and all(x["kind"] == "imported" for x in L), (n, L))
    r = ad.job("admin.backup_restore", id=L[-1]["id"]); ok("account rebuilt from it", r["status"] == "done" and site("data.test", "/keep.txt")[1] == "version 1" and "keep me é" in my("select * from t", w="Second-Passw0rd-2").stdout, r["log"])
    q = [x for x in ad.do("accounts.list") if x["username"] == "tdata"][0]["id"]; ad.do("accounts.delete", id=q, confirm="tdata"); time.sleep(1); open("/var/backups/freepanel/tdata/moved.tar.gz", "wb").write(body); m = [x for x in ad.do("admin.backups")["backups"] if x["file"].endswith("moved.tar.gz")][0]
    r = ad.job("admin.backup_restore", id=m["id"]); ok("account rebuilt from a downloaded archive", r["status"] == "done" and site("data.test", "/keep.txt")[1] == "version 1" and "keep me é" in my("select * from t", w="Second-Passw0rd-2").stdout, r["log"]); [ad("admin.backup_delete", id=x["id"]) for x in ad.do("admin.backups")["backups"] if x["username"] == "tdata"]
    r = ad.job("admin.backup_now"); ok("nightly backup of every account", r["status"] == "done", r["log"][-600:])


def t_apps(ad):
    p = account(ad, "tapps", "apps.test"); d = p.main; sub = p.do("domains.add", type="sub", name="node", parent=d)["id"]; sub2 = p.do("domains.add", type="sub", name="py", parent=d)["id"]
    p.do("files.op", op="mkdir", path="napp"); put(p, "napp/server.js", "require('http').createServer((q,r)=>r.end('node '+process.env.GREETING+' '+require('os').userInfo().username)).listen(process.env.PORT,'127.0.0.1')"); p.do("apps.save", name="n", domain_id=sub, dir="napp", command="exec node server.js", env={"GREETING": 'he "said" $HOME'})
    p.do("files.op", op="mkdir", path="papp"); put(p, "papp/app.py", "import os,http.server as h\nclass H(h.BaseHTTPRequestHandler):\n  def do_GET(s): s.send_response(200); s.end_headers(); s.wfile.write(b'python '+os.environ['USER'].encode())\nh.HTTPServer(('127.0.0.1',int(os.environ['PORT'])),H).serve_forever()\n"); p.do("apps.save", name="p", domain_id=sub2, dir="papp", command="exec python3 app.py")
    for _ in range(20):
        a, b = site("node.apps.test")[1], site("py.apps.test")[1]
        if a.startswith("node") and b.startswith("python"): break
        time.sleep(.5)
    ok("Node.js app", a == 'node he "said" $HOME tapps', a); ok("Python app", b == "python tapps", b); ok("/webmail works beside an app", site("node.apps.test", "/webmail/")[0] == 302); A = p.do("apps.list")["apps"]; ok("app status", all(x["state"] == "active" for x in A), A); p.do("apps.delete", id=A[0]["id"]); ok("app removed", len(sh("ls /etc/systemd/system | grep freepanel-app").stdout.split()) >= 1 and not os.path.exists("/etc/systemd/system/freepanel-app-%d.service" % A[0]["id"]))

def install_app(ad, app, i, path=""):
    n = "ta" + app[:9]; p = account(ad, n, app + ".test"); d = p.main; r = p.job("software.install", app=app, domain_id=d, path=path, title="Tom's \"Place\"", admin_user="tomadmin", admin_password="App-Passw0rd-12!", admin_email="tom@example.com")
    ok(app + " installs", r["status"] == "done", r["log"][-1200:])
    if r["status"] != "done": ok(app + " cleans up after failure", p.do("db.list")["databases"] == [] and "This site is ready" in site(app + ".test")[1]); return
    I = p.do("software.list")["installed"][0]; H = {}; base = "/" + (path + "/" if path else "")
    if I["setup"]:
        ok(app + " locked for strangers", site(app + ".test", base)[0] == 401); H = {"Authorization": "Basic " + base64.b64encode(b"setup:" + re.search(r"Password: (\S+)", r["log"])[1].encode()).decode()}
    u, jar = base, {}
    for _ in range(6):
        s, b, h = site(app + ".test", u, headers={**H, "Cookie": "; ".join("%s=%s" % x for x in jar.items()), "User-Agent": "Mozilla/5.0"})
        for v in h.headers.get_all("Set-Cookie") or []: k, _, w = v.split(";")[0].partition("="); jar[k] = w
        if s in (301, 302, 303, 307) and h.getheader("Location"): u = urllib.parse.urljoin("http://%s.test%s" % (app, u), h.getheader("Location")); u = urllib.parse.urlparse(u)._replace(scheme="", netloc="").geturl()
        else: break
    text = re.sub(r"\s+", " ", re.sub("(?s)<(script|style).*?</\\1>|<[^>]+>", " ", b)); want = {"nextcloud": "Nextcloud", "freshrss": "FreshRSS|Place", "opencart": "Store|OpenCart", "grav": "Grav", "matomo": "Matomo", "piwigo": "Piwigo", "mybb": "MyBB", "osticket": "osTicket"}.get(app, "Place"); ok(app + " answers (%s)" % u[:50], s == 200 and re.search(want, b) and "Fatal error" not in b, (s, text[:400]))
    if app == "wordpress":
        q = urllib.parse.urlencode({"log": "tomadmin", "pwd": "App-Passw0rd-12!", "testcookie": "1"}); s, b, _ = site("wordpress.test", base + "wp-login.php", method="POST", body=q, headers={"Content-Type": "application/x-www-form-urlencoded", "Cookie": "wordpress_test_cookie=WP%20Cookie%20check"}); ok("WordPress sign-in", s == 302, s); ok("WordPress pretty links", site("wordpress.test", base + "hello-world/")[0] == 200); ok("wp-config private", oct(os.stat("/home/%s/public_html/%swp-config.php" % (n, base[1:])).st_mode & 0o777) == "0o600"); p.do("software.wp_reset", dir=I["dir"], username="tomadmin", password="Wp-Passw0rd-99"); ok("refuses non-empty folder", "not empty" in p("software.install", app="matomo", domain_id=d, path=path).get("error", ""))
    if I["setup"]: p.do("software.publish", id=I["id"]); ok(app + " unlocks", site(app + ".test", base)[0] != 401)
    p.do("software.remove", id=I["id"]); ok(app + " removes cleanly", p.do("db.list")["databases"] == [] and p.do("software.list")["installed"] == [] and (path or "This site is ready" in site(app + ".test")[1]) and not [x for x in os.listdir("/home/" + n) if "data-" in x or "nextcloud-" in x]); ad.do("accounts.delete", id=p.id, confirm=n)


for _i, _a in enumerate("wordpress joomla drupal backdrop grav phpbb flarum mybb mediawiki dokuwiki opencart moodle nextcloud piwigo matomo osticket freshrss".split()): globals()["t_app_" + _a] = lambda ad, a=_a, i=_i: install_app(ad, a, i, "blog" if a == "wordpress" else "")



def t_ips(ad):
    """Needs a server whose main address is on its network card, like most VPSs."""
    import ipaddress
    old = ad.do("admin.settings").get("ip"); old = ad.do("admin.ips")["main"]
    for a in ad.do("accounts.list"):
        if a["ip"]: ad.do("admin.ip_assign", id=a["id"], ip="")
    for i in ad.do("admin.ips")["ips"]: ad.do("admin.ip_remove", id=i["id"])
    if old != IP: ad.do("admin.settings_save", ip=IP)
    r = ad.do("admin.ips"); ok("main address is on the card", r["main"] == IP and not r["nat"], r)
    n = ipaddress.ip_network(json.loads(sh("ip -j -4 addr show eth0").stdout)[0]["addr_info"][0]["local"] + "/24", strict=False); gw = sh("ip -4 route show default | awk '{print $3}'").stdout.strip()
    A, B, C = [str(x) for x in list(n.hosts())[200:240] if str(x) not in (IP, gw)][:3]; rng = A + "-" + B.split(".")[-1]
    on = lambda i: i in sh("ip -4 addr show eth0").stdout
    for bad in ("nonsense", "1.2.3.0/16", "127.0.0.1", "224.0.0.1", "1.2.3.9-5", "::1", ""): ok("refuses %r" % bad, "error" in ad("admin.ip_add", addresses=bad))
    ok("refuses the main address", "already listed" in ad("admin.ip_add", addresses=IP).get("error", "")); ok("refuses an address in use", "another machine" in ad("admin.ip_add", addresses=gw).get("error", ""))
    r = ad.do("admin.ip_add", addresses=rng + " " + gw, label="block"); ok("range added, used address left out", r["added"] == [A, B] and r["skipped"] == [[gw, "another machine uses it"]], r); ok("addresses are on the card", on(A) and on(B))
    L = {i["ip"]: i for i in ad.do("admin.ips")["ips"]}; ok("internet reached through it", ad.do("admin.ip_check", id=L[A]["id"])["ok"])
    sh("ip addr add %s/32 dev eth0" % C); ok("finds an address already set up", C in ad.do("admin.ips")["found"]); ad.do("admin.ip_add", addresses=C, shared=True); L = {i["ip"]: i for i in ad.do("admin.ips")["ips"]}; ok("it is listed but not managed", L[C]["managed"] == 0 and L[C]["shared"] == 1)
    p = account(ad, "tips", "ips.test"); p2 = account(ad, "tipsb", "ipsb.test"); put(p, "public_html/index.html", "DEDICATED"); put(p2, "public_html/index.html", "OTHER")
    sub = p.do("domains.add", type="sub", name="aaa", parent=p.main); p.do("dns.save", domain_id=p.main, name="extra", type="A", value=IP); p.do("dns.save", domain_id=p.main, name="away", type="A", value="198.51.100.7")
    ad.do("admin.ip_assign", id=p.id, ip=A)
    def at(ip, host, tls=False):
        c = http.client.HTTPSConnection(ip, 443, context=CTX, timeout=20) if tls else http.client.HTTPConnection(ip, 80, timeout=20); c.request("GET", "/", headers={"Host": host}); return c.getresponse().read().decode("utf-8", "replace")
    dig = lambda n: sh("dig +short @127.0.0.1 %s A" % n).stdout.split()
    time.sleep(1); ok("bare address shows the site", "DEDICATED" in at(A, A)); ok("and over https", "DEDICATED" in at(A, A, True)); ok("main domain wins over a subdomain", "DEDICATED" in at(A, "unknown.example")); ok("site still answers on the main address", "DEDICATED" in at(IP, "ips.test"))
    ok("other accounts don't answer there", "OTHER" not in at(A, "ipsb.test")); ok("other accounts are unaffected", "OTHER" in at(IP, "ipsb.test")); ok("main address by number shows no account", not re.search("DEDICATED|OTHER", at(IP, IP)))
    ok("DNS moved", dig("ips.test") == [A] and dig("mail.ips.test") == [A] and dig("aaa.ips.test") == [A] and dig("extra.ips.test") == [A], (dig("ips.test"), dig("aaa.ips.test"))); ok("unrelated record kept", dig("away.ips.test") == ["198.51.100.7"]); ok("account sees its address", p.do("me.info")["ip"] == A and p.do("domains.list")["ip"] == A)
    ok("SPF still names the sending address", "ip4:" + IP in sh("dig +short @127.0.0.1 ips.test TXT").stdout); p.do("domains.add", type="addon", name="ipsadd.test"); ok("new domains start on it", dig("ipsadd.test") == [A], dig("ipsadd.test"))
    ok("dedicated means one account", "dedicated" in ad("admin.ip_assign", id=p2.id, ip=A).get("error", "")); ok("unknown address refused", "error" in ad("admin.ip_assign", id=p2.id, ip="198.51.100.9")); ok("accounts can't choose", p("admin.ip_assign", id=p.id, ip=B).get("code") == 403 and p("admin.ips").get("code") == 403)
    ok("used address can't be removed", "still used" in ad("admin.ip_remove", id=L[A]["id"]).get("error", ""))
    ad.do("admin.ip_assign", id=p2.id, ip=C); pk = ad.do("packages.list")["packages"][0]["id"]
    for a in ad.do("accounts.list"):
        if a["username"] == "tipsc": ad.do("accounts.delete", id=a["id"], confirm="tipsc")
    r = ad.do("accounts.create", username="tipsc", domain="ipsc.test", password=UPW, email="o@example.com", package_id=pk, ip=C); ok("created on a shared address", r["ip"] == C and dig("ipsc.test") == [C], r); ok("two accounts share it", "OTHER" in at(C, "ipsb.test") and "ipsc.test" in at(C, "ipsc.test")); ok("shared address by number shows no account", "OTHER" not in at(C, C) and "public_html" not in at(C, C))
    ok("shared with two can't become dedicated", "Several" in ad("admin.ip_save", id=L[C]["id"], shared=False).get("error", "")); ad.do("accounts.delete", id=r["id"], confirm="tipsc"); time.sleep(1); ad.do("admin.ip_save", id=L[C]["id"], shared=False); ok("one left, now dedicated", "OTHER" in at(C, C)); ad.do("admin.ip_save", id=L[C]["id"], shared=True)
    b = ad.job("admin.backup_now", id=p.id); ok("backup", b["status"] == "done", b); ad.do("accounts.delete", id=p.id, confirm="tips"); time.sleep(1); ok("deleting frees the address", not [i for i in ad.do("admin.ips")["ips"] if i["ip"] == A][0]["accounts"])
    f = [x for x in ad.do("admin.backups")["backups"] if x["username"] == "tips"][0]; r = ad.job("admin.backup_restore", id=f["id"]); ok("restored to the same address", r["status"] == "done" and dig("ips.test") == [A] and "DEDICATED" in at(A, A), r)
    x = [a for a in ad.do("accounts.list") if a["username"] == "tips"][0]; ad.do("accounts.delete", id=x["id"], confirm="tips"); time.sleep(1); ad.do("admin.ip_assign", id=p2.id, ip=A); r = ad.job("admin.backup_restore", id=f["id"]); ok("address taken meanwhile: restored on the main one", r["status"] == "done" and dig("ips.test") == [IP], (r, dig("ips.test")))
    sh("ip addr del %s/32 dev eth0; ip addr del %s/32 dev eth0" % (A, B)); ok("lost addresses come back", any(time.sleep(1) or (on(A) and on(B)) for _ in range(45)))
    ad.do("admin.ip_assign", id=p2.id, ip=""); ok("back to the main address", dig("ipsb.test") == [IP] and "OTHER" in at(IP, "ipsb.test"))
    for i in ad.do("admin.ips")["ips"]: ad.do("admin.ip_remove", id=i["id"])
    time.sleep(1); ok("removed from the card", not on(A) and not on(B)); ok("address FreePanel didn't set up is left alone", on(C)); sh("ip addr del %s/32 dev eth0" % C)
    for a in ad.do("accounts.list"):
        if a["username"] in ("tips", "tipsb"): ad.do("accounts.delete", id=a["id"], confirm=a["username"])
    if old != IP: ad.do("admin.settings_save", ip=old)


def t_letsencrypt(ad):
    """The whole certificate flow against Pebble, the test CA published by Let's Encrypt."""
    if not os.path.exists("/root/dl/pebble-linux-amd64"): sh("mkdir -p /root/dl && cd /root/dl && curl -fsSL https://github.com/letsencrypt/pebble/releases/latest/download/pebble-linux-amd64.tar.gz | tar xz")
    sh("cd /root/dl && openssl req -x509 -newkey rsa:2048 -nodes -days 30 -subj /CN=localhost -addext subjectAltName=DNS:localhost,IP:127.0.0.1 -keyout pk.pem -out pc.pem && cp pc.pem /usr/local/share/ca-certificates/pebble-test.crt && update-ca-certificates; chmod +x pebble-linux-amd64/linux/amd64/pebble")
    sh("rm -rf /etc/letsencrypt/accounts/localhost*")     # the test CA forgets its accounts when it stops
    json.dump({"pebble": {"listenAddress": "127.0.0.1:14000", "managementListenAddress": "127.0.0.1:15000", "certificate": "/root/dl/pc.pem", "privateKey": "/root/dl/pk.pem", "httpPort": 80, "tlsPort": 443, "ocspResponderURL": ""}}, open("/root/dl/p.json", "w"))
    peb = subprocess.Popen(["/root/dl/pebble-linux-amd64/linux/amd64/pebble", "-config", "/root/dl/p.json", "-dnsserver", IP + ":53"], stdout=open("/root/dl/log", "w"), stderr=subprocess.STDOUT, env={**os.environ, "PEBBLE_VA_NOSLEEP": "1", "PEBBLE_WFE_NONCEREJECT": "0"}); time.sleep(1.5)
    def served(h):
        x = CTX.wrap_socket(socket.create_connection(("127.0.0.1", 443)), server_hostname=h); d = ssl.DER_cert_to_PEM_cert(x.getpeercert(True)); x.close(); return subprocess.run(["openssl", "x509", "-noout", "-issuer", "-ext", "subjectAltName"], input=d, capture_output=True, text=True).stdout
    try:
        p = account(ad, "tssl", "ssl.test"); d = p.main; ad.do("admin.settings_save", le_agree="0"); r = p.job("ssl.issue", id=d); ok("terms must be accepted first", r["status"] == "failed" and "terms" in r["log"], r["log"])
        ad.do("admin.settings_save", le_agree="1", acme_server="https://localhost:14000/dir", resolver=IP); c = p.do("ssl.check", id=d); ok("readiness check", all(n["ok"] for n in c["names"]) and [n["name"] for n in c["names"]] == ["ssl.test", "www.ssl.test", "mail.ssl.test", "webmail.ssl.test"], c); I = p.job("software.install", app="wordpress", domain_id=d, title="S", admin_user="tomadmin", admin_password="App-Passw0rd-12!", admin_email="tom@example.com")
        r = p.job("ssl.issue", id=d, redirect=True); ok("certificate issued", r["status"] == "done", r["log"][-900:]); x = served("ssl.test"); ok("served to visitors, with www", "Pebble" in x and "DNS:ssl.test" in x and "DNS:www.ssl.test" in x, x); s, b, h = site("ssl.test"); ok("HTTPS redirect on", s == 301 and h.getheader("Location").startswith("https://")); s, b, _ = site("ssl.test", tls=True); ok("WordPress moved to https", s == 200 and "https://ssl.test/wp-" in b and "http://ssl.test/wp-" not in b, (s, b[:200]))
        n = p.do("domains.add", type="sub", name="shop", parent=d)["id"]; al = p.do("domains.add", type="alias", name="ssl-alias.test", parent=d); far = p.do("domains.add", type="addon", name="elsewhere.test")["id"]; z = [x for x in p.do("dns.list", domain_id=far)["records"] if x["name"] == "@" and x["type"] == "A"][0]; p.do("dns.save", domain_id=far, id=z["id"], name="@", type="A", value="203.0.113.9")
        r = p.job("ssl.issue_all"); ok("secure all sites", r["status"] == "done" and "2 secured, 1 waiting for DNS, 0 failed" in r["log"], r["log"][-1200:]); ok("subdomain secured", "Pebble" in served("shop.ssl.test")); ok("new alias added to certificate", "ssl-alias.test" in served("ssl.test"), served("ssl.test")); ok("site hosted elsewhere left alone", "Pebble" not in served("elsewhere.test"))
        before = served("ssl.test") + sh("openssl x509 -noout -serial -in /etc/letsencrypt/live/ssl.test/fullchain.pem").stdout; r = sh("certbot renew --cert-name ssl.test --force-renewal --no-random-sleep-on-renew"); ok("renewal", r.returncode == 0 and sh("openssl x509 -noout -serial -in /etc/letsencrypt/live/ssl.test/fullchain.pem").stdout not in before, r.stderr[-500:]); ok("renewed certificate is live", sh("echo | openssl s_client -connect 127.0.0.1:443 -servername ssl.test 2>/dev/null | openssl x509 -noout -serial").stdout == sh("openssl x509 -noout -serial -in /etc/letsencrypt/live/ssl.test/fullchain.pem").stdout); ok("renewal timer active", sh("systemctl is-active certbot.timer").stdout.strip() == "active")
        # mail. and webmail. names
        p.do("mail.create", domain_id=d, local="tom", password="Mail-Passw0rd-1", quota_mb=50)
        mailcert = lambda h, port, *a: sh("echo | openssl s_client -connect 127.0.0.1:%d -servername %s %s 2>/dev/null | openssl x509 -noout -serial -ext subjectAltName" % (port, h, " ".join(a))).stdout
        serial = lambda n: sh("openssl x509 -noout -serial -in /etc/letsencrypt/live/%s/fullchain.pem" % n).stdout.strip()
        ok("webmail. has its own certificate", "Pebble" in served("webmail.ssl.test") and "DNS:webmail.ssl.test" in served("webmail.ssl.test"), served("webmail.ssl.test"))
        s, b, h = site("webmail.ssl.test", "/webmail/", tls=True); ok("webmail. opens webmail", s == 200 and "_token" in b, (s, b[:200])); s, b, h = site("mail.ssl.test"); ok("mail. leads to webmail", s == 302 and h.getheader("Location") == "https://mail.ssl.test/webmail/", (s, h.getheader("Location")))
        s, b, h = site("ssl.test", "/webmail", tls=True); ok("/webmail on the site leads to webmail", s == 302 and h.getheader("Location") == "https://webmail.ssl.test/webmail/", (s, h.getheader("Location"))); s, b, h = site("ssl.test", "/webmail/"); ok("/webmail works over http too", s == 302 and h.getheader("Location") == "https://webmail.ssl.test/webmail/", (s, h.getheader("Location")))
        time.sleep(1); M = {k: mailcert("mail.ssl.test", *a) for k, a in {"imap": (993,), "pop3": (995,), "smtp 465": (465,), "smtp 587": (587, "-starttls smtp"), "smtp 25": (25, "-starttls smtp")}.items()}; ok("mail programs get the domain's certificate, renewed", all(serial("ssl.test") in x and "DNS:mail.ssl.test" in x for x in M.values()), M)
        ok("other names still get the server's certificate", "server.panel.test" in mailcert("server.panel.test", 993) and "server.panel.test" in mailcert("server.panel.test", 465)); ok("mail app settings name the domain", next(x["host"] for x in p.do("mail.list")["domains"] if x["id"] == d) == "mail.ssl.test"); ok("mail keys readable by root only", sh("stat -c '%a %U' /etc/postfix/freepanel/sni /etc/postfix/freepanel/sni.db").stdout.split() == ["600", "root"] * 2)
        i = imaplib.IMAP4_SSL("127.0.0.1", 993, ssl_context=CTX); i.login("tom@ssl.test", "Mail-Passw0rd-1"); i.logout(); ok("mail sign-in still works", True)
        # a mail name kept elsewhere is left out, then picked up by itself once it points here
        o = account(ad, "tsslmx", "mx-ssl.test"); z = [x for x in o.do("dns.list", domain_id=o.main)["records"] if x["name"] == "mail" and x["type"] == "A"][0]; o.do("dns.save", domain_id=o.main, id=z["id"], name="mail", type="A", value="203.0.113.9"); r = o.job("ssl.issue", id=o.main); x = served("mx-ssl.test"); ok("mail server elsewhere left out", r["status"] == "done" and "DNS:webmail.mx-ssl.test" in x and "DNS:mail.mx-ssl.test" not in x, r["log"][-600:] + x)
        o.do("dns.save", domain_id=o.main, id=z["id"], name="mail", type="A", value=IP)
        # a mail name that can't be validated never costs the site its certificate
        open("/etc/apache2/freepanel/zz-atest.conf", "w").write("<VirtualHost *:80>\nServerName webmail.fall-ssl.test\nRedirectMatch 403 .\n</VirtualHost>\n"); f = account(ad, "tsslfall", "fall-ssl.test"); sh("systemctl reload apache2"); time.sleep(1); r = f.job("ssl.issue", id=f.main); x = served("fall-ssl.test"); ok("site secured even if a mail name fails", r["status"] == "done" and "Trying again" in r["log"] and "Pebble" in x and "webmail.fall" not in x, r["log"][-900:] + x); sh("rm -f /etc/apache2/freepanel/zz-atest.conf; systemctl reload apache2")
        # automatic issue: a new account is picked up by the hourly pass, which also runs when the agent starts
        a = account(ad, "tsslauto", "auto-ssl.test"); q = account(ad, "tsslns", "panel.test"); q.do("dns.save", domain_id=q.main, name="server", type="A", value=IP); sh("systemctl restart freepanel-agent"); got = ""
        for _ in range(100):
            time.sleep(1)
            try:
                got = served("auto-ssl.test"); pc = sh("echo | openssl s_client -connect 127.0.0.1:2087 2>/dev/null | openssl x509 -noout -issuer").stdout; im = sh("echo | openssl s_client -connect 127.0.0.1:993 2>/dev/null | openssl x509 -noout -issuer").stdout
                if "Pebble" in got and "Pebble" in pc and "Pebble" in im: break
            except OSError: pass
        for _ in range(40):
            if "DNS:mail.mx-ssl.test" in served("mx-ssl.test"): break
            time.sleep(1)
        ok("mail name added once it points here", "DNS:mail.mx-ssl.test" in served("mx-ssl.test"), served("mx-ssl.test"))
        ok("new account secured automatically", "Pebble" in got, got); ok("panel certificate automatic", "Pebble" in pc, pc); ok("mail certificate automatic", "Pebble" in im, im)
    finally:
        sh("rm -f /etc/apache2/freepanel/zz-atest.conf; systemctl reload apache2"); peb.terminate(); sh("freepanel call admin.settings_save acme_server='' resolver='' le_agree=0"); sh("rm -rf /etc/letsencrypt/live/server.panel.test /etc/letsencrypt/archive/server.panel.test /etc/letsencrypt/renewal/server.panel.test.conf /usr/local/share/ca-certificates/pebble-test.crt; update-ca-certificates")


def t_admin(ad):
    s = ad.do("admin.status"); bad = [x["name"] for x in s["services"] if x["state"] != "active"]; ok("all services running", not bad, bad); ok("status numbers", s["mem_total"] > 0 and s["disk_total"] > 0); ok("processes", len(ad.do("admin.processes")) > 10); ad.do("admin.service", name="cron", action="restart"); ok("restart a service", True); ok("unknown service refused", "error" in ad("admin.service", name="sshd; id", action="restart")); ok("service log", ad.do("admin.service_log", name="freepanel-agent")["log"])
    ok("updates list", isinstance(ad.do("admin.updates")["packages"], list)); ok("database overview", ad.do("admin.mysql")["sizes"]); ok("mail queue", isinstance(ad.do("admin.mailq"), list)); st = ad.do("admin.settings"); ok("settings", st["hostname"] == "server.panel.test" and st["cert"]["expires"]); ad.do("admin.settings_save", brand="My Hosting"); ok("branding", ad.do("me.info")["brand"] == "My Hosting"); ad.do("admin.settings_save", brand="FreePanel"); ok("bad setting refused", "error" in ad("admin.settings_save", hostname="bad host")); ok("fail2ban jails", {"freepanel", "sshd", "dovecot", "postfix-sasl", "pure-ftpd"} <= {j["name"] for j in ad.do("admin.firewall")["jails"]}, ad.do("admin.firewall")["jails"])
    ad("admins.delete", id=next((a["id"] for a in ad.do("admins.list") if a["username"] == "second"), 0)); ad.do("admins.save", username="second", password="Second-Adm1n-pw", email="b@example.com"); x = Panel(2087); ok("second administrator", "result" in x("login", username="second", password="Second-Adm1n-pw")); ad.do("admins.delete", id=[a["id"] for a in ad.do("admins.list") if a["username"] == "second"][0]); ok("deleted administrator locked out", x("me.info").get("code") == 401)
    pk = ad.do("packages.list"); L = pk["packages"][0]["limits"]; ad("packages.delete", id=next((p["id"] for p in pk["packages"] if p["name"] == "Tiny"), 0)); ad.do("packages.save", name="Tiny", limits=L); ok("package saved", any(p["name"] == "Tiny" for p in ad.do("packages.list")["packages"])); ad.do("admin.rebuild"); ok("rebuild everything", True); r = sh("freepanel status"); ok("command line", r.returncode == 0, r.stdout + r.stderr)


ALL = {k[2:]: v for k, v in globals().items() if k.startswith("t_")}
if __name__ == "__main__":
    for n in sys.argv[1:] or ALL:
        print("[%s]" % n, flush=True); t = time.time()
        try: ALL[n](admin())
        except Exception: RES.append(False); print("  FAIL  section stopped early"); traceback.print_exc(file=sys.stdout)
        print("  (%.0fs)" % (time.time() - t))
    print("%d passed, %d failed" % (sum(RES), len(RES) - sum(RES))); sys.exit(not all(RES))
