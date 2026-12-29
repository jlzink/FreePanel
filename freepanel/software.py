"""Application installer: forums, content management, wikis, shops and more, fetched from each project's official source."""
import json, os, re, secrets, time, urllib.request
from .core import *
from . import data, web_sites
from .files import fop


# ---------------------------------------------------------------- finding the newest release
def fetch(url):
    r = run(["curl", "-fsSL", "--proto", "=https", "--proto-redir", "=https", "-m", "40", "--retry", "2", "--retry-all-errors", "-A", "freepanel", url], user=None, check=False)
    need(r.returncode == 0, "Could not reach %s. Try again in a few minutes" % url.split("/")[2])
    return r.stdout


def gh(repo, rx=None):
    """Latest GitHub release: the asset matching rx (with its published digest), or the tagged source archive."""
    def f():
        r = json.loads(fetch("https://api.github.com/repos/%s/releases/latest" % repo)); v = r["tag_name"].lstrip("v")
        if not rx: return "https://github.com/%s/archive/refs/tags/%s.tar.gz" % (repo, r["tag_name"]), None, v
        a = next((a for a in r["assets"] if re.fullmatch(rx, a["name"])), None); need(a, "The project's latest release has no installable package")
        if repo == "mybb/mybb": v = re.sub(r"\D", "", a["name"]); v = "%s.%s.%s" % (v[0], v[1], v[2:])
        d = a.get("digest") or ""; return a["browser_download_url"], d[7:] if d.startswith("sha256:") else None, v
    return f


def src_phpbb():
    v = json.loads(fetch("https://version.phpbb.com/phpbb/versions.json"))["stable"]; b = max(v, key=lambda x: [int(n) for n in x.split(".")]); c = v[b]["current"]
    return "https://github.com/phpbb/phpbb/archive/refs/tags/release-%s.tar.gz" % c, None, c   # their download site refuses automated clients


def src_mediawiki():
    k = lambda x: [int(n) for n in x.split(".")]
    for b in sorted(set(re.findall(r'href="(1\.\d+)/', fetch("https://releases.wikimedia.org/mediawiki/"))), key=k, reverse=True):
        v = re.findall(r'"mediawiki-(1\.\d+\.\d+)\.tar\.gz"', fetch("https://releases.wikimedia.org/mediawiki/%s/" % b))   # skips branches with only release candidates
        if v: v = max(v, key=k); return "https://releases.wikimedia.org/mediawiki/%s/mediawiki-%s.tar.gz" % (b, v), None, v
    raise PanelError("No MediaWiki release found")


def src_moodle():
    v = re.search(r"(\d+)\.(\d+)\.\d+-MariaDB", run(["mariadbd", "--version"], check=False).stdout)
    if v and (int(v[1]), int(v[2])) < (11, 4): return "https://download.moodle.org/download.php/direct/stable502/moodle-latest-502.tgz", None, "5.2"   # 5.3 needs MariaDB 11.4
    m = re.search(r"https://download\.moodle\.org/download\.php/direct/(stable\d+)/moodle-(\d[\d.]+)\.tgz", fetch("https://download.moodle.org/releases/latest/")); need(m, "No Moodle release found"); return m[0], None, m[2]


def src_drupal(phpv):
    """Drupal 12 needs PHP 8.5; older PHP gets the newest Drupal 11."""
    if tuple(map(int, phpv.split("."))) >= (8, 5): return "https://www.drupal.org/download-latest/tar.gz", None, ""
    v = max(re.findall(r"<version>(11\.\d+\.\d+)</version>", fetch("https://updates.drupal.org/release-history/drupal/current")), key=lambda x: [int(n) for n in x.split(".")])
    return "https://ftp.drupal.org/files/projects/drupal-%s.tar.gz" % v, None, v


def src_flarum(phpv):
    """Their packages are attached to releases, one for each PHP version."""
    rel = [r for r in json.loads(fetch("https://api.github.com/repos/flarum/installation-packages/releases?per_page=50")) if not r["prerelease"] and not r["draft"]]
    for r in sorted(rel, key=lambda r: [int(x) for x in re.findall(r"\d+", r["tag_name"])], reverse=True):
        for a in r["assets"]:
            if "no-public-dir" in a["name"] and a["name"].endswith("php%s.tar.gz" % phpv):
                d = a.get("digest") or ""; return a["browser_download_url"], d[7:] if d.startswith("sha256:") else None, r["tag_name"].lstrip("v")
    raise PanelError("Flarum has no package for PHP %s yet. Choose another PHP version for this domain first" % phpv)


# ---------------------------------------------------------------- unattended setup
# Passwords reach PHP over stdin: command-line arguments are visible to every user on the server.
WRAP = r"""<?php
$a = json_decode(stream_get_contents(STDIN), true); chdir($a['cwd']); $f = $a['argv'][0]; $s = file_get_contents($f); $t = null;
if (!function_exists('getopt')) {   // the built-in reads the real command line, which deliberately holds no passwords
  function getopt($short, $long = [], &$rest = null) { $o = []; foreach (array_slice($GLOBALS['argv'], 1) as $x) { if (!preg_match('/^--([^=]+)(?:=(.*))?$/s', $x, $m)) continue; foreach ($long as $l) if (rtrim($l, ':') === $m[1]) $o[$m[1]] = $m[2] ?? false; } return $o; }
}
foreach ($a['server'] ?? [] as $k => $v) $_SERVER[$k] = $v;
if (substr($s, 0, 2) === '#!') { $t = dirname(realpath($f)).'/hd-run-'.bin2hex(random_bytes(4)).'.php'; file_put_contents($t, substr($s, strpos($s, "\n") + 1)); register_shutdown_function(function () use ($t) { @unlink($t); }); }
$_SERVER['argv'] = $argv = $GLOBALS['argv'] = $a['argv']; $_SERVER['argc'] = $argc = $GLOBALS['argc'] = count($argv); $_SERVER['SCRIPT_FILENAME'] = $_SERVER['SCRIPT_NAME'] = $_SERVER['PHP_SELF'] = $f; unset($a, $s, $k, $v);
require $t ?: $f;
"""


class Job:
    def __init__(s, **k): s.__dict__.update(k)
    def php(s, *argv, cwd=None, ini=(), server=None):
        ini = [x for i in ("memory_limit=512M", "max_execution_time=0", "max_input_vars=5000", "error_reporting=22527", "disable_functions=getopt", "display_errors=stderr") + tuple(ini) for x in ("-d", i)]
        p = run([s.phpbin] + ini + [s.tmp + "/wrap.php"], input=json.dumps(dict(argv=list(argv), cwd=cwd or s.dest, server=server or {})), user=s.u, timeout=1200, check=False)
        t = re.sub(r"\x1b\[[0-9;]*m", "", p.stdout + p.stderr).replace(s.pw, "***").replace(s.apass or "\0", "***"); t = "\n".join(l for l in t.splitlines() if l.strip())[-2500:]; s.log(t); need(p.returncode == 0, "Setup did not finish; see the lines above"); return t
    def write(s, rel, text, mode="644"): s.put(s.dest + "/" + rel, text, mode)
    def put(s, path, text, mode="600"): run(["sh", "-c", 'umask 077; cat >"$1" && chmod "$2" "$1"', "sh", path, mode], input=text, user=s.u)
    def rm(s, *rel): run(["rm", "-rf", "--"] + [s.dest + "/" + r for r in rel], user=s.u)
    def script(s, code, **vars): s.put(s.tmp + "/s.php", code); s.php(s.tmp + "/s.php", json.dumps(dict(vars, dest=s.dest, title=s.title, auser=s.auser, apass=s.apass, email=s.email, url=s.url, host=s.host, db=s.db, dbuser=s.dbuser, pw=s.pw)), server={"HTTP_HOST": s.host, "REQUEST_URI": "/", "SERVER_PROTOCOL": "HTTP/1.1", "REMOTE_ADDR": "127.0.0.1", "REQUEST_METHOD": "GET", "SERVER_SOFTWARE": "Apache", "SERVER_NAME": s.host, "SCRIPT_NAME": s.base + "index.php", "PHP_SELF": s.base + "index.php"})


def i_wordpress(j):
    cfg = run(["cat", j.dest + "/wp-config-sample.php"], user=j.u).stdout
    for a, b in (("database_name_here", j.db), ("username_here", j.dbuser), ("password_here", j.pw)): cfg = cfg.replace(a, b)
    j.write("wp-config.php", re.sub("put your unique phrase here", lambda m: gen_pw(64), cfg), "600")
    j.script(r"""<?php $c = json_decode($argv[1], true); function wp_mail() { return true; } define('WP_INSTALLING', true); require $c['dest'].'/wp-load.php'; require ABSPATH.'wp-admin/includes/upgrade.php';
wp_install($c['title'], $c['auser'], $c['email'], true, '', wp_slash($c['apass'])); update_option('siteurl', $c['url']); update_option('home', $c['url']); $GLOBALS['wp_rewrite']->set_permalink_structure('/%postname%/'); update_option('rewrite_rules', ''); echo "WordPress is set up\n";""")
    # last, because WordPress blanks this file when it sets up without a web server around it
    j.write(".htaccess", "# BEGIN WordPress\n<IfModule mod_rewrite.c>\nRewriteEngine On\nRewriteRule .* - [E=HTTP_AUTHORIZATION:%{HTTP:Authorization}]\nRewriteBase BASE\nRewriteRule ^index\\.php$ - [L]\nRewriteCond %{REQUEST_FILENAME} !-f\nRewriteCond %{REQUEST_FILENAME} !-d\nRewriteRule . BASEindex.php [L]\n</IfModule>\n# END WordPress\n".replace("BASE", j.base))


def i_joomla(j):
    j.php("installation/joomla.php", "install", "-n", "--site-name=" + j.title, "--admin-user=" + j.auser, "--admin-username=" + j.auser, "--admin-password=" + j.apass, "--admin-email=" + j.email, "--db-type=mysqli", "--db-host=localhost", "--db-user=" + j.dbuser, "--db-pass=" + j.pw, "--db-name=" + j.db, "--db-prefix=j%s_" % gen_pw(4).lower(), "--db-encryption=0")
    j.rm("installation")


def i_drupal(j):
    # Drupal 11 archives are the web root itself; give them the same shape as Drupal 12
    run(["sh", "-c", 'cd "$1" && [ -d web ] || { mkdir .w && find . -mindepth 1 -maxdepth 1 ! -name .w -exec mv -t .w {} + && mv .w web; }', "sh", j.dest], user=j.u)
    j.script(r"""<?php $c = json_decode($argv[1], true); chdir($c['dest'].'/web'); $loader = require getcwd().'/autoload.php'; require_once 'core/includes/install.core.inc'; $d = 'Drupal\mysql\Driver\Database\mysql';
install_drupal($loader, ['interactive' => false, 'parameters' => ['profile' => 'standard', 'langcode' => 'en'], 'forms' => ['install_settings_form' => ['driver' => $d, $d => ['database' => $c['db'], 'username' => $c['dbuser'], 'password' => $c['pw'], 'host' => 'localhost', 'port' => '3306', 'prefix' => '']],
'install_configure_form' => ['site_name' => $c['title'], 'site_mail' => $c['email'], 'account' => ['name' => $c['auser'], 'mail' => $c['email'], 'pass' => ['pass1' => $c['apass'], 'pass2' => $c['apass']]], 'enable_update_status_module' => true, 'enable_update_status_emails' => null]]]); \Drupal::configFactory()->getEditable('system.site')->set('page.front', '/user/login')->save(); echo "Drupal is set up\n";""")
    run(["chmod", "u+w", j.dest + "/web/sites/default", j.dest + "/web/sites/default/settings.php"], user=j.u); s = run(["cat", j.dest + "/web/sites/default/settings.php"], user=j.u).stdout
    j.write("web/sites/default/settings.php", s + "\n$settings['trusted_host_patterns'] = ['^(www\\.)?%s$'];\n" % re.escape(j.host).replace("\\-", "-"), "400")


def i_backdrop(j): j.php("core/scripts/install.sh", "--db-url=mysql://%s:%s@localhost/%s" % (j.dbuser, j.pw, j.db), "--account-name=" + j.auser, "--account-pass=" + j.apass, "--account-mail=" + j.email, "--site-mail=" + j.email, "--site-name=" + j.title)


def i_phpbb(j):
    j.log("Fetching the libraries phpBB needs"); p = run([j.phpbin, "-d", "memory_limit=1G", "/usr/bin/composer", "install", "--no-dev", "--no-interaction", "--no-progress", "--no-ansi", "--prefer-dist", "--working-dir=" + j.dest], user=j.u, timeout=900, check=False); p.returncode and j.log((p.stdout + p.stderr)[-1500:]); need(p.returncode == 0, "Could not fetch phpBB's libraries; see the lines above")
    j.put(j.tmp + "/c.yml", json.dumps({"installer": {"admin": {"name": j.auser, "password": j.apass, "email": j.email}, "board": {"lang": "en", "name": j.title, "description": j.title}, "database": {"dbms": "mysqli", "dbhost": "localhost", "dbport": None, "dbuser": j.dbuser, "dbpasswd": j.pw, "dbname": j.db, "table_prefix": "phpbb_"},
        "email": {"enabled": False, "smtp_delivery": False, "smtp_host": None, "smtp_port": None, "smtp_auth": None, "smtp_user": None, "smtp_pass": None}, "server": {"cookie_secure": j.tls, "server_protocol": "https://" if j.tls else "http://", "force_server_vars": False, "server_name": j.host, "server_port": 443 if j.tls else 80, "script_path": j.base}, "extensions": []}}))
    j.php("install/phpbbcli.php", "install", j.tmp + "/c.yml"); j.rm("install")


def i_flarum(j):
    j.put(j.tmp + "/c.yml", json.dumps({"debug": False, "baseUrl": j.url, "databaseConfiguration": {"driver": "mysql", "host": "localhost", "port": 3306, "database": j.db, "username": j.dbuser, "password": j.pw, "prefix": ""}, "adminUser": {"username": j.auser, "password": j.apass, "password_confirmation": j.apass, "email": j.email}, "settings": {"forum_title": j.title}}))
    j.php("flarum", "install", "--file=" + j.tmp + "/c.yml")


def i_mediawiki(j): j.php("maintenance/run.php", "install", "--dbtype=mysql", "--dbserver=localhost", "--dbname=" + j.db, "--dbuser=" + j.dbuser, "--dbpass=" + j.pw, "--server=" + j.origin, "--scriptpath=" + j.base.rstrip("/"), "--pass=" + j.apass, "--with-extensions", j.title, j.auser[0].upper() + j.auser[1:])


def i_dokuwiki(j):
    php = lambda s: "'" + s.replace("\\", "\\\\").replace("'", "\\'") + "'"; h = run([j.phpbin, "-r", "echo password_hash(stream_get_contents(STDIN), PASSWORD_BCRYPT);"], input=j.apass, user=j.u).stdout
    j.write("conf/local.php", "<?php\n$conf['title'] = %s;\n$conf['useacl'] = 1;\n$conf['superuser'] = '@admin';\n$conf['disableactions'] = 'register';\n$conf['license'] = '0';\n" % php(j.title), "600")
    j.write("conf/users.auth.php", "# <?php exit()?>\n%s:%s:%s:%s:admin,user\n" % (j.auser.lower(), h, j.auser, j.email), "600"); j.write("conf/acl.auth.php", "# <?php exit()?>\n* @ALL 1\n* @user 8\n", "600"); j.rm("install.php")


def i_grav(j): j.php("bin/plugin", "login", "newuser", "-u", j.auser.lower(), "-p", j.apass, "-e", j.email, "-P", "b", "-N", j.auser, "-t", "Administrator", "-l", "en", "-s", "enabled")


def i_opencart(j):
    for f in ("config", "admin/config"): run(["mv", "%s/%s-dist.php" % (j.dest, f), "%s/%s.php" % (j.dest, f)], user=j.u, check=False)
    j.php("cli_install.php", "install", "--username", j.auser, "--email", j.email, "--password", j.apass, "--http_server", j.url + "/", "--db_driver", "mysqli", "--db_hostname", "localhost", "--db_username", j.dbuser, "--db_password", j.pw, "--db_database", j.db, "--db_port", "3306", "--db_prefix", "oc_", cwd=j.dest + "/install", server={"REQUEST_METHOD": "GET"})
    need(run(["test", "-s", j.dest + "/config.php"], user=j.u, check=False).returncode == 0, "Setup did not finish"); j.rm("install")


def i_nextcloud(j):
    d = j.extra = "nextcloud-" + gen_pw(6).lower(); j.php("occ", "maintenance:install", "-n", "--database=mysql", "--database-name=" + j.db, "--database-user=" + j.dbuser, "--database-pass=" + j.pw, "--database-host=localhost", "--admin-user=" + j.auser, "--admin-pass=" + j.apass, "--admin-email=" + j.email, "--data-dir=%s/%s" % (home(j.u), d))
    for a in (["trusted_domains", "0", "--value=" + j.host], ["trusted_domains", "1", "--value=www." + j.host], ["overwrite.cli.url", "--value=" + j.url]): j.php("occ", "config:system:set", *a)


def i_moodle(j):
    d = j.extra = "moodledata-" + gen_pw(6).lower(); run(["mkdir", "-m", "700", home(j.u) + "/" + d], user=j.u)
    j.php("admin/cli/install.php", "--lang=en", "--wwwroot=" + j.url, "--dataroot=%s/%s" % (home(j.u), d), "--dbtype=mariadb", "--dbhost=localhost", "--dbname=" + j.db, "--dbuser=" + j.dbuser, "--dbpass=" + j.pw, "--fullname=" + j.title, "--shortname=" + j.title[:20], "--adminuser=" + j.auser.lower(), "--adminpass=" + j.apass, "--adminemail=" + j.email, "--non-interactive", "--agree-license")


def i_freshrss(j):
    j.php("cli/do-install.php", "--default-user=" + j.auser, "--auth-type=form", "--environment=production", "--base-url=" + j.url, "--title=" + j.title, "--db-type=mysql", "--db-host=localhost", "--db-user=" + j.dbuser, "--db-password=" + j.pw, "--db-base=" + j.db, "--db-prefix=f_")
    j.php("cli/create-user.php", "--user=" + j.auser, "--password=" + j.apass)


# cat, name, description, source, sub-folder in the archive (None = its single top folder), installer (None = browser wizard)
A = lambda cat, name, desc, src, top=None, auto=None, admin="", db=True, webroot=None, note="": dict(cat=cat, name=name, desc=desc, src=src, top=top, auto=auto, admin=admin, db=db, webroot=webroot, note=note)
url = lambda u: lambda: (u, None, "")
APPS = {
    "wordpress": A("Websites and blogs", "WordPress", "The most widely used site builder and blog", url("https://wordpress.org/latest.tar.gz"), auto=i_wordpress, admin="wp-admin/"),
    "joomla": A("Websites and blogs", "Joomla", "Content management for larger sites", gh("joomla/joomla-cms", r"Joomla_.*-Stable-Full_Package\.tar\.gz"), ".", i_joomla, "administrator/"),
    "drupal": A("Websites and blogs", "Drupal", "Structured content and complex sites", src_drupal, auto=i_drupal, admin="user/login", webroot="web"),
    "backdrop": A("Websites and blogs", "Backdrop CMS", "A simpler relative of Drupal", gh("backdrop/backdrop", r"backdrop\.zip"), auto=i_backdrop, admin="?q=user/login"),
    "grav": A("Websites and blogs", "Grav", "Fast site builder that needs no database", url("https://getgrav.org/download/core/grav-admin/latest"), auto=i_grav, admin="admin", db=False),
    "phpbb": A("Forums", "phpBB", "The classic discussion board", src_phpbb, "*/phpBB", i_phpbb, admin="ucp.php?mode=login"),
    "flarum": A("Forums", "Flarum", "Modern, lightweight forum", src_flarum, ".", i_flarum, "admin"),
    "mybb": A("Forums", "MyBB", "Full-featured forum with many plugins", gh("mybb/mybb", r"mybb_\d+\.zip"), "Upload", admin="admin/"),
    "mediawiki": A("Wikis and documentation", "MediaWiki", "The software behind Wikipedia", src_mediawiki, auto=i_mediawiki, admin="index.php?title=Special:UserLogin"),
    "dokuwiki": A("Wikis and documentation", "DokuWiki", "Simple wiki that needs no database", url("https://download.dokuwiki.org/src/dokuwiki/dokuwiki-stable.tgz"), auto=i_dokuwiki, admin="doku.php?do=login", db=False),
    "opencart": A("Online shops", "OpenCart", "Shop with products, orders and payments", gh("opencart/opencart", r"opencart-[\d.]+\.zip"), "upload", i_opencart, "admin/"),
    "moodle": A("Learning", "Moodle", "Courses, quizzes and grading", src_moodle, auto=i_moodle, admin="login/index.php", webroot="public"),
    "nextcloud": A("Files and media", "Nextcloud", "Your own file sync, calendar and contacts", url("https://download.nextcloud.com/server/releases/latest.tar.bz2"), auto=i_nextcloud),
    "piwigo": A("Files and media", "Piwigo", "Photo gallery", url("https://piwigo.org/download/dlcounter.php?code=latest"), admin="admin.php"),
    "matomo": A("Business and tools", "Matomo", "Private web analytics", url("https://builds.matomo.org/matomo-latest.zip"), "matomo"),
    "osticket": A("Business and tools", "osTicket", "Customer support tickets", gh("osTicket/osTicket", r"osTicket-v[\d.]+\.zip"), "upload", admin="scp/"),
    "freshrss": A("Business and tools", "FreshRSS", "Read all your news feeds in one place", gh("FreshRSS/FreshRSS"), auto=i_freshrss),
}


@api("software.list")
def software_list(ctx):
    I = q("SELECT i.*, d.name domain, d.docroot FROM installs i JOIN domains d ON d.id=i.domain_id WHERE i.user_id=? ORDER BY d.name, i.path", ctx.user["id"]); have = set()
    for i in I:
        a = APPS.get(i["app"], {}); have.add(i["dir"]); i["name"], i["admin"] = a.get("name", i["app"]), a.get("admin", "")
    for d in q("SELECT * FROM domains WHERE user_id=? AND docroot IS NOT NULL", ctx.user["id"]):   # WordPress sites uploaded by hand
        r = "%s/%s" % (home(ctx.user), d["docroot"])
        for f in run(["find", r, "-maxdepth", "3", "-path", "*/wp-includes/version.php"], user=ctx.user, check=False).stdout.splitlines():
            top = os.path.dirname(os.path.dirname(f)); rel = os.path.relpath(top, home(ctx.user)); m = re.search(r"wp_version = '([^']+)'", run(["cat", "--", f], user=ctx.user, check=False).stdout); v = m[1] if m else ""
            if rel in have:
                for i in I:
                    if i["dir"] == rel: i["version"] = v
            else: p = os.path.relpath(top, r); have.add(rel); I.append({"id": None, "app": "wordpress", "name": "WordPress", "version": v, "domain": d["name"], "path": "" if p == "." else p, "dir": rel, "admin": "wp-admin/", "setup": 0})
    return {"catalog": [dict(id=k, name=v["name"], cat=v["cat"], desc=v["desc"], auto=bool(v["auto"]), root_only=bool(v["webroot"]), db=v["db"]) for k, v in APPS.items()], "installed": I}


def placeholder(user, path):
    have = run(["ls", "-A", "--", path], user=user, check=False).stdout.splitlines()
    return not have or (have == ["index.html"] and "This site is ready." in run(["cat", "--", path + "/index.html"], user=user, check=False).stdout)


@api("software.install", audit=True)
def software_install(ctx, app, domain_id, path="", title="My site", admin_user="", admin_password="", admin_email=""):
    v_choice(app, APPS, "Application"); s, u, d = APPS[app], ctx.user, own_domain(domain_id, ctx); need(d["docroot"], "Choose a domain with its own folder"); path = v_relpath(path); check_disk(u)
    need(not path or re.fullmatch(r"[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*", path), "Folder names use letters, digits, hyphens and underscores"); need(not (path and s["webroot"]), "%s has to be installed at the top of a domain. Add a subdomain for it" % s["name"])
    rel = d["docroot"] + ("/" + path if path else ""); dest = home(u) + "/" + rel
    if s["auto"]:
        need(re.fullmatch(r"[A-Za-z][A-Za-z0-9]{2,29}", admin_user or ""), "Choose an admin username of 3 to 30 letters and digits, starting with a letter"); need(admin_user.lower() not in ("admin", "administrator", "root"), "Choose a less obvious admin username; “%s” is the first one attackers try" % admin_user)
        v_password(admin_password); admin_email = v_email(admin_email); title = v_str(title, "Site title", 100)
    if s["db"]: check_limit(u, "databases", q1("SELECT count(*) n FROM databases WHERE user_id=?", u["id"])["n"])
    need(placeholder(u, dest), "The folder %s is not empty" % rel)
    phpv = d["php"] if d["php"] in web_sites.php_versions() else (web_sites.php_versions() or [""])[0]; tls = d["settings"].get("ssl", "self") != "self" or bool(d["settings"].get("https_redirect")); origin = ("https://" if tls else "http://") + d["name"]

    def job(log):
        run(["mkdir", "-p", home(u) + "/tmp"], user=u); tmp = run(["mktemp", "-d", home(u) + "/tmp/inst-XXXXXX"], user=u).stdout.strip(); db_id = dbu_id = None; started = False
        j = Job(log=log, u=u, tmp=tmp, dest=dest, title=title, auser=admin_user, apass=admin_password, email=admin_email, host=d["name"], tls=tls, origin=origin, url=origin + ("/" + path if path else ""), base="/" + (path + "/" if path else ""), phpbin="/usr/bin/php" + phpv, pw=gen_pw(24), db="", dbuser="", extra="")
        try:
            link, digest, ver = s["src"](phpv) if app in ("flarum", "drupal") else s["src"](); log("Downloading " + link)
            run(["curl", "-fsSL", "--retry", "2", "--proto", "=https", "--proto-redir", "=https", "-A", "freepanel", "-o", tmp + "/pkg", link], user=u, timeout=1500)
            if digest: need(run(["sha256sum", tmp + "/pkg"], user=u).stdout.split()[0] == digest, "The download does not match the checksum its project published, so it was not installed"); log("Checksum verified")
            log("Unpacking"); run(["mkdir", tmp + "/x"], user=u); zipd = run(["head", "-c", "2", tmp + "/pkg"], user=u).stdout == "PK"
            run(["unzip", "-q", tmp + "/pkg", "-d", tmp + "/x"] if zipd else ["tar", "-xf", tmp + "/pkg", "--no-same-owner", "-C", tmp + "/x"], user=u, timeout=1200)
            top = s["top"]
            if top is None or top.startswith("*/"):
                L = [n for n in run(["ls", "-A", tmp + "/x"], user=u).stdout.splitlines() if n != "__MACOSX"]; need(len(L) == 1, "Unexpected archive layout"); top = L[0] + (top[1:] if top else "")   # "*/x" is folder x inside the single top folder
            if s["db"]:
                log("Creating a database"); n = "%s%s" % (app[:3], gen_pw(5).lower())
                def mk(c): a, nm = data.create_db(c, n); b, un = data.create_dbuser(c, n, j.pw); data.grant(c, a, b); return a, nm, b, un
                db_id, j.db, dbu_id, j.dbuser = transact(Ctx(user=u), mk)
            started = True; run(["mkdir", "-p", dest], user=u); run(["rm", "-f", dest + "/index.html"], user=u); run(["cp", "-a", tmp + "/x/" + top + "/.", dest + "/"], user=u, timeout=1200); run(["chmod", "755", dest], user=u)
            if s["webroot"]: transact(Ctx(user=u), lambda c: (ex("UPDATE domains SET docroot=? WHERE id=?", d["docroot"] + "/" + s["webroot"], d["id"]), c.touch("web")))
            setup = ""
            if s["auto"]:
                log("Setting up " + s["name"]); j.put(tmp + "/wrap.php", WRAP); s["auto"](j); done = "Done. Your site: %s/\nSign in at: %s/%s as %s" % (j.url, j.url, s["admin"], admin_user)
            else:   # only a browser wizard exists: keep strangers out of it until the owner has finished
                setup = gen_pw(12); h = run(["htpasswd", "-niB", "setup"], input=setup + "\n").stdout.strip().split(":", 1)[1]; fop(u, "protect", dir=rel, set={"setup": h}, title="Setup")
                done = "The files are ready. Finish in your browser: %s/\n\nThe site is locked until you are done. When asked, enter:\n  Username: setup\n  Password: %s\n" % (j.url, setup) + ("\n%s will ask for database details:\n  Host: localhost\n  Database: %s\n  User: %s\n  Password: %s\n" % (s["name"], j.db, j.dbuser, j.pw) if s["db"] else "") + "\nThen choose “Make public” in the installer page."
            ex("INSERT INTO installs(user_id,domain_id,app,path,dir,version,db_id,dbuser_id,extra,setup,created) VALUES(?,?,?,?,?,?,?,?,?,?,?)", u["id"], d["id"], app, path, rel, ver, db_id, dbu_id, j.extra, int(bool(setup)), int(time.time())); log(done)
        except BaseException:
            log("Cleaning up")
            if started: run(["find", dest, "-mindepth", "1", "-delete"], user=u, check=False)
            if j.extra: run(["rm", "-rf", "--", home(u) + "/" + j.extra], user=u, check=False)
            if started and s["webroot"]: transact(Ctx(user=u), lambda c: (ex("UPDATE domains SET docroot=? WHERE id=?", d["docroot"], d["id"]), c.touch("web")))
            if started and not path: web_sites.ensure_docroot(u, d["docroot"], d["name"])
            if db_id: transact(Ctx(user=u), lambda c: (data.db_delete(c, db_id), data.db_user_delete(c, dbu_id)))
            raise
        finally: run(["rm", "-rf", "--", tmp], user=u, check=False)
    return start_job(u["id"], "Install %s on %s/%s" % (s["name"], d["name"], path), job)


@api("software.publish", audit=True)
def software_publish(ctx, id):
    i = own("installs", id, ctx); fop(ctx.user, "protect", dir=i["dir"], set={"setup": None})
    if i["app"] in ("mybb", "osticket"): run(["rm", "-rf", "--", "%s/%s/%s" % (home(ctx.user), i["dir"], {"mybb": "install", "osticket": "setup"}[i["app"]])], user=ctx.user)
    ex("UPDATE installs SET setup=0 WHERE id=?", i["id"])


@api("software.remove", write=True)
def software_remove(ctx, id):
    """Delete an installed application together with its files and database."""
    i, u = own("installs", id, ctx), ctx.user; d = q1("SELECT * FROM domains WHERE id=?", i["domain_id"]); w = APPS.get(i["app"], {}).get("webroot")
    if i["db_id"] and q1("SELECT 1 FROM databases WHERE id=?", i["db_id"]): data.db_delete(ctx, i["db_id"])
    if i["dbuser_id"] and q1("SELECT 1 FROM dbusers WHERE id=?", i["dbuser_id"]): data.db_user_delete(ctx, i["dbuser_id"])
    if w and d["docroot"] == i["dir"] + "/" + w: ex("UPDATE domains SET docroot=? WHERE id=?", i["dir"], d["id"]); ctx.touch("web")
    ex("DELETE FROM installs WHERE id=?", i["id"]); p = home(u) + "/" + i["dir"]

    def wipe():
        run(["chmod", "-R", "u+w", "--", p], user=u, check=False); run(["find", p, "-mindepth", "1", "-delete"], user=u, check=False, timeout=600)
        if i["extra"]: run(["rm", "-rf", "--", home(u) + "/" + i["extra"]], user=u, check=False, timeout=600)
        if i["path"]: run(["rmdir", "--", p], user=u, check=False)
        else: web_sites.ensure_docroot(u, i["dir"], d["name"])
    ctx.after(wipe)


@api("software.wp_reset", audit=True)
def wp_reset(ctx, dir, username, password):
    v_password(password); php = "$c=json_decode(stream_get_contents(STDIN),true);$_SERVER['HTTP_HOST']='localhost';require $c['d'].'/wp-load.php';$u=get_user_by('login',$c['u']);if(!$u){fwrite(STDERR,'No such WordPress user');exit(1);}wp_set_password($c['p'],$u->ID);"
    run(["php", "-r", php], input=json.dumps({"d": home(ctx.user) + "/" + v_relpath(dir), "u": username, "p": password}), user=ctx.user)
