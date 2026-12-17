from collections import Counter, defaultdict

from .common import key_parts, stats


def audit(packets, business):
    packets = sorted(packets, key=lambda p: (p['session'], p['tx']))
    regressions = []
    sessions = defaultdict(list)
    for p in packets:
        sessions[p['session']].append(p)
    for session, values in sessions.items():
        for a, b in zip(values, values[1:]):
            if any(y < x for x, y in zip(a['images'], b['images'])):
                regressions.append(dict(session=session, previous=a['capture'], next=b['capture']))
    captures = {p['capture'] for p in packets}
    bcaps = {b['capture'] for b in business}
    internal = sorted(c for c in bcaps - captures if captures and min(captures) < c < max(captures))
    boundary = sorted((bcaps - captures) - set(internal))
    loss, delays, stage_keys, stage_status = [], [], defaultdict(set), defaultdict(Counter)
    terminals = Counter()
    execution = defaultdict(list)
    for p in packets:
        ready = []
        for r in p['timings']:
            name = r['name']
            if name == 'diagnostics.collector_loss':
                loss.append(int(r['sample_key']))
                continue
            if name.endswith('.terminal'):
                terminals[name] += 1
            if name.startswith('model.'):
                stage_keys[name].add((p['session'], *key_parts(r['sample_key'])[1:3]))
                stage_status[name][str(r['status'])] += 1
                if name.endswith('.run') and r['status'] == 0 and r['begin_ns'] > 0:
                    execution[name].append((p['session'], r['begin_ns'], r['reference_ns']))
            if name == 'result/trajectory.ready' and r['reference_ns'] == p['capture'] and r['status'] == 0 and r['end_ns'] > 0:
                ready.append(r['end_ns'])
        if len(ready) == 1 and p['tx'] >= ready[0]:
            delays.append(p['tx'] - ready[0])
    primary = {(p['session'], p['capture'], p['frame']) for p in packets}
    exec_reversals = {}
    for name, values in execution.items():
        vv = sorted(values)
        exec_reversals[name] = sum(b[2] < a[2] for a, b in zip(vv, vv[1:]) if a[0] == b[0])
    successful = {p['capture'] for p in packets if p['status'] == 0 and p['skip'] == 0}
    return dict(packets=len(packets), unique_source_keys=len(primary), duplicate_keys=len(packets) - len(primary),
                rollback_events=len(regressions), rollback_evidence=regressions, summary=dict(Counter(p['summary'] for p in packets)),
                infer_status=dict(Counter(str(p['status']) for p in packets)), skip_reason=dict(Counter(str(p['skip']) for p in packets)),
                failure_masks=dict(Counter(str((p.get('per_fail', 0), p.get('diff_fail', 0))) for p in packets)),
                collector_loss_markers=len(loss), collector_loss_sum=sum(loss), terminals=dict(terminals),
                missing_debug_internal=internal, missing_debug_boundary=boundary,
                debug_success_without_trajectory_internal=sorted(c for c in successful - bcaps if bcaps and min(bcaps) < c < max(bcaps)),
                model_stage_coverage={name: dict(distinct_sources=len(keys), missing_debug_keys=len(primary - keys), status=dict(stage_status[name])) for name, keys in stage_keys.items()},
                execution_source_reversals=exec_reversals, trajectory_ready_to_debug_tx=stats(delays))
