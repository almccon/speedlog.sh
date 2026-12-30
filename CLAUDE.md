# Speedtest logging project

## Purpose
Run scheduled internet speed tests and log them with details of the
connection used, to diagnose home broadband vs. Wi-Fi problems. Later
goal: collect logs from several always-on machines at different work
locations and plot them.

## Background and decisions
- Replaced sivel/speedtest-cli (archived 2026; Homebrew disabling it)
  with **librespeed-cli** (`brew tap librespeed/tap && brew install librespeed-cli`).
  Ookla's official CLI was tried first but rate-limited aggressively even at
  20-minute intervals. librespeed-cli has no rate limits and needs no license flags.
- librespeed-cli outputs a JSON array; fields are snake_case (`.ping`, `.download`,
  etc.) and bandwidth is already in **Mbps**. Packet loss, ISP name, and client IP
  are not available; those CSV columns stay empty. The `share` URL field is empty
  unless the server supports it.
- Main machine: a macOS laptop that moves between wired Ethernet and
  several Wi-Fi networks, so every log row records which connection it
  used rather than keeping separate logs.
- Home Wi-Fi is a TP-Link Deco mesh. The BSSID identifies which Deco unit
  (and band) the laptop is on; `decoplot.py` works out the unit from it.
  Slow results on a satellite unit with a
  strong signal may mean weak wireless backhaul to the main unit.

## speedlog.sh
- Runs from **root's crontab** (`sudo crontab -e`), because `wdutil info`
  needs root to report Wi-Fi details.
- Test 2-3 times an hour per machine at most, to go easy on the free LibreSpeed
  servers (a test runs about 30 seconds and can move well over 100 MB). Stagger the
  machines: tests that overlap split the connection and both look slow. Minutes
  as of Dec 30, 2026: machine 5: 0,30; machine 2: 5,35;
  machine 3: 9,27,45; machine 4: 20,50.
- Appends one CSV row per run to `/Users/<OWNER>/speedlog/<hostname>.csv`.
- Columns: timestamp (UTC), link (wired/wifi/none), iface, ssid, bssid,
  rssi_dbm, noise_dbm, channel, tx_rate_mbps, ping_ms, jitter_ms,
  packet_loss_pct, down_mbps, up_mbps, server, isp, result_url.
- Failed tests are logged as rows with server = "FAILED" (network error or no link).
- Requires `jq` (built into macOS 15+, else Homebrew).
- Known caveats: recent macOS may show SSID/BSSID as `<redacted>`; cron
  may need Full Disk Access; no tests run while the laptop sleeps.
- Tested and working on wired and Wi-Fi. SSID/BSSID use `ipconfig getsummary`
  (requires `sudo ipconfig setverbose 1` once — persists across reboots); signal
  metrics (RSSI, noise, channel, tx rate) still come from `wdutil info`.

## decolog.py
- Python script (needs `tplinkrouterc6u`; see `requirements.txt`) that runs on a
  machine on the home network, from a user crontab **every minute**.
- Signs in to the main Deco's local web API with the library's `TPLinkDecoClient`.
  Log fetch mirrors the web UI (`webpages/modules/advanced/system/sysLog/models.js`):
  1. encrypted `admin/log_export?form=feedback_log` with
     `{"operation":"build","level":8}` (8 = ALL; without this the export is a stale snapshot),
  2. plain GET `admin/log_export?form=save_log&operation=save` with the session's
     `stok` and `sysauth` cookie, which returns a tar.gz containing `syslog.log`.
- The Deco log buffer holds only 2–4 minutes, because TP-Link cloud-auth (`tpap`)
  writes about 1,000 lines a minute (including certificates and tokens). Those
  lines are filtered out (`DEFAULT_DROP`). New entries are appended to
  `deco-syslog-YYYY-MM-DD.log` (earlier days are gzipped). A `# GAP` line marks a
  fetch with no overlap, meaning entries were lost.
- Every 10 minutes (`snapshot_minutes`) it also logs `deco-nodes.csv` (one row
  per unit: role, `group_status`, parent, backhaul signal and rates) and
  `deco-clients.csv` (which unit each client is on, via `client_list` queried
  per unit MAC).
- About once a day per unit it logs `deco-firmware.csv`: current version, newest
  version, and `update_available` (yes/no). It sends `{"operation":"check"}` to
  `admin/cloud?form=firmware_status`, as the web UI's Check for Upgrades does.
  That endpoint also accepts `upgrade`; never send it. Offline units can't be
  checked, so they get their turn when they reconnect. `--check-firmware` checks now.
- Config: `~/.config/decolog/decolog.conf` (template: `decolog.conf.example`).
  Output defaults to `~/Dropbox/speedlog/deco-<hostname>/`.
- The Deco allows one admin session at a time, so each run signs out and will
  log out anyone using the web admin page.
- This Claude session's shell can't reach the LAN ("No route to host"). Run live
  tests through the user's Terminal panel instead.
- First findings (Dec 21, 2026): units are BE25s, except one BE25-Outdoor, whose
  firmware has its own version numbers, so it normally differs from the others. Satellites
  flip between `connected` and
  `disconnected` over minutes.

## decoplot.py
- Standard-library Python; draws `decolog.py`'s output and the speed tests as
  one SVG: `decoplot.py [--hours 72] OUTPUT.svg LOGDIR [LOGDIR ...]`.
- Top row: speed tests, one panel per machine, read automatically from the CSVs
  in LOGDIR's parent folder. Tests on any Wi-Fi network other than the machine's
  most-used one are left out, and so are tests with no connection (link `none`)
  if the machine was last seen on another Wi-Fi network. Wired tests are all kept.
- Row order: main unit, then the names in `station-order.txt` (LOGDIR's parent
  folder, one per line), then any others alphabetically.
- Machine labels come from `device-names.txt` in LOGDIR's parent folder (lines of
  `hostname = description`; default is the hostname). It lives with the logs, not
  in the repo. Update it when the user says a machine has moved. A name applies
  to the machine's whole history. Keep names unique.
- Speed test dots are colored by download speed: green at 80 Mbps and up, through
  yellow at 50, to red at 20 and below (`SPEED_COLORS`). The cable plan's best is
  about 100 Mbps; change the thresholds if the plan changes.
- Under each Wi-Fi machine's panel is the Deco unit it was using, with a tick at each
  change; tests on 2.4 GHz are diamonds. Both come from the BSSID in the speed log: a
  unit's MAC address plus 2 is its 2.4 GHz network, plus 3 is its 5 GHz one, and the
  first byte varies (`access_point`). BSSIDs themselves are never written to the chart.
- Then one row per Deco unit (main unit first): status strip, client count, and
  5 GHz backhaul link rate (satellites) or devices that switched units since the
  last snapshot (main unit). Separate small panels, never two y-axes on one.
- Black "unreachable" = 3 or more failed polls in a row. It means the *logging
  machine* couldn't reach the main unit, so it can also be that machine's own
  Wi-Fi or the satellite it's on. Gray bands carry it through every row.
- Each logging machine is judged separately. Failed polls don't count if another
  logger got through within 200 seconds, or if a normally wired logger had no
  network connection (link `none` in its speed tests). Wi-Fi loggers are never
  excused that way, because losing Wi-Fi may be the outage itself. The logger's
  speed tests are matched by name: `deco-<hostname>/` and `<hostname>.csv`.
- Dashed line = main unit restart, detected from a new `awn` process ID in the
  system log.
- Amber "degraded" = connected but offline to the internet, or on wireless
  backhaul with signal level 0-1 or no 5 GHz rate. "No data" = no snapshot for
  over 15 minutes.
- Firmware: a red line at the top names units with an update available, and each
  row shows its version. "Not checked" = no check in the last 3 days, or none
  since the version changed.
- Drops between the 10-minute snapshots don't show up.
- Log entries that are NOT evidence of outages: `nrd` disassociations of the main
  unit's own MAC, and `conn-indicator` OFFLINE -> ONLINE at :05 past every tenth
  minute (a routine daemon restart).

## speedplot.py and plotscript
- `speedplot.py LOG.csv [LOG.csv ...]` draws one speed test chart per network:
  `<hostname>.csv` -> `<hostname>-<network>.svg` (all Ethernet tests share
  `-wired`). It splits the log and runs `plotscript` (gnuplot) on each part.
- Runs from the user crontab every minute; it redraws only charts whose log changed.
- Failed tests are counted in the title but not drawn. Tests with link `none`
  belong to no network and are left out, as are networks with fewer than 2
  successful tests. Lines break when a network goes unused for over 24 hours.
- `plotscript` still works directly on a whole CSV, with all networks mixed.

## Which machine does what (as of Dec 30, 2026)
This repo is public. Refer to machines by number here, and keep hostnames, network
names, station names, and locations out of code, notes, and commit messages. The key
is in the comments of `device-names.txt`, next to the logs.
- Machine 1 (Linux laptop): retired Dec 27, 2026; its logs stay on the charts. If it's
  ever turned on again, remove its cron jobs first: they use machine 5's test times and
  would start a second `decolog.py`.
- Machine 2 (Linux, Wi-Fi): speed tests only, from a separate `speedlog` account. The
  main account's home folder is encrypted (eCryptfs) and locked until someone signs in,
  so after a restart cron couldn't reach the script and nothing was logged.
- Machine 3 (macOS, must stay awake): speed tests; every 10 minutes it copies the
  Linux machines' `~/Dropbox/speedlog/` with rsync over SSH, then draws `deco.svg` two
  minutes later. The Linux machines don't run Dropbox.
- Machine 4 (macOS, roaming): speed tests and `speedplot.py`, so the per-network charts
  update only while it's awake.
- Machine 5 (Linux, no desktop, wired to the main Deco, always on): speed tests, and the
  only machine that runs `decolog.py`. A systemd service, `power-on.service`, makes it
  start by itself after a power outage.
- Only one machine should copy the logs and draw `deco.svg`, because they all write to
  the same Dropbox folder.

### Cron on Linux: what goes wrong
- Debian's cron may not search `/usr/local/bin`, where `librespeed-cli` is. Put a `PATH=`
  line at the top of the crontab.
- After renaming a machine, sign in to it once by hand from machine 3, or its copy may
  fail because the new name isn't in `known_hosts`. Rename its log files to match, too.

### Cron on macOS: what goes wrong
- No `flock`; use `/usr/bin/lockf -s -t 0 -k LOCKFILE COMMAND`.
- Errors go to local mail: `tail -40 /var/mail/$USER`.
- `Permission denied (publickey)` although it works in Terminal: cron has no SSH agent,
  and `~/.ssh/config` may pick another key. Name a key without a passphrase
  (`ssh -i /Users/<OWNER>/.ssh/id_ed25519`), and install that one with
  `ssh-copy-id -f -i KEY.pub`. Test with `env -i HOME="$HOME" PATH=/usr/bin:/bin ssh ...`.
- `Resource deadlock avoided`: probably a Dropbox file that is online-only. Set the
  `speedlog` folder to "Make available offline" in Finder.
- Saving a crontab can hang until a macOS permission pop-up is answered. Check with
  `crontab -l` afterward.

## Privacy
Never commit log files (`*.csv`, `speedlog/` are in `.gitignore`).
BSSIDs can be geolocated via public Wi-Fi databases.

## Planned next steps
1. Done: Deco units are identified from BSSIDs (see decoplot.py).
2. Split the speed test charts by BSSID as well as by network (`plotscript` is
   adapted from ansemjo/speedtest-plotter).
3. Later: a hub machine (old Intel Mac Mini running Debian/Ubuntu Server,
   or a small VPS) that receives logs from remote machines via rsync over
   SSH (old OS X machines can't use Dropbox anymore), optionally pushes
   them to Dropbox with rclone, and generates plots.
