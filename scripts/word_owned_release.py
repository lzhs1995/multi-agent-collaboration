"""Opt-in pure Word close receipt verification; no application or network calls.

Development candidate. The trusted native worker supplies observations under the
existing application locks. This module never equates endpoints with continuous
focus or global Word/Zotero idleness. Old tickets retain their original release.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import uuid


class OwnedReleaseError(ValueError):
    """Also caught by the original broker CLI without a circular module import."""

TABLE = 'word_owned_transactions'
SCHEMA = 'word-owned-transaction-v1'


def need(condition, reason):
    if not condition:
        raise OwnedReleaseError(reason)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def valid_sha(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value) is not None


def path(value):
    need(isinstance(value, str) and Path(value).is_absolute() and
         str(Path(value)) == value and '..' not in Path(value).parts,
         'ABSOLUTE_NORMALIZED_PATH_REQUIRED')
    return Path(value)


def validate_contract(contract):
    need(isinstance(contract, dict) and set(contract) == {
        'schema', 'run_id', 'owned_document', 'frozen_output', 'input_sha256'},
        'EXACT_WORD_TRANSACTION_CONTRACT_REQUIRED')
    need(contract['schema'] == SCHEMA, 'WORD_TRANSACTION_SCHEMA_REQUIRED')
    need(isinstance(contract['run_id'], str) and contract['run_id'] in
         (str(uuid.UUID(contract['run_id'])), uuid.UUID(contract['run_id']).hex),
         'WORD_TRANSACTION_UUID_REQUIRED')
    need(path(contract['owned_document']).suffix.lower() == '.docx' and
         path(contract['frozen_output']).suffix.lower() == '.pdf' and
         valid_sha(contract['input_sha256']), 'WORD_TRANSACTION_PATHS_AND_INPUT_REQUIRED')


def register(db, ticket, contract):
    validate_contract(contract)
    db.execute('CREATE TABLE IF NOT EXISTS ' + TABLE +
               ' (ticket TEXT PRIMARY KEY, contract TEXT NOT NULL, result TEXT)')
    db.execute('INSERT INTO ' + TABLE + ' (ticket,contract) VALUES (?,?)',
               (ticket, canonical(contract)))


def lookup(db, ticket):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone():
        return None
    row = db.execute('SELECT contract,result FROM ' + TABLE + ' WHERE ticket=?', (ticket,)).fetchone()
    return dict(row) if row else None


def record_result(db, ticket, result):
    changed = db.execute('UPDATE ' + TABLE + ' SET result=? WHERE ticket=? AND result IS NULL',
                         (canonical(result), ticket))
    need(changed.rowcount == 1, 'ORIGINAL_WORD_RESULT_ALREADY_RECORDED')


def pinned_bytes(ref, limit, *, keep_bytes=True):
    need(isinstance(ref, dict) and set(ref) == {'path', 'bytes', 'sha256'} and
         type(ref['bytes']) is int and 0 < ref['bytes'] <= limit and valid_sha(ref['sha256']),
         'BOUNDED_FILE_PIN_REQUIRED')
    p = path(ref['path'])
    need(p.resolve(strict=True) == p, 'REGULAR_UNLINKED_PIN_REQUIRED')
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as handle:
        before = os.fstat(handle.fileno())
        need(stat.S_ISREG(before.st_mode) and before.st_size == ref['bytes'], 'REGULAR_PIN_SIZE_CHANGED')
        sha = hashlib.sha256(); count = 0; parts = []; head = b''
        while chunk := handle.read(1024 * 1024):
            if not count:
                head = chunk[:5]
            count += len(chunk)
            need(count <= ref['bytes'], 'PIN_GREW_DURING_READ')
            sha.update(chunk)
            if keep_bytes:
                parts.append(chunk)
        after = os.fstat(handle.fileno()); current = p.lstat()
    identity = lambda s: (s.st_dev, s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
    need(identity(before) == identity(after) == identity(current) and
         p.resolve(strict=True) == p and count == ref['bytes'] and sha.hexdigest() == ref['sha256'],
         'PIN_CHANGED_DURING_READ')
    return b''.join(parts) if keep_bytes else head


def validate_observation(value, owned):
    need(isinstance(value, dict) and set(value) == {'word_instance', 'documents', 'windows',
         'active_document', 'frontmost_bundle', 'modal'}, 'COMPLETE_WORD_OBSERVATION_REQUIRED')
    instance = value['word_instance']
    need(isinstance(instance, dict) and set(instance) == {'pid', 'birth'} and
         type(instance['pid']) is int and instance['pid'] > 0 and
         isinstance(instance['birth'], str) and bool(instance['birth'].strip()), 'WORD_INSTANCE_REQUIRED')
    need(value['modal'] is False and isinstance(value['frontmost_bundle'], str) and
         bool(value['frontmost_bundle'].strip()), 'WORD_MODAL_OR_FOCUS_UNKNOWN')
    docs, windows = value['documents'], value['windows']
    need(isinstance(docs, list) and isinstance(windows, list) and
         len(docs) <= 200 and len(windows) <= 200, 'BOUNDED_WORD_OBSERVATION_REQUIRED')
    paths = []
    for d in docs:
        need(isinstance(d, dict) and set(d) == {'path', 'saved', 'text_sha256'} and
             type(d['saved']) is bool and valid_sha(d['text_sha256']), 'WORD_DOCUMENT_OBSERVATION_REQUIRED')
        paths.append(str(path(d['path'])))
    need(len(set(paths)) == len(paths) and owned not in paths, 'OWNED_TARGET_OPEN_OR_AMBIGUOUS')
    need(value['active_document'] is None if not paths else value['active_document'] in paths,
         'WORD_ACTIVE_DOCUMENT_UNKNOWN')
    for w in windows:
        need(isinstance(w, dict) and set(w) == {'document', 'name', 'visible', 'state'} and
             w['document'] in paths and isinstance(w['name'], str) and bool(w['name']) and
             type(w['visible']) is bool and isinstance(w['state'], str) and bool(w['state']),
             'WORD_WINDOW_OBSERVATION_REQUIRED')
    need(len({canonical(w) for w in windows}) == len(windows), 'AMBIGUOUS_WORD_WINDOWS')


def verify_release(row, binding, proof):
    need(not os.path.lexists(Path.home() / '.cache/wordrev/word-automation.pending.json'),
         'WORD_PENDING_REQUIRES_RECONCILIATION')
    contract = json.loads(binding['contract']); validate_contract(contract)
    need(row['resource'] == 'word-zotero' and row['invocations'] == 1 and
         row['pgid'] is None and binding['result'] is not None, 'OWNED_NATIVE_RESULT_REQUIRED')
    result = json.loads(binding['result'])
    need(type(result['exit_code']) is int and result['process_group_empty'] is True and
         type(result['pgid']) is int and result['pgid'] > 0, 'OWNED_NATIVE_TERMINAL_REQUIRED')
    ref = proof.get('observed_receipt')
    raw = json.loads(pinned_bytes(ref, 4 * 1024**2))
    # Bind to the original worker result; caller cannot attach another run later.
    worker = json.loads(result['stdout'])
    need(isinstance(worker, dict) and worker.get('native_receipt') == ref,
         'ORIGINAL_WORKER_RECEIPT_REQUIRED')
    need(raw.get('schema') == 'word-owned-native-v1' and raw.get('task_id') == row['task_id'] and
         raw.get('resource_lease') == {'id': row['id'], 'token': row['token']} and
         raw.get('contract_sha256') == digest(contract), 'OWNED_NATIVE_BINDING_MISMATCH')
    need(all(raw.get(k) == contract[k] for k in ('run_id', 'owned_document', 'input_sha256')),
         'OWNED_NATIVE_IDENTITY_MISMATCH')
    need(raw.get('native_closed') is True and raw.get('pending') is False and
         type(raw.get('pgid')) is int and raw['pgid'] == result['pgid'], 'OWNED_NATIVE_CLOSE_UNKNOWN')
    before, after = raw.get('before'), raw.get('after')
    validate_observation(before, contract['owned_document'])
    validate_observation(after, contract['owned_document'])
    need(canonical(before) == canonical(after), 'UNRELATED_WORD_OBSERVATION_CHANGED')
    output = raw.get('output')
    need(isinstance(output, dict) and output.get('path') == contract['frozen_output'], 'OWNED_OUTPUT_PATH_MISMATCH')
    need(pinned_bytes(output, 1024**3, keep_bytes=False) == b'%PDF-', 'OWNED_OUTPUT_PDF_REQUIRED')
    # Recheck small original receipt after output verification.
    need(json.loads(pinned_bytes(ref, 4 * 1024**2)) == raw, 'NATIVE_RECEIPT_CHANGED')
    return dict(release_scope=SCHEMA, owned_native_closed=True, frozen_output=output,
                endpoint_observations_equal=True, documents_verified=False,
                focus_continuity_verified=False, zotero_internal_idle_verified=False,
                manuscript_accepted=False, native_result_exit_code=result['exit_code'])
