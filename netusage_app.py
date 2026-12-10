#!/usr/bin/env python3
"""NetUsage - network usage logger for macOS.

  * logs bytes per app and per remote address (uses the built-in `nettop`)
  * menu bar item with live speed + totals   (needs: pip3 install rumps)
  * dashboard in your browser at http://localhost:8765

Usage:
  python3 netusage_app.py                    start (menu bar + logging + dashboard)
  python3 netusage_app.py --headless         no menu bar, dashboard only
  python3 netusage_app.py install-autostart  start automatically at login
  python3 netusage_app.py uninstall-autostart
"""
import argparse, signal, collections, ipaddress, json, os, plistlib, pty, re, socket
import sqlite3, subprocess, sys, threading, time, webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

APP_DIR = os.path.expanduser("~/NetUsage")
DB = os.path.join(APP_DIR, "usage.db")
INTERVAL = 2          # seconds between samples
PORT = 8765
URL = f"http://localhost:{PORT}"


# --------------------------------------------------------------- database ---
def db_connect():
    os.makedirs(APP_DIR, exist_ok=True)
    c = sqlite3.connect(DB, timeout=30)
    c.execute("PRAGMA busy_timeout=30000")
    # c.execute("PRAGMA journal_mode=WAL")
    return c


def init_db():
    os.makedirs(APP_DIR, exist_ok=True)
    c = sqlite3.connect(DB, timeout=30)
    try:
        c.execute("""CREATE TABLE IF NOT EXISTS usage(
            day TEXT, session TEXT, app TEXT, remote TEXT, scope TEXT,
            bin INTEGER, bout INTEGER,
            PRIMARY KEY(day, session, app, remote, scope))""")
        c.execute("CREATE INDEX IF NOT EXISTS usage_session ON usage(session)")
        c.execute("CREATE TABLE IF NOT EXISTS names(ip TEXT PRIMARY KEY, host TEXT)")
        c.execute("""CREATE TABLE IF NOT EXISTS hourly(
            hour TEXT PRIMARY KEY, bin INTEGER, bout INTEGER)""")
        c.execute("CREATE TABLE IF NOT EXISTS owners(ip TEXT PRIMARY KEY, owner TEXT)")
        c.commit()
    finally:
        c.close()


# ----------------------------------------------------------------- parsing ---
def classify(ip):
    try:
        a = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return "unknown"
    if a.is_loopback:
        return "loopback"
    if a.is_multicast or a.is_unspecified:
        return "local"
    return "internet" if a.is_global else "local"


def parse_remote(name):
    """'tcp4 192.168.1.5:5000<->142.250.1.1:443' -> '142.250.1.1'"""
    remote = name.split("<->", 1)[1].strip()
    m = re.match(r"^(.*)[:.](\d+|\*)$", remote)
    host = (m.group(1) if m else remote).split("%")[0]
    return None if host in ("*", "") else host


def clean_app(name):
    if re.search(r"\.\d+$", name):                 # strip ".1234" pid
        name = name.rsplit(".", 1)[0]
    name = re.sub(r"\s+Helper(\s*\(.*\))?$", "", name)   # group browser helpers
    return name or "(unknown)"


def toint(s):
    try:
        return int(s)
    except ValueError:
        return 0


# --------------------------------------------------------------- collector ---
class Collector:
    def __init__(self):
        self.session = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.live = collections.deque(maxlen=150)     # (unix time, in/s, out/s)
        self.rate_in = 0.0
        self.rate_out = 0.0
        self.status = "starting"
        self.proc = None
        self.stop_flag = threading.Event()

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()
        threading.Thread(target=self._resolver, daemon=True).start()
        if OWNER_LOOKUP:
            threading.Thread(target=self._owner_loop, daemon=True).start()

    def stop(self):
        self.stop_flag.set()
        try:
            if self.proc:
                self.proc.terminate()
        except Exception:
            pass

    # -- nettop reader ------------------------------------------------------
    def _loop(self):
        db = db_connect()
        while not self.stop_flag.is_set():
            try:
                self._run_once(db)
            except FileNotFoundError:
                self.status = "error: nettop not found"
            except Exception as e:
                self.status = f"error: {e}"
            if self.stop_flag.wait(3):
                break

    def _run_once(self, db):
        cmd = ["nettop", "-L", "0", "-s", str(INTERVAL), "-d", "-x", "-n",
               "-J", "bytes_in,bytes_out"]

        master, slave = pty.openpty()
        try:
            self.proc = subprocess.Popen(
                cmd, stdout=slave,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL
            )
        except Exception:
            os.close(master)
            raise
        finally:
            os.close(slave)

        f = os.fdopen(master, "r", errors="replace")
        rows, n, i_in, i_out = [], 0, 1, 2

        try:
            while not self.stop_flag.is_set():
                try:
                    line = f.readline()
                except OSError:
                    break
                if not line:
                    break

                line = line.strip()
                if not line:
                    continue

                cols = line.split(",")

                if "bytes_in" in cols and "bytes_out" in cols:
                    if rows:
                        n += 1
                        if n > 1:
                            self._process(rows, i_in, i_out, db)

                    rows = []
                    i_in = cols.index("bytes_in")
                    i_out = cols.index("bytes_out")
                else:
                    rows.append(line)

        finally:
            f.close()
            try:
                self.proc.terminate()
                self.proc.wait(timeout=3)
            except Exception:
                pass

        if not self.stop_flag.is_set():
            self.status = "error: nettop stopped, restarting"

    def _process(self, rows, i_in, i_out, db):
        procs, cur = [], None

        for line in rows:
            f = line.split(",")
            if len(f) <= max(i_in, i_out):
                continue

            name = f[0].strip()
            b_in, b_out = toint(f[i_in]), toint(f[i_out])

            if "<->" in name:
                if cur is None:
                    continue
                remote = parse_remote(name)
                if remote is None:
                    remote, scope = "(unspecified)", "unknown"
                else:
                    scope = classify(remote)

                k = (remote, scope)
                old = cur["conns"].get(k, (0, 0))
                cur["conns"][k] = (old[0] + b_in, old[1] + b_out)
            else:
                cur = {
                    "app": clean_app(name),
                    "in": b_in,
                    "out": b_out,
                    "conns": {}
                }
                procs.append(cur)

        agg = {}

        def add(app, remote, scope, i, o):
            if (i or o) and scope != "loopback":
                a = agg.setdefault((app, remote, scope), [0, 0])
                a[0] += i
                a[1] += o

        for p in procs:
            s_in = sum(v[0] for v in p["conns"].values())
            s_out = sum(v[1] for v in p["conns"].values())

            for (remote, scope), (i, o) in p["conns"].items():
                add(p["app"], remote, scope, i, o)

            add(
                p["app"], "(closed connections)", "unattributed",
                max(0, p["in"] - s_in),
                max(0, p["out"] - s_out)
            )

        now = datetime.now()
        day = now.strftime("%Y-%m-%d")
        hour = now.strftime("%Y-%m-%d %H")

        t_in = sum(v[0] for v in agg.values())
        t_out = sum(v[1] for v in agg.values())

        with db:
            for (app, remote, scope), (i, o) in agg.items():
                db.execute("""INSERT INTO usage VALUES(?,?,?,?,?,?,?)
                    ON CONFLICT(day,session,app,remote,scope)
                    DO UPDATE SET bin=bin+excluded.bin, bout=bout+excluded.bout""",
                    (day, self.session, app, remote, scope, i, o)
                )

            if t_in or t_out:
                db.execute("""INSERT INTO hourly VALUES(?,?,?)
                    ON CONFLICT(hour) DO UPDATE SET
                    bin=bin+excluded.bin, bout=bout+excluded.bout""",
                    (hour, t_in, t_out)
                )

        self.rate_in = t_in / INTERVAL
        self.rate_out = t_out / INTERVAL
        self.live.append((time.time(), self.rate_in, self.rate_out))
        self.status = "ok"

    # -- hostname lookups in the background -----------------------------------
    def _resolver(self):
        db = db_connect()
        ex = ThreadPoolExecutor(max_workers=4)

        def lookup(ip):
            try:
                return socket.gethostbyaddr(ip)[0]
            except Exception:
                return ""

        while not self.stop_flag.wait(8):
            try:
                since = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
                todo = [r[0] for r in db.execute(
                    """SELECT DISTINCT remote FROM usage
                       WHERE day>=? AND scope IN ('internet','local')
                       AND remote NOT IN (SELECT ip FROM names) LIMIT 25""", (since,))]
                futs = {ip: ex.submit(lookup, ip) for ip in todo}
                for ip, fu in futs.items():
                    try:
                        host = fu.result(timeout=4)
                    except Exception:
                        host = ""
                    db.execute("INSERT OR REPLACE INTO names VALUES(?,?)", (ip, host))
                db.commit()
            except Exception:
                pass

    # -- optional: who owns IPs that have no hostname (--lookup-owner) ---------
    def _owner_loop(self):
        db = db_connect()
        fail_until = {}
        while not self.stop_flag.wait(8):
            try:
                since = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
                todo = [r[0] for r in db.execute(
                    """SELECT DISTINCT u.remote FROM usage u
                       JOIN names n ON n.ip=u.remote
                       WHERE u.day>=? AND u.scope='internet' AND n.host=''
                       AND u.remote NOT IN (SELECT ip FROM owners) LIMIT 20""", (since,))]
                done = 0
                for ip in todo:
                    if done >= 3 or self.stop_flag.is_set():
                        break
                    if fail_until.get(ip, 0) > time.time():
                        continue
                    try:
                        owner = rdap_owner(ip)
                    except Exception:
                        fail_until[ip] = time.time() + 900   # retry in 15 min
                        continue
                    db.execute("INSERT OR REPLACE INTO owners VALUES(?,?)", (ip, owner))
                    db.commit()
                    done += 1
            except Exception:
                pass


# ------------------------------------------------------- friendly names ---
# Reverse DNS often gives names like "r4---sn-abc.googlevideo.com".
# This table turns the domain's tail into something recognisable.
# First match wins; a match is the whole name or a ".suffix" of it.
SITES = [
    ("googlevideo.com", "YouTube"), ("youtube.com", "YouTube"),
    ("youtu.be", "YouTube"), ("ytimg.com", "YouTube"),
    ("youtube-nocookie.com", "YouTube"),
    ("1e100.net", "Google (can include YouTube)"),
    ("google.com", "Google"), ("googleapis.com", "Google"),
    ("gstatic.com", "Google"), ("googleusercontent.com", "Google"),
    ("ggpht.com", "Google"), ("gvt1.com", "Google"), ("gvt2.com", "Google"),
    ("googlesyndication.com", "Google Ads"), ("doubleclick.net", "Google Ads"),
    ("google-analytics.com", "Google Analytics"),
    ("fbcdn.net", "Facebook / Instagram"), ("facebook.com", "Facebook"),
    ("fb.com", "Facebook"), ("tfbnw.net", "Facebook"),
    ("instagram.com", "Instagram"), ("cdninstagram.com", "Instagram"),
    ("whatsapp.net", "WhatsApp"), ("whatsapp.com", "WhatsApp"),
    ("nflxvideo.net", "Netflix"), ("netflix.com", "Netflix"),
    ("nflximg.net", "Netflix"), ("nflxso.net", "Netflix"), ("nflxext.com", "Netflix"),
    ("aaplimg.com", "Apple"), ("apple.com", "Apple"), ("icloud.com", "iCloud"),
    ("icloud-content.com", "iCloud"), ("mzstatic.com", "Apple (App Store/Music)"),
    ("cdn-apple.com", "Apple"), ("apple-dns.net", "Apple"),
    ("microsoft.com", "Microsoft"), ("msedge.net", "Microsoft"),
    ("azureedge.net", "Microsoft Azure"), ("azure.com", "Microsoft Azure"),
    ("windows.net", "Microsoft Azure"), ("live.com", "Microsoft"),
    ("office.com", "Microsoft 365"), ("office365.com", "Microsoft 365"),
    ("sharepoint.com", "Microsoft 365"), ("onedrive.com", "OneDrive"),
    ("skype.com", "Skype"), ("linkedin.com", "LinkedIn"), ("bing.com", "Bing"),
    ("amazonaws.com", "Amazon AWS"), ("cloudfront.net", "Amazon CloudFront"),
    ("amazon.com", "Amazon"), ("primevideo.com", "Prime Video"),
    ("aiv-cdn.net", "Prime Video"), ("media-amazon.com", "Amazon"),
    ("cloudflare.com", "Cloudflare"), ("cloudflare.net", "Cloudflare"),
    ("akamaitechnologies.com", "Akamai CDN"), ("akamai.net", "Akamai CDN"),
    ("akamaiedge.net", "Akamai CDN"), ("akadns.net", "Akamai CDN"),
    ("edgekey.net", "Akamai CDN"), ("edgesuite.net", "Akamai CDN"),
    ("fastly.net", "Fastly CDN"), ("fastlylb.net", "Fastly CDN"),
    ("spotify.com", "Spotify"), ("scdn.co", "Spotify"), ("spotifycdn.com", "Spotify"),
    ("discord.com", "Discord"), ("discordapp.com", "Discord"),
    ("discordapp.net", "Discord"), ("discord.media", "Discord"), ("discord.gg", "Discord"),
    ("twitch.tv", "Twitch"), ("ttvnw.net", "Twitch"), ("jtvnw.net", "Twitch"),
    ("tiktok.com", "TikTok"), ("tiktokcdn.com", "TikTok"),
    ("tiktokv.com", "TikTok"), ("byteoversea.com", "TikTok"), ("ibytedtos.com", "TikTok"),
    ("steampowered.com", "Steam"), ("steamcontent.com", "Steam"),
    ("steamstatic.com", "Steam"), ("valve.net", "Steam"),
    ("zoom.us", "Zoom"), ("zoom.com", "Zoom"),
    ("dropbox.com", "Dropbox"), ("dropboxusercontent.com", "Dropbox"),
    ("github.com", "GitHub"), ("githubusercontent.com", "GitHub"),
    ("githubassets.com", "GitHub"),
    ("twitter.com", "X / Twitter"), ("twimg.com", "X / Twitter"), ("x.com", "X / Twitter"),
    ("reddit.com", "Reddit"), ("redd.it", "Reddit"), ("redditstatic.com", "Reddit"),
    ("redditmedia.com", "Reddit"), ("snapchat.com", "Snapchat"), ("sc-cdn.net", "Snapchat"),
    ("telegram.org", "Telegram"), ("t.me", "Telegram"),
    ("slack.com", "Slack"), ("slack-edge.com", "Slack"),
    ("adobe.com", "Adobe"), ("adobe.io", "Adobe"), ("adobelogin.com", "Adobe"),
    ("epicgames.com", "Epic Games"), ("ea.com", "EA"), ("riotgames.com", "Riot Games"),
    ("playstation.net", "PlayStation"), ("xboxlive.com", "Xbox"),
    ("nintendo.net", "Nintendo"), ("blizzard.com", "Blizzard"), ("battle.net", "Battle.net"),
    ("mozilla.com", "Mozilla"), ("mozilla.net", "Mozilla"), ("mozilla.org", "Mozilla"),
    ("firefox.com", "Mozilla"), ("mozgcp.net", "Mozilla"),
    ("digitaloceanspaces.com", "DigitalOcean"), ("digitalocean.com", "DigitalOcean"),
    ("linode.com", "Linode"), ("hetzner.com", "Hetzner"), ("ovh.net", "OVH"),
    ("wikipedia.org", "Wikipedia"), ("wikimedia.org", "Wikipedia"),
]
LOCAL_SUFFIXES = (".local", ".lan", ".home", ".arpa", ".internal", ".localdomain")


def registrable(h):
    """'a.b.example.co.uk' -> 'example.co.uk'"""
    parts = h.split(".")
    if len(parts) <= 2:
        return h
    if len(parts[-1]) == 2 and parts[-2] in ("co", "com", "org", "net", "gov", "edu", "ac", "ne", "or", "go"):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def site_name(host, owner=""):
    """Best human-readable name for a remote, or '' if all we have is an IP."""
    h = (host or "").lower().rstrip(".")
    if h:
        for suffix, name in SITES:
            if h == suffix or h.endswith("." + suffix):
                return name
        if h.endswith(LOCAL_SUFFIXES):
            return h
        return registrable(h)
    return owner or ""


OWNER_LOOKUP = False   # set by --lookup-owner


def rdap_owner(ip):
    """Ask the public RDAP service who owns an IP block (org name or netname)."""
    import urllib.request
    req = urllib.request.Request(
        "https://rdap.org/ip/" + ip,
        headers={"Accept": "application/rdap+json", "User-Agent": "NetUsage/1.0"})
    with urllib.request.urlopen(req, timeout=6) as r:
        d = json.loads(r.read().decode("utf-8", "replace"))
    for e in d.get("entities") or []:        # only accept organisations, never people
        if "registrant" not in (e.get("roles") or []):
            continue
        items = (e.get("vcardArray") or [None, []])[1]
        kinds = [i[3] for i in items if i and i[0] == "kind"]
        fn = [i[3] for i in items if i and i[0] == "fn" and i[3]]
        if fn and kinds and kinds[0] in ("org", "group"):
            return fn[0]
    return d.get("name") or ""


# ----------------------------------------------------------------- queries ---
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_range(start, end):
    today = datetime.now().date()

    def one(s, default):
        try:
            if DATE_RE.match(s or ""):
                return datetime.strptime(s, "%Y-%m-%d").date()
        except ValueError:
            pass
        return default

    s, e = one(start, today - timedelta(days=6)), one(end, today)
    return (e, s) if e < s else (s, e)


def period_clause(period, session, start="", end=""):
    today = datetime.now().date()
    if period == "session":
        return "session=?", [session]
    if period == "today":
        return "day=?", [str(today)]
    if period == "yesterday":
        return "day=?", [str(today - timedelta(days=1))]
    if period == "week":
        return "day>=?", [str(today - timedelta(days=6))]
    if period == "30d":
        return "day>=?", [str(today - timedelta(days=29))]
    if period == "month":
        return "day>=?", [today.strftime("%Y-%m-01")]
    if period == "custom":
        s, e = parse_range(start, end)
        return "day>=? AND day<=?", [str(s), str(e)]
    return "1=1", []


def period_label(period, session, start="", end=""):
    today = datetime.now().date()
    if period == "session":
        return f"This session (since {session})"
    if period == "today":
        return f"Today, {today}"
    if period == "yesterday":
        return f"Yesterday, {today - timedelta(days=1)}"
    if period == "week":
        return f"Last 7 days, {today - timedelta(days=6)} to {today}"
    if period == "30d":
        return f"Last 30 days, {today - timedelta(days=29)} to {today}"
    if period == "month":
        return f"This month, {today.strftime('%Y-%m-01')} to {today}"
    if period == "custom":
        s, e = parse_range(start, end)
        return f"{s} to {e}" if s != e else f"{s}"
    return "All time"


def get_totals(db, period, session, app="", start="", end=""):
    clause, params = period_clause(period, session, start, end)
    where, params = clause + " AND scope!='loopback'", list(params)
    if app:
        where += " AND app=?"
        params.append(app)
    r = db.execute(f"""SELECT COALESCE(SUM(bin),0), COALESCE(SUM(bout),0),
        COALESCE(SUM(CASE WHEN scope='internet' THEN bin+bout END),0),
        COALESCE(SUM(CASE WHEN scope='local' THEN bin+bout END),0)
        FROM usage WHERE {where}""", params).fetchone()
    down, up, net, loc = r
    return {"down": down, "up": up, "internet": net, "local": loc,
            "other": max(0, down + up - net - loc)}


def get_apps(db, period, session, limit=500, start="", end=""):
    clause, params = period_clause(period, session, start, end)
    where = clause + " AND scope!='loopback'"
    out = []
    for app, i, o, net, loc in db.execute(f"""SELECT app, SUM(bin), SUM(bout),
        SUM(CASE WHEN scope='internet' THEN bin+bout ELSE 0 END),
        SUM(CASE WHEN scope='local' THEN bin+bout ELSE 0 END)
        FROM usage WHERE {where} GROUP BY app
        ORDER BY SUM(bin+bout) DESC LIMIT ?""", params + [limit]):
        out.append({"app": app, "down": i, "up": o, "internet": net,
                    "local": loc, "other": max(0, i + o - net - loc)})
    return out


def get_remotes(db, period, session, app, scope, start="", end="",
                group=True, limit=2000):
    clause, params = period_clause(period, session, start, end)
    where, params = clause + " AND scope!='loopback'", list(params)
    if app:
        where += " AND app=?"
        params.append(app)
    if scope in ("internet", "local"):
        where += " AND scope=?"
        params.append(scope)
    items = {}
    for remote, sc, i, o, apps, host, owner in db.execute(f"""
        SELECT u.remote, u.scope, SUM(u.bin), SUM(u.bout),
               GROUP_CONCAT(DISTINCT u.app),
               COALESCE(n.host,''), COALESCE(w.owner,'')
        FROM usage u
        LEFT JOIN names n ON n.ip=u.remote
        LEFT JOIN owners w ON w.ip=u.remote
        WHERE {where} GROUP BY u.remote, u.scope
        ORDER BY SUM(u.bin+u.bout) DESC LIMIT 6000""", params):
        site = site_name(host, owner)
        key = (site or remote, sc) if group else (remote, sc)
        it = items.get(key)
        if it is None:
            it = items[key] = {"site": site, "remote": remote, "scope": sc,
                               "down": 0, "up": 0, "apps": set(),
                               "host": host, "count": 0}
        it["down"] += i
        it["up"] += o
        it["count"] += 1
        it["apps"].update(a for a in (apps or "").split(",") if a)
    out = sorted(items.values(), key=lambda r: r["down"] + r["up"], reverse=True)[:limit]
    for r in out:
        r["apps"] = ", ".join(sorted(r["apps"]))
    return out


def _hourly(db, keys, title):
    rows = {r[0]: (r[1], r[2]) for r in db.execute(
        "SELECT hour, bin, bout FROM hourly WHERE hour>=? AND hour<=?",
        (keys[0], keys[-1]))}
    return {"title": title, "buckets": [
        {"label": k[-2:] + ":00", "down": rows.get(k, (0, 0))[0],
         "up": rows.get(k, (0, 0))[1]} for k in keys]}


def get_chart(db, period, start="", end=""):
    now = datetime.now()
    today = now.date()
    if period in ("session", "today"):
        keys = [(now - timedelta(hours=h)).strftime("%Y-%m-%d %H") for h in range(23, -1, -1)]
        return _hourly(db, keys, "Last 24 hours, by hour")
    if period == "yesterday":
        s = e = today - timedelta(days=1)
    elif period == "week":
        s, e = today - timedelta(days=6), today
    elif period == "30d":
        s, e = today - timedelta(days=29), today
    elif period == "month":
        s, e = today.replace(day=1), today
    elif period == "custom":
        s, e = parse_range(start, end)
    else:
        first = db.execute("SELECT MIN(day) FROM usage").fetchone()[0]
        s = datetime.strptime(first, "%Y-%m-%d").date() if first else today
        e = today
    n = (e - s).days + 1
    if n == 1:
        keys = [f"{s} {h:02d}" for h in range(24)]
        return _hourly(db, keys, f"{s}, by hour")
    if n <= 366:
        keys = [(s + timedelta(days=d)).isoformat() for d in range(n)]
        rows = {r[0]: (r[1], r[2]) for r in db.execute(
            """SELECT day, SUM(bin), SUM(bout) FROM usage
               WHERE day>=? AND day<=? AND scope!='loopback' GROUP BY day""",
            (keys[0], keys[-1]))}
        cut = 5 if n <= 200 else 2
        return {"title": f"{s} to {e}, by day", "buckets": [
            {"label": k[cut:], "down": rows.get(k, (0, 0))[0],
             "up": rows.get(k, (0, 0))[1]} for k in keys]}
    months, y, m = [], s.year, s.month
    while (y, m) <= (e.year, e.month):
        months.append(f"{y}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    rows = {r[0]: (r[1], r[2]) for r in db.execute(
        """SELECT substr(day,1,7), SUM(bin), SUM(bout) FROM usage
           WHERE day>=? AND day<=? AND scope!='loopback' GROUP BY 1""",
        (str(s), str(e)))}
    return {"title": f"{s} to {e}, by month", "buckets": [
        {"label": k, "down": rows.get(k, (0, 0))[0], "up": rows.get(k, (0, 0))[1]}
        for k in months]}


def fmt(n):
    n = float(n)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.2f} {u}"
        n /= 1024


def short_rate(bps):
    for u in ("B", "K", "M", "G"):
        if bps < 1024 or u == "G":
            return f"{bps:.0f}{u}" if (u == "B" or bps >= 100) else f"{bps:.1f}{u}"
        bps /= 1024


# --------------------------------------------------------------- web server ---
class Handler(BaseHTTPRequestHandler):
    collector = None

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype):
        b = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        if host not in ("localhost", "127.0.0.1"):
            return self._send(403, "forbidden", "text/plain")
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        col = self.collector
        try:
            if u.path == "/":
                self._send(200, INDEX_HTML, "text/html; charset=utf-8")
            elif u.path == "/api/live":
                self._send(200, json.dumps({
                    "rate_in": col.rate_in, "rate_out": col.rate_out,
                    "history": list(col.live), "status": col.status,
                    "session": col.session}), "application/json")
            elif u.path == "/api/data":
                period = q.get("period", "today")
                app, scope = q.get("app", ""), q.get("scope", "all")
                start, end = q.get("start", ""), q.get("end", "")
                group = q.get("group", "1") != "0"
                db = db_connect()
                try:
                    data = {"label": period_label(period, col.session, start, end),
                            "totals": get_totals(db, period, col.session, app, start, end),
                            "apps": get_apps(db, period, col.session, 500, start, end),
                            "remotes": get_remotes(db, period, col.session, app,
                                                   scope, start, end, group),
                            "chart": get_chart(db, period, start, end)}
                finally:
                    db.close()
                self._send(200, json.dumps(data), "application/json")
            else:
                self._send(404, "not found", "text/plain")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            self._send(500, json.dumps({"error": str(e)}), "application/json")


def start_server(col):
    Handler.collector = col
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        return False
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return True


# ------------------------------------------------------------------ menu bar ---
def hide_dock_icon():
    """Make this a menu-bar-only app (no Dock icon, no rocket)."""
    try:
        from AppKit import NSApplication, NSApplicationActivationPolicyAccessory
        NSApplication.sharedApplication().setActivationPolicy_(
            NSApplicationActivationPolicyAccessory)
    except Exception:
        pass


def run_menubar(col):
    import rumps

    class NetUsageApp(rumps.App):
        def __init__(self):
            super().__init__("NetUsage", title="NetUsage…", quit_button=None)
            self.db = None
            self.last_db = 0
            self.i_now = rumps.MenuItem("Now: …")
            self.i_sess = rumps.MenuItem("This session: …")
            self.i_today = rumps.MenuItem("Today: …")
            self.i_week = rumps.MenuItem("Last 7 days: …")
            self.i_head = rumps.MenuItem("Top apps today")
            self.slots = [rumps.MenuItem("—") for _ in range(5)]
            self.menu = [self.i_now, None, self.i_sess, self.i_today, self.i_week,
                         None, self.i_head, *self.slots, None,
                         rumps.MenuItem("Open dashboard", callback=self.open_dash),
                         rumps.MenuItem("Quit NetUsage", callback=self.quit)]

        def open_dash(self, _):
            webbrowser.open(URL)

        def quit(self, _):
            col.stop()
            rumps.quit_application()

        @staticmethod
        def line(label, t):
            return f"{label}: ↓ {fmt(t['down'])}   ↑ {fmt(t['up'])}"

        @rumps.timer(INTERVAL)
        def tick(self, _):
            if not getattr(self, "_hidden", False):
                self._hidden = True
                hide_dock_icon()          # again, in case the first call was too early
            if col.status.startswith("error"):
                self.title = "⚠︎ NetUsage"
            elif col.status == "ok":
                self.title = f"↓{short_rate(col.rate_in)} ↑{short_rate(col.rate_out)}"
            self.i_now.title = (f"Now: ↓ {fmt(col.rate_in)}/s   ↑ {fmt(col.rate_out)}/s"
                                if col.status == "ok" else f"Status: {col.status}")
            if time.time() - self.last_db < 10:
                return
            self.last_db = time.time()
            try:
                if self.db is None:
                    self.db = db_connect()
                for item, label, period in ((self.i_sess, "This session", "session"),
                                            (self.i_today, "Today", "today"),
                                            (self.i_week, "Last 7 days", "week")):
                    item.title = self.line(label, get_totals(self.db, period, col.session))
                top = get_apps(self.db, "today", col.session, limit=5)
                for i, slot in enumerate(self.slots):
                    if i < len(top):
                        a = top[i]
                        slot.title = f"{a['app'][:28]}   {fmt(a['down'] + a['up'])}"
                    else:
                        slot.title = "—"
            except Exception:
                pass

    hide_dock_icon()
    NetUsageApp().run()


# ----------------------------------------------------------------- autostart ---
PLIST = os.path.expanduser("~/Library/LaunchAgents/com.netusage.app.plist")


def install_autostart():
    os.makedirs(os.path.dirname(PLIST), exist_ok=True)
    os.makedirs(APP_DIR, exist_ok=True)
    data = {"Label": "com.netusage.app",
            "ProgramArguments": [sys.executable, os.path.abspath(__file__)]
                                + (["--lookup-owner"] if OWNER_LOOKUP else []),
            "RunAtLoad": True, "KeepAlive": False,
            "StandardOutPath": os.path.join(APP_DIR, "netusage.log"),
            "StandardErrorPath": os.path.join(APP_DIR, "netusage.log")}
    with open(PLIST, "wb") as f:
        plistlib.dump(data, f)
    subprocess.run(["launchctl", "unload", PLIST], stderr=subprocess.DEVNULL)
    subprocess.run(["launchctl", "load", "-w", PLIST])
    print("Installed. NetUsage will start at every login (and is starting now).")


def uninstall_autostart():
    subprocess.run(["launchctl", "unload", "-w", PLIST], stderr=subprocess.DEVNULL)
    if os.path.exists(PLIST):
        os.remove(PLIST)
    print("Autostart removed.")


# ------------------------------------------------- run detached from Terminal ---
PIDFILE = os.path.join(APP_DIR, "netusage.pid")


def start_background(a):
    with socket.socket() as s:
        if s.connect_ex(("127.0.0.1", PORT)) == 0:
            print(f"NetUsage is already running: {URL}")
            return
    os.makedirs(APP_DIR, exist_ok=True)
    args = [sys.executable, os.path.abspath(__file__), "run"]
    if a.headless:
        args.append("--headless")
    if a.lookup_owner:
        args.append("--lookup-owner")
    log = open(os.path.join(APP_DIR, "netusage.log"), "a")
    subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                     start_new_session=True)     # not tied to this Terminal
    print(f"NetUsage started in the background. You can close Terminal.\n"
          f"Dashboard: {URL}   Stop it with:  python3 {os.path.basename(__file__)} stop")


def stop_background():
    try:
        pid = int(open(PIDFILE).read().strip())
        os.kill(pid, signal.SIGTERM)
        print("NetUsage stopped.")
    except (OSError, ValueError):
        print("NetUsage doesn't seem to be running (or use Quit in the menu bar).")


# ---------------------------------------------------------------------- main ---
def main():
    ap = argparse.ArgumentParser(description="NetUsage")
    ap.add_argument("cmd", nargs="?", default="run",
                    choices=["run", "start", "stop", "install-autostart", "uninstall-autostart"])
    ap.add_argument("--headless", action="store_true", help="no menu bar item")
    ap.add_argument("--open", action="store_true", help="open the dashboard at start")
    ap.add_argument("--lookup-owner", action="store_true",
                    help="name IPs that have no hostname by asking rdap.org who owns them")
    a = ap.parse_args()
    global OWNER_LOOKUP
    OWNER_LOOKUP = a.lookup_owner
    if a.cmd == "start":
        return start_background(a)
    if a.cmd == "stop":
        return stop_background()
    if a.cmd == "install-autostart":
        return install_autostart()
    if a.cmd == "uninstall-autostart":
        return uninstall_autostart()

    init_db()
    col = Collector()
    if not start_server(col):
        print(f"Port {PORT} is already in use. NetUsage is probably already running: {URL}")
        return
    col.start()
    with open(PIDFILE, "w") as f:
        f.write(str(os.getpid()))
    def _term(*_):
        col.stop()
        try:
            os.remove(PIDFILE)
        except OSError:
            pass
        os._exit(0)
    signal.signal(signal.SIGTERM, _term)
    print(f"Logging to {DB}\nDashboard: {URL}")
    if a.open:
        webbrowser.open(URL)

    if not a.headless:
        try:
            import rumps  # noqa: F401
        except ImportError:
            print("Menu bar needs one package:  pip3 install rumps\n"
                  "Running without it (dashboard only). Ctrl+C to stop.")
            a.headless = True
    try:
        if a.headless:
            while True:
                time.sleep(3600)
        else:
            run_menubar(col)
    except KeyboardInterrupt:
        pass
    finally:
        col.stop()
        try:
            os.remove(PIDFILE)
        except OSError:
            pass


INDEX_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>NetUsage</title>
<style>
:root{
  --bg:#f3f5f8; --panel:#ffffff; --ink:#14181f; --mut:#6a7381; --line:#e2e6ec;
  --down:#2f6df6; --up:#f08a1c; --net:#2f6df6; --loc:#1f9d6b; --oth:#8a93a1;
  --sel:#e9f0ff;
}
@media (prefers-color-scheme:dark){:root{
  --bg:#0d1118; --panel:#151b25; --ink:#e8ecf2; --mut:#8c97a8; --line:#242d3b;
  --down:#5b8cff; --up:#ffa13d; --net:#5b8cff; --loc:#3cc790; --oth:#8c97a8;
  --sel:#1c2a47;
}}
*{box-sizing:border-box}
[hidden]{display:none!important}
body{margin:0;background:var(--bg);color:var(--ink);
  font:14px/1.45 -apple-system,BlinkMacSystemFont,"Helvetica Neue",sans-serif}
.num{font-variant-numeric:tabular-nums;font-family:ui-monospace,"SF Mono",Menlo,monospace}
main{max-width:1500px;margin:0 auto;padding:20px 20px 60px}
.top{display:flex;gap:24px;align-items:flex-end;flex-wrap:wrap;margin-bottom:18px}
.rate{display:flex;gap:28px;align-items:baseline}
.rate .v{font-size:38px;font-weight:600;letter-spacing:-.02em}
.rate .u{font-size:14px;color:var(--mut);margin-left:4px}
.rate .d{color:var(--down)} .rate .a{color:var(--up)}
.rate small{display:block;color:var(--mut);font-size:12px;margin-bottom:-4px}
#spark{flex:1;min-width:200px;height:56px}
.status{font-size:12px;color:var(--mut)}
.status.bad{color:#d33}
.controls{display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin-bottom:6px}
.tabs{display:inline-flex;flex-wrap:wrap;background:var(--panel);border:1px solid var(--line);
  border-radius:9px;padding:3px}
.tabs button{border:0;background:none;color:var(--mut);padding:6px 12px;border-radius:7px;
  font:inherit;cursor:pointer}
.tabs button.on{background:var(--ink);color:var(--bg)}
button:focus-visible,th.sort:focus-visible,input:focus-visible{outline:2px solid var(--down)}
.range{display:inline-flex;gap:8px;align-items:center;color:var(--mut)}
input[type=date],input[type=search]{border:1px solid var(--line);background:var(--panel);color:var(--ink);
  border-radius:7px;padding:4px 8px;font:inherit}
input[type=search]{width:140px;background:var(--bg)}
.showing{color:var(--mut);font-size:12.5px;margin:0 0 14px 2px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:16px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.card .k{color:var(--mut);font-size:12.5px;display:flex;align-items:center;gap:6px}
.card .v{font-size:22px;font-weight:600;margin-top:2px}
.sw{width:9px;height:9px;border-radius:50%;display:inline-block}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin-bottom:16px}
.panel h2{font-size:14px;margin:0 0 10px;font-weight:600;display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.panel h2 .sub{color:var(--mut);font-weight:400}
.legend{margin-left:auto;font-weight:400;color:var(--mut);display:flex;gap:12px;font-size:12.5px}
svg#chart{width:100%;height:auto;display:block}
svg#chart text{fill:var(--mut);font-size:11px}
.grid{display:grid;grid-template-columns:minmax(0,1fr);gap:16px}
@media(min-width:1400px){.grid{grid-template-columns:minmax(0,1fr) minmax(0,1fr)}}
.scroll{max-height:560px;overflow:auto}
table{width:100%;border-collapse:collapse}
th{font-weight:500;color:var(--mut);text-align:right;padding:6px 8px;position:sticky;top:0;background:var(--panel);
  border-bottom:1px solid var(--line);font-size:12.5px;white-space:nowrap}
th.sort{cursor:pointer;user-select:none} th.sort:hover{color:var(--ink)} th.sort.on{color:var(--ink)}
th:first-child,td:first-child{text-align:left}
td{padding:6px 8px;text-align:right;border-bottom:1px solid var(--line);white-space:nowrap}
.rt th:nth-child(2),.rt td:nth-child(2){text-align:left}
tr.row{cursor:pointer} tr.row:hover td{background:var(--sel)} tr.sel td{background:var(--sel)}
td.name{position:relative;max-width:260px;overflow:hidden;text-overflow:ellipsis}
td.name .bar{position:absolute;left:0;top:3px;bottom:3px;background:var(--down);opacity:.13;border-radius:3px}
td.name span{position:relative}
td.name small{display:block;color:var(--mut);position:relative;overflow:hidden;text-overflow:ellipsis;font-size:12px}
.badge{font-size:12px;padding:1px 8px;border-radius:10px;border:1px solid currentColor}
.badge.internet{color:var(--net)} .badge.local{color:var(--loc)} .badge.other{color:var(--oth)}
.pills{display:inline-flex;gap:4px;margin-left:auto}
.pills button{border:1px solid var(--line);background:none;color:var(--mut);padding:2px 10px;border-radius:12px;font:inherit;cursor:pointer}
.pills button.on{background:var(--ink);color:var(--bg);border-color:var(--ink)}
.chk{font-weight:400;color:var(--mut);display:inline-flex;gap:5px;align-items:center;cursor:pointer}
.chip{background:var(--sel);border:1px solid var(--line);border-radius:12px;padding:1px 4px 1px 10px;font-weight:400}
.chip button{border:0;background:none;color:var(--mut);cursor:pointer;font-size:15px}
.empty{color:var(--mut);padding:24px 8px;text-align:center}
.more{color:var(--mut);font-size:12.5px;padding:8px 2px 0}
</style></head>
<body><main>
<div class="top">
  <div class="rate num">
    <div><small>Download</small><span class="v d" id="rin">0</span><span class="u" id="uin">B/s</span></div>
    <div><small>Upload</small><span class="v a" id="rout">0</span><span class="u" id="uout">B/s</span></div>
  </div>
  <canvas id="spark" width="600" height="56" title="Last 5 minutes"></canvas>
  <div class="status" id="status">connecting…</div>
</div>

<div class="controls">
  <div class="tabs" id="tabs">
    <button data-p="session">This session</button>
    <button data-p="today" class="on">Today</button>
    <button data-p="yesterday">Yesterday</button>
    <button data-p="week">7 days</button>
    <button data-p="30d">30 days</button>
    <button data-p="month">This month</button>
    <button data-p="all">All time</button>
    <button data-p="custom">Pick dates</button>
  </div>
  <span class="range" id="range" hidden>
    From <input type="date" id="d1" aria-label="From date">
    to <input type="date" id="d2" aria-label="To date">
  </span>
</div>
<p class="showing" id="showing">&nbsp;</p>

<div class="cards">
  <div class="card"><div class="k"><i class="sw" style="background:var(--down)"></i>Downloaded</div><div class="v num" id="c-down">–</div></div>
  <div class="card"><div class="k"><i class="sw" style="background:var(--up)"></i>Uploaded</div><div class="v num" id="c-up">–</div></div>
  <div class="card"><div class="k"><i class="sw" style="background:var(--net)"></i>Internet</div><div class="v num" id="c-net">–</div></div>
  <div class="card"><div class="k"><i class="sw" style="background:var(--loc)"></i>Local network</div><div class="v num" id="c-loc">–</div></div>
  <div class="card" title="Traffic from connections that closed between samples, or sockets with no fixed remote address"><div class="k"><i class="sw" style="background:var(--oth)"></i>Unattributed</div><div class="v num" id="c-oth">–</div></div>
</div>

<section class="panel">
  <h2><span id="chart-title">Activity</span>
    <span class="legend"><span><i class="sw" style="background:var(--down)"></i> Down</span><span><i class="sw" style="background:var(--up)"></i> Up</span></span></h2>
  <svg id="chart" viewBox="0 0 800 170" role="img" aria-label="Usage over time"></svg>
</section>

<div class="grid">
  <section class="panel">
    <h2>Apps <span class="sub">click a name to see where it connects</span></h2>
    <div class="scroll"><table>
      <thead id="ahead"></thead>
      <tbody id="apps"></tbody></table></div>
  </section>
  <section class="panel" id="conn">
    <h2>Connections <span id="chip"></span>
      <label class="chk" title="Combine all the addresses that belong to the same site, e.g. every YouTube server"><input type="checkbox" id="grp" checked> Group by site</label>
      <span class="pills" id="scopes"><button data-s="all" class="on">All</button><button data-s="internet">Internet</button><button data-s="local">Local</button></span>
      <input type="search" id="q" placeholder="Filter…" aria-label="Filter connections">
    </h2>
    <div class="scroll"><table class="rt">
      <thead id="rhead"></thead>
      <tbody id="remotes"></tbody></table></div>
    <div class="more" id="more"></div>
  </section>
</div>
</main>
<script>
const $=s=>document.querySelector(s);
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const css=n=>getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const ymd=d=>d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0');
function fmt(n){n=+n||0;const u=['B','KB','MB','GB','TB'];let i=0;while(n>=1024&&i<4){n/=1024;i++}
  return (i===0?n.toFixed(0):n.toFixed(n>=100?0:2))+' '+u[i]}
const split=n=>fmt(n).split(' ');
const st={period:'today',start:'',end:'',app:'',scope:'all',q:'',group:true,
  sa:{k:'total',d:-1},sr:{k:'total',d:-1}};
const AC=[['app','App'],['total','Total'],['down','Down'],['up','Up'],['internet','Internet'],['local','Local']];
const RC=[['name','Remote'],['scope','Type'],['total','Total'],['down','Down'],['up','Up']];
const TEXTKEYS=['app','name','scope'];
const MAXROWS=400;
let last=null;

function spark(h){
  const c=$('#spark'),x=c.getContext('2d'),W=c.width,H=c.height;x.clearRect(0,0,W,H);
  if(h.length<2)return;
  const max=Math.max(1,...h.map(p=>Math.max(p[1],p[2])));
  const line=(i,col)=>{x.beginPath();h.forEach((p,k)=>{const px=k/(h.length-1)*W,py=H-3-(p[i]/max)*(H-6);
    k?x.lineTo(px,py):x.moveTo(px,py)});x.strokeStyle=col;x.lineWidth=2;x.lineJoin='round';x.stroke()};
  line(1,css('--down'));line(2,css('--up'));
}
async function live(){
  if(document.hidden)return;
  try{
    const d=await (await fetch('/api/live')).json();
    const a=split(d.rate_in),b=split(d.rate_out);
    $('#rin').textContent=a[0];$('#uin').textContent=a[1]+'/s';
    $('#rout').textContent=b[0];$('#uout').textContent=b[1]+'/s';
    spark(d.history);
    const s=$('#status');
    s.textContent=d.status==='ok'?'Logging · session since '+d.session:d.status;
    s.className='status'+(d.status.startsWith('error')?' bad':'');
  }catch(e){$('#status').textContent='Dashboard lost contact with NetUsage';$('#status').className='status bad'}
}
function chart(c){
  $('#chart-title').textContent=c.title;
  const W=800,H=170,pb=22,n=c.buckets.length;
  const max=Math.max(1,...c.buckets.map(b=>b.down+b.up)),bw=(W-8)/n,ph=H-pb-8;
  let s='';
  c.buckets.forEach((b,i)=>{
    const x=4+i*bw+bw*.15,w=bw*.7,hd=b.down/max*ph,hu=b.up/max*ph;
    s+=`<g><title>${esc(b.label)}: down ${fmt(b.down)}, up ${fmt(b.up)}</title>`+
       `<rect x="${x}" y="${H-pb-hd}" width="${w}" height="${hd}" fill="${css('--down')}" rx="2"/>`+
       `<rect x="${x}" y="${H-pb-hd-hu}" width="${w}" height="${hu}" fill="${css('--up')}" rx="2"/>`+
       `<rect x="${x}" y="0" width="${w}" height="${H-pb}" fill="transparent"/></g>`;
    if(n<=14||i%Math.ceil(n/12)===0||i===n-1)
      s+=`<text x="${x+w/2}" y="${H-6}" text-anchor="middle">${esc(b.label)}</text>`;
  });
  $('#chart').innerHTML=s;
}
const label=r=>r.site||r.host||r.remote;
function val(row,k,isApp){
  if(k==='total')return row.down+row.up;
  if(k==='app')return row.app.toLowerCase();
  if(k==='name')return label(row).toLowerCase();
  if(k==='scope')return row.scope;
  return row[k];
}
function sorted(rows,s,isApp){
  return rows.slice().sort((a,b)=>{
    const x=val(a,s.k,isApp),y=val(b,s.k,isApp);
    return (typeof x==='string'?x.localeCompare(y):x-y)*s.d;
  });
}
function head(cols,s){
  return '<tr>'+cols.map(([k,l])=>{
    const on=s.k===k;
    return `<th class="sort ${on?'on':''}" data-k="${k}" tabindex="0" role="button" `+
      `aria-sort="${on?(s.d<0?'descending':'ascending'):'none'}">${l}${on?(s.d<0?' ▼':' ▲'):''}</th>`;
  }).join('')+'</tr>';
}
function render(d){
  last=d;
  $('#showing').textContent='Showing: '+d.label;
  $('#c-down').textContent=fmt(d.totals.down);$('#c-up').textContent=fmt(d.totals.up);
  $('#c-net').textContent=fmt(d.totals.internet);$('#c-loc').textContent=fmt(d.totals.local);
  $('#c-oth').textContent=fmt(d.totals.other);
  chart(d.chart);

  $('#ahead').innerHTML=head(AC,st.sa);
  const apps=sorted(d.apps,st.sa,true);
  const mx=Math.max(1,...d.apps.map(a=>a.down+a.up));
  $('#apps').innerHTML=apps.length?apps.map(a=>
    `<tr class="row ${a.app===st.app?'sel':''}" data-app="${esc(a.app)}">`+
    `<td class="name"><div class="bar" style="width:${(a.down+a.up)/mx*100}%"></div><span>${esc(a.app)}</span></td>`+
    `<td class="num">${fmt(a.down+a.up)}</td><td class="num">${fmt(a.down)}</td><td class="num">${fmt(a.up)}</td>`+
    `<td class="num">${fmt(a.internet)}</td><td class="num">${fmt(a.local)}</td></tr>`).join('')
    :'<tr><td colspan="6" class="empty">No traffic logged for this period.</td></tr>';

  $('#chip').innerHTML=st.app?`<span class="chip">${esc(st.app)} <button id="clr" aria-label="Clear app filter">×</button></span>`:'';
  $('#rhead').innerHTML=head(RC,st.sr);
  const q=st.q.toLowerCase();
  const all=d.remotes.filter(r=>!q||(r.site+' '+r.remote+' '+r.host+' '+r.apps).toLowerCase().includes(q));
  const rem=sorted(all,st.sr,false).slice(0,MAXROWS);
  $('#remotes').innerHTML=rem.length?rem.map(r=>{
    const kind=r.scope==='internet'?'internet':r.scope==='local'?'local':'other';
    const lab=r.scope==='internet'?'internet':r.scope==='local'?'local':'unattributed';
    const main=label(r);
    let sub=r.count>1?r.count+' addresses':[r.host&&r.host!==main?r.host:'',main!==r.remote?r.remote:''].filter(Boolean).join(' · ');
    if(r.apps)sub+=(sub?' · ':'')+r.apps;
    return `<tr><td class="name" title="${esc(r.host?r.host+' – ':'')+esc(r.remote)}"><span>${esc(main)}</span>`+
      `<small>${esc(sub)}</small></td>`+
      `<td><span class="badge ${kind}">${lab}</span></td>`+
      `<td class="num">${fmt(r.down+r.up)}</td><td class="num">${fmt(r.down)}</td><td class="num">${fmt(r.up)}</td></tr>`}).join('')
    :'<tr><td colspan="5" class="empty">No connections match.</td></tr>';
  $('#more').textContent=all.length>MAXROWS?`Showing the top ${MAXROWS} of ${all.length}. Sort or filter to narrow it down.`:'';
}
async function load(){
  if(document.hidden&&last)return;
  if(st.period==='custom'&&(!st.start||!st.end))return;
  try{
    const u=`/api/data?period=${st.period}&start=${st.start}&end=${st.end}&scope=${st.scope}`+
            `&group=${st.group?1:0}&app=${encodeURIComponent(st.app)}`;
    render(await (await fetch(u)).json());
  }catch(e){}
}
function sortClick(e,key){
  const th=e.target.closest('th.sort');if(!th)return;
  const s=st[key],k=th.dataset.k;
  if(s.k===k)s.d=-s.d;else{s.k=k;s.d=TEXTKEYS.includes(k)?1:-1}
  if(last)render(last);
}
$('#tabs').onclick=e=>{
  const b=e.target.closest('button');if(!b)return;
  st.period=b.dataset.p;
  document.querySelectorAll('#tabs button').forEach(x=>x.classList.toggle('on',x===b));
  $('#range').hidden=st.period!=='custom';
  if(st.period==='custom'){
    if(!$('#d1').value){const t=new Date(),w=new Date();w.setDate(t.getDate()-6);
      $('#d1').value=ymd(w);$('#d2').value=ymd(t)}
    st.start=$('#d1').value;st.end=$('#d2').value;
  }
  load();
};
function dates(){
  let a=$('#d1').value,b=$('#d2').value;
  if(a&&b&&a>b){[a,b]=[b,a];$('#d1').value=a;$('#d2').value=b}
  st.start=a;st.end=b;load();
}
$('#d1').onchange=dates;$('#d2').onchange=dates;
$('#d1').max=$('#d2').max=ymd(new Date());
$('#scopes').onclick=e=>{const b=e.target.closest('button');if(!b)return;st.scope=b.dataset.s;
  document.querySelectorAll('#scopes button').forEach(x=>x.classList.toggle('on',x===b));load()};
$('#apps').onclick=e=>{const r=e.target.closest('tr[data-app]');if(!r)return;
  st.app=st.app===r.dataset.app?'':r.dataset.app;load();
  if(st.app&&innerWidth<1400)$('#conn').scrollIntoView({behavior:'smooth',block:'nearest'})};
$('#chip').onclick=e=>{if(e.target.id==='clr'){st.app='';load()}};
$('#q').oninput=e=>{st.q=e.target.value;if(last)render(last)};
$('#grp').onchange=e=>{st.group=e.target.checked;load()};
$('#ahead').onclick=e=>sortClick(e,'sa');
$('#rhead').onclick=e=>sortClick(e,'sr');
for(const id of ['ahead','rhead'])$('#'+id).onkeydown=e=>{
  if(e.key==='Enter'||e.key===' '){e.preventDefault();sortClick(e,id==='ahead'?'sa':'sr')}};
live();load();setInterval(live,2000);setInterval(load,5000);
</script></body></html>
"""

if __name__ == "__main__":
    main()