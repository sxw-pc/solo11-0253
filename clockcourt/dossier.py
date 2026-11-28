"""Self-contained, replayable investigation dossiers for timeout evidence.

A dossier is a single binary file that a receiver decodes from zero: it carries
the time-source roots with their generations, every admitted slice (original,
diff or independent complete), the duration questions and any root revocations.
Revocation is an append-only record: one read of one file invalidates every
dependent slice at the same time, so affected originals and diffs can never be
counted as independent failures file by file.

Wire framing (all integers big-endian)::

    file   := header record*
    header := b"CKDV" version quota cap          (4s B B B)
    record := type length crc32 body             (B H I) where crc covers body
    root   := name(ln) generation(I)
    slice  := name(ln) kind(ln) flag(B) root(ln) generation(I)
              base_mark(ln) payload_len(H) payload mark_count(B) mark*
    mark   := name(ln) kind(ln) device(ln)
    question := name(ln) device(ln) begin(ln) end(ln) expected(I) active(i)
    revoke := root(ln) new_generation(I) reason(ln)

Each slice owns exactly one payload byte string (a diff slice stores a single
signed delta byte there), so the admitted byte count is the sum of payload
lengths with no double counting of shared bases.
"""
import json
import struct
import zlib
from pathlib import Path

MAGIC = b'CKDV'
VERSION = 1
HEADER = struct.Struct('>4sBBB')
RECORD = struct.Struct('>BHI')

T_ROOT, T_SLICE, T_QUESTION, T_REVOKE = 1, 2, 3, 4
ORIGINAL, DIFF, COMPLETE = 'original', 'diff', 'complete'
QUESTION_ACTIVE, QUESTION_PENDING = 1, 0

# Synthetic exercise limits: two questions, eight slices, <=15 byte payloads.
MAX_QUESTIONS = 2
MAX_SLICES = 8
MAX_PAYLOAD_CAP = 15
INDEPENDENT_GENERATION = 0


class DossierError(Exception):
    """Base class for dossier build and read failures."""


class DossierFormatError(DossierError):
    """The file cannot be parsed as a dossier."""


class DossierIntegrityError(DossierError):
    """A record fails its CRC check."""


class DossierBudgetError(DossierError):
    """The admitted payload would exceed the receiver quota."""


class DossierStaleReference(DossierError):
    """A diff points at a missing or older-generation base mark."""


def _enc_str(value):
    raw = value.encode('utf-8')
    if len(raw) > 255:
        raise DossierFormatError('string too long')
    return bytes([len(raw)]) + raw


def _dec_str(buf, off):
    n = buf[off]
    off += 1
    return buf[off:off + n].decode('utf-8'), off + n


def _wrap(rtype, body):
    crc = zlib.crc32(bytes([rtype]) + struct.pack('>H', len(body)) + body) & 0xffffffff
    return RECORD.pack(rtype, len(body), crc) + body


def _slice_body(spec):
    body = _enc_str(spec['id']) + _enc_str(spec['kind'])
    body += bytes([1 if spec['independent'] else 0])
    body += _enc_str(spec.get('root') or '')
    body += struct.pack('>I', spec.get('generation', INDEPENDENT_GENERATION))
    body += _enc_str(spec.get('base_mark') or '')
    body += struct.pack('>H', len(spec['payload'])) + spec['payload']
    body += bytes([len(spec['marks'])])
    for mark_id, kind, device in spec['marks']:
        body += _enc_str(mark_id) + _enc_str(kind) + _enc_str(device)
    return body


def _question_body(question):
    body = _enc_str(question['id']) + _enc_str(question['device'])
    body += _enc_str(question['begin_mark']) + _enc_str(question['end_mark'])
    body += struct.pack('>Ii', question['expected'],
                        QUESTION_ACTIVE if question.get('active', True) else QUESTION_PENDING)
    return body


def _read_records(blob):
    if len(blob) < HEADER.size:
        raise DossierFormatError('truncated header')
    magic, version, quota, cap = HEADER.unpack(blob[:HEADER.size])
    if magic != MAGIC:
        raise DossierFormatError('bad magic')
    if version != VERSION:
        raise DossierFormatError('unsupported version')
    off, records = HEADER.size, []
    while off < len(blob):
        if off + RECORD.size > len(blob):
            raise DossierFormatError('truncated record header')
        rtype, length, crc = RECORD.unpack(blob[off:off + RECORD.size])
        body = blob[off + RECORD.size:off + RECORD.size + length]
        if len(body) != length:
            raise DossierFormatError('truncated record body')
        if (zlib.crc32(bytes([rtype]) + struct.pack('>H', length) + body) & 0xffffffff) != crc:
            raise DossierIntegrityError('record CRC mismatch')
        records.append((rtype, body))
        off += RECORD.size + length
    return quota, cap, records


def _decode_complete(payload, mark_ids):
    if len(payload) == 7:
        # Independent basis, two marks: mapped(2)+delta(1) each, shared tick(1).
        b_mapped, b_delta, e_mapped, e_delta, _tick = struct.unpack('>HBHBB', payload)
        values = [b_mapped, e_mapped]
    elif len(payload) == 6:
        # Two mapped times (2B each), a shared tick (1B) and an end delta (1B).
        b_mapped, e_mapped, _tick, _delta = struct.unpack('>HHBB', payload)
        values = [b_mapped, e_mapped]
    elif len(payload) == 2:
        # One shared one-byte mapped basis; the end mark is basis + delta.
        mapped, delta = struct.unpack('>BB', payload)
        values = [mapped, mapped + delta]
    else:
        raise DossierFormatError('complete slice payload must be 2, 6 or 7 bytes')
    return dict(zip(mark_ids, values))


def exposure_close(begin, end):
    """Shared exposure-close semantics: same device, begin/end kinds, ordered."""
    if begin['kind'] != 'begin' or end['kind'] != 'end':
        return None, 'exposure_incomplete'
    if begin['device'] != end['device']:
        return None, 'exposure_incomplete'
    if end['mapped'] < begin['mapped']:
        return None, 'exposure_incomplete'
    return end['mapped'] - begin['mapped'], None


class DossierBuilder:
    """Accumulate roots, slices and questions, then seal one binary dossier."""

    def __init__(self, path, quota=10, cap=MAX_PAYLOAD_CAP):
        if cap > MAX_PAYLOAD_CAP or quota <= 0 or quota > cap:
            raise DossierFormatError('invalid quota or cap')
        self.path = Path(path)
        self.quota = quota
        self.cap = cap
        self.roots = []
        self.slices = []
        self.questions = []
        self._mark_owner = {}

    def declare_root(self, root_id, generation):
        if any(name == root_id for name, _ in self.roots):
            raise DossierFormatError('duplicate root %s' % root_id)
        self.roots.append((root_id, generation))

    def add_slice(self, spec):
        if len(self.slices) >= MAX_SLICES:
            raise DossierBudgetError('synthetic limit: at most %d slices' % MAX_SLICES)
        payload = spec['payload']
        if not isinstance(payload, (bytes, bytearray)) or not payload:
            raise DossierBudgetError('a slice must carry real base bytes, not a bare index')
        if len(payload) > self.cap:
            raise DossierBudgetError('payload %d exceeds per-slice cap %d' % (len(payload), self.cap))
        independent = bool(spec['independent'])
        if independent and spec.get('root'):
            raise DossierFormatError('independent slices cannot cite a time-source root')
        if not independent and not spec.get('root'):
            raise DossierFormatError('dependent slices must cite a time-source root')
        if spec['kind'] == DIFF:
            if len(payload) != 1:
                raise DossierFormatError('diff slices carry exactly one signed delta byte')
            if not spec.get('base_mark'):
                raise DossierFormatError('diff slices require a base mark')
        if spec['kind'] == COMPLETE and not independent:
            raise DossierFormatError('complete slices are independent evidence')
        for mark_id, _kind, _device in spec['marks']:
            if mark_id in self._mark_owner:
                raise DossierFormatError('duplicate mark %s' % mark_id)
            self._mark_owner[mark_id] = spec['id']
        record = dict(spec)
        record['payload'] = bytes(payload)
        record.setdefault('generation', INDEPENDENT_GENERATION if independent else 1)
        self.slices.append(record)

    def add_question(self, question):
        if len(self.questions) >= MAX_QUESTIONS:
            raise DossierBudgetError('synthetic limit: at most %d questions' % MAX_QUESTIONS)
        self.questions.append(dict(question))

    def payload_bytes(self):
        return sum(len(spec['payload']) for spec in self.slices)

    def _check_references(self):
        root_gens = {name: generation for name, generation in self.roots}
        for spec in self.slices:
            if not spec['independent'] and spec['root'] not in root_gens:
                raise DossierStaleReference('slice %s cites undeclared root %s'
                                            % (spec['id'], spec['root']))
            if spec['kind'] != DIFF:
                continue
            owner = self._mark_owner.get(spec['base_mark'])
            if owner is None:
                raise DossierStaleReference('slice %s base mark %s is not in the dossier'
                                            % (spec['id'], spec['base_mark']))
            base = next(item for item in self.slices if item['id'] == owner)
            if base['independent'] != spec['independent']:
                raise DossierStaleReference('slice %s mixes independent and rooted bases' % spec['id'])
            if not spec['independent'] and (base['root'] != spec['root'] or
                                            base.get('generation', 1) != spec.get('generation', 1)):
                raise DossierStaleReference('slice %s references an older generation of %s'
                                            % (spec['id'], spec['root']))

    def seal(self, strict=True):
        if strict:
            self._check_references()
        if self.payload_bytes() > self.quota:
            raise DossierBudgetError('payload %d exceeds receiver quota %d'
                                     % (self.payload_bytes(), self.quota))
        blob = HEADER.pack(MAGIC, VERSION, self.quota, self.cap)
        for root_id, generation in self.roots:
            blob += _wrap(T_ROOT, _enc_str(root_id) + struct.pack('>I', generation))
        for spec in self.slices:
            blob += _wrap(T_SLICE, _slice_body(spec))
        for question in self.questions:
            blob += _wrap(T_QUESTION, _question_body(question))
        self.path.write_bytes(blob)
        return self.summary()

    def summary(self):
        return {'path': str(self.path), 'quota': self.quota, 'cap': self.cap,
                'payload_bytes': self.payload_bytes(),
                'slice_ids': [spec['id'] for spec in self.slices],
                'question_ids': [q['id'] for q in self.questions]}


def append_revocation(path, root_id, new_generation, reason='source-revoke'):
    """Append a root revocation; the next read adjudicates every dependent slice."""
    blob = Path(path).read_bytes()
    _quota, _cap, records = _read_records(blob)
    current = None
    for rtype, body in records:
        if rtype == T_ROOT:
            name, off = _dec_str(body, 0)
            if name == root_id:
                current = struct.unpack('>I', body[off:off + 4])[0]
    if current is None:
        raise DossierFormatError('unknown root %s' % root_id)
    if new_generation <= current:
        raise DossierFormatError('revocation must advance the generation')
    body = _enc_str(root_id) + struct.pack('>I', new_generation) + _enc_str(reason)
    Path(path).write_bytes(blob + _wrap(T_REVOKE, body))
    return str(path)


def _parse_slice(body):
    spec, off = {}, 0
    spec['id'], off = _dec_str(body, off)
    spec['kind'], off = _dec_str(body, off)
    spec['independent'] = bool(body[off]); off += 1
    root, off = _dec_str(body, off)
    spec['root'] = root or None
    spec['generation'] = struct.unpack('>I', body[off:off + 4])[0]; off += 4
    base, off = _dec_str(body, off)
    spec['base_mark'] = base or None
    length = struct.unpack('>H', body[off:off + 2])[0]; off += 2
    spec['payload'] = body[off:off + length]; off += length
    count = body[off]; off += 1
    spec['marks'] = []
    for _ in range(count):
        mark_id, off = _dec_str(body, off)
        kind, off = _dec_str(body, off)
        device, off = _dec_str(body, off)
        spec['marks'].append({'id': mark_id, 'kind': kind, 'device': device})
    return spec


def _parse_question(body):
    off = 0
    qid, off = _dec_str(body, off)
    device, off = _dec_str(body, off)
    begin, off = _dec_str(body, off)
    end, off = _dec_str(body, off)
    expected, active = struct.unpack('>Ii', body[off:off + 8])
    return {'id': qid, 'device': device, 'begin_mark': begin, 'end_mark': end,
            'expected': expected, 'active': active == QUESTION_ACTIVE}


def read_dossier(path):
    """Decode the file from zero and adjudicate every question and root."""
    blob = Path(path).read_bytes()
    quota, cap, records = _read_records(blob)
    roots, slices, questions, revocations = {}, [], [], []
    for rtype, body in records:
        if rtype == T_ROOT:
            name, off = _dec_str(body, 0)
            generation = struct.unpack('>I', body[off:off + 4])[0]
            roots[name] = {'generation': generation, 'revoked': False, 'revoked_generation': None}
        elif rtype == T_SLICE:
            slices.append(_parse_slice(body))
        elif rtype == T_QUESTION:
            questions.append(_parse_question(body))
        elif rtype == T_REVOKE:
            name, off = _dec_str(body, 0)
            new_generation = struct.unpack('>I', body[off:off + 4])[0]
            reason, _ = _dec_str(body, off + 4)
            revocations.append({'root': name, 'generation': new_generation, 'reason': reason})
            if name in roots:
                roots[name]['revoked'] = True
                roots[name]['revoked_generation'] = new_generation

    mark_index = {mark['id']: (spec, mark) for spec in slices for mark in spec['marks']}

    def slice_validity(spec, seen=None):
        seen = seen or set()
        if spec['id'] in seen:
            raise DossierFormatError('reference cycle at %s' % spec['id'])
        seen.add(spec['id'])
        if spec['independent']:
            return True, None
        root = roots.get(spec['root'])
        if root is None:
            return False, 'stale_reference'
        # A slice sealed by an older generation was never part of this root.
        if spec['generation'] != root['generation']:
            return False, 'stale_reference'
        if root['revoked']:
            return False, 'root_revoked'
        if spec['kind'] == DIFF:
            entry = mark_index.get(spec['base_mark'])
            if entry is None:
                return False, 'stale_reference'
            base_spec = entry[0]
            if base_spec['independent'] != spec['independent']:
                return False, 'stale_reference'
            ok, reason = slice_validity(base_spec, seen)
            if not ok:
                return False, reason
        return True, None

    def mapped_time(mark_id, stack=()):
        if mark_id in stack:
            raise DossierFormatError('reference cycle at mark %s' % mark_id)
        if mark_id not in mark_index:
            raise DossierStaleReference('mark %s is not in the dossier' % mark_id)
        spec, _mark = mark_index[mark_id]
        if spec['kind'] == ORIGINAL:
            mapped, _tick = struct.unpack('>HH', spec['payload'])
            return mapped
        if spec['kind'] == COMPLETE:
            values = _decode_complete(spec['payload'], [m['id'] for m in spec['marks']])
            return values[mark_id]
        # DIFF: resolve the referenced base mark and add the signed delta byte.
        base_mapped = mapped_time(spec['base_mark'], stack + (mark_id,))
        delta = struct.unpack('>b', spec['payload'])[0]
        return base_mapped + delta

    slice_reports = []
    for spec in slices:
        valid, reason = (True, None) if spec['independent'] else slice_validity(spec)
        slice_reports.append({'id': spec['id'], 'kind': spec['kind'],
                              'independent': spec['independent'], 'root': spec.get('root'),
                              'generation': spec['generation'],
                              'payload_bytes': len(spec['payload']),
                              'valid': valid, 'reason': reason})

    question_reports = []
    for question in questions:
        report = {'id': question['id'], 'active': question['active'],
                  'decision': 'unanswered', 'duration': None, 'reason': None}
        if not question['active']:
            report['reason'] = 'question_pending'
            question_reports.append(report)
            continue
        begin_entry = mark_index.get(question['begin_mark'])
        end_entry = mark_index.get(question['end_mark'])
        if not begin_entry or not end_entry:
            report['reason'] = 'exposure_incomplete'
            question_reports.append(report)
            continue
        begin_spec, begin_mark = begin_entry
        end_spec, end_mark = end_entry
        begin_ok, begin_reason = (True, None) if begin_spec['independent'] else slice_validity(begin_spec)
        end_ok, end_reason = (True, None) if end_spec['independent'] else slice_validity(end_spec)
        if not begin_ok or not end_ok:
            report['reason'] = begin_reason or end_reason
            question_reports.append(report)
            continue
        begin = {'kind': begin_mark['kind'], 'device': begin_mark['device'],
                 'mapped': mapped_time(begin_mark['id'])}
        end = {'kind': end_mark['kind'], 'device': end_mark['device'],
               'mapped': mapped_time(end_mark['id'])}
        duration, reason = exposure_close(begin, end)
        if reason:
            report['reason'] = reason
        else:
            report['decision'] = 'answered'
            report['duration'] = duration
            report['matches_expected'] = duration == question['expected']
        question_reports.append(report)

    payload_bytes = sum(item['payload_bytes'] for item in slice_reports)
    return {
        'path': str(path), 'version': VERSION, 'quota': quota, 'cap': cap,
        'file_bytes': len(blob), 'payload_bytes': payload_bytes,
        'within_quota': payload_bytes <= quota,
        'roots': [dict(id=name, **state) for name, state in sorted(roots.items())],
        'revocations': revocations,
        'slices': slice_reports,
        'questions': question_reports,
        'answered': [q['id'] for q in question_reports if q['decision'] == 'answered'],
        'unanswered': [q['id'] for q in question_reports if q['decision'] == 'unanswered'],
    }


def load_catalog(path):
    catalog = json.loads(Path(path).read_text(encoding='utf-8'))
    if len(catalog['slices']) > MAX_SLICES or len(catalog['questions']) > MAX_QUESTIONS:
        raise DossierFormatError('synthetic exercise exceeds two questions or eight slices')
    for spec in catalog['slices']:
        spec['payload'] = bytes.fromhex(spec.pop('payload_hex'))
        spec['marks'] = [(mark_id, kind) for mark_id, kind in spec['marks']]
        if not spec['payload']:
            raise DossierFormatError('slice %s is an index without a base payload' % spec['id'])
    if any(len(spec['payload']) > MAX_PAYLOAD_CAP for spec in catalog['slices']):
        raise DossierFormatError('synthetic payload exceeds %d bytes' % MAX_PAYLOAD_CAP)
    return catalog


def _slice_spec(catalog, slice_id, device, base_mark=None):
    src = next(item for item in catalog['slices'] if item['id'] == slice_id)
    marks = [(mark_id, kind, device) for mark_id, kind in src['marks']]
    spec = {'id': src['id'], 'kind': src['kind'], 'independent': src['independent'],
            'root': src['root'], 'payload': src['payload'], 'marks': marks}
    if base_mark or src.get('base_mark'):
        spec['base_mark'] = base_mark or src['base_mark']
    return spec


def plan_immediate(catalog):
    """Full handover: originals P/R plus diffs Q/S, both questions answered."""
    used = sum(len(next(s for s in catalog['slices'] if s['id'] == sid)['payload'])
               for sid in ('P', 'Q', 'R', 'S'))
    return {'name': 'immediate', 'slices': ['P', 'Q', 'R', 'S'],
            'questions': ['q1', 'q2'], 'payload_bytes': used,
            'remaining': catalog['quota'] - used, 'feasible': used <= catalog['quota']}


def plan_partial(catalog):
    """Offline preservation of q1 only; the program decides q2 cannot fit."""
    k_size = len(next(s for s in catalog['slices'] if s['id'] == 'K')['payload'])
    need = sum(len(next(s for s in catalog['slices'] if s['id'] == sid)['payload'])
               for sid in ('S6', 'RI'))
    remaining = catalog['quota'] - k_size
    return {'name': 'partial', 'slices': ['K'], 'questions': ['q1'],
            'payload_bytes': k_size, 'remaining': remaining,
            'second_question_need': need, 'index_only_admitted': False,
            'feasible': need <= remaining,
            'reason': 'remaining %d bytes cannot carry a %d byte representation' % (remaining, need)}


def plan_independent(catalog):
    """K plus the 2-byte independent S and its diff answer both questions."""
    used = sum(len(next(s for s in catalog['slices'] if s['id'] == sid)['payload'])
               for sid in ('K', 'S2', 'RI'))
    return {'name': 'independent', 'slices': ['K', 'S2', 'RI'],
            'questions': ['q1', 'q2'], 'payload_bytes': used,
            'remaining': catalog['quota'] - used, 'feasible': used <= catalog['quota']}


def build_immediate(path, catalog, quota=None):
    quota = catalog['quota'] if quota is None else quota
    builder = DossierBuilder(path, quota=quota, cap=catalog['hard_cap'])
    root = catalog['roots'][0]
    builder.declare_root(root['id'], root['generation'])
    for slice_id, device in (('P', 'dev-pq'), ('Q', 'dev-pq'), ('R', 'dev-rs'), ('S', 'dev-rs')):
        builder.add_slice(_slice_spec(catalog, slice_id, device))
    for question in catalog['questions']:
        builder.add_question(question)
    return builder.seal(), builder


def build_partial(path, catalog):
    builder = DossierBuilder(path, quota=catalog['quota'], cap=catalog['hard_cap'])
    root = catalog['roots'][0]
    builder.declare_root(root['id'], root['generation'])
    builder.add_slice(_slice_spec(catalog, 'K', 'dev-k'))
    q1, q2 = catalog['questions']
    builder.add_question(dict(q1, begin_mark='kb', end_mark='ke', device='dev-k'))
    builder.add_question(dict(q2, active=False, begin_mark='s6b', end_mark='rie', device='dev-s6'))
    return builder.seal(), builder


def build_independent(path, catalog):
    builder = DossierBuilder(path, quota=catalog['quota'], cap=catalog['hard_cap'])
    root = catalog['roots'][0]
    builder.declare_root(root['id'], root['generation'])
    builder.add_slice(_slice_spec(catalog, 'K', 'dev-k'))
    builder.add_slice(_slice_spec(catalog, 'S2', 'dev-s2'))
    builder.add_slice(_slice_spec(catalog, 'RI', 'dev-s2', base_mark='s2b'))
    q1, q2 = catalog['questions']
    builder.add_question(dict(q1, begin_mark='kb', end_mark='ke', device='dev-k'))
    builder.add_question(dict(q2, begin_mark='s2b', end_mark='rie', device='dev-s2'))
    return builder.seal(), builder


def demo(fixture_path, out_dir):
    """Build every contract dossier, including revoked views, under one folder."""
    catalog = load_catalog(fixture_path)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    outputs = []
    immediate, _ = build_immediate(out_dir / 'immediate.dossier', catalog)
    outputs.append(read_dossier(immediate['path']))
    revoked_path = out_dir / 'immediate-revoked.dossier'
    build_immediate(revoked_path, catalog)
    append_revocation(revoked_path, 'A', 2)
    outputs.append(read_dossier(str(revoked_path)))
    partial, _ = build_partial(out_dir / 'partial.dossier', catalog)
    outputs.append(read_dossier(partial['path']))
    independent, _ = build_independent(out_dir / 'independent.dossier', catalog)
    outputs.append(read_dossier(independent['path']))
    independent_revoked = out_dir / 'independent-revoked.dossier'
    build_independent(independent_revoked, catalog)
    append_revocation(independent_revoked, 'A', 2)
    outputs.append(read_dossier(str(independent_revoked)))
    return outputs
