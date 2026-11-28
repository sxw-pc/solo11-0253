"""Cross-generation maintenance quota ledger with replayable rollover.

This ledger sits beside the legacy ``window_budget`` blackout charge and never
alters its behaviour.  A maintenance segment may be observed through clock
pull-backs, so its physical placement is carried as a set of still-legal
trajectories.  Quota is committed against the worst-case union of ticks that
remains possible across every *jointly feasible* trajectory world; only a joint
end-to-end measurement settles the true physical span.

Recorders sharing a suspicious timing offset form an ``offset_group``: the
offset is one shared unknown, so trajectories of different segments in the same
group must use one consistent delta in any feasible world.  Enumerating each
segment independently would stitch together extreme spans that can never hold
at the same time.

Every adjustment is an immutable ledger entry: corrections and real rollovers
append new rows instead of rewriting historical occupancy.
"""
from itertools import product

from .store import one, rows

SCHEMA = """
CREATE TABLE IF NOT EXISTS maintenance_allowances(
    id TEXT PRIMARY KEY,node TEXT,policy TEXT,limit_ticks INTEGER,opened_at INTEGER
);
CREATE TABLE IF NOT EXISTS maintenance_segments(
    id TEXT PRIMARY KEY,allowance TEXT,node TEXT,epoch INTEGER,
    nominal_begin INTEGER,nominal_end INTEGER,state TEXT,recorder TEXT
);
CREATE TABLE IF NOT EXISTS maintenance_trajectories(
    segment TEXT,idx INTEGER,begin INTEGER,end INTEGER,offset_group TEXT,
    PRIMARY KEY(segment,idx)
);
CREATE TABLE IF NOT EXISTS maintenance_ledger(
    id TEXT PRIMARY KEY,allowance TEXT,segment TEXT,kind TEXT,ticks INTEGER,
    ref TEXT,at INTEGER,detail TEXT
);
CREATE TABLE IF NOT EXISTS maintenance_joint_measures(
    id TEXT PRIMARY KEY,allowance TEXT,segment TEXT,begin INTEGER,end INTEGER,
    recorder_a TEXT,recorder_b TEXT
);
"""

PROVISIONAL = 'provisional'
SETTLED = 'settled'
CORROBORATED = 'corroborated'
CARRIED = 'carried'
RESERVED = 'reserve'
RELEASED = 'reserve_release'
LIVE_STATES = (PROVISIONAL, SETTLED, CORROBORATED)


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _valid_trajectories(trajs):
    """Structural validation of one claim's candidate trajectories."""
    if not trajs or not isinstance(trajs, list):
        return False
    seen = set()
    group_length = {}
    for t in trajs:
        if not isinstance(t, dict):
            return False
        begin, end = t.get('begin'), t.get('end')
        if not _is_int(begin) or not _is_int(end) or end <= begin:
            return False
        if (begin, end, t.get('offset_group')) in seen:
            return False
        seen.add((begin, end, t.get('offset_group')))
        g = t.get('offset_group')
        if g is not None:
            # A shared offset is one unknown: every candidate under it must
            # describe the same physical duration, only shifted as a whole.
            length = end - begin
            if g in group_length and group_length[g] != length:
                return False
            group_length[g] = length
    return True


def _union_ticks(intervals):
    """Ticks covered by the union of half-open integer intervals."""
    if not intervals:
        return 0
    ordered = sorted(intervals)
    total = 0
    cur_b, cur_e = ordered[0]
    for b, e in ordered[1:]:
        if b <= cur_e:
            if e > cur_e:
                cur_e = e
        else:
            total += cur_e - cur_b
            cur_b, cur_e = b, e
    total += cur_e - cur_b
    return total


def _load_segments(db, allowance):
    """Load live segments with their trajectories as structured options."""
    raw = rows(
        db,
        """SELECT s.id seg_id,s.state,s.nominal_begin nominal,
                  t.begin tb,t.end te,t.offset_group grp
           FROM maintenance_segments s
           JOIN maintenance_trajectories t ON t.segment=s.id
           WHERE s.allowance=? AND s.state IN (?,?,?)
           ORDER BY s.id,t.idx""",
        (allowance, *LIVE_STATES))
    segs = {}
    for r in raw:
        seg = segs.setdefault(r['seg_id'], {
            'state': r['state'], 'nominal': r['nominal'], 'trajs': []})
        seg['trajs'].append({
            'begin': r['tb'], 'end': r['te'], 'group': r['grp'],
            'delta': r['tb'] - r['nominal']})
    return segs


def _group_domains(segs):
    """Intersect per-segment delta sets: a group offset must fit every segment."""
    domains = {}
    for seg in segs.values():
        local = {}
        for tr in seg['trajs']:
            if tr['group'] is not None:
                local.setdefault(tr['group'], set()).add(tr['delta'])
        for g, deltas in local.items():
            domains[g] = deltas if g not in domains else domains[g] & deltas
    return domains


def _worst_case_union(db, allowance, candidate=None):
    """Max union size over every jointly feasible trajectory world.

    ``candidate`` is an optional pseudo-segment dict (nominal, trajs) included
    in the enumeration but not yet persisted.  Corroborated segments occupy no
    ticks of their own; they still constrain the shared offset domains.  Each
    segment's candidate trajectories are mutually exclusive physical worlds,
    including ungrouped ones, so they are enumerated independently.
    """
    segs = _load_segments(db, allowance)
    if candidate is not None:
        segs['__candidate__'] = {
            'state': PROVISIONAL, 'nominal': candidate['nominal'],
            'trajs': [{'begin': t['begin'], 'end': t['end'],
                       'group': t.get('offset_group'),
                       'delta': t['begin'] - candidate['nominal']} for t in candidate['trajs']]}
    domains = _group_domains(segs)
    if any(not d for d in domains.values()):
        # Stored state can never reach this: intake rejects disjoint domains.
        return 0
    groups = sorted(domains)
    worst = 0
    for assignment in product(*(sorted(domains[g]) for g in groups)):
        chosen = dict(zip(groups, assignment))
        # One option list per occupying segment: each list holds the mutually
        # exclusive intervals still legal under this shared-offset assignment.
        options = []
        for seg in segs.values():
            if seg['state'] == CORROBORATED:
                continue
            if seg['state'] == SETTLED:
                tr = seg['trajs'][0]
                options.append([(tr['begin'], tr['end'])])
                continue
            choices = []
            for tr in seg['trajs']:
                if tr['group'] is None or chosen[tr['group']] == tr['delta']:
                    choices.append((tr['begin'], tr['end']))
            if choices:
                options.append(choices)
        for picked in product(*options):
            size = _union_ticks(picked)
            if size > worst:
                worst = size
    return worst


def _booked(db, allowance):
    """Worst-case ticks the allowance must still honour on every legal world."""
    return _worst_case_union(db, allowance)


def _group_compatible(db, allowance, nominal_begin, trajs):
    """Reject a claim whose group deltas cannot coexist with stored evidence."""
    domains = _group_domains(_load_segments(db, allowance))
    local = {}
    for t in trajs:
        g = t.get('offset_group')
        if g is not None:
            local.setdefault(g, set()).add(t['begin'] - nominal_begin)
    for g, deltas in local.items():
        if g in domains and not (domains[g] & deltas):
            return False
    return True


def _carried_out(db, allowance):
    return one(
        db,
        "SELECT COALESCE(SUM(ticks),0) n FROM maintenance_ledger "
        "WHERE allowance=? AND kind=?", (allowance, CARRIED))['n']


def _reserve_held(db, allowance):
    return one(
        db,
        "SELECT COALESCE(SUM(CASE WHEN kind=? THEN ticks WHEN kind=? THEN -ticks ELSE 0 END),0) n "
        "FROM maintenance_ledger WHERE allowance=? AND kind IN (?,?)",
        (RESERVED, RELEASED, allowance, RESERVED, RELEASED))['n']


def _spendable(db, allowance_row):
    spendable = (allowance_row['limit_ticks']
                 - _booked(db, allowance_row['id'])
                 - _carried_out(db, allowance_row['id']))
    if allowance_row['policy'] == 'assured':
        spendable -= _reserve_held(db, allowance_row['id'])
    return spendable


def _insert_ledger(db, item, allowance, segment, kind, ticks, ref='', detail=''):
    db.execute('INSERT INTO maintenance_ledger VALUES(?,?,?,?,?,?,?,?)',
               (item['id'], allowance, segment, kind, ticks, ref,
                item.get('at', 0), detail))


def handle(db, x):
    op = x['op']
    if op == 'maintenance-allowance':
        node = one(db, 'SELECT id FROM nodes WHERE id=?', (x['node'],))
        if not node or not _is_int(x.get('ticks')) or x['ticks'] <= 0:
            return {'decision': 'maintenance_allowance_denied'}
        if x.get('policy') not in ('measured', 'assured'):
            return {'decision': 'maintenance_allowance_denied'}
        if one(db, 'SELECT id FROM maintenance_allowances WHERE id=?', (x['id'],)):
            return {'decision': 'maintenance_allowance_reused'}
        db.execute('INSERT INTO maintenance_allowances VALUES(?,?,?,?,?)',
                   (x['id'], node['id'], x['policy'], x['ticks'], x.get('at', 0)))
        return {'decision': 'maintenance_allowance_open', 'spendable': x['ticks']}

    if op == 'maintenance-claim':
        a = one(db, 'SELECT * FROM maintenance_allowances WHERE id=?', (x['allowance'],))
        if not a:
            return {'decision': 'maintenance_claim_denied'}
        if one(db, 'SELECT id FROM maintenance_segments WHERE id=?', (x['id'],)):
            return {'decision': 'maintenance_segment_replayed'}
        epoch = one(db, 'SELECT * FROM clock_epochs WHERE node=?', (a['node'],))
        if not epoch or epoch['status'] != 'trusted':
            return {'decision': 'maintenance_node_fenced'}
        if x.get('node') is not None and x['node'] != a['node']:
            return {'decision': 'maintenance_wrong_node'}
        if (not _is_int(x.get('nominal_begin')) or not _is_int(x.get('nominal_end'))
                or x['nominal_end'] <= x['nominal_begin']):
            return {'decision': 'maintenance_claim_denied'}
        trajs = x.get('trajectories')
        if not _valid_trajectories(trajs):
            return {'decision': 'maintenance_trajectory_infeasible'}
        if not _group_compatible(db, a['id'], x['nominal_begin'], trajs):
            # Extreme spans stitched from one shared suspicious offset cannot
            # hold simultaneously, so the combined world is infeasible.
            return {'decision': 'maintenance_trajectory_infeasible'}
        before = _booked(db, a['id'])
        after = _worst_case_union(
            db, a['id'], candidate={'nominal': x['nominal_begin'], 'trajs': trajs})
        marginal = after - before
        if marginal <= 0:
            # Same physical interval on the timeline: corroborating evidence
            # only; those ticks are already occupied, never charge twice.
            state = CORROBORATED
        elif marginal > _spendable(db, a):
            return {'decision': 'maintenance_quota_exhausted'}
        else:
            state = PROVISIONAL
        db.execute('INSERT INTO maintenance_segments VALUES(?,?,?,?,?,?,?,?)',
                   (x['id'], a['id'], a['node'], epoch['epoch'],
                    x['nominal_begin'], x['nominal_end'], state, x.get('recorder', '')))
        for idx, t in enumerate(trajs):
            db.execute('INSERT INTO maintenance_trajectories VALUES(?,?,?,?,?)',
                       (x['id'], idx, t['begin'], t['end'], t.get('offset_group')))
        if state == PROVISIONAL:
            _insert_ledger(db, x, a['id'], x['id'], PROVISIONAL, marginal,
                           detail='worst_case_union')
            return {'decision': 'maintenance_claimed', 'booked': marginal,
                    'trajectories': len(trajs), 'spendable': _spendable(db, a)}
        return {'decision': 'maintenance_corroborated', 'charged': 0,
                'trajectories': len(trajs), 'spendable': _spendable(db, a)}

    if op == 'maintenance-joint-measure':
        a = one(db, 'SELECT * FROM maintenance_allowances WHERE id=?', (x['allowance'],))
        seg = one(db, 'SELECT * FROM maintenance_segments WHERE id=?', (x['segment'],)) if a else None
        if not seg or seg['allowance'] != a['id'] or seg['state'] != PROVISIONAL:
            return {'decision': 'joint_measure_denied'}
        if not _is_int(x.get('begin')) or not _is_int(x.get('end')) or x['end'] <= x['begin']:
            return {'decision': 'joint_measure_denied'}
        match = rows(
            db,
            'SELECT idx,offset_group FROM maintenance_trajectories '
            'WHERE segment=? AND begin=? AND end=?',
            (seg['id'], x['begin'], x['end']))
        if not match:
            # A joint measurement cannot invent a placement no surviving
            # recorder trajectory ever allowed.
            return {'decision': 'joint_measure_untraced'}
        group = match[0]['offset_group']
        settled_delta = x['begin'] - seg['nominal_begin']
        db.execute('INSERT INTO maintenance_joint_measures VALUES(?,?,?,?,?,?,?)',
                   (x['id'], a['id'], seg['id'], x['begin'], x['end'],
                    x.get('recorder_a', ''), x.get('recorder_b', '')))
        booked_before = _booked(db, a['id'])
        db.execute('UPDATE maintenance_segments SET state=? WHERE id=?', (SETTLED, seg['id']))
        db.execute('DELETE FROM maintenance_trajectories WHERE segment=? AND idx<>?',
                   (seg['id'], match[0]['idx']))
        if group is not None:
            # The shared offset is now known: every segment in the group loses
            # the trajectories that implied a different delta.
            doomed = rows(
                db,
                """SELECT t.rowid rid FROM maintenance_trajectories t
                   JOIN maintenance_segments s ON s.id=t.segment
                   WHERE t.offset_group=? AND t.segment<>? AND s.allowance=?
                     AND (t.begin - s.nominal_begin)<>?""",
                (group, seg['id'], a['id'], settled_delta))
            for r in doomed:
                db.execute('DELETE FROM maintenance_trajectories WHERE rowid=?', (r['rid'],))
        booked_after = _booked(db, a['id'])
        refund = booked_before - booked_after
        if refund < 0:
            # Settling evidence can only narrow uncertainty.
            return {'decision': 'joint_measure_denied'}
        if refund > 0:
            _insert_ledger(db, x, a['id'], seg['id'], 'correction', -refund,
                           ref=seg['id'], detail='joint_measure_refund')
        return {'decision': 'joint_measured', 'actual_ticks': x['end'] - x['begin'],
                'correction': refund, 'spendable': _spendable(db, a)}

    if op == 'maintenance-carry':
        a = one(db, 'SELECT * FROM maintenance_allowances WHERE id=?', (x['allowance'],))
        if not a or not _is_int(x.get('ticks')) or x['ticks'] <= 0:
            return {'decision': 'maintenance_carry_denied'}
        if one(db, 'SELECT id FROM maintenance_ledger WHERE id=?', (x['id'],)):
            return {'decision': 'maintenance_carry_replayed'}
        # Spendable already reserves the worst-case union over every still-legal
        # trajectory world, so the carried ticks are honoured on all of them;
        # candidate trajectories elsewhere keep their own margin automatically.
        if x['ticks'] > _spendable(db, a):
            return {'decision': 'maintenance_carry_denied'}
        if a['policy'] == 'assured':
            # Continuous assurance keeps the rollover inside the original
            # account as a liability until a replacement trust root arrives.
            _insert_ledger(db, x, a['id'], '', RESERVED, x['ticks'],
                           detail='assurance_liability')
            return {'decision': 'maintenance_reserved', 'ticks': x['ticks'],
                    'spendable': _spendable(db, a)}
        _insert_ledger(db, x, a['id'], '', CARRIED, x['ticks'],
                       detail='rollover_to_next_shift')
        return {'decision': 'maintenance_carried', 'ticks': x['ticks'],
                'spendable': _spendable(db, a)}

    if op == 'maintenance-reserve-release':
        a = one(db, 'SELECT * FROM maintenance_allowances WHERE id=?', (x['allowance'],))
        if not a or a['policy'] != 'assured':
            return {'decision': 'reserve_release_denied'}
        held = _reserve_held(db, a['id'])
        if held <= 0 or not x.get('replacement_evidence'):
            return {'decision': 'reserve_release_denied'}
        ticks = held if x.get('ticks') is None else x['ticks']
        if not _is_int(ticks) or ticks <= 0 or ticks > held:
            return {'decision': 'reserve_release_denied'}
        _insert_ledger(db, x, a['id'], '', RELEASED, ticks,
                       ref=x['replacement_evidence'], detail='trust_root_replaced')
        _insert_ledger(db, dict(x, id=x['id'] + '-carry'), a['id'], '', CARRIED, ticks,
                       ref=x['replacement_evidence'], detail='rollover_after_release')
        return {'decision': 'maintenance_carried', 'ticks': ticks,
                'spendable': _spendable(db, a)}

    if op == 'maintenance-correction':
        a = one(db, 'SELECT * FROM maintenance_allowances WHERE id=?', (x['allowance'],))
        seg = one(db, 'SELECT * FROM maintenance_segments WHERE id=?', (x['segment'],)) if a else None
        if not seg or seg['allowance'] != a['id'] or seg['state'] != SETTLED:
            return {'decision': 'correction_denied'}
        if not _is_int(x.get('ticks')) or x['ticks'] <= 0:
            return {'decision': 'correction_denied'}
        prior_refunds = one(
            db,
            "SELECT COALESCE(SUM(-ticks),0) n FROM maintenance_ledger "
            "WHERE segment=? AND kind='correction'", (seg['id'],))['n']
        booked_charge = one(
            db,
            "SELECT ticks FROM maintenance_ledger WHERE segment=? AND kind=?",
            (seg['id'], PROVISIONAL))
        if not booked_charge or prior_refunds + x['ticks'] > booked_charge['ticks']:
            # A correction can never erase more than the historical occupancy.
            return {'decision': 'correction_denied'}
        _insert_ledger(db, x, a['id'], seg['id'], 'correction', -x['ticks'],
                       ref=x.get('reason', 'manual_reconciliation'),
                       detail='traceable_correction')
        return {'decision': 'correction_posted', 'ticks': x['ticks'],
                'spendable': _spendable(db, a)}

    if op == 'maintenance-inspect':
        a = one(db, 'SELECT * FROM maintenance_allowances WHERE id=?', (x['allowance'],))
        if not a:
            return {'decision': 'maintenance_allowance_unknown'}
        live = rows(
            db,
            "SELECT s.id FROM maintenance_segments s WHERE s.allowance=? AND s.state IN (?,?)",
            (a['id'], PROVISIONAL, SETTLED))
        trajectories = 0
        for s in live:
            trajectories += len(rows(
                db, 'SELECT idx FROM maintenance_trajectories WHERE segment=?', (s['id'],)))
        return {
            'decision': 'maintenance_balance',
            'policy': a['policy'],
            'limit': a['limit_ticks'],
            'booked': _booked(db, a['id']),
            'carried_out': _carried_out(db, a['id']),
            'reserve_held': _reserve_held(db, a['id']) if a['policy'] == 'assured' else 0,
            'spendable': _spendable(db, a),
            'open_trajectories': trajectories,
            'segments': len(live),
        }
    return {'decision': 'unknown_operation'}
