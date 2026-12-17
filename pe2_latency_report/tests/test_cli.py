import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class EntryPoint(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / 'pe2_report.py'), *args], capture_output=True, text=True)

    def test_help(self):
        result = self.run_cli('--help')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('incident', result.stdout.lower())

    def test_failed_input_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            result = self.run_cli('/missing/input.bag', '-o', directory)
            self.assertEqual(result.returncode, 2)
            self.assertTrue((Path(directory) / 'manifest.json').is_file(), result.stderr)
            data = json.loads((Path(directory) / 'manifest.json').read_text())
            self.assertEqual(len(data['requests']), 1)
            self.assertEqual(data['requests'][0]['status'], 'failed')

    def test_existing_report_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / 'report.html'
            report.write_text('user-owned report')
            result = self.run_cli('/missing/input.bag', '-o', directory)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(report.read_text(), 'user-owned report')

    def test_missing_input_list_is_argument_error(self):
        result = self.run_cli('--input-list', '/missing/pe2-inputs.txt')
        self.assertEqual(result.returncode, 2)

    @unittest.skipUnless(os.environ.get('PE2_ORACLE'), 'set PE2_ORACLE for real-bag regression')
    def test_real_single_bag_matches_accepted_oracle(self):
        oracle = Path(os.environ['PE2_ORACLE'])
        inputs = json.loads((oracle / 'associations.json').read_text())
        expected = json.loads((oracle / 'window-timing-summary.json').read_text())[0]
        with tempfile.TemporaryDirectory() as directory:
            result = self.run_cli(inputs[0]['bag'], inputs[0]['bag'], '-o', directory)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            summary = json.loads((Path(directory) / 'summary.json').read_text())
            self.assertEqual(len(summary['groups']), 1)
            actual = summary['groups'][0]['summary']['totals']
            for kind in ('trajectory', 'all_three'):
                self.assertEqual(actual[kind]['n'], expected[kind]['n'])
                for stat in ('mean_ms', 'max_ms', 'p95_ms', 'p99_ms'):
                    self.assertAlmostEqual(actual[kind][stat], expected[kind][stat], places=8)
            verification = json.loads((Path(directory) / 'verification.json').read_text())
            self.assertEqual(verification['raw_bags_verified'], 1)
            self.assertTrue(verification['html_numeric_verified'])


if __name__ == '__main__':
    unittest.main()
