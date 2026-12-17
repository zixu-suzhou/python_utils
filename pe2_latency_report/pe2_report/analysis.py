import bisect
from collections import Counter, defaultdict

from .common import MODEL_ORDER, PORTS, VIEWS, close_chain, key_parts, stats


def good(row):
    try:
        return (row['status'] == 0 and row['begin_ns'] > 0 and row['end_ns'] >= row['begin_ns']
                and row['reference_ns'] == key_parts(row['sample_key'])[1] and row['error_ns'] >= 0)
    except (ValueError, KeyError):
        return False


def dedupe(rows, fields):
    result = {}
    for row in rows:
        key = tuple(row[k] for k in fields)
        if key in result and result[key] != row:
            raise ValueError('conflicting duplicate: ' + str(key))
        result[key] = row
    return list(result.values())


class States:
    def __init__(self, rows):
        by_tx = {}
        for row in rows:
            if row['tx_ns'] in by_tx and by_tx[row['tx_ns']] != row:
                raise ValueError('conflicting FCT timestamp')
            by_tx[row['tx_ns']] = row
        self.rows = [by_tx[k] for k in sorted(by_tx)]
        self.times = [r['tx_ns'] for r in self.rows]

    @staticmethod
    def mode(row):
        return 'unoa' if row['noa'] == 4 else 'lcc' if row['lat'] == 3 else 'inactive'

    def qualify(self, start, end):
        a, b = bisect.bisect_right(self.times, start) - 1, bisect.bisect_right(self.times, end) - 1
        if a < 0 or b < 0 or end < start or end > self.times[-1] or start - self.times[a] > 200000000 or end - self.times[b] > 200000000:
            return 'unknown'
        covered = self.rows[a:b + 1]
        if any(y['tx_ns'] - x['tx_ns'] > 200000000 for x, y in zip(covered, covered[1:])):
            return 'unknown'
        modes = {self.mode(r) for r in covered}
        return modes.pop() if len(modes) == 1 else 'transition'


def choose_modes(states):
    noa = any(s['noa'] == 4 for s in states)
    lcc = any(s['noa'] != 4 and s['lat'] == 3 for s in states)
    return dict(trajectory='unoa' if noa else 'lcc' if lcc else 'inactive' if states else 'unqualified',
                all_three='lcc' if lcc else 'unoa' if noa else 'inactive' if states else 'unqualified')


def cross_health(rows):
    index = defaultdict(list)
    for r in rows:
        index[r['role'], r['name'], r['sample_key']].append(r)
    pairs = defaultdict(list)
    for (role, name, key), rr in list(index.items()):
        if not name.endswith('.receive_done'):
            continue
        stem = name[:-13]
        sender = 'j6' if stem == 'image' else 'ipc'
        receiver = 'ipc' if stem == 'image' else 'j6'
        ss = index.get((sender, stem + '.send', key), [])
        if role == receiver and len(rr) == len(ss) == 1 and good(rr[0]) and good(ss[0]):
            pairs[stem].append(rr[0]['end_ns'] - ss[0]['begin_ns'])
    reversals = sum(v < 0 for values in pairs.values() for v in values)
    return dict(coherent=bool(pairs) and reversals == 0, reversals=reversals,
                pairs={k: dict(n=len(v), min_ns=min(v), max_ns=max(v), negative=sum(x < 0 for x in v)) for k, v in pairs.items()})


def join_views(rows, order, timestamps, frame_key):
    if len(order) != len(set(order)) or len(order) != len(timestamps):
        raise ValueError('invalid_view_contract')
    result = []
    for view, capture in zip(order, timestamps):
        rr = [r for r in rows if r['name'] == 'image.receive_done' and r['role'] == 'ipc'
              and key_parts(r['sample_key'])[0:2] == ('image/' + view, capture)]
        if len(rr) != 1 or not good(rr[0]):
            raise ValueError('missing_ambiguous_invalid_view')
        result.append(rr[0])
    if key_parts(result[0]['sample_key'])[1:3] != key_parts(frame_key)[1:3]:
        raise ValueError('reference_view_mismatch')
    return result


def endpoints(rows):
    result = {k: [] for k in PORTS}
    for kind, port in PORTS.items():
        candidates = [r for r in rows if r['role'] == 'j6' and r['name'] == 'aos/' + port + '.publish']
        counts = Counter(key_parts(r['sample_key'])[1:3] for r in candidates)
        for r in candidates:
            stream, capture, frame, finish = key_parts(r['sample_key'])
            if counts[capture, frame] != 1 or not good(r) or stream != 'result/' + kind or r['end_ns'] < capture:
                continue
            if kind == 'trajectory' and (frame or finish):
                continue
            result[kind].append(dict(source_ns=capture, frame=frame, finish=finish, end_ns=r['end_ns'],
                                     total_ns=r['end_ns'] - capture, result_key=r['sample_key']))
    maps = [{(r['source_ns'], r['frame'], r['finish']): r for r in result[k]} for k in ('mot', 'static', 'occ')]
    joint = set.intersection(*(set(m) for m in maps))
    result['all_three'] = [max((m[k] for m in maps), key=lambda r: r['end_ns']) for k in sorted(joint)]
    return result


class FrameIndex:
    def __init__(self, bundle):
        self.bundle = bundle
        self.rows = bundle['rows']
        self.index = defaultdict(list)
        self.receives = defaultdict(list)
        self.used = []
        for r in self.rows:
            if r['name'].startswith('diagnostics.'):
                continue
            key_parts(r['sample_key'])
            self.index[r['role'], r['name'], r['sample_key']].append(r)
            if r['role'] == 'ipc' and r['name'] == 'image.receive_done':
                stream, capture, _, _ = key_parts(r['sample_key'])
                self.receives[stream[6:], capture].append(r)

    def one(self, role, name, key):
        rr = self.index.get((role, name, key), [])
        if len(rr) != 1 or not good(rr[0]):
            raise ValueError('missing_ambiguous_invalid:' + role + ':' + name)
        self.used.append(rr[0])
        return rr[0]

    def complete(self, endpoint, kind):
        self.used = []
        if not self.bundle['paired']:
            raise ValueError('ambiguous_session_pair')
        if self.bundle['contract'] != 'pr57-model-stage-v1':
            raise ValueError('unsupported_writer_contract')
        key, capture = endpoint['result_key'], endpoint['source_ns']
        model = 'e2e_perception_stable' if kind == 'trajectory' else 'e2e_perception_dev'
        rr = [r for r in self.rows if r['role'] == 'ipc' and r['name'] == 'model.' + model + '.run' and r['reference_ns'] == capture]
        if len(rr) != 1:
            raise ValueError('missing_ambiguous_model_source')
        frame_key = rr[0]['sample_key']
        run = self.one('ipc', 'model.' + model + '.run', frame_key)
        if kind != 'trajectory' and key_parts(key)[1:3] != key_parts(frame_key)[1:3]:
            raise ValueError('result_frame_mismatch')
        arrays = self.bundle['inputs'].get(str(capture), [])
        if len(arrays) != 1 or len(arrays[0]) != 8 or arrays[0][0] != capture:
            raise ValueError('missing_ambiguous_input_array')
        group = []
        for view, timestamp in zip(VIEWS, arrays[0]):
            found = self.receives[view, timestamp]
            if len(found) != 1 or not good(found[0]):
                raise ValueError('missing_ambiguous_invalid_view')
            group.append(found[0])
        if key_parts(group[0]['sample_key'])[1:3] != key_parts(frame_key)[1:3]:
            raise ValueError('reference_view_mismatch')
        native = [r for r in self.bundle['mot'] if r['capture'] == capture]
        if native:
            expected = {view: r for view, r in zip(VIEWS, group)}
            ids = [key_parts(expected[v]['sample_key'])[2] for v in MODEL_ORDER]
            stamps = [key_parts(expected[v]['sample_key'])[1] for v in MODEL_ORDER]
            if len(native) != 1 or native[0]['ids'] != ids or native[0]['stamps'] != stamps:
                raise ValueError('native_view_provenance_mismatch')
        last = max(group, key=lambda r: r['end_ns'])
        self.used.extend(group)
        points = [('capture', capture), ('image_receive', last['end_ns']), ('model_begin', run['begin_ns']), ('model_end', run['end_ns'])]
        bound = [*group, run]
        if kind == 'trajectory':
            planner = self.one('ipc', 'model.e2e_ipc_lite.planner.run', frame_key)
            bound.append(planner)
            points += [('planner_begin', planner['begin_ns']), ('planner_end', planner['end_ns'])]
        result_kind = key_parts(key)[0][7:]
        for label, role, name, boundary in [('ready', 'ipc', 'result/' + result_kind + '.ready', 'end_ns'),
                                            ('send', 'ipc', 'result/' + result_kind + '.send', 'begin_ns'),
                                            ('receive', 'j6', 'result/' + result_kind + '.receive_done', 'end_ns'),
                                            ('publish_begin', 'j6', 'aos/' + PORTS[result_kind] + '.publish', 'begin_ns'),
                                            ('publish_end', 'j6', 'aos/' + PORTS[result_kind] + '.publish', 'end_ns')]:
            r = self.one(role, name, key)
            bound.append(r)
            points.append((label, r[boundary]))
        error = sum(max(r['error_ns'] for r in bound if r['role'] == role) for role in ('ipc', 'j6'))
        if error > 500000:
            raise ValueError('declared_clock_error')
        base = close_chain(points, key, frame_key, last['sample_key'], error)
        full = [('capture', capture)]
        try:
            for label, name, boundary in [('view', 'image.view_publish', 'end_ns'), ('pack_begin', 'image.pack', 'begin_ns'),
                                           ('pack_end', 'image.pack', 'end_ns'), ('image_send', 'image.send', 'begin_ns')]:
                full.append((label, self.one('j6', name, last['sample_key'])[boundary]))
            full.append(('image_receive', last['end_ns']))
            owner = 'e2e_ipc_lite' if kind == 'trajectory' else 'e2e_ipc'
            queue = self.one('ipc', owner + '.queue_wait', frame_key)
            pre = self.one('ipc', 'model.' + model + '.pre', frame_key)
            full += [('group', queue['begin_ns']), ('dispatch', queue['end_ns']), ('model_pre_begin', pre['begin_ns']), ('model_pre_end', pre['end_ns'])]
            full.extend((k, v) for k, v in points if k not in ('capture', 'image_receive', 'publish_begin', 'publish_end'))
            qj = self.one('j6', 'result/' + result_kind + '.queue_wait_j6', key)
            decode = self.one('j6', 'result/' + result_kind + '.decode', key)
            full += [('taken', qj['end_ns']), ('decode_begin', decode['begin_ns']), ('decode_end', decode['end_ns']), *points[-2:]]
            full_error = sum(max(r['error_ns'] for r in self.used if r['role'] == role) for role in ('ipc', 'j6'))
            if full_error > 500000:
                raise ValueError('declared_clock_error')
            detailed = close_chain(full, key, frame_key, last['sample_key'], full_error)
            return base, detailed, None
        except ValueError as exc:
            return base, None, str(exc)


def analyze_window(bundle, modes, selected_source):
    states = States(bundle['states'])
    index = FrameIndex(bundle)
    totals = endpoints(bundle['rows'])
    selected = {}
    for kind, values in totals.items():
        mode = modes['trajectory' if kind == 'trajectory' else 'all_three']
        selected[kind] = [r for r in values if selected_source(r['source_ns']) and (mode == 'unqualified' or states.qualify(r['source_ns'], r['end_ns']) == mode)]
    complete, detailed, rejections = defaultdict(list), defaultdict(list), Counter()
    clock = cross_health(bundle['rows']) if bundle['paired'] else dict(coherent=False, reversals=0, pairs={})
    for kind in ('trajectory', 'all_three'):
        for r in selected[kind]:
            try:
                if not clock['coherent']:
                    raise ValueError('cross_clock_unavailable_or_reversed')
                base, full, reason = index.complete(r, kind)
                complete[kind].append(base)
                if full:
                    detailed[kind].append(full)
                else:
                    rejections[kind + ':detail:' + reason] += 1
            except ValueError as exc:
                rejections[kind + ':' + str(exc)] += 1
    sources = {k: {r['source_ns'] for r in selected[k]} for k in ('trajectory', 'all_three')}
    local_scope = {k: 'selected_endpoint_cohort' if totals[k] else 'independent_local_no_j6_endpoint' for k in sources}
    local = []
    for r in bundle['rows']:
        if r['role'] != 'ipc' or not r['name'].startswith('model.') or r['status'] & 127 or r['elapsed_ns'] < 0:
            continue
        kind = 'trajectory' if any(n in r['name'] for n in ('e2e_perception_stable.', 'e2e_ipc_lite.planner.')) else 'all_three'
        fallback = local_scope[kind] == 'independent_local_no_j6_endpoint' and selected_source(r['reference_ns'])
        if (r['reference_ns'] in sources[kind] or fallback) and len(index.index['ipc', r['name'], r['sample_key']]) == 1:
            local.append(r)
    return dict(window=bundle['window'], sessions=bundle['sessions'], totals=selected, all_totals=totals,
                complete=dict(complete), detailed=dict(detailed), local_rows=local, local_scope=local_scope, rejected=dict(rejections), clock=clock)


def aggregate(windows):
    totals, complete, detailed, local = defaultdict(dict), defaultdict(dict), defaultdict(dict), defaultdict(dict)
    for w in windows:
        sessions = tuple((role, tuple(values)) for role, values in sorted(w['sessions'].items()))
        for category, target in [('totals', totals), ('complete', complete), ('detailed', detailed)]:
            for kind, values in w[category].items():
                for r in values:
                    key = sessions, r['result_key']
                    if key in target[kind] and target[kind][key] != r:
                        raise ValueError('conflicting overlapping ' + category + ' identity')
                    target[kind][key] = r
        for r in w['local_rows']:
            kind = 'trajectory' if any(n in r['name'] for n in ('e2e_perception_stable.', 'e2e_ipc_lite.planner.')) else 'all_three'
            name = ('unqualified:' if w['local_scope'][kind] == 'independent_local_no_j6_endpoint' else '') + r['name']
            key = r['session'], r['name'], r['sample_key']
            if key in local[name] and local[name][key]['elapsed_ns'] != r['elapsed_ns']:
                raise ValueError('conflicting overlapping local elapsed')
            local[name][key] = r
    summary = dict(totals={k: stats([r['total_ns'] for r in v.values()]) for k, v in totals.items()},
                   local={k: stats([r['elapsed_ns'] for r in v.values()]) for k, v in local.items()},
                   complete_counts={k: len(complete[k]) for k in ('trajectory', 'all_three')},
                   detailed_counts={k: len(detailed[k]) for k in ('trajectory', 'all_three')}, stages={}, complete_totals={}, ipc_arrival={})
    for k in ('trajectory', 'all_three'):
        rr = list(detailed[k].values())
        summary['totals'].setdefault(k, stats([]))
        summary['complete_totals'][k] = stats([r['total_ns'] for r in rr])
        summary['ipc_arrival'][k] = stats([r['points_ns']['image_receive'] - r['points_ns']['capture'] for r in rr])
        summary['stages'][k] = {stage: stats([r['durations_ns'][stage] for r in rr]) for stage in rr[0]['durations_ns']} if rr else {}
    return summary
