#!/usr/bin/env python3
"""Draw one speed test chart per network from speedlog.sh's CSV logs.

    speedplot.py [--outdir DIR] LOG.csv [LOG.csv ...]

A laptop that moves around logs every network to the same file. This splits
each log by network and draws each part with plotscript (needs gnuplot):

    laptop.csv  ->  laptop-HomeWiFi.svg, laptop-Hotspot.svg, laptop-wired.svg, ...

Charts go next to the log unless --outdir is given. A chart is redrawn only
when its log (or the plotting code) has changed, so this is cheap to run from
cron every minute.

Tests made with no network connection belong to no network and are left out.
So are networks with fewer than MIN_TESTS successful tests.
"""

import argparse
import csv
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

PLOTSCRIPT = Path(__file__).resolve().parent / 'plotscript'
MIN_TESTS = 2                 # gnuplot can't draw a line through fewer
GAP = timedelta(hours=24)     # break the line when away from a network this long
COLUMNS = ('timestamp,link,iface,ssid,bssid,rssi_dbm,noise_dbm,channel,tx_rate_mbps,'
           'ping_ms,jitter_ms,packet_loss_pct,down_mbps,up_mbps,server,isp,result_url').split(',')


def find_gnuplot():
    # cron's PATH doesn't include Homebrew
    path = os.pathsep.join([os.environ.get('PATH', ''), '/opt/homebrew/bin', '/usr/local/bin'])
    return shutil.which('gnuplot', path=path) or sys.exit('speedplot: gnuplot not found')


def network(row):
    """The network a test ran on, or None if there was no connection."""
    link, ssid = row[1], row[3].strip()
    if link == 'wired':
        return 'wired'
    if link == 'wifi':
        return ssid if ssid and ssid != '<redacted>' else 'unknown Wi-Fi'
    return None


def succeeded(row):
    try:
        return row[14] != 'FAILED' and all(float(row[i]) >= 0 for i in (9, 12, 13))
    except (IndexError, ValueError):
        return False


def split(log):
    """Return {network: rows}. Some logs have no header line, or cut-off rows."""
    networks = {}
    with log.open(newline='', errors='replace') as f:
        for row in csv.reader(f):
            if len(row) > 4 and row[0][:1].isdigit() and (name := network(row)):
                networks.setdefault(name, []).append(row)
    return networks


def write_part(rows, path):
    """Write tests to a CSV, with a blank line (a break in the plot) at long gaps."""
    last = None
    with path.open('w', newline='') as f:
        out = csv.writer(f)
        out.writerow(COLUMNS)
        for row in rows:
            t = datetime.strptime(row[0][:19], '%Y-%m-%dT%H:%M:%S')
            if last and t - last > GAP:
                f.write('\n')
            out.writerow(row)
            last = t


def file_names(machine, networks):
    """{network: file name}. Network names can contain anything, including '/'."""
    names, used = {}, set()
    for name in networks:
        base = slug = re.sub(r'[^\w.-]+', '_', name).strip('._') or 'network'
        n = 2
        while slug.lower() in used:
            slug, n = f'{base}-{n}', n + 1
        used.add(slug.lower())
        names[name] = f'{machine}-{slug}.svg'
    return names


def draw(gnuplot, title, rows, target):
    title = ''.join(c for c in title if c.isprintable()).replace("'", "''")
    with tempfile.TemporaryDirectory() as tmp:
        part, svg = Path(tmp, 'part.csv'), Path(tmp, 'part.svg')
        write_part(rows, part)
        run = subprocess.run([gnuplot, '-e', f"plot_title = '{title}'", '-c',
                              str(PLOTSCRIPT), str(part), str(svg)],
                             capture_output=True, text=True)
        if run.returncode or not svg.exists():
            print(f'speedplot: {target.name}: {run.stderr.strip()}', file=sys.stderr)
            return False
        # swap in a finished file, so nobody sees a half-drawn chart
        partial = target.with_name(f'.{target.name}.tmp')
        shutil.copyfile(svg, partial)
        os.replace(partial, target)
        return True


def main():
    p = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    p.add_argument('logs', nargs='+', type=Path, metavar='LOG.csv')
    p.add_argument('--outdir', type=Path, help='default: next to each log')
    args = p.parse_args()
    gnuplot, ok = find_gnuplot(), True
    code_time = max(f.stat().st_mtime for f in (PLOTSCRIPT, Path(__file__)))
    for log in args.logs:
        try:
            newest = max(log.stat().st_mtime, code_time)
            networks = split(log)
        except OSError as e:
            print(f'speedplot: {e}', file=sys.stderr)
            ok = False
            continue
        for name, file_name in file_names(log.stem, networks).items():
            target = (args.outdir or log.parent) / file_name
            good = [r for r in networks[name] if succeeded(r)]
            if len(good) < MIN_TESTS or (target.exists() and target.stat().st_mtime >= newest):
                continue
            total = len(networks[name])
            title = f'{log.stem} on {name}: {total:,} tests, {total - len(good):,} failed'
            ok &= draw(gnuplot, title, good, target)
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
