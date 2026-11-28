"""Authorized shift schedules that plan a whole sample group before any pulse.

A cadence order binds one synthetic timer (bench id + expected divider
revision) to one separately submitted authorization contract.  The full
three-pulse route is proven without side effects against the provisioned
read table and the real cooldown waits it would trigger; only when the
whole shift can be delivered inside the contract are physical pulses
emitted, one per advance request, each immediately followed by one real
probe receipt.
"""
import json

from . import divider, probe
from .store import one

SCHEMA = """
CREATE TABLE IF NOT EXISTS cadence_orders(id TEXT PRIMARY KEY, timer TEXT, contract TEXT,
  max_gap INTEGER, forbidden TEXT, first_tick INTEGER, last_tick INTEGER, pulses INTEGER,
  revision INTEGER, plan TEXT, status TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS cadence_receipts(id TEXT PRIMARY KEY, ord TEXT, step INTEGER,
  pulse TEXT, sample TEXT, tick INTEGER, marker TEXT, ready INTEGER);
"""

CONTRACTS = {
    'near-equal-beat': {'max_gap': 3, 'forbidden': []},
    'isolation': {'max_gap': 4, 'forbidden': [5]},
}


def _plan_route(db, timer, budget, first_tick, last_tick, max_gap, forbidden):
    """Enumerate every legal pulse chain read-only; return the lexicographically
    smallest complete route plus every reason every chain failed."""
    reasons = set()

    def holds_at(tick):
        row = probe.get_hold(db, timer, tick)
        if not row:
            reasons.add('hold_missing:%d' % tick)
        return row

    if first_tick in forbidden:
        reasons.add('forbidden_tick:%d' % first_tick)
    if last_tick in forbidden:
        reasons.add('forbidden_tick:%d' % last_tick)
    if not holds_at(first_tick) or not holds_at(last_tick):
        return None, sorted(reasons)

    def search(tick, ready_at, used, route):
        if used == budget:
            if tick == last_tick:
                return list(route)
            reasons.add('terminal_miss:%d' % tick)
            return None
        for stride in divider.STRIDES:
            nxt = tick + stride
            if nxt > last_tick:
                reasons.add('beyond_last_tick:%d' % nxt)
                continue
            if nxt in forbidden:
                reasons.add('forbidden_tick:%d' % nxt)
                continue
            row = holds_at(nxt)
            if not row:
                continue
            if nxt < ready_at:
                reasons.add('probe_cooling:%d' % nxt)
                continue
            gap = nxt - tick
            if gap > max_gap:
                reasons.add('gap_exceeds_authorization:%d' % gap)
                continue
            found = search(nxt, nxt + row['cooldown'], used + 1, route + [nxt])
            if found:
                return found
        return None

    first = probe.get_hold(db, timer, first_tick)
    route = search(first_tick, first_tick + first['cooldown'], 1, [first_tick])
    return route, sorted(reasons)


def _get_order(db, order_id):
    return one(db, 'SELECT * FROM cadence_orders WHERE id=?', (order_id,))


def _receipts(db, order_id):
    return [dict(r) for r in db.execute('SELECT * FROM cadence_receipts WHERE ord=? ORDER BY step', (order_id,))]


def _halt(db, ordrow, reason, receipts=None):
    db.execute('UPDATE cadence_orders SET status=? , reason=? WHERE id=?', ('halted', reason, ordrow['id']))
    if receipts is None:
        receipts = _receipts(db, ordrow['id'])
    return {'decision': 'order_halted', 'order': ordrow['id'], 'reason': reason,
            'receipts': receipts, 'pulses_remaining': ordrow['pulses'] - len(receipts)}


def _open(db, x):
    if one(db, 'SELECT id FROM cadence_orders WHERE id=?', (x['id'],)):
        return {'decision': 'order_identity_conflict'}
    contract = CONTRACTS.get(x['contract'])
    if not contract:
        return {'decision': 'order_rejected', 'reason': ['unknown_contract:%s' % x['contract']]}
    if x['pulses'] != 3 or x['first_tick'] != 2 or x['last_tick'] != 8:
        return {'decision': 'order_rejected', 'reason': ['work_terms_violation']}
    head = divider.get_timer(db, x['timer'])
    if not head:
        return {'decision': 'order_rejected', 'reason': ['timer_unprovisioned']}
    if head['tick'] != 0:
        return {'decision': 'order_rejected', 'reason': ['timer_not_at_origin:%d' % head['tick']]}
    if head['revision'] != x['revision']:
        return {'decision': 'order_rejected', 'reason': ['revision_mismatch']}
    if not probe.holds(db, x['timer']):
        return {'decision': 'order_rejected', 'reason': ['read_table_empty']}
    max_gap = contract['max_gap']
    forbidden = list(contract['forbidden'])
    route, reasons = _plan_route(db, x['timer'], x['pulses'], x['first_tick'], x['last_tick'], max_gap, forbidden)
    plan = []
    if route:
        tick = 0
        for step, ptick in enumerate(route):
            stride = ptick - tick
            row = probe.get_hold(db, x['timer'], ptick)
            plan.append({'step': step, 'tick': ptick, 'stride': stride,
                         'marker': row['marker'], 'cooldown': row['cooldown'],
                         'ready': ptick + row['cooldown']})
            tick = ptick
    encoded_plan = json.dumps(plan, sort_keys=True)
    status = 'active' if route else 'rejected'
    db.execute('INSERT INTO cadence_orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
               (x['id'], x['timer'], x['contract'], max_gap, json.dumps(forbidden),
                x['first_tick'], x['last_tick'], x['pulses'], head['revision'],
                encoded_plan, status, json.dumps(reasons, sort_keys=True)))
    if not route:
        return {'decision': 'order_rejected', 'order': x['id'], 'reason': reasons,
                'pulses_emitted': 0}
    return {'decision': 'order_open', 'order': x['id'], 'contract': x['contract'],
            'revision': head['revision'], 'plan': plan}


def _advance(db, x):
    ordrow = _get_order(db, x['id'])
    if not ordrow:
        return {'decision': 'order_unknown'}
    receipts = _receipts(db, x['id'])
    if ordrow['status'] == 'rejected':
        return {'decision': 'order_rejected', 'order': x['id'],
                'reason': json.loads(ordrow['reason']), 'pulses_emitted': 0}
    if ordrow['status'] == 'complete':
        return {'decision': 'order_complete', 'order': x['id'], 'receipts': receipts}
    if ordrow['status'] == 'halted':
        return {'decision': 'order_halted', 'order': x['id'], 'reason': ordrow['reason'],
                'receipts': receipts,
                'pulses_remaining': ordrow['pulses'] - len(receipts)}
    step = len(receipts)
    if x['step'] != step:
        if 0 <= x['step'] < step:
            return {'decision': 'receipt_original', 'order': x['id'], 'receipt': receipts[x['step']]}
        return {'decision': 'step_out_of_order'}
    head = divider.get_timer(db, ordrow['timer'])
    if not head or head['revision'] != ordrow['revision']:
        return _halt(db, ordrow, 'divider_revision_changed')
    plan = json.loads(ordrow['plan'])
    target = plan[step]
    if head['tick'] != (0 if step == 0 else plan[step - 1]['tick']):
        return _halt(db, ordrow, 'divider_advanced_externally')
    pulse_id = '%s-pulse-%d' % (x['id'], step)
    sample_id = '%s-sample-%d' % (x['id'], step)
    if head['reload'] != target['stride']:
        result = divider.write_reload(db, ordrow['timer'], target['stride'])
        if result['decision'] != 'reload_set':
            return _halt(db, ordrow, 'reload_denied')
        head = divider.get_timer(db, ordrow['timer'])
        # The order's own authorized reload bumps the divider revision; keep the
        # order ledger in step so only another user's reload reads as drift.
        db.execute('UPDATE cadence_orders SET revision=? WHERE id=?', (head['revision'], x['id']))
        ordrow = _get_order(db, x['id'])
    pulsed = divider.write_pulse(db, {'id': pulse_id}, head)
    if pulsed['tick'] != target['tick']:
        return _halt(db, ordrow, 'pulse_off_plan:%d' % pulsed['tick'])
    pulse = divider.get_pulse(db, pulse_id)
    sampled = probe.write_sample(db, {'id': sample_id, 'timer': ordrow['timer'], 'pulse': pulse_id}, pulse)
    if sampled['decision'] != 'sampled':
        return _halt(db, ordrow, sampled['decision'])
    db.execute('INSERT INTO cadence_receipts VALUES (?,?,?,?,?,?,?,?)',
               (sample_id, x['id'], step, pulse_id, sample_id,
                sampled['tick'], sampled['marker'], sampled['ready']))
    receipts = _receipts(db, x['id'])
    if step + 1 == ordrow['pulses']:
        db.execute("UPDATE cadence_orders SET status='complete' WHERE id=?", (x['id'],))
        return {'decision': 'order_complete', 'order': x['id'], 'receipts': receipts}
    return {'decision': 'order_advanced', 'order': x['id'], 'step': step,
            'tick': sampled['tick'], 'marker': sampled['marker'], 'ready': sampled['ready'],
            'pulse': pulse_id, 'sample': sample_id, 'pulses_remaining': ordrow['pulses'] - len(receipts)}


def handle(db, x):
    if x['op'] == 'order-open':
        return _open(db, x)
    if x['op'] == 'order-advance':
        return _advance(db, x)
    return {'decision': 'unknown_operation'}
