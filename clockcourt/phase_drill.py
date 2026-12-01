"""Local-only orchestration for the dual-clock phase alignment drill.

The runner is the *control loop* around :mod:`clockcourt.phasectl` and the
:class:`clockcourt.phase_actuator.PhaseActuator` fixture:

1. open a run under a signed contract and (optionally) bootstrap real
   source/clock evidence so node permission is read from ``clock_epochs``;
2. ask the planner for an evidence-annotated suffix from the actuator's real
   phases;
3. execute only the first action, then re-plan after confirmation;
4. on a lost/unreachable receipt, read back the actuator timing ledger and
   reconcile before any retry; an unresolvable ambiguity blocks the drill;
5. on a node generation fence, reject the stale operator session, recover the
   node evidence through the clock court and hand the persisted phases to the
   new operator;
6. close with landing verification and a budget/goal finish check.

``fixtures/phase-drills.json`` is the declarative actuator fixture catalog;
``python -B -m clockcourt phase-drill --fixture fixtures/phase-drills.json
--db phase-drill.sqlite`` runs every disk and prints the full evidence report.
"""
import argparse
import json
import sys
from pathlib import Path

from .store import connect, run, one, rows
from .phasectl import (collect_run_report, console_snapshot, UNRESOLVED_DECISIONS)

DEFAULT_FIXTURE = Path(__file__).resolve().parents[1] / 'fixtures' / 'phase-drills.json'


class DrillRunner:
    def __init__(self, db):
        self.db = db
        self._ev = 0          # fallback counter for ad-hoc calls without a stable id
        self._plan_seq = {}   # per-run planning call sequence

    # -- event plumbing ----------------------------------------------------
    def _eid(self, run, tag):
        self._ev += 1
        return f'ev-{run}-{tag}-{self._ev:04d}'

    def call_phasectl(self, payload, event_id=None):
        payload = dict(payload)
        if event_id is not None:
            payload['event_id'] = event_id
        else:
            payload.setdefault('event_id', self._eid(payload.get('run', 'run'), payload.get('op', 'op')))
        return run(self.db, 'phasectl', payload)

    def call_evidence(self, command, payload, run_id, tag=None):
        payload = dict(payload)
        payload.setdefault('event_id', f'ev-{run_id}-{tag}' if tag else self._eid(run_id, command))
        return run(self.db, command, payload)

    # -- node evidence bootstrap / recovery (real clockcourt tables) --------
    def bootstrap_nodes(self, sc):
        run = sc['run']
        nodes = []
        for c in sc['clocks']:
            if c.get('node') and c['node'] not in nodes:
                nodes.append(c['node'])
        if not nodes:
            return []
        trace = []
        s1, s2 = f'{run}-src1', f'{run}-src2'
        trace.append(self.call_evidence('source', {'op': 'source-register', 'id': s1, 'epoch': 1}, run, 'boot-src1-reg'))
        trace.append(self.call_evidence('source', {'op': 'source-register', 'id': s2, 'epoch': 1}, run, 'boot-src2-reg'))
        trace.append(self.call_evidence('source', {
            'op': 'sample-record', 'id': f'{run}-sam1', 'source': s1, 'epoch': 1,
            'seq': 1, 'low': 100, 'high': 120, 'at': 100}, run, 'boot-sam1'))
        trace.append(self.call_evidence('source', {
            'op': 'sample-record', 'id': f'{run}-sbm1', 'source': s2, 'epoch': 1,
            'seq': 1, 'low': 100, 'high': 120, 'at': 100}, run, 'boot-sbm1'))
        for node in nodes:
            w = f'{run}-w-{node}'
            trace.append(self.call_evidence('source', {
                'op': 'window-consensus', 'id': w, 'node': node, 'at': 100, 'max_age': 5},
                run, f'boot-w-{node}'))
            trace.append(self.call_evidence('clock', {
                'op': 'node-register', 'id': node, 'uid': f'{node}-uid', 'tolerance': 1},
                run, f'boot-reg-{node}'))
            trace.append(self.call_evidence('clock', {
                'op': 'drift-evaluate', 'id': f'{run}-d-{node}', 'node': node,
                'window': w, 'reading': 102}, run, f'boot-drift-{node}'))
        return trace

    def recover_node(self, run, node):
        s1, s2 = f'{run}-src1', f'{run}-src2'
        self.call_evidence('source', {
            'op': 'sample-record', 'id': f'{run}-sam2', 'source': s1, 'epoch': 1,
            'seq': 2, 'low': 106, 'high': 109, 'at': 106}, run, f'rec-sam2-{node}')
        self.call_evidence('source', {
            'op': 'sample-record', 'id': f'{run}-sbm2', 'source': s2, 'epoch': 1,
            'seq': 2, 'low': 107, 'high': 110, 'at': 106}, run, f'rec-sbm2-{node}')
        w2 = f'{run}-w2-{node}'
        self.call_evidence('source', {
            'op': 'window-consensus', 'id': w2, 'node': node, 'at': 106, 'max_age': 5},
            run, f'rec-w2-{node}')
        return self.call_evidence('clock', {
            'op': 'epoch-recover', 'id': f'{run}-recover-{node}', 'node': node,
            'window': w2, 'reading': 108, 'max_age': 5}, run, f'rec-recover-{node}')

    # -- state helpers ------------------------------------------------------
    def _goal_reached(self, run):
        contract = one(self.db, "SELECT * FROM phase_contracts WHERE run=? AND id='contract'", (run,))
        clocks = rows(self.db, 'SELECT * FROM phase_clocks WHERE run=?', (run,))
        devs = {d['device']: d for d in rows(self.db, 'SELECT * FROM pa_devices WHERE run=?', (run,))}
        if not contract or not clocks or len(devs) != len(clocks):
            return False
        return (all(devs[c['device']]['real_phase'] == c['target'] for c in clocks)
                and all(d['supply'] == 'serving' for d in devs.values()))

    def _next_move_id(self, run, device):
        n = one(self.db,
                "SELECT COUNT(*) n FROM phase_actions WHERE run=? AND kind='move' AND device=?",
                (run, device))['n'] + 1
        return f'{run}-{device}-m{n}'

    def _recover_unknown(self, run, aid, device, allow_attach):
        rb = self.call_phasectl({'op': 'phase-readback', 'run': run, 'device': device},
                                event_id=f'ev-{run}-rb-{aid}')
        attached = None
        if rb.get('decision') == 'phase_actuator_offline' and allow_attach:
            attached = self.call_phasectl({'op': 'phase-attach', 'run': run, 'device': device},
                                          event_id=f'ev-{run}-attach-{device}-{aid}')
            rb = self.call_phasectl({'op': 'phase-readback', 'run': run, 'device': device},
                                    event_id=f'ev-{run}-rb2-{aid}')
        rec = self.call_phasectl({'op': 'phase-reconcile', 'run': run, 'action_id': aid},
                                 event_id=f'ev-{run}-recon-{aid}')
        return {'readback': rb, 'attach': attached, 'reconcile': rec}

    def _recover_generation(self, sc, run, device, trace):
        # The old operator session (epoch 1) must be refused new actions.
        probe_aid = f'{run}-oldprobe-{device}'
        probe = self.call_phasectl({
            'op': 'phase-move', 'run': run, 'action_id': probe_aid,
            'device': device, 'step': 1, 'session_epoch': 1},
            event_id=f'ev-{probe_aid}')
        trace.append({'step': 'stale-operator-probe', 'decision': probe.get('decision')})
        recovery = None
        if sc.get('generation_recovery'):
            node = next(c['node'] for c in sc['clocks'] if c['device'] == device)
            recovery = self.recover_node(run, node)
            trace.append({'step': 'node-epoch-recover', 'decision': recovery.get('decision')})
        handover_aid = f'{run}-handover-{device}'
        handover = self.call_phasectl({
            'op': 'phase-handover', 'run': run, 'action_id': handover_aid,
            'device': device}, event_id=f'ev-{handover_aid}')
        trace.append({'step': 'operator-handover', 'decision': handover.get('decision')})
        return handover

    # -- main closed loop ---------------------------------------------------
    def drive(self, sc, run, faults=None):
        """Plan-from-truth / execute-one / confirm loop for one run."""
        faults = faults or {}
        trace = []
        budget = int(sc['contract'].get('max_actions', 12))
        plan_failure = None
        for _ in range(budget * 4 + 12):
            if self._goal_reached(run):
                return 'goal', trace, None
            plan_n = self._plan_seq.get(run, 0) + 1
            self._plan_seq[run] = plan_n
            plan = self.call_phasectl({
                'op': 'phase-plan', 'run': run,
                'prefer': sc.get('plan_prefer', 'small_steps')},
                event_id=f'ev-{run}-plan-{plan_n}')
            trace.append({'step': 'plan', 'decision': plan['decision'],
                          'plan_id': plan.get('plan_id')})
            if plan['decision'] == 'plan_infeasible':
                return 'infeasible', trace, plan.get('reason')
            step = plan['steps'][0]
            kind = step['kind']
            if kind == 'stop':
                aid = f'{run}-stop-{step["device"]}'
                r = self.call_phasectl({
                    'op': 'phase-supply-stop', 'run': run,
                    'action_id': aid, 'device': step['device']},
                    event_id=f'ev-{aid}')
            elif kind == 'resume':
                verify = self.call_phasectl({'op': 'phase-verify', 'run': run},
                                            event_id=f'ev-{run}-verify-preresume-{step["device"]}')
                trace.append({'step': 'pre-resume-verify', 'decision': verify['decision']})
                if verify['decision'] != 'landings_verified':
                    return 'unsafe_resume_blocked', trace, verify
                aid = f'{run}-resume-{step["device"]}'
                r = self.call_phasectl({
                    'op': 'phase-supply-resume', 'run': run,
                    'action_id': aid, 'device': step['device']},
                    event_id=f'ev-{aid}')
            else:
                device = step['device']
                issued = one(self.db,
                             "SELECT COUNT(*) n FROM phase_actions WHERE run=? AND kind='move' AND device=?",
                             (run, device))['n'] + 1
                aid = self._next_move_id(run, device)
                fault = faults.get(f'{device}:{issued}')
                r = self.call_phasectl({
                    'op': 'phase-move', 'run': run, 'action_id': aid,
                    'device': device, 'step': step['step'], 'fault': fault},
                    event_id=f'ev-{aid}')
            trace.append({'step': kind, 'action_id': aid, 'device': step.get('device'),
                          'decision': r.get('decision'),
                          'diff_after': r.get('diff_after'),
                          'from_phase': r.get('from_phase'), 'to_phase': r.get('to_phase')})
            decision = r.get('decision')
            if decision in UNRESOLVED_DECISIONS:
                rec = self._recover_unknown(run, aid, step['device'],
                                            sc.get('allow_reconnect', True))
                trace.append({'step': 'reconcile',
                              'decision': rec['reconcile'].get('decision'),
                              'finding': rec['reconcile'].get('finding')})
                if rec['reconcile'].get('decision') == 'reconcile_indistinguishable':
                    return 'blocked_ambiguous', trace, rec
            elif decision == 'move_denied_node_generation':
                ho = self._recover_generation(sc, run, step['device'], trace)
                if ho.get('decision') != 'phase_handed_over':
                    return 'generation_recovery_failed', trace, ho
            elif decision and decision.startswith('move_denied_'):
                return 'step_denied', trace, r
        return 'budget_exhausted', trace, None

    def close_run(self, run):
        verify = self.call_phasectl({'op': 'phase-verify', 'run': run},
                                    event_id=f'ev-{run}-verify-final')
        finish = self.call_phasectl({'op': 'phase-drill-finish', 'run': run},
                                     event_id=f'ev-{run}-finish')
        return verify, finish

    def complete_run(self, run, prefer='small_steps'):
        """Resume a run after out-of-band recovery (tests / manual recovery)."""
        contract = dict(one(self.db, "SELECT * FROM phase_contracts WHERE run=? AND id='contract'", (run,)))
        sc = {'run': run, 'contract': contract, 'plan_prefer': prefer}
        status, trace, detail = self.drive(sc, run)
        verify, finish = self.close_run(run)
        return {'status': status, 'trace': trace, 'verify': verify, 'finish': finish,
                'evidence': collect_run_report(self.db, run)}

    # -- generic catalog scenario ------------------------------------------
    def run_scenario(self, sc):
        run = sc['run']
        opened = self.call_phasectl({'op': 'phase-drill-open', 'run': run,
                                     'contract': sc['contract'], 'clocks': sc['clocks']},
                                    event_id=f'ev-{run}-open')
        bootstrap = self.bootstrap_nodes(sc) if sc.get('bootstrap_nodes') else []
        status, trace, detail = self.drive(sc, run, faults=sc.get('faults'))
        verify = finish = None
        if status not in ('infeasible', 'blocked_ambiguous', 'unsafe_resume_blocked',
                          'generation_recovery_failed', 'step_denied', 'budget_exhausted'):
            verify, finish = self.close_run(run)
            status = 'completed' if finish and finish.get('decision') == 'phase_drill_completed' else 'incomplete'
        report = {
            'scenario': sc['id'], 'title': sc.get('title'), 'run': run,
            'opened': opened.get('decision'), 'bootstrap_events': len(bootstrap),
            'status': status, 'trace': trace, 'block_detail': detail if status != 'goal' else None,
            'verify': verify, 'finish': finish,
            'console': console_snapshot(self.db, run),
            'evidence': collect_run_report(self.db, run),
        }
        report['checks'] = evaluate_expect(sc.get('expect', {}), report)
        return report

    # -- headline lost-ack twin disk drill ---------------------------------
    def run_twin(self, sc):
        """Two disks with identical console state but different actuator truth.

        Disk ``lost``: A's +1 is persisted but its receipt is lost.
        Disk ``unmoved``: A's actuator is offline and keeps A unmoved.
        The opening script (A +1, then B +1) is identical; only the actuator
        fixture profile differs.  Recovery is driven by readback truth.
        """
        disks = {}
        for disk, profile in (('lost', sc['twin']['lost']), ('unmoved', sc['twin']['unmoved'])):
            run = f"{sc['run']}-{disk}"
            self.call_phasectl({'op': 'phase-drill-open', 'run': run,
                               'contract': sc['contract'], 'clocks': sc['clocks']},
                              event_id=f'ev-{run}-open')
            if profile.get('a1_link_down'):
                self.call_phasectl({'op': 'phase-link-set', 'run': run, 'device': 'A',
                                    'link': 'down', 'reason': 'offline actuator fixture'},
                                   event_id=f'ev-{run}-link-down-A')
            a1 = self.call_phasectl({'op': 'phase-move', 'run': run, 'action_id': 'a1',
                                     'device': 'A', 'step': 1,
                                     'fault': profile.get('a1_fault')},
                                    event_id=f'ev-{run}-move-a1')
            snap_after_a1 = console_snapshot(self.db, run)
            b1 = self.call_phasectl({'op': 'phase-move', 'run': run, 'action_id': 'b1',
                                     'device': 'B', 'step': 1},
                                    event_id=f'ev-{run}-move-b1')
            snap_after_b1 = console_snapshot(self.db, run)
            rb = self.call_phasectl({'op': 'phase-readback', 'run': run, 'device': 'A'},
                                   event_id=f'ev-{run}-rb-a1')
            attach = None
            if rb.get('decision') == 'phase_actuator_offline':
                attach = self.call_phasectl({'op': 'phase-attach', 'run': run, 'device': 'A'},
                                            event_id=f'ev-{run}-attach-A')
                rb = self.call_phasectl({'op': 'phase-readback', 'run': run, 'device': 'A'},
                                        event_id=f'ev-{run}-rb-a1-after-attach')
            recon = self.call_phasectl({'op': 'phase-reconcile', 'run': run, 'action_id': 'a1'},
                                       event_id=f'ev-{run}-recon-a1')
            retry = self.call_phasectl({'op': 'phase-move', 'run': run, 'action_id': 'a1-retry',
                                       'device': 'A', 'step': 1, 'retry_of': 'a1'},
                                      event_id=f'ev-{run}-move-a1-retry')
            tail_sc = {'run': run, 'contract': sc['contract'],
                       'plan_prefer': sc.get('plan_prefer', 'small_steps')}
            tail_status, tail_trace, _ = self.drive(tail_sc, run)
            verify, finish = self.close_run(run)
            disks[disk] = {
                'profile': profile, 'a1_decision': a1.get('decision'),
                'b1_decision': b1.get('decision'),
                'readback': rb, 'attach': attach.get('decision') if attach else None,
                'reconcile': recon.get('decision'), 'retry_decision': retry.get('decision'),
                'retry_endpoints': {'from': retry.get('from_phase'), 'to': retry.get('to_phase')},
                'snap_after_a1': snap_after_a1, 'snap_after_b1': snap_after_b1,
                'tail_status': tail_status,
                'verify': verify, 'finish': finish,
                'console_final': console_snapshot(self.db, run),
                'evidence': collect_run_report(self.db, run),
            }
        console_equal = (disks['lost']['snap_after_a1'] == disks['unmoved']['snap_after_a1']
                         and disks['lost']['snap_after_b1'] == disks['unmoved']['snap_after_b1'])
        both_completed = all(d['finish'] and d['finish'].get('decision') == 'phase_drill_completed'
                             for d in disks.values())
        report = {'scenario': sc['id'], 'title': sc.get('title'), 'run': sc['run'],
                  'driver': 'lost_ack_twin', 'status': 'completed' if console_equal and both_completed
                  else 'failed', 'console_equal': console_equal, 'disks': disks}
        report['checks'] = [
            {'name': 'console_state_identical', 'ok': console_equal,
             'detail': 'two management consoles show identical confirmed phases/pending actions'},
            {'name': 'both_disks_reach_target', 'ok': both_completed,
             'detail': 'lost-ack and unmoved disks both finish at (2,2) with safe steps'},
            {'name': 'lost_disk_keeps_persisted_a1',
             'ok': any(m['move_id'] == 'a1' and m['to_phase'] == 1
                       for m in disks['lost']['evidence']['actuator']['moves']),
             'detail': 'actuator timing retains the actually arrived A +1'},
            {'name': 'unmoved_disk_has_no_a1_move',
             'ok': not any(m['move_id'] == 'a1'
                           for m in disks['unmoved']['evidence']['actuator']['moves']),
             'detail': 'offline actuator fixture never persisted A +1'},
        ]
        return report

    # -- catalog -----------------------------------------------------------
    def run_catalog(self, catalog):
        reports = []
        for sc in catalog['scenarios']:
            if sc.get('driver') == 'lost_ack_twin':
                reports.append(self.run_twin(sc))
            else:
                reports.append(self.run_scenario(sc))
        return {'catalog': catalog.get('catalog', 'phase-drills'),
                'max_clocks': catalog.get('max_clocks', 2),
                'max_actions': catalog.get('max_actions', 12), 'reports': reports}


# ---------------------------------------------------------------------------
# Expectation evaluation (shared by CLI and regression)
# ---------------------------------------------------------------------------
def evaluate_expect(expect, report):
    checks = []

    def check(name, ok, detail=''):
        checks.append({'name': name, 'ok': bool(ok), 'detail': detail})

    if 'status' in expect:
        check('status', report.get('status') == expect['status'],
              f"got {report.get('status')!r}, want {expect['status']!r}")
    ev = report.get('evidence') or {}
    moves = ev.get('actuator', {}).get('moves', [])
    if 'applied' in expect:
        actual = [{'device': m['device'], 'step': m['applied_delta'],
                   'from': m['from_phase'], 'to': m['to_phase']} for m in moves]
        check('applied_sequence', actual == expect['applied'],
              json.dumps(actual, ensure_ascii=False, sort_keys=True))
    if 'moves_count' in expect:
        check('moves_count', len(moves) == expect['moves_count'], f'got {len(moves)}')
    if 'stop_intervals' in expect:
        check('stop_interval_count', len(ev.get('stop_intervals', [])) == expect['stop_intervals'],
              f"got {len(ev.get('stop_intervals', []))}")
    if expect.get('stop_duration_min') is not None:
        durations = [i['duration'] or 0 for i in ev.get('stop_intervals', []) if i['status'] == 'closed']
        check('stop_duration_nonzero', any(d >= expect['stop_duration_min'] for d in durations),
              f'durations={durations}')
    if 'final' in expect:
        phases = {d['device']: d['real_phase'] for d in ev.get('actuator', {}).get('devices', [])}
        check('final_phases', phases == expect['final'], str(phases))
    if expect.get('max_action_diff') is not None:
        worst = max([a['diff_after'] or 0 for a in ev.get('actions', [])
                     if a['kind'] == 'move' and a['diff_after'] is not None] + [0])
        check('step_diff_cap', worst <= expect['max_action_diff'], f'worst_recorded_diff={worst}')
    if expect.get('actions_le'):
        count = len(ev.get('actions', []))
        check('action_budget', count <= expect['actions_le'], f'{count} action rows')
    if expect.get('has_denied_generation'):
        check('generation_denial_observed',
              any(a['decision'] == 'move_denied_node_generation' for a in ev.get('actions', [])))
    if expect.get('has_stale_denial'):
        check('stale_operator_denied',
              any(a['decision'] == 'move_denied_stale_operator' for a in ev.get('actions', [])))
    if expect.get('handovers') is not None:
        check('handover_count', len(ev.get('handovers', [])) >= expect['handovers'],
              f"handovers={len(ev.get('handovers', []))}")
    if expect.get('timeline_kinds'):
        kinds = {t['kind'] for t in ev.get('actuator', {}).get('timeline', [])}
        for kind in expect['timeline_kinds']:
            check(f'timeline:{kind}', kind in kinds, f'kinds={sorted(kinds)}')
    if expect.get('reason_contains'):
        reason = json.dumps(report.get('block_detail') or report.get('evidence', {}).get('plans', []),
                            ensure_ascii=False)
        check('infeasible_reason_explained', expect['reason_contains'] in reason, reason[:300])
    return checks


def run_catalog_file(fixture_path, db):
    catalog = json.loads(Path(fixture_path).read_text(encoding='utf-8'))
    return DrillRunner(db).run_catalog(catalog), catalog


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -B -m clockcourt phase-drill')
    parser.add_argument('--fixture', default=str(DEFAULT_FIXTURE))
    parser.add_argument('--db', default='phase-drill.sqlite')
    parser.add_argument('--scenario')
    args = parser.parse_args(argv)
    catalog = json.loads(Path(args.fixture).read_text(encoding='utf-8'))
    if args.scenario:
        catalog = {**catalog, 'scenarios': [s for s in catalog['scenarios']
                                            if s['id'] == args.scenario]}
    db = connect(args.db)
    try:
        report = DrillRunner(db).run_catalog(catalog)
    finally:
        db.close()
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    failed = [r['scenario'] for r in report['reports']
              if not all(c['ok'] for c in r.get('checks', []))]
    if failed:
        print(f'phase-drill expectation failures: {failed}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
