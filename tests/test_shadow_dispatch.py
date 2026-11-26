import json
import tempfile
import unittest
from pathlib import Path
from clockcourt.store import connect, replay, run


class ShadowDispatchTest(unittest.TestCase):
    def test_completed_shadow_and_fence_change_dispatch(self):
        fixture = Path(__file__).resolve().parents[1] / 'fixtures/shadow-dispatch.json'
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.sqlite'
            db = connect(path)
            try:
                decisions = [run(db,event['command'],event['input'])['decision']
                             for event in json.loads(fixture.read_text(encoding='utf8'))]
                self.assertEqual(decisions[7:], [
                    'lease_issued','no_completed_shadow_run','task_complete','shadow_recorded',
                    'shadow_duration_unproven','shadow_qualified','seat_available',
                    'dispatch_admitted','shadow_qualified','seat_available','fenced','dispatch_held'])
            finally:
                db.close()
            self.assertTrue(replay(path)['verified'])
