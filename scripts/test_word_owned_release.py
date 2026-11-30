"""Offline contract tests: temporary brokers and real receipt-producing children.

These fixtures exercise the release protocol, not Word automation or native
observation accuracy. No application, production queue, or network is accessed.
"""
import copy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
import uuid

from resource_broker import Broker, ResourceBusy, os_lock
from word_owned_release import OwnedReleaseError, lookup


REJECTIONS = (ResourceBusy, OwnedReleaseError)
SIX_ZERO = {
    'documents': 0, 'windows': 0, 'modal': False,
    'zotero_current_doc': False, 'zotero_current_window': False, 'pending': False,
}

# Run in a real new process/session through Broker.run. The product verifier is
# not imported here: this independently assembles the native worker wire format.
WORKER = r'''
import hashlib, json, os, pathlib, sys
p = json.loads(sys.argv[1])
contract = p['contract']
output = pathlib.Path(contract['frozen_output'])
pdf = b'%PDF-1.4\nowned offline fixture\n%%EOF\n'
if p.get('not_pdf'):
    pdf = b'NOT_A_PDF\nowned offline fixture\n'
if p.get('output_symlink'):
    target = output.with_suffix('.actual.pdf')
    target.write_bytes(pdf)
    output.symlink_to(target)
else:
    output.write_bytes(pdf)
def pin(path):
    raw = path.read_bytes()
    return {'path': str(path), 'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}
receipt = {
    'schema': 'word-owned-native-v1', 'task_id': p['lease']['task_id'],
    'resource_lease': {'id': p['lease']['id'], 'token': p['lease']['token']},
    'contract_sha256': hashlib.sha256(json.dumps(contract, sort_keys=True,
        separators=(',', ':'), ensure_ascii=False).encode()).hexdigest(),
    'run_id': contract['run_id'], 'owned_document': contract['owned_document'],
    'input_sha256': contract['input_sha256'], 'native_closed': True,
    'pending': False, 'pgid': os.getpgrp(), 'output': pin(output),
    'before': p['observation'], 'after': json.loads(json.dumps(p['observation'])),
}
for change in p.get('changes', []):
    parent = receipt
    for part in change['path'][:-1]:
        parent = parent[part]
    if change.get('delete'):
        del parent[change['path'][-1]]
    else:
        parent[change['path'][-1]] = change['value']
receipt_path = pathlib.Path(p['receipt_path'])
receipt_path.write_text(json.dumps(receipt, ensure_ascii=False), encoding='utf-8')
if p.get('receipt_symlink'):
    alias = receipt_path.with_name('receipt-alias.json')
    alias.symlink_to(receipt_path)
    receipt_path = alias
print(json.dumps({'native_receipt': pin(receipt_path)}))
sys.exit(p.get('exit_code', 0))
'''


def change(path, value):
    return {'path': path, 'value': value}


def remove(path):
    return {'path': path, 'delete': True}


class WordOwnedReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='word-owned-release-test-')
        self.addCleanup(temp.cleanup)
        # macOS /var aliases must not accidentally exercise the symlink refusal
        # in otherwise-valid fixtures.
        self.root = Path(temp.name).resolve()
        self.home = self.root / 'fake-home'
        self.home.mkdir()
        home_patch = patch.object(Path, 'home', return_value=self.home)
        home_patch.start()
        self.addCleanup(home_patch.stop)

    def fixture(self, *, owned=True, grant=True, run_id=None):
        root = self.root / uuid.uuid4().hex
        root.mkdir()
        broker = Broker(root / 'queue')
        self.addCleanup(broker.db.close)
        locks = [root / 'word.lock', root / 'desktop-focus.lock']
        broker.configure('word-zotero', locks)
        doc = root / 'owned.docx'
        doc.write_bytes(b'owned immutable input fixture')
        other = root / 'unrelated.docx'
        other.write_bytes(b'user-owned unrelated disk bytes')
        contract = {
            'schema': 'word-owned-transaction-v1',
            'run_id': run_id or str(uuid.uuid4()),
            'owned_document': str(doc), 'frozen_output': str(root / 'owned.pdf'),
            'input_sha256': hashlib.sha256(doc.read_bytes()).hexdigest(),
        }
        observation = {
            'word_instance': {'pid': 31001, 'birth': 'synthetic-word-instance-1'},
            'documents': [{'path': str(other), 'saved': False,
                           'text_sha256': hashlib.sha256(b'unsaved unrelated buffer').hexdigest()}],
            'windows': [{'document': str(other), 'name': 'Unrelated draft',
                         'visible': True, 'state': 'normal'}],
            'active_document': str(other), 'frontmost_bundle': 'com.microsoft.Word',
            'modal': False,
        }
        request_args = ('word-zotero', 'owned-' + uuid.uuid4().hex,
                        str(uuid.uuid4()), str(uuid.uuid4()))
        ticket = broker.request(*request_args, **({'word_transaction': contract} if owned else {}))
        lease = broker.grant(ticket['id']) if grant else ticket
        return {'root': root, 'broker': broker, 'locks': locks, 'contract': contract,
                'observation': observation, 'lease': lease, 'request_args': request_args,
                'other': other, 'other_bytes': other.read_bytes()}

    def run_worker(self, f, **options):
        broker, lease = f['broker'], f['lease']
        data = {'contract': f['contract'], 'lease': lease,
                'observation': f['observation'], 'receipt_path': str(f['root'] / 'native.json'),
                **options}
        result = broker.run(lease['id'], lease['token'],
                            [sys.executable, '-I', '-B', '-c', WORKER, json.dumps(data)],
                            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(result['stderr'], '')
        self.assertEqual(result['exit_code'], options.get('exit_code', 0))
        self.assertTrue(result['process_group_empty'])
        f['result'] = result
        f['proof'] = {'pending': False, 'own_processes_empty': True,
                      'observed_receipt': json.loads(result['stdout'])['native_receipt']}
        return result

    def release(self, f, proof=None, **kwargs):
        return f['broker'].release(f['lease']['id'], f['lease']['token'],
                                   f['proof'] if proof is None else proof, **kwargs)

    def assert_release_refused(self, f, reason=None, *, proof=None):
        before = f['broker'].get(f['lease']['id'])
        binding_before = lookup(f['broker'].db, f['lease']['id'])
        with self.assertRaises(REJECTIONS) as caught:
            self.release(f, proof=proof)
        if reason:
            self.assertIn(reason, str(caught.exception))
        self.assertEqual(f['broker'].get(f['lease']['id']), before)
        self.assertEqual(lookup(f['broker'].db, f['lease']['id']), binding_before)

    def test_closed_owned_transaction_keeps_unrelated_unsaved_document(self):
        f = self.fixture()
        self.run_worker(f)
        result = self.release(f)
        proof = result['release_proof']
        self.assertEqual(result['status'], 'RELEASED')
        self.assertTrue(proof['owned_native_closed'])
        self.assertTrue(proof['endpoint_observations_equal'])
        self.assertEqual(proof['release_scope'], 'word-owned-transaction-v1')
        for name in ('documents_verified', 'focus_continuity_verified',
                     'zotero_internal_idle_verified', 'manuscript_accepted'):
            self.assertIs(proof[name], False)
        self.assertEqual(f['other'].read_bytes(), f['other_bytes'])
        self.assertEqual(len(f['observation']['documents']), 1)
        self.assertFalse(f['observation']['documents'][0]['saved'])

    def test_offline_qa_nonzero_after_known_close_can_release(self):
        f = self.fixture()
        self.run_worker(f, exit_code=9)
        result = self.release(f)
        self.assertEqual(result['status'], 'RELEASED')
        self.assertEqual(result['release_proof']['native_result_exit_code'], 9)

    def test_export_session_uuid_hex_is_accepted(self):
        f = self.fixture(run_id=uuid.uuid4().hex)
        self.run_worker(f)
        self.assertEqual(self.release(f)['status'], 'RELEASED')

    def test_completed_result_survives_broker_reopen(self):
        f = self.fixture()
        original = self.run_worker(f)
        broker = Broker(f['broker'].root)
        self.addCleanup(broker.db.close)
        f['broker'] = broker
        stored = json.loads(lookup(broker.db, f['lease']['id'])['result'])
        self.assertEqual(stored, original)
        self.assertEqual(self.release(f)['status'], 'RELEASED')

    def test_legacy_six_zero_still_required_and_cannot_opt_in_old_ticket(self):
        f = self.fixture(owned=False, grant=False)
        b, ticket = f['broker'], f['lease']
        before = b.get(ticket['id'])
        with self.assertRaisesRegex(ResourceBusy, 'EXISTING_TICKET_CANNOT_OPT_IN'):
            b.request(*f['request_args'], word_transaction=f['contract'])
        self.assertEqual(b.get(ticket['id']), before)
        self.assertIsNone(lookup(b.db, ticket['id']))
        f['lease'] = b.grant(ticket['id'])
        with self.assertRaisesRegex(ResourceBusy, 'EXISTING_TICKET_CANNOT_OPT_IN'):
            b.request(*f['request_args'], word_transaction=f['contract'])
        receipt = f['root'] / 'legacy.json'
        proof = {'pending': False, 'own_processes_empty': True}
        for key in SIX_ZERO:
            with self.subTest(nonzero=key):
                raw = {'task_id': ticket['task_id'], **SIX_ZERO}
                raw[key] = 1 if key in ('documents', 'windows') else True
                receipt.write_text(json.dumps(raw))
                proof['observed_receipt'] = {'path': str(receipt),
                    'sha256': hashlib.sha256(receipt.read_bytes()).hexdigest()}
                self.assert_release_refused(f, 'NATIVE_RELEASE_CONDITION_FAILED', proof=proof)
        receipt.write_text(json.dumps({'task_id': ticket['task_id'], **SIX_ZERO}))
        proof['observed_receipt']['sha256'] = hashlib.sha256(receipt.read_bytes()).hexdigest()
        result = self.release(f, proof=proof)
        self.assertEqual(result['status'], 'RELEASED')
        self.assertTrue(result['release_proof']['documents_verified'])
        self.assertNotIn('release_scope', result['release_proof'])

    def test_owned_and_legacy_tickets_share_original_fifo_and_conflict_domain(self):
        f = self.fixture(owned=False, grant=False)
        b, first = f['broker'], f['lease']
        second = b.request('word-zotero', 'second', str(uuid.uuid4()), str(uuid.uuid4()),
                           word_transaction=f['contract'])
        with self.assertRaisesRegex(ResourceBusy, 'WAIT_YOUR_TURN'):
            b.grant(second['id'])
        lease = b.grant(first['id'])
        with self.assertRaisesRegex(ResourceBusy, 'RESOURCE_LEASE_BUSY'):
            b.grant(second['id'])
        b.db.execute('UPDATE tickets SET expires=? WHERE id=?', (time.time() - 1, first['id']))
        with self.assertRaisesRegex(ResourceBusy, 'EXPIRED_LEASE_NEEDS_RECONCILIATION'):
            b.grant(second['id'])
        self.assertEqual(b.get(first['id'])['token'], lease['token'])
        self.assertEqual(b.get(second['id'])['status'], 'WAITING')

    def test_second_run_is_refused_before_new_process_or_original_result_change(self):
        f = self.fixture()
        self.run_worker(f)
        stored = lookup(f['broker'].db, f['lease']['id'])
        marker = f['root'] / 'should-not-execute'
        with self.assertRaisesRegex(ResourceBusy, 'OWNED_TRANSACTION_ALREADY_INVOKED'):
            f['broker'].run(f['lease']['id'], f['lease']['token'],
                           [sys.executable, '-c', 'from pathlib import Path; Path(__import__("sys").argv[1]).touch()', str(marker)],
                           text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertFalse(marker.exists())
        self.assertEqual(f['broker'].get(f['lease']['id'])['invocations'], 1)
        self.assertEqual(lookup(f['broker'].db, f['lease']['id']), stored)

    def test_owned_run_requires_captured_text_channels_before_launch(self):
        for kwargs in ({}, {'text': True, 'stdout': subprocess.PIPE},
                       {'text': False, 'stdout': subprocess.PIPE, 'stderr': subprocess.PIPE},
                       {'text': True, 'stdout': subprocess.PIPE, 'stderr': subprocess.PIPE, 'shell': True}):
            with self.subTest(kwargs=kwargs):
                f = self.fixture()
                with self.assertRaisesRegex(ValueError, 'OWNED_WORKER_CAPTURE_REQUIRED'):
                    f['broker'].run(f['lease']['id'], f['lease']['token'],
                                    [sys.executable, '-c', 'raise SystemExit(99)'], **kwargs)
                self.assertEqual(f['broker'].get(f['lease']['id'])['invocations'], 0)

    def test_intent_update_or_commit_failure_prevents_process_creation(self):
        class FailIntentWrite:
            def __init__(self, connection, operation):
                self.connection, self.operation = connection, operation
                self.failures = 0

            def __getattr__(self, name):
                return getattr(self.connection, name)

            def execute(self, sql, *args, **kwargs):
                fail = (self.operation == 'UPDATE' and
                        sql.startswith('UPDATE tickets SET invocations=1')) or (
                        self.operation == 'COMMIT' and sql == 'COMMIT')
                if fail:
                    self.failures += 1
                    raise sqlite3.OperationalError('INJECTED_INTENT_' + self.operation)
                return self.connection.execute(sql, *args, **kwargs)

        for operation in ('UPDATE', 'COMMIT'):
            with self.subTest(operation=operation):
                f = self.fixture()
                b, lease = f['broker'], f['lease']
                proxy = FailIntentWrite(b.db, operation)
                with patch.object(b, 'db', proxy), patch('resource_broker.subprocess.Popen') as popen:
                    with self.assertRaisesRegex(sqlite3.OperationalError, 'INJECTED_INTENT_' + operation):
                        b.run(lease['id'], lease['token'], ['never-launched'],
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    popen.assert_not_called()
                self.assertEqual(proxy.failures, 1)
                self.assertEqual(b.get(lease['id'])['status'], 'ACTIVE')
                self.assertEqual(b.get(lease['id'])['invocations'], 0)
                self.assertIsNone(b.get(lease['id'])['pgid'])
                self.assertIsNone(lookup(b.db, lease['id'])['result'])

    def test_spawn_then_pgid_write_failure_keeps_consumed_attempt_and_refuses_replay(self):
        class FailPgidWrite:
            def __init__(self, connection):
                self.connection = connection
                self.failures = 0

            def __getattr__(self, name):
                return getattr(self.connection, name)

            def execute(self, sql, *args, **kwargs):
                if sql.startswith('UPDATE tickets SET pgid=?'):
                    self.failures += 1
                    raise sqlite3.OperationalError('INJECTED_PGID_WRITE')
                return self.connection.execute(sql, *args, **kwargs)

        f = self.fixture()
        b, lease = f['broker'], f['lease']
        proxy = FailPgidWrite(b.db)
        # No real child exists in this simulated post-spawn crash window.
        process = Mock(pid=43210)
        invocation_at_spawn = []
        def spawn(*args, **kwargs):
            invocation_at_spawn.append(b.get(lease['id'])['invocations'])
            return process
        with patch.object(b, 'db', proxy), patch('resource_broker.subprocess.Popen', side_effect=spawn) as popen:
            with self.assertRaisesRegex(sqlite3.OperationalError, 'INJECTED_PGID_WRITE'):
                b.run(lease['id'], lease['token'], ['stub-native-command'],
                      text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(invocation_at_spawn, [1])
            self.assertEqual(b.get(lease['id'])['invocations'], 1)
            self.assertIsNone(lookup(b.db, lease['id'])['result'])
            with self.assertRaisesRegex(ResourceBusy, 'OWNED_TRANSACTION_ALREADY_INVOKED'):
                b.run(lease['id'], lease['token'], ['must-not-replay'],
                      text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(popen.call_count, 1)
        self.assertEqual(proxy.failures, 1)
        process.communicate.assert_not_called()
        f['proof'] = {'pending': False, 'own_processes_empty': True}
        self.assert_release_refused(f, 'OWNED_NATIVE_RESULT_REQUIRED')
        self.assertEqual(b.get(lease['id'])['invocations'], 1)

    def test_no_result_and_caller_pending_cannot_release(self):
        f = self.fixture()
        f['proof'] = {'pending': False, 'own_processes_empty': True}
        self.assert_release_refused(f, 'OWNED_NATIVE_RESULT_REQUIRED')
        self.run_worker(f)
        for key, value in [('pending', True), ('pending', None), ('own_processes_empty', False)]:
            with self.subTest(key=key, value=value):
                self.assert_release_refused(f, 'DRAIN_REQUIRED', proof={**f['proof'], key: value})

    def test_actual_live_process_group_blocks_release(self):
        f = self.fixture()
        self.run_worker(f)
        proc = subprocess.Popen([sys.executable, '-I', '-B', '-c',
                                 'import sys; sys.stdin.buffer.read()'],
                                start_new_session=True, stdin=subprocess.PIPE,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.assertIsNone(proc.poll())
            f['broker'].db.execute('UPDATE tickets SET pgid=? WHERE id=?', (proc.pid, f['lease']['id']))
            self.assert_release_refused(f, 'DRAIN_REQUIRED')
        finally:
            try:
                proc.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)

    def test_real_os_and_external_locks_gate_grant_run_and_release(self):
        for index in range(3):
            with self.subTest(lock_index=index):
                f = self.fixture(grant=False)
                b = f['broker']
                lock = [b.lock_path('word-zotero'), *f['locks']][index]
                with os_lock(lock):
                    with self.assertRaisesRegex(ResourceBusy, 'OS_LOCK_BUSY'):
                        b.grant(f['lease']['id'])
                f['lease'] = b.grant(f['lease']['id'])
                with os_lock(lock):
                    with self.assertRaisesRegex(ResourceBusy, 'OS_LOCK_BUSY'):
                        self.run_worker(f)
                self.assertEqual(b.get(f['lease']['id'])['invocations'], 0)
                self.run_worker(f)
                with os_lock(lock):
                    self.assert_release_refused(f, 'OS_LOCK_BUSY')

    def test_external_locks_remain_held_through_ticket_update(self):
        f = self.fixture()
        self.run_worker(f)
        observations = []
        def trace(sql):
            if not sql.startswith("UPDATE tickets SET status='RELEASED'"):
                return
            for lock in f['locks']:
                try:
                    with os_lock(lock):
                        observations.append((str(lock), False))
                except ResourceBusy:
                    observations.append((str(lock), True))
        f['broker'].db.set_trace_callback(trace)
        try:
            self.assertEqual(self.release(f)['status'], 'RELEASED')
        finally:
            f['broker'].db.set_trace_callback(None)
        self.assertEqual(observations, [(str(lock), True) for lock in f['locks']])

    def test_native_pending_file_and_dangling_symlink_block_release(self):
        pending = self.home / '.cache/wordrev/word-automation.pending.json'
        pending.parent.mkdir(parents=True)
        f = self.fixture()
        self.run_worker(f)
        for mode in ('file', 'dangling-symlink'):
            with self.subTest(mode=mode):
                if mode == 'file':
                    pending.write_text('{"status":"UNKNOWN"}')
                else:
                    pending.symlink_to(self.home / 'absent-target')
                try:
                    self.assert_release_refused(f, 'WORD_PENDING_REQUIRES_RECONCILIATION')
                    self.assertTrue(os.path.lexists(pending))
                finally:
                    pending.unlink()

    def test_cross_ticket_token_task_contract_run_and_pgid_receipts_rejected(self):
        changes = [
            change(['resource_lease', 'id'], str(uuid.uuid4())),
            change(['resource_lease', 'token'], str(uuid.uuid4())),
            change(['task_id'], 'another-task'),
            change(['contract_sha256'], '0' * 64),
            change(['run_id'], str(uuid.uuid4())),
            change(['owned_document'], str(self.root / 'other.docx')),
            change(['input_sha256'], '0' * 64),
            change(['pgid'], 1),
        ]
        for mutation in changes:
            with self.subTest(path=mutation['path']):
                f = self.fixture()
                self.run_worker(f, changes=[mutation])
                self.assert_release_refused(f)

    def test_caller_cannot_attach_other_worker_receipt_after_run(self):
        first, second = self.fixture(), self.fixture()
        self.run_worker(first)
        self.run_worker(second)
        forged = {**first['proof'], 'observed_receipt': second['proof']['observed_receipt']}
        self.assert_release_refused(first, 'ORIGINAL_WORKER_RECEIPT_REQUIRED', proof=forged)

    def test_output_and_receipt_mutation_after_original_result_are_rejected(self):
        for target in ('output', 'receipt'):
            with self.subTest(target=target):
                f = self.fixture()
                self.run_worker(f)
                p = Path(f['contract']['frozen_output']) if target == 'output' else Path(f['proof']['observed_receipt']['path'])
                raw = p.read_bytes()
                # Preserve size and PDF prefix so the digest/identity pin is tested.
                replacement = raw.replace(b'owned', b'OWNED', 1) if target == 'output' else raw.replace(b'normal', b'NORMAL', 1)
                self.assertNotEqual(raw, replacement)
                self.assertEqual(len(raw), len(replacement))
                p.write_bytes(replacement)
                self.assert_release_refused(f, 'PIN_CHANGED_DURING_READ')

    def test_unknown_close_and_changed_or_unknown_endpoint_observations_rejected(self):
        mutations = [
            change(['native_closed'], None), change(['native_closed'], False),
            change(['pending'], True), change(['pending'], None),
            change(['before', 'modal'], None), change(['after', 'modal'], True),
            change(['before', 'frontmost_bundle'], ''),
            change(['after', 'frontmost_bundle'], 'com.example.Other'),
            change(['after', 'documents', 0, 'saved'], True),
            change(['after', 'documents', 0, 'text_sha256'], '0' * 64),
            change(['after', 'word_instance', 'birth'], 'different-instance'),
            change(['after', 'active_document'], None),
            change(['after', 'windows', 0, 'visible'], False),
            change(['after', 'windows', 0, 'state'], 'minimized'),
        ]
        for mutation in mutations:
            with self.subTest(path=mutation['path'], value=mutation['value']):
                f = self.fixture()
                self.run_worker(f, changes=[mutation])
                self.assert_release_refused(f)

    def test_owned_target_must_be_absent_from_both_observations(self):
        f = self.fixture()
        owned = f['contract']['owned_document']
        for endpoint in ('before', 'after'):
            f['observation']['documents'][0]['path'] = owned
            f['observation']['windows'][0]['document'] = owned
            f['observation']['active_document'] = owned
        self.run_worker(f)
        self.assert_release_refused(f, 'OWNED_TARGET_OPEN_OR_AMBIGUOUS')

    def test_missing_receipt_observation_and_pin_fields_fail_closed(self):
        paths = [['schema'], ['task_id'], ['resource_lease'], ['contract_sha256'],
                 ['run_id'], ['owned_document'], ['input_sha256'], ['native_closed'],
                 ['pending'], ['pgid'], ['before'], ['after'], ['output'],
                 ['before', 'word_instance'], ['after', 'documents'], ['after', 'windows'],
                 ['before', 'active_document'], ['after', 'frontmost_bundle'], ['before', 'modal'],
                 ['before', 'documents', 0, 'saved'], ['before', 'documents', 0, 'text_sha256'],
                 ['after', 'windows', 0, 'state'], ['output', 'bytes'], ['output', 'sha256']]
        for path in paths:
            with self.subTest(path=path):
                f = self.fixture()
                self.run_worker(f, changes=[remove(path)])
                self.assert_release_refused(f)

    def test_symlink_receipt_output_or_parent_are_not_accepted(self):
        for mode in ('receipt', 'output', 'receipt-parent'):
            with self.subTest(mode=mode):
                f = self.fixture()
                opts = {mode + '_symlink': True} if mode != 'receipt-parent' else {}
                if mode == 'receipt-parent':
                    real = f['root'] / 'real'
                    real.mkdir()
                    alias = f['root'] / 'alias'
                    alias.symlink_to(real, target_is_directory=True)
                    opts['receipt_path'] = str(alias / 'native.json')
                self.run_worker(f, **opts)
                self.assert_release_refused(f, 'REGULAR_UNLINKED_PIN_REQUIRED')

    def test_signed_non_pdf_bytes_and_wrong_output_path_are_rejected(self):
        f = self.fixture()
        self.run_worker(f, not_pdf=True)
        self.assert_release_refused(f, 'OWNED_OUTPUT_PDF_REQUIRED')
        g = self.fixture()
        self.run_worker(g, changes=[change(['output', 'path'], str(g['root'] / 'wrong.pdf'))])
        self.assert_release_refused(g, 'OWNED_OUTPUT_PATH_MISMATCH')

    def test_expired_ticket_requires_explicit_original_reconciliation(self):
        f = self.fixture()
        self.run_worker(f)
        f['broker'].db.execute('UPDATE tickets SET expires=? WHERE id=?',
                              (time.time() - 1, f['lease']['id']))
        self.assert_release_refused(f, 'EXPIRED_LEASE_NEEDS_RECONCILIATION')
        result = self.release(f, reconcile=True)
        self.assertEqual(result['status'], 'RELEASED')
        self.assertTrue(result['release_proof']['reconciled'])


if __name__ == '__main__':
    unittest.main()
