import json
import tempfile
import unittest
from pathlib import Path

from clockcourt.store import connect, replay, run


class SwivelPermits(unittest.TestCase):
    def test_aim_and_actual_continuation_are_different_facts(self):
        fixture = Path(__file__).resolve().parents[1] / 'fixtures/swivel_local.json'
        events = json.loads(fixture.read_text(encoding='utf-8'))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'turns.sqlite'
            db = connect(path)
            try:
                got = {x['input']['event_id']: run(db, x['command'], x['input']) for x in events}
            finally:
                db.close()
            for unit in ('high-short', 'low-short', 'high-long', 'low-long'):
                self.assertEqual(got[unit + '-before']['decision'], 'aim_pending')
                self.assertEqual(got[unit + '-after']['decision'], 'aim_ready')
                self.assertEqual(got[unit + '-after'], got[unit + '-reread'])
            self.assertEqual(got['high-short-follow']['applied'], 0)
            self.assertEqual(got['high-short-follow']['decision'], 'motion_stopped')
            for unit in ('low-short', 'high-long', 'low-long'):
                self.assertEqual(got[unit + '-follow']['applied'], 2)
            self.assertEqual(replay(path), {'decisions': len(events), 'divergences': [], 'verified': True})
