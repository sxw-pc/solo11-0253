from pathlib import Path
import json
import unittest

from clockcourt.store import connect, run, rows


class ProbeCadenceTests(unittest.TestCase):
    def test_timer_reload_and_real_sampling_change_next_available_tick(self):
        db = connect(':memory:')
        self.addCleanup(db.close)
        fixture = Path(__file__).resolve().parents[1] / 'fixtures' / 'cadence_holds.json'
        events = json.loads(fixture.read_text(encoding='utf-8'))
        actual = {e['input']['event_id']: run(db,e['command'],e['input']) for e in events}
        self.assertEqual(actual['fixed-sample-1'], {'decision':'sampled','marker':'B','tick':4,'ready':9})
        self.assertEqual(actual['fixed-sample-3'], {'decision':'probe_cooling','ready':9})
        for name,ticks,marks in [('phase',[2,5,8],list('ACE')),('isolated',[2,6,8],list('ADE'))]:
            self.assertEqual([actual[f'{name}-sample-{i}']['tick'] for i in range(3)],ticks)
            self.assertEqual([actual[f'{name}-sample-{i}']['marker'] for i in range(3)],marks)
        self.assertEqual(len(rows(db,'SELECT * FROM bench_samples')),8)
