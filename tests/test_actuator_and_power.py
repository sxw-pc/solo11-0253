import json
import tempfile
import unittest
from pathlib import Path
from clockcourt.store import connect, replay, run


class ActuatorAndPowerTest(unittest.TestCase):
    def test_real_move_and_charged_lease(self):
        p=Path(__file__).resolve().parents[1]/'fixtures/actuator-and-power.json'
        with tempfile.TemporaryDirectory() as folder:
            db_file=Path(folder)/'events.sqlite'
            db=connect(db_file)
            try:
                out=[run(db,e['command'],e['input']) for e in json.loads(p.read_text())]
                self.assertEqual(out[10]['decision'],'battery_draw_denied')
                self.assertEqual(out[12],{'decision':'battery_drawn','reserve':5})
                self.assertEqual(out[14],{'decision':'regulator_moved','phase':3})
                self.assertEqual(out[16]['decision'],'regulator_move_denied')
            finally:
                db.close()
            self.assertTrue(replay(db_file)['verified'])
