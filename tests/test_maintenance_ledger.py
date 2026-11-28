import json
import tempfile
import unittest
from pathlib import Path

from clockcourt.store import connect, replay, run, one, rows

ROOT = Path(__file__).resolve().parents[1]


def build_trusted_node(db, node='node-a', uid='nuid-a'):
    run(db, 'source', {'event_id': 's1', 'op': 'source-register',
                       'id': 'time-a', 'epoch': 1})
    run(db, 'source', {'event_id': 's2', 'op': 'source-register',
                       'id': 'time-b', 'epoch': 1})
    run(db, 'source', {'event_id': 's3', 'op': 'sample-record', 'id': 'a1',
                       'source': 'time-a', 'epoch': 1, 'seq': 1,
                       'low': 100, 'high': 200, 'at': 100})
    run(db, 'source', {'event_id': 's4', 'op': 'sample-record', 'id': 'b1',
                       'source': 'time-b', 'epoch': 1, 'seq': 1,
                       'low': 100, 'high': 200, 'at': 100})
    run(db, 'source', {'event_id': 's5', 'op': 'window-consensus', 'id': 'w1',
                       'node': node, 'at': 100, 'max_age': 200})
    run(db, 'clock', {'event_id': 'c1', 'op': 'node-register',
                      'id': node, 'uid': uid, 'tolerance': 5})
    run(db, 'clock', {'event_id': 'c2', 'op': 'drift-evaluate', 'id': 'd1',
                      'node': node, 'window': 'w1', 'reading': 102})


def claim(db, event_id, seg_id, allowance, nominal, trajs, recorder='r1', node='node-a'):
    return run(db, 'maintenance', {
        'event_id': event_id, 'op': 'maintenance-claim', 'id': seg_id,
        'allowance': allowance, 'node': node,
        'nominal_begin': nominal[0], 'nominal_end': nominal[1],
        'recorder': recorder, 'at': nominal[1], 'trajectories': trajs})


def allow(db, event_id, aid, policy, ticks, node='node-a'):
    return run(db, 'maintenance', {
        'event_id': event_id, 'op': 'maintenance-allowance', 'id': aid,
        'node': node, 'policy': policy, 'ticks': ticks, 'at': 102})


class MaintenanceLedgerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'maintenance.sqlite'
        self.db = connect(str(self.path))
        build_trusted_node(self.db)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_fixture_end_to_end_and_replay(self):
        fixture = ROOT / 'fixtures' / 'maintenance-ledger.json'
        # The fixture is self-contained: run it from an empty database file.
        fx_path = Path(self.tmp.name) / 'fixture.sqlite'
        db = connect(str(fx_path))
        try:
            out = [run(db, row['command'], row['input'])
                   for row in json.loads(fixture.read_text(encoding='utf-8'))]
        finally:
            db.close()
        # Worst-case union booking; second crew at the same interval is free.
        self.assertEqual(out[11]['decision'], 'maintenance_claimed')
        self.assertEqual(out[12]['decision'], 'maintenance_claimed')
        self.assertEqual(out[13]['decision'], 'maintenance_corroborated')
        self.assertEqual(out[13]['charged'], 0)
        # Stitched extreme span of one shared offset cannot hold together.
        self.assertEqual(out[14]['decision'], 'maintenance_trajectory_infeasible')
        # Fencing blocks new evidence until a new trusted generation recovers.
        self.assertEqual(out[17]['decision'], 'maintenance_node_fenced')
        self.assertEqual(out[22]['decision'], 'maintenance_quota_exhausted')
        # Joint end-to-end measure settles 6 ticks and refunds 2 as a new row.
        self.assertEqual(out[23]['decision'], 'joint_measured')
        self.assertEqual(out[23]['actual_ticks'], 4)
        self.assertEqual(out[23]['correction'], 2)
        # Measured contract rolls the real surplus out; assurance keeps it.
        self.assertEqual(out[25]['decision'], 'maintenance_carried')
        self.assertEqual(out[26]['decision'], 'maintenance_reserved')
        self.assertEqual(out[28]['decision'], 'reserve_release_denied')
        self.assertEqual(out[29]['decision'], 'maintenance_carried')
        # The spendable balances are actually consumable numbers.
        self.assertEqual(out[30]['spendable'], 0)
        self.assertEqual(out[31]['spendable'], 0)
        report = replay(str(fx_path))
        self.assertTrue(report['verified'], report)

    def test_same_physical_interval_charged_once_including_two_crews(self):
        allow(self.db, 'al', 'al1', 'measured', 8)
        first = claim(self.db, 'e1', 'seg-a', 'al1', (102, 106),
                      [{'begin': 102, 'end': 106, 'offset_group': None}])
        self.assertEqual(first['decision'], 'maintenance_claimed')
        self.assertEqual(first['booked'], 4)
        second = claim(self.db, 'e2', 'seg-a-crew2', 'al1', (102, 106),
                       [{'begin': 102, 'end': 106, 'offset_group': None}],
                       recorder='r2')
        self.assertEqual(second['decision'], 'maintenance_corroborated')
        self.assertEqual(second['charged'], 0)
        bal = run(self.db, 'maintenance', {'event_id': 'insp',
                  'op': 'maintenance-inspect', 'allowance': 'al1'})
        self.assertEqual(bal['booked'], 4)
        ledger_rows = rows(self.db, 'SELECT id FROM maintenance_ledger')
        # Replaying the identical event returns the original decision and
        # appends no new ledger row.
        identical = {
            'event_id': 'e2', 'op': 'maintenance-claim', 'id': 'seg-a-crew2',
            'allowance': 'al1', 'node': 'node-a',
            'nominal_begin': 102, 'nominal_end': 106,
            'recorder': 'r2', 'at': 106,
            'trajectories': [{'begin': 102, 'end': 106, 'offset_group': None}]}
        again = run(self.db, 'maintenance', identical)
        self.assertEqual(again['decision'], 'maintenance_corroborated')
        self.assertEqual(again['charged'], 0)
        self.assertEqual(rows(self.db, 'SELECT id FROM maintenance_ledger'), ledger_rows)
        # A new event carrying the same segment id is blocked by the ledger.
        new_event_same_segment = dict(identical, event_id='e2-retry')
        self.assertEqual(
            run(self.db, 'maintenance', new_event_same_segment)['decision'],
            'maintenance_segment_replayed')
        # A conflicting redefinition of an existing event id is refused outright.
        tampered = dict(identical, nominal_end=107)
        self.assertEqual(run(self.db, 'maintenance', tampered)['decision'],
                         'event_identity_conflict')
        self.assertTrue(replay(str(self.path))['verified'])

    def test_commitment_holds_on_every_legal_trajectory(self):
        # Budget 8; A occupies 4, B can abut (union 8) or overlap by 2 (union 6).
        allow(self.db, 'al', 'al1', 'measured', 8)
        claim(self.db, 'e1', 'A', 'al1', (102, 106),
              [{'begin': 102, 'end': 106, 'offset_group': None}])
        b = claim(self.db, 'e2', 'B', 'al1', (106, 110), [
            {'begin': 104, 'end': 108, 'offset_group': 'g-b'},
            {'begin': 106, 'end': 110, 'offset_group': 'g-b'}])
        self.assertEqual(b['decision'], 'maintenance_claimed')
        self.assertEqual(b['booked'], 4)  # worst case: abutting, union 8
        bal = run(self.db, 'maintenance', {'event_id': 'insp',
                  'op': 'maintenance-inspect', 'allowance': 'al1'})
        # Nothing is spendable until the candidate overlap trajectory is ruled
        # out: the 2-tick surplus only exists on one of the legal worlds.
        self.assertEqual(bal['spendable'], 0)
        # A new 1-tick segment cannot be promised on all surviving worlds.
        extra = claim(self.db, 'e3', 'X', 'al1', (120, 121),
                      [{'begin': 120, 'end': 121, 'offset_group': None}])
        self.assertEqual(extra['decision'], 'maintenance_quota_exhausted')
        # Joint measurement confirms the overlap: surplus 2 becomes real.
        jm = run(self.db, 'maintenance', {
            'event_id': 'jm', 'op': 'maintenance-joint-measure', 'id': 'jm1',
            'allowance': 'al1', 'segment': 'B', 'begin': 104, 'end': 108,
            'recorder_a': 'r1', 'recorder_b': 'r2', 'at': 112})
        self.assertEqual(jm['decision'], 'joint_measured')
        self.assertEqual(jm['correction'], 2)
        self.assertEqual(jm['spendable'], 2)
        carry = run(self.db, 'maintenance', {
            'event_id': 'carry', 'op': 'maintenance-carry', 'id': 'carry1',
            'allowance': 'al1', 'ticks': 2, 'at': 113})
        self.assertEqual(carry['decision'], 'maintenance_carried')
        self.assertTrue(replay(str(self.path))['verified'])

    def test_shared_offset_extremes_cannot_be_stitched_together(self):
        allow(self.db, 'al', 'al1', 'measured', 12)
        claim(self.db, 'e1', 'p1', 'al1', (130, 134), [
            {'begin': 130, 'end': 134, 'offset_group': 'g-suspect'},
            {'begin': 128, 'end': 132, 'offset_group': 'g-suspect'}])
        # The stored group only permits deltas {0,-2}.  This claim's endpoints
        # come from the same suspicious offset but only support deltas {2,4};
        # the stitched maximum span needs both at once, so no joint world
        # exists and the intake is rejected.
        bad = claim(self.db, 'e2', 'p2-bad', 'al1', (140, 144), [
            {'begin': 142, 'end': 146, 'offset_group': 'g-suspect'},
            {'begin': 144, 'end': 148, 'offset_group': 'g-suspect'}])
        self.assertEqual(bad['decision'], 'maintenance_trajectory_infeasible')
        # Structurally conflicting lengths inside one claim are also rejected.
        bad_single = claim(self.db, 'e3', 'p3-bad', 'al1', (150, 154), [
            {'begin': 150, 'end': 154, 'offset_group': 'g2'},
            {'begin': 148, 'end': 154, 'offset_group': 'g2'}])
        self.assertEqual(bad_single['decision'], 'maintenance_trajectory_infeasible')
        self.assertTrue(replay(str(self.path))['verified'])

    def test_cross_generation_same_nominal_evidence_is_not_merged(self):
        allow(self.db, 'al', 'al1', 'measured', 12)
        # Generation-1 evidence labelled B at one physical interval.
        claim(self.db, 'e1', 'B', 'al1', (106, 110),
              [{'begin': 106, 'end': 110, 'offset_group': None}], recorder='r1')
        # Fence and recover a new clock generation.
        run(self.db, 'clock', {'event_id': 'fence', 'op': 'drift-evaluate',
                               'id': 'd2', 'node': 'node-a', 'window': 'w1',
                               'reading': 87})
        run(self.db, 'source', {'event_id': 'a2', 'op': 'sample-record',
                                'id': 'a2', 'source': 'time-a', 'epoch': 1,
                                'seq': 2, 'low': 121, 'high': 200, 'at': 121})
        run(self.db, 'source', {'event_id': 'b2', 'op': 'sample-record',
                                'id': 'b2', 'source': 'time-b', 'epoch': 1,
                                'seq': 2, 'low': 122, 'high': 200, 'at': 121})
        run(self.db, 'source', {'event_id': 'w2', 'op': 'window-consensus',
                                'id': 'w2', 'node': 'node-a', 'at': 122,
                                'max_age': 200})
        rec = run(self.db, 'clock', {'event_id': 'recover',
                  'op': 'epoch-recover', 'id': 'r1', 'node': 'node-a',
                  'window': 'w2', 'reading': 123, 'max_age': 200})
        self.assertEqual(rec['decision'], 'recovered')
        # New generation, same nominal label B, different physical interval:
        # it must be booked separately, never substituted for the old B.
        b2 = claim(self.db, 'e2', 'B-later', 'al1', (106, 110),
                   [{'begin': 130, 'end': 134, 'offset_group': None}],
                   recorder='r1')
        self.assertEqual(b2['decision'], 'maintenance_claimed')
        self.assertEqual(b2['booked'], 4)
        intervals = rows(self.db,
                         'SELECT begin,end FROM maintenance_trajectories ORDER BY segment,idx')
        self.assertIn({'begin': 106, 'end': 110}, intervals)
        self.assertIn({'begin': 130, 'end': 134}, intervals)
        self.assertTrue(replay(str(self.path))['verified'])

    def test_corrections_are_traceable_and_never_rewrite_history(self):
        allow(self.db, 'al', 'al1', 'measured', 8)
        claim(self.db, 'e1', 'A', 'al1', (102, 106),
              [{'begin': 102, 'end': 106, 'offset_group': None}])
        claim(self.db, 'e2', 'B', 'al1', (106, 110), [
            {'begin': 104, 'end': 108, 'offset_group': 'g-b'},
            {'begin': 106, 'end': 110, 'offset_group': 'g-b'}])
        run(self.db, 'maintenance', {
            'event_id': 'jm', 'op': 'maintenance-joint-measure', 'id': 'jm1',
            'allowance': 'al1', 'segment': 'B', 'begin': 104, 'end': 108,
            'recorder_a': 'r1', 'recorder_b': 'r2', 'at': 112})
        original = one(self.db,
                       "SELECT ticks FROM maintenance_ledger "
                       "WHERE segment='B' AND kind='provisional'")
        self.assertEqual(original['ticks'], 4)
        # A later manual correction appends a negative row; the original
        # occupancy row stays untouched and the refund cap is enforced.
        ok = run(self.db, 'maintenance', {
            'event_id': 'corr1', 'op': 'maintenance-correction', 'id': 'corr1',
            'allowance': 'al1', 'segment': 'B', 'ticks': 1,
            'reason': 'recorder-redeposition', 'at': 120})
        self.assertEqual(ok['decision'], 'correction_posted')
        too_much = run(self.db, 'maintenance', {
            'event_id': 'corr2', 'op': 'maintenance-correction', 'id': 'corr2',
            'allowance': 'al1', 'segment': 'B', 'ticks': 4,
            'reason': 'overreach', 'at': 121})
        self.assertEqual(too_much['decision'], 'correction_denied')
        self.assertEqual(one(self.db,
                             "SELECT ticks FROM maintenance_ledger "
                             "WHERE segment='B' AND kind='provisional'")['ticks'], 4)
        kinds = [r['kind'] for r in rows(
            self.db, 'SELECT kind FROM maintenance_ledger ORDER BY at,id')]
        self.assertEqual(kinds.count('correction'), 2)  # joint refund + manual
        self.assertTrue(replay(str(self.path))['verified'])

    def test_joint_measure_propagates_known_offset_to_group_segments(self):
        allow(self.db, 'al', 'al1', 'measured', 20)
        # Two segments share one suspicious offset.  In the delta=0 world they
        # abut (union 8); in the delta=-2 world they overlap (union 6).
        claim(self.db, 'e1', 's1', 'al1', (10, 14),
              [{'begin': 10, 'end': 14, 'offset_group': None}])
        claim(self.db, 'e2', 's2', 'al1', (14, 18), [
            {'begin': 14, 'end': 18, 'offset_group': 'g1'},
            {'begin': 12, 'end': 16, 'offset_group': 'g1'}])
        self.assertEqual(run(self.db, 'maintenance', {
            'event_id': 'i0', 'op': 'maintenance-inspect',
            'allowance': 'al1'})['booked'], 8)
        jm = run(self.db, 'maintenance', {
            'event_id': 'jm', 'op': 'maintenance-joint-measure', 'id': 'j1',
            'allowance': 'al1', 'segment': 's2', 'begin': 12, 'end': 16, 'at': 30})
        self.assertEqual(jm['decision'], 'joint_measured')
        self.assertEqual(jm['correction'], 2)
        # The settled offset prunes the dead trajectory of the group partner.
        self.assertEqual(
            rows(self.db,
                 'SELECT begin,end FROM maintenance_trajectories WHERE segment=?',
                 ('s2',)), [{'begin': 12, 'end': 16}])
        self.assertEqual(
            run(self.db, 'maintenance', {'event_id': 'i1',
                'op': 'maintenance-inspect', 'allowance': 'al1'})['booked'], 6)
        self.assertTrue(replay(str(self.path))['verified'])

    def test_assured_contract_keeps_reserve_until_trust_root_replaced(self):
        allow(self.db, 'al', 'al2', 'assured', 8)
        claim(self.db, 'e1', 'A', 'al2', (102, 106),
              [{'begin': 102, 'end': 106, 'offset_group': None}])
        claim(self.db, 'e2', 'B', 'al2', (106, 110), [
            {'begin': 104, 'end': 108, 'offset_group': 'g-b'},
            {'begin': 106, 'end': 110, 'offset_group': 'g-b'}])
        run(self.db, 'maintenance', {
            'event_id': 'jm', 'op': 'maintenance-joint-measure', 'id': 'jm1',
            'allowance': 'al2', 'segment': 'B', 'begin': 104, 'end': 108,
            'recorder_a': 'r1', 'recorder_b': 'r2', 'at': 112})
        reserve = run(self.db, 'maintenance', {
            'event_id': 'carry', 'op': 'maintenance-carry', 'id': 'carry1',
            'allowance': 'al2', 'ticks': 2, 'at': 113})
        self.assertEqual(reserve['decision'], 'maintenance_reserved')
        bal = run(self.db, 'maintenance', {'event_id': 'insp',
                  'op': 'maintenance-inspect', 'allowance': 'al2'})
        self.assertEqual(bal['reserve_held'], 2)
        self.assertEqual(bal['carried_out'], 0)
        # Without a replacement trust root the liability cannot leave.
        no_evidence = run(self.db, 'maintenance', {
            'event_id': 'rel0', 'op': 'maintenance-reserve-release',
            'id': 'rel0', 'allowance': 'al2',
            'replacement_evidence': None, 'at': 114})
        self.assertEqual(no_evidence['decision'], 'reserve_release_denied')
        released = run(self.db, 'maintenance', {
            'event_id': 'rel1', 'op': 'maintenance-reserve-release',
            'id': 'rel1', 'allowance': 'al2',
            'replacement_evidence': 'backup-deposition-7', 'at': 115})
        self.assertEqual(released['decision'], 'maintenance_carried')
        self.assertEqual(released['ticks'], 2)
        after = run(self.db, 'maintenance', {'event_id': 'insp2',
                     'op': 'maintenance-inspect', 'allowance': 'al2'})
        self.assertEqual(after['reserve_held'], 0)
        self.assertEqual(after['carried_out'], 2)
        self.assertTrue(replay(str(self.path))['verified'])

    def test_ungrouped_trajectories_are_mutually_exclusive_worlds(self):
        allow(self.db, 'al', 'al1', 'measured', 8)
        # Two segments whose candidate intervals overlap only on some worlds.
        # Each candidate is an exclusive physical placement, so the worst-case
        # union must enumerate them separately rather than union one segment's
        # own candidates into a single world.
        claim(self.db, 'e1', 's1', 'al1', (10, 14), [
            {'begin': 10, 'end': 14, 'offset_group': None},
            {'begin': 12, 'end': 16, 'offset_group': None}])
        claim(self.db, 'e2', 's2', 'al1', (20, 24), [
            {'begin': 20, 'end': 24, 'offset_group': None},
            {'begin': 18, 'end': 22, 'offset_group': None}])
        bal = run(self.db, 'maintenance', {'event_id': 'i',
                  'op': 'maintenance-inspect', 'allowance': 'al1'})
        self.assertEqual(bal['booked'], 8)
        self.assertEqual(bal['spendable'], 0)
        # No room for even one more tick on the worst legal world.
        extra = claim(self.db, 'e3', 's3', 'al1', (40, 41),
                      [{'begin': 40, 'end': 41, 'offset_group': None}])
        self.assertEqual(extra['decision'], 'maintenance_quota_exhausted')
        self.assertTrue(replay(str(self.path))['verified'])

    def test_scope_is_single_node_with_bounded_integer_offsets(self):
        # A second node gets its own isolated allowance and segments.
        run(self.db, 'source', {'event_id': 'w3', 'op': 'window-consensus',
                                'id': 'w3', 'node': 'node-b', 'at': 100,
                                'max_age': 200})
        run(self.db, 'clock', {'event_id': 'c3', 'op': 'node-register',
                               'id': 'node-b', 'uid': 'nuid-b', 'tolerance': 5})
        run(self.db, 'clock', {'event_id': 'c4', 'op': 'drift-evaluate',
                               'id': 'd3', 'node': 'node-b', 'window': 'w3',
                               'reading': 102})
        allow(self.db, 'al-a', 'al-a', 'measured', 8, node='node-a')
        allow(self.db, 'al-b', 'al-b', 'measured', 8, node='node-b')
        claim(self.db, 'ea', 'seg-a', 'al-a', (102, 106),
              [{'begin': 102, 'end': 106, 'offset_group': None}])
        cross = claim(self.db, 'ebad', 'seg-b', 'al-b', (102, 106),
                      [{'begin': 102, 'end': 106, 'offset_group': None}],
                      node='node-a')
        self.assertEqual(cross['decision'], 'maintenance_wrong_node')
        own = claim(self.db, 'eb', 'seg-b', 'al-b', (102, 106),
                    [{'begin': 102, 'end': 106, 'offset_group': None}],
                    node='node-b')
        self.assertEqual(own['decision'], 'maintenance_claimed')
        for aid in ('al-a', 'al-b'):
            bal = run(self.db, 'maintenance', {'event_id': 'insp-' + aid,
                      'op': 'maintenance-inspect', 'allowance': aid})
            self.assertEqual(bal['booked'], 4)
        self.assertTrue(replay(str(self.path))['verified'])


if __name__ == '__main__':
    unittest.main()
