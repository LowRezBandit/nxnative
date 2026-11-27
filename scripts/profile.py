#!/usr/bin/env python3
"""Zero-setup interactive profiling & build-over-build comparison framework for nxnative Mac .app builds.

Subcommands:
  run <App.app>         Launch an .app interactively (--no-launcher), optionally capture DM_HITCH_DUMP
                        and `sample` CPU profile, parse the log on exit, and update history + report.
  ingest <App|TitleID>  Parse an existing ~/Library/Logs/nxnative/<id>.log (or --log PATH) into history.
  compare <TitleID>     Compare two builds (by DMCommit prefix or run index) or latest vs baseline.
  report [<TitleID>]    Regenerate per-game report.md and cross-game summary.md.
"""
import argparse
import collections
import datetime
import hashlib
import json
import os
import plistlib
import platform
import re
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DEFAULT_OUT = REPO / 'optimisations' / 'profiles'
LOGS_DIR = Path.home() / 'Library' / 'Logs' / 'nxnative'


def read_app_info(app_path: Path) -> dict:
    """Extract bundle metadata from <App>.app/Contents/Info.plist."""
    plist_path = app_path / 'Contents' / 'Info.plist'
    if not plist_path.is_file():
        raise SystemExit(f'Info.plist not found: {plist_path}')
    p = plistlib.loads(plist_path.read_bytes())
    tid = str(p.get('DMTitleID', '')).upper()
    if not tid:
        raise SystemExit(f'DMTitleID missing in {plist_path}')
    return {
        'title_id': tid,
        'name': p.get('CFBundleName', app_path.stem),
        'version': p.get('CFBundleShortVersionString', ''),
        'commit': p.get('DMCommit', ''),
        'chain': p.get('DMChain', ''),
        'game_mode_plist': bool(p.get('LSSupportsGameMode', False)),
        'app_path': str(app_path),
    }


def _median(vals):
    return round(statistics.median(vals), 3) if vals else None


def parse_log(text: str, warmup_frame: int = 1500) -> dict:
    """Parse an nxnative host log into structured performance, longframe, and hitch metrics."""
    lines = text.splitlines()
    meta = {
        'commit': '', 'chain': '', 'title_id': '', 'env': {},
        'main_base': None, 'main_size': None, 'red_lines': [],
        'total_frames': 0, 'duration_s': 0.0,
    }

    # First pass: metadata, drains, modules
    drains = set()
    for l in lines:
        if m := re.search(r'\[dm\] build: commit (\S+), shader chain (\S+), profile (\S+)', l):
            meta['commit'], meta['chain'], meta['title_id'] = m.group(1), m.group(2), m.group(3).upper()
        elif m := re.search(r'launcher: env (\w+)=([^\s(]+)', l):
            meta['env'][m.group(1)] = m.group(2)
        elif m := re.search(r'\[dm\] main: base (0x[0-9a-fA-F]+) size (0x[0-9a-fA-F]+)', l):
            meta['main_base'] = int(m.group(1), 16)
            meta['main_size'] = int(m.group(2), 16)
        elif '[RED]' in l:
            meta['red_lines'].append(l.strip())
        elif m := re.search(r'\(drain #\d+, frame (\d+)', l):
            drains.add(int(m.group(1)))

    # Timing windows
    timings = []
    intervals = {}
    onscreen = []
    powers = []
    yields = []
    footprints = []
    mem_pressure_warn = 0
    mem_pressure_crit = 0
    audio_underruns = 0
    display_link = {'drains': 0, 'late_latch_timeouts': 0, 'late_latch_exits': 0}

    for l in lines:
        if m := re.search(
            r'timing up to frame (\d+): frame time p50 ([\d.]+) / p95 ([\d.]+) / max ([\d.]+) ms.*'
            r'NVN submit\+present p50 ([\d.]+) / p95 ([\d.]+) / max ([\d.]+) ms.*'
            r'GPU p50 ([\d.]+) / p95 ([\d.]+) / max ([\d.]+) ms', l
        ):
            fr = int(m.group(1))
            meta['total_frames'] = max(meta['total_frames'], fr)
            timings.append({
                'frame': fr,
                'ft_p50': float(m.group(2)), 'ft_p95': float(m.group(3)), 'ft_max': float(m.group(4)),
                'sub_p50': float(m.group(5)), 'sub_p95': float(m.group(6)), 'sub_max': float(m.group(7)),
                'gpu_p50': float(m.group(8)), 'gpu_p95': float(m.group(9)), 'gpu_max': float(m.group(10)),
            })
        elif m := re.search(r'frame interval up to frame (\d+): >16\.7ms (\d+) / (\d+) frames, p99 ([\d.]+) ms', l):
            intervals[int(m.group(1))] = float(m.group(4))
        elif m := re.search(
            r'on-screen up to frame (\d+): (\d+) frames, dropped (\d+) \(discarded (\d+)\), p99 ([\d.]+) ms; '
            r'intervals at the hold / one vsync longer / two or more (\d+) / (\d+) / (\d+); footprint (\d+) MiB', l
        ):
            onscreen.append({
                'frame': int(m.group(1)), 'n': int(m.group(2)),
                'dropped': int(m.group(3)), 'discarded': int(m.group(4)),
                'plus1': int(m.group(7)), 'plus2': int(m.group(8)),
            })
            footprints.append(int(m.group(9)))
        elif m := re.search(r'power up to frame (\d+): CPU energy ([\d.]+) W, ([\d.]+) mJ per frame.*CPU (\d+)% \(100 = one core\)', l):
            powers.append({
                'frame': int(m.group(1)), 'watts': float(m.group(2)),
                'mj': float(m.group(3)), 'cpu_pct': int(m.group(4)),
            })
        elif m := re.search(r'main thread yields per frame (\d+) / ([\d.]+) ms', l):
            yields.append(int(m.group(1)))
        elif m := re.search(r'memory pressure events warn (\d+), critical (\d+)', l):
            mem_pressure_warn = max(mem_pressure_warn, int(m.group(1)))
            mem_pressure_crit = max(mem_pressure_crit, int(m.group(2)))
        elif m := re.search(r'audio #0 device callbacks \d+:.*in these \d+, (\d+) underruns', l):
            audio_underruns += int(m.group(1))
        elif m := re.search(r'standing frames drained (\d+) times; late latch took \d+ presents, timed out (\d+) times', l):
            display_link['drains'] = max(display_link['drains'], int(m.group(1)))
            display_link['late_latch_timeouts'] = max(display_link['late_latch_timeouts'], int(m.group(2)))
        elif m := re.search(r'(\d+) exits \(\d+ late GPU\)', l):
            display_link['late_latch_exits'] = max(display_link['late_latch_exits'], int(m.group(1)))

    # [longframe] parsing & categorization
    longframes = []
    for l in lines:
        if m := re.search(
            r'\[longframe\] frame (\d+) \(([\d.]+) s\) whole frame ([\d.]+) ms, submit\+present ([\d.]+) ms, GPU ([\d.]+) ms; '
            r'new pipelines (\d+) \+ shader libraries (\d+), ([\d.]+) ms in all; '
            r'texture uploads (\d+) first \+ (\d+) re-uploads, ([\d.]+) MB / ([\d.]+) ms', l
        ):
            fr, t_s = int(m.group(1)), float(m.group(2))
            whole, sub, gpu = float(m.group(3)), float(m.group(4)), float(m.group(5))
            pso, shlib, pso_ms = int(m.group(6)), int(m.group(7)), float(m.group(8))
            meta['duration_s'] = max(meta['duration_s'], t_s)
            if pso > 0 or shlib > 0 or pso_ms > 1.0:
                cat = 'pso_compile'
            elif fr in drains or (fr - 1) in drains:
                cat = 'drain_wait'
            elif sub > 10.0:
                cat = 'submit_stall'
            else:
                cat = 'game_cpu'
            longframes.append({'frame': fr, 't_s': t_s, 'whole_ms': whole, 'sub_ms': sub, 'gpu_ms': gpu, 'cat': cat})

    # DM_HITCH_DUMP parsing: collect main-thread top guest locations
    hitch_dumps = 0
    hitch_locs = collections.Counter()
    in_hitch = False
    for l in lines:
        if re.search(r'\[dm\] hitch dump \d+: no present for', l):
            hitch_dumps += 1
            in_hitch = True
            continue
        if in_hitch:
            if not l.startswith('[dm]   0x'):
                in_hitch = False
                continue
            if "'main thread'" in l:
                m = re.search(r'at:(?: \[[^\]]*\])?\s+(\S+)', l)
                if m:
                    hitch_locs[m.group(1)] += 1

    # Steady-state slice (falls back to all windows if run < warmup_frame)
    steady = [t for t in timings if t['frame'] >= warmup_frame] or timings
    steady_p99 = [intervals[t['frame']] for t in steady if t['frame'] in intervals]
    steady_pwr = [p for p in powers if p['frame'] >= warmup_frame] or powers
    steady_lf = [lf for lf in longframes if lf['frame'] >= warmup_frame]
    all_lf_cats = collections.Counter(lf['cat'] for lf in longframes)
    steady_lf_cats = collections.Counter(lf['cat'] for lf in steady_lf)

    total_on = sum(o['n'] for o in onscreen)
    total_dropped = sum(o['dropped'] for o in onscreen)
    total_plus1 = sum(o['plus1'] for o in onscreen)
    total_plus2 = sum(o['plus2'] for o in onscreen)

    if not meta['duration_s'] and meta['total_frames']:
        meta['duration_s'] = round(meta['total_frames'] / 60.0, 1)

    return {
        'meta': meta,
        'metrics': {
            'total_frames': meta['total_frames'],
            'duration_s': round(meta['duration_s'], 1),
            'ft_p50': _median([t['ft_p50'] for t in steady]),
            'ft_p95': _median([t['ft_p95'] for t in steady]),
            'ft_p99': _median(steady_p99),
            'ft_max': round(max((t['ft_max'] for t in steady), default=0.0), 2),
            'ft_max_all': round(max((t['ft_max'] for t in timings), default=0.0), 2),
            'sub_p50': _median([t['sub_p50'] for t in steady]),
            'gpu_p50': _median([t['gpu_p50'] for t in steady]),
            'gpu_max': round(max((t['gpu_max'] for t in steady), default=0.0), 2),
            'cpu_pct': _median([p['cpu_pct'] for p in steady_pwr]),
            'watts': _median([p['watts'] for p in steady_pwr]),
            'yields_per_frame': _median(yields),
            'onscreen_frames': total_on,
            'dropped': total_dropped,
            'dropped_pct': round((100.0 * total_dropped / total_on), 3) if total_on else 0.0,
            'vsync_plus1': total_plus1,
            'vsync_plus2': total_plus2,
            'longframes_total': len(longframes),
            'longframes_steady': len(steady_lf),
            'lf_game_cpu': all_lf_cats['game_cpu'],
            'lf_game_cpu_steady': steady_lf_cats['game_cpu'],
            'lf_drain_wait': all_lf_cats['drain_wait'],
            'lf_pso_compile': all_lf_cats['pso_compile'],
            'lf_submit_stall': all_lf_cats['submit_stall'],
            'footprint_peak_mib': max(footprints) if footprints else None,
            'mem_pressure_warn': mem_pressure_warn,
            'mem_pressure_crit': mem_pressure_crit,
            'audio_underruns': audio_underruns,
            'red_count': len(meta['red_lines']),
            'hitch_dumps': hitch_dumps,
            'hitch_top_pcs': hitch_locs.most_common(8),
            'display_link': display_link,
        },
    }


def parse_sample_output(sample_text: str, main_base: int | None = None, main_size: int | None = None, top_n: int = 10) -> list[dict]:
    """Extract top leaf/hot symbols from macOS `sample` output, annotating guest `main+0x...` addresses."""
    counts = collections.Counter()
    in_sort = False
    for l in sample_text.splitlines():
        if 'Sort by top of stack' in l:
            in_sort = True
            continue
        if in_sort:
            if not l.strip():
                if counts:
                    break
                continue
            m = re.match(r'^\s*(.+?)\s+(\d+)\s*$', l)
            if m:
                sym, n = m.group(1).strip(), int(m.group(2))
                if main_base and main_size:
                    hm = re.search(r'(0x[0-9a-fA-F]+)', sym)
                    if hm:
                        addr = int(hm.group(1), 16)
                        if main_base <= addr < main_base + main_size:
                            sym = f'main+{hex(addr - main_base)}'
                counts[sym] += n
    return [{'symbol': s, 'samples': n} for s, n in counts.most_common(top_n)]


def history_path(out_dir: Path, title_id: str) -> Path:
    return out_dir / title_id.upper() / 'history.jsonl'


def load_history(out_dir: Path, title_id: str) -> list[dict]:
    p = history_path(out_dir, title_id)
    if not p.is_file():
        return []
    rows = []
    for ln in p.read_text(encoding='utf-8').splitlines():
        if ln.strip():
            rows.append(json.loads(ln))
    return rows


def append_record(out_dir: Path, record: dict) -> tuple[bool, list[dict]]:
    """Append record to history.jsonl if its log_sha256 is not already present. Returns (added, all_rows)."""
    tid = record['title_id'].upper()
    p = history_path(out_dir, tid)
    p.parent.mkdir(parents=True, exist_ok=True)
    rows = load_history(out_dir, tid)
    if any(r.get('log_sha256') == record.get('log_sha256') for r in rows):
        return False, rows
    rows.append(record)
    with p.open('a', encoding='utf-8') as f:
        f.write(json.dumps(record, sort_keys=True) + '\n')
    return True, rows


def _fmt(v, unit=''):
    if v is None:
        return '-'
    if isinstance(v, float):
        return f'{v:.2f}{unit}'
    return f'{v}{unit}'


def _ascii_bar(val: float | None, max_val: float, width: int = 20) -> str:
    if val is None or max_val <= 0:
        return ''
    n = max(1, min(width, round((val / max_val) * width)))
    return '█' * n


def aggregate_by_build(rows: list[dict]) -> list[dict]:
    """Group runs by (commit, version) in chronological order and average numeric metrics."""
    groups = collections.OrderedDict()
    for r in rows:
        key = (r.get('commit') or 'unknown', r.get('version') or '-')
        groups.setdefault(key, []).append(r)
    num_keys = (
        'ft_p50', 'ft_p95', 'ft_p99', 'ft_max', 'sub_p50', 'gpu_p50', 'gpu_max',
        'cpu_pct', 'yields_per_frame', 'dropped_pct', 'lf_game_cpu_steady',
        'lf_pso_compile', 'lf_drain_wait', 'footprint_peak_mib', 'audio_underruns',
    )
    out = []
    for (commit, ver), grp in groups.items():
        avg = {}
        for k in num_keys:
            vals = [g['metrics'][k] for g in grp if g['metrics'].get(k) is not None]
            avg[k] = round(sum(vals) / len(vals), 2) if vals else None
        out.append({
            'commit': commit, 'version': ver, 'runs': len(grp),
            'last_ts': grp[-1]['timestamp'], 'metrics': avg,
        })
    return out


def compute_deltas(base_m: dict, cand_m: dict) -> list[dict]:
    """Compute metric deltas between baseline and candidate (lower_is_better=True for all perf metrics)."""
    specs = [
        ('ft_p50', 'Frame p50 (ms)', True),
        ('ft_p95', 'Frame p95 (ms)', True),
        ('ft_p99', 'Frame p99 (ms)', True),
        ('ft_max', 'Frame max steady (ms)', True),
        ('sub_p50', 'Submit+Present p50 (ms)', True),
        ('gpu_p50', 'GPU p50 (ms)', True),
        ('gpu_max', 'GPU max (ms)', True),
        ('cpu_pct', 'CPU % (100=1 core)', True),
        ('yields_per_frame', 'Main yields/frame', True),
        ('dropped_pct', 'Dropped frames %', True),
        ('lf_game_cpu_steady', 'Steady CPU spikes', True),
        ('lf_pso_compile', 'PSO compile spikes', True),
        ('lf_drain_wait', 'Display-link drains', True),
        ('footprint_peak_mib', 'Peak footprint (MiB)', True),
        ('audio_underruns', 'Audio underruns', True),
    ]
    rows = []
    for key, label, lower_better in specs:
        b, c = base_m.get(key), cand_m.get(key)
        if b is None or c is None:
            continue
        diff = c - b
        pct = (100.0 * diff / b) if b != 0 else (0.0 if diff == 0 else float('inf'))
        if abs(diff) < 1e-6 or (b != 0 and abs(pct) < 1.0 and abs(diff) < 0.2):
            verdict = 'SAME'
        elif (diff < 0) == lower_better:
            verdict = 'BETTER'
        else:
            verdict = 'WORSE'
        rows.append({'key': key, 'label': label, 'base': b, 'cand': c, 'diff': diff, 'pct': pct, 'verdict': verdict})
    return rows


def render_delta_table(base_label: str, cand_label: str, deltas: list[dict]) -> list[str]:
    lines = [
        f'| Metric | {base_label} | {cand_label} | Delta | Verdict |',
        '|---|---:|---:|---:|---|',
    ]
    for d in deltas:
        pct_s = 'n/a' if d['pct'] == float('inf') else f'{d["pct"]:+.1f}%'
        lines.append(f'| {d["label"]} | {_fmt(d["base"])} | {_fmt(d["cand"])} | {d["diff"]:+.2f} ({pct_s}) | **{d["verdict"]}** |')
    return lines


def write_game_report(out_dir: Path, title_id: str) -> Path | None:
    rows = load_history(out_dir, title_id)
    if not rows:
        return None
    name = rows[-1].get('name') or title_id
    builds = aggregate_by_build(rows)
    lines = [
        f'# Performance History: {name} (`{title_id}`)',
        '',
        f'- **Recorded runs:** {len(rows)} across {len(builds)} build(s)',
        f'- **Latest build:** `{builds[-1]["commit"]}` (v{builds[-1]["version"]}, {builds[-1]["last_ts"]})',
        '',
        '## Build-Over-Build Trend (Averaged by Commit)',
        '',
        '| Build (`DMCommit`) | Ver | Runs | ft p50 | ft p95 | ft p99 | sub p50 | GPU p50 | CPU% | Yields/fr | Drop% | CPU spikes | PSO spikes | Mem MiB | Trend (`ft p95`) |',
        '|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|',
    ]
    max_p95 = max((b['metrics']['ft_p95'] or 0.0) for b in builds) or 1.0
    for b in builds:
        m = b['metrics']
        bar = _ascii_bar(m['ft_p95'], max_p95, 16)
        lines.append(
            f'| `{b["commit"][:14]}` | {b["version"]} | {b["runs"]} | {_fmt(m["ft_p50"])} | {_fmt(m["ft_p95"])} | {_fmt(m["ft_p99"])} | '
            f'{_fmt(m["sub_p50"])} | {_fmt(m["gpu_p50"])} | {_fmt(m["cpu_pct"])} | {_fmt(m["yields_per_frame"])} | '
            f'{_fmt(m["dropped_pct"], "%")} | {_fmt(m["lf_game_cpu_steady"])} | {_fmt(m["lf_pso_compile"])} | '
            f'{_fmt(m["footprint_peak_mib"])} | `{bar}` |'
        )

    if len(builds) >= 2:
        lines += ['', '## Latest Build vs. Previous Build', '']
        lines += render_delta_table(f'Prev (`{builds[-2]["commit"][:12]}`)', f'Latest (`{builds[-1]["commit"][:12]}`)',
                                    compute_deltas(builds[-2]['metrics'], builds[-1]['metrics']))
    if len(builds) >= 3:
        lines += ['', '## Latest Build vs. First Baseline', '']
        lines += render_delta_table(f'Baseline (`{builds[0]["commit"][:12]}`)', f'Latest (`{builds[-1]["commit"][:12]}`)',
                                    compute_deltas(builds[0]['metrics'], builds[-1]['metrics']))

    lines += [
        '',
        '## All Recorded Runs',
        '',
        '| # | Timestamp | Build | Frames | Dur (s) | ft p50/p95/max | GPU p50/max | CPU% | Steady CPU Spikes | PSO Spikes | Note |',
        '|---:|---|---|---:|---:|---|---|---:|---:|---:|---|',
    ]
    for idx, r in enumerate(rows, 1):
        m = r['metrics']
        lines.append(
            f'| {idx} | {r["timestamp"][:19]} | `{r.get("commit", "")[:12]}` | {m["total_frames"]} | {m["duration_s"]} | '
            f'{_fmt(m["ft_p50"])}/{_fmt(m["ft_p95"])}/{_fmt(m["ft_max"])} | {_fmt(m["gpu_p50"])}/{_fmt(m["gpu_max"])} | '
            f'{_fmt(m["cpu_pct"])} | {m["lf_game_cpu_steady"]} | {m["lf_pso_compile"]} | {r.get("note", "")} |'
        )

    latest = rows[-1]
    if latest['metrics'].get('hitch_top_pcs'):
        lines += ['', '## Latest `DM_HITCH_DUMP` Main-Thread Hot PCs', '']
        for pc, cnt in latest['metrics']['hitch_top_pcs']:
            lines.append(f'- `{pc}`: {cnt} hit(s)')
    if latest.get('sample_top'):
        lines += ['', '## Latest `sample` Hot Symbols', '']
        for s in latest['sample_top']:
            lines.append(f'- `{s["symbol"]}`: {s["samples"]} samples')

    out_path = out_dir / title_id.upper() / 'report.md'
    out_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return out_path


def write_summary_report(out_dir: Path) -> Path:
    """Write cross-game summary.md across all title IDs in out_dir."""
    lines = [
        '# Cross-Game Performance Summary',
        '',
        '| Title ID | Game | Build (`DMCommit`) | Runs | ft p50 | ft p95 | ft p99 | GPU p50 | CPU% | Steady CPU Spikes | Mem MiB |',
        '|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|',
    ]
    if out_dir.is_dir():
        for d in sorted(out_dir.iterdir()):
            if not d.is_dir() or not (d / 'history.jsonl').is_file():
                continue
            rows = load_history(out_dir, d.name)
            if not rows:
                continue
            r = rows[-1]
            m = r['metrics']
            lines.append(
                f'| `{d.name}` | {r.get("name", d.name)} | `{r.get("commit", "")[:12]}` | {len(rows)} | '
                f'{_fmt(m["ft_p50"])} | {_fmt(m["ft_p95"])} | {_fmt(m["ft_p99"])} | {_fmt(m["gpu_p50"])} | '
                f'{_fmt(m["cpu_pct"])} | {m["lf_game_cpu_steady"]} | {_fmt(m["footprint_peak_mib"])} |'
            )
    out_dir.mkdir(parents=True, exist_ok=True)
    p = out_dir / 'summary.md'
    p.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return p


def ingest_log(log_path: Path, app_info: dict | None, out_dir: Path, note: str = '', sample_top: list | None = None) -> tuple[bool, dict, Path]:
    text = log_path.read_text(encoding='utf-8', errors='replace')
    parsed = parse_log(text)
    meta = parsed['meta']
    tid = (app_info['title_id'] if app_info else meta['title_id']).upper()
    if not tid:
        raise SystemExit(f'Could not determine Title ID from {log_path}')
    record = {
        'timestamp': datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'),
        'title_id': tid,
        'name': app_info['name'] if app_info else tid,
        'version': app_info['version'] if app_info else '',
        'commit': meta['commit'] or (app_info['commit'] if app_info else ''),
        'chain': meta['chain'] or (app_info['chain'] if app_info else ''),
        'machine': platform.machine(),
        'macos': platform.mac_ver()[0],
        'env': meta['env'],
        'note': note,
        'log_sha256': hashlib.sha256(text.encode('utf-8', errors='replace')).hexdigest(),
        'metrics': parsed['metrics'],
        'sample_top': sample_top or [],
    }
    added, _ = append_record(out_dir, record)
    rep = write_game_report(out_dir, tid)
    write_summary_report(out_dir)
    return added, record, rep


def find_dmhost_pid(launcher_pid: int) -> int | None:
    r = subprocess.run(['pgrep', '-P', str(launcher_pid), 'dmhost'], capture_output=True, text=True)
    for ln in r.stdout.splitlines():
        if ln.strip().isdigit():
            return int(ln.strip())
    return None


def cmd_run(args):
    app = Path(args.app).resolve()
    info = read_app_info(app)
    launcher = app / 'Contents' / 'MacOS' / 'nxnative'
    if not launcher.is_file():
        raise SystemExit(f'Launcher not found: {launcher}')
    env = os.environ.copy()
    if args.hitch:
        env['DM_HITCH_DUMP'] = args.hitch
    print(f'Launching {info["name"]} ({info["title_id"]}, commit {info["commit"]})...')
    proc = subprocess.Popen([str(launcher), '--no-launcher'], env=env)
    sample_top = []
    if args.sample > 0:
        time.sleep(args.sample_delay)
        if proc.poll() is None:
            pid = find_dmhost_pid(proc.pid)
            if pid:
                tmp_sample = Path('/tmp') / f'nxnative_sample_{info["title_id"]}.txt'
                print(f'Capturing {args.sample}s CPU sample on dmhost (PID {pid})...')
                subprocess.run(['sample', str(pid), str(args.sample), '-file', str(tmp_sample)], capture_output=True)
                if tmp_sample.is_file():
                    log_path = LOGS_DIR / f'{info["title_id"]}.log'
                    base_info = parse_log(log_path.read_text(errors='replace'))['meta'] if log_path.is_file() else {}
                    sample_top = parse_sample_output(tmp_sample.read_text(errors='replace'),
                                                     base_info.get('main_base'), base_info.get('main_size'))
                    tmp_sample.unlink(missing_ok=True)
    rc = proc.wait()
    print(f'Game exited with code {rc}. Parsing log...')
    log_path = LOGS_DIR / f'{info["title_id"]}.log'
    if not log_path.is_file():
        raise SystemExit(f'Log not found after exit: {log_path}')
    added, rec, rep = ingest_log(log_path, info, Path(args.out), note=args.note, sample_top=sample_top)
    print(f'{"Recorded" if added else "Already recorded"} run for {info["title_id"]} -> {rep}')


def cmd_ingest(args):
    target = Path(args.target)
    if target.suffix == '.app' or (target.is_dir() and (target / 'Contents/Info.plist').is_file()):
        info = read_app_info(target.resolve())
        tid = info['title_id']
    else:
        info = None
        tid = args.target.upper()
    log_path = Path(args.log) if args.log else (LOGS_DIR / f'{tid}.log')
    if not log_path.is_file():
        raise SystemExit(f'Log file not found: {log_path}')
    added, rec, rep = ingest_log(log_path, info, Path(args.out), note=args.note)
    m = rec['metrics']
    print(f'{"Recorded" if added else "Already recorded"} {tid} ({rec["commit"] or "unknown"}): '
          f'ft p50={_fmt(m["ft_p50"])} p95={_fmt(m["ft_p95"])} p99={_fmt(m["ft_p99"])} ms, '
          f'steady CPU spikes={m["lf_game_cpu_steady"]}, PSO spikes={m["lf_pso_compile"]} -> {rep}')


def _select_build(builds: list[dict], spec: str | None, default_idx: int) -> dict:
    if spec is None:
        return builds[default_idx]
    if spec.lstrip('-').isdigit():
        idx = int(spec)
        return builds[idx - 1 if idx > 0 else idx]
    for b in reversed(builds):
        if b['commit'].startswith(spec):
            return b
    raise SystemExit(f'Build matching "{spec}" not found')


def cmd_compare(args):
    out_dir = Path(args.out)
    rows = load_history(out_dir, args.title_id.upper())
    if len(rows) < 2:
        raise SystemExit(f'Need at least 2 recorded runs for {args.title_id} (have {len(rows)})')
    builds = aggregate_by_build(rows)
    if len(builds) >= 2:
        b = _select_build(builds, args.baseline, -2)
        c = _select_build(builds, args.candidate, -1)
        b_lbl, c_lbl = f'{b["commit"][:12]} (n={b["runs"]})', f'{c["commit"][:12]} (n={c["runs"]})'
        deltas = compute_deltas(b['metrics'], c['metrics'])
    else:
        b, c = rows[-2], rows[-1]
        b_lbl, c_lbl = f'Run #{len(rows)-1}', f'Run #{len(rows)}'
        deltas = compute_deltas(b['metrics'], c['metrics'])
    print('\n'.join(render_delta_table(b_lbl, c_lbl, deltas)))


def cmd_report(args):
    out_dir = Path(args.out)
    if args.title_id:
        rep = write_game_report(out_dir, args.title_id.upper())
        if not rep:
            raise SystemExit(f'No history for {args.title_id}')
        print(f'Wrote {rep}')
    else:
        if out_dir.is_dir():
            for d in sorted(out_dir.iterdir()):
                if d.is_dir() and (d / 'history.jsonl').is_file():
                    rep = write_game_report(out_dir, d.name)
                    if rep:
                        print(f'Wrote {rep}')
    sum_p = write_summary_report(out_dir)
    print(f'Wrote {sum_p}')


def main(argv=None):
    ap = argparse.ArgumentParser(prog='profile.py', description='Zero-setup interactive profiling & build comparison for nxnative .app builds')
    sub = ap.add_subparsers(dest='cmd', required=True)

    p_run = sub.add_parser('run', help='Launch a .app interactively, profile it, and record results')
    p_run.add_argument('app', help='Path to <Game>.app')
    p_run.add_argument('--hitch', default='25:25', help='DM_HITCH_DUMP value (default: 25:25; empty to disable)')
    p_run.add_argument('--no-hitch', action='store_true', help='Disable DM_HITCH_DUMP')
    p_run.add_argument('--sample', type=int, default=0, help='Optional `sample` duration in seconds (0 = off)')
    p_run.add_argument('--sample-delay', type=int, default=30, help='Seconds to wait before running `sample` (default: 30)')
    p_run.add_argument('--note', default='', help='Optional note for this run')
    p_run.add_argument('--out', default=str(DEFAULT_OUT), help='Output profiles directory')

    p_ing = sub.add_parser('ingest', help='Ingest an existing log into history')
    p_ing.add_argument('target', help='<Game>.app or <TitleID>')
    p_ing.add_argument('--log', help='Explicit log path (default: ~/Library/Logs/nxnative/<id>.log)')
    p_ing.add_argument('--note', default='', help='Optional note for this run')
    p_ing.add_argument('--out', default=str(DEFAULT_OUT), help='Output profiles directory')

    p_cmp = sub.add_parser('compare', help='Compare two builds of a game')
    p_cmp.add_argument('title_id', help='Game Title ID')
    p_cmp.add_argument('--baseline', help='Baseline DMCommit prefix or 1-based build index (default: previous)')
    p_cmp.add_argument('--candidate', help='Candidate DMCommit prefix or 1-based build index (default: latest)')
    p_cmp.add_argument('--out', default=str(DEFAULT_OUT), help='Output profiles directory')

    p_rep = sub.add_parser('report', help='Regenerate Markdown reports')
    p_rep.add_argument('title_id', nargs='?', help='Optional Title ID (default: all)')
    p_rep.add_argument('--out', default=str(DEFAULT_OUT), help='Output profiles directory')

    args = ap.parse_args(argv)
    if args.cmd == 'run':
        if args.no_hitch:
            args.hitch = ''
        cmd_run(args)
    elif args.cmd == 'ingest':
        cmd_ingest(args)
    elif args.cmd == 'compare':
        cmd_compare(args)
    elif args.cmd == 'report':
        cmd_report(args)


if __name__ == '__main__':
    main()
