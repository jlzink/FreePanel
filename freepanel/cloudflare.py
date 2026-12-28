"""Cloudflare: keeps the DNS of hosted domains up to date there, and registers new domains.

Records made here carry a comment naming this server. Anything without it belongs to someone else and is left alone,
unless the administrator hands over a domain."""
import http.client, json, os, re, secrets, socket, threading, time, traceback, urllib.error, urllib.parse, urllib.request
from .core import *
from . import dns

API_URL = "https://api.cloudflare.com/client/v4"
_wake, _busy, _buy = threading.Event(), threading.Lock(), threading.Lock()


class Unsure(PanelError):
    """No clear answer came back, so the request may or may not have been carried out."""


def base():
    p = ETC + "/cloudflare-api"      # lets the tests use a stand-in
    return open(p).read().strip() if os.path.exists(p) else API_URL


def cf(method, path, body=None, token=None, timeout=30):
    r = urllib.request.Request(base() + path, method=method, data=None if body is None else json.dumps(body).encode(), headers={"Authorization": "Bearer " + (token or setting("cf_token")), "Content-Type": "application/json", "User-Agent": "FreePanel"})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as f: return json.loads(f.read() or b"{}")
    except urllib.error.HTTPError as e:
        try: why = "; ".join(str(x.get("message", "")) for x in json.loads(e.read()).get("errors") or [])
        except (ValueError, AttributeError, OSError): why = ""
        if e.code in (401, 403): raise PanelError("Cloudflare refused the token%s. Check its permissions" % (": " + why[:200] if why else ""))
        raise (Unsure if e.code >= 500 else PanelError)("Cloudflare answered: %s" % (why[:300] or "error %d" % e.code))
    except (OSError, ValueError, http.client.HTTPException) as e: raise Unsure("Cloudflare could not be reached: %s" % str(getattr(e, "reason", e))[:200])


def every(path, token=None, size=50):
    out, page = [], 1
    while True:
        r = cf("GET", "%s%spage=%d&per_page=%d" % (path, "&" if "?" in path else "?", page, size), token=token); out += r["result"]
        if page >= (r.get("result_info") or {}).get("total_pages", 1): return out
        page += 1


def on(): return not passive() and bool(setting("cf_token")) and setting("cf_dns", "1") == "1"


def mark():
    if not setting("cf_mark"): set_setting("cf_mark", secrets.token_hex(4))
    return "FreePanel " + setting("cf_mark")


# ---------------------------------------------------------------- what the records should be
def absolute(v, dom): return dom if v == "@" else v.rstrip(".") if v.endswith(".") else v + "." + dom


def wanted(d):
    """The panel's records for one domain, as (name, type, content, priority, ttl)."""
    out = []
    from . import failover
    for r in failover.addresses(q("SELECT * FROM dns WHERE domain_id=?", d["id"])):
        t, v, n = r["type"], r["value"], absolute(r["name"], d["name"])
        if t == "NS" and r["name"] == "@": continue           # Cloudflare's own nameservers serve the zone
        if t in ("CNAME", "MX", "NS"): v = absolute(v, d["name"])
        elif t == "SRV": a = v.split(" "); v = "%s %s %s" % (a[0], a[1], absolute(a[2], d["name"]))
        out.append((n, t, v, r["prio"] if t in ("MX", "SRV") else None, min(86400, max(60, r["ttl"] or 3600))))
    return out


def plain(t, v):
    """One spelling for values that Cloudflare may write differently."""
    if t == "TXT": return "".join(re.findall(r'"((?:[^"\\]|\\.)*)"', v)).replace('\\"', '"').replace("\\\\", "\\") if v.startswith('"') else v
    if t in ("CNAME", "MX", "NS"): return v.rstrip(".").lower()
    if t == "SRV": return re.sub(r"\s+", " ", v).rstrip(".").lower()
    if t == "CAA": return re.sub(r"\s+", " ", v)
    return v.lower()


def payload(r):
    n, t, v, prio, ttl = r; p = {"name": n, "type": t, "ttl": ttl, "comment": mark()}
    if t == "SRV": w, port, host = v.split(" "); p["data"] = {"priority": prio or 0, "weight": int(w), "port": int(port), "target": host}
    elif t == "CAA": f, tag, x = v.split(" ", 2); p["data"] = {"flags": int(f), "tag": tag, "value": x.strip('"')}
    else:
        p["content"] = dns.quote_txt(v) if t == "TXT" else v
        if t == "MX": p["priority"] = prio or 0
    return p


def single(n, t, v):
    """Records that must not exist twice under one name."""
    if t == "TXT": return "spf" if v.startswith("v=spf1") else "txt" if n.startswith("_dmarc.") or "._domainkey." in n else None
    return t if t in ("A", "AAAA", "CNAME", "MX") else None


def plan(want, have, take):
    """Compare the panel's records with Cloudflare's. Returns the changes to make, the records that
    were left alone, and those that already match but were made by someone else, so later changes will not reach them."""
    me = mark(); todo, kept, loose, used = [], [], [], set()
    same = lambda w, c: c["name"] == w[0] and c["type"] == w[1] and plain(w[1], c["content"]) == plain(w[1], w[2]) and (w[3] is None or (c.get("priority", (c.get("data") or {}).get("priority")) or 0) == (w[3] or 0))
    for w in want:
        c = next((c for c in have if c["id"] not in used and same(w, c)), None)
        if c:
            used.add(c["id"]); ours = c.get("comment") == me
            if not ours and not take(w[0]): loose.append({"name": w[0], "type": w[1]})
            if (not ours and take(w[0])) or (ours and c["ttl"] not in (w[4], 1)): todo.append(("PATCH", c["id"], {"ttl": c["ttl"] if c["ttl"] == 1 else w[4], "comment": me}, w))
            continue
        k = single(*w[:3])
        clash = [c for c in have if c["id"] not in used and c["name"] == w[0] and ((c["type"] == "CNAME") != (w[1] == "CNAME") and c["type"] != "NS" or c["type"] == w[1] and k and single(c["name"], c["type"], plain(c["type"], c["content"])) == k)]
        theirs = [c for c in clash if c.get("comment") != me]
        if theirs and not take(w[0]): kept.append({"name": w[0], "type": w[1], "value": w[2][:300], "there": theirs[0]["type"] + " " + theirs[0]["content"][:300]}); continue
        # several A records for one name are fine when all of them come from the panel
        reuse = next((c for c in clash if c["type"] == w[1] and not any(same(x, c) for x in want)), None)
        for c in clash:
            if c is not reuse and not any(same(x, c) for x in want): used.add(c["id"]); todo.insert(0, ("DELETE", c["id"], None, w))
        if reuse: used.add(reuse["id"]); todo.append(("PATCH", reuse["id"], payload(w), w))
        else: todo.append(("POST", "", payload(w), w))
    for c in have:
        if c.get("comment") == me and c["id"] not in used: todo.insert(0, ("DELETE", c["id"], None, (c["name"], c["type"])))
    return todo, kept, loose


def update(take=""):
    """Bring every hosted domain that is on Cloudflare up to date. `take` names a domain whose existing records may be replaced."""
    with _busy:
        with LOCK:      # wait for a change in progress to be saved
            doms = [(d["name"], wanted(d)) for d in q("SELECT * FROM domains WHERE type!='sub' ORDER BY name")]
        host = setting("hostname"); state = {}; seen = set(json.loads(setting("cf_zones", "[]"))); zones = {z["name"]: z["id"] for z in every("/zones")}; per = {}
        from . import failover
        two = failover.peer(); own = [(host, setting("ip"), setting("ip6"))] + ([(two["hostname"], two["ip"], two["ip6"])] if two else [])
        for n, a4, a6 in own:     # the servers' own names
            if not any(r[0] == n and r[1] in ("A", "CNAME") for _, recs in doms for r in recs): doms.append((n, [(n, "A", a4, None, 3600)] + ([(n, "AAAA", a6, None, 3600)] if a6 else [])))
        for name, recs in doms:
            z = next((z for z in (name.split(".", i)[i] for i in range(name.count("."))) if z in zones), None); state[name] = {"zone": z, "kept": [], "loose": [], "error": ""}
            if z: per.setdefault(z, []).append((name, recs))
        if take: need(state.get(take, {}).get("zone"), "That domain is not in your Cloudflare account")
        for z in sorted(set(per) | {n for n, i in zones.items() if i in seen}):
            mine = per.get(z, []); id = zones[z]
            try:
                owner = lambda n: max((d for d, _ in mine if n == d or n.endswith("." + d)), key=len, default="")
                want = list(dict.fromkeys(r for _, recs in mine for r in recs))
                todo, kept, loose = plan(want, every("/zones/%s/dns_records" % id, size=100), lambda n: bool(take) and owner(n) == take); seen.add(id); set_setting("cf_zones", json.dumps(sorted(seen)))
                for k in kept: state[owner(k["name"])]["kept"].append(k)
                for k in loose: state[owner(k["name"])]["loose"].append(k)
                for method, rid, body, w in todo:
                    try: cf(method, "/zones/%s/dns_records%s" % (id, "/" + rid if rid else ""), body)
                    except PanelError as e:
                        if owner(w[0]): state[owner(w[0])]["error"] = "%s %s: %s" % (w[1], w[0], e)
                        else: raise
            except PanelError as e:
                for d, _ in mine: state[d]["error"] = str(e)
            if not mine and id in seen: seen.discard(id); set_setting("cf_zones", json.dumps(sorted(seen)))
        set_setting("cf_state", json.dumps({"ts": int(time.time()), "domains": state, "error": ""}))
        bad = [s["error"] for s in state.values() if s["error"]]
        if bad: raise PanelError(bad[0])


def stuck():
    """Hosted domains whose address at Cloudflare is right today, but would not follow a move to another server."""
    if not on(): return []
    here = {d["name"] for d in q("SELECT name FROM domains")}
    return sorted(n for n, s in json.loads(setting("cf_state") or "{}").get("domains", {}).items() if n in here and any(r["type"] in ("A", "AAAA") for r in s.get("loose", [])))


def poke(): _wake.set()


def loop():
    """Copies changes to Cloudflare shortly after they are made, so a slow answer never holds up the panel."""
    time.sleep(10); _wake.set(); wait = 6 * 3600
    while True:
        _wake.wait(wait); time.sleep(1.5); _wake.clear(); wait = 6 * 3600
        try:
            if on(): update(); set_setting("cf_failing", "")
            else: set_setting("cf_failing", "")
        except Exception as e:
            wait = 300; print("cloudflare:", e, flush=True)
            if not isinstance(e, PanelError): traceback.print_exc()
            try:
                f = json.loads(setting("cf_failing") or "null") or {"since": int(time.time())}; set_setting("cf_failing", json.dumps({**f, "why": str(e)[:400]}))
            except Exception: traceback.print_exc()
        close_db()


def failing():
    f = json.loads(setting("cf_failing") or "null"); return f if f and on() else None


# ---------------------------------------------------------------- API: connection
def account():
    a = setting("cf_account"); need(a, "Connect Cloudflare first"); return "/accounts/%s/registrar" % a


@api("admin.cloudflare", role="admin")
def cf_get(ctx):
    s = json.loads(setting("cf_state") or "null") or {"ts": 0, "domains": {}}; f = failing()
    return {"connected": bool(setting("cf_token")), "dns": setting("cf_dns", "1") == "1", "account": setting("cf_account_name"), "account_id": setting("cf_account"), "ts": s["ts"], "error": f["why"] if f else "",
            "domains": [dict(v, name=k, server=k == setting("hostname")) for k, v in s["domains"].items()]}


@api("admin.cloudflare_save", role="admin", audit=True)
def cf_save(ctx, token="", dns=True, account_id=""):
    """Connect, change what is kept up to date, or (with nothing saved and no token) do nothing."""
    token = v_str(token or "", "Token", 300, 0) or setting("cf_token"); need(token, "Paste an API token"); need(re.fullmatch(r"[A-Za-z0-9_.-]{20,300}", token), "That doesn't look like a Cloudflare API token")
    account_id = v_str(account_id or "", "Account ID", 32, 0); need(not account_id or re.fullmatch(r"[0-9a-f]{32}", account_id), "Account IDs are 32 characters, 0-9 and a-f")
    zones = every("/zones", token=token); found = {z["account"]["id"]: z["account"].get("name", "") for z in zones if z.get("account")}
    if not found:
        try: found = {a["id"]: a.get("name", "") for a in every("/accounts", token=token)}
        except PanelError: found = {}
    if not account_id: need(len(found) < 2, "That token reaches several accounts. Enter the ID of the one to use"); account_id = next(iter(found), "")
    need(account_id, "That token can't see any domains. Allow it to read zones, or enter your account ID")
    def save(c):
        for k, v in (("cf_token", token), ("cf_account", account_id), ("cf_account_name", found.get(account_id, "")), ("cf_dns", "1" if dns in (True, 1, "1", "true", "True") else "0")): set_setting(k, v)
    transact(ctx, save); poke(); return {"zones": len(zones)}


@api("admin.cloudflare_off", role="admin", write=True)
def cf_off(ctx):
    for k in ("cf_token", "cf_account", "cf_account_name", "cf_state", "cf_failing"): set_setting(k, "")


@api("admin.cloudflare_sync", role="admin", audit=True)
def cf_sync(ctx, take=""):
    need(on(), "Turn on DNS updates first"); update(v_domain(take) if take else ""); set_setting("cf_failing", "")


# ---------------------------------------------------------------- API: registering domains
@api("admin.domain_search", role="admin")
def domain_search(ctx, text):
    """Suggestions and prices. An exact name is checked live as well."""
    text = v_str(text, "Name", 100).lower(); out = {}
    for d in cf("GET", account() + "/domain-search?" + urllib.parse.urlencode({"q": text, "limit": 12}))["result"].get("domains", []): out[d["name"]] = d
    if re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", text): d = live(text); out.pop(d["name"], None); out = {d["name"]: d, **out}
    return list(out.values())


def live(name):
    r = cf("POST", account() + "/domain-check", {"domains": [name]})["result"].get("domains", []); need(r, "Cloudflare did not answer for " + name)
    return next((d for d in r if d["name"] == name), r[0])


@api("admin.domain_check", role="admin")
def domain_check(ctx, domain): return live(v_domain(domain))


@api("admin.domain_register", role="admin", audit=True)
def domain_register(ctx, domain, price, currency, confirm, auto_renew=False):
    """Buy a domain. Charged to the card on the Cloudflare account and not refundable, so nothing here is ever retried."""
    domain = v_domain(domain); need(str(confirm).strip().lower() == domain, "Type %s to confirm" % domain); acc = account()

    def job(log):
        need(_buy.acquire(blocking=False), "Another registration is in progress")
        try:
            log("Checking %s" % domain); d = live(domain); p = d.get("pricing") or {}
            need(d.get("registrable"), "%s can't be registered: %s" % (domain, str(d.get("reason", "it is not available")).replace("_", " ")))
            need(d.get("tier", "standard") == "standard", "Premium domains can't be registered from here")
            need((str(p.get("registration_cost")), str(p.get("currency"))) == (str(price), str(currency)), "The price changed to %s %s. Nothing was bought. Search again to see it" % (p.get("registration_cost"), p.get("currency")))
            log("Registering it for %s %s" % (price, currency)); unsure = False
            try: r = cf("POST", acc + "/registrations", {"domain_name": domain, "auto_renew": bool(auto_renew)}, timeout=60)["result"]
            except Unsure as e: log(str(e)); log("Asking Cloudflare whether it went through"); r, unsure = {"state": "in_progress"}, True
            end = time.time() + 300
            while r.get("state") in ("in_progress", "pending") and time.time() < end:
                time.sleep(5)
                try: r = cf("GET", "%s/registrations/%s/registration-status" % (acc, domain))["result"]
                except PanelError as e: log(str(e))
            st = r.get("state"); why = (r.get("error") or {}).get("message", "")
            if st == "succeeded": log("%s is yours. Automatic renewal is %s.\nAdd it to a hosting account, and its DNS is set up by itself." % (domain, "on" if auto_renew else "off")); poke(); return
            if st in ("in_progress", "pending"): raise PanelError("Cloudflare has not confirmed it yet. Do not buy it again: look under Domain Registration in your Cloudflare account first")
            if st == "action_required": raise PanelError("Cloudflare needs you to finish this in your Cloudflare account. " + why)
            raise PanelError("The registration did not go through. " + (why or "Cloudflare gave no reason") + (". Check your Cloudflare account before trying again" if unsure else ""))
        finally: _buy.release()
    return start_job(ctx.user and ctx.user["id"], "Register " + domain, job)
