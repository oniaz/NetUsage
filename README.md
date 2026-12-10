# NetUsage

A small network usage monitor for macOS. It logs how much data each app uses, shows live speeds in the menu bar, and gives you a dashboard in your browser with history, date ranges and per-site breakdowns.

Everything runs locally. No accounts, no cloud, no packet capture, and no `sudo`.

Built and tested on **macOS 12.7.6 (Monterey)** on a 2014 Mac mini.

## Features

- **Menu bar item** with live download and upload speed, plus totals for this session, today and the last 7 days, and your top apps today.
- **Dashboard** at `http://localhost:8765`:
  - Live speed graph for the last 5 minutes.
  - Periods: this session, today, yesterday, 7 days, 30 days, this month, all time, or **any date range you pick**.
  - Chart of usage over time (hourly, daily or monthly depending on the range).
  - **Per-app** usage: download, upload, internet vs local network.
  - **Connections**: where each app talks to, with site names like *YouTube*, *Netflix* or *Akamai CDN*, and an option to group all addresses of the same site.
  - Click any column header to sort. Click an app to see only its connections.
- **Internet vs local network**: each connection is labelled by its remote address, so traffic to your router, NAS or printer is kept separate from internet traffic.
- **Runs in the background**, survives closing Terminal, and can start at login.

## How it works

macOS ships a tool called `nettop` that reports bytes per process and per connection. NetUsage samples it every 2 seconds and stores the deltas in a local SQLite database (`~/NetUsage/usage.db`). A tiny web server on `localhost` serves the dashboard, and the menu bar item is built with [rumps](https://github.com/jaredks/rumps).

## Requirements

- macOS (developed on 12.7.6)
- Python 3
- [`rumps`](https://pypi.org/project/rumps/) for the menu bar item. Without it the app still logs data and serves the dashboard, just with no menu bar item.

## Install

Keeping everything in `~/NetUsage` works well, because that is where the database lives:

```bash
mkdir -p ~/NetUsage
cd ~/NetUsage
# put netusage_app.py in this folder, then:
python3 -m venv netusage-env
source netusage-env/bin/activate
pip install rumps
```

## Usage

Always activate the virtual environment first, because it is what provides `rumps`:

```bash
cd ~/NetUsage
source netusage-env/bin/activate
```

| Command | What it does |
|---|---|
| `python3 netusage_app.py` | Run in this Terminal window (stops when you close it) |
| `python3 netusage_app.py start` | Run in the background. Safe to close Terminal |
| `python3 netusage_app.py stop` | Stop the background copy |
| `python3 netusage_app.py install-autostart` | Start automatically at every login |
| `python3 netusage_app.py uninstall-autostart` | Remove autostart |

Options (work with `run`, `start` and `install-autostart`):

| Option | What it does |
|---|---|
| `--headless` | No menu bar item, dashboard only |
| `--open` | Open the dashboard in your browser at start |
| `--lookup-owner` | Name IPs that have no hostname (see Privacy below) |

You can also quit from the menu bar with **Quit NetUsage**.

### Start at login

```bash
cd ~/NetUsage
source netusage-env/bin/activate
python3 netusage_app.py stop
python3 netusage_app.py install-autostart
```

The login item remembers the script's location and the Python from the active virtual environment. If you move the script or the venv, run `install-autostart` again from the new place.

## Where things are stored

| Path | Contents |
|---|---|
| `~/NetUsage/usage.db` | The SQLite database (all your history) |
| `~/NetUsage/netusage.log` | Output of the background copy. Look here if something goes wrong |
| `~/Library/LaunchAgents/com.netusage.app.plist` | The login item, if you installed autostart |

## Notes and limits

- **It only counts while it is running.** There is no history from before you first started it.
- **Local vs internet** is decided by the remote IP address. Private ranges, link-local, multicast and similar count as local. VPN and Tailscale addresses (100.x) also count as local, since they are not public IPs.
- **"Unattributed"** is traffic from connections that opened and closed between two samples, or sockets with no fixed remote address. It can't be tied to a site.
- **Site names** come from reverse DNS plus a built-in list of well-known domains. It is a hint, not proof. For example, Google's own servers show as "Google (can include YouTube)" because the name can't tell YouTube, Gmail and Search apart. Plenty of IPs have no reverse DNS at all and stay as plain IPs.
- **Browser helper processes** (for example "Google Chrome Helper") are merged into their parent app.
- **The hourly chart** only has data from when you first ran a version that records it. Older days show in daily charts as normal.
- **nettop output differs between macOS versions.** The parser reads columns by name from the header line. If you see no data on another macOS version, run the command below and check that the output has `bytes_in` and `bytes_out` columns:
  ```bash
  nettop -L 2 -s 2 -d -x -n -J bytes_in,bytes_out | head -20
  ```

## Privacy

- The dashboard only listens on `127.0.0.1`, so other devices on your network can't open it.
- Hostnames are looked up with normal reverse DNS, using your own DNS settings.
- `--lookup-owner` is **off by default**. When on, IPs that have no hostname are sent to [rdap.org](https://rdap.org) to find out which organisation owns them. Leave it off if you don't want that.

## Troubleshooting

- **No menu bar item:** `rumps` isn't installed in the Python you launched with. Activate the venv and try again. Check `~/NetUsage/netusage.log`.
- **"Port 8765 is already in use":** NetUsage is probably already running. Open `http://localhost:8765`, or run `stop`.
- **"database is locked" errors:** only one copy should be running. Run `stop`, then start it again.
- **Dashboard is empty:** numbers appear a few seconds after startup. Check the status line at the top right of the dashboard.

## Uninstall

```bash
python3 netusage_app.py uninstall-autostart
python3 netusage_app.py stop
rm -rf ~/NetUsage        # also deletes your history
```

## License

Add the license of your choice here.
