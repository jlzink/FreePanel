"""freepanel command line. Run as root.

  freepanel status                          service and agent health
  freepanel admin NAME [--email E]          create an administrator or reset their password and two-factor
  freepanel rebuild                         regenerate every service configuration from the panel's database
  freepanel call NAME [key=value ...] [--as ACCOUNT]    run any API call (values may be JSON)
  freepanel calls                           list API calls
"""
import getpass, json, os, socket, sys


def call(name, args=None, as_=None):
    s = socket.socket(socket.AF_UNIX); s.connect("/run/freepanel/agent.sock")
    s.sendall(json.dumps({"call": name, "args": args or {}, "as": as_, "ip": "local"}).encode() + b"\n")
    return json.loads(s.makefile("rb").readline())


def main():
    a = sys.argv[1:]
    if os.geteuid(): sys.exit("Run this as root")
    if not a or a[0] in ("-h", "--help", "help"): sys.exit(__doc__)
    if a[0] == "peer":      # the other server of a pair, over SSH
        from . import failover
        from .core import PanelError
        try: return failover.serve()
        except PanelError as e: sys.exit(str(e))
    if a[0] == "status":
        r = call("admin.status")["result"]
        for s in r["services"]: print("%-18s %s" % (s["name"], s["state"]))
        return sys.exit(0 if all(s["state"] == "active" for s in r["services"]) else 1)
    if a[0] == "admin":
        pw = os.environ.get("FREEPANEL_PASSWORD") or getpass.getpass("New password: ")
        r = call("admins.save", {"username": a[1], "password": pw, **({"email": a[3]} if len(a) > 3 and a[2] == "--email" else {})})
        sys.exit(r.get("error") or print("Saved. Sign in at port 2087."))
    if a[0] == "calls":
        from . import agent
        from .core import API
        for k, v in sorted(API.items()): print("%-24s %s" % (k, v["role"]))
        return
    if a[0] == "rebuild":
        r = call("admin.rebuild"); sys.exit(r.get("error") or print("Rebuilt."))
    if a[0] == "call":
        args, as_, rest = {}, None, a[2:]
        while rest:
            x = rest.pop(0)
            if x == "--as": as_ = rest.pop(0); continue
            k, _, v = x.partition("=")
            try: args[k] = json.loads(v)
            except ValueError: args[k] = v
        r = call(a[1], args, as_); print(json.dumps(r, indent=1)); sys.exit(1 if "error" in r else 0)
    sys.exit(__doc__)


if __name__ == "__main__": main()
