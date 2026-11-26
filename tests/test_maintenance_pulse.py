import json
import tempfile
import unittest
from pathlib import Path
from clockcourt.store import connect, replay, run


class MaintenancePulseTest(unittest.TestCase):
    def test_gap_charge_and_fencing(self):
        p=Path(__file__).resolve().parents[1]/'fixtures/maintenance-pulse.json'
        with tempfile.TemporaryDirectory() as folder:
            db_file=Path(folder)/'events.sqlite'
            db=connect(db_file)
            try:
                out=[run(db,row['command'],row['input']) for row in json.loads(p.read_text())]
                self.assertEqual(out[8],{'decision':'blackout_charged','remaining':3})
                self.assertEqual(out[11],{'decision':'pulse_gap','missing':1})
                self.assertEqual(out[13]['decision'],'blackout_denied')
                self.assertEqual(out[15]['decision'],'pulse_invalid')
            finally:
                db.close()
            self.assertTrue(replay(db_file)['verified'])
