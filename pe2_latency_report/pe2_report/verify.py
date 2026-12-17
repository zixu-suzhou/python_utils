import hashlib
import math
import statistics
from collections import Counter, defaultdict
from html.parser import HTMLParser
from pathlib import Path

from vendor.bag_reader import open_bag
from .common import AI, DEBUG_TOPICS, FCT, MODEL_LABELS, MOT, PORTS, TIMING_FIELDS, digest, field, key_parts, text
from .render import LABELS, chain_label


def metric(values):
    vv = sorted(values)
    return dict(n=len(vv), mean_ms=statistics.mean(vv) / 1e6 if vv else None, max_ms=vv[-1] / 1e6 if vv else None,
                p95_ms=vv[math.ceil(.95 * len(vv)) - 1] / 1e6 if vv else None,
                p99_ms=vv[math.ceil(.99 * len(vv)) - 1] / 1e6 if vv else None)


def equal(a, b):
    assert a.keys() == b.keys()
    for key in a:
        assert a[key] == b[key] or isinstance(a[key], float) and math.isclose(a[key], b[key], abs_tol=1e-9), (a, b)


def verify_raw(bundle):
    fields = ('role', 'session', 'bag_ns', 'error_ns', *TIMING_FIELDS)
    expected = Counter(tuple(r[k] for k in fields) for r in bundle['rows'])
    observed, payloads = Counter(), Counter()
    native, states, business = [], [], []
    with open_bag(bundle['path']) as bag:
        for topic, msg, stamp in bag.read_messages(topics=[*DEBUG_TOPICS, FCT, MOT, AI]):
            if topic in DEBUG_TOPICS:
                try:
                    ext = field(msg, 'debug_ext')
                except ValueError:
                    continue
                pre = DEBUG_TOPICS[topic], int(field(ext, 'session_id')), stamp.to_nsec(), int(field(ext, 'clock_error_ns'))
                for row in field(ext, 'timings'):
                    values = tuple(text(field(row, k)) if k in ('name', 'sample_key') else int(field(row, k)) for k in TIMING_FIELDS)
                    observed[pre + values] += 1
                if DEBUG_TOPICS[topic] == 'ipc':
                    import io
                    buffer = io.BytesIO()
                    msg.serialize(buffer)
                    payloads[stamp.to_nsec(), hashlib.sha256(buffer.getvalue()).hexdigest()] += 1
            elif topic == FCT:
                f = field(msg, 'm_functionStates')
                states.append((int(field(msg.middleware_header, 'time_tx_ns')), int(field(f, 'm_noaStates')), int(field(f, 'm_latStates')), int(field(f, 'm_longStates'))))
            elif topic == MOT:
                f = field(msg, 'm_frame_info')
                native.append(dict(capture=int(field(f, 'm_hw_sensor_ts')), frame=int(field(f, 'm_frame_number')),
                                   ids=list(field(msg, 'm_viper_input_frames')), stamps=list(field(msg, 'm_viper_input_ts'))))
            else:
                business.append((int(field(msg, 'm_timestamp')), int(field(msg.middleware_header, 'time_tx_ns')), int(field(msg.middleware_header, 'sequence_number'))))
    assert expected == observed, 'raw timing multiset differs'
    assert payloads == Counter((p['bag_ns'], p['payload_sha256']) for p in bundle['packets'])
    assert native == bundle['mot']
    assert states == [(s['tx_ns'], s['noa'], s['lat'], s['long']) for s in bundle['states']]
    assert business == [(b['capture'], b['tx'], b['seq']) for b in bundle['business']]
    assert digest(bundle['path']) == bundle['sha256']
    return sum(observed.values()), sum(payloads.values())


def verify_chain(chain, index):
    points = chain['points_ns']
    key, frame, image = chain['result_key'], chain['frame_key'], chain['critical_view_key']
    kind = key_parts(key)[0][7:]
    unoa = kind == 'trajectory'
    model = 'e2e_perception_stable' if unoa else 'e2e_perception_dev'
    owner = 'e2e_ipc_lite' if unoa else 'e2e_ipc'
    mapping = {'view': ('j6', 'image.view_publish', image, 'end_ns'), 'pack_begin': ('j6', 'image.pack', image, 'begin_ns'),
               'pack_end': ('j6', 'image.pack', image, 'end_ns'), 'image_send': ('j6', 'image.send', image, 'begin_ns'),
               'image_receive': ('ipc', 'image.receive_done', image, 'end_ns'),
               'group': ('ipc', owner + '.queue_wait', frame, 'begin_ns'), 'dispatch': ('ipc', owner + '.queue_wait', frame, 'end_ns'),
               'model_pre_begin': ('ipc', 'model.' + model + '.pre', frame, 'begin_ns'), 'model_pre_end': ('ipc', 'model.' + model + '.pre', frame, 'end_ns'),
               'model_begin': ('ipc', 'model.' + model + '.run', frame, 'begin_ns'), 'model_end': ('ipc', 'model.' + model + '.run', frame, 'end_ns'),
               'planner_begin': ('ipc', 'model.e2e_ipc_lite.planner.run', frame, 'begin_ns'), 'planner_end': ('ipc', 'model.e2e_ipc_lite.planner.run', frame, 'end_ns'),
               'ready': ('ipc', 'result/' + kind + '.ready', key, 'end_ns'), 'send': ('ipc', 'result/' + kind + '.send', key, 'begin_ns'),
               'receive': ('j6', 'result/' + kind + '.receive_done', key, 'end_ns'), 'taken': ('j6', 'result/' + kind + '.queue_wait_j6', key, 'end_ns'),
               'decode_begin': ('j6', 'result/' + kind + '.decode', key, 'begin_ns'), 'decode_end': ('j6', 'result/' + kind + '.decode', key, 'end_ns'),
               'publish_begin': ('j6', 'aos/' + PORTS[kind] + '.publish', key, 'begin_ns'), 'publish_end': ('j6', 'aos/' + PORTS[kind] + '.publish', key, 'end_ns')}
    assert points['capture'] == key_parts(key)[1] == key_parts(frame)[1]
    checks = 0
    for label, value in points.items():
        if label == 'capture':
            continue
        role, name, sample, boundary = mapping[label]
        rows = index[role, name, sample]
        assert len(rows) == 1 and rows[0]['status'] == 0 and rows[0][boundary] == value
        checks += 1
    pp = list(points.items())
    dd = {a[0] + '|' + b[0]: b[1] - a[1] for a, b in zip(pp, pp[1:])}
    assert dd == chain['durations_ns'] and min(dd.values()) >= 0 and sum(dd.values()) == chain['total_ns'] == points['publish_end'] - points['capture']
    return checks


class Tables(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows, self.row, self.cell = [], None, None

    def handle_starttag(self, tag, attrs):
        if tag == 'tr':
            self.row = [] if dict(attrs).get('data-metric') == '1' else None
        if tag == 'td' and self.row is not None:
            self.cell = []

    def handle_data(self, value):
        if self.cell is not None:
            self.cell.append(value)

    def handle_endtag(self, tag):
        if tag == 'td' and self.cell is not None:
            self.row.append(''.join(self.cell))
            self.cell = None
        if tag == 'tr' and self.row is not None:
            self.rows.append(tuple(self.row))
            self.row = None


def verify(data, bundles, output):
    raw_rows, raw_packets, boundary_checks = 0, 0, 0
    indexes = {}
    for b in bundles:
        rr, pp = verify_raw(b)
        raw_rows += rr
        raw_packets += pp
        index = defaultdict(list)
        for r in b['rows']:
            index[r['role'], r['name'], r['sample_key']].append(r)
        indexes[b['window']] = index
    expected_html = []

    def expected(label, m):
        expected_html.append((label, str(m['n']), *('—' if m[k] is None else f'{m[k]:.3f}' for k in ('mean_ms', 'max_ms', 'p95_ms', 'p99_ms'))))

    for group in data['groups']:
        s, modes = group['summary'], group['modes']
        totals, details, local = defaultdict(dict), defaultdict(dict), defaultdict(dict)
        for w in group['windows']:
            sessions = tuple((k, tuple(v)) for k, v in sorted(w['sessions'].items()))
            index = indexes[w['window']]
            for kind, values in w['totals'].items():
                equal(metric([r['total_ns'] for r in values]), w['metrics'].get(kind, metric([])))
                for r in values:
                    capture = r['source_ns']
                    if kind == 'all_three':
                        ident = key_parts(r['result_key'])[1:]
                        rows = [index['j6', 'aos/' + PORTS[k] + '.publish', 'result/' + k + ':' + ':'.join(map(str, ident))] for k in ('mot', 'static', 'occ')]
                        assert all(len(v) == 1 and v[0]['status'] == 0 for v in rows)
                        end = max(v[0]['end_ns'] for v in rows)
                    else:
                        rows = index['j6', 'aos/' + PORTS[kind] + '.publish', r['result_key']]
                        assert len(rows) == 1 and rows[0]['status'] == 0
                        end = rows[0]['end_ns']
                    assert r['end_ns'] == end and r['total_ns'] == end - capture
                    totals[kind][sessions, r['result_key']] = r
            for kind, values in w['detailed'].items():
                for r in values:
                    boundary_checks += verify_chain(r, index)
                    details[kind][sessions, r['result_key']] = r
            for values in w['complete'].values():
                for r in values:
                    boundary_checks += verify_chain(r, index)
            for r in w['local_rows']:
                kind = 'trajectory' if any(n in r['name'] for n in ('e2e_perception_stable.', 'e2e_ipc_lite.planner.')) else 'all_three'
                name = ('unqualified:' if w['local_scope'][kind] == 'independent_local_no_j6_endpoint' else '') + r['name']
                local[name][r['session'], r['sample_key']] = r['elapsed_ns']
        for kind in ('trajectory', 'all_three'):
            m = metric([r['total_ns'] for r in totals[kind].values()])
            equal(m, s['totals'][kind])
            expected(chain_label(kind, modes[kind]) + ' · 曝光 → J6 ' + ('轨迹port返回' if kind == 'trajectory' else '三路全部返回'), m)
        for name, label in MODEL_LABELS.items():
            for phase, phase_label in [('pre', '前处理'), ('run', '推理'), ('post', '后处理')]:
                for prefix, prefix_label in [('', ''), ('unqualified:', '独立本机耗时（缺J6终点） · ')]:
                    key = prefix + 'model.' + name + '.' + phase
                    if key in local:
                        m = metric(list(local[key].values()))
                        equal(m, s['local'][key])
                        expected(prefix_label + label + ' · ' + phase_label, m)
        for kind in ('trajectory', 'all_three'):
            rr = list(details[kind].values())
            m = metric([r['total_ns'] for r in rr])
            equal(m, s['complete_totals'][kind])
            expected('完整分段样本 · 总耗时', m)
            m = metric([r['points_ns']['image_receive'] - r['points_ns']['capture'] for r in rr])
            equal(m, s['ipc_arrival'][kind])
            expected('曝光（h110源戳） → IPC最后视图收齐', m)
            for stage in rr[0]['durations_ns'] if rr else []:
                m = metric([r['durations_ns'][stage] for r in rr])
                equal(m, s['stages'][kind][stage])
                expected(' → '.join(LABELS.get(p, p) for p in stage.split('|')), m)
        expected('trajectory.ready → debug header TX', group['debug']['trajectory_ready_to_debug_tx'])
        for kind in ('trajectory', 'all_three'):
            for w in group['windows']:
                expected(w['window'] + ' · ' + chain_label(kind, modes[kind]), w['metrics'][kind])
    parser = Tables()
    parser.feed((Path(output) / 'report.html').read_text())
    assert Counter(parser.rows) == Counter(expected_html), 'rendered metric rows differ'
    return dict(status='PASS_SUPPORTED_SCOPE', raw_bags_verified=len(bundles), raw_timing_rows=raw_rows, raw_debug_packets=raw_packets,
                boundary_checks=boundary_checks, html_numeric_rows=len(expected_html), html_numeric_verified=True,
                report_sha256=digest(Path(output) / 'report.html'))
