import hashlib
import json
import math
import re
import statistics
from pathlib import Path

PORTS = {'trajectory': 'pc_deployment__ai_planning_set', 'mot': 'perception_engine__viper_bev_mot_senderport',
         'static': 'perception_engine__drv_static_road_structure_decoder_senderport', 'occ': 'perception_engine__occ_points_senderport'}
MODEL_ORDER = ['front_wide_reset_optical_h110', 'front_wide_reset_optical_h60', 'front_tele_reset_optical_h30',
               'front_left_reset_optical_h99', 'front_right_reset_optical_h99', 'rear_left_reset_optical_h99',
               'rear_right_reset_optical_h99', 'rear_reset_optical_h50']
VIEWS = [MODEL_ORDER[i] for i in (0, 1, 2, 3, 4, 7, 5, 6)]
DEBUG_TOPICS = {'/A/e2e/infer_debug': 'ipc', '/A/perception_engine/e2e_debug_infer_senderport': 'j6'}
FCT = '/A/fct/fct_overall_state_senderport'
MOT = '/A/perception_engine/viper_bev_mot_senderport'
AI = '/A/pc_deployment/ai_planning_set'
TIMING_FIELDS = ('name', 'sample_key', 'model_id', 'reference_ns', 'begin_ns', 'end_ns', 'elapsed_ns', 'status')
MODEL_LABELS = {'e2e_perception_stable': 'Stable OneModel', 'e2e_perception_dev': 'Full-head OneModel',
                'e2e_ipc_lite.planner': 'AI Planner', 'e2e_ipc.prediction': 'AI Prediction'}


def digest(path):
    value = hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def save(path, data):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n')


def stats(values):
    values = sorted(values)
    if not values:
        return dict(n=0, mean_ms=None, max_ms=None, p95_ms=None, p99_ms=None)
    if values[0] < 0:
        raise ValueError('negative latency')
    return dict(n=len(values), mean_ms=statistics.mean(values) / 1e6, max_ms=values[-1] / 1e6,
                p95_ms=values[math.ceil(.95 * len(values)) - 1] / 1e6, p99_ms=values[math.ceil(.99 * len(values)) - 1] / 1e6)


def key_parts(key):
    match = re.fullmatch(r'((?:image/[^:]+)|frame|(?:result/[^:]+)):(\d+):(\d+):(\d+)', key)
    if not match or int(match[2]) == 0:
        raise ValueError('malformed sample key: ' + key)
    return match[1], int(match[2]), int(match[3]), int(match[4])


def field(obj, name, default=None):
    slots = [s for s in obj.__slots__ if s == name or s.endswith('_' + name)]
    if len(slots) != 1:
        if default is not None:
            return default
        raise ValueError('unresolved field: ' + name)
    return getattr(obj, slots[0])


def text(value):
    return value if isinstance(value, str) else bytes(value).split(b'\0', 1)[0].decode()


def close_chain(points, result_key, frame_key, critical, error):
    durations = {a[0] + '|' + b[0]: b[1] - a[1] for a, b in zip(points, points[1:])}
    if any(v < 0 for v in durations.values()):
        raise ValueError('negative_segment')
    total = points[-1][1] - points[0][1]
    if sum(durations.values()) != total:
        raise ValueError('chain_not_closed')
    return dict(result_key=result_key, frame_key=frame_key, critical_view_key=critical, error_ns=error,
                points_ns=dict(points), durations_ns=durations, total_ns=total)
