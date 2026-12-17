import hashlib
import io
import json
import math
import re
from collections import Counter, defaultdict
from pathlib import Path

from vendor.bag_reader import open_bag
from .common import AI, DEBUG_TOPICS, FCT, MOT, TIMING_FIELDS, digest, field, key_parts, text


def supports(path):
    with open_bag(str(path)) as bag:
        return set(DEBUG_TOPICS) | {FCT, MOT, AI} <= set(bag.get_type_and_topic_info().topics)


def consistent_models(models):
    variants = defaultdict(set)
    for key, model in models.items():
        if key.startswith('ipc:'):
            variants[model['name']].add(tuple(model.get(k, '') for k in ('md5', 'version', 'soc')))
    if any(len(values) > 1 for values in variants.values()):
        raise ValueError('multiple runtime model variants within one bag; per-frame attribution is unavailable')


def packet(message, stamp, rows):
    ext = field(message, 'debug_ext')
    header = message.middleware_header
    images = [int(t) for t in message.imageHwTimestamp]
    buf = io.BytesIO()
    message.serialize(buf)
    noise = message.initNoiseTraj
    return dict(session=int(field(ext, 'session_id')), frame=int(field(header, 'sequence_number')), capture=images[0] if images else 0,
                images=images, tx=int(field(header, 'time_tx_ns')), bag_ns=stamp, status=int(message.inferStatus), skip=int(message.skipReason),
                summary=text(message.summary), per_fail=int(message.perFailStageMask), diff_fail=int(message.diffFailStageMask),
                noise_count=len(noise.data), noise_shape=list(noise.shape), noise_timestamp=int(noise.timestamp),
                trajectory_count=len(message.trajs), payload_finite=all(math.isfinite(v) for v in noise.data),
                payload_sha256=hashlib.sha256(buf.getvalue()).hexdigest(), timings=rows)


def read(path):
    path = Path(path).resolve()
    before = path.stat()
    checksum = digest(path)
    window = path.stem + '-' + checksum[:8]
    rows, envelopes, states, packets, business, mot = [], [], [], [], [], []
    inputs, models, schemas, counts = defaultdict(set), {}, {}, Counter()
    with open_bag(str(path)) as bag:
        inventory = {t: dict(type=v.msg_type, count=v.message_count) for t, v in bag.get_type_and_topic_info().topics.items()}
        covered = [bag.get_start_time(), bag.get_end_time()]
        chosen = [t for t in inventory if t in DEBUG_TOPICS or t in (FCT, MOT, AI)]
        for topic, message, stamp in bag.read_messages(topics=chosen):
            counts[topic] += 1
            schemas.setdefault(topic, dict(md5=message._md5sum, definition=message._full_text))
            if topic == FCT:
                for name, value in [('Fct_NOA_States_NOA_ActiveControl', 4), ('Fct_LatS_States_LatS_ActiveControl', 3)]:
                    if not re.search(r'\b' + name + r'\s*=\s*' + str(value) + r'\b', message._full_text):
                        raise ValueError('unsupported FCT activation enum')
                header, functions = field(message, 'middleware_header'), field(message, 'm_functionStates')
                tx = int(field(header, 'time_tx_ns'))
                if abs(tx - stamp.to_nsec()) > 1000000000:
                    raise ValueError('FCT TX and recording clocks disagree')
                states.append(dict(tx_ns=tx, seq=int(field(header, 'sequence_number')), bag_ns=stamp.to_nsec(),
                                   noa=int(field(functions, 'm_noaStates')), lat=int(field(functions, 'm_latStates')),
                                   long=int(field(functions, 'm_longStates'))))
                continue
            if topic == AI:
                business.append(dict(capture=int(field(message, 'm_timestamp')), tx=int(field(message.middleware_header, 'time_tx_ns')),
                                     seq=int(field(message.middleware_header, 'sequence_number')), bag_ns=stamp.to_nsec()))
                continue
            if topic == MOT:
                f = field(message, 'm_frame_info')
                mot.append(dict(capture=int(field(f, 'm_hw_sensor_ts')), frame=int(field(f, 'm_frame_number')),
                                ids=[int(v) for v in field(message, 'm_viper_input_frames')], stamps=[int(v) for v in field(message, 'm_viper_input_ts')]))
                continue
            role = DEBUG_TOPICS[topic]
            try:
                ext = field(message, 'debug_ext')
            except ValueError:
                envelopes.append(dict(role=role, session=None, bag_ns=stamp.to_nsec(), unsupported_schema=True))
                continue
            session = int(field(ext, 'session_id'))
            envelope = dict(role=role, session=session, bag_ns=stamp.to_nsec(), error_ns=int(field(ext, 'clock_error_ns')),
                            message_clock_valid=bool(field(ext, 'clock_valid')))
            envelopes.append(envelope)
            current = []
            for t in field(ext, 'timings'):
                r = {name: text(field(t, name)) if name in ('name', 'sample_key') else int(field(t, name)) for name in TIMING_FIELDS}
                if not r['name'].startswith('diagnostics.'):
                    key_parts(r['sample_key'])
                r.update(envelope, window=window)
                rows.append(r)
                current.append(r)
            for m in field(ext, 'models'):
                identity = {name: text(field(m, name)) for name in ('name', 'md5', 'version', 'soc')}
                key = role + ':' + str(session) + ':' + str(field(m, 'id'))
                if key in models and models[key] != identity:
                    raise ValueError('model identity changed within session and model ID')
                models[key] = identity
            if role == 'ipc':
                p = packet(message, stamp.to_nsec(), current)
                packets.append(p)
                if p['images']:
                    inputs[str(p['capture'])].add(tuple(p['images']))
        assert all(counts[t] == inventory[t]['count'] for t in chosen)
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ValueError('input bag changed while reading')
    sessions = {role: sorted({e['session'] for e in envelopes if e['role'] == role and e['session'] is not None}) for role in ('ipc', 'j6')}
    paired = all(len(v) == 1 for v in sessions.values())
    consistent_models(models)
    names = {r['name'] for r in rows if r['role'] == 'ipc'}
    contract = 'pr57-model-stage-v1' if 'model.e2e_perception_stable.run' in names and 'model.e2e_perception_dev.run' in names else 'unsupported'
    vehicle_match = re.match(r'(\d{5}C)_', path.name)
    metadata_path = path.with_name(re.sub(r'_(?:mini|mt)\.bag$', '_asw_version_info.json', path.name))
    metadata = json.loads(metadata_path.read_text()) if metadata_path != path and metadata_path.is_file() else {}
    return dict(window=window, path=str(path), sha256=checksum, bytes=before.st_size, bag_range=covered,
                vehicle=vehicle_match[1] if vehicle_match else 'unknown-' + checksum[:8], contract=contract, paired=paired, sessions=sessions,
                models=models, inputs={k: [list(v) for v in sorted(values)] for k, values in inputs.items()},
                rows=rows, packets=packets, envelopes=envelopes, states=states, business=business, mot=mot,
                topics=inventory, selected_counts=dict(counts), schemas=schemas, metadata=metadata)
