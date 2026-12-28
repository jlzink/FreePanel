"""Pack the panel into one self-contained installer: dist/freepanel-install.sh"""
import base64, gzip, io, os, tarfile, textwrap
here = os.path.dirname(os.path.abspath(__file__)); buf = io.BytesIO()
def keep(t):
    if "__pycache__" in t.name: return None
    t.uid = t.gid = 0; t.uname = t.gname = "root"; t.mtime = 0; return t
def lf(b): return b.replace(b"\r\n", b"\n")
with tarfile.open(fileobj=buf, mode="w") as t:
    for r, _, fs in sorted(os.walk(os.path.join(here, "freepanel"))):
        for f in sorted(fs):
            p = os.path.join(r, f); d = lf(open(p, "rb").read()); i = tarfile.TarInfo(os.path.relpath(p, here).replace(os.sep, "/")); i.size = len(d); i.mode = 0o644
            if keep(i): t.addfile(i, io.BytesIO(d))
s = lf(open(os.path.join(here, "install.sh"), "rb").read()).decode()
os.makedirs(os.path.join(here, "dist"), exist_ok=True)
out = os.path.join(here, "dist", "freepanel-install.sh")
with open(out, "w", newline="\n", encoding="utf-8") as f: f.write(s + "__PAYLOAD__\n" + "\n".join(textwrap.wrap(base64.b64encode(gzip.compress(buf.getvalue(), mtime=0)).decode(), 100)) + "\n")
print(out, os.path.getsize(out) // 1024, "KB")
