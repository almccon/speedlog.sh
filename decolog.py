#!/usr/bin/env python3
"""decolog.py — poll a TP-Link Deco mesh for its system log and connection state.

Each run signs in to the main Deco's local web API (the same one the
tplinkdeco.net admin page uses), then:

  1. Downloads the system log (Advanced > System > System Log > Save to Local)
     and appends only entries not seen on the previous run to
     deco-syslog-YYYY-MM-DD.log (earlier days are gzipped),
     minus the noisy tpap cloud-auth chatter (see drop_pattern). The log
     buffer holds only 2-4 minutes because of that chatter, so run this every
     minute; a '# GAP' line in the log marks a fetch that missed entries.
  2. Every snapshot_minutes (default 10), appends one row per Deco unit to
     deco-nodes.csv (role, uplink/parent, backhaul signal and link rates,
     internet status)...
  3. ...and one row per online client to deco-clients.csv, recording which
     Deco unit it is attached to and on which band.
  4. About once a day per unit, asks TP-Link (through the Deco) whether newer
     firmware is available and appends the answer to deco-firmware.csv. This
     only checks; it never downloads or installs anything.

Then it signs out: the Deco allows only one admin session at a time, so a
run will also kick you out of the web admin page if you have it open.

Must run on a machine on the home network. Setup:

    python3 -m venv .venv
    .venv/bin/pip install -r requirements.txt
    mkdir -p ~/.config/decolog
    cp decolog.conf.example ~/.config/decolog/decolog.conf
    chmod 600 ~/.config/decolog/decolog.conf   # then edit in the password

Cron (user crontab, no root needed):

    * * * * * /path/to/repo/.venv/bin/python /path/to/repo/decolog.py

Use --debug to print what the log export returned, if it comes back empty.
"""

import argparse
import configparser
import csv
import gzip
import io
import json
import os
import re
import socket
import sys
import tarfile
from base64 import b64decode
from collections import Counter
from datetime import datetime
from pathlib import Path

import requests
from tplinkrouterc6u import TPLinkDecoClient

DEFAULT_CONF = Path.home() / '.config' / 'decolog' / 'decolog.conf'
LOG_EXPORT_PATH = 'admin/log_export?form=save_log&operation=save'
LOG_BUILD_PATH = 'admin/log_export?form=feedback_log'
FIRMWARE_CHECK_PATH = 'admin/cloud?form=firmware_status'
SNAPSHOT_MARKER = '.deco-snapshot-last'
FIRMWARE_MARKER = '.deco-firmware-last'
FIRMWARE_HOURS = 24         # check each unit this often...
FIRMWARE_RETRY_HOURS = 1    # ...but never ask more often than this
# Fail fast: a run that hangs on a slow Deco blocks the next minute's run
# (cron uses flock), so give up quickly and let the next run try again.
HTTP_TIMEOUT = 20
LOG_LEVEL_ALL = 8   # from admin/log_export?form=types: 1 ALERT .. 7 DEBUG, 8 ALL

NODE_FIELDS = ['timestamp', 'mac', 'name', 'role', 'model', 'ip', 'firmware',
               'inet_status', 'group_status', 'parent_mac', 'connection_type',
               'signal_2g', 'signal_5g', 'rx_rate_2g', 'rx_rate_5g',
               'tx_rate_2g', 'tx_rate_5g']
CLIENT_FIELDS = ['timestamp', 'deco_mac', 'deco_name', 'client_mac', 'client_name',
                 'ip', 'wire_type', 'band', 'network', 'down_speed', 'up_speed']
FIRMWARE_FIELDS = ['timestamp', 'mac', 'name', 'model', 'firmware', 'new_version',
                   'update_available']


def now():
    return datetime.now().astimezone().strftime('%Y-%m-%dT%H:%M:%S%z')


def decode_name(value):
    """Deco base64-encodes user-set names; fall back to the raw value."""
    if not value:
        return ''
    try:
        return b64decode(value, validate=True).decode()
    except Exception:
        return value


def load_config(path):
    cp = configparser.ConfigParser()
    if not cp.read(path):
        sys.exit(f'decolog: config not found: {path} (see decolog.conf.example)')
    c = cp['deco']
    password = os.environ.get('DECO_PASSWORD') or c.get('password', '')
    if not password:
        sys.exit('decolog: no password in config or DECO_PASSWORD')
    out_dir = Path(os.path.expanduser(
        c.get('output_dir', f'~/Dropbox/speedlog/deco-{socket.gethostname().split(".")[0]}')))
    drop = c.get('drop_pattern', DEFAULT_DROP)
    return {
        'host': c.get('host', 'https://tplinkdeco.net').rstrip('/'),
        'password': password,
        'out_dir': out_dir,
        # The Deco serves a self-signed certificate, so verification is off by default.
        'verify': c.getboolean('verify_ssl', False),
        'drop': re.compile(drop) if drop else None,
        'snapshot_minutes': c.getint('snapshot_minutes', 10),
    }


def snapshot_due(out_dir, minutes):
    """Unit/client snapshots are bulkier and change slowly, so take them only
    every `minutes`, even though the log has to be polled every couple of minutes."""
    # A marker touched only on success: deco-nodes.csv's own mtime also moves
    # when a FAILED row is appended, which used to postpone the next snapshot.
    f = out_dir / SNAPSHOT_MARKER
    if minutes <= 0 or not f.exists():
        return True
    age = datetime.now().timestamp() - f.stat().st_mtime
    return age >= minutes * 60 - 30   # slack for cron jitter


def append_csv(path, fields, rows):
    new = not path.exists() or path.stat().st_size == 0
    with path.open('a', newline='') as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction='ignore')
        if new:
            w.writeheader()
        w.writerows(rows)


# ---------------------------------------------------------------- system log

# Entries from these sources are dropped before saving. On the tested Deco,
# TP-Link's cloud/app auth (tpap) writes ~1000 lines a minute, including
# certificates and session tokens, and drowns everything else out.
DEFAULT_DROP = (r'tpap|TPAP|tmpcli\[|noc auth|NOC auth|user proof|unoc:|rootCA not exist'
                r'|get_dev_lan_mac|lowpower: ioctl|nrd\[\d+\]: send ioctl failed'
                r'|wpa_driver_nl80211_set_key|deprecated key derivation|Using -iter')
ENTRY_START = re.compile(r'^[A-Z][a-z]{2} [A-Z][a-z]{2} [ \d]\d \d\d:\d\d:\d\d \d{4} ')


def fetch_syslog(router, debug=False):
    """Rebuild the log export, then download it with the signed-in session.

    Mirrors the web UI (webpages/modules/advanced/system/sysLog/models.js):
    Refresh sends an encrypted feedback_log request with operation "build"
    and a level (8 = ALL); without it the download stays a stale snapshot.
    Save to Local is then a plain download, not an encrypted API call:
    GET .../admin/log_export?form=save_log&operation=save with the session's
    stok and sysauth cookie. It returns syslog-<date>.tar.gz (served as
    text/plain) holding syslog.log.
    """
    router.request(LOG_BUILD_PATH, json.dumps({'operation': 'build', 'level': LOG_LEVEL_ALL}))
    url = f'{router.host}/cgi-bin/luci/;stok={router._stok}/{LOG_EXPORT_PATH}'
    resp = requests.get(url, cookies={'sysauth': router._sysauth}, timeout=HTTP_TIMEOUT,
                        verify=router._verify_ssl)
    if debug:
        print(f'[debug] GET {LOG_EXPORT_PATH} -> HTTP {resp.status_code}, '
              f'{resp.headers.get("Content-Disposition")}, {len(resp.content)} bytes',
              file=sys.stderr)
    data = resp.content
    if not resp.ok or not data:
        raise RuntimeError(f'log export failed: HTTP {resp.status_code}: {data[:200]!r}')
    if data[:2] != b'\x1f\x8b':
        raise RuntimeError(f'log export did not return a gzip file: {data[:200]!r}')
    texts = []
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as tar:
            for m in tar.getmembers():
                if m.isfile():
                    texts.append(tar.extractfile(m).read())
    except tarfile.ReadError:
        texts.append(gzip.decompress(data))   # a bare .gz, not a tarball
    return '\n'.join(t.decode('utf-8', errors='replace') for t in texts)


def parse_entries(text, drop):
    """Split the log into entries, folding continuation lines (multi-line
    messages such as certificates) into the entry they belong to, and drop
    entries matching `drop`."""
    entries = []
    for line in text.replace('\r', '').split('\n'):
        if ENTRY_START.match(line) or not entries:
            entries.append(line.rstrip())
        elif line.strip():
            entries[-1] += ' \\n ' + line.strip()
    return [e for e in entries if e.strip() and not (drop and drop.search(e))]


def new_entries(current, previous):
    """Entries in `current` not present in `previous`, keeping order.

    Counts duplicates so identical entries (same second, same message) are
    not dropped, and copes with the ring buffer losing old entries from the
    top. A Deco reboot clears the buffer, which makes every entry new.
    """
    seen = Counter(previous)
    out = []
    for e in current:
        if seen[e] > 0:
            seen[e] -= 1
        else:
            out.append(e)
    return out


def rotate_logs(out_dir):
    """One log file per day; gzip earlier days' files (~10x smaller), since
    even the filtered log runs to tens of MB a day on a busy mesh."""
    today = f'deco-syslog-{datetime.now():%Y-%m-%d}.log'
    for old in out_dir.glob('deco-syslog-*.log'):
        if old.name != today:
            with old.open('rb') as src, gzip.open(f'{old}.gz', 'ab') as dst:
                dst.write(src.read())
            old.unlink()


def record_syslog(router, out_dir, drop, debug, started):
    entries = parse_entries(fetch_syslog(router, debug), drop)
    state = out_dir / '.deco-syslog-last.txt'
    previous = state.read_text(errors='replace').splitlines() if state.exists() else []
    fresh = new_entries(entries, previous)
    if fresh:
        rotate_logs(out_dir)
        with (out_dir / f'deco-syslog-{datetime.now():%Y-%m-%d}.log').open('a') as f:
            took = datetime.now().timestamp() - started
            f.write(f'# fetched {now()} in {took:.0f}s: {len(fresh)} new of {len(entries)} kept entries\n')
            # No overlap with the last fetch means the buffer wrapped (or the
            # Deco rebooted) in between, so some entries may be missing.
            if previous and len(fresh) == len(entries):
                f.write('# GAP: no overlap with previous fetch; entries may be missing\n')
            f.write('\n'.join(fresh) + '\n')
    state.write_text('\n'.join(entries) + '\n')
    return len(fresh), len(entries)


# ------------------------------------------------------- nodes and clients

def record_nodes_and_clients(router, out_dir):
    ts = now()
    devices = router._fetch_devices()
    node_rows, client_rows = [], []
    for d in devices:
        sig = d.get('signal_level') or d.get('signal_strength') or {}
        rx = d.get('rx_rate_list') or {}
        tx = d.get('tx_rate_list') or {}
        conn = d.get('connection_type')
        node_rows.append({
            'timestamp': ts,
            'mac': d.get('mac', ''),
            'name': decode_name(d.get('custom_nickname') or d.get('nickname')),
            'role': d.get('role', ''),
            'model': d.get('device_model', ''),
            'ip': d.get('device_ip', ''),
            'firmware': d.get('software_ver', ''),
            'inet_status': d.get('inet_status', ''),
            'group_status': d.get('group_status', ''),
            'parent_mac': d.get('previous', ''),
            'connection_type': ' '.join(conn) if isinstance(conn, list) else (conn or ''),
            'signal_2g': sig.get('band2_4', ''),
            'signal_5g': sig.get('band5', ''),
            'rx_rate_2g': rx.get('band2_4', ''),
            'rx_rate_5g': rx.get('band5', ''),
            'tx_rate_2g': tx.get('band2_4', ''),
            'tx_rate_5g': tx.get('band5', ''),
        })

        # Asking client_list per unit MAC tells us which Deco each client is on.
        clients = router.request('admin/client?form=client_list', json.dumps(
            {'operation': 'read', 'params': {'device_mac': d.get('mac', 'default')}}))
        for c in (clients or {}).get('client_list', []):
            if not c.get('online', True):
                continue
            client_rows.append({
                'timestamp': ts,
                'deco_mac': d.get('mac', ''),
                'deco_name': node_rows[-1]['name'],
                'client_mac': c.get('mac', ''),
                'client_name': decode_name(c.get('name')),
                'ip': c.get('ip', ''),
                'wire_type': c.get('wire_type', ''),
                'band': c.get('connection_type', ''),
                'network': c.get('interface', ''),
                'down_speed': c.get('down_speed', ''),
                'up_speed': c.get('up_speed', ''),
            })

    append_csv(out_dir / 'deco-nodes.csv', NODE_FIELDS, node_rows)
    append_csv(out_dir / 'deco-clients.csv', CLIENT_FIELDS, client_rows)
    return devices, len(node_rows), len(client_rows)


# ---------------------------------------------------------------- firmware

def firmware_due(devices, out_dir):
    """True if a connected unit hasn't been checked lately, or its version changed.

    Units that are offline report no version and can't be checked, so this
    goes unit by unit: one that comes back gets its turn then.
    """
    marker = out_dir / FIRMWARE_MARKER
    clock = datetime.now().timestamp()
    if marker.exists() and clock - marker.stat().st_mtime < FIRMWARE_RETRY_HOURS * 3600:
        return False
    checked = {}
    path = out_dir / 'deco-firmware.csv'
    if path.exists():
        with path.open(newline='') as f:
            for row in csv.DictReader(f):
                checked[row['mac']] = row
    for d in devices:
        version = d.get('software_ver')
        if not version:
            continue
        row = checked.get(d.get('mac'))
        if not row or row['firmware'] != version:
            return True
        when = datetime.strptime(row['timestamp'], '%Y-%m-%dT%H:%M:%S%z')
        if clock - when.timestamp() >= FIRMWARE_HOURS * 3600:
            return True
    return False


def record_firmware(router, out_dir):
    """Ask whether updates are available, as the web UI's Check for Upgrades does.

    The same endpoint also takes "download" and "upgrade" operations. Only
    ever send "check".
    """
    (out_dir / FIRMWARE_MARKER).touch()     # count failed attempts too
    result = router.request(FIRMWARE_CHECK_PATH, json.dumps({'operation': 'check'}))
    ts, rows = now(), []
    for d in (result or {}).get('fw_list', []):
        # Offline units have no version. No answer is not the same as "up to date".
        if not d.get('software_ver') or not d.get('new_version') or 'need_to_upgrade' not in d:
            continue
        rows.append({
            'timestamp': ts,
            'mac': d.get('mac', ''),
            'name': decode_name(d.get('custom_nickname') or d.get('nickname')),
            'model': d.get('device_model', ''),
            'firmware': d['software_ver'],
            'new_version': decode_name(d['new_version']),
            'update_available': 'yes' if d['need_to_upgrade'] else 'no',
        })
    if not rows:
        raise RuntimeError('the Deco gave no answer about updates')
    append_csv(out_dir / 'deco-firmware.csv', FIRMWARE_FIELDS, rows)


# ---------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('-c', '--config', default=DEFAULT_CONF, type=Path)
    ap.add_argument('--no-syslog', action='store_true', help='skip the log download')
    ap.add_argument('--check-firmware', action='store_true',
                    help='check for firmware updates now, even if not due')
    ap.add_argument('--debug', action='store_true', help='show log-export responses')
    ap.add_argument('--dump-raw', action='store_true',
                    help='print the raw device_list JSON (to find new fields)')
    args = ap.parse_args()

    cfg = load_config(args.config)
    out_dir = cfg['out_dir']
    out_dir.mkdir(parents=True, exist_ok=True)

    started = datetime.now().timestamp()
    router = TPLinkDecoClient(cfg['host'], cfg['password'], verify_ssl=cfg['verify'],
                              timeout=HTTP_TIMEOUT)
    router._RETRY_MAX = 0   # the library retries timeouts up to twice, with backoff
    errors, devices = [], []
    n_nodes = n_clients = n_new = n_total = '-'
    try:
        router.authorize()
        if args.dump_raw or snapshot_due(out_dir, cfg['snapshot_minutes']):
            try:
                devices, n_nodes, n_clients = record_nodes_and_clients(router, out_dir)
                (out_dir / SNAPSHOT_MARKER).touch()
                if args.dump_raw:
                    print(json.dumps(devices, indent=1))
            except Exception as e:
                errors.append(f'nodes/clients: {e}')
        if not args.no_syslog:
            try:
                n_new, n_total = record_syslog(router, out_dir, cfg['drop'], args.debug, started)
            except Exception as e:
                errors.append(f'syslog: {e}')
        # Last, so a slow answer from TP-Link can't cost log entries. A failure
        # isn't recorded in deco-nodes.csv: it doesn't mean the Deco is down.
        if args.check_firmware or firmware_due(devices, out_dir):
            try:
                record_firmware(router, out_dir)
            except Exception as e:
                print(f'decolog: firmware check: {e}', file=sys.stderr)
    except Exception as e:
        errors.append(f'login: {e}')
    finally:
        try:
            router.logout()
        except Exception:
            pass

    if errors:
        # Record failures in the node log so gaps are visible when plotting.
        append_csv(out_dir / 'deco-nodes.csv', NODE_FIELDS,
                   [{'timestamp': now(), 'role': 'FAILED', 'name': '; '.join(errors)[:300]}])
        print('decolog: ' + '; '.join(errors), file=sys.stderr)
        sys.exit(1)
    if sys.stdout.isatty():
        print(f'decolog: {n_nodes} units, {n_clients} clients, '
              f'{n_new} new of {n_total} log entries -> {out_dir}')


if __name__ == '__main__':
    main()
