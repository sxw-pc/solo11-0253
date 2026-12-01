"""Dual-clock phase alignment control for the local clockcourt drill.

The controller aligns exactly two simulated clocks (``A`` and ``B``) that serve
one time service.  It never decides feasibility from the final target values:
every candidate step is checked against the *real actuator phases* and the
still-online phase-difference cap (``|phase_A - phase_B| <= max_diff``).

Two signed contracts are modeled:

* ``no_stop``   - 不停钟合同: both clocks stay in service the whole drill;
                  the executed moves must be a confirmed alternating sequence;
                  the actual stop-interval ledger stays empty.
* ``short_stop`` - 短暂停钟合同: the named clock (``A``) may have a real,
                  non-zero supply-stop interval while it jumps with authorized
                  tick sizes; both real landing points and the online diff are
                  re-verified before supply is restored.

Lost receipts are resolved by actuator readback/reconciliation against the
durable move timing ledger - an unacknowledged move is never guessed as done
or not-done.  When physical truth is unreadable and two outcomes stay
indistinguishable the controller blocks instead of deriving an unsafe next
step.  Node generation changes fence the old operator session; already
persisted phase changes are transferred to the new operator via a handover.
"""
import json

from .store import one, rows
from .phase_actuator import ACTUATOR_SCHEMA, PhaseActuator, ActuatorOffline

CONTROL_SCHEMA = """
CREATE TABLE IF NOT EXISTS phase_contracts(
  run TEXT NOT NULL,
  id TEXT NOT NULL,
  kind TEXT NOT NULL,
  max_diff INTEGER NOT NULL,
  max_actions INTEGER NOT NULL,
  stop_device TEXT,
  authorized_steps TEXT,
  signed_at INTEGER,
  PRIMARY KEY(run, id)
);
CREATE TABLE IF NOT EXISTS phase_clocks(
  run TEXT NOT NULL,
  device TEXT NOT NULL,
  node TEXT,
  start_phase INTEGER NOT NULL,
  target INTEGER NOT NULL,
  step_sizes TEXT NOT NULL,
  PRIMARY KEY(run, device)
);
CREATE TABLE IF NOT EXISTS phase_plans(
  id TEXT PRIMARY KEY,
  run TEXT NOT NULL,
  contract TEXT NOT NULL,
  status TEXT NOT NULL,
  steps TEXT NOT NULL,
  reason TEXT,
  created_seq INTEGER
);
CREATE TABLE IF NOT EXISTS phase_actions(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  run TEXT NOT NULL,
  action_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  device TEXT,
  step INTEGER,
  retry_of TEXT,
  expected_from INTEGER,
  expected_to INTEGER,
  verified_from INTEGER,
  verified_to INTEGER,
  post_phases TEXT,
  diff_after INTEGER,
  node_epoch INTEGER,
  operator_epoch INTEGER,
  decision TEXT NOT NULL,
  evidence TEXT,
  tick INTEGER,
  UNIQUE(run, action_id)
);
CREATE TABLE IF NOT EXISTS phase_stop_intervals(
  id TEXT PRIMARY KEY,
  run TEXT NOT NULL,
  device TEXT NOT NULL,
  begin_tick INTEGER,
  end_tick INTEGER,
  duration INTEGER,
  begin_seq INTEGER,
  end_seq INTEGER,
  status TEXT NOT NULL,
  reason TEXT
);
CREATE TABLE IF NOT EXISTS phase_handovers(
  id TEXT PRIMARY KEY,
  run TEXT NOT NULL,
  device TEXT NOT NULL,
  node TEXT,
  old_epoch INTEGER,
  new_epoch INTEGER,
  real_phase INTEGER,
  move_refs TEXT,
  node_status TEXT,
  at_tick INTEGER
);
CREATE TABLE IF NOT EXISTS phase_reconciliations(
  id TEXT PRIMARY KEY,
  run TEXT NOT NULL,
  action_id TEXT NOT NULL,
  device TEXT,
  finding TEXT NOT NULL,
  actuator_phase INTEGER,
  move_ref TEXT,
  evidence TEXT,
  at_tick INTEGER
);
"""

SCHEMA = CONTROL_SCHEMA + ACTUATOR_SCHEMA

MAX_CLOCKS = 2
UNRESOLVED_DECISIONS = {
    'phase_move_ack_lost', 'phase_move_transport_lost', 'phase_actuator_offline',
}


# ---------------------------------------------------------------------------
# Pure planning / safety logic (also used directly by regression tests)
# ---------------------------------------------------------------------------
def _json_list(value):
    if value is None:
        return []
    if isinstance(value, list):
        return value
    try:
        out = json.loads(value)
        return out if isinstance(out, list) else []
    except (ValueError, TypeError):
        return []


def step_options(clock, contract):
    """Physical driver steps plus contract-authorized jump ticks."""
    steps = [s for s in _json_list(clock['step_sizes']) if isinstance(s, int) and s > 0]
    if contract['kind'] == 'short_stop':
        for s in _json_list(contract.get('authorized_steps')):
            if isinstance(s, int) and s > 0 and s not in steps:
                steps.append(s)
    return sorted(steps)


def check_step(phases, supply, device, step, clocks_by_id, contract, max_diff):
    """Validate one candidate landing against the per-step online-diff cap.

    ``phases`` are the *real* actuator phases before the step; ``supply`` marks
    which devices are still online/serving.  The cap only constrains pairs of
    still-online devices.  Target crossing is rejected because overshooting the
    signed target is itself a failure mode the drill must not produce.
    """
    cfg = clocks_by_id[device]
    if step not in step_options(cfg, contract):
        return {'ok': False, 'reason': 'step_not_authorized', 'new_phases': None,
                'diff_after': None}
    cur = phases[device]
    target = cfg['target']
    new_phase = cur + step
    if (target >= cur and new_phase > target) or (target < cur and new_phase < target):
        return {'ok': False, 'reason': 'overshoots_target', 'new_phases': None,
                'diff_after': None}
    new_phases = dict(phases)
    new_phases[device] = new_phase
    online = [d for d in phases if supply.get(d, 'serving') == 'serving']
    worst = 0
    for i, d in enumerate(online):
        for e in online[i + 1:]:
            worst = max(worst, abs(new_phases[d] - new_phases[e]))
    if worst > max_diff:
        return {'ok': False, 'reason': 'online_diff_exceeded', 'new_phases': new_phases,
                'diff_after': worst}
    return {'ok': True, 'reason': None, 'new_phases': new_phases, 'diff_after': worst}


def explain_infeasible(clocks, contract, phases, supply, last_device=None):
    devices = [c['device'] for c in clocks]
    cfg = {c['device']: c for c in clocks}
    max_diff = contract['max_diff']
    candidates = []
    for d in devices:
        if contract['kind'] == 'no_stop' and last_device is not None and d == last_device:
            candidates.append({'device': d, 'skipped': 'alternation_requires_other_clock'})
            continue
        for s in step_options(cfg[d], contract):
            chk = check_step(phases, supply, d, s, cfg, contract, max_diff)
            candidates.append({'device': d, 'step': s, 'ok': chk['ok'],
                               'reason': chk['reason'], 'diff_after': chk['diff_after'],
                               'after': chk['new_phases']})
    diff_blocks = [c for c in candidates
                   if c.get('reason') == 'online_diff_exceeded']
    if diff_blocks and all(not c.get('ok', True) for c in candidates if 'step' in c):
        detail = '; '.join(
            f"{c['device']} +{c['step']} 落地 {c['after']}，在线差 {c['diff_after']} "
            f"> 上限 {max_diff}" for c in diff_blocks)
        return {
            'code': 'no_legal_first_step',
            'message': f'在线合同下不存在合法首步：{detail}。'
                       f'两台设备的任一可用单步都会在落步瞬间突破仍在线设备相位差上限 '
                       f'|Δ|≤{max_diff}，规划器不得输出无法逐步执行的计划。',
            'root_candidates': candidates,
        }
    return {
        'code': 'no_safe_sequence',
        'message': '在交替步法、逐步相位差上限与动作预算内找不到到达双靶点的序列。',
        'root_candidates': candidates,
    }


def plan_alignment(clocks, contract, phases, supply, last_device=None,
                    prefer='small_steps'):
    """Enumerate evidence-safe action sequences and rank the best one.

    Returns ``{'plan': [action, ...] | None, 'reason': ..., 'solutions': n}``.
    Each action carries ``before``/``after`` real phase snapshots and the
    post-step worst online diff, so the plan itself is step evidence rather
    than a final-value assertion.
    """
    devices = [c['device'] for c in clocks]
    cfg = {c['device']: c for c in clocks}
    max_diff = contract['max_diff']
    budget = contract.get('max_actions', 12)
    kind = contract['kind']
    stop_device = contract.get('stop_device')
    solutions = []

    def is_goal(ph, sup):
        return (all(ph[d] == cfg[d]['target'] for d in devices)
                and all(sup[d] == 'serving' for d in devices))

    def signature(path):
        return json.dumps([[a['kind'], a.get('device'), a.get('step')] for a in path],
                          sort_keys=True, ensure_ascii=False)

    def dfs(ph, sup, last, path, depth):
        if is_goal(ph, sup):
            solutions.append(list(path))
            return
        if depth >= budget or len(solutions) >= 500:
            return
        candidates = []
        for d in devices:
            if kind == 'no_stop' and last is not None and d == last:
                continue  # signed no-stop contract requires confirmed alternation
            for s in step_options(cfg[d], contract):
                chk = check_step(ph, sup, d, s, cfg, contract, max_diff)
                if chk['ok']:
                    candidates.append({
                        'order': (0, devices.index(d), s),
                        'action': {'kind': 'move', 'device': d, 'step': s,
                                   'before': dict(ph), 'after': chk['new_phases'],
                                   'diff_after': chk['diff_after']},
                        'next_ph': chk['new_phases'], 'next_sup': dict(sup),
                        'next_last': d})
        if kind == 'short_stop' and stop_device in devices:
            sd = stop_device
            already_stopped = any(a['kind'] == 'stop' and a.get('device') == sd for a in path)
            if sup[sd] == 'serving' and not already_stopped:
                candidates.append({
                    'order': (1, devices.index(sd), 0),
                    'action': {'kind': 'stop', 'device': sd, 'step': None,
                              'before': dict(ph), 'after': dict(ph), 'diff_after': None},
                    'next_ph': dict(ph), 'next_sup': {**sup, sd: 'stopped'},
                    'next_last': last})
            if sup[sd] == 'stopped':
                worst = max((abs(ph[d] - ph[e]) for i, d in enumerate(devices)
                             for e in devices[i + 1:]), default=0)
                if worst <= max_diff:  # re-verify online diff before re-supply
                    candidates.append({
                        'order': (1, devices.index(sd), 1),
                        'action': {'kind': 'resume', 'device': sd, 'step': None,
                                  'before': dict(ph), 'after': dict(ph),
                                  'diff_after': worst},
                        'next_ph': dict(ph), 'next_sup': {**sup, sd: 'serving'},
                        'next_last': last})
        candidates.sort(key=lambda c: c['order'])
        for cand in candidates:
            path.append(cand['action'])
            dfs(cand['next_ph'], cand['next_sup'], cand['next_last'], path, depth + 1)
            path.pop()

    dfs(dict(phases), dict(supply), last_device, [], 0)
    if not solutions:
        return {'plan': None,
                'reason': explain_infeasible(clocks, contract, phases, supply, last_device),
                'solutions': 0}

    def score(path):
        moves = [a for a in path if a['kind'] == 'move']
        large = sum(1 for a in moves if (a['step'] or 0) > 1)
        if prefer == 'fewest_moves':
            return (len(moves), large, len(path), signature(path))
        return (large, len(path), len(moves), signature(path))

    return {'plan': min(solutions, key=score), 'reason': None,
            'solutions': len(solutions)}


def verify_trajectory(start_phases, moves, clocks, contract, max_diff):
    """Re-play a guessed/actual move sequence against real starting phases.

    Used by regression to prove that a wrong console guess (treating a lost
    acked move as never executed and then continuing an optimistic plan)
    produces a cap violation or target overshoot.
    """
    cfg = {c['device']: c for c in clocks}
    phases = dict(start_phases)
    supply = {c['device']: 'serving' for c in clocks}
    out = []
    for i, m in enumerate(moves):
        chk = check_step(phases, supply, m['device'], m['step'], cfg, contract, max_diff)
        out.append({'index': i, 'device': m['device'], 'step': m['step'],
                    'before': dict(phases), **chk})
        if chk['ok']:
            phases = chk['new_phases']
    return {'final_phases': phases, 'steps': out,
            'safe': all(s['ok'] for s in out)}


# ---------------------------------------------------------------------------
# Report / console views
# ---------------------------------------------------------------------------
def collect_run_report(db, run):
    contract = one(db, 'SELECT * FROM phase_contracts WHERE run=? AND id=\'contract\'', (run,))
    clocks = rows(db, 'SELECT * FROM phase_clocks WHERE run=? ORDER BY device', (run,))
    actions = rows(db, 'SELECT * FROM phase_actions WHERE run=? ORDER BY seq', (run,))
    plans = rows(db, 'SELECT * FROM phase_plans WHERE run=? ORDER BY created_seq, rowid', (run,))
    intervals = rows(db, 'SELECT * FROM phase_stop_intervals WHERE run=? ORDER BY rowid', (run,))
    handovers = rows(db, 'SELECT * FROM phase_handovers WHERE run=? ORDER BY rowid', (run,))
    reconciliations = rows(db, 'SELECT * FROM phase_reconciliations WHERE run=? ORDER BY rowid', (run,))
    actuator = {
        'devices': rows(db, 'SELECT * FROM pa_devices WHERE run=? ORDER BY device', (run,)),
        'moves': rows(db, 'SELECT * FROM pa_moves WHERE run=? ORDER BY seq', (run,)),
        'timeline': rows(db, 'SELECT * FROM pa_timeline WHERE run=? ORDER BY seq', (run,)),
    }
    for a in actions:
        a['post_phases_obj'] = json.loads(a['post_phases']) if a['post_phases'] else None
        a['evidence_obj'] = json.loads(a['evidence']) if a['evidence'] else None
    for p in plans:
        p['steps_obj'] = json.loads(p['steps']) if p['steps'] else []
        p['reason_obj'] = json.loads(p['reason']) if p['reason'] else None
    for h in handovers:
        h['move_refs_list'] = _json_list(h['move_refs'])
    for r in reconciliations:
        r['evidence_obj'] = json.loads(r['evidence']) if r['evidence'] else None
    return {'run': run, 'contract': contract, 'clocks': clocks, 'plans': plans,
            'actions': actions, 'stop_intervals': intervals, 'handovers': handovers,
            'reconciliations': reconciliations, 'actuator': actuator}


def console_snapshot(db, run):
    """Management-console belief: confirmed receipts + reconciled physical facts.

    This deliberately ignores unconfirmed transport outcomes and the actuator's
    private truth table; two disks with different physical histories can show
    the identical snapshot here.
    """
    clocks = rows(db, 'SELECT * FROM phase_clocks WHERE run=? ORDER BY device', (run,))
    belief = {c['device']: c['start_phase'] for c in clocks}
    pending = []
    for a in rows(db, 'SELECT * FROM phase_actions WHERE run=? ORDER BY seq', (run,)):
        if a['kind'] == 'move':
            if a['decision'] == 'phase_move_confirmed' and a['verified_to'] is not None:
                belief[a['device']] = a['verified_to']
            elif a['decision'] in UNRESOLVED_DECISIONS:
                pending.append({'action_id': a['action_id'], 'device': a['device'],
                                'step': a['step'], 'status': 'unresolved'})
        elif a['kind'] == 'reconcile' and a['decision'] == 'reconciled_physically_executed' \
                and a['verified_to'] is not None:
            belief[a['device']] = a['verified_to']
    return {'confirmed_phases': belief, 'pending': pending}


# ---------------------------------------------------------------------------
# Event handler (dispatched as command 'phasectl' through store.run)
# ---------------------------------------------------------------------------
def _record_action(db, run, action_id, kind, decision, **kw):
    cols = ['run', 'action_id', 'kind', 'device', 'step', 'retry_of',
            'expected_from', 'expected_to', 'verified_from', 'verified_to',
            'post_phases', 'diff_after', 'node_epoch', 'operator_epoch',
            'decision', 'evidence', 'tick']
    values = [run, action_id, kind, kw.get('device'), kw.get('step'), kw.get('retry_of'),
              kw.get('expected_from'), kw.get('expected_to'),
              kw.get('verified_from'), kw.get('verified_to'),
              json.dumps(kw['post_phases'], ensure_ascii=False) if kw.get('post_phases') is not None else None,
              kw.get('diff_after'), kw.get('node_epoch'), kw.get('operator_epoch'),
              decision,
              json.dumps(kw['evidence'], ensure_ascii=False, sort_keys=True) if kw.get('evidence') is not None else None,
              kw.get('tick')]
    db.execute(f"INSERT INTO phase_actions({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
               values)


def _load_run(db, run):
    contract = one(db, "SELECT * FROM phase_contracts WHERE run=? AND id='contract'", (run,))
    clocks = rows(db, 'SELECT * FROM phase_clocks WHERE run=? ORDER BY device', (run,))
    return contract, clocks


def handle(db, x):
    op = x.get('op')
    actuator = PhaseActuator(db)

    if op == 'phase-drill-open':
        run = x['run']
        contract_in = x['contract']
        clocks_in = x['clocks']
        if not (1 <= len(clocks_in) <= MAX_CLOCKS):
            return {'decision': 'phase_drill_clock_limit_exceeded', 'max_clocks': MAX_CLOCKS}
        devices = [c['device'] for c in clocks_in]
        if len(set(devices)) != len(devices):
            return {'decision': 'phase_drill_duplicate_device'}
        kind = contract_in['kind']
        if kind not in ('no_stop', 'short_stop'):
            return {'decision': 'contract_kind_unknown'}
        stop_device = contract_in.get('stop_device')
        if kind == 'no_stop' and stop_device:
            return {'decision': 'contract_terms_conflict',
                    'reason': 'no_stop contract must not authorize a stop device'}
        if kind == 'short_stop' and stop_device not in devices:
            return {'decision': 'stop_device_not_in_drill'}
        max_diff = int(contract_in.get('max_diff', 1))
        max_actions = int(contract_in.get('max_actions', 12))
        if max_diff < 0 or max_actions > 12 or max_actions < 1:
            return {'decision': 'contract_limits_invalid', 'max_actions_cap': 12}
        db.execute('INSERT INTO phase_contracts VALUES(?,?,?,?,?,?,?,?)',
                   (run, 'contract', kind, max_diff, max_actions, stop_device,
                    json.dumps(contract_in.get('authorized_steps') or [], ensure_ascii=False),
                    contract_in.get('signed_at', 0)))
        for c in clocks_in:
            db.execute('INSERT INTO phase_clocks VALUES(?,?,?,?,?,?)',
                       (run, c['device'], c.get('node'), c['start'], c['target'],
                        json.dumps(c['steps'], ensure_ascii=False)))
            actuator.install(run, c['device'], c['start'])
        actuator.timeline(run, 'drill-open', detail={'contract': kind, 'devices': devices})
        return {'decision': 'phase_drill_opened', 'run': run, 'contract': kind,
                'devices': devices, 'max_diff': max_diff, 'max_actions': max_actions}

    if op == 'phase-link-set':
        run, device = x['run'], x['device']
        link_value = x['link']
        up = (link_value == 'up') if isinstance(link_value, str) else bool(link_value)
        dev = actuator.set_link(run, device, up, reason=x.get('reason', 'fixture-fault'))
        _record_action(db, run, x['event_id'], 'link-control',
                       'link_attached' if up else 'link_lost', device=device,
                       evidence={'link': dev['link']})
        return {'decision': 'phase_link_set', 'device': device, 'link': dev['link']}

    if op == 'phase-plan':
        run = x['run']
        contract, clocks = _load_run(db, run)
        if not contract or not clocks:
            return {'decision': 'phase_plan_missing_run'}
        devs = {d['device']: d for d in actuator.devices(run)}
        phases = {d: devs[d]['real_phase'] for d in devs}
        supply = {d: devs[d]['supply'] for d in devs}
        last_row = one(db, 'SELECT device FROM pa_moves WHERE run=? ORDER BY seq DESC LIMIT 1', (run,))
        last_device = x.get('last_device') or (last_row['device'] if last_row else None)
        result = plan_alignment(clocks, contract, phases, supply, last_device,
                                prefer=x.get('prefer', 'small_steps'))
        plan_id = x.get('plan_id') or x['event_id']
        if result['plan'] is None:
            reason = result['reason']
            db.execute('INSERT INTO phase_plans VALUES(?,?,?,?,?,?,?)',
                       (plan_id, run, contract['kind'], 'infeasible', '[]',
                        json.dumps(reason, ensure_ascii=False),
                        one(db, 'SELECT COALESCE(MAX(seq),0) n FROM phase_actions', )['n']))
            return {'decision': 'plan_infeasible', 'run': run, 'reason': reason,
                    'plan_id': plan_id}
        steps = result['plan']
        db.execute('INSERT INTO phase_plans VALUES(?,?,?,?,?,?,?)',
                   (plan_id, run, contract['kind'], 'executable',
                    json.dumps(steps, ensure_ascii=False), None,
                    one(db, 'SELECT COALESCE(MAX(seq),0) n FROM phase_actions')['n']))
        return {'decision': 'plan_ready', 'run': run, 'plan_id': plan_id,
                'prefer': x.get('prefer', 'small_steps'), 'solutions': result['solutions'],
                'steps': steps}

    if op == 'phase-move':
        run = x['run']
        action_id = x['action_id']
        device = x['device']
        step = int(x['step'])
        contract, clocks = _load_run(db, run)
        clock = one(db, 'SELECT * FROM phase_clocks WHERE run=? AND device=?', (run, device))
        dev = actuator.device(run, device)
        if not contract or not clock or not dev:
            return {'decision': 'phase_move_unknown_target'}

        # 1) Old operator session after a generation change is rejected outright.
        if x.get('session_epoch') is not None and int(x['session_epoch']) < dev['operator_epoch']:
            _record_action(db, run, action_id, 'move', 'move_denied_stale_operator',
                           device=device, step=step, retry_of=x.get('retry_of'),
                           operator_epoch=dev['operator_epoch'],
                           evidence={'session_epoch': x['session_epoch'],
                                     'current_operator_epoch': dev['operator_epoch']})
            return {'decision': 'move_denied_stale_operator', 'device': device,
                    'operator_epoch': dev['operator_epoch']}

        # 2) Node trusted-generation permission fence (same evidence as oscillator).
        node_epoch = None
        if clock['node']:
            epoch = one(db, 'SELECT * FROM clock_epochs WHERE node=?', (clock['node'],))
            if not epoch:
                _record_action(db, run, action_id, 'move', 'move_denied_node_unregistered',
                               device=device, step=step,
                               evidence={'node': clock['node']})
                return {'decision': 'move_denied_node_unregistered', 'node': clock['node']}
            node_epoch = epoch['epoch']
            if epoch['status'] != 'trusted':
                _record_action(db, run, action_id, 'move', 'move_denied_node_generation',
                               device=device, step=step, node_epoch=node_epoch,
                               operator_epoch=dev['operator_epoch'],
                               evidence={'node': clock['node'], 'node_status': epoch['status']})
                return {'decision': 'move_denied_node_generation', 'node': clock['node'],
                        'epoch': node_epoch, 'status': epoch['status']}

        # 3) Actuator link reachability.
        if dev['link'] != 'up':
            _record_action(db, run, action_id, 'move', 'phase_actuator_offline',
                           device=device, step=step, retry_of=x.get('retry_of'),
                           verified_from=dev['real_phase'], operator_epoch=dev['operator_epoch'],
                           evidence={'link': 'down'})
            return {'decision': 'phase_actuator_offline', 'device': device,
                    'phase': dev['real_phase']}

        # 4) Per-step safety against the REAL actuator phases.
        devs = {d['device']: d for d in actuator.devices(run)}
        phases = {d: devs[d]['real_phase'] for d in devs}
        supply = {d: devs[d]['supply'] for d in devs}
        chk = check_step(phases, supply, device, step, {c['device']: c for c in clocks},
                         contract, contract['max_diff'])
        if not chk['ok']:
            decision = 'move_denied_' + chk['reason']
            _record_action(db, run, action_id, 'move', decision, device=device, step=step,
                            retry_of=x.get('retry_of'), verified_from=dev['real_phase'],
                            diff_after=chk['diff_after'], node_epoch=node_epoch,
                            operator_epoch=dev['operator_epoch'],
                            evidence={'reason': chk['reason'], 'attempt_after': chk['new_phases']})
            return {'decision': decision, 'device': device, 'reason': chk['reason'],
                    'diff_after': chk['diff_after']}

        # 5) Physical commit on the actuator fixture, then declarative fault.
        fault = x.get('fault')
        try:
            receipt = actuator.apply_move(run, action_id, device, step,
                                          epoch=node_epoch if node_epoch is not None else None,
                                          fault=fault)
        except ActuatorOffline as exc:
            payload = exc.payload
            _record_action(db, run, action_id, 'move', 'phase_actuator_offline',
                           device=device, step=step, evidence={'link': 'down'})
            return payload

        generation_effect = None
        if fault == 'generation_after' and clock['node']:
            ge = receipt.get('generation')
            if ge:
                new_node_epoch = (node_epoch or 0) + 1
                fence_reading = int(x.get('fence_reading', 81))
                db.execute("UPDATE clock_epochs SET epoch=?, status='fenced' WHERE node=?",
                           (new_node_epoch, clock['node']))
                db.execute('UPDATE nodes SET last_reading=? WHERE id=?',
                           (fence_reading, clock['node']))
                db.execute('INSERT INTO drift_cases(id,node,epoch,reading,status) '
                           'VALUES(?,?,?,?,?)',
                           (f'{action_id}-fence', clock['node'], new_node_epoch,
                            fence_reading, 'fenced'))
                generation_effect = {'node': clock['node'], 'old_node_epoch': node_epoch,
                                     'new_node_epoch': new_node_epoch, 'status': 'fenced',
                                     'operator': ge}

        if receipt['outcome'] == 'confirmed':
            decision = 'phase_move_confirmed'
            _record_action(db, run, action_id, 'move', decision, device=device, step=step,
                           retry_of=x.get('retry_of'),
                           expected_from=receipt['from_phase'], expected_to=receipt['to_phase'],
                           verified_from=receipt['from_phase'], verified_to=receipt['to_phase'],
                           post_phases=chk['new_phases'], diff_after=chk['diff_after'],
                           node_epoch=(generation_effect or {}).get('new_node_epoch', node_epoch),
                           operator_epoch=receipt['epoch'] if fault != 'generation_after'
                           else receipt['generation']['new_epoch'],
                           tick=receipt['tick'],
                           evidence={'move_id': action_id, 'ack': receipt['ack'],
                                     'fault': fault or '',
                                     **({'generation_changed': generation_effect}
                                        if generation_effect else {})})
            out = {'decision': decision, 'device': device,
                   'from_phase': receipt['from_phase'], 'to_phase': receipt['to_phase'],
                   'diff_after': chk['diff_after'], 'move_id': action_id, 'tick': receipt['tick']}
            if generation_effect:
                out['generation_changed'] = generation_effect
            return out

        # Receipt lost / transport lost after durable persistence: the control
        # plane must treat the action as unresolved, never as done or undone.
        decision = ('phase_move_ack_lost' if receipt['outcome'] == 'ack_lost'
                    else 'phase_move_transport_lost')
        _record_action(db, run, action_id, 'move', decision, device=device, step=step,
                       retry_of=x.get('retry_of'), expected_from=receipt['from_phase'],
                       expected_to=receipt['to_phase'], node_epoch=node_epoch,
                       operator_epoch=receipt['epoch'], tick=receipt['tick'],
                       evidence={'move_id': action_id, 'ack': receipt['ack'],
                                 'fault': fault or '', 'persisted': True,
                                 'note': 'receipt not delivered; readback required'})
        return {'decision': decision, 'device': device, 'move_id': action_id,
                'ack': receipt['ack'], 'persisted': True,
                'hint': 'confirm via phase-readback/phase-reconcile before the next step'}

    if op == 'phase-readback':
        run = x['run']
        device = x.get('device')
        rb = actuator.readback(run, device)
        if rb['decision'] == 'phase_readback':
            snapshot = {'phase': rb.get('phase'), 'devices': rb.get('devices'),
                        'moves': len(rb.get('moves', []))}
            _record_action(db, run, x['event_id'], 'readback', 'phase_readback',
                           device=device, evidence=snapshot)
        else:
            _record_action(db, run, x['event_id'], 'readback', rb['decision'],
                           device=device, evidence={'phase': rb.get('phase')})
        return rb

    if op == 'phase-attach':
        run, device = x['run'], x['device']
        dev = actuator.set_link(run, device, True, reason=x.get('reason', 'operator-reconnect'))
        _record_action(db, run, x['event_id'], 'attach', 'phase_attached',
                       device=device, verified_to=dev['real_phase'],
                       operator_epoch=dev['operator_epoch'],
                       evidence={'link': 'up', 'phase': dev['real_phase']})
        return actuator.readback(run, device)

    if op == 'phase-reconcile':
        run = x['run']
        action_id = x['action_id']
        act = one(db, 'SELECT * FROM phase_actions WHERE run=? AND action_id=?', (run, action_id))
        if not act:
            return {'decision': 'reconcile_unknown_action', 'action_id': action_id}
        dev = actuator.device(run, act['device']) if act['device'] else None
        rid = x.get('reconcile_id') or x['event_id']
        # The controller may only use actuator truth reachable through the
        # readback channel.  A down link leaves "move happened" vs "move did
        # not happen" indistinguishable even if the fixture database itself
        # retains a persisted row (that is the omniscient verifier's view).
        if not dev or dev['link'] != 'up':
            move = None
            finding = 'indistinguishable'
            decision = 'reconcile_indistinguishable'
            phase = dev['real_phase'] if dev else None
            evidence = {'reason': 'actuator unreachable; physical result cannot be distinguished',
                        'link': dev['link'] if dev else 'unknown'}
        else:
            move = one(db, 'SELECT * FROM pa_moves WHERE run=? AND move_id=?', (run, action_id))
            if move:
                finding = 'physically_executed'
                decision = 'reconciled_physically_executed'
                phase = move['to_phase']
                evidence = {'move_id': move['move_id'], 'from': move['from_phase'],
                            'to': move['to_phase'], 'ack': move['ack'], 'fault': move['fault']}
            else:
                finding = 'not_executed'
                decision = 'reconciled_not_executed'
                phase = dev['real_phase']
                evidence = {'reason': 'durable actuator timeline has no move for action',
                            'phase': phase}
        db.execute('INSERT INTO phase_reconciliations VALUES(?,?,?,?,?,?,?,?,?)',
                   (rid, run, action_id, act['device'], finding, phase,
                    move['move_id'] if move else None,
                    json.dumps(evidence, ensure_ascii=False),
                    one(db, 'SELECT COALESCE(MAX(tick),0) t FROM pa_timeline WHERE run=?',
                        (run,))['t']))
        _record_action(db, run, x['event_id'], 'reconcile', decision,
                      device=act['device'],
                      verified_to=phase if finding == 'physically_executed' else None,
                      evidence=evidence)
        return {'decision': decision, 'run': run, 'action_id': action_id,
                'finding': finding, 'actuator_phase': phase, 'evidence': evidence}

    if op == 'phase-supply-stop':
        run = x['run']
        contract, clocks = _load_run(db, run)
        device = x['device']
        dev = actuator.device(run, device)
        if not contract or not dev:
            return {'decision': 'supply_stop_unknown_target'}
        if contract['kind'] != 'short_stop':
            _record_action(db, run, x['action_id'], 'supply-stop', 'supply_stop_denied_contract',
                           device=device, evidence={'contract': contract['kind']})
            return {'decision': 'supply_stop_denied_contract', 'contract': contract['kind']}
        if device != contract['stop_device']:
            return {'decision': 'supply_stop_device_not_authorized', 'stop_device': contract['stop_device']}
        if dev['supply'] != 'serving':
            return {'decision': 'supply_stop_already_stopped'}
        seq, tick = actuator.timeline(run, 'supply-stop', device, ref=x['action_id'],
                                       detail={'reason': x.get('reason', 'signed-short-stop-contract')})
        db.execute("UPDATE pa_devices SET supply='stopped' WHERE run=? AND device=?", (run, device))
        iid = x.get('interval_id') or f'{run}-stop-{device}'
        db.execute('INSERT INTO phase_stop_intervals VALUES(?,?,?,?,?,?,?,?,?,?)',
                   (iid, run, device, tick, None, None, seq, None, 'open',
                    x.get('reason', 'signed short-stop contract')))
        _record_action(db, run, x['action_id'], 'supply-stop', 'supply_stopped', device=device,
                       tick=tick, evidence={'interval': iid, 'begin_tick': tick})
        return {'decision': 'supply_stopped', 'interval': iid, 'device': device, 'begin_tick': tick}

    if op == 'phase-supply-resume':
        run = x['run']
        contract, _ = _load_run(db, run)
        device = x['device']
        interval = one(db, 'SELECT * FROM phase_stop_intervals WHERE run=? AND device=? AND status=\'open\' ORDER BY rowid DESC LIMIT 1',
                       (run, device))
        if not contract or not interval:
            return {'decision': 'supply_resume_no_open_interval'}
        phases = actuator.phases(run)
        worst = max((abs(phases[d] - phases[e]) for i, d in enumerate(phases)
                     for e in list(phases)[i + 1:]), default=0)
        if worst > contract['max_diff']:
            _record_action(db, run, x['action_id'], 'supply-resume', 'resume_diff_denied',
                           device=device, diff_after=worst, post_phases=phases,
                           evidence={'max_diff': contract['max_diff']})
            return {'decision': 'resume_diff_denied', 'diff_after': worst,
                    'max_diff': contract['max_diff'], 'phases': phases}
        seq, tick = actuator.timeline(run, 'supply-resume', device, ref=x['action_id'],
                                      detail={'diff_before_resume': worst})
        duration = tick - (interval['begin_tick'] or tick)
        db.execute('UPDATE phase_stop_intervals SET end_tick=?,duration=?,end_seq=?,status=\'closed\' WHERE id=?',
                   (tick, duration, seq, interval['id']))
        db.execute("UPDATE pa_devices SET supply='serving' WHERE run=? AND device=?", (run, device))
        _record_action(db, run, x['action_id'], 'supply-resume', 'supply_resumed', device=device,
                       diff_after=worst, post_phases=phases, tick=tick,
                       evidence={'interval': interval['id'], 'duration_ticks': duration})
        return {'decision': 'supply_resumed', 'interval': interval['id'], 'duration_ticks': duration,
                'diff_after': worst, 'phases': phases}

    if op == 'phase-verify':
        run = x['run']
        contract, clocks = _load_run(db, run)
        if not contract or not clocks:
            return {'decision': 'phase_verify_missing_run'}
        devs = {d['device']: d for d in actuator.devices(run)}
        landings = []
        for c in clocks:
            d = devs[c['device']]
            landings.append({'device': c['device'], 'real_phase': d['real_phase'],
                             'target': c['target'], 'at_target': d['real_phase'] == c['target'],
                             'supply': d['supply'], 'link': d['link'],
                             'operator_epoch': d['operator_epoch']})
        phases = {k: v['real_phase'] for k, v in devs.items()}
        worst = max((abs(phases[d] - phases[e]) for i, d in enumerate(phases)
                     for e in list(phases)[i + 1:]), default=0)
        targets_ok = all(l['at_target'] for l in landings)
        diff_ok = worst <= contract['max_diff']
        decision = 'landings_verified' if targets_ok and diff_ok else 'landing_unverified'
        _record_action(db, run, x['event_id'], 'verify', decision, post_phases=phases,
                       diff_after=worst, evidence={'landings': landings, 'max_diff': contract['max_diff']})
        return {'decision': decision, 'run': run, 'landings': landings,
                'max_diff': contract['max_diff'], 'diff_after': worst}

    if op == 'phase-handover':
        run = x['run']
        device = x['device']
        contract, clocks = _load_run(db, run)
        clock = one(db, 'SELECT * FROM phase_clocks WHERE run=? AND device=?', (run, device))
        dev = actuator.device(run, device)
        if not dev or not clock:
            return {'decision': 'handover_unknown_target'}
        old_epoch = dev['operator_epoch']
        node_status = None
        node_epoch = None
        if clock['node']:
            epoch = one(db, 'SELECT * FROM clock_epochs WHERE node=?', (clock['node'],))
            if epoch:
                node_epoch, node_status = epoch['epoch'], epoch['status']
        new_epoch = int(x['new_epoch']) if x.get('new_epoch') is not None else (node_epoch or old_epoch + 1)
        move_refs = [m['move_id'] for m in actuator.moves(run, device)]
        hid = x.get('handover_id') or f'{run}-handover-{device}-{new_epoch}'
        tick = one(db, 'SELECT COALESCE(MAX(tick),0) t FROM pa_timeline WHERE run=?', (run,))['t']
        db.execute('INSERT INTO phase_handovers VALUES(?,?,?,?,?,?,?,?,?,?)',
                   (hid, run, device, clock['node'], old_epoch, new_epoch,
                    dev['real_phase'], json.dumps(move_refs, ensure_ascii=False),
                    node_status, tick))
        db.execute('UPDATE pa_devices SET operator_epoch=? WHERE run=? AND device=?',
                   (new_epoch, run, device))
        actuator.timeline(run, 'operator-handover', device, ref=hid,
                          detail={'old_epoch': old_epoch, 'new_epoch': new_epoch,
                                  'real_phase': dev['real_phase'], 'moves': move_refs,
                                  'node_status': node_status})
        _record_action(db, run, x['action_id'], 'handover', 'phase_handed_over',
                       device=device, verified_to=dev['real_phase'],
                       node_epoch=node_epoch, operator_epoch=new_epoch,
                       evidence={'handover': hid, 'old_epoch': old_epoch, 'new_epoch': new_epoch,
                                 'moves_handed': move_refs, 'node_status': node_status})
        return {'decision': 'phase_handed_over', 'handover_id': hid, 'device': device,
                'old_epoch': old_epoch, 'new_epoch': new_epoch, 'real_phase': dev['real_phase'],
                'moves_handed': move_refs, 'node_status': node_status}

    if op == 'phase-drill-finish':
        run = x['run']
        contract, clocks = _load_run(db, run)
        if not contract or not clocks:
            return {'decision': 'phase_finish_missing_run'}
        devs = actuator.devices(run)
        by_dev = {d['device']: d for d in devs}
        at_goal = all(by_dev[c['device']]['real_phase'] == c['target'] for c in clocks)
        all_serving = all(d['supply'] == 'serving' for d in devs)
        open_intervals = one(db, "SELECT COUNT(*) n FROM phase_stop_intervals WHERE run=? AND status='open'", (run,))['n']
        action_count = one(db, 'SELECT COUNT(*) n FROM phase_actions WHERE run=?', (run,))['n']
        within_budget = action_count <= contract['max_actions']
        ok = at_goal and all_serving and open_intervals == 0 and within_budget and len(clocks) <= MAX_CLOCKS
        decision = 'phase_drill_completed' if ok else 'phase_drill_incomplete'
        _record_action(db, run, x['event_id'], 'finish', decision,
                       evidence={'at_goal': at_goal, 'all_serving': all_serving,
                                 'open_intervals': open_intervals, 'action_count': action_count,
                                 'within_budget': within_budget})
        return {'decision': decision, 'run': run, 'at_goal': at_goal,
                'all_serving': all_serving, 'open_intervals': open_intervals,
                'action_count': action_count, 'within_budget': within_budget}

    return {'decision': 'unknown_operation'}
