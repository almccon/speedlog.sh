#!/usr/bin/env python3
"""decoplot.py — draw the unit/client snapshots from decolog.py as one SVG.

    decoplot.py [--hours 72] OUTPUT.svg LOGDIR [LOGDIR ...]

LOGDIR is a decolog.py output folder (deco-nodes.csv and deco-clients.csv).
Several folders can be given if more than one machine polls the same mesh.
Standard library only, so any Python 3.9+ will do.

The top row shows internet speed tests, one panel per machine. They are read
from speedlog.sh's CSVs in LOGDIR's parent folder, leaving out tests made on
any Wi-Fi network other than the one that machine uses most. A test with no
connection is kept only if the machine was last seen on that network, or wired.
Under each panel is the Deco unit the machine was using, and tests on the slower
2.4 GHz band are diamonds. Both come from the access point address (BSSID) in
the speed log, which is derived from the unit's own MAC address.

Machines are labeled by hostname, or by the description given for it in
device-names.txt in that same folder ("hostname = description" lines).

Then one row per Deco unit, all sharing one time axis. The main unit is first,
then the order of names in station-order.txt in that same folder, then the rest
by name. Each row has:
  - status strip: connected / degraded / disconnected / no data
  - number of clients attached to the unit
  - satellites: 5 GHz backhaul link rate (the lower of rx and tx)
    main unit:  devices that switched units since the previous snapshot

"Degraded" means connected, but offline to the internet, or on a wireless
backhaul with 5 GHz signal level 0-1 or no 5 GHz link rate reported.

"Unreachable" means MIN_FAILS or more polls in a row failed: the machine running
decolog.py could not reach the main unit. That can be the main unit, the mesh,
or that machine's own Wi-Fi. Satellite status is unknown meanwhile. Failed polls
don't count while another logging machine is getting through, or while a machine
that is normally wired has no network connection at all (a loose cable, say).

A dashed line marks a restart of the main unit's mesh software (its "awn"
process id changed in the system log).

A snapshot is assumed to hold until the next one, for at most HOLD minutes.
Anything beyond that is drawn as "no data", never as an outage.
"""

import argparse
import csv
import gzip
import math
import os
import re
import sys
from bisect import bisect_left
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from html import escape
from pathlib import Path

HOLD = timedelta(minutes=15)    # snapshots are normally 10 minutes apart
POLL = timedelta(seconds=200)   # polls further apart than this are not "in a row"
MIN_FAILS = 3
TEST_GAP = timedelta(minutes=45)  # tests are up to 30 minutes apart; speed tests vouch for the time between them

INK, INK2, GRID, AXIS = '#191919', '#666666', '#e7e7e7', '#c2c2c2'
DIVIDER = '#a9bbd9'    # bluish, to stand apart from the gray gridlines and axes
CLIENTS, RATE, MOVES = '#257de0', '#e24d8b', '#666666'
# color, strip height: height repeats the meaning for color-blind readers
STATUS = {
    'connected': ('#0aac23', 5),
    'degraded': ('#fbb315', 9),
    'disconnected': ('#dc3c3d', 14),
    'unreachable': ('#3d3d3d', 14),
    'no data': ('#d4d4d4', 2),
}

# a unit's Wi-Fi addresses are its MAC address plus this, with a different first byte
BANDS = {2: '2.4 GHz', 3: '5 GHz'}

WIDTH, LEFT, RIGHT = 1280, 236, 76
TOP, ROW, STRIP, PANEL, GAP = 92, 138, 14, 42, 12
TEST_ROW = PANEL + 2 * GAP + 8


def read_csv(path):
    if not path.exists():
        return []
    with path.open(newline='', errors='replace') as f:
        return list(csv.DictReader(f))


def when(row):
    try:
        return datetime.strptime(row['timestamp'], '%Y-%m-%dT%H:%M:%S%z')
    except (KeyError, TypeError, ValueError):
        return None    # e.g. a line that was still being written


def num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def classify(row):
    if row['group_status'] != 'connected':
        return 'disconnected'
    if row['inet_status'] != 'online':
        return 'degraded'
    if row['role'] != 'master' and row['connection_type'] != 'wired' and (
            num(row['signal_5g']) <= 1 or link_rate(row) is None):
        return 'degraded'
    return 'connected'


def link_rate(row):
    rates = [num(row['rx_rate_5g']), num(row['tx_rate_5g'])]
    return min(rates) if min(rates) > 0 else None


def load(dirs, start):
    """Return ({mac: unit}, [snapshot times], {folder: ([failed polls], [good polls])},
    {time: moves})."""
    units, times, polls, moves = {}, set(), {}, {}
    for d in dirs:
        failures, good = [], set()
        polls[d] = failures, good
        counts, homes = Counter(), defaultdict(dict)
        for c in read_csv(d / 'deco-clients.csv'):
            counts[c['timestamp'], c['deco_mac']] += 1
            homes[c['timestamp']][c['client_mac']] = c['deco_mac']
        for row in read_csv(d / 'deco-nodes.csv'):
            t = when(row)
            if t is None or t < start:
                continue
            if row['role'] == 'FAILED':
                # a failed log download alone still means the unit answered
                if not row['name'].startswith('syslog:'):
                    failures.append(t)
                continue
            if not row['mac'] or row['group_status'] is None:
                continue
            times.add(t)
            good.add(t)
            u = units.setdefault(row['mac'], {'mac': row['mac'], 'points': {}})
            u['name'], u['role'] = row['name'], row['role']
            u['points'][t] = {
                'status': classify(row),
                'clients': counts[row['timestamp'], row['mac']],
                'rate': link_rate(row),
                'link': row['connection_type'],
            }
        stamps = sorted((t, k) for k in homes if (t := when({'timestamp': k})) and t >= start)
        for (t0, k0), (t1, k1) in zip(stamps, stamps[1:]):
            if t1 - t0 <= HOLD:
                moves[t1] = sum(homes[k0].get(c, unit) != unit for c, unit in homes[k1].items())
    return units, sorted(times), polls, moves


def read_syslogs(dirs, start):
    """Return ({folder: [successful fetch times]}, [main unit restart times])."""
    fetched, awn = {d: [] for d in dirs}, []
    for d in dirs:
        for f in sorted(d.glob('deco-syslog-*.log*')):
            if f.name[12:22] < f'{start:%Y-%m-%d}':
                continue
            opener = gzip.open if f.suffix == '.gz' else open
            with opener(f, 'rt', errors='replace') as lines:
                for line in lines:
                    if line.startswith('# fetched '):
                        t = when({'timestamp': line[10:34]})
                        if t and t >= start:
                            fetched[d].append(t)
                    elif ' awn[' in line and (m := re.search(r' awn\[(\d+)\]', line)):
                        try:
                            t = datetime.strptime(line[:24], '%a %b %d %H:%M:%S %Y')
                        except ValueError:
                            continue
                        awn.append((t.astimezone(), m[1]))
    awn.sort()
    restarts = [t for (_, a), (t, b) in zip(awn, awn[1:]) if a != b and t >= start]
    return fetched, restarts


def load_names(dirs):
    """Return {hostname: description} from device-names.txt next to the logs."""
    names = {}
    for f in {d.resolve().parent / 'device-names.txt' for d in dirs}:
        if f.exists():
            for line in f.read_text(encoding='utf-8', errors='replace').splitlines():
                host, eq, name = line.partition('=')
                if eq and name.strip() and not line.lstrip().startswith('#'):
                    names[host.strip()] = name.strip()
    return names


def plain(name):
    """For matching names: ignore case and curly versus straight apostrophes."""
    return name.replace('\u2019', "'").strip().lower()


def load_order(dirs):
    """Return {station name: position} from station-order.txt next to the logs."""
    order = {}
    for f in sorted({d.resolve().parent / 'station-order.txt' for d in dirs}):
        if f.exists():
            for line in f.read_text(encoding='utf-8', errors='replace').splitlines():
                if line.strip() and not line.lstrip().startswith('#'):
                    order.setdefault(plain(line), len(order))
    return order


def access_point(bssid, units):
    """Return (unit name, band) for a BSSID, or (None, None) if it is no unit of ours."""
    ap = re.sub('[^0-9a-f]', '', bssid.lower())
    for mac, u in units.items() if len(ap) == 12 else ():
        mac = re.sub('[^0-9a-f]', '', mac.lower())
        band = BANDS.get(int(ap[2:], 16) - int(mac[2:], 16))
        if band:
            return u['name'], band
    return None, None


def load_speedtests(dirs, start, units):
    """Return {machine: [(time, Mbps or None, link, unit name or None, band or None)]}."""
    out, names = {}, load_names(dirs)
    for f in sorted({p for d in dirs for p in d.resolve().parent.glob('*.csv')}):
        with f.open(newline='', errors='replace') as fh:    # some files have no header
            rows = [r for r in csv.reader(fh) if len(r) > 4 and r[1] in ('wifi', 'wired', 'none')]
        ssids = Counter(r[3] for r in rows if r[1] == 'wifi' and r[3])
        home = ssids.most_common(1)[0][0] if ssids else ''
        tests, at_home = [], True
        for r in rows:
            if r[1] != 'none':    # with no connection, assume it hasn't moved
                at_home = r[1] == 'wired' or not r[3] or r[3] == home
            t = when({'timestamp': r[0]})
            if t is None or t < start or not at_home:
                continue
            mbps = num(r[12]) if len(r) > 14 and r[14] != 'FAILED' else 0
            tests.append((t, mbps or None, r[1], *access_point(r[4], units)))
        if tests:
            out[names.get(f.stem, f.stem)] = tests
    return out


def outages(failures, successes):
    """[(from, to)] for MIN_FAILS or more failed polls with no success between."""
    polls = sorted([(t, False) for t in failures] + [(t, True) for t in successes])
    out, run = [], []
    for t, ok in polls + [(None, True)]:
        joined = run and t is not None and t - run[-1] <= POLL
        if not ok and (joined or not run):
            run.append(t)
            continue
        if len(run) >= MIN_FAILS:
            out.append((run[0], t if joined else run[-1]))
        run = [] if ok else [t]
    return out


def unplugged(logdir):
    """[(from, to)] when a normally wired logging machine had no connection.

    Read from its speed tests. A Wi-Fi machine is never excused: losing Wi-Fi
    may be the very outage we are looking for.
    """
    log = logdir.resolve().parent / (logdir.resolve().name.removeprefix('deco-') + '.csv')
    if not log.exists():
        return []
    with log.open(newline='', errors='replace') as fh:
        tests = [(t, r[1]) for r in csv.reader(fh)
                 if len(r) > 4 and (t := when({'timestamp': r[0]}))]
    links = Counter(link for _, link in tests if link != 'none')
    if links['wired'] <= links['wifi']:
        return []
    out = []
    for (t0, a), (t1, b) in zip(tests, tests[1:]):
        if 'none' in (a, b) and t1 - t0 <= TEST_GAP:
            out.append((t0, t1))
    if tests[-1][1] == 'none':
        out.append((tests[-1][0], tests[-1][0] + TEST_GAP))
    return out


def judge_polls(polls):
    """Return ([outages], seconds of useful polling) from {folder: (failed, good)}."""
    everything, down = [], []
    for d, (failed, good) in polls.items():
        others = sorted(t for o, (_, g) in polls.items() if o != d for t in g)
        excused = unplugged(d) if failed else []

        def counts(t):
            i = bisect_left(others, t - POLL)
            return not (i < len(others) and others[i] <= t + POLL
                        or any(a <= t <= b for a, b in excused))

        failed = [t for t in failed if counts(t)]
        down += outages(failed, good)
        everything += failed + list(good)
    merged = []
    for a, b in sorted(down):
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(b, merged[-1][1]))
        else:
            merged.append((a, b))
    return merged, polled_time(sorted(everything))


def load_firmware(dirs, start):
    """Return {mac: (version, newer version or None, checked recently)}."""
    current, checks = {}, {}
    for d in dirs:
        for name, latest in (('deco-nodes.csv', current), ('deco-firmware.csv', checks)):
            for row in read_csv(d / name):
                t = when(row)
                if t and row.get('firmware') and (row['mac'] not in latest or t > latest[row['mac']][0]):
                    latest[row['mac']] = (t, row)
    out = {}
    for mac in current.keys() | checks.keys():
        version = max((v[mac] for v in (current, checks) if mac in v), key=lambda v: v[0])[1]['firmware']
        t, row = checks.get(mac, (None, None))
        # a check made before the unit was updated says nothing about it now
        valid = row is not None and row['firmware'] == version
        newer = row['new_version'] if valid and row['update_available'] == 'yes' else None
        out[mac] = (version, newer, valid and t >= start)
    return out


def short_version(version, other=''):
    """'1.3.5 Build 26111212 Rel. 60341' -> '1.3.5', plus the build if `other` matches it."""
    short = version.split(' ')[0]
    return version.split(' Rel')[0] if other and other.split(' ')[0] == short else short


def polled_time(polls):
    return sum((b - a).total_seconds() for a, b in zip(polls, polls[1:]) if b - a <= POLL)


def cut(sp, holes):
    """Remove the periods in `holes` from [(from, to, x)]."""
    for h0, h1 in holes:
        sp = [piece for a, b, p in sp for piece in
              ([(a, b, p)] if b <= h0 or a >= h1 else [(a, h0, p), (h1, b, p)])
              if piece[0] < piece[1]]
    return sp


def spans(points, end):
    """[(from, to, point)], each held until the next snapshot or HOLD."""
    ts = sorted(points)
    return [(t, min(nxt, t + HOLD), points[t])
            for t, nxt in zip(ts, ts[1:] + [end])]


def merge_status(sp):
    """Join back-to-back spans with the same status into (from, to, status)."""
    out = []
    for a, b, p in sp:
        if out and out[-1][1] == a and out[-1][2] == p['status']:
            out[-1] = (out[-1][0], b, p['status'])
        else:
            out.append((a, b, p['status']))
    return out


def nice_max(value, floor):
    value = max(value, floor)
    mag = 10 ** math.floor(math.log10(value))
    return next(m * mag for m in (1, 1.25, 1.5, 2, 3, 4, 5, 10) if m * mag >= value and (m * mag) % 1 == 0)


def ticks(start, end):
    """Local-time ticks at a round interval, about 6-12 of them."""
    hours = (end - start).total_seconds() / 3600
    step = next((s for s in (0.25, 0.5, 1, 2, 3, 6, 12, 24, 48, 168, 336, 720)
                 if hours / s <= 12), 720)
    t = start.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    out = []
    while t.astimezone() <= end:
        if t.astimezone() >= start:
            out.append(t.astimezone())
        t += timedelta(hours=step)
    return out


def ago(delta):
    m = int(delta.total_seconds() // 60)
    return f'{m} min' if m < 60 else f'{m // 60} h {m % 60} min' if m < 2880 else f'{m // 1440} days'


class SVG:
    def __init__(self):
        self.out = []

    def rect(self, x, y, w, h, fill, title=None, **kw):
        extra = ''.join(f' {k.replace("_", "-")}="{v}"' for k, v in kw.items())
        tip = f'<title>{escape(title)}</title>' if title else ''
        self.out.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{max(w, 0.7):.1f}" '
                        f'height="{h:.1f}" fill="{fill}"{extra}>{tip}</rect>')

    def line(self, x1, y1, x2, y2, color, extra=''):
        self.out.append(f'<path d="M{x1:.1f} {y1:.1f}L{x2:.1f} {y2:.1f}" stroke="{color}" {extra}/>')

    def text(self, x, y, s, size=11, fill=INK2, anchor='start', weight=400):
        self.out.append(f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{fill}" '
                        f'text-anchor="{anchor}" font-weight="{weight}">{escape(s)}</text>')


def draw_steps(svg, x, y, data, color):
    """Step line through [(from, to, value)], broken wherever data is missing."""
    d, prev_end = '', None
    for a, b, v in data:
        if v is None:
            prev_end = None
            continue
        d += f'{"L" if a == prev_end else "M"}{x(a):.1f} {y(v):.1f}H{x(b):.1f}'
        prev_end = b
    if d:
        svg.out.append(f'<path d="{d}" fill="none" stroke="{color}" stroke-width="2" '
                       'stroke-linejoin="round"/>')


def draw_panel(svg, top, plot_w, vmax, label):
    svg.line(LEFT, top, LEFT + plot_w, top, GRID)
    svg.line(LEFT, top + PANEL, LEFT + plot_w, top + PANEL, AXIS)
    svg.text(LEFT - 6, top + 4, f'{vmax:,.0f}', 10, anchor='end')
    svg.text(LEFT - 6, top + PANEL + 3, '0', 10, anchor='end')
    svg.text(LEFT - 6, top + PANEL / 2 + 4, label, 10, anchor='end')


# Speed test colors, blended in between: (Mbps, color). The cable plan tops out
# at about 100 Mbps, so 80 and up is as good as it gets.
FULL_SPEED = 100
SPEED_COLORS = [(20, STATUS['disconnected'][0]), (50, STATUS['degraded'][0]),
                (80, STATUS['connected'][0])]


def speed_color(mbps):
    if mbps <= SPEED_COLORS[0][0]:
        return SPEED_COLORS[0][1]
    for (lo, a), (hi, b) in zip(SPEED_COLORS, SPEED_COLORS[1:]):
        if mbps < hi:
            f = (mbps - lo) / (hi - lo)
            return '#' + ''.join(f'{round(int(a[i:i + 2], 16) * (1 - f) + int(b[i:i + 2], 16) * f):02x}'
                                 for i in (1, 3, 5))
    return SPEED_COLORS[-1][1]


def draw_speed_key(svg, x, y, w):
    stops = ''.join(f'<stop offset="{m / FULL_SPEED:.2f}" stop-color="{c}"/>' for m, c in SPEED_COLORS)
    svg.out.append(f'<defs><linearGradient id="speed">{stops}</linearGradient></defs>')
    svg.rect(x, y, w, 6, 'url(#speed)')
    for m in [0] + [m for m, _ in SPEED_COLORS]:
        svg.text(x + w * m / FULL_SPEED, y + 18, f'{m}+' if m == SPEED_COLORS[-1][0] else f'{m}', 10,
                 anchor='middle' if m else 'start')


def draw_stations(svg, x, y, right, rows):
    """Name the unit in use below the axis, with a tick wherever it changes."""
    if not any(station for *_, station, _ in rows):
        return    # always wired
    runs = []
    for t, _, link, station, _ in rows:
        name = 'wired' if link == 'wired' else station or 'unknown station'
        if link != 'none' and (not runs or runs[-1][1] != name):
            runs.append((t, name))
    for (t, name), nxt in zip(runs, [x(t) for t, _ in runs[1:]] + [right]):
        svg.out.append(f'<path d="M{x(t):.1f} {y:.1f}v10" stroke="{INK2}" stroke-width="1.5">'
                       f'<title>{escape(name)} from {t:%b %-d %-I:%M %p}</title></path>')
        if nxt - x(t) > 5.2 * len(name) + 8:    # leave the name to the tooltip if it won't fit
            svg.text(x(t) + 4, y + 10, name, 10)


def draw_speedtests(svg, x, y0, plot_w, tests, max_speed):
    svg.text(24, y0 + 13, 'Internet', 14, INK, weight=600)
    svg.text(24, y0 + 30, 'Speed tests, download Mbps', 11)
    draw_speed_key(svg, 24, y0 + 39, 130)
    for i, (machine, rows) in enumerate(tests.items()):
        top = y0 + STRIP + i * TEST_ROW
        svg.text(LEFT, top - 5, machine, 11, INK, weight=600)
        draw_panel(svg, top, plot_w, max_speed, 'Mbps')
        draw_stations(svg, x, top + PANEL, LEFT + plot_w, rows)
        for t, mbps, link, station, band in rows:
            linked = link != 'none'
            when_ = f'{machine}, {t:%b %-d %-I:%M %p}'
            if mbps is not None:
                cy = top + PANEL * (1 - mbps / max_speed)
                shape = (f'path d="M{x(t):.1f} {cy - 3.8:.1f}l3.8 3.8l-3.8 3.8l-3.8 -3.8z" stroke="{INK}" stroke-width="0.8"'
                         if band == BANDS[2] else f'circle cx="{x(t):.1f}" cy="{cy:.1f}" r="3"')
                via = f' via {station}, {band}' if station else ' (wired)' if link == 'wired' else ''
                svg.out.append(f'<{shape} fill="{speed_color(mbps)}">'
                               f'<title>{escape(f"{when_}: {mbps:.0f} Mbps{via}")}</title>'
                               f'</{shape.split()[0]}>')
                continue
            color = STATUS['disconnected'][0] if linked else STATUS['unreachable'][0]
            note = 'test failed' if linked else 'no network connection'
            cx, cy = x(t), top + PANEL - 5
            svg.out.append(f'<path d="M{cx - 3:.1f} {cy - 3:.1f}l6 6m0 -6l-6 6" stroke="{color}" '
                           f'stroke-width="1.8"><title>{escape(when_)}: {note}</title></path>')
        latest = max(rows, key=lambda r: r[0])[1]
        value, *notes = (('failed', 'latest') if latest is None else
                         (f'{latest:.0f}', 'Mbps', 'latest'))
        svg.text(LEFT + plot_w + 8, top + 18, value, 13, INK, weight=600)
        for n, note in enumerate(notes):
            svg.text(LEFT + plot_w + 8, top + 32 + 12 * n, note, 10)


def render(data, start, end, hours):
    units, times, moves = data['units'], data['times'], data['moves']
    down, restarts, tests = data['down'], data['restarts'], data['tests']
    rank = data['order']
    order = sorted(units.values(), key=lambda u: (
        u['role'] != 'master', rank.get(plain(u['name']), len(rank)), plain(u['name'])))
    units_top = TOP + (len(tests) * TEST_ROW + 22 if tests else 0)
    height = units_top + ROW * max(len(order), 1) + 65
    svg = SVG()
    span = (end - start).total_seconds()
    plot_w = WIDTH - LEFT - RIGHT

    def x(t):
        return LEFT + (t - start).total_seconds() / span * plot_w

    svg.rect(0, 0, WIDTH, height, '#ffffff')
    svg.text(24, 32, 'Internet and Deco mesh', 18, INK, weight=600)
    if times:
        stale = end - times[-1]
        svg.text(24, 52, f'Last {hours:g} hours, drawn {end:%b %-d, %Y, %-I:%M %p}. '
                         f'Latest snapshot {times[-1]:%b %-d, %-I:%M %p} ({ago(stale)} ago).', 12)
        notes = []
        if stale > 2 * HOLD:
            notes.append(f'⚠ No new snapshots for {ago(stale)}: the main unit is unreachable, '
                         'or decolog.py is not running.')
        updates = defaultdict(list)
        for mac, u in sorted(units.items(), key=lambda i: i[1]['name'].lower()):
            version, newer, _ = data['firmware'].get(mac, ('', None, False))
            if newer:
                updates[short_version(newer, version)].append(u['name'])
        if updates:
            notes.append('⚠ Firmware update available: ' + '; '.join(
                f'{", ".join(names)} (to {v})' for v, names in updates.items())
                + '. Install it from the Deco app.')
        for i, note in enumerate(notes):
            svg.text(24, 69 + 15 * i, note, 12, '#b3261e', weight=600)
    else:
        svg.text(24, 52, f'No snapshots in the last {hours:g} hours.', 12)

    lx = WIDTH - RIGHT - 580
    for name, (color, h) in STATUS.items():
        svg.rect(lx, 32 - h, 22, h, color)
        svg.text(lx + 28, 32, name.capitalize(), 12)
        lx += 122

    # --- gridlines, and a band through every row while the main unit is unreachable
    tick_list = ticks(start, end)
    daily = len(tick_list) > 1 and tick_list[1] - tick_list[0] >= timedelta(hours=23)
    bottom = units_top + ROW * len(order) - 16
    for t in tick_list:
        svg.line(x(t), TOP + STRIP, x(t), bottom, GRID)
    for a, b in down:
        svg.rect(x(a), TOP + STRIP, x(b) - x(a), bottom - TOP - STRIP,
                 STATUS['unreachable'][0], fill_opacity=0.1)

    if tests:
        fastest = max((m or 0 for rows in tests.values() for _, m, *_ in rows), default=0)
        draw_speedtests(svg, x, TOP, plot_w, tests, nice_max(fastest, 20))

    points = [p for u in order for p in u['points'].values()]
    max_clients = nice_max(max((p['clients'] for p in points), default=0), 4)
    max_rate = nice_max(max((p['rate'] or 0 for p in points), default=0), 100)
    max_moves = nice_max(max(moves.values(), default=0), 4)

    for i, u in enumerate(order):
        y0 = units_top + i * ROW
        y1, y2 = y0 + STRIP + GAP, y0 + STRIP + PANEL + 2 * GAP
        master = u['role'] == 'master'
        full = spans(u['points'], end)
        sp = cut(full, down)
        last = u['points'][max(u['points'])]

        # --- left column: name and summary
        svg.text(24, y0 + 13, u['name'], 14, INK, weight=600)
        svg.text(24, y0 + 30, 'Main unit' if master else 'Satellite', 11)
        if master:
            lost = sum((b - a).total_seconds() for a, b in down)
            polled = data['polled']
            if polled:
                svg.text(24, y0 + 50, f'Unreachable {100 * lost / polled:.0f}% of the time', 11)
            svg.text(24, y0 + 65, f'{len(down)} outage{"" if len(down) == 1 else "s"}, '
                                  f'{len(restarts)} restart{"" if len(restarts) == 1 else "s"}', 11)
        else:
            seen = defaultdict(float)
            for a, b, p in sp:
                seen[p['status']] += (b - a).total_seconds()
            total = sum(seen.values()) or 1
            states = [p['status'] == 'disconnected' for _, _, p in full]
            drops = sum(b and not a for a, b in zip(states, states[1:]))
            svg.text(24, y0 + 50, f'Up {100 * (1 - seen["disconnected"] / total):.0f}% of known time', 11)
            svg.text(24, y0 + 65, f'{drops} drop{"" if drops == 1 else "s"} seen', 11)

        version, newer, checked = data['firmware'].get(u['mac'], ('', None, False))
        if newer:
            svg.text(24, y0 + 80, f'Firmware {short_version(version, newer)}', 11)
            svg.text(24, y0 + 95, f'Update to {short_version(newer, version)}', 11, '#b3261e', weight=600)
        else:
            note = '(up to date)' if checked else '(not checked)'
            svg.text(24, y0 + 80, f'Firmware {short_version(version)} {note}' if version
                     else 'Firmware unknown', 11)

        draw_panel(svg, y1, plot_w, max_clients, 'clients')
        draw_panel(svg, y2, plot_w, max_moves if master else max_rate,
                   'devices switching' if master else 'Mbps')

        # --- status strip, with a faint tint through the panels when disconnected
        svg.rect(LEFT, y0 + STRIP - 2, plot_w, 2, STATUS['no data'][0])
        for a, b, status in merge_status(sp):
            color, h = STATUS[status]
            tip = f'{u["name"]}: {status}, {a:%b %-d %-I:%M %p} to {b:%b %-d %-I:%M %p}'
            if status == 'disconnected':
                svg.rect(x(a), y1, x(b) - x(a), y2 + PANEL - y1, color, fill_opacity=0.08)
            svg.rect(x(a), y0 + STRIP - h, x(b) - x(a), h, color, tip)
        if master:
            color, h = STATUS['unreachable']
            for a, b in down:
                svg.rect(x(a), y0 + STRIP - h, x(b) - x(a), h, color,
                         f'Main unit unreachable, {a:%b %-d %-I:%M %p} to {b:%-I:%M %p}')

        # --- clients
        draw_steps(svg, x, lambda v: y1 + PANEL * (1 - v / max_clients),
                   [(a, b, p['clients']) for a, b, p in sp], CLIENTS)
        rx = LEFT + plot_w + 8
        svg.text(rx, y1 + 18, f'{last["clients"]}', 13, INK, weight=600)
        svg.text(rx, y1 + 32, 'client' if last['clients'] == 1 else 'clients', 10)

        # --- backhaul rate, or devices switching units in the main unit's row
        if master:
            ts = sorted(u['points'])
            for a, b in zip(ts, ts[1:]):
                n = moves.get(b, 0)
                if n:
                    h = PANEL * n / max_moves
                    svg.rect(x(a), y2 + PANEL - h, x(b) - x(a) - 0.5, h, MOVES,
                             f'{n} devices switched units, {a:%b %-d %-I:%M %p} to {b:%-I:%M %p}')
            if moves:
                svg.text(rx, y2 + 18, f'{sum(moves.values()) / len(moves):.1f}', 13, INK, weight=600)
                svg.text(rx, y2 + 32, 'average', 10)
        else:
            draw_steps(svg, x, lambda v: y2 + PANEL * (1 - v / max_rate),
                       [(a, b, p['rate']) for a, b, p in sp], RATE)
            for a, b, p in sp:    # a cable has no radio link rate to plot
                if p['link'] == 'wired':
                    svg.rect(x(a), y2 + PANEL - 3, x(b) - x(a), 3, AXIS,
                             f'Wired backhaul, {a:%b %-d %-I:%M %p}')
            if last['link'] == 'wired':
                value = 'wired'
            else:
                value = f'{last["rate"]:,.0f}' if last['rate'] else '–'
            svg.text(rx, y2 + 18, value, 13, INK, weight=600)
            notes = ['backhaul'] if last['link'] == 'wired' else ['Mbps', 'backhaul']
            for n, note in enumerate(notes):
                svg.text(rx, y2 + 32 + 12 * n, note, 10)

    for t in restarts:
        svg.line(x(t), TOP + STRIP, x(t), bottom, INK, 'stroke-dasharray="4 3"')
        svg.text(x(t) + 4, units_top - 5, 'main unit restart', 10, INK)

    # --- rules between sections, on white so the bands and gridlines stop short of them
    for i in range(len(order)):
        y = units_top + i * ROW - (8 if i else 22)    # clear of the restart label
        if i or tests:
            svg.rect(0, y - 3, WIDTH, 6, '#ffffff')
            svg.rect(24, y - 0.75, WIDTH - 48, 1.5, DIVIDER)

    base = bottom + 16
    for t in tick_list:
        label = f'{t:%b %-d}' if daily or (t.hour == 0 and t.minute == 0) else f'{t:%-I:%M %p}'
        svg.text(x(t), base, label, 11, anchor='middle')
    svg.text(LEFT, base + 22, 'Speed tests: colored by download speed; diamond = 2.4 GHz Wi-Fi; '
             'red × = failed; black × = no network connection. The station in use is named below '
             'each panel.', 11)
    svg.text(LEFT, base + 52, 'Gray band: the logging machine could not reach the main unit.', 11)
    svg.text(LEFT, base + 37, 'Units: blue = clients. Pink = 5 GHz backhaul link rate, the lower '
             'of rx and tx; gray base line = wired. Drops between 10-minute snapshots are not visible.', 11)

    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {height}" '
            f'width="{WIDTH}" height="{height}" '
            'font-family="system-ui, -apple-system, \'Segoe UI\', Helvetica, Arial, sans-serif">\n'
            + '\n'.join(svg.out) + '\n</svg>\n')


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('output', type=Path)
    ap.add_argument('logdir', type=Path, nargs='+')
    ap.add_argument('--hours', type=float, default=72, help='time window (default 72)')
    args = ap.parse_args()

    # Keep the existing chart if there is nothing to read. Under macOS cron this
    # usually means cron lacks Full Disk Access, so "deco-*/" did not expand.
    if not any((d / 'deco-nodes.csv').exists() for d in args.logdir):
        sys.exit('decoplot: no deco-nodes.csv in: ' + ', '.join(map(str, args.logdir))
                 + ' (missing folder, or no permission to read it?)')

    end = datetime.now().astimezone()
    start = end - timedelta(hours=args.hours)
    units, times, polls, moves = load(args.logdir, start)
    fetched, restarts = read_syslogs(args.logdir, start)
    if times:    # do not leave most of the chart blank while history builds up
        start = max(start, times[0] - (end - times[0]) * 0.01)
    down, polled = judge_polls({d: ([t for t in failed if t >= start],
                                    [t for t in sorted(good) + fetched[d] if t >= start])
                                for d, (failed, good) in polls.items()})
    svg = render({
        'units': units, 'times': times, 'moves': moves,
        'down': down, 'polled': polled,
        'restarts': [t for t in restarts if t >= start],
        'tests': load_speedtests(args.logdir, start, units),
        'order': load_order(args.logdir),
        'firmware': load_firmware(args.logdir, end - timedelta(days=3)),
    }, start, end, args.hours)

    # replace in one step so a viewer or Dropbox never sees half a file
    tmp = args.output.with_name(f'.{args.output.name}.tmp')
    # Finder's preview doesn't assume UTF-8, so write anything beyond ASCII as &#NNNN;
    tmp.write_text(svg, encoding='ascii', errors='xmlcharrefreplace')
    os.replace(tmp, args.output)


if __name__ == '__main__':
    main()
