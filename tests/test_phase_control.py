"""Regression for the local-only dual-clock phase alignment control.

Covers the acceptance evidence called out in the drill spec:

* every step is gated on the real actuator landing and the online |diff| <= 1
  cap (final target values never substitute for step evidence);
* lost receipts are reconciled against the actuator timing ledger - an
  unacknowledged move is neither guessed done nor undone;
* the lost-ack baseline disk and the offline twin disk present identical
  management-console state but diverge in actuator truth;
* an unresolvable ambiguity blocks the next step, then recovery is stepwise
  and replayable;
* node generation changes fence the old operator and hand persisted phase
  changes to the new operator;
* the no-stop contract records empty stop intervals while the short-stop
  contract records one non-zero A supply-stop interval;
* the size-2-only online disk is reported infeasible with an explanation
  instead of an unexecutable plan;
* at most two clocks and twelve actions; every produced database replays.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from clockcourt.store import connect, run, replay, one, rows
from clockcourt.phase_drill import DrillRunner
from clockcourt.phasectl import check_step, verify_trajectory

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / 'fixtures' / 'phase-drills.json'
LINEAR = ROOT / 'fixtures' / 'phase-alignment.json'


def load_catalog():
    return json.loads(CATALOG.read_text(encoding='utf-8'))


def run_catalog_on(folder, name='phase.sqlite'):
    path = Path(folder) / name
    db = connect(str(path))
    runner = DrillRunner(db)
    report = runner.run_catalog(load_catalog())
    return path, db, runner, report


def by_id(report, scenario_id):
    return next(r for r in report['reports'] if r['scenario'] == scenario_id)


def trajectory_safety(moves, online=None):
    """Independently replay persisted actuator moves and check every landing.

    ``online`` names the devices still serving during the moves; under the
    short-stop contract the stopped clock is excluded from the per-step pair
    cap (the cap is re-checked at re-supply instead).
    """
    phases = {'A': 0, 'B': 0}
    if online is None:
        online = {'A', 'B'}
    checked = []
    for m in moves:
        device = m['device']
        assert m['from_phase'] == phases[device], (m, phases)
        phases[device] = m['to_phase']
        assert m['to_phase'] == m['from_phase'] + m['applied_delta']
        live = [d for d in phases if d in online]
        worst = max((abs(phases[a] - phases[b])
                     for i, a in enumerate(live) for b in live[i + 1:]), default=0)
        checked.append({'move_id': m['move_id'], 'device': device,
                        'phases': dict(phases), 'worst_diff': worst})
        assert worst <= 1, f"step {m['move_id']} violates online diff: {phases}"
    return phases, checked


class PhaseControlCatalogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path, self.db, self.runner, self.report = run_catalog_on(self.tmp.name)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_catalog_has_two_clocks_and_eight_disks(self):
        self.assertEqual(self.report['max_clocks'], 2)
        self.assertEqual(len(self.report['reports']), 8)
        for r in self.report['reports']:
            self.assertTrue(all(c['ok'] for c in r.get('checks', [])),
                            (r['scenario'], [c for c in r.get('checks', []) if not c['ok']]))

    def test_every_catalog_database_replays_without_divergence(self):
        result = replay(str(self.path))
        self.assertTrue(result['verified'], result['divergences'])

    def test_no_stop_drill_is_alternating_confirmed_and_step_safe(self):
        r = by_id(self.report, 'nostop-alternating')
        self.assertEqual(r['status'], 'completed')
        moves = r['evidence']['actuator']['moves']
        self.assertEqual([(m['device'], m['applied_delta'], m['from_phase'], m['to_phase'])
                          for m in moves],
                         [('A', 1, 0, 1), ('B', 1, 0, 1),
                          ('A', 1, 1, 2), ('B', 1, 1, 2)])
        self.assertEqual([m['device'] for m in moves], ['A', 'B', 'A', 'B'])  # 交替步法
        final, checked = trajectory_safety(moves)
        self.assertEqual(final, {'A': 2, 'B': 2})
        self.assertEqual(max(c['worst_diff'] for c in checked), 1)
        # Every confirmed control action carries its per-step diff evidence.
        for a in r['evidence']['actions']:
            if a['kind'] == 'move' and a['decision'] == 'phase_move_confirmed':
                self.assertIsNotNone(a['diff_after'])
                self.assertLessEqual(a['diff_after'], 1)
        # 不停钟合同的实际停供区间为空。
        self.assertEqual(r['evidence']['stop_intervals'], [])
        self.assertFalse(any(a['kind'] in ('supply-stop', 'supply-resume')
                             for a in r['evidence']['actions']))
        self.assertLessEqual(len(r['evidence']['actions']), 12)
        self.assertEqual(len(r['evidence']['clocks']), 2)
        for d in r['evidence']['actuator']['devices']:
            self.assertEqual(d['supply'], 'serving')

    def test_two_contracts_show_actual_stop_interval_difference(self):
        nostop = by_id(self.report, 'nostop-alternating')
        stop = by_id(self.report, 'short-stop-jump')
        self.assertEqual(nostop['evidence']['stop_intervals'], [])
        intervals = stop['evidence']['stop_intervals']
        self.assertEqual(len(intervals), 1)
        iv = intervals[0]
        self.assertEqual(iv['device'], 'A')
        self.assertEqual(iv['status'], 'closed')
        self.assertGreaterEqual(iv['duration'], 1)  # 非零停供区间
        # The timeline orders the real stop before the jumps and resume after.
        kinds = [(t['seq'], t['kind'], t['device']) for t in stop['evidence']['actuator']['timeline']]
        stop_seq = next(seq for seq, k, d in kinds if k == 'supply-stop')
        resume_seq = next(seq for seq, k, d in kinds if k == 'supply-resume')
        move_seqs = [t['seq'] for t in stop['evidence']['actuator']['timeline']
                     if t['kind'] == 'move-persisted']
        self.assertTrue(stop_seq < min(move_seqs) < max(move_seqs) < resume_seq)
        # Landing re-verification happened before re-supply and diff was 0.
        verify_decisions = [a for a in stop['evidence']['actions'] if a['kind'] == 'verify']
        self.assertTrue(any(a['decision'] == 'landings_verified' for a in verify_decisions))
        resume_action = next(a for a in stop['evidence']['actions'] if a['kind'] == 'supply-resume')
        self.assertEqual(resume_action['decision'], 'supply_resumed')
        self.assertEqual(resume_action['diff_after'], 0)
        for d in stop['evidence']['actuator']['devices']:
            self.assertEqual(d['supply'], 'serving')  # 恢复后的双时钟
        # 两步跳变都发生在 A 停供区间内：逐步上限只约束仍在线的 B（单设备无对），
        # 双落点差在恢复供时前由 verify/resume 闸门复验为 0。
        final, _ = trajectory_safety(stop['evidence']['actuator']['moves'], online={'B'})
        self.assertEqual(final, {'A': 2, 'B': 2})
        self.assertEqual(stop['verify']['decision'], 'landings_verified')

    def test_lost_ack_twin_console_identical_but_actuator_truth_differs(self):
        twin = by_id(self.report, 'lost-ack-twin')
        self.assertTrue(twin['console_equal'])
        self.assertTrue(all(c['ok'] for c in twin['checks']))
        lost, unmoved = twin['disks']['lost'], twin['disks']['unmoved']

        expected_after_a1 = {
            'confirmed_phases': {'A': 0, 'B': 0},
            'pending': [{'action_id': 'a1', 'device': 'A', 'status': 'unresolved', 'step': 1}]}
        expected_after_b1 = {
            'confirmed_phases': {'A': 0, 'B': 1},
            'pending': [{'action_id': 'a1', 'device': 'A', 'status': 'unresolved', 'step': 1}]}
        # 两份管理台状态在同一脚本点完全相同。
        self.assertEqual(lost['snap_after_a1'], unmoved['snap_after_a1'])
        self.assertEqual(lost['snap_after_b1'], unmoved['snap_after_b1'])
        self.assertEqual(lost['snap_after_a1'], expected_after_a1)
        self.assertEqual(lost['snap_after_b1'], expected_after_b1)

        # 基准盘：A 的 +1 已落库但确认丢失；读回后对账为已物理执行。
        self.assertEqual(lost['a1_decision'], 'phase_move_ack_lost')
        lost_moves = {m['move_id']: m for m in lost['evidence']['actuator']['moves']}
        self.assertIn('a1', lost_moves)
        self.assertEqual((lost_moves['a1']['from_phase'], lost_moves['a1']['to_phase']), (0, 1))
        self.assertEqual(lost_moves['a1']['ack'], 'lost')
        self.assertEqual(lost['reconcile'], 'reconciled_physically_executed')
        # 重试是第二次真实 A 移动：1 -> 2（按执行器真实位置，而非期望位置）。
        self.assertEqual(lost['retry_decision'], 'phase_move_confirmed')
        self.assertEqual(lost['retry_endpoints'], {'from': 1, 'to': 2})

        # 另一份离线夹具：A 始终未动；重连读回后对账为未执行。
        self.assertEqual(unmoved['a1_decision'], 'phase_actuator_offline')
        unmoved_move_ids = [m['move_id'] for m in unmoved['evidence']['actuator']['moves']]
        self.assertNotIn('a1', unmoved_move_ids)
        self.assertEqual(unmoved['reconcile'], 'reconciled_not_executed')
        # 同一次“重试 A +1”在该盘是第一次真实 A 移动：0 -> 1。
        self.assertEqual(unmoved['retry_endpoints'], {'from': 0, 'to': 1})

        for disk in (lost, unmoved):
            self.assertEqual(disk['finish']['decision'], 'phase_drill_completed')
            final, _ = trajectory_safety(disk['evidence']['actuator']['moves'])
            self.assertEqual(final, {'A': 2, 'B': 2})
            self.assertLessEqual(len(disk['evidence']['actions']), 12)

    def test_guessing_wrong_state_leads_to_unsafe_trajectory(self):
        contract = {'kind': 'no_stop', 'max_diff': 1, 'max_actions': 12}
        clocks = [{'device': 'A', 'target': 2, 'step_sizes': '[1, 2]'},
                  {'device': 'B', 'target': 2, 'step_sizes': '[1, 2]'}]
        # 错误猜测“丢失的 a1 没做”，记账仍把重试当作 A 的第一步，随后继续
        # 乐观计划再发一次 A +1：安全闸门在第四条命令拒绝（越过靶点）。
        naive_commands = [{'device': 'A', 'step': 1}, {'device': 'B', 'step': 1},
                         {'device': 'A', 'step': 1}, {'device': 'A', 'step': 1}]
        naive = verify_trajectory({'A': 0, 'B': 0}, naive_commands, clocks, contract, 1)
        self.assertFalse(naive['safe'])
        bad = naive['steps'][-1]
        self.assertFalse(bad['ok'])
        self.assertEqual(bad['reason'], 'overshoots_target')
        # 若没有逐步闸门，这些命令在真实执行器上的原始落点是 A=3、B=1：
        # 既越过 A 的靶点 2，在线差 |3-1|=2 也突破上限 1。
        raw = {'A': 0, 'B': 0}
        for m in naive_commands:
            raw[m['device']] += m['step']
        self.assertEqual(raw, {'A': 3, 'B': 1})
        self.assertGreater(abs(raw['A'] - raw['B']), 1)

        cfg = {c['device']: c for c in clocks}
        # 真相驱动的重试在两个盘的真实状态下都逐步入闸：
        safe_lost = check_step({'A': 1, 'B': 1}, {'A': 'serving', 'B': 'serving'},
                               'A', 1, cfg, contract, 1)
        self.assertTrue(safe_lost['ok'])
        self.assertEqual(safe_lost['new_phases'], {'A': 2, 'B': 1})
        safe_unmoved = check_step({'A': 0, 'B': 1}, {'A': 'serving', 'B': 'serving'},
                                  'A', 1, cfg, contract, 1)
        self.assertTrue(safe_unmoved['ok'])
        self.assertEqual(safe_unmoved['new_phases'], {'A': 1, 'B': 1})

    def test_size2_only_online_contract_is_infeasible_with_explanation(self):
        bad = by_id(self.report, 'size2-infeasible-online')
        self.assertEqual(bad['status'], 'infeasible')
        reason = bad['block_detail']
        self.assertEqual(reason['code'], 'no_legal_first_step')
        self.assertIn('合法首步', reason['message'])
        self.assertIn('2', reason['message'])
        self.assertEqual(bad['evidence']['actuator']['moves'], [])
        self.assertEqual(bad['evidence']['actions'], [])  # 没有发出任何动作
        plan_row = bad['evidence']['plans'][-1]
        self.assertEqual(plan_row['status'], 'infeasible')
        self.assertEqual(plan_row['reason_obj']['code'], 'no_legal_first_step')

        # 同一组驱动器在短暂停钟合同下可以执行（对照盘）。
        ok = by_id(self.report, 'size2-stop-feasible')
        self.assertEqual(ok['status'], 'completed')
        self.assertEqual([(m['device'], m['applied_delta']) for m in ok['evidence']['actuator']['moves']],
                         [('A', 2), ('B', 2)])
        self.assertEqual(len(ok['evidence']['stop_intervals']), 1)

    def test_outage_after_persisted_step_recovers_without_duplicate_move(self):
        r = by_id(self.report, 'offline-after-step-recovery')
        self.assertEqual(r['status'], 'completed')
        moves = r['evidence']['actuator']['moves']
        self.assertEqual([(m['move_id'], m['device'], m['from_phase'], m['to_phase'])
                          for m in moves],
                         [('drill-offline-A-m1', 'A', 0, 1),
                          ('drill-offline-B-m1', 'B', 0, 1),
                          ('drill-offline-A-m2', 'A', 1, 2),
                          ('drill-offline-B-m2', 'B', 1, 2)])
        first = moves[0]
        self.assertEqual(first['fault'], 'offline_after')
        self.assertEqual(first['ack'], 'undelivered')
        kinds = [(t['seq'], t['kind'], t['ref']) for t in r['evidence']['actuator']['timeline']]
        persist_seq = next(s for s, k, ref in kinds if k == 'move-persisted' and ref == 'drill-offline-A-m1')
        down_seq = next(s for s, k, ref in kinds if k == 'link-down')
        attach_seq = next(s for s, k, ref in kinds if k == 'link-attach')
        self.assertLess(persist_seq, down_seq)
        self.assertLess(down_seq, attach_seq)
        recon = r['evidence']['reconciliations']
        self.assertTrue(any(x['finding'] == 'physically_executed'
                           and x['action_id'] == 'drill-offline-A-m1' for x in recon))
        # 已落库的首步没有被重复执行。
        a_zero_to_one = [m for m in moves if m['device'] == 'A' and m['from_phase'] == 0]
        self.assertEqual(len(a_zero_to_one), 1)
        trajectory_safety(moves)
        self.assertLessEqual(len(r['evidence']['actions']), 12)

    def test_generation_change_fences_old_operator_and_hands_phase_over(self):
        r = by_id(self.report, 'generation-change-handover')
        self.assertEqual(r['status'], 'completed')
        decisions = [(a['kind'], a['decision'], a.get('node_epoch')) for a in r['evidence']['actions']]
        self.assertTrue(any(d == 'move_denied_node_generation' for _, d, _ in decisions))
        self.assertTrue(any(d == 'move_denied_stale_operator' for _, d, _ in decisions))
        denied = next(a for a in r['evidence']['actions']
                      if a['decision'] == 'move_denied_node_generation')
        self.assertEqual(denied['node_epoch'], 2)
        # 被围栏的尝试没有产生物理移动。
        self.assertFalse(any(m['move_id'] == 'drill-gen-A-m2'
                             for m in r['evidence']['actuator']['moves']))
        handovers = r['evidence']['handovers']
        self.assertEqual(len(handovers), 1)
        h = handovers[0]
        self.assertEqual((h['old_epoch'], h['new_epoch']), (2, 3))
        self.assertEqual(h['real_phase'], 1)  # 已真实执行的相位交给新操作员
        self.assertEqual(h['move_refs_list'], ['drill-gen-A-m1'])
        self.assertEqual(h['node_status'], 'trusted')
        # 节点许可表最终是新的可信代际。
        epoch = one(self.db, "SELECT * FROM clock_epochs WHERE node='gen-node-a'")
        self.assertEqual((epoch['epoch'], epoch['status']), (3, 'trusted'))
        # 旧代际下执行的移动记录 epoch=1，新操作员下的 A 移动记录 epoch=3。
        by_id_map = {m['move_id']: m for m in r['evidence']['actuator']['moves']}
        self.assertEqual(by_id_map['drill-gen-A-m1']['epoch'], 1)
        new_a = [m for m in r['evidence']['actuator']['moves']
                 if m['device'] == 'A' and m['to_phase'] == 2][0]
        self.assertEqual(new_a['epoch'], 3)
        trajectory_safety(r['evidence']['actuator']['moves'])
        self.assertLessEqual(len(r['evidence']['actions']), 12)

    def test_ambiguous_result_blocks_and_stepwise_recovery_completes(self):
        r = by_id(self.report, 'ambiguous-unresolved-block')
        self.assertEqual(r['status'], 'blocked_ambiguous')
        actions = r['evidence']['actions']
        self.assertEqual(len(actions), 3)
        self.assertEqual([a['kind'] for a in actions], ['move', 'readback', 'reconcile'])
        self.assertEqual(actions[-1]['decision'], 'reconcile_indistinguishable')
        # 控制器在未证实安全前没有推出任何后续移动：阻塞点之后没有 move 动作。
        self.assertEqual(len(r['evidence']['actuator']['moves']), 1)  # 落库事实仍在

        # 分步恢复：重连 -> 读回真实位置 -> 对账 -> 闭环续跑。
        run = 'drill-ambiguous'
        attached = self.runner.call_phasectl({'op': 'phase-attach', 'run': run, 'device': 'A'})
        self.assertEqual(attached['decision'], 'phase_readback')
        self.assertEqual(attached['phase'], 1)
        rb = self.runner.call_phasectl({'op': 'phase-readback', 'run': run, 'device': 'A'})
        self.assertEqual(rb['phase'], 1)
        rec = self.runner.call_phasectl({
            'op': 'phase-reconcile', 'run': run, 'action_id': 'drill-ambiguous-A-m1'})
        self.assertEqual(rec['decision'], 'reconciled_physically_executed')
        resumed = self.runner.complete_run(run)
        self.assertEqual(resumed['status'], 'goal')
        self.assertEqual(resumed['finish']['decision'], 'phase_drill_completed')
        final = {d['device']: d['real_phase'] for d in resumed['evidence']['actuator']['devices']}
        self.assertEqual(final, {'A': 2, 'B': 2})
        trajectory_safety(resumed['evidence']['actuator']['moves'])
        self.assertTrue(replay(str(self.path))['verified'])


class PhaseControlLinearFixtureTest(unittest.TestCase):
    def test_linear_phase_alignment_fixture_decisions_and_replay(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'linear.sqlite'
            db = connect(str(path))
            try:
                items = json.loads(LINEAR.read_text(encoding='utf-8'))
                results = {}
                for item in items:
                    results[item['input']['event_id']] = run(db, item['command'], item['input'])

                plan = results['pa-plan-nostop']
                self.assertEqual(plan['decision'], 'plan_ready')
                self.assertEqual([(s['kind'], s['device'], s['step']) for s in plan['steps']],
                                 [('move', 'A', 1), ('move', 'B', 1),
                                  ('move', 'A', 1), ('move', 'B', 1)])
                self.assertEqual(results['pa-move-a1']['to_phase'], 1)
                self.assertEqual(results['pa-move-a2']['diff_after'], 1)
                self.assertEqual(results['pa-finish-nostop']['decision'], 'phase_drill_completed')

                stop_plan = results['pa-plan-stop']
                self.assertEqual([(s['kind'], s['device'], s['step']) for s in stop_plan['steps']],
                                 [('stop', 'A', None), ('move', 'A', 2),
                                  ('move', 'B', 2), ('resume', 'A', None)])
                self.assertEqual(results['pa-stop-a']['decision'], 'supply_stopped')
                self.assertEqual(results['pa-jump-a']['to_phase'], 2)
                self.assertEqual(results['pa-resume-a']['decision'], 'supply_resumed')
                self.assertEqual(results['pa-resume-a']['duration_ticks'], 3)
                self.assertEqual(results['pa-finish-stop']['decision'], 'phase_drill_completed')

                self.assertEqual(results['pa-g-a1']['decision'], 'phase_move_confirmed')
                self.assertEqual(results['pa-g-probe']['decision'], 'move_denied_stale_operator')
                denied = results['pa-g-a2-denied']
                self.assertEqual(denied['decision'], 'move_denied_node_generation')
                self.assertEqual(denied['epoch'], 2)
                self.assertEqual(results['pa-g-recover']['decision'], 'recovered')
                self.assertEqual(results['pa-g-recover']['epoch'], 3)
                handover = results['pa-g-handover']
                self.assertEqual(handover['decision'], 'phase_handed_over')
                self.assertEqual((handover['old_epoch'], handover['new_epoch']), (2, 3))
                self.assertEqual(handover['real_phase'], 1)
                self.assertEqual(handover['moves_handed'], ['g-a1'])
                self.assertEqual(results['pa-g-a2r']['to_phase'], 2)
                self.assertEqual(results['pa-finish-gen']['decision'], 'phase_drill_completed')

                # 直接读表核对两份合同的停供区别与节点许可。
                self.assertEqual(one(db, "SELECT COUNT(*) n FROM phase_stop_intervals WHERE run='lin-nostop'")['n'], 0)
                iv = one(db, "SELECT * FROM phase_stop_intervals WHERE run='lin-stop'")
                self.assertEqual((iv['device'], iv['status'], iv['duration']), ('A', 'closed', 3))
                ho = one(db, "SELECT * FROM phase_handovers WHERE run='lin-gen'")
                self.assertEqual(ho['move_refs'], '["g-a1"]')
                self.assertEqual(one(db, "SELECT status,epoch FROM clock_epochs WHERE node='lin-gen-a'"),
                                 {'status': 'trusted', 'epoch': 3})
                self.assertTrue(one(db, "SELECT id FROM drift_cases WHERE id='g-a1-fence'"))
            finally:
                db.close()
            self.assertTrue(replay(str(path))['verified'])


class PhaseControlCliAndLimitsTest(unittest.TestCase):
    def test_cli_phase_drill_runs_catalog_and_replays(self):
        with tempfile.TemporaryDirectory() as folder:
            db_path = Path(folder) / 'cli-drill.sqlite'
            env = dict(os.environ, PYTHONPATH=str(ROOT))
            proc = subprocess.run(
                [sys.executable, '-B', '-m', 'clockcourt', 'phase-drill',
                 '--fixture', str(CATALOG), '--db', str(db_path)],
                cwd=str(ROOT), capture_output=True, text=True, env=env, timeout=180)
            self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
            report = json.loads(proc.stdout)
            self.assertEqual(len(report['reports']), 8)
            for r in report['reports']:
                self.assertTrue(all(c['ok'] for c in r.get('checks', [])), r['scenario'])
            self.assertTrue(replay(str(db_path))['verified'])

    def test_cli_phasectl_fixture_command_replays(self):
        with tempfile.TemporaryDirectory() as folder:
            db_path = Path(folder) / 'linear.sqlite'
            env = dict(os.environ, PYTHONPATH=str(ROOT))
            proc = subprocess.run(
                [sys.executable, '-B', '-m', 'clockcourt', 'phasectl',
                 '--fixture', str(LINEAR), '--db', str(db_path)],
                cwd=str(ROOT), capture_output=True, text=True, env=env, timeout=180)
            self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
            self.assertIn('phase_drill_completed', proc.stdout)
            self.assertTrue(replay(str(db_path))['verified'])

    def test_two_clock_and_twelve_action_limits_are_enforced(self):
        with tempfile.TemporaryDirectory() as folder:
            db = connect(str(Path(folder) / 'limits.sqlite'))
            try:
                three = [{'device': 'A', 'start': 0, 'target': 2, 'steps': [1]},
                         {'device': 'B', 'start': 0, 'target': 2, 'steps': [1]},
                         {'device': 'C', 'start': 0, 'target': 2, 'steps': [1]}]
                too_many = run(db, 'phasectl', {
                    'event_id': 'limit-3', 'op': 'phase-drill-open', 'run': 'r3',
                    'contract': {'kind': 'no_stop', 'max_diff': 1, 'max_actions': 12},
                    'clocks': three})
                self.assertEqual(too_many['decision'], 'phase_drill_clock_limit_exceeded')
                bad_budget = run(db, 'phasectl', {
                    'event_id': 'limit-budget', 'op': 'phase-drill-open', 'run': 'rb',
                    'contract': {'kind': 'no_stop', 'max_diff': 1, 'max_actions': 13},
                    'clocks': [{'device': 'A', 'start': 0, 'target': 2, 'steps': [1]},
                               {'device': 'B', 'start': 0, 'target': 2, 'steps': [1]}]})
                self.assertEqual(bad_budget['decision'], 'contract_limits_invalid')
                # Catalog itself respects the published caps.
                catalog = load_catalog()
                self.assertEqual(catalog['max_clocks'], 2)
                self.assertEqual(catalog['max_actions'], 12)
                for sc in catalog['scenarios']:
                    self.assertLessEqual(sc['contract']['max_actions'], 12)
                    self.assertLessEqual(len(sc['clocks']), 2)
            finally:
                db.close()


if __name__ == '__main__':
    unittest.main(verbosity=2)
