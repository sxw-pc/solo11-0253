import json
import tempfile
import unittest
from pathlib import Path

from clockcourt.store import connect, run, rows, one, replay

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'fixtures' / 'cadence_orders.json'


def profile_events(timer):
    return [
        {'command': 'probe', 'input': {'event_id': f'{timer}-p{tick}', 'op': 'profile',
                                       'timer': timer, 'tick': tick, 'marker': marker, 'cooldown': cd}}
        for tick, marker, cd in [(2, 'A', 2), (4, 'B', 5), (5, 'C', 3), (6, 'D', 2), (8, 'E', 2)]
    ]


def seed(db, timer, ticks=(2, 4, 5, 6, 8)):
    marks = {2: ('A', 2), 4: ('B', 5), 5: ('C', 3), 6: ('D', 2), 8: ('E', 2)}
    for tick in ticks:
        marker, cd = marks[tick]
        run(db, 'probe', {'event_id': f'{timer}-p{tick}', 'op': 'profile',
                          'timer': timer, 'tick': tick, 'marker': marker, 'cooldown': cd})
    run(db, 'divider', {'event_id': f'{timer}-reload0', 'op': 'reload',
                        'timer': timer, 'stride': 2, 'revision': 0})


def open_order(db, order_id, timer, contract):
    return run(db, 'cadence_order', {'event_id': f'{order_id}-open', 'op': 'order-open',
                                     'id': order_id, 'timer': timer, 'contract': contract,
                                     'pulses': 3, 'first_tick': 2, 'last_tick': 8, 'revision': 1})


def advance(db, order_id, step):
    return run(db, 'cadence_order', {'event_id': f'{order_id}-adv{step}',
                                     'op': 'order-advance', 'id': order_id, 'step': step})


class CadenceOrderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'cadence.sqlite'
        self.db = connect(str(self.path))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_metrology_contract_delivers_a_c_e_at_2_5_8(self):
        seed(self.db, 'met')
        opened = open_order(self.db, 'ord-met', 'met', 'near-equal-beat')
        self.assertEqual(opened['decision'], 'order_open')
        self.assertEqual([(p['tick'], p['marker']) for p in opened['plan']],
                         [(2, 'A'), (5, 'C'), (8, 'E')])
        results = [advance(self.db, 'ord-met', i) for i in range(3)]
        self.assertEqual([r['decision'] for r in results],
                         ['order_advanced', 'order_advanced', 'order_complete'])
        receipts = results[-1]['receipts']
        self.assertEqual([(r['tick'], r['marker']) for r in receipts],
                         [(2, 'A'), (5, 'C'), (8, 'E')])
        self.assertEqual([r['sample'] for r in receipts],
                         ['ord-met-sample-0', 'ord-met-sample-1', 'ord-met-sample-2'])
        self.assertEqual(rows(self.db, 'SELECT tick FROM bench_pulses WHERE timer=? ORDER BY tick', ('met',)),
                         [{'tick': 2}, {'tick': 5}, {'tick': 8}])
        self.assertEqual(one(self.db, "SELECT status FROM cadence_orders WHERE id='ord-met'")['status'], 'complete')

    def test_isolation_contract_delivers_a_d_e_and_never_pulses_at_5(self):
        seed(self.db, 'iso')
        opened = open_order(self.db, 'iso-ord', 'iso', 'isolation')
        self.assertEqual(opened['decision'], 'order_open')
        self.assertEqual([(p['tick'], p['marker']) for p in opened['plan']],
                         [(2, 'A'), (6, 'D'), (8, 'E')])
        for i in range(3):
            advance(self.db, 'iso-ord', i)
        ticks = [r['tick'] for r in rows(self.db, 'SELECT tick FROM bench_pulses WHERE timer=? ORDER BY tick', ('iso',))]
        self.assertEqual(ticks, [2, 6, 8])
        self.assertNotIn(5, ticks)
        receipts = rows(self.db, 'SELECT * FROM cadence_receipts WHERE ord=? ORDER BY step', ('iso-ord',))
        self.assertEqual([(r['tick'], r['marker']) for r in receipts], [(2, 'A'), (6, 'D'), (8, 'E')])

    def test_four_tick_gap_is_rejected_under_near_equal_beat(self):
        # A/D/E needs a four-tick gap 2->6, outside the three-tick calibration limit.
        seed(self.db, 'gap')
        self.db.execute("DELETE FROM bench_channel_values WHERE timer='gap' AND tick=5")
        result = open_order(self.db, 'gap-ord', 'gap', 'near-equal-beat')
        self.assertEqual(result['decision'], 'order_rejected')
        self.assertIn('gap_exceeds_authorization:4', result['reason'])
        self.assertEqual(result['pulses_emitted'], 0)
        self.assertEqual(rows(self.db, "SELECT * FROM bench_pulses WHERE timer='gap'"), [])
        self.assertEqual(one(self.db, "SELECT status FROM cadence_orders WHERE id='gap-ord'")['status'], 'rejected')

    def test_missing_5_and_6_reads_reject_both_contracts_with_zero_pulses(self):
        for contract in ('near-equal-beat', 'isolation'):
            with self.subTest(contract=contract):
                timer = 'miss-' + contract[0]
                seed(self.db, timer, ticks=(2, 4, 8))
                result = open_order(self.db, timer + '-ord', timer, contract)
                self.assertEqual(result['decision'], 'order_rejected')
                self.assertTrue(result['reason'])
                self.assertEqual(result['pulses_emitted'], 0)
                self.assertEqual(rows(self.db, 'SELECT * FROM bench_pulses WHERE timer=?', (timer,)), [])
                self.assertEqual(rows(self.db, 'SELECT * FROM bench_samples WHERE timer=?', (timer,)), [])

    def test_planner_uses_real_cooldown_not_just_read_table(self):
        # Tick 4 is readable but B's cooldown 5 blocks every later tick until 9,
        # so the fixed two-tick chain cannot be completed, even though 2,4,8 exist.
        seed(self.db, 'cool', ticks=(2, 4, 8))
        result = open_order(self.db, 'cool-ord', 'cool', 'isolation')
        self.assertEqual(result['decision'], 'order_rejected')
        self.assertIn('probe_cooling:8', result['reason'])

    def test_restart_after_first_receipt_resumes_same_shift(self):
        seed(self.db, 'resume')
        open_order(self.db, 'resume-ord', 'resume', 'near-equal-beat')
        first = advance(self.db, 'resume-ord', 0)
        self.assertEqual((first['tick'], first['marker']), (2, 'A'))
        self.db.close()
        self.db = connect(str(self.path))
        again = advance(self.db, 'resume-ord', 0)
        self.assertEqual(again['decision'], 'order_advanced')
        self.assertEqual((again['tick'], again['marker']), (2, 'A'))
        self.assertEqual(again['sample'], 'resume-ord-sample-0')
        second = advance(self.db, 'resume-ord', 1)
        third = advance(self.db, 'resume-ord', 2)
        self.assertEqual((second['tick'], third['decision']), (5, 'order_complete'))
        self.assertEqual(len(rows(self.db, "SELECT * FROM bench_pulses WHERE timer='resume'")), 3)
        self.assertEqual(len(rows(self.db, "SELECT * FROM bench_samples WHERE timer='resume'")), 3)

    def test_resending_same_advance_event_returns_stored_receipt(self):
        seed(self.db, 'idem')
        open_order(self.db, 'idem-ord', 'idem', 'near-equal-beat')
        request = {'event_id': 'idem-adv0', 'op': 'order-advance', 'id': 'idem-ord', 'step': 0}
        first = run(self.db, 'cadence_order', request)
        second = run(self.db, 'cadence_order', dict(request))
        self.assertEqual(first, second)
        self.assertEqual(len(rows(self.db, "SELECT * FROM bench_pulses WHERE timer='idem'")), 1)

    def test_advance_requests_for_past_and_future_steps_return_stored_receipt_or_refusal(self):
        seed(self.db, 'step')
        open_order(self.db, 'step-ord', 'step', 'near-equal-beat')
        advance(self.db, 'step-ord', 0)
        past = run(self.db, 'cadence_order',
                   {'event_id': 'step-past', 'op': 'order-advance', 'id': 'step-ord', 'step': 0})
        self.assertEqual(past['decision'], 'receipt_original')
        self.assertEqual((past['receipt']['tick'], past['receipt']['marker']), (2, 'A'))
        leap = run(self.db, 'cadence_order',
                   {'event_id': 'step-leap', 'op': 'order-advance', 'id': 'step-ord', 'step': 2})
        self.assertEqual(leap['decision'], 'step_out_of_order')

    def test_external_revision_after_first_receipt_halts_order(self):
        seed(self.db, 'ext')
        open_order(self.db, 'ext-ord', 'ext', 'near-equal-beat')
        advance(self.db, 'ext-ord', 0)
        run(self.db, 'divider', {'event_id': 'ext-sabotage', 'op': 'reload',
                                 'timer': 'ext', 'stride': 4, 'revision': 1})
        halted = advance(self.db, 'ext-ord', 1)
        self.assertEqual(halted['decision'], 'order_halted')
        self.assertEqual(halted['reason'], 'divider_revision_changed')
        self.assertEqual([(r['tick'], r['marker']) for r in halted['receipts']], [(2, 'A')])
        self.assertEqual(halted['pulses_remaining'], 2)
        # No further physical pulse may be driven on behalf of the order.
        self.assertEqual([r['tick'] for r in rows(self.db, 'SELECT tick FROM bench_pulses WHERE timer=?', ('ext',))], [2])
        retry = advance(self.db, 'ext-ord', 1)
        self.assertEqual(retry['decision'], 'order_halted')

    def test_external_pulse_after_first_receipt_halts_order(self):
        seed(self.db, 'extp')
        open_order(self.db, 'extp-ord', 'extp', 'near-equal-beat')
        advance(self.db, 'extp-ord', 0)
        run(self.db, 'divider', {'event_id': 'extp-rogue', 'op': 'pulse',
                                 'timer': 'extp', 'id': 'rogue-pulse', 'revision': 1})
        halted = advance(self.db, 'extp-ord', 1)
        self.assertEqual(halted['decision'], 'order_halted')
        self.assertEqual(halted['reason'], 'divider_advanced_externally')
        self.assertEqual([r['tick'] for r in halted['receipts']], [2])
        self.assertEqual(halted['pulses_remaining'], 2)

    def test_rejected_application_emits_nothing_and_is_replayed_back(self):
        seed(self.db, 'rej', ticks=(2, 4, 8))
        result = open_order(self.db, 'rej-ord', 'rej', 'near-equal-beat')
        self.assertEqual(result['decision'], 'order_rejected')
        follow = advance(self.db, 'rej-ord', 0)
        self.assertEqual(follow['decision'], 'order_rejected')
        self.assertTrue(replay(str(self.path))['verified'])

    def test_unknown_contract_and_terms_are_refused_before_any_pulse(self):
        seed(self.db, 'terms')
        bad_contract = run(self.db, 'cadence_order',
                           {'event_id': 't1', 'op': 'order-open', 'id': 't1', 'timer': 'terms',
                            'contract': 'no-such', 'pulses': 3, 'first_tick': 2, 'last_tick': 8, 'revision': 1})
        self.assertEqual(bad_contract['decision'], 'order_rejected')
        bad_terms = run(self.db, 'cadence_order',
                        {'event_id': 't2', 'op': 'order-open', 'id': 't2', 'timer': 'terms',
                         'contract': 'isolation', 'pulses': 2, 'first_tick': 2, 'last_tick': 8, 'revision': 1})
        self.assertEqual(bad_terms['decision'], 'order_rejected')
        self.assertEqual(rows(self.db, "SELECT * FROM bench_pulses WHERE timer='terms'"), [])

    def test_revision_mismatch_at_open_refuses_application(self):
        seed(self.db, 'rev')
        result = run(self.db, 'cadence_order',
                     {'event_id': 'rev-open', 'op': 'order-open', 'id': 'rev-ord', 'timer': 'rev',
                      'contract': 'isolation', 'pulses': 3, 'first_tick': 2, 'last_tick': 8, 'revision': 9})
        self.assertEqual(result['decision'], 'order_rejected')
        self.assertIn('revision_mismatch', result['reason'])

    def test_full_fixture_replays_and_satisfies_both_contracts(self):
        self.db.close()
        db = connect(str(self.path))
        events = json.loads(FIXTURE.read_text(encoding='utf-8'))
        results = [run(db, e['command'], e['input']) for e in events]
        by_id = {e['input']['event_id']: r for e, r in zip(events, results)}
        self.assertEqual(by_id['met-advance-2']['decision'], 'order_complete')
        self.assertEqual(by_id['iso-advance-2']['decision'], 'order_complete')
        self.assertEqual(by_id['short-order']['decision'], 'order_rejected')
        self.assertEqual(by_id['short-order']['pulses_emitted'], 0)
        physical = rows(db, "SELECT timer,tick,marker FROM bench_samples WHERE timer LIKE 'cadence-%' ORDER BY timer,tick")
        self.assertEqual([(r['timer'], r['tick'], r['marker']) for r in physical],
                         [('cadence-iso', 2, 'A'), ('cadence-iso', 6, 'D'), ('cadence-iso', 8, 'E'),
                          ('cadence-met', 2, 'A'), ('cadence-met', 5, 'C'), ('cadence-met', 8, 'E')])
        db.close()
        self.assertTrue(replay(str(self.path))['verified'])


if __name__ == '__main__':
    unittest.main()
