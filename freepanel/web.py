"""The public web process (unprivileged). Serves the interface and relays API calls to the agent."""
import json, mimetypes, os, re, socket
from urllib.parse import parse_qs, quote

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static"); SOCK = "/run/freepanel/agent.sock"
XTERM = "/usr/share/nodejs/xterm"
CSP = "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'"
BASE = [("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"), ("Referrer-Policy", "no-referrer"), ("Strict-Transport-Security", "max-age=31536000")]
UPLOADS = ("files.upload", "admin.migrate_upload")
MAXJSON = 16 << 20
ST = {200: "200 OK", 400: "400 Bad Request", 401: "401 Unauthorized", 403: "403 Forbidden", 404: "404 Not Found", 413: "413 Payload Too Large", 429: "429 Too Many Requests", 500: "500 Internal Server Error", 502: "502 Bad Gateway"}


def app(env, start):
    path, method = env["PATH_INFO"], env["REQUEST_METHOD"]
    admin = env.get("SERVER_PORT") == "2087"

    def send(code, body, type="application/json", extra=()):
        b = body if isinstance(body, bytes) else json.dumps(body).encode()
        start(ST.get(code, "%d Error" % code), [("Content-Type", type), ("Content-Length", str(len(b))), ("Cache-Control", "no-store"), ("Content-Security-Policy", CSP)] + BASE + list(extra)); return [b]
    if not path.startswith("/api/"):
        if method not in ("GET", "HEAD"): return send(404, {"error": "Not found"})
        f = {"/": "index.html", "/xterm.js": XTERM + "/lib/xterm.js", "/xterm.css": XTERM + "/css/xterm.css"}.get(path) or (path[1:] if re.fullmatch(r"/[a-z0-9-]+\.(js|css|svg)", path) else None)
        full = f and os.path.join(ROOT, f)
        if not full or not os.path.isfile(full): return send(404, b"Not found", "text/plain")
        b = open(full, "rb").read()
        if f == "index.html": b = b.replace(b"{{portal}}", b"admin" if admin else b"user")
        return send(200, b, (mimetypes.guess_type(full)[0] or "text/plain") + "; charset=utf-8", [("Cache-Control", "no-cache")])

    cookie = "hd_admin" if admin else "hd_user"
    m = re.search(r"(?:^|;\s*)%s=([A-Za-z0-9_-]+)" % cookie, env.get("HTTP_COOKIE", "")); auth = env.get("HTTP_AUTHORIZATION", "")
    req = {"web": 1, "call": path[5:], "ip": env.get("REMOTE_ADDR", "").removeprefix("::ffff:"), "ua": env.get("HTTP_USER_AGENT", ""), "portal": "admin" if admin else "user", "session": m.group(1) if m else ""}
    if auth.startswith("Bearer "): req["bearer"] = auth[7:].strip()
    n = int(env.get("CONTENT_LENGTH") or 0); inp = env["wsgi.input"]; body = None
    if method == "POST":
        # A custom header cannot be sent cross-site without CORS approval, which this server never gives
        if env.get("HTTP_X_FREEPANEL") != "1" and "bearer" not in req: return send(403, {"error": "Missing request header"})
        if path[5:] in UPLOADS: req["args"] = {k: v[0] for k, v in parse_qs(env.get("QUERY_STRING", "")).items()}; req["length"] = n; body = n
        else:
            if n > MAXJSON: return send(413, {"error": "That request is too large"})
            try: req["args"] = json.loads(inp.read(n) or b"{}")
            except ValueError: return send(400, {"error": "Invalid JSON"})
    elif method == "GET" and path[5:] in ("files.download", "backup.download", "stats.rawlog", "stats.report"):
        if env.get("HTTP_SEC_FETCH_SITE", "same-origin") not in ("same-origin", "none"): return send(403, {"error": "Cross-site request refused"})
        req["args"] = {k: v[0] for k, v in parse_qs(env.get("QUERY_STRING", "")).items()}
    else: return send(404, {"error": "Not found"})

    s = socket.socket(socket.AF_UNIX)
    try: s.connect(SOCK)
    except OSError: s.close(); return send(502, {"error": "The panel's agent is not running"})
    try: s.sendall(json.dumps(req).encode() + b"\n")
    except OSError: pass
    try:
        while body:
            b = inp.read(min(body, 1 << 18))
            if not b: break
            s.sendall(b); body -= len(b)
        if req["call"] in UPLOADS: s.shutdown(socket.SHUT_WR)
    except OSError:
        while body:                      # let the browser finish sending so it can read the error
            b = inp.read(min(body, 1 << 18))
            if not b: break
            body -= len(b)
    r = s.makefile("rb")
    try: out = json.loads(r.readline() or b'{"error":"The agent closed the connection","code":502}')
    except (OSError, ValueError): out = {"error": "The agent closed the connection", "code": 502}
    if "stream" in out:
        st = out["stream"]; h = [("Content-Type", st["type"]), ("Cache-Control", "no-store")] + BASE
        if st["name"]: h.append(("Content-Disposition", "attachment; filename*=UTF-8''" + quote(st["name"])))
        else: h.append(("Content-Security-Policy", "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval'; style-src 'unsafe-inline'; img-src data:; font-src data:"))
        if st["size"] is not None: h.append(("Content-Length", str(st["size"])))
        start("200 OK", h)

        def gen():
            try:
                while True:
                    b = r.read(1 << 18)
                    if not b: break
                    yield b
            finally: r.close(); s.close()
        return gen()
    r.close(); s.close(); extra = []
    if "cookie" in out:
        c = out.pop("cookie"); extra.append(("Set-Cookie", "%s=%s; Path=/; Secure; HttpOnly; SameSite=Strict%s" % (cookie, c, "" if c else "; Max-Age=0")))
    if out.get("code") == 401 and method == "GET": return send(401, b"Please sign in", "text/plain")
    return send(out.get("code", 200) if "error" in out else 200, out, extra=extra)
