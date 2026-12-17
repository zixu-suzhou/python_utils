import tempfile
import unittest
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pe2_report import analysis, inputs
from pe2_report.common import VIEWS
from test_contracts import row


class AdditionalRegressions(unittest.TestCase):
    def test_incident_inventory_cache_keeps_midnight_day_scope(self):
        arena = inputs.Arena('/unused')
        prefixes = []
        arena.objects = lambda prefix, directories=False: prefixes.append(prefix) or []
        arena.candidates('19120C_20261118230000000000')
        prefixes.clear()
        arena.candidates('19120C_20261118000100000000')
        self.assertTrue(any('/2026/11/17/' in p for p in prefixes))

    def test_conflicting_in_bag_model_variants_are_not_averaged(self):
        from pe2_report.reader import consistent_models
        a = dict(name='e2e_perception_stable', md5='a' * 32, version='', soc='')
        consistent_models({'ipc:1:1': a, 'ipc:1:2': a})
        with self.assertRaises(ValueError):
            consistent_models({'ipc:1:1': a, 'ipc:2:1': {**a, 'md5': 'b' * 32}})

    def test_tag_matching_uses_literal_input_precision(self):
        name = '19120C_20261117203239536'
        t = inputs.incident_time(name)
        candidates = [dict(folder='a', metadata={'packageId': 'p', 'tags': [{'measurement': str(t + inputs.Decimal('.0009'))}]})]
        self.assertEqual(inputs.associate(name, candidates)[1], 'exact_tag')

    def test_resolver_returns_safe_association_receipt(self):
        name = '19120C_20261117203239536000'
        t = inputs.incident_time(name)
        package = '19120C_20261117203224172530'
        item = dict(folder='a/', files={'a/' + package + '_mini.bag': 13},
                    metadata={'packageId': package, 'tags': [{'measurement': str(t)}]})
        with tempfile.TemporaryDirectory() as directory:
            arena = inputs.Arena(directory)
            arena.candidates = lambda _: [item]
            arena.fetch = lambda key, size, target: target / key.rsplit('/', 1)[1]
            paths, receipts = arena.resolve(name, lambda _: True)
            self.assertEqual(len(paths), 1)
            self.assertEqual(receipts[0]['requested_id'], name)
            self.assertEqual(receipts[0]['package_id'], package)

    def test_missing_j6_keeps_unqualified_local_elapsed(self):
        bundle = dict(rows=[row()], paired=False, contract='pr57-model-stage-v1', states=[], inputs={}, mot=[],
                      window='w', sessions={'ipc': [1], 'j6': []})
        result = analysis.analyze_window(bundle, {'trajectory': 'unqualified', 'all_three': 'unqualified'}, lambda _: True)
        self.assertEqual(len(result['local_rows']), 1)
        self.assertEqual(result['local_scope']['trajectory'], 'independent_local_no_j6_endpoint')

    def test_optional_upstream_error_invalidates_detailed_not_base(self):
        frame, result_key = 'frame:1000:7:0', 'result/trajectory:1000:0:0'
        timestamps = [1000 + i for i in range(8)]
        rows = [row('image.receive_done', f'image/{view}:{ts}:{7 + i}:0', begin=1030 + i, end=1030 + i) for i, (view, ts) in enumerate(zip(VIEWS, timestamps))]
        last = rows[-1]['sample_key']
        for name, begin, end in [('image.view_publish', 1010, 1010), ('image.pack', 1011, 1012), ('image.send', 1013, 1020)]:
            r = row(name, last, 'j6', begin, end)
            if name == 'image.pack':
                r['error_ns'] = 500001
            rows.append(r)
        for name, begin, end in [('e2e_ipc_lite.queue_wait', 1040, 1050), ('model.e2e_perception_stable.pre', 1060, 1090),
                                 ('model.e2e_perception_stable.run', 1100, 1200), ('model.e2e_ipc_lite.planner.run', 1250, 1500)]:
            rows.append(row(name, frame, begin=begin, end=end))
        for role, name, begin, end in [('ipc', 'result/trajectory.ready', 1500, 1500), ('ipc', 'result/trajectory.send', 1510, 1520),
                                       ('j6', 'result/trajectory.receive_done', 1530, 1530), ('j6', 'result/trajectory.queue_wait_j6', 1530, 1540),
                                       ('j6', 'result/trajectory.decode', 1545, 1550), ('j6', 'aos/' + analysis.PORTS['trajectory'] + '.publish', 1560, 1570)]:
            rows.append(row(name, result_key, role, begin, end))
        bundle = dict(rows=rows, paired=True, contract='pr57-model-stage-v1', inputs={'1000': [timestamps]}, mot=[])
        endpoint = dict(result_key=result_key, source_ns=1000)
        base, detailed, reason = analysis.FrameIndex(bundle).complete(endpoint, 'trajectory')
        self.assertEqual(base['total_ns'], 570)
        self.assertIsNone(detailed)
        self.assertIn('declared_clock_error', reason)


if __name__ == '__main__':
    unittest.main()
