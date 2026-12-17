import argparse
import csv
import json
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .analysis import States, aggregate, analyze_window, choose_modes
from .common import MODEL_LABELS, digest, save, stats
from .debug import audit
from .inputs import Arena, classify
from .reader import read, supports
from .render import chain_label, render
from .verify import verify

ROOT = Path(__file__).resolve().parents[1]


def epoch_ns(value):
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError('exclude-window timestamps require a timezone, e.g. +08:00')
    utc = dt.astimezone(timezone.utc)
    return int(utc.replace(microsecond=0).timestamp()) * 1000000000 + utc.microsecond * 1000


def excluded_source(source, ranges):
    return any(a <= source < b for a, b in ranges)


def model_identities(bundle):
    return sorted({tuple(m.get(k, '') for k in ('name', 'md5', 'version', 'soc')) for key, m in bundle['models'].items()
                   if key.startswith('ipc:') and m['name'] in MODEL_LABELS})


def group_results(bundles, ranges):
    buckets = defaultdict(list)
    for bundle in bundles:
        sources = [p['capture'] for p in bundle['packets']] + [r['reference_ns'] for r in bundle['rows'] if r['role'] == 'j6' and r['name'].startswith('aos/')]
        for excluded in sorted({excluded_source(s, ranges) for s in sources}):
            key = bundle['vehicle'], tuple(model_identities(bundle)), bundle['contract'], excluded
            buckets[key].append(bundle)
    groups = []
    for (vehicle, identity, contract, excluded), values in sorted(buckets.items(), key=lambda item: (item[0][3], item[0][0], item[0][1])):
        selected = lambda source, flag=excluded: excluded_source(source, ranges) == flag
        modes = choose_modes([s for b in values for s in b['states'] if selected(s['tx_ns'])])
        windows, packets, business, missing = [], {}, {}, {}
        active = {'trajectory': set(), 'all_three': set()}
        for bundle in values:
            w = analyze_window(bundle, modes, selected)
            w['metrics'] = {k: stats([r['total_ns'] for r in rr]) for k, rr in w['totals'].items()}
            states = States(bundle['states'])
            for kind, mode in [('trajectory', 'unoa'), ('all_three', 'lcc')]:
                for r in w['all_totals'][kind]:
                    if selected(r['source_ns']) and states.qualify(r['source_ns'], r['end_ns']) == mode:
                        active[kind].add((tuple(bundle['sessions']['j6']), r['result_key']))
            pp = [p for p in bundle['packets'] if selected(p['capture'])]
            bb = [b for b in bundle['business'] if selected(b['capture'])]
            w['debug'] = audit(pp, bb)
            for capture in w['debug']['missing_debug_internal']:
                missing.setdefault((tuple(bundle['sessions']['ipc']), capture), dict(window=bundle['window'], capture=capture))
            for p in pp:
                key = p['session'], p['capture'], p['frame']
                if key in packets and packets[key]['payload_sha256'] != p['payload_sha256']:
                    raise ValueError('conflicting overlapping debug payload')
                packets[key] = p
            for b in bb:
                business[tuple(bundle['sessions']['j6']), b['capture'], b['tx'], b['seq']] = b
            windows.append(w)
        summary = aggregate(windows)
        debug = audit(list(packets.values()), list(business.values()))
        groups.append(dict(vehicle=vehicle, excluded=excluded, contract=contract, modes=modes,
                           models=[dict(zip(('name', 'md5', 'version', 'soc'), m)) for m in identity],
                           active_counts={k: len(v) for k, v in active.items()}, windows=windows, summary=summary,
                           debug=debug, debug_missing=list(missing.values())))
    return groups


def parser():
    p = argparse.ArgumentParser(description='PE2.0 combined vehicle bag latency/debug report: local bags and/or incident IDs.')
    p.add_argument('inputs', nargs='*', help='local .bag paths or J6M incident IDs; mixed inputs allowed')
    p.add_argument('--input-list', type=Path, help='UTF-8 text file, one bag path or incident ID per line')
    p.add_argument('-o', '--output', type=Path, help='new output directory (default: tool/results/timestamp)')
    p.add_argument('--cache', type=Path, default=ROOT / 'cache', help='tool-owned download cache')
    p.add_argument('--exclude-window', nargs=2, action='append', default=[], metavar=('START', 'END'), help='source-time interval, ISO8601 with timezone; repeatable')
    p.add_argument('--exclude-reason', default='', help='required when excluding windows; excluded data remains diagnostic')
    p.add_argument('--version', action='version', version=__version__)
    return p


def main(argv=None):
    p = parser()
    args = p.parse_args(argv)
    tokens = list(args.inputs)
    if args.input_list:
        try:
            tokens.extend(line.strip() for line in args.input_list.read_text().splitlines() if line.strip() and not line.lstrip().startswith('#'))
        except (OSError, UnicodeError) as exc:
            p.error('cannot read UTF-8 input list: ' + str(exc))
    if not tokens:
        p.error('at least one bag path or incident ID is required')
    try:
        ranges = [(epoch_ns(a), epoch_ns(b)) for a, b in args.exclude_window]
        if any(a >= b for a, b in ranges) or ranges and not args.exclude_reason:
            raise ValueError('valid exclude windows and --exclude-reason are required')
    except ValueError as exc:
        p.error(str(exc))
    output = (args.output or ROOT / 'results' / datetime.now().strftime('%Y%m%d-%H%M%S-%f')).expanduser().resolve()
    if any((output / name).exists() for name in ('manifest.json', 'report.html', 'summary.json', 'verification.json', 'SUMMARY.txt', 'frames.csv', 'evidence')):
        p.error('output contains existing report artifacts; choose a new directory')
    output.mkdir(parents=True, exist_ok=True)
    arena = Arena(args.cache.expanduser().resolve())
    requests, associations, paths, seen_requests = [], [], {}, {}
    manifest = dict(tool_version=__version__, created_at=datetime.now().astimezone().isoformat(), requests=requests,
                    exclusions=[dict(start_ns=a, end_ns=b, reason=args.exclude_reason) for a, b in ranges], associations=associations,
                    implementation=[dict(path=str(f.relative_to(ROOT)), sha256=digest(f)) for pattern in ('pe2_report/*.py', 'vendor/*.py', 'templates/*') for f in sorted(ROOT.glob(pattern)) if f.is_file()])
    save(output / 'manifest.json', manifest)
    for value in tokens:
        item = dict(input=value, status='pending', paths=[])
        requests.append(item)
        try:
            if value in seen_requests:
                item.update(seen_requests[value])
                item['duplicate_request'] = True
            else:
                kind, selected = classify(value)
                if kind == 'local':
                    resolved = [selected]
                else:
                    print('RESOLVE', value, flush=True)
                    resolved, mapped = arena.resolve(selected, supports)
                    associations.extend(mapped)
                item.update(status='resolved', paths=[str(path) for path in resolved])
                for path in resolved:
                    path = Path(path).resolve()
                    paths.setdefault(str(path), path)
                seen_requests[value] = dict(item)
        except Exception as exc:
            item.update(status='failed', error=str(exc) if isinstance(exc, (ValueError, OSError)) else 'input resolution failed: ' + type(exc).__name__)
        manifest['downloads'] = arena.downloads
        save(output / 'manifest.json', manifest)
    bundles, known_hashes, path_status = [], {}, {}
    for number, (name, path) in enumerate(paths.items(), 1):
        try:
            checksum = digest(path)
            if checksum in known_hashes:
                path_status[name] = dict(status='ok', duplicate_of=known_hashes[checksum])
                continue
            print(f'READ {number}/{len(paths)} {path.name}', flush=True)
            bundle = read(path)
            if not bundle['rows']:
                raise ValueError('no supported debug_ext timing records in combined bag')
            bundles.append(bundle)
            known_hashes[checksum] = name
            path_status[name] = dict(status='ok', sha256=checksum)
            save(output / 'evidence' / (bundle['window'] + '.json'), bundle)
        except Exception as exc:
            path_status[name] = dict(status='failed', error=str(exc) if isinstance(exc, (ValueError, OSError)) else 'bag extraction failed: ' + type(exc).__name__)
    for item in requests:
        if item['status'] == 'failed':
            continue
        outcomes = [path_status.get(str(Path(s).resolve()), dict(status='failed', error='not analyzed')) for s in item['paths']]
        item['status'] = 'ok' if outcomes and all(r['status'] == 'ok' for r in outcomes) else 'partial' if any(r['status'] == 'ok' for r in outcomes) else 'failed'
        errors = [r['error'] for r in outcomes if r['status'] == 'failed']
        if errors:
            item['error'] = '; '.join(errors)
    manifest['path_outcomes'] = path_status
    manifest['inputs'] = [{k: b[k] for k in ('window', 'path', 'sha256', 'bytes', 'bag_range', 'vehicle', 'contract', 'paired', 'sessions', 'models', 'metadata', 'selected_counts')} for b in bundles]
    save(output / 'manifest.json', manifest)
    groups = group_results(bundles, ranges)
    data = dict(tool_version=__version__, requests=requests, associations=associations, groups=groups,
                exclusion_reason=args.exclude_reason, inputs=[dict(path=b['path'], coverage=' → '.join(datetime.fromtimestamp(t).astimezone().isoformat(timespec='milliseconds') for t in b['bag_range'])) for b in bundles])
    save(output / 'summary.json', data)
    render(data, output)
    print('VERIFY raw bags, identities, chain boundaries and HTML numbers', flush=True)
    verification = verify(data, bundles, output) if bundles else dict(status='NO_VALID_INPUTS', raw_bags_verified=0, html_numeric_verified=False)
    save(output / 'verification.json', verification)
    fields = ('group', 'vehicle', 'excluded', 'window', 'kind', 'result_key', 'source_ns', 'end_ns', 'total_ns')
    with (output / 'frames.csv').open('w') as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        seen = set()
        for n, group in enumerate(groups, 1):
            for w in group['windows']:
                for kind, rr in w['totals'].items():
                    if kind not in ('trajectory', 'all_three'):
                        continue
                    for row in rr:
                        identity = n, tuple(w['sessions']['ipc']), tuple(w['sessions']['j6']), kind, row['result_key']
                        if identity not in seen:
                            writer.writerow(dict(group=n, vehicle=group['vehicle'], excluded=group['excluded'], window=w['window'], kind=kind, **row))
                            seen.add(identity)
    lines = [f'PE2.0 report v{__version__}; bags={len(bundles)}; requested={len(requests)}', f'Report: {output / "report.html"}']
    for g in groups:
        lines.append(g['vehicle'] + (' [excluded diagnostic]' if g['excluded'] else ' [primary]'))
        for kind in ('trajectory', 'all_three'):
            lines.append(chain_label(kind, g['modes'][kind]) + ': ' + json.dumps(g['summary']['totals'][kind], ensure_ascii=False))
        lines.append('Debug: ' + json.dumps({k: g['debug'][k] for k in ('packets', 'rollback_events', 'collector_loss_sum')}) + '; internal_missing=' + str(len(g['debug_missing'])))
    for r in requests:
        if r['status'] != 'ok':
            lines.append(r['status'] + ': ' + r['input'] + ': ' + r.get('error', ''))
    (output / 'SUMMARY.txt').write_text('\n'.join(lines) + '\n')
    print('\n'.join(lines), flush=True)
    save(output / 'manifest.json', {**manifest, 'verification': verification, 'elapsed_s': time.monotonic() - START})
    return 2 if not bundles else 1 if any(r['status'] != 'ok' for r in requests) else 0


START = time.monotonic()
