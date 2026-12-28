#!/usr/bin/env python3
"""FreePanel witness: tells two paired servers whether the other one can be reached from here. It stores no other data."""
import hashlib, hmac, http.client, json, os, secrets, ssl, sys, threading, time

C = json.load(open(sys.argv[1])); STATE = sys.argv[2]; KEY = C["key"].encode(); L = threading.Lock()
clock = lambda: time.clock_gettime(time.CLOCK_BOOTTIME)
N = {n: {"ok": clock(), "ack": None, "state": None, "wait": 180, "epoch": 0, "granted": 0.0, "g": False} for n in C["nodes"]}     # after a restart both count as just seen
try:
    for n, g in json.load(open(STATE)).items(): N[n]["g"] = g; N[n]["granted"] = clock()
except (OSError, ValueError, KeyError): pass


def call(ip, d):
    d = {**d, "ts": int(time.time()), "nonce": secrets.token_hex(12)}; b = json.dumps(d); c = ssl.create_default_context(); c.check_hostname = False; c.verify_mode = ssl.CERT_NONE
    k = http.client.HTTPSConnection(ip, 2087, timeout=6, context=c)
    try:
        k.request("POST", "/api/failover.msg", json.dumps({"b": b, "m": hmac.new(KEY, b.encode(), "sha256").hexdigest()}), {"Content-Type": "application/json", "X-FreePanel": "1", "User-Agent": "FreePanel-witness"})
        r = json.loads(k.getresponse().read(1 << 20)); x = r.get("result")
        if not x: raise ValueError(r.get("error", "no answer"))
        if not hmac.compare_digest(hmac.new(KEY, x["b"].encode(), "sha256").hexdigest(), x["m"]): raise ValueError("bad signature")
        x = json.loads(x["b"])
        if x["re"] != d["nonce"]: raise ValueError("wrong answer")
        return x
    finally: k.close()


def save():
    with open(STATE + ".new", "w") as f: json.dump({n: v["g"] for n, v in N.items()}, f); f.flush(); os.fsync(f.fileno())
    os.replace(STATE + ".new", STATE)


def watch(n, o):
    me, other, last = N[n], N[o], None
    while True:
        try:
            with L:
                t = clock(); age = t - other["ok"]; T = me["wait"]
                if age >= T * 0.8 and me["state"] != "live":      # from this moment the other server may take over
                    if not me["g"]: me["g"] = True; save()
                    me["granted"] = t
                d = {"who": "witness", "ack": me["ack"], "age": age, "granted": other["g"], "peer": other["state"], "epoch": other["epoch"]}
            r = call(C["nodes"][n], d)
            with L:
                me.update(ok=clock(), ack=r["rid"], state=r["state"], epoch=r["epoch"], wait=max(8, int(r["wait"])))
                if me["g"] and age < T * 0.8 and clock() - me["granted"] > T / 2 and r["state"] != "switching": me["g"] = False; save()
            now = "answers (%s)" % r["state"]
        except Exception as e: now = "does not answer: %s" % (str(e)[:120] or type(e).__name__)
        if now.split(":")[0] != (last or "").split(":")[0]: print(n, now, flush=True); last = now
        time.sleep(max(2, min(10, me["wait"] / 12)))


a, b = list(C["nodes"]); threading.Thread(target=watch, args=(a, b), daemon=True).start(); watch(b, a)
