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
import argparse, collections, ipaddress, json, os, plistlib, pty, re, socket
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


# ----------------------------------------------------------------- queries ---
def period_clause(period, session):
    today = datetime.now().date()
    if period == "session":
        return "session=?", [session]
    if period == "today":
        return "day=?", [str(today)]
    if period == "week":
        return "day>=?", [str(today - timedelta(days=6))]
    if period == "month":
        return "day>=?", [today.strftime("%Y-%m-01")]
    return "1=1", []


def get_totals(db, period, session, app=""):
    clause, params = period_clause(period, session)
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


def get_apps(db, period, session, limit=200):
    clause, params = period_clause(period, session)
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


def get_remotes(db, period, session, app, scope, limit=300):
    clause, params = period_clause(period, session)
    where, params = clause + " AND scope!='loopback'", list(params)
    if app:
        where += " AND app=?"
        params.append(app)
    if scope in ("internet", "local"):
        where += " AND scope=?"
        params.append(scope)
    out = []
    for remote, sc, i, o, apps, host in db.execute(f"""
        SELECT u.remote, u.scope, SUM(u.bin), SUM(u.bout),
               GROUP_CONCAT(DISTINCT u.app), COALESCE(n.host,'')
        FROM usage u LEFT JOIN names n ON n.ip=u.remote
        WHERE {where} GROUP BY u.remote, u.scope
        ORDER BY SUM(u.bin+u.bout) DESC LIMIT ?""", params + [limit]):
        out.append({"remote": remote, "scope": sc, "down": i, "up": o,
                    "apps": apps or "", "host": host})
    return out


def get_chart(db, period):
    now = datetime.now()
    buckets = []
    if period in ("session", "today"):
        keys = [(now - timedelta(hours=h)).strftime("%Y-%m-%d %H") for h in range(23, -1, -1)]
        rows = {r[0]: (r[1], r[2]) for r in db.execute(
            "SELECT hour, bin, bout FROM hourly WHERE hour>=?", (keys[0],))}
        for k in keys:
            d, u = rows.get(k, (0, 0))
            buckets.append({"label": k[-2:] + ":00", "down": d, "up": u})
        title = "Last 24 hours, by hour"
    else:
        n = {"week": 7, "month": now.day}.get(period, 30)
        today = now.date()
        keys = [(today - timedelta(days=d)).isoformat() for d in range(n - 1, -1, -1)]
        rows = {r[0]: (r[1], r[2]) for r in db.execute(
            """SELECT day, SUM(bin), SUM(bout) FROM usage
               WHERE day>=? AND scope!='loopback' GROUP BY day""", (keys[0],))}
        for k in keys:
            d, u = rows.get(k, (0, 0))
            buckets.append({"label": k[5:], "down": d, "up": u})
        title = f"Last {n} days, by day"
    return {"title": title, "buckets": buckets}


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
                db = db_connect()
                try:
                    data = {"totals": get_totals(db, period, col.session, app),
                            "apps": get_apps(db, period, col.session),
                            "remotes": get_remotes(db, period, col.session, app, scope),
                            "chart": get_chart(db, period)}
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

    NetUsageApp().run()


# ----------------------------------------------------------------- autostart ---
PLIST = os.path.expanduser("~/Library/LaunchAgents/com.netusage.app.plist")


def install_autostart():
    os.makedirs(os.path.dirname(PLIST), exist_ok=True)
    os.makedirs(APP_DIR, exist_ok=True)
    data = {"Label": "com.netusage.app",
            "ProgramArguments": [sys.executable, os.path.abspath(__file__)],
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


# ---------------------------------------------------------------------- main ---
def main():
    ap = argparse.ArgumentParser(description="NetUsage")
    ap.add_argument("cmd", nargs="?", default="run",
                    choices=["run", "install-autostart", "uninstall-autostart"])
    ap.add_argument("--headless", action="store_true", help="no menu bar item")
    ap.add_argument("--open", action="store_true", help="open the dashboard at start")
    a = ap.parse_args()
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
body{margin:0;background:var(--bg);color:var(--ink);
  font:14px/1.45 -apple-system,BlinkMacSystemFont,"Helvetica Neue",sans-serif}
.num{font-variant-numeric:tabular-nums;font-family:ui-monospace,"SF Mono",Menlo,monospace}
main{max-width:1180px;margin:0 auto;padding:20px 20px 60px}
.top{display:flex;gap:24px;align-items:flex-end;flex-wrap:wrap;margin-bottom:18px}
.rate{display:flex;gap:28px;align-items:baseline}
.rate .v{font-size:38px;font-weight:600;letter-spacing:-.02em}
.rate .u{font-size:14px;color:var(--mut);margin-left:4px}
.rate .d{color:var(--down)} .rate .a{color:var(--up)}
.rate small{display:block;color:var(--mut);font-size:12px;margin-bottom:-4px}
#spark{flex:1;min-width:200px;height:56px}
.status{font-size:12px;color:var(--mut)}
.status.bad{color:#d33}
.tabs{display:inline-flex;background:var(--panel);border:1px solid var(--line);
  border-radius:9px;padding:3px;margin-bottom:16px}
.tabs button{border:0;background:none;color:var(--mut);padding:6px 14px;border-radius:7px;
  font:inherit;cursor:pointer}
.tabs button.on{background:var(--ink);color:var(--bg)}
.tabs button:focus-visible,.pills button:focus-visible{outline:2px solid var(--down)}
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
.grid{display:grid;grid-template-columns:minmax(0,5fr) minmax(0,6fr);gap:16px}
@media(max-width:900px){.grid{grid-template-columns:1fr}}
.scroll{max-height:520px;overflow:auto}
table{width:100%;border-collapse:collapse}
th{font-weight:500;color:var(--mut);text-align:right;padding:6px 8px;position:sticky;top:0;background:var(--panel);
  border-bottom:1px solid var(--line);font-size:12.5px;white-space:nowrap}
th:first-child,td:first-child{text-align:left}
td{padding:6px 8px;text-align:right;border-bottom:1px solid var(--line);white-space:nowrap}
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
input[type=search]{border:1px solid var(--line);background:var(--bg);color:var(--ink);border-radius:7px;padding:4px 9px;font:inherit;width:150px}
.chip{background:var(--sel);border:1px solid var(--line);border-radius:12px;padding:1px 4px 1px 10px;font-weight:400}
.chip button{border:0;background:none;color:var(--mut);cursor:pointer;font-size:15px}
.empty{color:var(--mut);padding:24px 8px;text-align:center}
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

<div class="tabs" id="tabs">
  <button data-p="session">This session</button><button data-p="today" class="on">Today</button>
  <button data-p="week">7 days</button><button data-p="month">This month</button><button data-p="all">All time</button>
</div>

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
    <h2>Apps <span class="sub">click one to see where it connects</span></h2>
    <div class="scroll"><table>
      <thead><tr><th>App</th><th>Down</th><th>Up</th><th>Internet</th><th>Local</th></tr></thead>
      <tbody id="apps"></tbody></table></div>
  </section>
  <section class="panel">
    <h2>Connections <span id="chip"></span>
      <span class="pills" id="scopes"><button data-s="all" class="on">All</button><button data-s="internet">Internet</button><button data-s="local">Local</button></span>
      <input type="search" id="q" placeholder="Filter…" aria-label="Filter connections">
    </h2>
    <div class="scroll"><table>
      <thead><tr><th>Remote</th><th>Type</th><th>Down</th><th>Up</th></tr></thead>
      <tbody id="remotes"></tbody></table></div>
  </section>
</div>
</main>
<script>
const $=s=>document.querySelector(s);
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const css=n=>getComputedStyle(document.documentElement).getPropertyValue(n).trim();
function fmt(n){n=+n||0;const u=['B','KB','MB','GB','TB'];let i=0;while(n>=1024&&i<4){n/=1024;i++}
  return (i===0?n.toFixed(0):n.toFixed(n>=100?0:2))+' '+u[i]}
function split(n){const s=fmt(n).split(' ');return s}
const st={period:'today',app:'',scope:'all',q:''};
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
function render(d){
  last=d;
  $('#c-down').textContent=fmt(d.totals.down);$('#c-up').textContent=fmt(d.totals.up);
  $('#c-net').textContent=fmt(d.totals.internet);$('#c-loc').textContent=fmt(d.totals.local);
  $('#c-oth').textContent=fmt(d.totals.other);
  chart(d.chart);
  const mx=Math.max(1,...d.apps.map(a=>a.down+a.up));
  $('#apps').innerHTML=d.apps.length?d.apps.map(a=>
    `<tr class="row ${a.app===st.app?'sel':''}" data-app="${esc(a.app)}">`+
    `<td class="name"><div class="bar" style="width:${(a.down+a.up)/mx*100}%"></div><span>${esc(a.app)}</span></td>`+
    `<td class="num">${fmt(a.down)}</td><td class="num">${fmt(a.up)}</td>`+
    `<td class="num">${fmt(a.internet)}</td><td class="num">${fmt(a.local)}</td></tr>`).join('')
    :'<tr><td colspan="5" class="empty">No traffic logged for this period yet. Numbers appear a few seconds after NetUsage starts.</td></tr>';
  $('#chip').innerHTML=st.app?`<span class="chip">${esc(st.app)} <button id="clr" aria-label="Clear app filter">×</button></span>`:'';
  const q=st.q.toLowerCase();
  const rem=d.remotes.filter(r=>!q||(r.remote+' '+r.host+' '+r.apps).toLowerCase().includes(q));
  $('#remotes').innerHTML=rem.length?rem.map(r=>{
    const kind=r.scope==='internet'?'internet':r.scope==='local'?'local':'other';
    const label=r.scope==='internet'?'internet':r.scope==='local'?'local':'unattributed';
    return `<tr><td class="name" title="${esc(r.remote)}"><span>${esc(r.host||r.remote)}</span>`+
      `<small>${r.host?esc(r.remote)+' · ':''}${esc(r.apps)}</small></td>`+
      `<td><span class="badge ${kind}">${label}</span></td>`+
      `<td class="num">${fmt(r.down)}</td><td class="num">${fmt(r.up)}</td></tr>`}).join('')
    :'<tr><td colspan="4" class="empty">No connections match.</td></tr>';
}
async function load(){
  if(document.hidden&&last)return;
  try{
    const u=`/api/data?period=${st.period}&scope=${st.scope}&app=${encodeURIComponent(st.app)}`;
    render(await (await fetch(u)).json());
  }catch(e){}
}
$('#tabs').onclick=e=>{const b=e.target.closest('button');if(!b)return;st.period=b.dataset.p;
  document.querySelectorAll('#tabs button').forEach(x=>x.classList.toggle('on',x===b));load()};
$('#scopes').onclick=e=>{const b=e.target.closest('button');if(!b)return;st.scope=b.dataset.s;
  document.querySelectorAll('#scopes button').forEach(x=>x.classList.toggle('on',x===b));load()};
$('#apps').onclick=e=>{const r=e.target.closest('tr[data-app]');if(!r)return;
  st.app=st.app===r.dataset.app?'':r.dataset.app;load()};
$('#chip').onclick=e=>{if(e.target.id==='clr'){st.app='';load()}};
$('#q').oninput=e=>{st.q=e.target.value;if(last)render(last)};
live();load();setInterval(live,2000);setInterval(load,5000);
</script></body></html>
"""

if __name__ == "__main__":
    main()