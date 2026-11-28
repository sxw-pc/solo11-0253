import json
import tempfile
import unittest
from pathlib import Path

from clockcourt.store import connect, replay, run, one, rows

FIXTURE = Path(__file__).resolve().parents[1] / 'fixtures/swivel_local.json'


def run_fixture(db):
    events = json.loads(FIXTURE.read_text(encoding='utf-8'))
    return {x['input']['event_id']: run(db, x['command'], x['input']) for x in events}


class ContinuationPermits(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'turns.sqlite'
        self.db = connect(str(self.path))
        self.got = run_fixture(self.db)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_arrival_only_ticket_cannot_authorize_the_next_jog(self):
        """Outcome 1: an open +1 arrival at detent 0 may still sit at winding 8."""
        for unit in ('high-short', 'low-short'):
            with self.subTest(unit=unit):
                ticket = self.got[unit + '-continue']
                self.assertEqual(ticket['decision'], 'continue_withheld')
                self.assertEqual(ticket['withheld_reason'], 'candidate_blocked')
                self.assertEqual(ticket['readout_revision'], 1)
                self.assertEqual(ticket['candidates'], [0, 8])
                blocked = [r for r in ticket['reviews'] if not r['executable']]
                self.assertEqual([r['candidate'] for r in blocked], [8])
                self.assertEqual(blocked[0]['reason'], 'cable_limit')
        # the aim-only receipt remains an arrival description, nothing more
        self.assertEqual(self.got['high-short-after']['decision'], 'aim_ready')
        self.assertNotIn('steps', self.got['high-short-after'])
        # and the next jog really is refused by the plant on the 8-truth unit
        self.assertEqual(self.got['high-short-follow']['decision'], 'motion_stopped')
        self.assertEqual(self.got['high-short-follow']['applied'], 0)

    def test_closed_cover_detour_redeems_a_continuation_ticket(self):
        """Outcome 2: a confirmed -7 closed travel eliminates winding 8."""
        for unit, truth in (('high-long', 7), ('low-long', -1)):
            with self.subTest(unit=unit):
                ticket = self.got[unit + '-continue']
                self.assertEqual(ticket['decision'], 'continue_ready')
                self.assertEqual(ticket['candidates'], [-8, 0])
                self.assertTrue(all(r['executable'] for r in ticket['reviews']))
                self.assertEqual([e['applied'] for e in ticket['evidence']], [-7])
                self.assertEqual(ticket['evidence'][0]['cover'], 'closed')
                # same public facts, two independent installations: one ticket each
                self.assertEqual(ticket['detent'], 0)
                self.assertEqual(ticket['readout_revision'], 1)
        # the follow jogs then really travel two detents
        self.assertEqual(self.got['high-long-follow']['applied'], 2)
        self.assertEqual(self.got['low-long-follow']['applied'], 2)
        # the ticket is persisted and read back identically
        reread = self.got['high-long-continue-reread']
        self.assertEqual(reread, self.got['high-long-continue'])

    def test_same_detent_old_receipt_cannot_carry_a_new_journey(self):
        """Outcome 3: the +8 closed loop returns to detent 0 but reopens winding 8."""
        first = self.got['high-stale-continue-one']
        second = self.got['high-stale-continue-two']
        self.assertEqual(first['decision'], 'continue_ready')
        self.assertEqual(first['candidates'], [-8, 0])
        self.assertEqual(second['decision'], 'continue_withheld')
        self.assertEqual(second['withheld_reason'], 'candidate_blocked')
        self.assertEqual(second['candidates'], [0, 8])
        # the new ticket must rest on the complete continuous chain
        self.assertEqual([e['event_id'] for e in second['evidence']],
                         ['high-stale-leg-one', 'high-stale-loop'])
        # the historical ticket stays retrievable and keeps its old scope
        old = self.got['high-stale-old-reread']
        self.assertEqual(old['decision'], 'continue_ready')
        self.assertEqual([e['event_id'] for e in old['evidence']], ['high-stale-leg-one'])

    def test_partial_execution_uses_applied_travel_not_the_request(self):
        """Outcome 4: request -8, actually -7; the stop fact pins the winding."""
        receipt = self.got['low-partial-blocked']
        self.assertEqual(receipt['decision'], 'motion_stopped')
        self.assertEqual(receipt['applied'], -7)
        ticket = self.got['low-partial-continue']
        self.assertEqual(ticket['decision'], 'continue_ready')
        self.assertEqual(ticket['candidates'], [-8])
        self.assertEqual(ticket['evidence'][0]['requested'], -8)
        self.assertEqual(ticket['evidence'][0]['applied'], -7)
        self.assertTrue(all(r['executable'] for r in ticket['reviews']))
        self.assertEqual(self.got['low-partial-continue-reread'], ticket)

    def test_naive_detent_enumeration_would_wrongly_reject_the_detour(self):
        """The detent-only candidate set {-8,0,8} is exactly the documented trap."""
        naive = [w for w in range(-8, 9) if w % 8 == 0]
        self.assertEqual(naive, [-8, 0, 8])
        # the travel evidence must remove 8 before the two-step review
        ticket = self.got['high-long-continue']
        self.assertNotIn(8, ticket['candidates'])

    def test_receipt_lookup_keeps_aim_and_continue_tickets_apart(self):
        self.assertEqual(self.got['high-short-reread'], self.got['high-short-after'])
        self.assertEqual(self.got['low-long-reread']['decision'], 'aim_ready')
        missing = run(self.db, 'turnpermit',
                      {'op': 'receipt', 'event_id': 'no-such', 'id': 'no-such'})
        self.assertEqual(missing['decision'], 'permit_missing')

    def test_continuation_requires_open_cover_and_valid_steps(self):
        # close a unit again after its handover: no continuation under cover
        run(self.db, 'swivel',
            {'op': 'cover', 'event_id': 'reclose-low-partial',
             'unit': 'low-partial', 'state': 'closed'})
        denied = run(self.db, 'turnpermit',
                     {'op': 'continue', 'event_id': 'closed-handover',
                      'unit': 'low-partial', 'target': 0, 'steps': 2})
        self.assertEqual(denied['decision'], 'continue_withheld')
        self.assertEqual(denied['withheld_reason'], 'cover_closed')
        for bad in (0, 9):
            invalid = run(self.db, 'turnpermit',
                          {'op': 'continue', 'event_id': 'bad-steps-%s' % bad,
                           'unit': 'high-long', 'target': 0, 'steps': bad})
            self.assertEqual(invalid['decision'], 'invalid_motion')
        missing = run(self.db, 'turnpermit',
                      {'op': 'continue', 'event_id': 'ghost',
                       'unit': 'ghost-unit', 'target': 0, 'steps': 2})
        self.assertEqual(missing['decision'], 'readout_missing')

    def test_ticket_office_never_reads_installation_truth(self):
        # the engine only queries public readouts and movement receipts
        from clockcourt import turnpermit
        source = Path(turnpermit.__file__).read_text(encoding='utf-8')
        self.assertNotIn('FROM swivel_plant', source)
        self.assertNotIn('UPDATE swivel_plant', source)
        self.assertIn('swivel_readouts', source)
        self.assertIn('swivel_movements', source)

    def test_broken_revision_chain_withholds_instead_of_borrowing_receipts(self):
        # a fresh unit whose revision numbering does not chain back to 0
        run(self.db, 'swivel',
            {'op': 'install', 'event_id': 'orphan-mount', 'unit': 'orphan', 'winding': -1})
        self.db.execute(
            'INSERT INTO swivel_movements VALUES(?,?,?,?,?,?,?,?,?)',
            ('orphan-foreign', 'orphan', 5, 6, 7, 0, -7, -7, 'closed'))
        self.db.execute('UPDATE swivel_readouts SET detent=0,revision=6 WHERE unit=?',
                        ('orphan',))
        ticket = run(self.db, 'turnpermit',
                     {'op': 'continue', 'event_id': 'orphan-continue',
                      'unit': 'orphan', 'target': 0, 'steps': 2})
        self.assertEqual(ticket['decision'], 'continue_withheld')
        self.assertEqual(ticket['withheld_reason'], 'evidence_chain_broken')
        self.assertEqual(ticket['candidates'], [])

    def test_tickets_are_persisted_and_the_ledger_replays(self):
        stored = rows(self.db, 'SELECT id, decision FROM swivel_continue_permits ORDER BY id')
        self.assertEqual([r['id'] for r in stored],
                         ['high-long-continue', 'high-short-continue',
                          'high-stale-continue-one', 'high-stale-continue-two',
                          'low-long-continue', 'low-partial-continue',
                          'low-short-continue'])
        self.assertEqual(
            [r['decision'] for r in stored],
            ['continue_ready', 'continue_withheld', 'continue_ready',
             'continue_withheld', 'continue_ready', 'continue_ready',
             'continue_withheld'])
        # aim-only tickets keep their original table and shape
        aim = rows(self.db, 'SELECT decision FROM swivel_permits ORDER BY id')
        self.assertTrue(aim)
        self.db.close()
        self.assertEqual(replay(str(self.path)),
                         {'decisions': len(json.loads(FIXTURE.read_text(encoding='utf-8'))),
                          'divergences': [], 'verified': True})
        self.db = connect(str(self.path))


class AimOnlyEntryPreserved(unittest.TestCase):
    def test_original_fixture_decisions_remain_valid(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'turns.sqlite'
            db = connect(str(path))
            try:
                got = run_fixture(db)
                for unit in ('high-short', 'low-short', 'high-long', 'low-long'):
                    self.assertEqual(got[unit + '-before']['decision'], 'aim_pending')
                    self.assertEqual(got[unit + '-after']['decision'], 'aim_ready')
                    self.assertEqual(got[unit + '-after'], got[unit + '-reread'])
                self.assertEqual(got['high-short-follow']['applied'], 0)
                self.assertEqual(got['high-short-follow']['decision'], 'motion_stopped')
                for unit in ('low-short', 'high-long', 'low-long'):
                    self.assertEqual(got[unit + '-follow']['applied'], 2)
            finally:
                db.close()
            self.assertTrue(replay(str(path))['verified'])


if __name__ == '__main__':
    unittest.main()
