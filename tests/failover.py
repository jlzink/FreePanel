"""Failover tests: drives the two servers that tests/failover.sh runs side by side (10.99.0.1 and .2). Usage: failover.py [pair copy switch auto crash unpair]"""
import http.client, json, os, re, smtplib, socket, sqlite3, ssl, subprocess, sys, threading, time, traceback, urllib.parse
CTX = ssl._create_unverified_context(); PW = "Test-Passw0rd-1"; UPW = "Tenant-Passw0rd-2"; RES = []; IPS = {"a": "10.99.0.1", "b": "10.99.0.2"}; HOSTS = {"a": "s1.panel.test", "b": "s2.panel.test"}; WAIT = 24; T0 = time.time()


def ok(name, cond, info=""): RES.append(bool(cond)); print("%4d  %s  %s%s" % (time.time() - T0, "ok  " if cond else "FAIL", name, "" if cond else "   -> " + str(info)[:700]), flush=True)
def sh(c): return subprocess.run(c, shell=True, capture_output=True, text=True)
def on(n, cmd):
    r = subprocess.run(["bash", "/root/rig.sh", n, cmd], capture_output=True, text=True); assert r.returncode != 97, r.stderr; return (r.stdout + r.stderr).strip()
def call(n, api, **a): return json.loads(on(n, "freepanel call %s %s" % (api, " ".join("'%s=%s'" % (k, json.dumps(v)) for k, v in a.items()))) or '{"error":"no answer"}')
def do(n, api, **a):
    r = call(n, api, **a); assert "error" not in r, (n, api, r); return r["result"]
def st(n): return do(n, "failover.status")
def db(n, sql, name="fotest_shop"): return on(n, "mariadb -N -B %s -e \"%s\"" % (name, sql))
def panel(n, sql): return on(n, "python3 -c \"import sqlite3;c=sqlite3.connect('/var/lib/freepanel/panel.db',timeout=20);print(c.execute(\\\"%s\\\").fetchall());c.commit()\"" % sql)
def set_(n, k, v): panel(n, "insert or replace into settings values('%s','%s')" % (k, v))
def web(n, host="fo.test", path="/"):
    try: c = http.client.HTTPConnection(IPS[n], 80, timeout=4); c.request("GET", path, headers={"Host": host}); r = c.getresponse(); return r.status, r.read().decode()
    except OSError as e: return 0, str(e)
def until(f, t=60, every=1):
    end = time.time() + t
    while time.time() < end:
        try:
            r = f()
            if r: return r
        except Exception: pass
        time.sleep(every)
    return False
def job(n, api, t=180, **a):
    j = do(n, api, **a)["job"]; r = {}
    def done():
        nonlocal r
        x = panel(n, "select status,log from jobs where id=%d" % j); r = x; return x and "'running'" not in x
    until(done, t); return "'done'" in str(r), r
def state(n): return re.sub(r"[^a-z]", "", panel(n, "select value from settings where key='fo_state'"))
def login(n, user, pw, port=2083):
    c = http.client.HTTPSConnection(IPS[n], port, context=CTX, timeout=20); c.request("POST", "/api/login", json.dumps({"username": user, "password": pw}), {"X-FreePanel": "1"}); r = c.getresponse(); b = json.loads(r.read()); ck = (r.getheader("Set-Cookie") or "").split(";")[0]
    def go(api, **a):
        c = http.client.HTTPSConnection(IPS[n], port, context=CTX, timeout=60); c.request("POST", "/api/" + api, json.dumps(a), {"X-FreePanel": "1", "Cookie": ck}); return json.loads(c.getresponse().read())
    return b, go
def page(n, path, form=None, jar={}):
    """One request to webmail, keeping cookies in `jar`, which can then be used with the other server."""
    c = http.client.HTTPSConnection(IPS[n], 443, timeout=30); c.sock = CTX.wrap_socket(socket.create_connection((IPS[n], 443), 30), server_hostname=HOSTS[n]); h = {"Host": HOSTS[n], "Cookie": "; ".join("%s=%s" % x for x in jar.items())}
    if form: h["Content-Type"] = "application/x-www-form-urlencoded"
    c.request("POST" if form else "GET", "/webmail/" + path, urllib.parse.urlencode(form) if form else None, h); r = c.getresponse()
    for k, v in r.getheaders():
        if k.lower() == "set-cookie":
            a, b = v.split(";")[0].split("=", 1); jar.pop(a, None)
            if b != "-del-": jar[a] = b
    return r.status, r.getheader("Location") or "", r.read().decode("utf-8", "replace")
def token(s): return (re.search(r'"request_token":"([^"]+)"', s) or [0, ""])[1]
def webmail_in(n):
    jar = {}; t = token(page(n, "", None, jar)[2]); r = page(n, "?_task=login", {"_task": "login", "_action": "login", "_token": t, "_user": "me@fo.test", "_pass": UPW, "_timezone": "UTC"}, jar); return jar if r[0] == 302 and "_task=mail" in r[1] else {"failed": str((r[0], r[1], r[2][:300]))}
def webmail_send(n, jar, subj):
    r = page(n, "?_task=mail&_action=compose", None, jar); r = page(n, r[1].split("/webmail/")[-1].lstrip("./"), None, jar) if r[0] == 302 else r; id = (re.search(r'"compose_id":"(\w+)"', r[2]) or [0, ""])[1]; f = (re.search(r'name="_from"[^>]*>\s*<option value="(\d+)"', r[2]) or re.search(r'name="_from"[^>]*value="([^"]+)"', r[2]) or [0, ""])[1]
    if not id: return "no compose page: %s %s" % (r[0], r[2][:300])
    return page(n, "?_task=mail&_framed=1&_action=send", {"_token": token(r[2]), "_task": "mail", "_action": "send", "_id": id, "_from": f or "me@fo.test", "_to": "me@fo.test", "_subject": subj, "_message": "hello", "_is_html": "0", "_draft": "", "_framed": "1"}, jar)[2][-700:]
def mail(n, subj): return on(n, "printf 'From: t@fo.test\\nTo: me@fo.test\\nSubject: %s\\n\\nhello\\n' | sendmail -f t@fo.test me@fo.test" % subj)
def has_mail(n, subj): return int(on(n, "grep -rlsx --include='*.panel.test,*' 'Subject: %s' /home/fotest/mail/fo.test/me/Maildir | wc -l" % subj) or 0)


def p_pair():
    assert [on(n, "hostname") for n in "ab"] == ["s1.panel.test", "s2.panel.test"], "the two containers are not up"
    for x in do("b", "accounts.list"): do("b", "accounts.delete", id=x["id"], confirm=x["username"])
    on("b", "for d in $(mariadb -N -e \"select schema_name from information_schema.schemata where schema_name not in ('mysql','sys','information_schema','performance_schema')\"); do mariadb -e \"drop database \\`$d\\`\"; done")
    pk = {p["name"]: p["id"] for p in do("a", "packages.list")["packages"]}; do("a", "accounts.create", username="fotest", domain="fo.test", password=UPW, email="o@example.com", package_id=pk["Unlimited"])
    _, u = login("a", "fotest", UPW); d = u("domains.list")["result"]["domains"][0]["id"]
    u("files.op", op="write", path="public_html/index.html", content="site v1"); r = u("mail.create", domain_id=d, local="me", password=UPW, quota_mb=0); ok("mailbox made", "error" not in r, r)
    r1 = u("db.create", name="shop"); r2 = u("db.user_create", name="shop", password="Db-Passw0rd-9"); L = u("db.list")["result"]; print("     ", r1, r2, list(L) if isinstance(L, dict) else L)
    dbs, us = L["databases"], L["users"]; u("db.grant", db_id=dbs[0]["id"], dbuser_id=us[0]["id"], privs="ALL")
    db("a", "create table items(id int auto_increment primary key, name varchar(200), price double, at timestamp default current_timestamp, kind enum('x','y') default 'x', n int unsigned, b blob, d date); create table small(id tinyint auto_increment primary key, v int); create table nopk(v int); insert into items(name,price,kind,n,b,d) values('first',0.1,'y',4000000000,x'00ff27','2026-01-02'),('second',2.5,'x',1,null,null),('third',3.3,'x',2,null,null),('fourth',4,'x',3,null,null); insert into small(v) values(1); insert into nopk values(1)")
    on("a", "echo '* * * * * date >> /home/fotest/cron.log' | crontab -u fotest -"); mail("a", "before pairing")
    ok("mail arrives on main", until(lambda: has_mail("a", "before pairing"), 20), on("a", "journalctl -t postfix/lmtp -n 3 --no-pager; ls -R /home/fotest/mail | head"))
    d2 = do("a", "accounts.create", username="foded", domain="ded.test", password=UPW, email="o@example.com", package_id=pk["Unlimited"]); r = call("a", "admin.ip_add", addresses="10.99.0.11"); ok("main has an extra address", "error" not in r, r); do("a", "admin.ip_assign", id=d2["id"], ip="10.99.0.11")
    code = do("a", "failover.code"); bad = call("b", "failover.join", code=code[:-9] + "AAAA"); ok("a damaged code is refused", "error" in bad, bad)
    good, log = job("b", "failover.join", code=code, t=240); ok("pairing and first copy", good, log[-1500:])
    ok("the code works only once", "error" in call("b", "failover.join", code=code)); ok("main still serves", until(lambda: web("a")[1] == "site v1", 20), web("a")); s = st("b"); ok("standby waits", s["state"] == "waiting" and s["role"] == "standby", s)


def p_copy():
    ok("files copied", on("b", "cat /home/fotest/public_html/index.html") == "site v1"); ok("mail copied", has_mail("b", "before pairing") == 1); ok("rows copied", db("b", "select count(*) from items") == "4", db("b", "select count(*) from items"))
    k = [on(n, "grep des_key /etc/roundcube/config.inc.php; stat -c %U:%G:%a /etc/roundcube/config.inc.php") for n in "ab"]; ok("webmail uses the same key on both", k[0] == k[1] and "root:www-data:640" in k[0], [x[-20:] for x in k])
    act = on("b", "systemctl is-active apache2 postfix dovecot pure-ftpd cron").split(); ok("standby's services are stopped", "active" not in act, act); ok("standby serves nothing", web("b")[0] == 0); ok("scheduled job copied but idle", "cron.log" in on("b", "crontab -u fotest -l"), on("b", "crontab -u fotest -l"))
    ok("account's SSH is closed on the standby", "fotest" in on("b", "getent group freepanel-nossh")); on("b", "systemctl restart apache2 postfix"); ok("services can't be started by accident", web("b")[0] == 0)
    ok("database user works on the standby", on("b", "mariadb --no-defaults -ufotest_shop -pDb-Passw0rd-9 -N -e 'select count(*) from fotest_shop.nopk'") == "1", on("b", "mariadb -e 'show grants for fotest_shop@localhost'"))
    b, u = login("b", "admin", PW, 2087); ok("main's administrator can sign in to the standby", "error" not in b, b); r = u("packages.save", name="Nope", limits={}); ok("changes are refused on the standby", "standby" in r.get("error", ""), r)
    db("a", "insert into items(name) values('live row')"); ok("a row arrives within a second", until(lambda: db("b", "select count(*) from items where name='live row'") == "1", 3, .2), do("b", "failover.status")["sync"])
    pk = do("a", "packages.list")["packages"][0]["id"]; do("a", "accounts.create", username="folate", domain="late.test", password=UPW, email="o@example.com", package_id=pk); t = time.time(); ok("a new account is copied by itself", until(lambda: "folate" in on("b", "getent passwd folate"), 60), st("b")); print("      took %d s" % (time.time() - t))
    a = do("a", "accounts.list"); do("a", "accounts.delete", id=[x["id"] for x in a if x["username"] == "folate"][0], confirm="folate"); ok("and removed again", until(lambda: "folate" not in on("b", "getent passwd folate; ls /home"), 60), st("b"))
    on("b", "systemctl restart freepanel-agent"); ok("after a restart the standby soon knows that it is following", until(lambda: (st("b")["sync"].get("db") or {}).get("ok") and st("b")["peer"]["state"] == "live", 30), st("b"))
    z = on("b", "dig +short @127.0.0.1 fo.test A; dig +short @127.0.0.1 fo.test TXT"); ok("standby's DNS names the main server, and both may send mail", z.startswith("10.99.0.1") and "ip4:10.99.0.1" in z and "ip4:10.99.0.2" in z, z)
    z = on("b", "dig +short @127.0.0.1 ded.test A"); ok("dedicated address is published while its server is live, and not claimed by the standby", z == "10.99.0.11" and "10.99.0.11" not in on("b", "ip -4 addr"), z); ok("addresses can't be changed on the standby", "standby" in call("b", "admin.ip_add", addresses="10.99.0.12").get("error", ""))
    x = on("b", "ssh -F /dev/null -i /etc/freepanel/failover/id -o UserKnownHostsFile=/etc/freepanel/failover/known_hosts -o HostKeyAlias=freepanel-peer root@10.99.0.1 'cat /etc/shadow'"); ok("the key runs no commands", "root:" not in x and "Unknown request" in x, x)
    for bad in ("rsync --server --sender -logDtpre.iLsfxCIvu . /etc/", "rsync --server --sender -logDtpre.iLsfxCIvu . /home/fotest/../../root/", "rsync --server -logDtpre.iLsfxCIvu . /home/fotest/", "rsync --server --sender --log-file=/tmp/x . /home/fotest/"):
        x = on("b", "ssh -F /dev/null -i /etc/freepanel/failover/id -o UserKnownHostsFile=/etc/freepanel/failover/known_hosts -o HostKeyAlias=freepanel-peer root@10.99.0.1 '%s' </dev/null" % bad); ok("refused: " + bad[:60], "Refused" in x or "Error" in x, x)
    c = http.client.HTTPSConnection("10.99.0.1", 2087, context=CTX, timeout=9); c.request("POST", "/api/failover.msg", json.dumps({"b": json.dumps({"who": "peer", "op": "handover", "ts": time.time(), "nonce": "x"}), "m": "0" * 64}), {"X-FreePanel": "1"}); r = json.loads(c.getresponse().read()); ok("unsigned messages are refused", "error" in r, r)
    c.request("POST", "/api/failover.msg", json.dumps({"b": json.dumps({"who": "witness", "ts": time.time(), "nonce": "x"}), "m": "0" * 64}), {"X-FreePanel": "1"}); r = json.loads(c.getresponse().read()); ok("and from an unknown witness", "error" in r, r)


def p_switch():
    stop, wrote = [], []
    def writer():
        while not stop:
            for n in "ab":
                r = on(n, "[ -e /run/freepanel-live ] && mariadb --no-defaults -ufotest_shop -pDb-Passw0rd-9 fotest_shop -N -e \"insert into items(name) values('w%d'); select 'yes'\"" % len(wrote))
                if r == "yes": wrote.append("w%d" % len(wrote)); break
            time.sleep(.1)
    jar = webmail_in("a"); r = webmail_send("a", jar, "webmail on a"); ok("webmail sends from main", until(lambda: has_mail("a", "webmail on a"), 15), (jar if "failed" in jar else "", r))
    th = threading.Thread(target=writer); th.start(); time.sleep(2); t = time.time(); down = []
    def watch():
        while not stop:
            if not any(web(n)[0] == 200 for n in "ab"): down.append(time.time())
            time.sleep(.5)
    tw = threading.Thread(target=watch); tw.start()
    on("a", "echo 'site v2' > /home/fotest/public_html/index.html"); good, log = job("b", "failover.switch"); ok("planned switch", good, log[-1500:]); time.sleep(3); stop.append(1); th.join(); tw.join()
    print("      %d rows written during the switch, sites away for about %.0f s" % (len(wrote), max(down) - min(down) if down else 0))
    ok("the new server serves the latest version", web("b")[1].strip() == "site v2", web("b")); ok("the old one stopped", web("a")[0] == 0 and state("a") == "waiting", (web("a"), state("a")))
    n = int(db("b", "select count(*) from items where name like 'w%'")); ok("no row was lost", n == len(wrote), (n, len(wrote))); ok("DNS moved", on("b", "dig +short @127.0.0.1 fo.test A") == "10.99.0.2", on("b", "dig +short @127.0.0.1 fo.test A"))
    z = on("b", "dig +short @127.0.0.1 ded.test A"); ok("a dedicated address gives way to the new server's own", z == "10.99.0.2" and web("b", "ded.test")[0] == 200, (z, web("b", "ded.test")))
    r = webmail_send("b", jar, "webmail on b"); ok("someone signed in to webmail can still send after the switch", until(lambda: has_mail("b", "webmail on b"), 15), r); ok("numbers did not jump", int(db("b", "select max(id) from items")) < 5000); ok("mail works on the new server", not mail("b", "on b") and until(lambda: has_mail("b", "on b"), 20), on("b", "journalctl -t postfix/lmtp -n 3 --no-pager"))
    ok("the old server now follows the new one", until(lambda: st("a")["sync"].get("db", {}).get("ok") and not st("a")["seeding"], 90), st("a")["sync"]); db("b", "insert into items(name) values('back')"); ok("rows flow the other way", until(lambda: db("a", "select count(*) from items where name='back'") == "1", 60), st("a"))
    ok("the old server has the new mail", until(lambda: has_mail("a", "on b"), 150)); good, log = job("a", "failover.switch"); ok("switch back", good, log[-1500:]); ok("main serves again", until(lambda: web("a")[1].strip() == "site v2" and web("b")[0] == 0, 20), (web("a"), web("b")))
    z = on("a", "dig +short @127.0.0.1 ded.test A"); ok("and returns with the main server", z == "10.99.0.11", z)
    ok("standby follows again", until(lambda: st("b")["sync"].get("db", {}).get("ok") and not st("b")["seeding"], 90), st("b")["sync"])


def same_tables():
    q_ = "select id,name,price,kind,n,hex(b),d from items order by id"; return db("a", q_) == db("b", q_)


def p_auto():
    s = call("a", "failover.save", fo_auto=1); ok("automatic takeover needs the witness", "witness" in s.get("error", ""), s)
    open("/root/witness.sh", "w").write(do("a", "failover.witness")); r = sh("bash /root/witness.sh"); ok("witness installed", "answers" in r.stdout and "running" in r.stdout, r.stdout + r.stderr); time.sleep(12)
    do("a", "failover.save", fo_auto=1)
    for n in "ab": set_(n, "fo_wait", WAIT); set_(n, "fo_stable", 0)
    ok("standby is armed", until(lambda: st("b")["armed"] and st("a")["armed"], 90), (st("a"), st("b")["armed"])); time.sleep(20)
    # only the line between the two is cut: both still talk to the witness
    sh("ip netns exec a ip route add blackhole 10.99.0.2; ip netns exec b ip route add blackhole 10.99.0.1"); time.sleep(WAIT * 2.2); ok("a cut between the servers alone changes nothing", web("a")[0] == 200 and state("a") == "live" and state("b") == "waiting", (state("a"), state("b"))); sh("ip netns exec a ip route del blackhole 10.99.0.2; ip netns exec b ip route del blackhole 10.99.0.1")
    ok("and it recovers", until(lambda: (st("b")["sync"].get("db") or {}).get("ok") and st("b")["armed"] and time.time() - st("b")["peer"]["seen"] < 9, 90), st("b")); job("b", "failover.sync"); time.sleep(3)
    db("a", "create database other_shop; create table other_shop.t(id int primary key, v varchar(50)); insert into other_shop.t values(1,'kept')"); time.sleep(2)
    # main loses its network, but keeps running and takes in more
    base = int(db("a", "select max(id) from items")); sh("ip link set va down"); t = time.time()
    db("a", "insert into items(name,price,kind,n,b,d) values('un\\'sent \\\\\\\\ é\\nx',0.1234567890123,'y',4294967295,x'00275c0a','2026-12-27'); update items set price=9.75 where name='second'; update items set name='third on a' where name='third'; delete from items where name='fourth'; insert into nopk values(2); insert into small(v) values(7)")
    fake = "create table evil(id int primary key) comment '\n" + "".join("### DELETE FROM \\`other_shop\\`.\\`t\\`\n### WHERE\n###   @1=%d\n###   @2=junk\n" % i for i in (1, 77)) + "'; insert into evil values(1)"; ok("a table with fake log lines is made", "ERROR" not in db("a", fake), db("a", "show tables"))
    mail("a", "unsent mail"); on("a", "su -s /bin/bash fotest -c \"cd; echo upload > public_html/upload.txt; mkdir public_html/clash; echo x > public_html/clash/in.txt; echo 'a version' > public_html/both.txt\"")
    fenced = until(lambda: "active" not in on("a", "systemctl is-active apache2 postfix dovecot cron").split(), WAIT * 2, .5); ta = time.time() - t; live = until(lambda: state("b") == "live", WAIT * 3, .5); tb = time.time() - t
    ok("a cut-off main server stops itself (%.0f s)" % ta, fenced); ok("the standby takes over (%.0f s), after that" % tb, live and tb > ta, (ta, tb)); ok("the standby serves the site", until(lambda: web("b")[0] == 200, 30), web("b")); ok("no database changes on the stopped server", "read-only" in on("a", "mariadb --no-defaults -ufotest_shop -pDb-Passw0rd-9 fotest_shop -e 'insert into nopk values(9)'"), "")
    db("b", "insert into other_shop.t values(77,'new here')"); db("b", "insert into items(name) values('during outage'); update items set name='third on b' where name='third'"); i = int(db("b", "select id from items where name='during outage'")); ok("new numbers jumped ahead", i > base + 9999, (base, i)); j = int(db("b", "insert into small(v) values(8); select max(id) from small")); ok("small tables jump less", 3 < j <= 127, j)
    on("b", "su -s /bin/bash fotest -c \"cd; echo 'b version' > public_html/both.txt; echo file > public_html/clash\""); mail("b", "outage mail"); time.sleep(3)
    sh("ip link set va up"); ok("main comes back without serving old data", until(lambda: state("a") in ("returning", "waiting"), 40) and web("a")[0] == 0, state("a"))
    ok("what it had not sent is brought in", until(lambda: has_mail("b", "unsent mail"), 90), panel("b", "select title,status,log from jobs order by id desc limit 2")); time.sleep(4)
    ok("new row, exactly", db("b", "select id,hex(name),price,kind,n,hex(b),d from items where name like 'un_sent%%'").split("\t")[1:] == ["un'sent \\ é\nx".encode().hex().upper(), "0.1234567890123", "y", "4294967295", "00275C0A", "2026-12-27"], db("b", "select id,hex(name),price,kind,n,hex(b),d from items where name like 'un%'")); ok("in the gap", int(db("b", "select id from items where name like 'un_sent%'") or 0) == base + 1)
    ok("one customer can't fake changes to another's database", db("b", "select count(*) from other_shop.t") == "2", db("b", "select * from other_shop.t"))
    ok("edited row", db("b", "select price from items where name='second'") == "9.75"); ok("deleted row", db("b", "select count(*) from items where name='fourth'") == "0"); c = st("b")["conflicts"]; ok("the row edited on both sides is kept and listed", db("b", "select count(*) from items where name='third on b'") == "1" and any((x["after"] or {}).get("name") == "third on a" for x in c), c); ok("a table without a key is listed", any("nopk" in x["place"] for x in c), c)
    ok("uploaded file", on("b", "cat /home/fotest/public_html/upload.txt") == "upload"); ok("both versions of a file", on("b", "cat /home/fotest/public_html/both.txt /home/fotest/failover-kept/public_html/both.txt") == "b version\na version", on("b", "cat /home/fotest/public_html/both.txt; find /home/fotest/failover-kept"))
    ok("a file whose folder is a file here is set aside", on("b", "cat /home/fotest/failover-kept/public_html__clash__in.txt; cat /home/fotest/public_html/clash") == "x\nfile", on("b", "ls -R /home/fotest/failover-kept"))
    ok("main takes over again by itself", until(lambda: state("a") == "live" and state("b") == "waiting", 180), (st("a"), panel("a", "select title,status,log from jobs order by id desc limit 2"))); ok("and serves", until(lambda: web("a")[0] == 200, 20)); ok("with everything", db("a", "select count(*) from items where name in('during outage','third on b')") == "2" and has_mail("a", "outage mail") and has_mail("a", "unsent mail"))
    ok("a copy of the old data was put aside", "databases.sql.gz" in on("a", "ls /var/backups/freepanel-failover/*/")); ok("both databases are equal", until(same_tables, 60)); c = [x for x in st("a")["conflicts"] if (x["after"] or {}).get("name") == "third on a"]; ok("the list moved along", c); r = call("a", "failover.conflict", id=c[0]["id"], use=True); ok("the other version can be chosen", "error" not in r and db("a", "select count(*) from items where name='third on a'") == "1", r)


def p_crash():
    ok("ready", until(lambda: st("b")["armed"] and (st("b")["sync"].get("db") or {}).get("ok"), 120), st("b")); time.sleep(WAIT * .8); db("a", "insert into items(name) values('last words')")
    sh("bash /root/rig.sh kill a"); t = time.time(); ok("the standby takes over after a crash", until(lambda: web("b")[0] == 200, WAIT * 4, .5), state("b")); print("      %d s without sites" % (time.time() - t)); ok("the last saved row survived", db("b", "select count(*) from items where name='last words'") == "1")
    set_("b", "fo_back", 0); seen = []; sh("bash /root/rig.sh boot a"); end = time.time() + 60
    while time.time() < end: seen.append(web("a")[0]); time.sleep(.5)
    ok("main starts on hold and serves nothing old", not any(seen), seen); ok("and becomes the waiting one", until(lambda: state("a") == "waiting" and (st("a")["sync"].get("db") or {}).get("ok"), 120), st("a")); sh("bash /root/rig.sh kill b"); ok("the main server can take over the same way", until(lambda: web("a")[0] == 200, WAIT * 5, .5), (state("a"), st("a")))
    sh("bash /root/rig.sh boot b"); ok("the standby returns too", until(lambda: state("b") == "waiting" and (st("b")["sync"].get("db") or {}).get("ok"), 150), st("b"))
    # both servers restart at once
    ok("armed again", until(lambda: st("b")["armed"], 90), st("b")); sh("bash /root/rig.sh kill a; bash /root/rig.sh kill b; bash /root/rig.sh boot b; sleep 4; bash /root/rig.sh boot a"); ok("after both restart, exactly one is live", until(lambda: sorted(web(n)[0] for n in "ab") == [0, 200], 120), (state("a"), state("b"))); time.sleep(15); ok("still", sorted(web(n)[0] for n in "ab") == [0, 200])


def p_unpair():
    live = "a" if web("a")[0] == 200 else "b"; other = "ab".replace(live, ""); good, log = job(other, "failover.unpair", confirm="unpair"); ok("the waiting server ends the pairing", good, log[-900:]); ok("its copies are gone", "fotest" not in on(other, "ls /home; getent passwd; mariadb -N -e 'show databases'"), on(other, "ls /home"))
    ok("the live server notices", until(lambda: st(live)["gone"], 20)); good, log = job(live, "failover.unpair", confirm="unpair"); ok("and carries on alone", good and until(lambda: web(live)[0] == 200, 20), log[-900:]); ok("dedicated address fits the server left", on(live, "dig +short @127.0.0.1 ded.test A") == ("10.99.0.11" if live == "a" else "10.99.0.2"), on(live, "dig +short @127.0.0.1 ded.test A")); ok("with its data", db(live, "select count(*)>4 from items") == "1"); ok("no key is left behind", "freepanel-standby" not in on(live, "cat /root/.ssh/authorized_keys") + on(other, "cat /root/.ssh/authorized_keys")); on(live, "systemctl restart apache2 mariadb"); ok("services restart normally", until(lambda: web(live)[0] == 200, 20))
    ok("the other one is an ordinary empty server", on(other, "systemctl is-active apache2 postfix dovecot cron").split() == ["active"] * 4 and do(other, "accounts.list") == [])


if __name__ == "__main__":
    for n in sys.argv[1:] or ["pair", "copy", "switch", "auto", "crash", "unpair"]:
        print("[%s]" % n, flush=True)
        try: globals()["p_" + n]()
        except Exception: RES.append(False); print("  FAIL  part stopped early"); traceback.print_exc(limit=-2, file=sys.stdout)
        if not all(RES): print("stopped after this part, because the next ones build on it"); break
    print("%d passed, %d failed" % (sum(RES), len(RES) - sum(RES))); sys.exit(not all(RES))
