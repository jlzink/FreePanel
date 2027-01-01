"""Additional IPv4 addresses: shared by several accounts, or dedicated to one."""
import ipaddress, json, re, socket, threading
from concurrent.futures import ThreadPoolExecutor
from .core import *

_adding = threading.Lock()


def on_server():
    """Every IPv4 address on this machine's network cards, and which card it is on."""
    return {a["local"]: i["ifname"] for i in json.loads(run(["ip", "-j", "-4", "addr", "show"]).stdout or "[]") for a in i.get("addr_info", []) if a.get("local") and not a["local"].startswith("127.")}


def gateway():
    r = [x for x in json.loads(run(["ip", "-j", "-4", "route", "show", "default"]).stdout or "[]") if x.get("dev")]
    return (r[0]["dev"], r[0].get("gateway", "")) if r else ("", "")


def block():
    """The server's own network when it is small enough to be one customer's. Larger ones are shared with the provider's other customers, so their size says nothing about which addresses are ours."""
    for i in json.loads(run(["ip", "-j", "-4", "addr", "show"]).stdout or "[]"):
        for a in i.get("addr_info", []):
            if a.get("local") == setting("ip") and 28 <= a["prefixlen"] <= 30: return str(ipaddress.IPv4Network("%s/%d" % (a["local"], a["prefixlen"]), strict=False))
    return ""


def mine(): return q("SELECT * FROM ips WHERE node=? ORDER BY id", setting("ip"))


def holders(ip): return q("SELECT u.id,u.username,d.name domain FROM users u LEFT JOIN domains d ON d.user_id=u.id AND d.type='main' WHERE u.ip=? ORDER BY u.username", ip)


def expand(text):
    """Single addresses, 203.0.113.5-9 and 203.0.113.8/29, separated by spaces or commas."""
    out = []
    for w in re.split(r"[\s,;]+", re.sub(r"\s*-\s*", "-", v_str(text, "Addresses", 4000))):
        if not w: continue
        try:
            if "/" in w:
                n = ipaddress.IPv4Network(w, strict=False); need(n.prefixlen >= 24, "%s is too large. Add at most a /24 at a time" % w); out += list(n.hosts())
            elif "-" in w:
                a, b = w.split("-", 1); a = ipaddress.IPv4Address(a); b = ipaddress.IPv4Address(b if "." in b else str(a).rsplit(".", 1)[0] + "." + b)
                need(0 <= int(b) - int(a) < 256, "%s is not a range of up to 256 addresses" % w); out += [ipaddress.IPv4Address(i) for i in range(int(a), int(b) + 1)]
            else: out.append(ipaddress.IPv4Address(w))
        except ValueError: raise PanelError("“%s” is not an IPv4 address, range or block" % w[:60])
    out = list(dict.fromkeys(out)); need(out, "Enter at least one address"); need(len(out) <= 256, "Add at most 256 addresses at a time")
    for a in out: need(not (a.is_multicast or a.is_loopback or a.is_unspecified or a.is_link_local or a.is_reserved), "%s can't be used by a server" % a)
    return [str(a) for a in out]


def taken(ips):
    """The addresses among these that another machine already answers at. Using one of them would knock that machine off the network."""
    dev, gw = gateway(); s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    for i in ips:       # any packet makes the system ask the local network who has this address
        try: s.sendto(b"", (i, 9))
        except OSError: pass
    s.close()
    def ping(i):
        try: return run(["ping", "-n", "-c", "2", "-i", "0.3", "-W", "1", i], check=False, timeout=6).returncode == 0
        except PanelError: return False
    with ThreadPoolExecutor(32) as p: out = {i for i, r in zip(ips, p.map(ping, ips)) if r}
    near = {n["dst"]: n for n in json.loads(run(["ip", "-j", "-4", "neigh", "show"]).stdout or "[]")}
    router = near.get(gw, {}).get("lladdr")       # some providers' routers answer for every address
    return out | {i for i in ips if i == gw or (near.get(i, {}).get("lladdr") not in (None, router) and not {"FAILED", "INCOMPLETE"} & set(near[i].get("state", [])))}


def reaches(ip):
    """Whether traffic from this address gets to the internet and back."""
    for host in (setting("resolver"), "1.1.1.1", "8.8.8.8"):
        if not host: continue
        try: socket.create_connection((host, 53), 4, (ip, 0)).close(); return True
        except OSError: pass
    return False


def attach(ip): run(["ip", "addr", "add", ip + "/32", "dev", gateway()[0]])
def detach(ip):
    d = on_server().get(ip)
    if d: run(["ip", "addr", "del", ip + "/32", "dev", d], check=False)


def ensure():
    """Put back addresses that a restart, or the system's own network service, took away."""
    rows = [r for r in mine() if r["managed"]]
    if not rows: return
    have = on_server()
    for r in rows:
        if r["ip"] not in have:
            try: attach(r["ip"]); print("put %s back on the network card" % r["ip"], flush=True)
            except PanelError as e: print("could not add %s: %s" % (r["ip"], e), flush=True)


def check():
    """For the alerts page."""
    rows = mine()
    if not rows: return {}
    ensure(); have = on_server()
    if setting("ip") not in have: return {}        # behind address translation the public addresses are never on the card
    return {"ip:" + r["ip"]: (2, "The address %s is missing from this server" % r["ip"], "Sites that use it can't be reached. Check with your provider that it still belongs to this server, and how it should be set up.") for r in rows if r["ip"] not in have}


def names_server(name, domain):
    from . import failover
    p = failover.peer(); return (domain if name == "@" else name + "." + domain) in {setting("hostname"), setting("ns1"), setting("ns2"), (p or {}).get("hostname")}


def give(ctx, u, ip):
    """Move an account to an address ("" is the server's main one) together with its DNS records."""
    ip = "" if ip in ("", None, setting("ip")) else v_ip(ip, False)
    if ip == (u["ip"] or ""): return
    if ip:
        r = q1("SELECT * FROM ips WHERE ip=? AND node=?", ip, setting("ip")); need(r, "%s is not one of this server's addresses" % ip)
        need(r["shared"] or not [h for h in holders(ip) if h["id"] != u["id"]], "%s is dedicated to another account" % ip)
    old = user_ip(u); ex("UPDATE users SET ip=? WHERE id=?", ip, u["id"])
    for r in q("SELECT r.id,r.name,d.name domain FROM dns r JOIN domains d ON d.id=r.domain_id WHERE d.user_id=? AND r.type='A' AND r.value=?", u["id"], old):
        if not names_server(r["name"], r["domain"]): ex("UPDATE dns SET value=? WHERE id=?", ip or setting("ip"), r["id"])
    ctx.touch("web", "dns")


@api("admin.ips", role="admin")
def ip_list(ctx):
    have, dev, known = on_server(), gateway()[0], {r["ip"] for r in q("SELECT ip FROM ips")} | {setting("ip")}; out = []
    for r in q("SELECT * FROM ips ORDER BY node!=?, id", setting("ip")): out.append(dict(r, here=r["node"] == setting("ip"), present=r["ip"] in have, accounts=holders(r["ip"])))
    return {"main": setting("ip"), "nat": setting("ip") not in have, "ips": out, "block": block(), "on_main": q1("SELECT count(*) n FROM users WHERE uid IS NOT NULL AND ip=''")["n"],
            "found": [i for i, d in have.items() if i not in known and (d == dev or ipaddress.ip_address(i).is_global) and setting("ip") in have]}


@api("admin.ip_add", role="admin", audit=True)
def ip_add(ctx, addresses, shared=False, label=""):
    want, label = expand(addresses), v_str(label, "Note", 80, 0); need(_adding.acquire(blocking=False), "Another address is being added. Try again in a moment", 409)
    put = []
    try:
        from . import failover
        have, known, skipped = on_server(), {r["ip"] for r in q("SELECT ip FROM ips")} | {setting("ip"), (failover.peer() or {}).get("ip")}, []
        nat = setting("ip") not in have; fresh_ = [i for i in want if i not in known]; busy = set() if nat else taken([i for i in fresh_ if i not in have])
        for i in want:
            if i in known: skipped.append([i, "already listed"])
            elif i in busy: skipped.append([i, "another machine uses it"])
        add = [i for i in fresh_ if i not in busy]; need(add, "Nothing was added: " + ", ".join("%s (%s)" % tuple(x) for x in skipped[:8]))
        for i in add:
            if i not in have and not nat: attach(i); put.append(i)
        def save(c):
            for i in add: ex("INSERT INTO ips(ip,node,shared,managed,label) VALUES(?,?,?,?,?)", i, setting("ip"), int(bool(shared)), int(i in put), label)
        transact(Ctx(), save); put = []
    except BaseException:
        for i in put: detach(i)
        raise
    finally: _adding.release()
    with ThreadPoolExecutor(32) as p: quiet = [] if nat else [i for i, r in zip(add, p.map(reaches, add)) if not r]
    return {"added": add, "skipped": skipped, "quiet": quiet}


def own(id):
    r = q1("SELECT * FROM ips WHERE id=?", v_int(id, "Address")); need(r, "Address not found", 404); need(r["node"] == setting("ip"), "%s belongs to the other server of the pair. Change it while that one is live" % r["ip"]); return r


@api("admin.ip_check", role="admin")
def ip_check(ctx, id):
    r = own(id); need(r["ip"] in on_server(), "%s is not on this server's network card" % r["ip"]); return {"ip": r["ip"], "ok": reaches(r["ip"])}


@api("admin.ip_save", role="admin", write=True)
def ip_save(ctx, id, shared, label=""):
    r = own(id); need(shared or len(holders(r["ip"])) < 2, "Several accounts use %s, so it can't be dedicated to one. Move the others first" % r["ip"])
    ex("UPDATE ips SET shared=?, label=? WHERE id=?", int(bool(shared)), v_str(label, "Note", 80, 0), r["id"]); ctx.touch("web")


@api("admin.ip_remove", role="admin", write=True)
def ip_remove(ctx, id):
    r = own(id); h = holders(r["ip"]); need(not h, "%s is still used by %s. Give them another address first" % (r["ip"], ", ".join(x["username"] for x in h[:5])))
    d = q("SELECT DISTINCT d.name FROM dns r JOIN domains d ON d.id=r.domain_id WHERE r.type='A' AND r.value=?", r["ip"]); need(not d, "DNS records of %s still name %s. Change those first" % (", ".join(x["name"] for x in d[:5]), r["ip"]))
    ex("DELETE FROM ips WHERE id=?", r["id"])
    if r["managed"]: ctx.after(lambda: detach(r["ip"]))


@api("admin.ip_assign", role="admin", write=True)
def ip_assign(ctx, id, ip=""):
    from .accounts import managed
    give(ctx, managed(ctx, id), ip)
