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
import argparse, shlex, shutil, signal, ssl, collections, ipaddress, json, os, plistlib, pty, re, socket
import sqlite3, subprocess, sys, threading, time, webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

APP_DIR = os.path.expanduser("~/NetUsage")
DB = os.path.join(APP_DIR, "usage.db")
ICON_DIR = os.path.join(APP_DIR, "icons")
INTERVAL = 2          # seconds between samples
PORT = 8765
DETAIL_DAYS = 30      # how long per-hour app/connection detail is kept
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
        create_tables(c)
    finally:
        c.close()


def create_tables(c):
    c.execute("""CREATE TABLE IF NOT EXISTS usage(
        day TEXT, session TEXT, app TEXT, remote TEXT, scope TEXT,
        bin INTEGER, bout INTEGER,
        PRIMARY KEY(day, session, app, remote, scope))""")
    c.execute("CREATE INDEX IF NOT EXISTS usage_session ON usage(session)")
    c.execute("CREATE TABLE IF NOT EXISTS names(ip TEXT PRIMARY KEY, host TEXT)")
    c.execute("""CREATE TABLE IF NOT EXISTS hourly(
        hour TEXT PRIMARY KEY, bin INTEGER, bout INTEGER)""")
    c.execute("CREATE TABLE IF NOT EXISTS owners(ip TEXT PRIMARY KEY, owner TEXT)")
    c.execute("""CREATE TABLE IF NOT EXISTS hourly_detail(
        hour TEXT, app TEXT, remote TEXT, scope TEXT, bin INTEGER, bout INTEGER,
        PRIMARY KEY(hour, app, remote, scope))""")
    c.commit()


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


# ---------------------------------------------------------------- settings ---
SETTINGS_FILE = os.path.join(APP_DIR, "settings.json")
BACKUP_DIR = os.path.join(APP_DIR, "backups")
DEFAULTS = {"interval": 2, "appearance": "system", "notifications": False,
            "notify_daily_gb": 10.0, "retention_days": 0, "favicons": True,
            "lookup_owner": False}
CHOICES = {"interval": (1, 2, 5, 10), "appearance": ("system", "light", "dark"),
           "retention_days": (0, 30, 90, 180, 365)}
SETTINGS = dict(DEFAULTS)
_settings_lock = threading.Lock()


def clean_setting(key, v):
    """Validate one setting value; raises ValueError if it isn't acceptable."""
    if key not in DEFAULTS:
        raise ValueError(f"unknown setting: {key}")
    if key in ("notifications", "favicons", "lookup_owner"):
        if not isinstance(v, bool):
            raise ValueError(f"{key} must be on or off")
        return v
    if isinstance(v, bool):
        raise ValueError(f"invalid value for {key}")
    if key == "appearance":
        if v not in CHOICES[key]:
            raise ValueError("appearance must be system, light or dark")
        return v
    if key == "notify_daily_gb":
        try:
            v = float(v)
        except (TypeError, ValueError):
            raise ValueError("the daily limit must be a number")
        if not 0.1 <= v <= 100000:
            raise ValueError("the daily limit must be between 0.1 and 100000 GB")
        return round(v, 1)
    try:
        v = int(v)
    except (TypeError, ValueError):
        raise ValueError(f"invalid value for {key}")
    if v not in CHOICES[key]:
        raise ValueError(f"{key} must be one of {list(CHOICES[key])}")
    return v


def apply_settings():
    global OWNER_LOOKUP, FAVICONS
    OWNER_LOOKUP = bool(SETTINGS["lookup_owner"])
    FAVICONS = bool(SETTINGS["favicons"])


def load_settings():
    try:
        with open(SETTINGS_FILE) as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    for k in DEFAULTS:
        if k in data:
            try:
                SETTINGS[k] = clean_setting(k, data[k])
            except ValueError:
                pass
    apply_settings()


def save_settings():
    os.makedirs(APP_DIR, exist_ok=True)
    tmp = SETTINGS_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(SETTINGS, f, indent=2)
    os.replace(tmp, SETTINGS_FILE)


def update_settings(patch, col):
    """Validate everything first, then apply, so a bad value changes nothing."""
    clean = {k: clean_setting(k, v) for k, v in patch.items()}
    with _settings_lock:
        changed = {k for k, v in clean.items() if SETTINGS.get(k) != v}
        SETTINGS.update(clean)
        save_settings()
        apply_settings()
    if "interval" in changed:
        col.restart_sampler()
    if "retention_days" in changed:
        col._pruned = 0                          # tidy up on the next sample
    if changed & {"notifications", "notify_daily_gb"}:
        col._notified_day = None
    return changed


# ------------------------------------------------------- backups and reset ---
BACKUP_RE = re.compile(r"^usage-\d{8}-\d{6}(?:-[a-z-]{1,20})?\.db$")
KEEP_BACKUPS = 15


def make_backup(tag=""):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    name = f"usage-{datetime.now():%Y%m%d-%H%M%S}" + (f"-{tag}" if tag else "") + ".db"
    src, dst = db_connect(), sqlite3.connect(os.path.join(BACKUP_DIR, name))
    try:
        src.backup(dst)                          # safe while NetUsage is writing
    finally:
        dst.close()
        src.close()
    old = sorted((n for n in os.listdir(BACKUP_DIR) if BACKUP_RE.match(n)), reverse=True)
    for n in old[KEEP_BACKUPS:]:
        try:
            os.remove(os.path.join(BACKUP_DIR, n))
        except OSError:
            pass
    return name


def list_backups():
    out = []
    try:
        names = sorted((n for n in os.listdir(BACKUP_DIR) if BACKUP_RE.match(n)), reverse=True)
    except OSError:
        return out
    for n in names:
        try:
            out.append({"name": n, "size": os.path.getsize(os.path.join(BACKUP_DIR, n))})
        except OSError:
            pass
    return out


def reset_data():
    """Delete all logged usage. A backup is taken first so it can be undone."""
    name = make_backup("pre-reset")
    try:                      # automatic repairs must never bring older data back
        with open(RESET_MARK, "w") as f:
            f.write(name[6:21])
    except OSError:
        pass
    db = db_connect()
    try:
        with db:
            for t in ("usage", "hourly", "hourly_detail"):
                db.execute(f"DELETE FROM {t}")
    finally:
        db.close()
    try:                                         # give the disk space back
        v = db_connect()
        v.isolation_level = None
        v.execute("VACUUM")
        v.close()
    except Exception:
        pass
    return name


def send_notification(title, message):
    def q(t):
        return t.replace("\\", "\\\\").replace('"', '\\"')
    try:
        r = subprocess.run(["osascript", "-e",
                            f'display notification "{q(message)}" with title "{q(title)}"'],
                           capture_output=True, timeout=10)
        return r.returncode == 0
    except Exception:
        return False


def settings_payload():
    try:
        size = os.path.getsize(DB)
    except OSError:
        size = 0
    return {"settings": dict(SETTINGS), "launch_at_login": os.path.exists(PLIST),
            "db": {"path": DB, "size": size}, "backups": list_backups(),
            "backup_dir": BACKUP_DIR}


# --------------------------------------------------- recovery and restore ---
DB_EPOCH = 0                       # goes up whenever the database file is replaced
_repair_lock = threading.Lock()
NOTICE_FILE = os.path.join(APP_DIR, "notice.json")
DB_TABLES = ("usage", "hourly", "hourly_detail", "names", "owners")
RESET_MARK = os.path.join(APP_DIR, "last_reset")
PLAIN_BACKUP_RE = re.compile(r"^usage-\d{8}-\d{6}\.db$")      # not pre-reset / pre-restore


def ro_connect(path):
    from urllib.parse import quote
    return sqlite3.connect("file:" + quote(path) + "?mode=ro", uri=True, timeout=10)


def db_is_healthy(path=None, full=False):
    """(ok, details). full=True is the slow, thorough check."""
    try:
        c = ro_connect(path or DB)
        try:
            rows = c.execute("PRAGMA integrity_check" if full else "PRAGMA quick_check").fetchall()
        finally:
            c.close()
        return (len(rows) == 1 and rows[0][0] == "ok"), [str(r[0]) for r in rows[:5]]
    except sqlite3.Error as e:
        return False, [str(e)]


def has_usage_table(path):
    try:
        c = ro_connect(path)
        try:
            c.execute("SELECT 1 FROM usage LIMIT 1").fetchall()
        finally:
            c.close()
        return True
    except sqlite3.Error:
        return False


def looks_corrupt(e):
    m = str(e).lower()
    return any(w in m for w in ("malformed", "not a database", "corrupt", "disk image"))


def salvage(src_path, dst):
    """Copy every row that can still be read from src_path into the open database dst.
    Returns how many rows were actually added."""
    try:
        old = ro_connect(src_path)
    except sqlite3.Error:
        return 0
    start = dst.total_changes
    try:
        for t in DB_TABLES:
            try:
                ph = ",".join("?" * len(old.execute(f"SELECT * FROM {t} LIMIT 0").description))
            except sqlite3.Error:
                continue                         # table missing or unreadable
            sql = f"INSERT OR IGNORE INTO {t} VALUES({ph})"
            hit_error = False
            cur = old.execute(f"SELECT * FROM {t}")
            while True:                          # pass 1: read straight through
                try:
                    rows = cur.fetchmany(2000)
                except sqlite3.Error:
                    hit_error = True
                    break
                if not rows:
                    break
                dst.executemany(sql, rows)
            if hit_error:                        # pass 2: skip over damaged pages
                try:
                    lo, hi = old.execute(f"SELECT MIN(rowid), MAX(rowid) FROM {t}").fetchone()
                except sqlite3.Error:
                    lo = hi = None
                if lo is not None:
                    step = max(50, (hi - lo) // 300000 + 1)
                    r = lo
                    while r <= hi:
                        try:
                            rows = old.execute(f"SELECT * FROM {t} WHERE rowid>=? AND rowid<?",
                                               (r, r + step)).fetchall()
                        except sqlite3.Error:
                            rows = []            # this slice is damaged: skip it
                        if rows:
                            dst.executemany(sql, rows)
                        r += step
            dst.commit()
    finally:
        old.close()
    return dst.total_changes - start


def write_notice(text):
    try:
        with open(NOTICE_FILE, "w") as f:
            json.dump({"text": text, "time": datetime.now().isoformat(timespec="seconds")}, f)
    except OSError:
        pass


def read_notice():
    try:
        with open(NOTICE_FILE) as f:
            return json.load(f).get("text", "")
    except (OSError, ValueError):
        return ""


def clear_notice():
    try:
        os.remove(NOTICE_FILE)
    except OSError:
        pass


def _set_aside(stamp):
    """Move the current database (and any side files) out of the way."""
    bad = f"{DB}.damaged-{stamp}"
    moved = False
    for suf in ("", "-wal", "-shm", "-journal"):
        if os.path.exists(DB + suf):
            os.replace(DB + suf, bad + suf)
            moved = moved or suf == ""
    old = sorted((os.path.join(APP_DIR, n) for n in os.listdir(APP_DIR)
                  if re.match(r"^usage\.db\.damaged-\d{8}-\d{6}$", n)), reverse=True)
    for n in old[3:]:                            # keep the three most recent
        try:
            os.remove(n)
        except OSError:
            pass
    return bad, moved


def recover_database(reason=""):
    """Rebuild a damaged database: salvage what is readable, then merge the newest good backup."""
    global DB_EPOCH
    with _repair_lock:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        bad, moved = _set_aside(stamp)
        new = sqlite3.connect(DB, timeout=30)
        try:
            create_tables(new)
            new.commit()
            try:
                got = salvage(bad, new) if moved else 0
            except Exception:
                got = 0
            used, from_backup = None, 0
            try:
                with open(RESET_MARK) as f:
                    reset_stamp = f.read().strip()
            except OSError:
                reset_stamp = ""
            for b in list_backups():             # newest first
                if not PLAIN_BACKUP_RE.match(b["name"]):
                    continue                     # skip pre-reset / pre-restore copies
                if reset_stamp and b["name"][6:21] <= reset_stamp:
                    continue                     # older than your last reset: leave it out
                bp = os.path.join(BACKUP_DIR, b["name"])
                if db_is_healthy(bp)[0] and has_usage_table(bp):
                    try:
                        from_backup = salvage(bp, new)
                        used = b["name"]
                    except Exception:
                        pass
                    break
            new.commit()
        finally:
            new.close()
        DB_EPOCH += 1
        msg = (f"The database was damaged and has been repaired. Recovered {got} records "
               f"from the damaged file" + (f" and {from_backup} from backup {used}" if used else "")
               + f". The damaged original was kept as {os.path.basename(bad)} in ~/NetUsage.")
        write_notice(msg)
        print(msg, flush=True)
        return {"salvaged": got, "from_backup": from_backup, "backup": used,
                "kept": os.path.basename(bad), "message": msg}


def check_live_db():
    """Thorough check of the live database, done on a copy so logging isn't blocked."""
    os.makedirs(BACKUP_DIR, exist_ok=True)
    tmp = os.path.join(BACKUP_DIR, ".check.tmp")
    try:
        src, dst = db_connect(), sqlite3.connect(tmp)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
    except sqlite3.Error as e:
        return False, [f"Could not read the database: {e}"]
    try:
        return db_is_healthy(tmp, full=True)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def restore_backup(name):
    """Replace the current data with a backup. The current data is backed up first."""
    global DB_EPOCH
    if not isinstance(name, str) or not BACKUP_RE.match(name):
        raise ValueError("that is not a backup file")
    path = os.path.join(BACKUP_DIR, name)
    if not os.path.isfile(path):
        raise ValueError("backup not found")
    ok, detail = db_is_healthy(path, full=True)
    if not ok or not has_usage_table(path):
        raise ValueError("this backup is damaged or is not a NetUsage database")
    live_ok = db_is_healthy()[0]
    safety = None
    if live_ok:                                  # a damaged file is kept aside instead
        try:
            safety = make_backup("pre-restore")
        except sqlite3.Error:
            safety = None
    if live_ok:
        src, dst = sqlite3.connect(path), db_connect()
        try:
            src.backup(dst)                      # in place, while logging continues
        finally:
            src.close()
            dst.close()
    else:                                        # damaged: swap the file instead
        with _repair_lock:
            _set_aside(datetime.now().strftime("%Y%m%d-%H%M%S"))
            src, dst = sqlite3.connect(path), sqlite3.connect(DB)
            try:
                src.backup(dst)
            finally:
                src.close()
                dst.close()
            DB_EPOCH += 1
    init_db()                                    # older backups may lack newer tables
    return safety


def compact_db():
    c = sqlite3.connect(DB, timeout=30)
    c.isolation_level = None
    try:
        c.execute("VACUUM")
    finally:
        c.close()
    return os.path.getsize(DB)


# --------------------------------------------------------------- collector ---
class Collector:
    def __init__(self):
        self.session = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.live = collections.deque(maxlen=150)     # (unix time, in/s, out/s)
        self.rate_in = 0.0
        self.rate_out = 0.0
        self.status = "starting"
        self._pruned = 0
        self._epoch = DB_EPOCH
        self._health_checked = time.time()
        self._needs_recovery = False
        self.interval = INTERVAL
        self._planned = False                         # True while we restart nettop on purpose
        self._last_notify_check = 0
        self._notified_day = None
        self.live_apps = []                           # [(app, down/s, up/s)] right now
        self.proc = None
        self.stop_flag = threading.Event()

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()
        threading.Thread(target=self._resolver, daemon=True).start()
        threading.Thread(target=self._owner_loop, daemon=True).start()

    def restart_sampler(self):
        """Restart nettop so a new sampling interval takes effect right away."""
        self._planned = True
        try:
            if self.proc:
                self.proc.terminate()
        except Exception:
            pass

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
            except sqlite3.DatabaseError as e:
                if looks_corrupt(e) or self._needs_recovery:
                    self.status = "error: the database is damaged, repairing it"
                    try:
                        db.close()
                    except Exception:
                        pass
                    try:
                        recover_database(str(e))
                        self._needs_recovery = False
                    except Exception as e2:
                        self.status = f"error: could not repair the database: {e2}"
                    db = db_connect()
                    self._epoch = DB_EPOCH
                else:
                    self.status = f"error: {e}"
            except Exception as e:
                self.status = f"error: {e}"
            if self.stop_flag.wait(0.3 if self._planned else 3):
                break
            self._planned = False

    def _run_once(self, db):
        self.interval = int(SETTINGS["interval"])
        cmd = ["nettop", "-L", "0", "-s", str(self.interval), "-d", "-x", "-n",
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
                            if self._epoch != DB_EPOCH:      # the database file was replaced
                                db.close()
                                db = db_connect()
                                self._epoch = DB_EPOCH
                            if time.time() - self._health_checked > 6 * 3600:
                                self._health_checked = time.time()
                                if not db_is_healthy()[0]:
                                    self._needs_recovery = True
                            if self._needs_recovery:
                                raise sqlite3.DatabaseError("health check failed")
                            try:
                                self._process(rows, i_in, i_out, db)
                            except sqlite3.OperationalError as e:
                                if looks_corrupt(e):
                                    raise
                                self.status = f"error: {e}"  # e.g. locked: skip this sample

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

        if not self.stop_flag.is_set() and not self._planned:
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
                db.execute("""INSERT INTO hourly_detail VALUES(?,?,?,?,?,?)
                    ON CONFLICT(hour,app,remote,scope)
                    DO UPDATE SET bin=bin+excluded.bin, bout=bout+excluded.bout""",
                    (hour, app, remote, scope, i, o)
                )
            if time.time() - self._pruned > 6 * 3600:      # tidy old hourly detail
                self._pruned = time.time()
                ret = int(SETTINGS["retention_days"])
                keep = DETAIL_DAYS if not ret else min(DETAIL_DAYS, ret)
                cutoff = (now - timedelta(days=keep)).strftime("%Y-%m-%d %H")
                db.execute("DELETE FROM hourly_detail WHERE hour < ?", (cutoff,))
                if ret:                                  # "keep history for N days"
                    cd = (now - timedelta(days=ret)).strftime("%Y-%m-%d")
                    db.execute("DELETE FROM usage WHERE day < ?", (cd,))
                    db.execute("DELETE FROM hourly WHERE hour < ?", (cd,))

            if t_in or t_out:
                db.execute("""INSERT INTO hourly VALUES(?,?,?)
                    ON CONFLICT(hour) DO UPDATE SET
                    bin=bin+excluded.bin, bout=bout+excluded.bout""",
                    (hour, t_in, t_out)
                )

        try:
            self._check_notify(db, day)
        except Exception:
            pass

        per = {}
        for (app, _remote, _scope), (i, o) in agg.items():
            a = per.setdefault(app, [0, 0])
            a[0] += i
            a[1] += o
        self.live_apps = sorted(
            ((app, v[0] / self.interval, v[1] / self.interval) for app, v in per.items() if v[0] + v[1] > 0),
            key=lambda x: -(x[1] + x[2]))[:12]
        self.rate_in = t_in / self.interval
        self.rate_out = t_out / self.interval
        self.live.append((time.time(), self.rate_in, self.rate_out))
        self.status = "ok"

    def _check_notify(self, db, day):
        if (not SETTINGS["notifications"] or self._notified_day == day
                or time.time() - self._last_notify_check < 60):
            return
        self._last_notify_check = time.time()
        limit = SETTINGS["notify_daily_gb"] * 1024 ** 3
        used = db.execute("""SELECT COALESCE(SUM(bin+bout),0) FROM usage
                             WHERE day=? AND scope='internet'""", (day,)).fetchone()[0]
        if used >= limit:
            self._notified_day = day                  # once per day
            send_notification("NetUsage", f"Internet use today has passed "
                              f"{fmt(limit)} ({fmt(used)} so far).")

    # -- hostname lookups in the background -----------------------------------
    def _resolver(self):
        db = db_connect()
        epoch = DB_EPOCH
        ex = ThreadPoolExecutor(max_workers=4)

        def lookup(ip):
            try:
                return socket.gethostbyaddr(ip)[0]
            except Exception:
                return ""

        while not self.stop_flag.wait(8):
            if epoch != DB_EPOCH:
                try:
                    db.close()
                except Exception:
                    pass
                db = db_connect()
                epoch = DB_EPOCH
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
        epoch = DB_EPOCH
        fail_until = {}
        while not self.stop_flag.wait(8):
            if epoch != DB_EPOCH:
                try:
                    db.close()
                except Exception:
                    pass
                db = db_connect()
                epoch = DB_EPOCH
            if not OWNER_LOOKUP:
                continue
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
FAVICONS = True        # cleared by --no-favicons


def https_context():
    """TLS context for outgoing requests. Uses certifi's certificates if installed."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


_warned = set()


def warn_once(key, msg):
    if key not in _warned:
        _warned.add(key)
        print(msg, flush=True)


def rdap_owner(ip):
    """Ask the public RDAP service who owns an IP block (org name or netname)."""
    import urllib.request
    req = urllib.request.Request(
        "https://rdap.org/ip/" + ip,
        headers={"Accept": "application/rdap+json", "User-Agent": "NetUsage/1.0"})
    with urllib.request.urlopen(req, timeout=6, context=https_context()) as r:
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


# Which domain's favicon to use for each friendly name above.
NAME_DOMAIN = {
    "YouTube": "youtube.com", "Google": "google.com",
    "Google (can include YouTube)": "google.com", "Google Ads": "google.com",
    "Google Analytics": "analytics.google.com",
    "Facebook / Instagram": "facebook.com", "Facebook": "facebook.com",
    "Instagram": "instagram.com", "WhatsApp": "whatsapp.com", "Netflix": "netflix.com",
    "Apple": "apple.com", "iCloud": "icloud.com", "Apple (App Store/Music)": "apple.com",
    "Microsoft": "microsoft.com", "Microsoft Azure": "azure.microsoft.com",
    "Microsoft 365": "office.com", "OneDrive": "onedrive.com", "Skype": "skype.com",
    "LinkedIn": "linkedin.com", "Bing": "bing.com", "Amazon AWS": "aws.amazon.com",
    "Amazon CloudFront": "aws.amazon.com", "Amazon": "amazon.com",
    "Prime Video": "primevideo.com", "Cloudflare": "cloudflare.com",
    "Akamai CDN": "akamai.com", "Fastly CDN": "fastly.com", "Spotify": "spotify.com",
    "Discord": "discord.com", "Twitch": "twitch.tv", "TikTok": "tiktok.com",
    "Steam": "steampowered.com", "Zoom": "zoom.us", "Dropbox": "dropbox.com",
    "GitHub": "github.com", "X / Twitter": "x.com", "Reddit": "reddit.com",
    "Snapchat": "snapchat.com", "Telegram": "telegram.org", "Slack": "slack.com",
    "Adobe": "adobe.com", "Epic Games": "epicgames.com", "EA": "ea.com",
    "Riot Games": "riotgames.com", "PlayStation": "playstation.com", "Xbox": "xbox.com",
    "Nintendo": "nintendo.com", "Blizzard": "blizzard.com", "Battle.net": "battle.net",
    "Mozilla": "mozilla.org", "DigitalOcean": "digitalocean.com", "Linode": "linode.com",
    "Hetzner": "hetzner.com", "OVH": "ovhcloud.com", "Wikipedia": "wikipedia.org",
}
DOMAIN_RE = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$")


def site_domain(site, scope):
    """Domain to take a favicon from, or '' (local traffic, bare IPs, org names)."""
    if scope != "internet" or not site:
        return ""
    d = NAME_DOMAIN.get(site)
    if d:
        return d
    low = site.lower()
    return low if DOMAIN_RE.match(low) and not low.endswith(LOCAL_SUFFIXES) else ""


FAVICON_URL = os.environ.get("NETUSAGE_FAVICON_URL",
                             "https://icons.duckduckgo.com/ip3/{domain}.ico")
FAV_DIR = os.path.join(ICON_DIR, "sites")
_fav_sem = threading.Semaphore(4)             # at most 4 downloads at once
_fav_backoff = {}                              # domain -> retry time after a network error
_fav_locks = {}
_fav_guard = threading.Lock()


def image_type(b):
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if b[:4] == b"\x00\x00\x01\x00":
        return "image/x-icon"
    if b[:3] == b"GIF":
        return "image/gif"
    if b[:2] == b"\xff\xd8":
        return "image/jpeg"
    return None


def site_icon(domain):
    """Cached favicon file for a domain (downloaded on first use), or None."""
    import urllib.request, urllib.error
    domain = (domain or "").lower()
    if (not FAVICONS or not DOMAIN_RE.match(domain) or domain.endswith(LOCAL_SUFFIXES)
            or ".." in domain):
        return None
    out = os.path.join(FAV_DIR, domain + ".img")
    none = os.path.join(FAV_DIR, domain + ".none")
    now = time.time()
    try:
        if os.path.exists(out):
            return out
        if os.path.exists(none) and now - os.path.getmtime(none) < 7 * 86400:
            return None                         # known to have no icon: retry weekly
        if _fav_backoff.get(domain, 0) > now:
            return None
        os.makedirs(FAV_DIR, exist_ok=True)
    except OSError:
        return None
    with _fav_guard:
        lock = _fav_locks.setdefault(domain, threading.Lock())
    with lock:
        if os.path.exists(out):
            return out
        with _fav_sem:
            try:
                req = urllib.request.Request(FAVICON_URL.format(domain=domain),
                                             headers={"User-Agent": "NetUsage/1.0"})
                with urllib.request.urlopen(req, timeout=5, context=https_context()) as r:
                    data = r.read(150001)
                if len(data) <= 150000 and image_type(data):
                    tmp = out + ".tmp"
                    with open(tmp, "wb") as f:
                        f.write(data)
                    os.replace(tmp, out)
                    return out
                open(none, "w").close()         # answered, but not an image
            except urllib.error.HTTPError as e:
                if e.code in (404, 410):
                    open(none, "w").close()
                else:
                    _fav_backoff[domain] = now + 600
            except Exception as e:
                if isinstance(e, urllib.error.URLError) and "CERTIFICATE" in str(e).upper():
                    warn_once("cert", "Favicons: HTTPS certificate check failed. "
                              "Try: pip install certifi")
                _fav_backoff[domain] = now + 600    # offline etc.: try again in 10 min
    return None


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
        COALESCE(SUM(CASE WHEN scope='internet' THEN bin END),0),
        COALESCE(SUM(CASE WHEN scope='internet' THEN bout END),0),
        COALESCE(SUM(CASE WHEN scope='local' THEN bin END),0),
        COALESCE(SUM(CASE WHEN scope='local' THEN bout END),0)
        FROM usage WHERE {where}""", params).fetchone()
    down, up, n_in, n_out, l_in, l_out = r
    o_in, o_out = max(0, down - n_in - l_in), max(0, up - n_out - l_out)
    return {"down": down, "up": up,
            "internet": n_in + n_out, "local": l_in + l_out, "other": o_in + o_out,
            "internet_down": n_in, "internet_up": n_out,
            "local_down": l_in, "local_up": l_out,
            "other_down": o_in, "other_up": o_out}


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
    for remote, sc, a_name, i, o, host, owner in db.execute(f"""
        SELECT u.remote, u.scope, u.app, SUM(u.bin), SUM(u.bout),
               COALESCE(n.host,''), COALESCE(w.owner,'')
        FROM usage u
        LEFT JOIN names n ON n.ip=u.remote
        LEFT JOIN owners w ON w.ip=u.remote
        WHERE {where} GROUP BY u.remote, u.scope, u.app
        ORDER BY SUM(u.bin+u.bout) DESC LIMIT 30000""", params):
        site = site_name(host, owner)
        key = (site or remote, sc) if group else (remote, sc)
        it = items.get(key)
        if it is None:
            it = items[key] = {"site": site, "remote": remote, "scope": sc,
                               "down": 0, "up": 0, "host": host,
                               "domain": site_domain(site, sc),
                               "ips": {}, "by_app": {}}
        it["down"] += i
        it["up"] += o
        ip = it["ips"].setdefault(remote, {"remote": remote, "host": host,
                                           "scope": sc, "down": 0, "up": 0})
        ip["down"] += i
        ip["up"] += o
        ba = it["by_app"].setdefault(a_name, [0, 0])
        ba[0] += i
        ba[1] += o
    out = sorted(items.values(), key=lambda r: r["down"] + r["up"], reverse=True)[:limit]
    for r in out:
        ips = sorted(r["ips"].values(), key=lambda x: -(x["down"] + x["up"]))
        r["count"] = len(ips)
        r["ips"] = ips[:50]
        apps = sorted(r["by_app"].items(), key=lambda kv: -(kv[1][0] + kv[1][1]))
        r["apps"] = ", ".join(a for a, _ in apps)
        r["by_app"] = [{"app": a, "down": v[0], "up": v[1]} for a, v in apps[:20]]
    return out


def get_bucket(db, kind, key):
    """Apps and connections behind one chart bar (an hour, a day or a month)."""
    if kind == "hour":
        tbl, cond = "hourly_detail", "hour=?"
    elif kind == "day":
        tbl, cond = "usage", "day=? AND scope!='loopback'"
    elif kind == "month":
        tbl, cond = "usage", "substr(day,1,7)=? AND scope!='loopback'"
    else:
        return {"apps": [], "remotes": []}
    apps = [{"app": a, "down": i, "up": o} for a, i, o in db.execute(
        f"""SELECT app, SUM(bin), SUM(bout) FROM {tbl} WHERE {cond}
            GROUP BY app ORDER BY SUM(bin+bout) DESC LIMIT 15""", (key,))]
    items = {}
    for remote, sc, i, o, host, owner in db.execute(f"""
        SELECT t.remote, t.scope, SUM(t.bin), SUM(t.bout),
               COALESCE(n.host,''), COALESCE(w.owner,'')
        FROM {tbl} t
        LEFT JOIN names n ON n.ip=t.remote
        LEFT JOIN owners w ON w.ip=t.remote
        WHERE {cond} GROUP BY t.remote, t.scope
        ORDER BY SUM(t.bin+t.bout) DESC LIMIT 500""", (key,)):
        site = site_name(host, owner)
        k = (site or remote, sc)
        it = items.get(k)
        if it is None:
            it = items[k] = {"site": site, "remote": remote, "host": host,
                             "scope": sc, "down": 0, "up": 0, "count": 0,
                             "domain": site_domain(site, sc)}
        it["down"] += i
        it["up"] += o
        it["count"] += 1
    remotes = sorted(items.values(), key=lambda r: -(r["down"] + r["up"]))[:15]
    return {"apps": apps, "remotes": remotes}


def _hourly(db, keys, title):
    rows = {r[0]: (r[1], r[2]) for r in db.execute(
        "SELECT hour, bin, bout FROM hourly WHERE hour>=? AND hour<=?",
        (keys[0], keys[-1]))}
    return {"title": title, "kind": "hour", "buckets": [
        {"label": k[-2:] + ":00", "key": k, "full": k + ":00", "down": rows.get(k, (0, 0))[0],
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
        rows = {r[0]: r[1:] for r in db.execute(
            """SELECT day, SUM(bin), SUM(bout),
               SUM(CASE WHEN scope='internet' THEN bin+bout ELSE 0 END),
               SUM(CASE WHEN scope='local' THEN bin+bout ELSE 0 END)
               FROM usage
               WHERE day>=? AND day<=? AND scope!='loopback' GROUP BY day""",
            (keys[0], keys[-1]))}
        cut = 5 if n <= 200 else 2
        return {"title": f"{s} to {e}, by day", "kind": "day", "buckets": [
            {"label": k[cut:], "key": k, "full": k, "down": rows.get(k, (0, 0, 0, 0))[0],
             "up": rows.get(k, (0, 0, 0, 0))[1],
             "internet": rows.get(k, (0, 0, 0, 0))[2],
             "local": rows.get(k, (0, 0, 0, 0))[3]} for k in keys]}
    months, y, m = [], s.year, s.month
    while (y, m) <= (e.year, e.month):
        months.append(f"{y}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    rows = {r[0]: (r[1], r[2]) for r in db.execute(
        """SELECT substr(day,1,7), SUM(bin), SUM(bout) FROM usage
           WHERE day>=? AND day<=? AND scope!='loopback' GROUP BY 1""",
        (str(s), str(e)))}
    return {"title": f"{s} to {e}, by month", "kind": "month", "buckets": [
        {"label": k, "key": k, "down": rows.get(k, (0, 0))[0], "up": rows.get(k, (0, 0))[1]}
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

    def _send(self, code, body, ctype, cache="no-store", extra=None):
        b = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", cache)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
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
                    "notice": read_notice(),
                    "apps": [{"app": a, "down": d, "up": u2} for a, d, u2 in col.live_apps],
                    "session": col.session}), "application/json")
            elif u.path == "/api/settings":
                self._send(200, json.dumps(settings_payload()), "application/json")
            elif u.path.startswith("/backup/"):
                name = unquote(u.path[len("/backup/"):])
                fp = os.path.join(BACKUP_DIR, name)
                if BACKUP_RE.match(name) and os.path.isfile(fp):
                    with open(fp, "rb") as fh:
                        data = fh.read()
                    self._send(200, data, "application/octet-stream",
                               extra={"Content-Disposition": f'attachment; filename="{name}"'})
                else:
                    self._send(404, "not found", "text/plain")
            elif u.path.startswith("/icon/"):
                kind, _, raw = u.path[len("/icon/"):].partition("/")
                name = unquote(raw)
                f = app_icon(name) if kind == "app" else \
                    site_icon(name) if kind == "site" else None
                data = b""
                if f:
                    try:
                        with open(f, "rb") as fh:
                            data = fh.read()
                    except OSError:
                        pass
                typ = image_type(data) if data else None
                if typ:
                    self._send(200, data, typ, "max-age=86400")
                else:
                    self._send(404, b"", "image/png", "max-age=300")
            elif u.path == "/api/bucket":
                db = db_connect()
                try:
                    data = get_bucket(db, q.get("kind", ""), q.get("key", ""))
                finally:
                    db.close()
                self._send(200, json.dumps(data), "application/json")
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


def _post(self):
    """Changes (settings, backup, reset) arrive here. Only this page may call it."""
    host = (self.headers.get("Host") or "").split(":")[0]
    origin = self.headers.get("Origin")
    if (host not in ("localhost", "127.0.0.1") or self.headers.get("X-NetUsage") != "1"
            or (origin and origin not in (f"http://localhost:{PORT}", f"http://127.0.0.1:{PORT}"))):
        return self._send(403, json.dumps({"error": "forbidden"}), "application/json")
    col, path = self.collector, urlparse(self.path).path
    try:
        n = int(self.headers.get("Content-Length") or 0)
        if n > 20000:
            raise ValueError("request too large")
        body = json.loads(self.rfile.read(n) or b"{}")
        if not isinstance(body, dict):
            raise ValueError("expected an object")
        if path == "/api/settings":
            login = body.pop("launch_at_login", None)
            if login is not None and not isinstance(login, bool):
                raise ValueError("launch_at_login must be on or off")
            update_settings(body, col)
            if login is not None:
                set_autostart(login)
            out = settings_payload()
        elif path == "/api/backup":
            out = {"name": make_backup()}
            out.update(settings_payload())
        elif path == "/api/reset":
            if body.get("confirm") != "reset":
                raise ValueError("confirmation missing")
            out = {"backup": reset_data()}
            col.live_apps = []
            out.update(settings_payload())
        elif path == "/api/restore":
            safety = restore_backup(body.get("name"))
            col.live_apps = []
            out = {"restored": body.get("name"), "safety": safety}
            out.update(settings_payload())
        elif path == "/api/check-db":
            ok, detail = check_live_db()
            out = {"ok": ok, "detail": detail}
        elif path == "/api/repair":
            out = recover_database("repair requested")
            out.update(settings_payload())
        elif path == "/api/compact":
            before = os.path.getsize(DB)
            out = {"before": before, "after": compact_db()}
            out.update(settings_payload())
        elif path == "/api/notice-dismiss":
            clear_notice()
            out = {"ok": True}
        elif path == "/api/notify-test":
            out = {"ok": send_notification("NetUsage", "Notifications are working.")}
        elif path == "/api/open-backups":
            os.makedirs(BACKUP_DIR, exist_ok=True)
            try:
                subprocess.Popen(["open", BACKUP_DIR])
                out = {"ok": True}
            except OSError:
                out = {"ok": False}
        else:
            return self._send(404, json.dumps({"error": "not found"}), "application/json")
        self._send(200, json.dumps(out), "application/json")
    except ValueError as e:
        self._send(400, json.dumps({"error": str(e)}), "application/json")
    except (BrokenPipeError, ConnectionResetError):
        pass
    except Exception as e:
        self._send(500, json.dumps({"error": str(e)}), "application/json")


Handler.do_POST = _post


def start_server(col):
    Handler.collector = col
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        return False
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return True


# ------------------------------------------------------------------ menu bar ---
APP_DIRS = ["/Applications", "/Applications/Utilities", "/System/Applications",
            "/System/Applications/Utilities", "/System/Library/CoreServices",
            os.path.expanduser("~/Applications")]
_icon_miss = set()


def _find_app_bundle(name):
    for d in APP_DIRS:
        p = os.path.join(d, name + ".app")
        if os.path.isdir(p):
            return p
    if threading.current_thread() is not threading.main_thread():
        return None               # AppKit is only touched from the main thread
    try:                      # match the process name to a running app
        from AppKit import NSWorkspace
        for a in NSWorkspace.sharedWorkspace().runningApplications():
            exe = a.executableURL()
            if a.localizedName() == name or (exe and exe.lastPathComponent() == name):
                url = a.bundleURL()
                if url:
                    return str(url.path())
    except Exception:
        pass
    return None


def app_icon(name):
    """Path to a small PNG icon for an app name, or None if there isn't one."""
    if not name or name.startswith(("(", ".")) or "/" in name:
        return None
    out = os.path.join(ICON_DIR, re.sub(r"[^A-Za-z0-9._-]", "_", name) + ".png")
    if os.path.exists(out):
        return out
    if name in _icon_miss:
        return None
    try:
        os.makedirs(ICON_DIR, exist_ok=True)
        bundle = _find_app_bundle(name)
        if bundle:
            icns = None
            try:                                   # 1) the .icns inside the app
                with open(os.path.join(bundle, "Contents", "Info.plist"), "rb") as f:
                    ic = plistlib.load(f).get("CFBundleIconFile") or ""
                if ic:
                    if not ic.lower().endswith(".icns"):
                        ic += ".icns"
                    cand = os.path.join(bundle, "Contents", "Resources", ic)
                    icns = cand if os.path.exists(cand) else None
            except Exception:
                pass
            if icns:
                r = subprocess.run(["sips", "-s", "format", "png", "-Z", "64", icns,
                                    "--out", out], capture_output=True, timeout=10)
                if r.returncode == 0 and os.path.exists(out):
                    return out
            try:                                   # 2) ask macOS for the icon
                if threading.current_thread() is not threading.main_thread():
                    raise RuntimeError("main thread only")
                from AppKit import NSWorkspace, NSBitmapImageRep, NSPNGFileType
                img = NSWorkspace.sharedWorkspace().iconForFile_(bundle)
                rep_ = NSBitmapImageRep.imageRepWithData_(img.TIFFRepresentation())
                png = rep_.representationUsingType_properties_(NSPNGFileType, None)
                png.writeToFile_atomically_(out, True)
                subprocess.run(["sips", "-Z", "64", out], capture_output=True, timeout=10)
                if os.path.exists(out):
                    return out
            except Exception:
                pass
    except Exception:
        pass
    try:
        if os.path.exists(out):
            os.remove(out)
    except OSError:
        pass
    _icon_miss.add(name)
    return None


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
            # an item with an action is "enabled", so macOS draws it at full strength
            self.i_now = rumps.MenuItem("Now: …", callback=self.noop)
            self.i_sess = rumps.MenuItem("This session: …", callback=self.noop)
            self.i_today = rumps.MenuItem("Today: …", callback=self.noop)
            self.i_week = rumps.MenuItem("Last 7 days: …", callback=self.noop)
            self.i_head = rumps.MenuItem("Top apps · this session")
            self.slots = [rumps.MenuItem("—", callback=self.noop) for _ in range(6)]
            self.slot_icons = {}
            self.menu = [self.i_now, None, self.i_sess, self.i_today, self.i_week,
                         None, self.i_head, *self.slots, None,
                         rumps.MenuItem("Open dashboard", callback=self.open_dash),
                         rumps.MenuItem("Settings…", callback=self.open_settings),
                         rumps.MenuItem("Quit NetUsage", callback=self.quit)]

        def noop(self, _):
            pass

        def open_settings(self, _):
            webbrowser.open(URL + "#settings")

        def open_dash(self, _):
            webbrowser.open(URL)

        def quit(self, _):
            col.stop()
            rumps.quit_application()

        def set_slot_icon(self, i, slot, path):
            if self.slot_icons.get(i, "?") == path:
                return                                 # unchanged
            self.slot_icons[i] = path
            try:
                slot.set_icon(path, dimensions=(16, 16))
            except Exception:
                try:
                    slot.icon = path
                except Exception:
                    pass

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
                top = get_apps(self.db, "session", col.session, limit=len(self.slots))
                for i, slot in enumerate(self.slots):
                    if i < len(top):
                        a = top[i]
                        slot.title = f"{a['app'][:28]}   {fmt(a['down'] + a['up'])}"
                        self.set_slot_icon(i, slot, app_icon(a["app"]))
                    else:
                        slot.title = "—"
                        self.set_slot_icon(i, slot, None)
            except Exception:
                self.db = None                   # reconnect next time (e.g. after a repair)

    hide_dock_icon()
    NetUsageApp().run()


# ----------------------------------------------------------------- autostart ---
PLIST = os.path.expanduser("~/Library/LaunchAgents/com.netusage.app.plist")


def write_plist():
    os.makedirs(os.path.dirname(PLIST), exist_ok=True)
    os.makedirs(APP_DIR, exist_ok=True)
    data = {"Label": "com.netusage.app",       # options live in settings.json now
            "ProgramArguments": [sys.executable, os.path.abspath(__file__)],
            "RunAtLoad": True, "KeepAlive": False,
            "StandardOutPath": os.path.join(APP_DIR, "netusage.log"),
            "StandardErrorPath": os.path.join(APP_DIR, "netusage.log")}
    with open(PLIST, "wb") as f:
        plistlib.dump(data, f)


def set_autostart(enable):
    """Toggle 'launch at login' without touching the copy that is running now."""
    if enable:
        write_plist()
        try:     # clears a leftover 'disabled' mark from an earlier uninstall
            subprocess.run(["launchctl", "enable", f"gui/{os.getuid()}/com.netusage.app"],
                           capture_output=True, timeout=10)
        except Exception:
            pass
    else:
        try:     # not 'unload': that would also stop the running app
            os.remove(PLIST)
        except OSError:
            pass


def install_autostart():
    write_plist()
    subprocess.run(["launchctl", "unload", PLIST], stderr=subprocess.DEVNULL)
    subprocess.run(["launchctl", "load", "-w", PLIST])
    print("Installed. NetUsage will start at every login (and is starting now).")


def uninstall_autostart():
    subprocess.run(["launchctl", "unload", "-w", PLIST], stderr=subprocess.DEVNULL)
    if os.path.exists(PLIST):
        os.remove(PLIST)
    print("Autostart removed.")


# ------------------------------------------------------ macOS app bundle ---
def render_icon_png(size=512):
    """Draw the app icon (a rounded square with a down and an up arrow) as PNG bytes."""
    import math, zlib, struct
    S = float(size)

    def rrect(x, y, cx, cy, hx, hy, r):
        qx, qy = abs(x - cx) - (hx - r), abs(y - cy) - (hy - r)
        return math.hypot(max(qx, 0), max(qy, 0)) + min(max(qx, qy), 0) - r

    def poly(x, y, pts):
        n = len(pts)
        area = sum(pts[i][0] * pts[(i + 1) % n][1] - pts[(i + 1) % n][0] * pts[i][1]
                   for i in range(n))
        d = -1e9
        for i in range(n):
            x1, y1 = pts[i]
            x2, y2 = pts[(i + 1) % n]
            ex, ey = x2 - x1, y2 - y1
            c = (ex * (y - y1) - ey * (x - x1)) / math.hypot(ex, ey)
            d = max(d, -c if area > 0 else c)
        return d

    u = lambda v: v * S
    down_head = [(u(.235), u(.50)), (u(.485), u(.50)), (u(.36), u(.735))]
    up_head = [(u(.515), u(.50)), (u(.765), u(.50)), (u(.64), u(.265))]
    top, bot = (82, 136, 226), (26, 56, 136)
    white, amber = (255, 255, 255), (255, 178, 66)
    clamp = lambda v: 0.0 if v < 0 else 1.0 if v > 1 else v
    rows = []
    for j in range(size):
        y = j + .5
        t = y / S
        bg = tuple(top[k] + (bot[k] - top[k]) * t for k in range(3))
        row = bytearray([0])                                  # PNG filter type 0
        for i in range(size):
            x = i + .5
            a_bg = clamp(.5 - rrect(x, y, S / 2, S / 2, u(.43), u(.43), u(.19)))
            if a_bg <= 0:
                row += b"\x00\x00\x00\x00"
                continue
            d_down = min(poly(x, y, down_head), rrect(x, y, u(.36), u(.395), u(.035), u(.125), u(.012)))
            d_up = min(poly(x, y, up_head), rrect(x, y, u(.64), u(.605), u(.035), u(.125), u(.012)))
            a1, a2 = clamp(.5 - d_down), clamp(.5 - d_up)
            c = [bg[k] + (white[k] - bg[k]) * a1 for k in range(3)]
            c = [c[k] + (amber[k] - c[k]) * a2 for k in range(3)]
            row += bytes((int(c[0]), int(c[1]), int(c[2]), int(a_bg * 255)))
        rows.append(bytes(row))

    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows), 6)) + chunk(b"IEND", b""))


def build_app(dest):
    """Create NetUsage.app: a double-clickable launcher with its own icon and no Dock icon."""
    dest = os.path.abspath(os.path.expanduser(dest))
    app = os.path.join(dest, "NetUsage.app")
    macos, res = os.path.join(app, "Contents", "MacOS"), os.path.join(app, "Contents", "Resources")
    if os.path.exists(app):
        shutil.rmtree(app)
    os.makedirs(macos)
    os.makedirs(res)
    launcher = os.path.join(macos, "NetUsage")
    with open(launcher, "w") as f:
        f.write("#!/bin/bash\n"
                'mkdir -p "$HOME/NetUsage"\n'
                f"exec {shlex.quote(sys.executable)} {shlex.quote(os.path.abspath(__file__))} "
                'run --open-if-running >> "$HOME/NetUsage/netusage.log" 2>&1\n')
    os.chmod(launcher, 0o755)
    with open(os.path.join(app, "Contents", "Info.plist"), "wb") as f:
        plistlib.dump({"CFBundleName": "NetUsage", "CFBundleDisplayName": "NetUsage",
                       "CFBundleIdentifier": "com.netusage.app", "CFBundleExecutable": "NetUsage",
                       "CFBundlePackageType": "APPL", "CFBundleShortVersionString": "1.0",
                       "CFBundleVersion": "1", "CFBundleIconFile": "NetUsage",
                       "LSMinimumSystemVersion": "10.13", "LSUIElement": True,
                       "NSHighResolutionCapable": True}, f)
    icon_ok = False
    try:                                                     # icon: PNG -> .iconset -> .icns
        tmp = os.path.join(dest, ".netusage-icon")
        iconset = os.path.join(tmp, "NetUsage.iconset")
        os.makedirs(iconset, exist_ok=True)
        base = os.path.join(tmp, "base.png")
        with open(base, "wb") as f:
            f.write(render_icon_png(512))
        for px, name in ((16, "16x16"), (32, "16x16@2x"), (32, "32x32"), (64, "32x32@2x"),
                         (128, "128x128"), (256, "128x128@2x"), (256, "256x256"),
                         (512, "256x256@2x"), (512, "512x512"), (1024, "512x512@2x")):
            subprocess.run(["sips", "-z", str(px), str(px), base, "--out",
                            os.path.join(iconset, f"icon_{name}.png")],
                           check=True, capture_output=True, timeout=30)
        subprocess.run(["iconutil", "-c", "icns", iconset, "-o",
                        os.path.join(res, "NetUsage.icns")],
                       check=True, capture_output=True, timeout=30)
        icon_ok = os.path.exists(os.path.join(res, "NetUsage.icns"))
    except Exception as e:
        print(f"(Could not make the icon: {e}. The app still works.)")
    finally:
        shutil.rmtree(os.path.join(dest, ".netusage-icon"), ignore_errors=True)
    try:                                                     # ad-hoc signature, best effort
        subprocess.run(["codesign", "--force", "--deep", "--sign", "-", app],
                       capture_output=True, timeout=60)
    except Exception:
        pass
    print(f"Created {app}" + ("" if icon_ok else " (without a custom icon)") + "\n"
          "Open it from Finder or Spotlight. NetUsage appears in the menu bar. "
          "Opening it again while it runs opens the dashboard.\n"
          "It points at this script and Python, so rebuild it if you move either:\n"
          f"  {os.path.abspath(__file__)}\n  {sys.executable}")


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
    if a.no_favicons:
        args.append("--no-favicons")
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
                    choices=["run", "start", "stop", "install-autostart", "uninstall-autostart",
                             "build-app"])
    ap.add_argument("--headless", action="store_true", help="no menu bar item")
    ap.add_argument("--open", action="store_true", help="open the dashboard at start")
    ap.add_argument("--dest", default="~/Applications",
                    help="where build-app puts NetUsage.app (default: ~/Applications)")
    ap.add_argument("--open-if-running", action="store_true",
                    help="if NetUsage is already running, just open the dashboard")
    ap.add_argument("--no-favicons", action="store_true",
                    help="don't download website icons (they come from icons.duckduckgo.com)")
    ap.add_argument("--lookup-owner", action="store_true",
                    help="name IPs that have no hostname by asking rdap.org who owns them")
    a = ap.parse_args()
    load_settings()
    flag_patch = {}
    if a.lookup_owner:
        flag_patch["lookup_owner"] = True
    if a.no_favicons:
        flag_patch["favicons"] = False
    if flag_patch:                               # flags are remembered from now on
        SETTINGS.update(flag_patch)
        save_settings()
        apply_settings()
    if a.cmd == "build-app":
        return build_app(a.dest)
    if a.cmd == "start":
        return start_background(a)
    if a.cmd == "stop":
        return stop_background()
    if a.cmd == "install-autostart":
        return install_autostart()
    if a.cmd == "uninstall-autostart":
        return uninstall_autostart()

    if os.path.exists(DB):
        healthy, detail = db_is_healthy()
        if not healthy:
            print("The database is damaged. Repairing it…", flush=True)
            recover_database("startup check: " + "; ".join(detail))
    init_db()
    col = Collector()
    if not start_server(col):
        print(f"Port {PORT} is already in use. NetUsage is probably already running: {URL}")
        if a.open_if_running:
            webbrowser.open(URL)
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
<script>(function(){try{var t=localStorage.getItem('nu-theme')||'system';
var d=t==='dark'||(t==='system'&&matchMedia('(prefers-color-scheme: dark)').matches);
document.documentElement.classList.toggle('dark',d)}catch(e){}})();</script>
<style>
:root{
  color-scheme:light;
  --bg:#f5f5f7; --panel:#ffffff; --ink:#1d1d1f; --mut:#6e6e73; --line:#e8e8ed; --line2:#d2d2d7;
  --accent:#007aff; --sel:#eaf2fe; --hover:#f5f5f7; --seg:#e9e9ed; --segon:#ffffff;
  --down:#5f8fc9; --up:#d19a55; --hl:rgba(0,0,0,.05);
  --net:#5f8fc9; --loc:#6aab84; --oth:#aeb4bd;
  --pill-net-bg:rgba(95,143,201,.14);  --pill-net:#3f6ea8;
  --pill-loc-bg:rgba(106,171,132,.17); --pill-loc:#3b7a55;
  --pill-oth-bg:rgba(150,156,165,.18); --pill-oth:#646a73;
  --avbg:91%; --avfg:32%; --shadow:0 1px 2px rgba(0,0,0,.06);
}
@media all{:root.dark{
  color-scheme:dark;
  --bg:#1e1e1e; --panel:#2a2a2c; --ink:#f2f2f4; --mut:#9a9aa1; --line:#3a3a3d; --line2:#4a4a4f;
  --accent:#0a84ff; --sel:#243447; --hover:#323235; --seg:#3a3a3d; --segon:#5a5a5e;
  --down:#7aa2d8; --up:#d9a866; --hl:rgba(255,255,255,.07);
  --net:#7aa2d8; --loc:#7fc29a; --oth:#7d838d;
  --pill-net-bg:rgba(122,162,216,.2);  --pill-net:#9dbfe9;
  --pill-loc-bg:rgba(127,194,154,.2);  --pill-loc:#9fd6b4;
  --pill-oth-bg:rgba(125,131,141,.28); --pill-oth:#b4b9c1;
  --avbg:26%; --avfg:80%; --shadow:none;
}}
*{box-sizing:border-box}
[hidden]{display:none!important}
body{margin:0;background:var(--bg);color:var(--ink);
  font:13px/1.4 -apple-system,BlinkMacSystemFont,"SF Pro Text","Helvetica Neue",sans-serif;
  -webkit-font-smoothing:antialiased}
.n{font-variant-numeric:tabular-nums;text-align:right}
main{max-width:1500px;margin:0 auto;padding:16px 20px 48px}
button,input{font:inherit;color:inherit}
button:focus-visible,input:focus-visible,th.sort:focus-visible{outline:2px solid var(--accent);outline-offset:1px}

/* toolbar */
.bar{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:12px}
.brand{font-size:15px;font-weight:600;margin-right:4px}
.status{color:var(--mut);font-size:12px;margin-left:auto}
.status.bad{color:#d1342b}
.seg{display:inline-flex;flex-wrap:wrap;background:var(--seg);border-radius:8px;padding:2px;gap:1px}
.seg button{border:0;background:none;color:var(--ink);padding:3px 11px;border-radius:6px;cursor:pointer;font-size:12.5px}
.seg button:hover:not(.on){background:rgba(128,128,128,.12)}
.seg button.on{background:var(--segon);box-shadow:0 1px 2px rgba(0,0,0,.18),0 0 0 .5px rgba(0,0,0,.04)}
.range{display:inline-flex;gap:6px;align-items:center;color:var(--mut)}
input[type=date],input[type=search]{border:1px solid var(--line2);background:var(--panel);color:var(--ink);
  border-radius:6px;padding:3px 7px}
input[type=search]{width:130px}

/* panels */
.panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;box-shadow:var(--shadow);margin-bottom:14px}
.panel>h2{font-size:14px;font-weight:600;margin:0;padding:10px 14px 0;display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.panel>h2 .sub{color:var(--mut);font-weight:400;font-size:12.5px}
.pad{padding:10px 14px 12px}

/* overview */
.overview{display:grid;grid-template-columns:1.25fr 1fr 1fr 1fr 1fr}
.ov{padding:12px 16px;border-left:1px solid var(--line);min-width:0}
.ov:first-child{border-left:0}
.ov h3{margin:0 0 6px;font-size:14px;font-weight:600;color:var(--ink);display:flex;align-items:center;gap:6px}
.dot{width:8px;height:8px;border-radius:50%;display:inline-block}
.kv{display:flex;justify-content:space-between;gap:8px;align-items:baseline;line-height:1.7}
.kv span{color:var(--mut)}
.kv b{font-weight:600;font-size:14px}
.kv.tot{border-top:1px solid var(--line);margin-top:3px;padding-top:3px}
.kv.tot span{color:var(--ink);font-weight:500}
.now .kv b{font-size:15px}
.ar{display:inline-block;width:14px;font-weight:600}
.ar.d{color:var(--down)} .ar.u{color:var(--up)}
#spark{width:100%;height:26px;display:block;margin-top:6px}
@media(max-width:1000px){.overview{grid-template-columns:1fr 1fr}.ov:nth-child(odd){border-left:0}.ov{border-top:1px solid var(--line)}.ov:nth-child(-n+2){border-top:0}}

/* layout rows */
.row2{display:grid;grid-template-columns:minmax(0,1fr);gap:14px}
@media(min-width:1100px){.row2.chartrow{grid-template-columns:minmax(0,2fr) minmax(0,1fr)}}
@media(min-width:1400px){.row2.tables{grid-template-columns:minmax(0,1fr) minmax(0,1fr)}}
.row2>.panel{margin-bottom:0}
.row2{margin-bottom:14px}

/* chart */
.legend{margin-left:auto;font-weight:400;color:var(--mut);display:flex;gap:12px}
.chartwrap{position:relative;padding:4px 10px 8px}
svg#chart{width:100%;height:auto;display:block;cursor:crosshair}
svg#chart text{fill:var(--mut);font-size:10px}
.tip{position:absolute;top:10px;background:var(--panel);border:1px solid var(--line2);border-radius:8px;
  padding:7px 10px;box-shadow:0 4px 14px rgba(0,0,0,.14);pointer-events:none;font-size:12px;white-space:nowrap;z-index:5}
.tip b{display:block;margin-bottom:3px}
.tip div{display:flex;justify-content:space-between;gap:16px;line-height:1.55}
.tip .m{color:var(--mut)}
.tip hr{border:0;border-top:1px solid var(--line);margin:4px 0}

/* tables */
.scroll{max-height:560px;overflow:auto;padding:0 6px 6px}
table{width:100%;border-collapse:collapse}
th{font-weight:500;color:var(--mut);text-align:right;padding:8px 8px 6px;position:sticky;top:0;background:var(--panel);
  border-bottom:1px solid var(--line2);font-size:11.5px;white-space:nowrap;z-index:1}
th.sort{cursor:pointer;user-select:none} th.sort:hover,th.sort.on{color:var(--ink)}
th:first-child,td:first-child{text-align:left}
td{padding:5px 8px;border-bottom:1px solid var(--line);white-space:nowrap;vertical-align:middle}
tr.row{cursor:pointer} tr.row:hover td{background:var(--hover)} tr.sel td{background:var(--sel)!important}
td.nm{max-width:300px}
.cell{display:flex;align-items:center;gap:8px;min-width:0}
.t{min-width:0;display:flex;flex-direction:column}
.t .nn{overflow:hidden;text-overflow:ellipsis}
.t small{color:var(--mut);font-size:11.5px;overflow:hidden;text-overflow:ellipsis}
.av{flex:none;position:relative;width:20px;height:20px;border-radius:5px;display:inline-grid;place-items:center;font-size:11px;font-weight:600;
  background:hsl(var(--h) 28% var(--avbg));color:hsl(var(--h) 38% var(--avfg))}
.av img{position:absolute;left:0;top:0;width:100%;height:100%;object-fit:contain}
.av.hasimg{background:none;color:transparent}
.av.site img{left:2px;top:2px;width:16px;height:16px;border-radius:3px}
.chev{flex:none;border:0;background:none;color:var(--mut);cursor:pointer;width:14px;padding:0;font-size:10px;transition:transform .12s}
tr.open .chev{transform:rotate(90deg)}
.pill{font-size:11px;padding:1px 8px;border-radius:9px;display:inline-block}
.pill.internet{background:var(--pill-net-bg);color:var(--pill-net)}
.pill.local{background:var(--pill-loc-bg);color:var(--pill-loc)}
.pill.other{background:var(--pill-oth-bg);color:var(--pill-oth)}
.rt>thead th:nth-child(2),.rt>tbody>tr>td:nth-child(2){text-align:left}
.pct{display:inline-flex;align-items:center;gap:6px;justify-content:flex-end;width:100%}
.pct i{display:block;height:4px;border-radius:2px;background:var(--down);opacity:.55;min-width:1px}
.mix{display:flex;height:6px;width:64px;border-radius:3px;overflow:hidden;background:var(--line);margin-left:auto}
.mix i{display:block;height:100%}
.empty{color:var(--mut);padding:22px 8px;text-align:center}
.more{color:var(--mut);font-size:12px;padding:6px 8px 0}
tr.detail td{background:var(--bg);padding:8px 10px 10px 34px;white-space:normal}
.dgrid{display:grid;grid-template-columns:1fr 1fr;gap:18px}
@media(max-width:800px){.dgrid{grid-template-columns:1fr}}
.dgrid h4{margin:0 0 2px;font-size:11.5px;font-weight:600;color:var(--mut)}
table.mini th{position:static;background:none;padding:3px 6px;border-bottom:1px solid var(--line2)}
table.mini td{padding:3px 6px}
table.mini tr:last-child td{border-bottom:0}

.tip{max-width:340px}
.tip .nn{overflow:hidden;text-overflow:ellipsis;max-width:210px}
.tip .sec{display:block;margin-top:5px;padding-top:4px;border-top:1px solid var(--line)}
.tip .sec h5{margin:0 0 1px;font-size:11px;font-weight:600;color:var(--mut)}
.tip .loading{color:var(--mut);font-size:11.5px}
svg#chart{cursor:pointer}
#pin{border-top:1px solid var(--line);padding:10px 14px 12px}
#pin .ph{display:flex;align-items:center;gap:10px;margin-bottom:6px;font-weight:600}
#pin .ph .m{color:var(--mut);font-weight:400}
#pin .ph button{margin-left:auto;border:0;background:none;color:var(--accent);cursor:pointer}
#pin .pg{display:grid;grid-template-columns:1fr 1fr;gap:18px}
@media(max-width:900px){#pin .pg{grid-template-columns:1fr}}
#pin h4{margin:0 0 2px;font-size:11.5px;font-weight:600;color:var(--mut)}
#pin .hint{color:var(--mut);padding:6px 0}
/* repair notice */
.notice{display:flex;align-items:center;gap:12px;background:var(--sel);border:1px solid var(--line2);border-radius:8px;padding:8px 12px;margin-bottom:12px;line-height:1.35}
.notice span{flex:1;min-width:0}
/* settings page */
.settings{display:none;max-width:720px;margin:0 auto}
body.inSettings .settings{display:block}
body.inSettings .dashonly{display:none!important}
.gear{border:1px solid var(--line2);background:var(--panel);border-radius:7px;padding:3px 10px;cursor:pointer}
.gear:hover{background:var(--hover)}
.shead{display:flex;align-items:center;gap:12px;margin:4px 0 16px}
.shead h1{font-size:18px;margin:0;font-weight:600}
.linkbtn{border:0;background:none;color:var(--accent);cursor:pointer;padding:0}
.saved{margin-left:auto;color:var(--mut);font-size:12px}
.saved.err{color:#d1342b}
.group{margin-bottom:18px}
.group>h2{font-size:13.5px;font-weight:600;color:var(--mut);margin:0 0 6px 4px}
.sbox{background:var(--panel);border:1px solid var(--line);border-radius:10px;box-shadow:var(--shadow)}
.srow{display:flex;align-items:center;gap:14px;padding:10px 14px;border-top:1px solid var(--line)}
.sbox>.srow:first-child{border-top:0}
.srow .lbl{flex:1;min-width:0}
.srow .lbl small{display:block;color:var(--mut);font-size:12px;margin-top:1px;white-space:normal;line-height:1.35;word-break:break-word}
#backups{max-height:188px;overflow:auto;border-top:1px solid var(--line)}
#backups .srow:first-child{border-top:0}
.srow.sub{padding:6px 14px 6px 28px}
.srow.sub .lbl{font-size:12.5px}
select,input[type=number]{border:1px solid var(--line2);background:var(--panel);color:var(--ink);border-radius:6px;padding:4px 8px}
input[type=number]{width:84px;text-align:right}
.btn{border:1px solid var(--line2);background:var(--panel);color:var(--ink);border-radius:6px;padding:4px 12px;cursor:pointer;text-decoration:none;display:inline-block;font-size:13px}
.btn:hover{background:var(--hover)}
.btn.danger{color:#d1342b}
.btn.solid{background:#d1342b;border-color:#d1342b;color:#fff}
.switch{position:relative;display:inline-block;width:38px;height:22px;flex:none}
.switch input{position:absolute;left:0;top:0;width:100%;height:100%;margin:0;opacity:0;cursor:pointer;z-index:1}
.switch i{position:absolute;left:0;top:0;right:0;bottom:0;background:var(--line2);border-radius:11px;transition:background .15s}
.switch i::after{content:"";position:absolute;left:2px;top:2px;width:18px;height:18px;border-radius:50%;background:#fff;box-shadow:0 1px 2px rgba(0,0,0,.3);transition:transform .15s}
.switch input:checked+i{background:#34c759}
.switch input:checked+i::after{transform:translateX(16px)}
.switch input:focus-visible+i{outline:2px solid var(--accent);outline-offset:2px}
.switch input:disabled{cursor:default}
.switch input:disabled+i{opacity:.45}
.warnbox{background:rgba(209,52,43,.08)}
.sfoot{color:var(--mut);font-size:12px;margin:6px 4px 0}
/* controls inside connections header */
.ctl{margin-left:auto;display:flex;gap:10px;align-items:center;flex-wrap:wrap;font-weight:400}
.chk{color:var(--mut);display:inline-flex;gap:5px;align-items:center;cursor:pointer}
.chip{background:var(--sel);border-radius:10px;padding:0 3px 0 9px;font-weight:400}
.chip button{border:0;background:none;color:var(--mut);cursor:pointer;font-size:14px}
</style></head>
<body><main>

<div class="bar">
  <span class="brand">NetUsage</span>
  <div class="seg dashonly" id="tabs" role="tablist">
    <button data-p="session">Session</button>
    <button data-p="today" class="on">Today</button>
    <button data-p="yesterday">Yesterday</button>
    <button data-p="week">7 days</button>
    <button data-p="30d">30 days</button>
    <button data-p="month">This month</button>
    <button data-p="all">All time</button>
    <button data-p="custom">Custom…</button>
  </div>
  <span class="range dashonly" id="range" hidden>
    <input type="date" id="d1" aria-label="From date"> to <input type="date" id="d2" aria-label="To date">
  </span>
  <span class="status" id="status">connecting…</span>
  <button class="gear" id="gear" title="Settings">⚙︎ Settings</button>
</div>

<div class="notice" id="notice" hidden><span id="noticetext"></span><button class="linkbtn" id="noticex">Dismiss</button></div>

<div class="dashonly">

<section class="panel">
  <h2>Overview <span class="sub" id="showing"></span></h2>
  <div class="overview">
    <div class="ov now">
      <h3>Now</h3>
      <div class="kv"><span><i class="ar d">↓</i>Download</span><b class="n" id="rin">0 B/s</b></div>
      <div class="kv"><span><i class="ar u">↑</i>Upload</span><b class="n" id="rout">0 B/s</b></div>
      <canvas id="spark" width="400" height="52" title="Last 5 minutes"></canvas>
    </div>
    <div class="ov"><h3><i class="dot" style="background:var(--ink);opacity:.55"></i>Total</h3>
      <div class="kv"><span>Download</span><b class="n" id="t-d">–</b></div>
      <div class="kv"><span>Upload</span><b class="n" id="t-u">–</b></div>
      <div class="kv tot"><span>Total</span><b class="n" id="t-t">–</b></div></div>
    <div class="ov"><h3><i class="dot" style="background:var(--net)"></i>Internet</h3>
      <div class="kv"><span>Download</span><b class="n" id="i-d">–</b></div>
      <div class="kv"><span>Upload</span><b class="n" id="i-u">–</b></div>
      <div class="kv tot"><span>Total</span><b class="n" id="i-t">–</b></div></div>
    <div class="ov"><h3><i class="dot" style="background:var(--loc)"></i>Local network</h3>
      <div class="kv"><span>Download</span><b class="n" id="l-d">–</b></div>
      <div class="kv"><span>Upload</span><b class="n" id="l-u">–</b></div>
      <div class="kv tot"><span>Total</span><b class="n" id="l-t">–</b></div></div>
    <div class="ov" title="Traffic from connections that closed between samples, or with no fixed remote address. It can't be tied to a site."><h3><i class="dot" style="background:var(--oth)"></i>Unattributed</h3>
      <div class="kv"><span>Download</span><b class="n" id="o-d">–</b></div>
      <div class="kv"><span>Upload</span><b class="n" id="o-u">–</b></div>
      <div class="kv tot"><span>Total</span><b class="n" id="o-t">–</b></div></div>
  </div>
</section>

<div class="row2 chartrow">
  <section class="panel">
    <h2><span id="chart-title">Activity</span>
      <span class="legend"><span><i class="dot" style="background:var(--down)"></i> Download</span><span><i class="dot" style="background:var(--up)"></i> Upload</span></span></h2>
    <div class="chartwrap" id="cw">
      <svg id="chart" viewBox="0 0 800 190" role="img" aria-label="Usage over time"></svg>
      <div class="tip" id="tip" hidden></div>
    </div>
    <div id="pin" hidden></div>
  </section>
  <section class="panel">
    <h2>Active now <span class="sub">apps using the network this moment</span></h2>
    <div class="scroll" style="max-height:236px"><table>
      <thead><tr><th>App</th><th>Download</th><th>Upload</th></tr></thead>
      <tbody id="live"></tbody></table></div>
  </section>
</div>

<div class="row2 tables">
  <section class="panel">
    <h2>Apps <span class="sub">click one to see where it connects</span></h2>
    <div class="scroll"><table>
      <thead id="ahead"></thead><tbody id="apps"></tbody></table></div>
  </section>
  <section class="panel" id="conn">
    <h2>Connections <span id="chip"></span>
      <span class="ctl">
        <label class="chk" title="Combine all the addresses that belong to the same site"><input type="checkbox" id="grp" checked> Group by site</label>
        <span class="seg" id="scopes"><button data-s="all" class="on">All</button><button data-s="internet">Internet</button><button data-s="local">Local</button></span>
        <input type="search" id="q" placeholder="Filter" aria-label="Filter connections">
      </span></h2>
    <div class="scroll"><table class="rt">
      <thead id="rhead"></thead><tbody id="remotes"></tbody></table>
      <div class="more" id="more"></div></div>
  </section>
</div>
</div>

<section class="settings" id="settings">
  <div class="shead"><button class="linkbtn" id="back">‹ Dashboard</button><h1>Settings</h1><span class="saved" id="saved"></span></div>

  <div class="group"><h2>General</h2><div class="sbox">
    <div class="srow"><div class="lbl">Appearance</div>
      <div class="seg" id="s-appearance"><button data-v="system">System</button><button data-v="light">Light</button><button data-v="dark">Dark</button></div></div>
    <div class="srow"><div class="lbl">Launch at login<small>Start NetUsage automatically when you log in.</small></div>
      <label class="switch"><input type="checkbox" id="s-login" aria-label="Launch at login"><i></i></label></div>
  </div></div>

  <div class="group"><h2>Data collection</h2><div class="sbox">
    <div class="srow"><div class="lbl">Sampling interval<small>How often network use is measured. Shorter is more detailed and uses a little more CPU. Takes effect immediately.</small></div>
      <select id="s-interval" aria-label="Sampling interval"><option value="1">1 second</option><option value="2">2 seconds</option><option value="5">5 seconds</option><option value="10">10 seconds</option></select></div>
    <div class="srow"><div class="lbl">Download website icons<small>Fetches each site's icon from icons.duckduckgo.com, which tells them the domain names you connect to.</small></div>
      <label class="switch"><input type="checkbox" id="s-favicons" aria-label="Download website icons"><i></i></label></div>
    <div class="srow"><div class="lbl">Look up owners of unnamed addresses<small>Asks rdap.org who owns addresses that have no hostname. This sends those IP addresses to rdap.org.</small></div>
      <label class="switch"><input type="checkbox" id="s-owner" aria-label="Look up owners of unnamed addresses"><i></i></label></div>
  </div></div>

  <div class="group"><h2>Notifications</h2><div class="sbox">
    <div class="srow"><div class="lbl">Daily usage alert<small>Show a macOS notification once a day when internet use passes the limit below.</small></div>
      <label class="switch"><input type="checkbox" id="s-notify" aria-label="Daily usage alert"><i></i></label></div>
    <div class="srow"><div class="lbl">Daily limit</div><span><input type="number" id="s-gb" min="0.1" step="0.5" aria-label="Daily limit in GB"> GB</span></div>
    <div class="srow"><div class="lbl">Test notification<small id="testhint">If nothing appears, allow notifications for “Script Editor” in System Settings › Notifications.</small></div>
      <button class="btn" id="s-test">Send test</button></div>
  </div></div>

  <div class="group"><h2>Data</h2><div class="sbox">
    <div class="srow"><div class="lbl">Keep history for<small>Older days are deleted automatically. Per-hour detail is kept for 30 days at most.</small></div>
      <select id="s-retention" aria-label="Keep history for"><option value="0">Forever</option><option value="30">30 days</option><option value="90">90 days</option><option value="180">6 months</option><option value="365">1 year</option></select></div>
    <div class="srow"><div class="lbl">Database<small id="dbinfo"></small></div>
      <button class="btn" id="s-check">Check</button><button class="btn" id="s-compact">Compact</button></div>
    <div class="srow sub" id="dbresult" hidden><div class="lbl" id="dbres-text"></div><button class="btn danger" id="s-repair" hidden>Repair…</button></div>
    <div class="srow"><div class="lbl">Backups<small>The 15 most recent are kept.</small></div>
      <button class="btn" id="s-openfolder">Show folder</button><button class="btn" id="s-backup">Back up now</button></div>
    <div id="backups"></div>
    <div class="srow warnbox" id="cbox" hidden><div class="lbl"><b id="cbox-t"></b><small id="cbox-s"></small></div>
      <button class="btn" id="cbox-no">Cancel</button><button class="btn solid" id="cbox-yes">OK</button></div>
    <div class="srow"><div class="lbl">Reset all data<small>Deletes all logged usage and history. A backup is saved first.</small></div>
      <button class="btn danger" id="s-reset">Reset…</button></div>
    <div class="srow warnbox" id="resetbox" hidden><div class="lbl"><b>Delete all logged usage?</b><small>A backup is saved first, so you can get it back from the backups folder.</small></div>
      <button class="btn" id="s-resetno">Cancel</button><button class="btn solid" id="s-resetyes">Delete everything</button></div>
  </div></div>
  <p class="sfoot">Settings are saved automatically in ~/NetUsage/settings.json.</p>
</section>
</main>
<script>
const $=s=>document.querySelector(s);
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const css=n=>getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const ymd=d=>d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0');
function fmt(n){n=+n||0;const u=['B','KB','MB','GB','TB'];let i=0;while(n>=1024&&i<4){n/=1024;i++}
  return (i===0?n.toFixed(0):n.toFixed(n>=100?0:2))+' '+u[i]}
const rate=n=>fmt(n)+'/s';
const iconOK=new Set(),iconBad=new Set();
function ic(name,src,cls){
  const h=[...name].reduce((a,c)=>(a*31+c.charCodeAt(0))>>>0,7)%360;
  const m=name.startsWith('(')?null:name.match(/[\p{L}\p{N}]/u);
  const ch=esc(m?m[0].toUpperCase():'•'),c=cls?' '+cls:'';
  if(!src||iconBad.has(src))return `<span class="av${c}" style="--h:${h}">${ch}</span>`;
  if(iconOK.has(src))return `<span class="av${c} hasimg"><img src="${src}" alt=""></span>`;
  return `<span class="av${c}" style="--h:${h}">${ch}<img src="${src}" alt="" `+
    `onload="iconOK.add(this.getAttribute('src'));this.parentNode.classList.add('hasimg')" `+
    `onerror="iconBad.add(this.getAttribute('src'));this.remove()"></span>`;
}
const appIc=n=>ic(n,'/icon/app/'+encodeURIComponent(n));
const siteIc=(n,dom)=>ic(n,dom?'/icon/site/'+encodeURIComponent(dom):'','site');
const st={period:'today',start:'',end:'',app:'',scope:'all',q:'',group:true,
  sa:{k:'total',d:-1},sr:{k:'total',d:-1},open:new Set(),pin:''};
const AC=[['app','App',1],['down','Download',1],['up','Upload',1],['total','Total',1],['pct','Share',1],['mix','Traffic',0]];
const RC=[['name','Name',1],['scope','Type',1],['down','Download',1],['up','Upload',1],['total','Total',1]];
const TEXTKEYS=['app','name','scope'];
const MAXROWS=300;
let last=null,shown=[],chartData=null;

/* ---------- live ---------- */
function spark(h){
  const c=$('#spark'),x=c.getContext('2d'),W=c.width,H=c.height;x.clearRect(0,0,W,H);
  if(h.length<2)return;
  const max=Math.max(1,...h.map(p=>Math.max(p[1],p[2])));
  const line=(i,col)=>{x.beginPath();h.forEach((p,k)=>{const px=k/(h.length-1)*W,py=H-3-(p[i]/max)*(H-6);
    k?x.lineTo(px,py):x.moveTo(px,py)});x.strokeStyle=col;x.lineWidth=2;x.lineJoin='round';x.stroke()};
  line(1,css('--down'));line(2,css('--up'));
}
function liveApps(list){
  const mx=Math.max(1,...list.map(a=>a.down+a.up));
  $('#live').innerHTML=list.length?list.map(a=>
    `<tr><td class="nm"><div class="cell">${appIc(a.app)}<div class="t"><span class="nn">${esc(a.app)}</span></div></div></td>`+
    `<td class="n">${rate(a.down)}</td><td class="n">${rate(a.up)}</td></tr>`).join('')
    :'<tr><td colspan="3" class="empty">Nothing is using the network right now.</td></tr>';
}
async function live(){
  if(document.hidden)return;
  try{
    const d=await (await fetch('/api/live')).json();
    $('#rin').textContent=rate(d.rate_in);$('#rout').textContent=rate(d.rate_out);
    spark(d.history);liveApps(d.apps||[]);
    $('#noticetext').textContent=d.notice||'';$('#notice').hidden=!d.notice;
    const s=$('#status');
    s.textContent=d.status==='ok'?'Logging since '+d.session:d.status;
    s.className='status'+(d.status.startsWith('error')?' bad':'');
  }catch(e){$('#status').textContent='Lost contact with NetUsage';$('#status').className='status bad'}
}

/* ---------- chart with hover ---------- */
const G={W:800,H:190,pl:60,pr:6,pt:8,pb:22};
function chart(c){
  chartData=c;
  $('#chart-title').textContent=c.title;
  const {W,H,pl,pr,pt,pb}=G,n=c.buckets.length;
  const max=Math.max(1,...c.buckets.map(b=>b.down+b.up));
  const bw=(W-pl-pr)/n,ph=H-pt-pb;
  G.bw=bw;G.max=max;
  const pi=st.pin?c.buckets.findIndex(b=>b.key===st.pin):-1;
  let s=`<rect id="hl" x="0" y="${pt}" width="0" height="${ph}" fill="var(--hl)" rx="3" visibility="hidden"/>`;
  if(pi>=0)s+=`<rect x="${pl+pi*bw}" y="${pt}" width="${bw}" height="${ph}" fill="var(--sel)" rx="3"/>`;
  for(const f of [0,.5,1]){
    const y=pt+ph-f*ph;
    s+=`<line x1="${pl}" x2="${W-pr}" y1="${y}" y2="${y}" stroke="${css('--line')}" stroke-width="1"/>`+
       `<text x="${pl-6}" y="${y+3}" text-anchor="end">${f?fmt(max*f):'0'}</text>`;
  }
  c.buckets.forEach((b,i)=>{
    const x=pl+i*bw+bw*.18,w=Math.max(1,bw*.64),hd=b.down/max*ph,hu=b.up/max*ph;
    s+=`<rect x="${x}" y="${pt+ph-hd}" width="${w}" height="${hd}" fill="${css('--down')}" rx="1.5"/>`+
       `<rect x="${x}" y="${pt+ph-hd-hu}" width="${w}" height="${hu}" fill="${css('--up')}" rx="1.5"/>`;
    if(n<=14||i%Math.ceil(n/12)===0||i===n-1)
      s+=`<text x="${x+w/2}" y="${H-7}" text-anchor="middle">${esc(b.label)}</text>`;
  });
  $('#chart').innerHTML=s;
}
/* apps + connections behind one bar */
const detCache=new Map();
async function bucketDetail(kind,key,fresh){
  const ck=kind+'|'+key,c=detCache.get(ck);
  if(!fresh&&c&&Date.now()-c.t<15000)return c.d;
  const d=await (await fetch(`/api/bucket?kind=${kind}&key=${encodeURIComponent(key)}`)).json();
  detCache.set(ck,{t:Date.now(),d});return d;
}
const lab=r=>r.site||r.host||r.remote;
function tipDetail(d){
  if(!d.apps.length&&!d.remotes.length)
    return '<div class="sec loading">No app detail was recorded for this period.</div>';
  const rows=(a,f)=>a.slice(0,3).map(f).join('');
  return `<div class="sec"><h5>Top apps</h5>${rows(d.apps,a=>`<div><span class="nn">${esc(a.app)}</span><span>${fmt(a.down+a.up)}</span></div>`)}</div>`+
    `<div class="sec"><h5>Top connections</h5>${rows(d.remotes,r=>`<div><span class="nn">${esc(lab(r))}</span><span>${fmt(r.down+r.up)}</span></div>`)}</div>`;
}
async function loadPin(){
  const p=$('#pin');
  const b=st.pin&&chartData?chartData.buckets.find(x=>x.key===st.pin):null;
  if(!b){st.pin='';p.hidden=true;return}
  try{
    const d=await bucketDetail(chartData.kind,b.key,true);
    if(st.pin!==b.key)return;
    let body;
    if(!d.apps.length&&!d.remotes.length){
      body='<div class="hint">No app detail was recorded for this period. Per-hour detail is kept for 30 days and only exists from when this version first ran.</div>';
    }else{
      const ar=d.apps.map(a=>`<tr><td><div class="cell">${appIc(a.app)}<span class="nn">${esc(a.app)}</span></div></td>`+
        `<td class="n">${fmt(a.down)}</td><td class="n">${fmt(a.up)}</td><td class="n"><b style="font-weight:600">${fmt(a.down+a.up)}</b></td></tr>`).join('');
      const rr=d.remotes.map(r=>{const [pk,pl]=pillOf(r.scope);
        return `<tr><td><div class="cell">${siteIc(lab(r),r.domain)}<div class="t"><span class="nn">${esc(lab(r))}</span>`+
        `${r.count>1?`<small>${r.count} addresses</small>`:''}</div></div></td><td><span class="pill ${pk}">${pl}</span></td>`+
        `<td class="n">${fmt(r.down)}</td><td class="n">${fmt(r.up)}</td></tr>`}).join('');
      body=`<div class="pg"><div><h4>Apps</h4><table class="mini"><thead><tr><th>App</th><th>Download</th><th>Upload</th><th>Total</th></tr></thead><tbody>${ar}</tbody></table></div>`+
        `<div><h4>Connections</h4><table class="mini"><thead><tr><th>Name</th><th>Type</th><th>Download</th><th>Upload</th></tr></thead><tbody>${rr}</tbody></table></div></div>`;
    }
    p.innerHTML=`<div class="ph"><span>${esc(b.full||b.label)}</span><span class="m">↓ ${fmt(b.down)} · ↑ ${fmt(b.up)}</span><button id="unpin">Clear</button></div>`+body;
    p.hidden=false;
  }catch(e){}
}
(function(){
  const svg=$('#chart'),tip=$('#tip');
  let hoverI=-1,timer=0;
  function idx(e){
    const r=svg.getBoundingClientRect(),x=(e.clientX-r.left)/r.width*G.W;
    const i=Math.floor((x-G.pl)/G.bw);
    return (chartData&&i>=0&&i<chartData.buckets.length)?i:-1;
  }
  function html(i){
    const b=chartData.buckets[i];
    let h=`<b>${esc(b.full||b.label)}</b>`+
      `<div><span class="m">Download</span><span>${fmt(b.down)}</span></div>`+
      `<div><span class="m">Upload</span><span>${fmt(b.up)}</span></div>`+
      `<div><span class="m">Total</span><span>${fmt(b.down+b.up)}</span></div>`;
    if(b.internet!==undefined)
      h+=`<hr><div><span class="m">Internet</span><span>${fmt(b.internet)}</span></div>`+
         `<div><span class="m">Local network</span><span>${fmt(b.local)}</span></div>`;
    const c=detCache.get(chartData.kind+'|'+b.key);
    return h+(c?tipDetail(c.d):'');
  }
  svg.addEventListener('mousemove',e=>{
    const i=idx(e),hl=svg.querySelector('#hl');
    if(i<0){svg.dispatchEvent(new Event('mouseleave'));return}
    const r=svg.getBoundingClientRect();
    hl.setAttribute('x',G.pl+i*G.bw);hl.setAttribute('width',G.bw);hl.setAttribute('visibility','visible');
    tip.innerHTML=html(i);tip.hidden=false;
    const left=(G.pl+(i+.5)*G.bw)/G.W*r.width+10;
    tip.style.left=left+'px';
    tip.style.transform=left>r.width*.6?'translateX(calc(-100% - 20px))':'none';
    if(i!==hoverI){
      hoverI=i;clearTimeout(timer);
      const b=chartData.buckets[i],kind=chartData.kind;
      if(b.down+b.up>0)timer=setTimeout(async()=>{
        try{await bucketDetail(kind,b.key);if(hoverI===i&&!tip.hidden)tip.innerHTML=html(i)}catch(e){}},180);
    }
  });
  svg.addEventListener('mouseleave',()=>{
    hoverI=-1;clearTimeout(timer);tip.hidden=true;
    const hl=svg.querySelector('#hl');if(hl)hl.setAttribute('visibility','hidden')});
  svg.addEventListener('click',e=>{
    const i=idx(e);if(i<0)return;
    const k=chartData.buckets[i].key;
    st.pin=st.pin===k?'':k;chart(chartData);loadPin();
  });
  $('#pin').addEventListener('click',e=>{
    if(e.target.id==='unpin'){st.pin='';chart(chartData);$('#pin').hidden=true}});
})();

/* ---------- tables ---------- */
const label=r=>r.site||r.host||r.remote;
const rkey=r=>label(r)+'|'+r.scope;
function val(row,k){
  if(k==='total'||k==='pct')return row.down+row.up;
  if(k==='app')return row.app.toLowerCase();
  if(k==='name')return label(row).toLowerCase();
  if(k==='scope')return row.scope;
  return row[k];
}
const sorted=(rows,s)=>rows.slice().sort((a,b)=>{
  const x=val(a,s.k),y=val(b,s.k);return (typeof x==='string'?x.localeCompare(y):x-y)*s.d});
function head(cols,s){
  return '<tr>'+cols.map(([k,l,so])=>{
    if(!so)return `<th>${l}</th>`;
    const on=s.k===k;
    return `<th class="sort ${on?'on':''}" data-k="${k}" tabindex="0" role="button" `+
      `aria-sort="${on?(s.d<0?'descending':'ascending'):'none'}">${l}${on?(s.d<0?' ▾':' ▴'):''}</th>`;
  }).join('')+'</tr>';
}
const pillOf=sc=>sc==='internet'?['internet','Internet']:sc==='local'?['local','Local']:['other','Unattributed'];
function mixBar(a){
  const t=Math.max(1,a.down+a.up),p=v=>(v/t*100).toFixed(1)+'%';
  const tt=`Internet ${fmt(a.internet)} · Local ${fmt(a.local)} · Unattributed ${fmt(a.other)}`;
  return `<span class="mix" title="${esc(tt)}"><i style="width:${p(a.internet)};background:var(--net)"></i>`+
    `<i style="width:${p(a.local)};background:var(--loc)"></i><i style="width:${p(a.other)};background:var(--oth)"></i></span>`;
}
function detail(r){
  const apps=r.by_app.map(a=>`<tr><td><div class="cell">${appIc(a.app)}<span class="nn">${esc(a.app)}</span></div></td>`+
    `<td class="n">${fmt(a.down)}</td><td class="n">${fmt(a.up)}</td></tr>`).join('');
  const ips=r.ips.map(x=>`<tr><td><div class="t"><span class="nn">${esc(x.host||x.remote)}</span>`+
    `${x.host?`<small>${esc(x.remote)}</small>`:''}</div></td>`+
    `<td class="n">${fmt(x.down)}</td><td class="n">${fmt(x.up)}</td></tr>`).join('');
  return `<tr class="detail"><td colspan="5"><div class="dgrid">`+
    `<div><h4>Applications</h4><table class="mini"><thead><tr><th>App</th><th>Download</th><th>Upload</th></tr></thead><tbody>${apps}</tbody></table></div>`+
    `<div><h4>Addresses</h4><table class="mini"><thead><tr><th>Address</th><th>Download</th><th>Upload</th></tr></thead><tbody>${ips}</tbody></table>`+
    `${r.count>r.ips.length?`<div class="more">and ${r.count-r.ips.length} more</div>`:''}</div></div></td></tr>`;
}
function render(d){
  last=d;
  $('#showing').textContent='· '+d.label;
  const t=d.totals;
  $('#t-d').textContent=fmt(t.down);$('#t-u').textContent=fmt(t.up);
  $('#i-d').textContent=fmt(t.internet_down);$('#i-u').textContent=fmt(t.internet_up);
  $('#l-d').textContent=fmt(t.local_down);$('#l-u').textContent=fmt(t.local_up);
  $('#o-d').textContent=fmt(t.other_down);$('#o-u').textContent=fmt(t.other_up);
  $('#t-t').textContent=fmt(t.down+t.up);$('#i-t').textContent=fmt(t.internet_down+t.internet_up);
  $('#l-t').textContent=fmt(t.local_down+t.local_up);$('#o-t').textContent=fmt(t.other_down+t.other_up);
  chart(d.chart);
  if(st.pin)loadPin();else $('#pin').hidden=true;

  $('#ahead').innerHTML=head(AC,st.sa);
  const grand=Math.max(1,d.apps.reduce((s,a)=>s+a.down+a.up,0));
  const apps=sorted(d.apps,st.sa);
  $('#apps').innerHTML=apps.length?apps.map(a=>{
    const tot=a.down+a.up,pc=tot/grand*100;
    return `<tr class="row ${a.app===st.app?'sel':''}" data-app="${esc(a.app)}">`+
    `<td class="nm"><div class="cell">${appIc(a.app)}<div class="t"><span class="nn">${esc(a.app)}</span></div></div></td>`+
    `<td class="n">${fmt(a.down)}</td><td class="n">${fmt(a.up)}</td><td class="n"><b style="font-weight:600">${fmt(tot)}</b></td>`+
    `<td class="n"><span class="pct">${pc<1&&tot>0?'<1':Math.round(pc)}%<i style="width:${Math.max(1,pc*.4)}px"></i></span></td>`+
    `<td>${mixBar(a)}</td></tr>`}).join('')
    :'<tr><td colspan="6" class="empty">No traffic logged for this period.</td></tr>';

  $('#chip').innerHTML=st.app?`<span class="chip">${esc(st.app)} <button id="clr" aria-label="Clear app filter">×</button></span>`:'';
  $('#rhead').innerHTML=head(RC,st.sr);
  const q=st.q.toLowerCase();
  const all=d.remotes.filter(r=>!q||(r.site+' '+r.remote+' '+r.host+' '+r.apps).toLowerCase().includes(q));
  shown=sorted(all,st.sr).slice(0,MAXROWS);
  $('#remotes').innerHTML=shown.length?shown.map((r,i)=>{
    const [pk,pl]=pillOf(r.scope),main=label(r),open=st.open.has(rkey(r));
    let sub=r.count>1?r.count+' addresses':[r.host&&r.host!==main?r.host:'',main!==r.remote?r.remote:''].filter(Boolean).join(' · ');
    const ap=r.by_app.length>2?r.by_app.length+' apps':r.apps;
    if(ap)sub+=(sub?' · ':'')+ap;
    return `<tr class="row site ${open?'open':''}" data-i="${i}">`+
      `<td class="nm"><div class="cell"><button class="chev" tabindex="-1" aria-label="${open?'Collapse':'Expand'}" aria-expanded="${open}">▶</button>${siteIc(main,r.domain)}`+
      `<div class="t"><span class="nn">${esc(main)}</span><small>${esc(sub)}</small></div></div></td>`+
      `<td><span class="pill ${pk}">${pl}</span></td>`+
      `<td class="n">${fmt(r.down)}</td><td class="n">${fmt(r.up)}</td><td class="n"><b style="font-weight:600">${fmt(r.down+r.up)}</b></td></tr>`+
      (open?detail(r):'')}).join('')
    :'<tr><td colspan="5" class="empty">No connections match.</td></tr>';
  $('#more').textContent=all.length>MAXROWS?`Showing the top ${MAXROWS} of ${all.length}. Sort or filter to narrow it down.`:'';
}

/* ---------- loading & events ---------- */
async function load(){
  if(document.body.classList.contains('inSettings'))return;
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
  st.period=b.dataset.p;st.pin='';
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
$('#remotes').onclick=e=>{const r=e.target.closest('tr.site');if(!r)return;
  const row=shown[+r.dataset.i];if(!row)return;
  const k=rkey(row);st.open.has(k)?st.open.delete(k):st.open.add(k);if(last)render(last)};
$('#chip').onclick=e=>{if(e.target.id==='clr'){st.app='';load()}};
$('#q').oninput=e=>{st.q=e.target.value;if(last)render(last)};
$('#grp').onchange=e=>{st.group=e.target.checked;load()};
$('#ahead').onclick=e=>sortClick(e,'sa');
$('#rhead').onclick=e=>sortClick(e,'sr');
for(const id of ['ahead','rhead'])$('#'+id).onkeydown=e=>{
  if(e.key==='Enter'||e.key===' '){e.preventDefault();sortClick(e,id==='ahead'?'sa':'sr')}};
/* ---------- settings page ---------- */
const POST=(path,body)=>fetch(path,{method:'POST',headers:{'Content-Type':'application/json','X-NetUsage':'1'},
  body:JSON.stringify(body||{})}).then(r=>r.json());
let SP=null,flashT=0;
function flash(msg,err){
  const e=$('#saved');e.textContent=msg;e.className='saved'+(err?' err':'');
  clearTimeout(flashT);flashT=setTimeout(()=>{e.textContent=''},3500);
}
function applyTheme(t){
  try{localStorage.setItem('nu-theme',t)}catch(e){}
  const dark=t==='dark'||(t==='system'&&matchMedia('(prefers-color-scheme: dark)').matches);
  document.documentElement.classList.toggle('dark',dark);
  if(last)render(last);
}
const mq=matchMedia('(prefers-color-scheme: dark)');
const onMq=()=>{let t='system';try{t=localStorage.getItem('nu-theme')||'system'}catch(e){}if(t==='system')applyTheme('system')};
mq.addEventListener?mq.addEventListener('change',onMq):mq.addListener(onMq);
function prettyBackup(n){
  const m=n.match(/^usage-(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})(?:-([a-z-]+))?\.db$/);
  if(!m)return n;
  return `${m[1]}-${m[2]}-${m[3]} ${m[4]}:${m[5]}:${m[6]}`+(m[7]?' · '+m[7].replace(/-/g,' '):'');
}
function fillSettings(d){
  SP=d;const s=d.settings;
  document.querySelectorAll('#s-appearance button').forEach(b=>b.classList.toggle('on',b.dataset.v===s.appearance));
  $('#s-login').checked=d.launch_at_login;
  $('#s-interval').value=String(s.interval);
  $('#s-favicons').checked=s.favicons;
  $('#s-owner').checked=s.lookup_owner;
  $('#s-notify').checked=s.notifications;
  $('#s-gb').value=s.notify_daily_gb;$('#s-gb').disabled=!s.notifications;
  $('#s-retention').value=String(s.retention_days);
  $('#dbinfo').textContent=fmt(d.db.size)+' · '+d.db.path;
  $('#backups').innerHTML=d.backups.length?d.backups.map(b=>
    `<div class="srow sub"><div class="lbl">${esc(prettyBackup(b.name))}<small>${fmt(b.size)}</small></div>`+
    `<button class="btn" data-restore="${esc(b.name)}">Restore…</button>`+
    `<a class="btn" href="/backup/${encodeURIComponent(b.name)}" download>Download</a></div>`).join('')
    :'<div class="srow sub"><div class="lbl"><small>No backups yet.</small></div></div>';
}
async function loadSettings(){
  try{const d=await (await fetch('/api/settings')).json();fillSettings(d);
    let cur='system';try{cur=localStorage.getItem('nu-theme')||'system'}catch(e){}
    if(cur!==d.settings.appearance)applyTheme(d.settings.appearance)}
  catch(e){flash('Could not load settings',true)}
}
async function saveSetting(patch){
  const r=await POST('/api/settings',patch);
  if(r.error){flash(r.error,true);loadSettings();return false}
  fillSettings(r);flash('Saved');return true;
}
$('#s-appearance').onclick=async e=>{const b=e.target.closest('button');if(!b)return;
  applyTheme(b.dataset.v);await saveSetting({appearance:b.dataset.v})};
$('#s-login').onchange=e=>saveSetting({launch_at_login:e.target.checked});
$('#s-interval').onchange=e=>saveSetting({interval:+e.target.value});
$('#s-favicons').onchange=async e=>{if(await saveSetting({favicons:e.target.checked}))iconBad.clear()};
$('#s-owner').onchange=e=>saveSetting({lookup_owner:e.target.checked});
$('#s-notify').onchange=e=>saveSetting({notifications:e.target.checked});
$('#s-gb').onchange=e=>saveSetting({notify_daily_gb:e.target.value});
$('#s-retention').onchange=e=>saveSetting({retention_days:+e.target.value});
$('#s-test').onclick=async()=>{const r=await POST('/api/notify-test');
  flash(r.ok?'Notification sent':'Could not send a notification',!r.ok)};
$('#s-openfolder').onclick=async()=>{const r=await POST('/api/open-backups');if(!r.ok)flash('Could not open the folder',true)};
$('#s-backup').onclick=async()=>{
  const r=await POST('/api/backup');
  if(r.error){flash(r.error,true);return}
  fillSettings(r);flash('Backup saved')};
$('#s-reset').onclick=()=>{$('#resetbox').hidden=false};
$('#s-resetno').onclick=()=>{$('#resetbox').hidden=true};
$('#s-resetyes').onclick=async()=>{
  const r=await POST('/api/reset',{confirm:'reset'});
  $('#resetbox').hidden=true;
  if(r.error){flash(r.error,true);return}
  fillSettings(r);last=null;flash('All data deleted. Backup saved.')};
let cboxFn=null;
function ask(title,sub,yes,fn){
  $('#cbox-t').textContent=title;$('#cbox-s').textContent=sub;$('#cbox-yes').textContent=yes;
  cboxFn=fn;$('#cbox').hidden=false;$('#cbox').scrollIntoView({block:'nearest'});
}
$('#cbox-no').onclick=()=>{$('#cbox').hidden=true;cboxFn=null};
$('#cbox-yes').onclick=()=>{$('#cbox').hidden=true;const f=cboxFn;cboxFn=null;if(f)f()};
$('#backups').onclick=e=>{
  const b=e.target.closest('button[data-restore]');if(!b)return;
  const name=b.dataset.restore;
  ask('Restore the backup from '+prettyBackup(name)+'?',
      'Your current data is replaced by this backup. A copy of the current data is saved first.','Restore',async()=>{
    flash('Restoring…');
    const r=await POST('/api/restore',{name});
    if(r.error){flash(r.error,true);return}
    fillSettings(r);last=null;flash('Backup restored')});
};
function showDbResult(r){
  $('#dbresult').hidden=false;
  $('#dbres-text').textContent=r.ok?'No problems found.':'Problem found: '+r.detail.join(' · ');
  $('#s-repair').hidden=!!r.ok;
}
$('#s-check').onclick=async()=>{
  flash('Checking…');const r=await POST('/api/check-db');
  if(r.error){flash(r.error,true);return}
  showDbResult(r);flash(r.ok?'Database is healthy':'Problem found',!r.ok)};
$('#s-repair').onclick=()=>ask('Repair the database?',
  'Readable data is rescued into a fresh database, and the newest backup fills any gaps. The damaged original is kept.','Repair',async()=>{
  flash('Repairing…');const r=await POST('/api/repair');
  if(r.error){flash(r.error,true);return}
  fillSettings(r);$('#dbresult').hidden=true;last=null;flash('Database repaired')});
$('#s-compact').onclick=async()=>{
  flash('Compacting…');const r=await POST('/api/compact');
  if(r.error){flash(r.error,true);return}
  fillSettings(r);flash('Database is now '+fmt(r.after))};
$('#noticex').onclick=async()=>{await POST('/api/notice-dismiss');$('#notice').hidden=true};
$('#gear').onclick=()=>{location.hash='#settings'};
$('#back').onclick=()=>{history.pushState('',document.title,location.pathname);route()};
function route(){
  const on=location.hash==='#settings';
  document.body.classList.toggle('inSettings',on);
  if(on)loadSettings();else load();
}
window.addEventListener('hashchange',route);
fetch('/api/settings').then(r=>r.json()).then(d=>{
  let cur='system';try{cur=localStorage.getItem('nu-theme')||'system'}catch(e){}
  if(cur!==d.settings.appearance)applyTheme(d.settings.appearance)}).catch(()=>{});
live();route();setInterval(live,2000);setInterval(load,5000);
</script></body></html>
"""

if __name__ == "__main__":
    main()