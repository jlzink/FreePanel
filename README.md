# FreePanel

A web hosting control panel for Ubuntu 24.04, Ubuntu 26.04 and Debian 13, in the spirit of cPanel and WHM. One script turns a fresh server into a complete web, mail, DNS and database host.

## Install

You need a **fresh** Ubuntu 24.04, Ubuntu 26.04 or Debian 13 server with root access, at least 1 GB of memory (2 GB recommended) and 5 GB of free disk space. Download `dist/freepanel-install.sh` to the server, then run:

```sh
sudo bash freepanel-install.sh
```

It asks for a hostname, email address and IP, then prints the sign-in address and password. For an unattended install:

```sh
sudo bash freepanel-install.sh --yes --hostname server.example.com --email you@example.com --agree-le-tos
```

Run a newer copy of the script on the same server to upgrade. `--help` lists every option. The install log is `/var/log/freepanel-install.log`.

| Address | For |
| --- | --- |
| `https://your-server:2087` | Server Manager, for administrators and resellers (like WHM) |
| `https://your-server:2083` | Hosting accounts (like cPanel) |
| `https://your-domain/webmail` | Webmail, on every hosted domain |

The panel uses its own certificate until the hostname points at the server, so expect a browser warning on first sign-in.

## What it does

**Hosting accounts**

- Domains, subdomains, aliases, redirects, error pages, a PHP version and settings per site
- File manager, FTP accounts, SSH keys, terminal, cron jobs, Git deployment, directory passwords
- Mailboxes, forwarders, autoresponders, filters, distribution lists, spam filtering, delivery tracking, webmail
- MariaDB and PostgreSQL databases, phpMyAdmin with single sign-on
- DNS zone editor with DNSSEC
- Backups and restores that store only what changed, with folders you can leave out; visitor statistics, logs, IP blocking, hotlink protection, ModSecurity
- Node.js and Python applications
- Two-factor sign-in and API tokens

**Server Manager**

- Accounts, packages, limits, suspension, resellers, signing in as an account
- Services, updates, PHP versions, firewall, blocked addresses, mail queue, processes, logs
- Scheduled and off-site backups, branding, server settings
- Several IPv4 addresses on one server: give an account a dedicated address, or share extra ones. Single addresses, ranges and blocks are added in one step, after checking that no other machine uses them
- Accounts moved in from cPanel, Plesk, Virtualmin and Webmin backups: files, email, databases, domains, DNS and scheduled tasks. PostgreSQL databases stay PostgreSQL, and databases from old MySQL versions are adjusted for MariaDB. Webmin backups hold no databases, and website files only if they were included
- Staging copies of a site and its database, pushed back to the live site when ready
- Nightly malware scan with quarantine, light enough for small servers
- Cloudflare: DNS kept up to date for domains hosted there, and new domains registered from the panel
- Alerts by email or phone for low disk space, stopped services, failed backups, expiring certificates and stuck mail, plus a heartbeat for an outside monitor
- Optional standby server: a second server at another provider keeps a copy of everything and takes over by hand or by itself
- Optional mail relay (smart host) for servers whose provider blocks port 25

**Applications installer**

WordPress, Joomla, Drupal, Backdrop, Grav, phpBB, Flarum, MyBB, MediaWiki, DokuWiki, OpenCart, Moodle, Nextcloud, Piwigo, Matomo, osTicket and FreshRSS. Each is downloaded from its own project when you install it.

**Let's Encrypt certificates**

- *Secure all sites* gets a certificate for every site that points at the server
- A check shows which names are ready before you ask for a certificate
- New sites are secured within an hour of their DNS pointing at the server, as are the panel, mail and FTP
- A domain's certificate also covers its `mail.` and `webmail.` names, so mail apps and webmail show no warnings
- Certificates renew themselves

An administrator must accept the Let's Encrypt subscriber agreement first, during installation or in Server Manager.

## How it works

- `freepanel-agent` runs as root, listens only on a local Unix socket, and makes every permission decision.
- `freepanel-web` runs without privileges and only relays requests to the agent.
- Each site, PHP pool, cron job and file operation runs as the account's own Unix user.
- Service configuration is generated from the database in `/var/lib/freepanel`, so manual edits to generated files are overwritten. `freepanel rebuild` regenerates everything.

It uses Apache, PHP-FPM, MariaDB, BIND, Postfix, Dovecot, Rspamd, Pure-FTPd, Roundcube, phpMyAdmin, Certbot, Fail2ban and UFW from the Ubuntu or Debian archive. The panel is written in Python with no third-party modules other than the packaged Gunicorn.

## Command line

```sh
freepanel status          # services at a glance
freepanel admin NAME      # create an administrator or reset their password
freepanel rebuild         # regenerate all service configuration
freepanel calls           # list every API call
freepanel call NAME k=v   # run one
```

## Standby server

Optional. Install FreePanel on a second, empty server, best at another provider, and pair the two under **Server Manager > Standby Server**. Both run the same version of FreePanel and reach each other over SSH and port 2087.

- Files and settings are copied every 10 minutes, email every 2 minutes, and MariaDB changes as they happen.
- You can switch by hand. To let the standby take over by itself, run the witness script on a third machine that is always on. It opens no ports. A server that can reach neither the other one nor the witness stops its own sites, so that both are never live at once.
- When the failed server returns, it starts on hold. New rows, edits, emails and files it had not sent yet are brought in, and rows that were changed on both sides are listed for you to decide. Then it becomes the main server again.
- DNS follows by itself with Cloudflare connected, or when the domains use the two servers as their nameservers. Otherwise you change it yourself.
- PostgreSQL databases are copied whole, and changes since the last copy are not merged. MariaDB tables without a primary key are copied but not merged.
- Extra IP addresses belong to one server. While the other one is live, accounts with a dedicated address use that server's main address.
- It does not replace backups: what is deleted on one server is soon deleted on the other.

## Not included

Compared with cPanel, there is no Web Disk (WebDAV), calendar and contacts server, Mailman-style mailing lists, BoxTrapper, sender rewriting (SRS) for forwarded mail, outgoing email from an account's dedicated IP address, or way to change an account's main domain. Disk limits are checked by the panel, and enforced by the system only when the filesystem has user quotas turned on.

## Development

```sh
python build.py                                 # writes dist/freepanel-install.sh
bash tests/install-in-wsl.sh DISTRO             # installs into a disposable WSL distro
bash tests/run.sh DISTRO [section ... | apps-all]
```

The tests create and delete accounts. Never run them against a real server.
