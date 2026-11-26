import json
import tempfile
import unittest
from pathlib import Path
from clockcourt.store import connect, replay, run


class TraceAndBenchTest(unittest.TestCase):
    def test_trace_and_calibration_respect_live_evidence(self):
        fixture=Path(__file__).resolve().parents[1]/'fixtures/trace-and-bench.json'
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'events.db'
            db=connect(path)
            try:
                results=[run(db,row['command'],row['input']) for row in json.loads(fixture.read_text())]
                self.assertEqual(results[9]['decision'],'exposure_incomplete')
                self.assertEqual(results[11],{'decision':'exposure_closed','duration':5})
                self.assertEqual(results[13],{'decision':'bench_spent','remaining':6})
                self.assertEqual(results[15]['decision'],'trace_mark_unusable')
                self.assertEqual(results[16]['decision'],'bench_cannot_spend')
            finally:
                db.close()
            self.assertTrue(replay(path)['verified'])
