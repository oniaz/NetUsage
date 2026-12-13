# NetUsage

A network usage monitor for macOS. It logs how much data each app uses, shows live speeds in the menu bar, and gives you a dashboard in your browser with history, date ranges, charts and a breakdown by app and by website.

Everything runs locally. No account, no cloud service, no packet capture and no `sudo`.

Developed on **macOS 12.7.6 (Monterey)** on an Intel Mac mini.

## Features

**Menu bar**
- Live download and upload speed.
- Totals for this session, today and the last 7 days.
- Your top 6 apps this session, with their icons.
- *Open dashboard*, *Settings…* and *Quit*. There is no Dock icon.

**Dashboard** (`http://localhost:8765`)
- **Overview**: current speed, plus download and upload shown separately for *Total*, *Internet*, *Local network* and *Unattributed* traffic.
- **Periods**: this session, today, yesterday, 7 days, 30 days, this month, all time, or any custom date range.
- **Chart**: bars by hour, day or month. Hover a bar to see the top apps and connections for that moment. Click a bar to pin the full breakdown under the chart.
- **Active now**: which apps are using the network this second, with their speeds.
- **Apps**: download, upload, total and share of overall usage for each app, with a small internet/local mix bar. Every column sorts.
- **Connections**: service names and icons (YouTube, Netflix, Spotify…). Click a row to see which apps connected to it and the individual IP addresses. Group by site, filter by internet or local, and search.
- Light, dark or automatic appearance.

**Settings page**
- Appearance, launch at login, sampling interval (1, 2, 5 or 10 seconds).
- Website icons and owner lookups on or off.
- A daily usage alert as a macOS notification.
- How long to keep history.
- Database tools: backup, restore, check, repair, compact and reset.

## How it works

macOS ships a tool called `nettop` that reports bytes per process and per connection. NetUsage samples it every couple of seconds and stores the totals in a local SQLite database. A small web server bound to `localhost` serves the dashboard, and the menu bar item is built with [rumps](https://github.com/jaredks/rumps).

## Requirements

- macOS (developed on 12.7.6)
- Python 3
- [`rumps`](https://pypi.org/project/rumps/) for the menu bar item. Without it NetUsage still logs data and serves the dashboard, just with no menu bar item.
- Optional: `certifi`, if Python on your Mac can't verify HTTPS certificates (needed for website icons and owner lookups).

## Install

Keeping everything in `~/NetUsage` works well, because that is where the data lives:

```bash
mkdir -p ~/NetUsage
cd ~/NetUsage
# put netusage_app.py in this folder, then:
python3 -m venv netusage-env
source netusage-env/bin/activate
pip install rumps
```

## Usage

Activate the virtual environment first, because it is what provides `rumps`:

```bash
cd ~/NetUsage
source netusage-env/bin/activate
```

| Command | What it does |
|---|---|
| `python3 netusage_app.py` | Run in this Terminal window (stops when you close it) |
| `python3 netusage_app.py start` | Run in the background. Safe to close Terminal |
| `python3 netusage_app.py stop` | Stop the background copy |
| `python3 netusage_app.py build-app` | Create `NetUsage.app` (see below) |
| `python3 netusage_app.py install-autostart` | Start automatically at every login |
| `python3 netusage_app.py uninstall-autostart` | Remove autostart |

Options:

| Option | What it does |
|---|---|
| `--headless` | No menu bar item, dashboard only |
| `--open` | Open the dashboard in your browser at start |
| `--lookup-owner` | Turn on owner lookups and remember it (see Privacy) |
| `--no-favicons` | Turn off website icons and remember it |

You can also quit from the menu bar with **Quit NetUsage**. Most options live on the Settings page, so you rarely need the flags.

### A real Mac app

```bash
python3 netusage_app.py build-app            # creates ~/Applications/NetUsage.app
python3 netusage_app.py build-app --dest /Applications
```

This creates a double-clickable `NetUsage.app` with its own icon. Open it from Finder or Spotlight and NetUsage appears in the menu bar. Opening it again while it runs opens the dashboard.

The app is a small launcher that points at your script and your Python. If you move either one, run `build-app` again. To remove it, delete `NetUsage.app`.

### Start at login

Turn on **Launch at login** in Settings, or run:

```bash
python3 netusage_app.py install-autostart
```

You can also drag `NetUsage.app` into System Settings › Login Items.

## Backups, restore and repair

- **Back up now** saves a copy of the database in `~/NetUsage/backups`. The 15 newest are kept.
- **Restore** replaces your current data with a backup. Your current data is backed up first.
- **Reset** deletes all logged usage, after saving a backup.
- **Check** tests the database for damage. **Compact** shrinks the file after deleting old data.
- **Automatic repair**: if the database is damaged (for example after a power cut), NetUsage notices at startup or on the periodic check. It sets the damaged file aside as `usage.db.damaged-…`, rescues every readable record into a fresh database, and fills any gaps from your newest backup. A banner tells you what happened. Backups made before your last reset are never merged back in.

## Where things are stored

| Path | Contents |
|---|---|
| `~/NetUsage/usage.db` | The database (all your history) |
| `~/NetUsage/settings.json` | Your settings |
| `~/NetUsage/backups/` | Database backups |
| `~/NetUsage/icons/` | Cached app icons and website icons |
| `~/NetUsage/netusage.log` | Output of the background copy. Look here if something goes wrong |
| `~/NetUsage/usage.db.damaged-*` | Damaged databases kept after a repair (the 3 newest) |
| `~/Library/LaunchAgents/com.netusage.app.plist` | The login item, if enabled |

## Notes and limits

- **It only counts while it is running.** There is no history from before you first started it.
- **Local vs internet** is decided by the remote IP address. Private ranges, link-local, multicast and similar count as local. VPN and Tailscale addresses (100.x) also count as local.
- **"Unattributed"** is traffic from connections that opened and closed between two samples, or sockets with no fixed remote address. It can't be tied to a site.
- **Site names** come from reverse DNS plus a built-in list of well-known domains. They are hints, not proof. For example, Google's own servers show as "Google (can include YouTube)", because the name can't tell YouTube, Gmail and Search apart. Many IPs have no reverse DNS at all and stay as plain IPs.
- **Browser helper processes** (like "Google Chrome Helper") are merged into their parent app.
- **Per-hour detail** (the apps and connections behind each hourly bar) is kept for 30 days. Older hours show totals only. Daily and monthly detail is kept as long as your history is.
- **A history limit is permanent.** If you choose a retention period, older days are deleted automatically.
- **nettop output differs between macOS versions.** The parser reads columns by name from the header line. If you see no data on another macOS version, run this and check the output has `bytes_in` and `bytes_out` columns:
  ```bash
  nettop -L 2 -s 2 -d -x -n -J bytes_in,bytes_out | head -20
  ```

## Privacy

- The dashboard only listens on `127.0.0.1`, so other devices on your network can't open it. Only the dashboard itself can change settings or touch your data.
- **Website icons** (on by default): each site's icon is downloaded once from `icons.duckduckgo.com` and cached. This tells DuckDuckGo the domain names you connect to. Turn it off in Settings or with `--no-favicons`.
- **Owner lookups** (off by default): IPs with no hostname are sent to [rdap.org](https://rdap.org) to find out who owns them. Turn it on in Settings or with `--lookup-owner`.
- **Notifications** are sent through macOS and appear as coming from "Script Editor". If nothing shows, allow it in System Settings › Notifications.

## Troubleshooting

- **No menu bar item:** `rumps` isn't installed in the Python you launched with. Activate the venv and try again, then check `~/NetUsage/netusage.log`.
- **"Port 8765 is already in use":** NetUsage is probably already running. Open `http://localhost:8765`, or run `stop`.
- **No website icons:** the machine may be offline, or Python can't verify HTTPS certificates. Try `pip install certifi` in the venv and restart.
- **Dashboard is empty:** numbers appear a few seconds after startup. Check the status line at the top right of the dashboard.
- **The status says the database is damaged:** NetUsage repairs it by itself. See *Backups, restore and repair* above.

## Uninstall

```bash
python3 netusage_app.py uninstall-autostart
python3 netusage_app.py stop
rm -rf ~/Applications/NetUsage.app    # if you built the app
rm -rf ~/NetUsage                     # also deletes your history and backups
```

## License

Add the license of your choice here.
