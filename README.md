# NetUsage

A lightweight network usage monitor for macOS.

NetUsage tracks how much data each application sends and receives, displays live network speeds in your menu bar, and provides a local web dashboard for exploring your network activity.

See where your bandwidth goes, compare usage across applications and websites, and keep track of your usage over time.

**Your usage history stays on your Mac.** No account, cloud service, packet capture, or administrator privileges required.

## Features

### Menu Bar

- Live download and upload speeds.
- Data usage totals for the current session, today, and the last 7 days.
- Your top 6 applications for the current session, displayed with their icons.
- Quick access to the dashboard and settings.
- Runs without a Dock icon.

### Web Dashboard

Available locally at `http://localhost:8765`.

**Overview**
- Current download and upload speeds.
- Total download and upload usage.
- Separate breakdowns for internet, local network, and unattributed traffic.

**Usage History**
- Presets for the current session, today, yesterday, the last 7 days, the last 30 days, this month, and all time.
- Custom date ranges.
- Interactive charts with hourly, daily, and monthly views.
- Hover over a chart bar to inspect its usage breakdown.
- Click a bar to pin its detailed breakdown below the chart.

**Active Apps**
- See which applications are currently using the network.
- View their live download and upload speeds.

**App Breakdown**
- Download, upload, and total usage per application.
- Percentage of overall usage.
- Internet versus local network breakdown.
- Sortable columns.
- Select an application to filter its connections.

**Connections**
- Identify websites and services associated with network connections, such as YouTube, Netflix, Spotify, Discord, and more.
- Group IP addresses by their associated website or service.
- Expand a connection to see which applications accessed it and the individual IP addresses.
- Filter by internet or local traffic.
- Search and sort connections.

**Appearance**
- Light, dark, or automatic theme.

### Settings

- Appearance preferences.
- Launch at login.
- Sampling interval (1, 2, 5, or 10 seconds).
- Website icons on or off.
- IP owner lookups on or off.
- Daily internet usage alerts through macOS notifications.
- Configurable daily usage threshold.
- Automatic history retention.
- Database backup, restore, integrity checks, repair, compaction, and reset.

## How It Works

NetUsage uses macOS's built-in `nettop` utility to collect network traffic statistics by application and remote connection.

It periodically samples the reported byte counts, calculates usage between samples, and stores the results in a local SQLite database.

A lightweight local HTTP server powers the dashboard, while the menu bar interface is provided by [rumps](https://github.com/jaredks/rumps/).

NetUsage does not capture packet contents. It works with the traffic statistics reported by macOS.

## Requirements

- macOS. Developed and tested on macOS 12.7.6 Monterey.
- Python 3.
- [`rumps`](https://pypi.org/project/rumps/) for the menu bar interface.
- Optional: [`certifi`](https://pypi.org/project/certifi/) if Python cannot verify HTTPS certificates. Used for website icons and IP owner lookups.

Without `rumps`, NetUsage can still collect usage data and serve the dashboard in headless mode.

## Installation

NetUsage is distributed as a single Python script: `netusage_app.py`.

Download it directly from the repository:

```bash
mkdir -p ~/NetUsage
cd ~/NetUsage

curl -L https://raw.githubusercontent.com/oniaz/NetUsage/main/netusage_app.py -o netusage_app.py
```

Create a Python virtual environment and install the menu bar dependency:

```bash
python3 -m venv netusage-env
source netusage-env/bin/activate
pip install rumps
```

## Usage

Activate the virtual environment before running NetUsage:

```bash
cd ~/NetUsage
source netusage-env/bin/activate
```

### Run NetUsage

```bash
python3 netusage_app.py
```

NetUsage starts collecting traffic, adds an item to the menu bar, and makes the dashboard available at:

`http://localhost:8765`

### Commands

| Command | Description |
|---|---|
| `python3 netusage_app.py` | Run in the current Terminal session. |
| `python3 netusage_app.py start` | Start in the background. Safe to close Terminal. |
| `python3 netusage_app.py stop` | Stop the background process. |
| `python3 netusage_app.py build-app` | Generate a clickable macOS application launcher. |
| `python3 netusage_app.py install-autostart` | Enable automatic startup at login and start NetUsage. |
| `python3 netusage_app.py uninstall-autostart` | Remove automatic startup. |

### Options

| Option | Description |
|---|---|
| `--headless` | Run without the menu bar interface. |
| `--open` | Open the dashboard in your browser on startup. |
| `--lookup-owner` | Enable IP owner lookups and save the preference. |
| `--no-favicons` | Disable website icons and save the preference. |

Most options can also be configured through the Settings page.

You can quit NetUsage directly from the menu bar using **Quit NetUsage**.

### Create a macOS App

If you prefer opening NetUsage from Finder or Spotlight instead of Terminal, you can generate a clickable `NetUsage.app` launcher:

```bash
python3 netusage_app.py build-app
```

By default, it is created in `~/Applications/NetUsage.app`.

To choose another destination:

```bash
python3 netusage_app.py build-app --dest /Applications
```

Open the generated app to launch NetUsage in the menu bar. Opening it again while NetUsage is already running opens the dashboard.

**Note:** The generated app is a launcher, not a self-contained application. It references your existing Python installation and `netusage_app.py`. If either is moved, run `build-app` again.

### Launch at Login

Enable **Launch at login** in Settings, or run:

```bash
python3 netusage_app.py install-autostart
```

Alternatively, add `NetUsage.app` to System Settings → Login Items.

## Data Management

NetUsage includes tools to manage and protect your usage history.

### Backups

- **Back up now:** Saves a copy of the database to `~/NetUsage/backups`.
- **Download:** Download individual backups from the Settings page.
- **Restore:** Replace your current database with a previous backup. Your current data is backed up first.
- The 15 most recent backups are retained automatically.

### Database Maintenance

- **Check:** Performs a thorough integrity check of the database.
- **Repair:** Attempts to recover readable records from a damaged database.
- **Compact:** Reclaims database space.
- **Reset:** Deletes all logged usage after saving a backup.

### Automatic Database Recovery

NetUsage checks the database at startup and periodically while running. If corruption is detected, it attempts automatic recovery.

The recovery process:

1. Preserves the damaged database.
2. Creates a fresh database.
3. Rescues readable records from the damaged database.
4. Fills missing data from the newest eligible healthy backup, where possible.
5. Displays a notification in the dashboard explaining what was recovered.

The three most recent damaged database files are retained.

Backups made before your most recent reset are excluded from automatic recovery to prevent previously deleted history from reappearing.

## Data Storage

All application data is stored locally in `~/NetUsage`.

| Path | Contents |
|---|---|
| `~/NetUsage/usage.db` | SQLite database containing usage history. |
| `~/NetUsage/settings.json` | Application settings. |
| `~/NetUsage/backups/` | Database backups. |
| `~/NetUsage/icons/` | Cached application and website icons. |
| `~/NetUsage/netusage.log` | Background process logs. |
| `~/NetUsage/usage.db.damaged-*` | Preserved databases from automatic recovery. |
| `~/Library/LaunchAgents/com.netusage.app.plist` | Login configuration, if enabled. |

## Notes & Limitations

**Usage collection**
- **Only records while running:** NetUsage cannot recover usage history from before it was started.
- **Sampling interval:** Traffic is sampled every 2 seconds by default. Shorter intervals provide more frequent measurements but use somewhat more CPU.
- **Process attribution:** Usage is attributed to the application processes reported by `nettop`. Browser helper processes are grouped under their parent application name.
- **Loopback traffic:** Loopback connections are excluded from usage totals.

**Traffic classification**
- **Internet versus local:** Classification is based on the remote IP address. Globally routable addresses are classified as internet traffic; non-global addresses are generally classified as local.
- **VPN addresses:** VPN and Tailscale addresses are classified according to their IP address ranges, which can mean they appear as local traffic.
- **Unattributed traffic:** Some connections close between sampling intervals, while others do not expose a fixed remote address. Their traffic cannot always be associated with a specific website or connection.

**Website identification**
- **Best-effort identification:** Website and service names are inferred using reverse DNS and a built-in list of known domains.
- **Shared infrastructure:** Different services can share IP addresses. For example, Google's infrastructure may appear as "Google (can include YouTube)" because an IP address alone cannot always distinguish individual services.
- **Unidentified addresses:** Some IP addresses have no reverse DNS hostname and remain displayed as IP addresses unless owner lookups are enabled.
- **Owner lookups:** RDAP information identifies the registered network or organization, not necessarily the actual website using an address.

**History retention**
- Detailed application and connection information for individual hours is retained for 30 days.
- Older hourly records retain usage totals but not their detailed breakdowns.
- Daily and monthly usage details are retained according to your history settings.
- Retention can be set to forever, 30 days, 90 days, 180 days, or 365 days.
- When a retention limit is configured, older records are deleted automatically.

**macOS compatibility**

`nettop` output can differ between macOS versions. NetUsage reads the required columns by name from the command output.

If NetUsage does not record traffic on your system, check whether the required columns are available:

```bash
nettop -L 2 -s 2 -d -x -n -J bytes_in,bytes_out | head -20
```

The output should include `bytes_in` and `bytes_out`.

NetUsage has been developed and tested on macOS 12.7.6 Monterey. Compatibility with other versions has not been independently verified.

## Privacy

NetUsage is designed to keep your network usage history on your device.

- **Local dashboard:** The web server listens on `127.0.0.1` only. Other devices on your network cannot directly access the dashboard.
- **Local database:** Usage history, settings, and cached icons are stored on your Mac. No cloud account or remote database is involved.
- **No packet capture:** NetUsage reads traffic statistics from `nettop`; it does not inspect packet contents.

Some optional features make external requests:

**Website icons**

Enabled by default. Website icons are downloaded from [DuckDuckGo's favicon service](https://icons.duckduckgo.com/) and cached locally.

This exposes the requested domain names to DuckDuckGo.

Disable this feature in Settings or with `--no-favicons`.

**IP owner lookups**

Disabled by default. When enabled, IP addresses without hostnames are sent to [rdap.org](https://rdap.org/) to identify their registered owners.

Disable or enable this feature in Settings or with `--lookup-owner`.

**Notifications**

Daily usage alerts are delivered through macOS notifications. They may appear under "Script Editor" in System Settings → Notifications.

Notifications are disabled by default.

## Troubleshooting

| Issue | What to check |
|---|---|
| No menu bar item | Make sure `rumps` is installed in the active Python environment. Check `~/NetUsage/netusage.log`. |
| Port 8765 is already in use | NetUsage may already be running. Open `http://localhost:8765` or run `python3 netusage_app.py stop`. |
| Dashboard is empty | Allow a few seconds for the first samples. Check the dashboard's status indicator. |
| No website icons | Check your internet connection and HTTPS certificate configuration. Try `pip install certifi` in your virtual environment. |
| IP addresses have no names | Reverse DNS may not provide a hostname. Optionally enable IP owner lookups in Settings. |
| Daily notifications do not appear | Check that notifications are enabled in NetUsage and that macOS allows notifications from Script Editor. |
| Database corruption warning | NetUsage attempts automatic recovery. See [Data Management](#data-management). |

## Uninstall

First, activate the virtual environment and remove automatic startup:

```bash
cd ~/NetUsage
source netusage-env/bin/activate

python3 netusage_app.py uninstall-autostart
python3 netusage_app.py stop
```

If you generated the application launcher:

```bash
rm -rf ~/Applications/NetUsage.app
```

To remove NetUsage completely, including its database, usage history, settings, and backups:

```bash
rm -rf ~/NetUsage
```

**Warning:** This permanently deletes all stored NetUsage data.

## License

NetUsage is licensed under the [PolyForm Noncommercial License 1.0.0](https://polyformproject.org/licenses/noncommercial/1.0.0/).

You may use, modify, and share NetUsage for noncommercial purposes, subject to the terms of the license.

Commercial use is not permitted.