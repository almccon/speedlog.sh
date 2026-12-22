#!/usr/bin/env python3
"""decoplot.py — draw the unit/client snapshots from decolog.py as one SVG.

    decoplot.py [--hours 72] OUTPUT.svg LOGDIR [LOGDIR ...]

LOGDIR is a decolog.py output folder (deco-nodes.csv and deco-clients.csv).
Several folders can be given if more than one machine polls the same mesh.
Standard library only, so any Python 3.9+ will do.

One row per Deco unit, main unit first, all sharing one time axis:
  - status strip: connected / degraded / disconnected / no data
  - number of clients attached to the unit
  - satellites: 5 GHz backhaul link rate (the lower of rx and tx)
    main unit:  failed polls (the Deco timed out or could not be reached)

"Degraded" means connected, but offline to the internet, or on a wireless
backhaul with 5 GHz signal level 0-1 or no 5 GHz link rate reported.

A snapshot is assumed to hold until the next one, for at most HOLD minutes.
Anything beyond that is drawn as "no data", never as an outage.
"""

import argparse
import csv
import math
import os
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from html import escape
from pathlib import Path

HOLD = timedelta(minutes=15)    # snapshots are normally 10 minutes apart

INK, INK2, GRID, AXIS = '#191919', '#666666', '#e7e7e7', '#c2c2c2'
CLIENTS, RATE, POLLS = '#257de0', '#e24d8b', '#666666'
# color, strip height: height repeats the meaning for color-blind readers
STATUS = {
    'connected': ('#0aac23', 5),
    'degraded': ('#fbb315', 9),
    'disconnected': ('#dc3c3d', 14),
    'no data': ('#d4d4d4', 2),
}

WIDTH, LEFT, RIGHT = 1280, 236, 76
TOP, ROW, STRIP, PANEL, GAP = 92, 138, 14, 42, 12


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
    """Return ({mac: unit}, [snapshot times], [failed poll times])."""
    units, times, failures = {}, set(), []
    for d in dirs:
        counts = Counter()
        for c in read_csv(d / 'deco-clients.csv'):
            counts[c['timestamp'], c['deco_mac']] += 1
        for row in read_csv(d / 'deco-nodes.csv'):
            t = when(row)
            if t is None or t < start:
                continue
            if row['role'] == 'FAILED':
                failures.append(t)
                continue
            if not row['mac'] or row['group_status'] is None:
                continue
            times.add(t)
            u = units.setdefault(row['mac'], {'points': {}})
            u['name'], u['role'] = row['name'], row['role']
            u['points'][t] = {
                'status': classify(row),
                'clients': counts[row['timestamp'], row['mac']],
                'rate': link_rate(row),
                'link': row['connection_type'],
            }
    return units, sorted(times), sorted(failures)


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
    return next(m * mag for m in (1, 2, 4, 5, 10) if m * mag >= value)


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

    def line(self, x1, y1, x2, y2, color):
        self.out.append(f'<path d="M{x1:.1f} {y1:.1f}L{x2:.1f} {y2:.1f}" stroke="{color}"/>')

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


def render(units, times, failures, start, end, hours):
    order = sorted(units.values(), key=lambda u: (u['role'] != 'master', u['name'].lower()))
    height = TOP + ROW * max(len(order), 1) + 34
    svg = SVG()
    span = (end - start).total_seconds()
    plot_w = WIDTH - LEFT - RIGHT

    def x(t):
        return LEFT + (t - start).total_seconds() / span * plot_w

    svg.rect(0, 0, WIDTH, height, '#ffffff')
    svg.text(24, 32, 'Deco mesh', 18, INK, weight=600)
    if times:
        stale = end - times[-1]
        svg.text(24, 52, f'Last {hours:g} hours, drawn {end:%b %-d, %Y, %-I:%M %p}. '
                         f'Latest snapshot {times[-1]:%b %-d, %-I:%M %p} ({ago(stale)} ago).', 12)
        if stale > 2 * HOLD:
            svg.text(24, 70, f'⚠ No new snapshots for {ago(stale)}: check the machine running decolog.py.',
                     12, '#b3261e', weight=600)
    else:
        svg.text(24, 52, f'No snapshots in the last {hours:g} hours.', 12)

    lx = WIDTH - RIGHT - 450
    for name, (color, h) in STATUS.items():
        svg.rect(lx, 32 - h, 22, h, color)
        svg.text(lx + 28, 32, name.capitalize(), 12)
        lx += 122

    tick_list = ticks(start, end)
    daily = len(tick_list) > 1 and tick_list[1] - tick_list[0] >= timedelta(hours=23)
    max_clients = nice_max(max((p['clients'] for u in order for p in u['points'].values()),
                               default=0), 4)
    max_rate = nice_max(max((p['rate'] or 0 for u in order for p in u['points'].values()),
                            default=0), 100)
    # failed polls per bin, wide enough that a bar is visible
    bin_s = next(s for s in (600, 1800, 3600, 7200, 21600, 86400, 604800, 10**9)
                 if s / span * plot_w >= 5)
    bins = Counter(int(t.timestamp() // bin_s) for t in failures)
    bin_label = {600: '10 min', 1800: '30 min', 3600: 'hour', 7200: '2 hours',
                 21600: '6 hours', 86400: 'day', 604800: 'week'}.get(bin_s, 'bin')
    max_polls = nice_max(max(bins.values(), default=0), 4)

    for i, u in enumerate(order):
        y0 = TOP + i * ROW
        y1, y2 = y0 + STRIP + GAP, y0 + STRIP + PANEL + 2 * GAP
        master = u['role'] == 'master'
        sp = spans(u['points'], end)
        last = u['points'][max(u['points'])]

        # --- left column: name and summary
        seen = defaultdict(float)
        for a, b, p in sp:
            seen[p['status']] += (b - a).total_seconds()
        total = sum(seen.values()) or 1
        up = 100 * (1 - seen['disconnected'] / total)
        states = [p['status'] == 'disconnected' for _, _, p in sp]
        drops = sum(b and not a for a, b in zip(states, states[1:]))
        svg.text(24, y0 + 13, u['name'], 14, INK, weight=600)
        svg.text(24, y0 + 30, 'Main unit' if master else 'Satellite', 11)
        svg.text(24, y0 + 50, f'Up {up:.0f}% of observed time', 11)
        svg.text(24, y0 + 65, f'{drops} drop{"" if drops == 1 else "s"} seen', 11)

        # --- grid
        for t in tick_list:
            svg.line(x(t), y1, x(t), y2 + PANEL, GRID)
        for top, vmax, label in (
                (y1, max_clients, 'clients'),
                (y2, max_polls if master else max_rate,
                 f'failed polls/{bin_label}' if master else 'Mbps')):
            svg.line(LEFT, top, LEFT + plot_w, top, GRID)
            svg.line(LEFT, top + PANEL, LEFT + plot_w, top + PANEL, AXIS)
            svg.text(LEFT - 6, top + 4, f'{vmax:,.0f}', 10, anchor='end')
            svg.text(LEFT - 6, top + PANEL + 3, '0', 10, anchor='end')
            svg.text(LEFT - 6, top + PANEL / 2 + 4, label, 10, anchor='end')

        # --- status strip, with a faint tint through the panels when down
        svg.rect(LEFT, y0 + STRIP - 2, plot_w, 2, STATUS['no data'][0])
        for a, b, status in merge_status(sp):
            color, h = STATUS[status]
            tip = f'{u["name"]}: {status}, {a:%b %-d %-I:%M %p} to {b:%b %-d %-I:%M %p}'
            if status == 'disconnected':
                svg.rect(x(a), y1, x(b) - x(a), y2 + PANEL - y1, color, fill_opacity=0.08)
            svg.rect(x(a), y0 + STRIP - h, x(b) - x(a), h, color, tip)

        # --- clients
        draw_steps(svg, x, lambda v: y1 + PANEL * (1 - v / max_clients),
                   [(a, b, p['clients']) for a, b, p in sp], CLIENTS)
        rx = LEFT + plot_w + 8
        svg.text(rx, y1 + 18, f'{last["clients"]}', 13, INK, weight=600)
        svg.text(rx, y1 + 32, 'latest', 10)

        # --- backhaul rate, or failed polls for the main unit
        if master:
            for b, n in bins.items():
                a = datetime.fromtimestamp(b * bin_s).astimezone()
                xa = max(x(a), LEFT)
                xb = min(x(a + timedelta(seconds=bin_s)), LEFT + plot_w)
                h = PANEL * n / max_polls
                svg.rect(xa, y2 + PANEL - h, xb - xa - 1, h, POLLS,
                         f'{n} failed polls from {a:%b %-d %-I:%M %p}')
            svg.text(rx, y2 + 18, f'{len(failures)}', 13, INK, weight=600)
            svg.text(rx, y2 + 32, 'in total', 10)
        else:
            draw_steps(svg, x, lambda v: y2 + PANEL * (1 - v / max_rate),
                       [(a, b, p['rate']) for a, b, p in sp], RATE)
            wired = [(a, b) for a, b, p in sp if p['link'] == 'wired']
            for a, b in wired:    # a cable has no radio link rate to plot
                svg.rect(x(a), y2 + PANEL - 3, x(b) - x(a), 3, AXIS,
                         f'Wired backhaul, {a:%b %-d %-I:%M %p}')
            if last['link'] == 'wired':
                value = 'wired'
            else:
                value = f'{last["rate"]:,.0f}' if last['rate'] else '–'
            svg.text(rx, y2 + 18, value, 13, INK, weight=600)
            svg.text(rx, y2 + 32, 'latest', 10)

    base = TOP + ROW * len(order) - 4
    for t in tick_list:
        label = f'{t:%b %-d}' if daily or (t.hour == 0 and t.minute == 0) else f'{t:%-I:%M %p}'
        svg.text(x(t), base, label, 11, anchor='middle')
    svg.text(LEFT, base + 22, 'Blue: clients on the unit. Pink: 5 GHz backhaul link rate, '
             'the lower of rx and tx; gray base line: wired backhaul. '
             'Drops between snapshots are not visible.', 11)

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
    units, times, failures = load(args.logdir, start)
    if times:    # do not leave most of the chart blank while history builds up
        start = max(start, times[0] - (end - times[0]) * 0.01)
        failures = [t for t in failures if t >= start]
    svg = render(units, times, failures, start, end, args.hours)

    # replace in one step so a viewer or Dropbox never sees half a file
    tmp = args.output.with_name(f'.{args.output.name}.tmp')
    tmp.write_text(svg, encoding='utf-8')
    os.replace(tmp, args.output)


if __name__ == '__main__':
    main()
