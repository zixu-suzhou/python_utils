import importlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def module(name):
    try:
        return importlib.import_module('pe2_report.' + name)
    except ModuleNotFoundError:
        return None


def row(name='model.e2e_perception_stable.run', key='frame:1000:7:0', role='ipc', begin=1100, end=1200, status=0):
    return dict(name=name, sample_key=key, role=role, session=1, model_id=1, reference_ns=int(key.split(':')[1]),
                begin_ns=begin, end_ns=end, elapsed_ns=end - begin, status=status, error_ns=100, bag_ns=1300)


class Contracts(unittest.TestCase):
    def api(self, name):
        result = module(name)
        self.assertIsNotNone(result, name + ' implementation is missing')
        return result

    def test_nearest_rank_and_empty(self):
        m = self.api('common')
        self.assertEqual(m.stats([])['n'], 0)
        v = m.stats([i * 1000000 for i in range(1, 101)])
        self.assertEqual((v['n'], v['mean_ms'], v['max_ms'], v['p95_ms'], v['p99_ms']), (100, 50.5, 100, 95, 99))
        with self.assertRaises(ValueError):
            m.stats([-1])

    def test_key_grammar_is_strict(self):
        m = self.api('common')
        self.assertEqual(m.key_parts('result/trajectory:1000:0:0'), ('result/trajectory', 1000, 0, 0))
        for key in ('17', 'frame:0:1:0', ' frame:1000:1:0', 'frame:1000:1:0x'):
            with self.subTest(key=key), self.assertRaises(ValueError):
                m.key_parts(key)

    def test_missing_path_is_not_incident(self):
        m = self.api('inputs')
        with self.assertRaises(ValueError):
            m.classify('/missing/19120C_20261117203239536000.bag')
        with self.assertRaises(ValueError):
            m.classify('19120C_20261317203239536000')
        with self.assertRaises(ValueError):
            m.classify('x19120C_20261117203239536000')
        self.assertEqual(m.classify('19120C_20261117203239536000')[0], 'incident')

    def test_local_bag_header(self):
        m = self.api('inputs')
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / 'a.bag'
            p.write_bytes(b'#ROSBAG V2.0\n')
            self.assertEqual(m.classify(str(p))[0], 'local')
            p.write_bytes(b'not a bag')
            with self.assertRaises(ValueError):
                m.classify(str(p))

    def test_incident_exact_decimal_tag(self):
        m = self.api('inputs')
        name = '19120C_20261117203239536000'
        epoch = m.incident_time(name)
        candidates = [dict(folder='a', metadata={'packageId': 'p', 'tags': [{'measurement': str(epoch)}], 'startTime': str(epoch - 10), 'endTime': str(epoch + 10)})]
        matched, mode = m.associate(name, candidates)
        self.assertEqual((len(matched), mode), (1, 'exact_tag'))
        candidates[0]['metadata']['tags'][0]['measurement'] = str(epoch + m.Decimal('.001'))
        with self.assertRaises(ValueError):
            m.associate(name, candidates)

    def test_empty_tags_keep_all_covering_windows(self):
        m = self.api('inputs')
        name = '19120C_20261117203239536000'
        t = m.incident_time(name)
        values = [dict(folder=n, metadata={'packageId': n, 'tags': [], 'startTime': str(t - 10), 'endTime': str(t + 10)}) for n in ('a', 'b')]
        matched, mode = m.associate(name, values)
        self.assertEqual(([r['folder'] for r in matched], mode), (['a', 'b'], 'window_coverage_only'))

    def test_cached_file_requires_hash_receipt(self):
        m = self.api('inputs')
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / 'a.bag'
            p.write_bytes(b'#ROSBAG V2.0\n')
            receipt = {'key': 'k', 'bytes': p.stat().st_size, 'sha256': m.digest(p)}
            self.assertTrue(m.valid_cache(p, receipt, 'k', p.stat().st_size))
            p.write_bytes(b'#ROSBAG V2.0\nx')
            self.assertFalse(m.valid_cache(p, receipt, 'k', p.stat().st_size))
            self.assertFalse(m.valid_cache(p, receipt, 'other', p.stat().st_size))

    def test_clock_status_and_reference(self):
        m = self.api('analysis')
        self.assertTrue(m.good(row()))
        for change in ({'status': 128}, {'status': 1}, {'reference_ns': 1001}, {'begin_ns': 0}, {'error_ns': -1}, {'end_ns': 1099}):
            r = row()
            r.update(change)
            self.assertFalse(m.good(r))

    def test_cross_clock_reversal_rejects_only_cross_scope(self):
        m = self.api('analysis')
        s = row('image.send', 'image/front:1000:1:0', 'j6', 1200, 1300)
        r = row('image.receive_done', 'image/front:1000:1:0', 'ipc', 1100, 1100)
        result = m.cross_health([s, r])
        self.assertFalse(result['coherent'])
        self.assertEqual(result['reversals'], 1)
        self.assertTrue(m.good(row('aos/port.publish', 'result/trajectory:1000:0:0', 'j6')))

    def test_activation_is_past_only_and_excludes_transitions(self):
        m = self.api('analysis')
        states = [dict(tx_ns=1000000000, noa=4, lat=3), dict(tx_ns=1100000000, noa=4, lat=3), dict(tx_ns=1200000000, noa=2, lat=3)]
        st = m.States(states)
        self.assertEqual(st.qualify(1000000001, 1150000000), 'unoa')
        self.assertEqual(st.qualify(1000000001, 1200000000), 'transition')
        self.assertEqual(st.qualify(999999999, 1100000000), 'unknown')
        self.assertEqual(st.qualify(1200000000, 1200000000), 'lcc')
        self.assertEqual(st.qualify(1200000000, 1500000000), 'unknown')

    def test_reference_fallback_is_per_group(self):
        m = self.api('analysis')
        normal = [{'noa': 4, 'lat': 3}]
        thermal = [{'noa': 2, 'lat': 3}]
        self.assertEqual(m.choose_modes(normal), {'trajectory': 'unoa', 'all_three': 'unoa'})
        self.assertEqual(m.choose_modes(thermal), {'trajectory': 'lcc', 'all_three': 'lcc'})
        self.assertEqual(m.choose_modes([]), {'trajectory': 'unqualified', 'all_three': 'unqualified'})

    def test_view_ids_are_not_normalized(self):
        m = self.api('analysis')
        names = ['front', 'rear']
        rr = [row('image.receive_done', 'image/front:1000:7:0'), row('image.receive_done', 'image/rear:1001:8:0')]
        group = m.join_views(rr, names, [1000, 1001], 'frame:1000:7:0')
        self.assertEqual([r['sample_key'] for r in group], ['image/front:1000:7:0', 'image/rear:1001:8:0'])
        for bad in (rr[:1], rr + rr[:1]):
            with self.assertRaises(ValueError):
                m.join_views(bad, names, [1000, 1001], 'frame:1000:7:0')
        with self.assertRaises(ValueError):
            m.join_views(rr, names, [1001, 1000], 'frame:1000:7:0')

    def test_lcc_requires_exact_finish_identity(self):
        m = self.api('analysis')
        ports = m.PORTS
        rr = [row('aos/' + ports[k] + '.publish', 'result/' + k + ':1000:7:' + str(1 if k != 'occ' else 2), 'j6') for k in ('mot', 'static', 'occ')]
        self.assertEqual(m.endpoints(rr)['all_three'], [])
        rr[-1]['sample_key'] = 'result/occ:1000:7:1'
        self.assertEqual(len(m.endpoints(rr)['all_three']), 1)

    def test_conflicting_duplicate_is_rejected(self):
        m = self.api('analysis')
        a = {'source_ns': 1000, 'result_key': 'result/trajectory:1000:0:0', 'total_ns': 100}
        self.assertEqual(len(m.dedupe([a, a], ('source_ns', 'result_key'))), 1)
        with self.assertRaises(ValueError):
            m.dedupe([a, {**a, 'total_ns': 101}], ('source_ns', 'result_key'))

    def test_negative_chain_is_rejected(self):
        m = self.api('common')
        with self.assertRaises(ValueError):
            m.close_chain([('capture', 1000), ('receive', 999)], 'k', 'f', 'v', 0)

    def test_source_order_and_loss_are_packet_scoped(self):
        m = self.api('debug')
        packets = [dict(session=1, capture=1000 + i, frame=i, images=[1000 + i] * 8, tx=2000 + i,
                        status=0, skip=0, summary='ok', timings=[dict(name='diagnostics.collector_loss', sample_key='2')]) for i in range(2)]
        result = m.audit(packets, [])
        self.assertEqual((result['packets'], result['rollback_events'], result['collector_loss_markers'], result['collector_loss_sum']), (2, 0, 2, 4))
        packets[1]['images'][0] = 999
        self.assertEqual(m.audit(packets, [])['rollback_events'], 1)

    def test_internal_missing_debug_is_distinct_from_boundary(self):
        m = self.api('debug')
        packets = [dict(session=1, capture=c, frame=c, images=[c] * 8, tx=c, status=0, skip=0, summary='ok', timings=[]) for c in (1000, 1002)]
        result = m.audit(packets, [{'capture': c} for c in (999, 1000, 1001, 1002, 1003)])
        self.assertEqual(result['missing_debug_internal'], [1001])
        self.assertEqual(result['missing_debug_boundary'], [999, 1003])


if __name__ == '__main__':
    unittest.main()
