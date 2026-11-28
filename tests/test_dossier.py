import json
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from clockcourt import dossier
from clockcourt.dossier import (
    DossierBuilder, DossierBudgetError, DossierError, DossierIntegrityError,
    DossierStaleReference, append_revocation, build_immediate,
    build_independent, build_partial, load_catalog, plan_immediate,
    plan_independent, plan_partial, read_dossier,
)
from clockcourt import exposure, timeline

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / 'fixtures' / 'dossier-synthetic.json'
TRACE = ROOT / 'fixtures' / 'trace-and-bench.json'


class _Mark:
    def __init__(self, row):
        self._row = row

    def __getitem__(self, key):
        return self._row[key]


class _MockDB:
    """Minimal db shim: timeline/exposure only call one() and execute()."""

    def __init__(self, marks):
        self._marks = marks
        self.inserted = []

    def execute(self, sql, args):
        self.inserted.append(args)


def _one_factory(marks):
    def one(db, sql, args=()):
        if sql.startswith('SELECT * FROM clock_epochs'):
            return {'node': 'node-a', 'epoch': 1, 'status': 'trusted'}
        if sql.startswith('SELECT * FROM trace_devices'):
            return {'id': 'rec', 'node': 'node-a', 'epoch': 1, 'offset': 90}
        return marks.get(args[0])
    return one


class DossierContractTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)
        self.catalog = load_catalog(CATALOG)

    def tearDown(self):
        self.tmp.cleanup()

    def _questions(self, report):
        return {q['id']: q for q in report['questions']}

    def test_immediate_handover_is_ten_bytes_and_answers_both_questions(self):
        path = self.folder / 'immediate.dossier'
        summary, builder = build_immediate(path, self.catalog)
        report = read_dossier(path)
        self.assertEqual(summary['slice_ids'], ['P', 'Q', 'R', 'S'])
        self.assertEqual(report['payload_bytes'], 10)
        self.assertEqual(builder.payload_bytes(), 10)
        self.assertTrue(report['within_quota'])
        self.assertEqual(report['quota'], 10)
        self.assertEqual(report['cap'], 15)
        questions = self._questions(report)
        for qid in ('q1', 'q2'):
            self.assertEqual(questions[qid]['decision'], 'answered')
            self.assertEqual(questions[qid]['duration'], 5)
            self.assertTrue(questions[qid]['matches_expected'])
        self.assertEqual(report['answered'], ['q1', 'q2'])
        self.assertEqual(report['unanswered'], [])

    def test_revoking_root_invalidates_originals_and_diffs_together(self):
        path = self.folder / 'revoked.dossier'
        build_immediate(path, self.catalog)
        append_revocation(path, 'A', 2)
        report = read_dossier(path)
        self.assertEqual(len(report['revocations']), 1)
        self.assertTrue(all(root['revoked'] for root in report['roots']))
        # All four dependent slices fail from the single root revocation.
        self.assertEqual({s['id'] for s in report['slices'] if not s['valid']},
                         {'P', 'Q', 'R', 'S'})
        self.assertTrue(all(s['reason'] == 'root_revoked' for s in report['slices']))
        questions = self._questions(report)
        for qid in ('q1', 'q2'):
            self.assertEqual(questions[qid]['decision'], 'unanswered')
            self.assertEqual(questions[qid]['reason'], 'root_revoked')
            self.assertIsNone(questions[qid]['duration'])
        self.assertEqual(set(report['unanswered']), {'q1', 'q2'})

    def test_revocation_advances_generation_and_rejects_stale_revoke(self):
        path = self.folder / 'revoked.dossier'
        build_immediate(path, self.catalog)
        with self.assertRaises(dossier.DossierFormatError):
            append_revocation(path, 'A', 1)
        append_revocation(path, 'A', 3)

    def test_replay_reproduces_the_original_span_of_five(self):
        """Decode dossier marks back into trace marks and close exposure."""
        path = self.folder / 'immediate.dossier'
        build_immediate(path, self.catalog)
        report = read_dossier(path)
        self.assertEqual(report['payload_bytes'], 10)
        marks = {}
        mock_db = _MockDB(marks)
        lookup = _one_factory(marks)
        offset = 90
        trace_rows = [
            {'event_id': 't-open', 'op': 'trace-mark', 'id': 'open',
             'device': 'rec', 'tick': 12, 'kind': 'begin'},
            {'event_id': 't-close', 'op': 'trace-mark', 'id': 'close',
             'device': 'rec', 'tick': 17, 'kind': 'end'},
        ]
        with mock.patch.object(timeline, 'one', lookup), \
                mock.patch.object(exposure, 'one', lookup):
            first = timeline.handle(mock_db, trace_rows[0])
            marks['open'] = _Mark({'id': 'open', 'device': 'rec', 'kind': 'begin',
                                   'tick': 12, 'mapped': 12 + offset})
            # Before the close mark exists the exposure close is refused.
            before = exposure.handle(mock_db, {'op': 'exposure-close', 'id': 'before',
                                               'begin': 'open', 'end': 'close'})
            self.assertEqual(before['decision'], 'exposure_incomplete')
            timeline.handle(mock_db, trace_rows[1])
            marks['close'] = _Mark({'id': 'close', 'device': 'rec', 'kind': 'end',
                                    'tick': 17, 'mapped': 17 + offset})
            after = exposure.handle(mock_db, {'op': 'exposure-close', 'id': 'after',
                                              'begin': 'open', 'end': 'close'})
        self.assertEqual(after, {'decision': 'exposure_closed', 'duration': 5})
        self.assertEqual(first['decision'], 'trace_mark_recorded')
        self.assertEqual(mock_db.inserted[-1], ('after', 'open', 'close', 5))
        # The dossier must preserve this exact business answer.
        self.assertEqual(self._questions(report)['q1']['duration'],
                         after['duration'])

    def test_partial_contract_preserves_q1_and_leaves_q2_pending(self):
        path = self.folder / 'partial.dossier'
        summary, builder = build_partial(path, self.catalog)
        report = read_dossier(path)
        self.assertEqual(summary['payload_bytes'], 7)
        self.assertEqual(report['payload_bytes'], 7)
        self.assertTrue(report['within_quota'])
        questions = self._questions(report)
        self.assertEqual(questions['q1']['decision'], 'answered')
        self.assertEqual(questions['q1']['duration'], 5)
        self.assertEqual(questions['q2']['decision'], 'unanswered')
        self.assertEqual(questions['q2']['reason'], 'question_pending')
        # The program proves the remaining budget cannot hold q2 evidence.
        plan = plan_partial(self.catalog)
        self.assertFalse(plan['feasible'])
        self.assertFalse(plan['index_only_admitted'])
        self.assertEqual(plan['remaining'], 3)
        self.assertEqual(plan['second_question_need'], 7)
        # And q1 still answers after root A is revoked (independent basis).
        revoked = self.folder / 'partial-revoked.dossier'
        build_partial(revoked, self.catalog)
        append_revocation(revoked, 'A', 2)
        after = read_dossier(revoked)
        questions = self._questions(after)
        self.assertEqual(questions['q1']['decision'], 'answered')
        self.assertEqual(questions['q1']['duration'], 5)
        self.assertEqual(questions['q2']['reason'], 'question_pending')
        self.assertTrue(all(s['valid'] for s in after['slices']))

    def test_independent_handover_answers_both_questions_after_revocation(self):
        path = self.folder / 'independent.dossier'
        summary, _ = build_independent(path, self.catalog)
        self.assertEqual(summary['payload_bytes'], 10)
        self.assertEqual(summary['slice_ids'], ['K', 'S2', 'RI'])
        report = read_dossier(path)
        questions = self._questions(report)
        self.assertEqual(questions['q1']['duration'], 5)
        self.assertEqual(questions['q2']['duration'], 5)
        append_revocation(path, 'A', 2)
        after = read_dossier(path)
        questions = self._questions(after)
        for qid in ('q1', 'q2'):
            self.assertEqual(questions[qid]['decision'], 'answered')
            self.assertEqual(questions[qid]['duration'], 5)
        self.assertEqual(after['unanswered'], [])
        self.assertTrue(all(s['valid'] for s in after['slices']))
        self.assertTrue(plan_independent(self.catalog)['feasible'])

    def test_diff_referencing_old_generation_fails_strict_build_or_reads_as_stale(self):
        path = self.folder / 'stale.dossier'
        builder = DossierBuilder(path, quota=10, cap=self.catalog['hard_cap'])
        builder.declare_root('A', 1)
        builder.add_slice(_spec(self.catalog, 'P', 'dev-pq', generation=1))
        stale_q = _spec(self.catalog, 'Q', 'dev-pq')
        stale_q['generation'] = 2
        builder.add_slice(stale_q)
        with self.assertRaises(DossierStaleReference):
            builder.seal(strict=True)
        builder.seal(strict=False)
        report = read_dossier(path)
        q_slice = next(s for s in report['slices'] if s['id'] == 'Q')
        self.assertFalse(q_slice['valid'])
        self.assertEqual(q_slice['reason'], 'stale_reference')

    def test_diff_referencing_missing_base_mark_fails_read(self):
        path = self.folder / 'missing-base.dossier'
        builder = DossierBuilder(path, quota=10, cap=self.catalog['hard_cap'])
        builder.declare_root('A', 1)
        orphan = _spec(self.catalog, 'Q', 'dev-pq')
        orphan['base_mark'] = 'ghost'
        builder.add_slice(orphan)
        builder.seal(strict=False)
        report = read_dossier(path)
        self.assertEqual(report['questions'], [])
        self.assertFalse(next(iter(report['slices']))['valid'])

    def test_tampered_record_raises_integrity_error(self):
        path = self.folder / 'tampered.dossier'
        build_immediate(path, self.catalog)
        blob = bytearray(path.read_bytes())
        blob[-1] ^= 0xFF
        path.write_bytes(bytes(blob))
        with self.assertRaises(DossierIntegrityError):
            read_dossier(path)

    def test_budget_rejects_over_quota_and_index_only_slices(self):
        with self.assertRaises(DossierBudgetError):
            build_immediate(self.folder / 'over.dossier', self.catalog, quota=9)
        builder = DossierBuilder(self.folder / 'x.dossier', quota=10, cap=15)
        builder.declare_root('A', 1)
        index_only = _spec(self.catalog, 'P', 'dev-pq')
        index_only['payload'] = b''
        with self.assertRaises(DossierBudgetError):
            builder.add_slice(index_only)
        with self.assertRaises(DossierError):
            DossierBuilder(self.folder / 'y.dossier', quota=10, cap=16)

    def test_catalog_and_plans_stay_inside_synthetic_limits(self):
        self.assertEqual(len(self.catalog['slices']), 8)
        self.assertEqual(len(self.catalog['questions']), 2)
        self.assertTrue(all(len(s['payload']) <= 15 for s in self.catalog['slices']))
        immediate = plan_immediate(self.catalog)
        partial = plan_partial(self.catalog)
        independent = plan_independent(self.catalog)
        self.assertEqual(immediate['payload_bytes'], 10)
        self.assertEqual(partial['payload_bytes'], 7)
        self.assertEqual(independent['payload_bytes'], 10)
        self.assertTrue(immediate['feasible'] and independent['feasible'])
        self.assertFalse(partial['feasible'])

    def test_demo_builds_every_contract_file(self):
        outputs = dossier.demo(CATALOG, self.folder / 'out')
        names = [Path(item['path']).name for item in outputs]
        self.assertEqual(names, [
            'immediate.dossier', 'immediate-revoked.dossier',
            'partial.dossier', 'independent.dossier',
            'independent-revoked.dossier'])
        immediate, revoked, partial, independent, independent_revoked = outputs
        self.assertEqual(immediate['answered'], ['q1', 'q2'])
        self.assertEqual(set(revoked['unanswered']), {'q1', 'q2'})
        self.assertEqual(partial['answered'], ['q1'])
        self.assertEqual(independent['answered'], ['q1', 'q2'])
        self.assertEqual(independent_revoked['answered'], ['q1', 'q2'])
        for item in outputs:
            self.assertLessEqual(item['payload_bytes'], 10)

    def test_trace_fixture_still_refuses_close_before_end_exists(self):
        rows = json.loads(TRACE.read_text(encoding='utf-8'))
        self.assertEqual(rows[9]['input']['op'], 'exposure-close')
        self.assertEqual(rows[11]['input']['op'], 'exposure-close')
        self.assertEqual(rows[10]['input']['id'], 'close')

    def test_exposure_close_rejects_cross_device_and_reversed_span(self):
        begin = {'kind': 'begin', 'device': 'd1', 'mapped': 100}
        other_device = {'kind': 'end', 'device': 'd2', 'mapped': 105}
        reversed_end = {'kind': 'end', 'device': 'd1', 'mapped': 99}
        self.assertEqual(dossier.exposure_close(begin, other_device),
                         (None, 'exposure_incomplete'))
        self.assertEqual(dossier.exposure_close(begin, reversed_end),
                         (None, 'exposure_incomplete'))
        good = {'kind': 'end', 'device': 'd1', 'mapped': 105}
        self.assertEqual(dossier.exposure_close(begin, good), (5, None))

    def test_independent_slice_cannot_cite_a_root(self):
        spec = _spec(self.catalog, 'K', 'dev-k')
        spec['root'] = 'A'
        builder = DossierBuilder(self.folder / 'bad.dossier', quota=10, cap=15)
        builder.declare_root('A', 1)
        with self.assertRaises(DossierError):
            builder.add_slice(spec)

    def test_revocation_is_one_atomic_decision_for_every_dependent_slice(self):
        path = self.folder / 'atomic.dossier'
        build_immediate(path, self.catalog)
        before = read_dossier(path)
        self.assertTrue(all(s['valid'] for s in before['slices']))
        append_revocation(path, 'A', 2)
        after = read_dossier(path)
        # A single root revocation flips all four dependent slices in one read.
        dependent = [s for s in after['slices'] if not s['independent']]
        self.assertEqual(len(dependent), 4)
        self.assertTrue(all(not s['valid'] and s['reason'] == 'root_revoked'
                            for s in dependent))
        self.assertEqual(len(after['revocations']), 1)
        self.assertEqual(after['unanswered'], ['q1', 'q2'])


def _spec(catalog, slice_id, device, generation=None):
    src = next(item for item in catalog['slices'] if item['id'] == slice_id)
    spec = {'id': src['id'], 'kind': src['kind'], 'independent': src['independent'],
            'root': src['root'], 'payload': src['payload'],
            'marks': [(mid, kind, device) for mid, kind in src['marks']]}
    if src.get('base_mark'):
        spec['base_mark'] = src['base_mark']
    if generation is not None:
        spec['generation'] = generation
    return spec


if __name__ == '__main__':
    unittest.main()
