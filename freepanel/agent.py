"""The privileged agent. It is the only root component and makes every authentication and permission decision itself;
the public web process merely forwards requests to it over a Unix socket."""
import grp, inspect, json, os, pwd, socket, socketserver, struct, sys, threading, time, traceback
from .core import *
from . import accounts, alerts, apps, backup, cloudflare, cpanel, data, dns, files, mail, migrate, scan, software, staging, system, web_sites, failover, ips  # noqa: F401 (registers API calls)

WEB_UID = None


def dispatch(req, root, rfile, wfile):
    ctx = Ctx(ip=str(req.get("ip", ""))[:64], ua=str(req.get("ua", "")), root=root)
    ctx.portal = "admin" if req.get("portal") == "admin" else "user"
    f = API.get(req.get("call"))
    need(f, "Unknown call", 404)
    args = req.get("args") or {}
    need(isinstance(args, dict), "Arguments must be an object")
    if root:
        ctx.user = q1("SELECT * FROM users WHERE username=?", req["as"]) if req.get("as") else None
        ctx.actor = {"id": 0, "role": "admin", "username": "root", "pw": ""}; ctx.via = "cli"
        need(not req.get("as") or ctx.user, "No such user", 404)
    elif not f["public"]:
        need(accounts.authenticate(req, ctx), "Please sign in", 401)
        if f["role"] == "user":
            if not req["call"].startswith("me.") and req["call"] != "logout" and not (ctx.user["role"] == "admin" and req["call"].startswith("term.") and req["call"] != "term.open"):
                need(ctx.user["uid"], "This needs a hosting account", 403)
                need(not ctx.user["suspended"] or ctx.actor["id"] != ctx.user["id"], "This account is suspended", 403)
        else:
            # Management calls always act as the person signed in, and only on the management port
            need(ctx.portal == "admin" and ctx.actor["id"] == ctx.user["id"] and ROLES[ctx.user["role"]] >= ROLES[f["role"]], "You do not have permission to do that", 403)
    if (f["write"] or f["audit"] or f["raw"]) and passive():
        c = req["call"]; ok = c.startswith(("failover.", "login", "logout", "me.", "term.", "admin.")) and not c.startswith(("admin.cloudflare", "admin.migrate", "admin.relay", "admin.domain", "admin.scan", "admin.ip_", "admin.ssl", "admin.backup", "admin.alerts_save")) or c in ("files.download", "backup.download", "stats.rawlog", "stats.report")
        need(ok, "This is the standby server, which only holds a copy. Make changes on the live server", 409)
    if f["raw"]:
        if f["audit"]: log_audit(ctx, req["call"], args)
        f["fn"](ctx, req, rfile, wfile)
        return None, ctx
    try: inspect.signature(f["fn"]).bind(ctx, **args)
    except TypeError as e: raise PanelError("Invalid arguments: %s" % e)
    try: r = transact(ctx, f["fn"], **args) if f["write"] else f["fn"](ctx, **args)
    except PanelError:
        if f["audit"]: log_audit(ctx, req["call"], args, False)
        raise
    if f["audit"] and not f["public"]: log_audit(ctx, req["call"], args)
    return {"ok": 1, "result": r}, ctx


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        uid = struct.unpack("3i", self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
        if uid not in (0, WEB_UID): return
        try:
            line = self.rfile.readline(64 << 20)
            if not line: return
            req = json.loads(line)
            try:
                out, ctx = dispatch(req, uid == 0 and not req.get("web"), self.rfile, self.wfile)
                if out is None: return
                if ctx.set_cookie is not None: out["cookie"] = ctx.set_cookie
            except PanelError as e: out = {"error": str(e), "code": e.code}
            except (KeyError, TypeError, ValueError, AttributeError) as e:
                traceback.print_exc(); out = {"error": "That request was not understood", "code": 400}
            except Exception:
                traceback.print_exc(); out = {"error": "Something went wrong on the server. Details are in the agent's log", "code": 500}
            self.wfile.write(json.dumps(out).encode() + b"\n")
        except (BrokenPipeError, ConnectionResetError): pass
        finally: close_db()


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True; request_queue_size = 128


def main():
    global WEB_UID
    os.umask(0o022); init_db(); WEB_UID = pwd.getpwnam("freepanel").pw_uid
    ex("UPDATE jobs SET status='failed', log=log||'Interrupted by a panel restart', ended=? WHERE status='running'", int(time.time()))
    if os.path.exists(SOCK): os.unlink(SOCK)
    old = os.umask(0o177); s = Server(SOCK, Handler); os.umask(old)
    os.chown(SOCK, 0, grp.getgrnam("freepanel").gr_gid); os.chmod(SOCK, 0o660)
    mail.start_policy(); threading.Thread(target=system.scheduler, daemon=True).start(); threading.Thread(target=alerts.loop, daemon=True).start(); threading.Thread(target=cloudflare.loop, daemon=True).start()
    for f in (failover.beat_loop, failover.work_loop): threading.Thread(target=f, daemon=True).start()
    print("agent ready", flush=True); s.serve_forever()


if __name__ == "__main__": main()
