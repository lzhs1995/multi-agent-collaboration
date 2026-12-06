"""Exercise the Office prepared-export API with a temporary broker and simulated Word.

Pass the Office skill's scripts directory. No application or live queue is used.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from resource_broker import Broker, ResourceBusy
from word_owned_release import OwnedReleaseError
from word_owned_worker import prepare_bound_export, run_prepared_export, supports_measurement


def run_worker(service, runtime, job):
    prepared = job['prepared']
    lease = job['lease']
    paths = json.loads(Path(prepared['manifest']['path']).read_text())['paths']
    focus = Path(job['focus'])
    identity = focus.stat()
    instance = {'pid': 9001, 'birth': 'fixture start'}
    observations = []

    def observe(owned, expected_instance=None):
        if owned != prepared['contract']['owned_document'] or expected_instance not in (None, instance):
            raise AssertionError('Unexpected observer target')
        observations.append(time.monotonic_ns())
        return dict(word_instance=instance, documents=[], windows=[], active_document=None,
                    frontmost_bundle='com.microsoft.Word', modal=False)

    def runner(argv, **kwargs):
        program = Path(argv[0]).name
        if program == 'osascript':
            if Path(argv[1]).stem.upper() == 'EXPORT':
                Path(paths['temporary']).write_bytes(b'%PDF-1.4\nsynthetic export\n%%EOF\n')
            output = 'READY'
        elif program == 'pgrep':
            output = '9001'
        elif program == 'ps':
            output = f'{os.getuid()} fixture Microsoft Word'
        else:
            raise AssertionError(f'Unexpected subprocess {program}')
        return subprocess.CompletedProcess(argv, 0, output, '')

    result = run_prepared_export(service, prepared, task_id=lease['task_id'], ticket=lease['id'],
                               token=lease['token'], contract=job['approved'], runtime=runtime,
                               focus_lock=focus, focus_identity=[identity.st_dev, identity.st_ino],
                               observer=observe, runner=runner)
    timing = result['timing']
    word, focus = (timing['contexts'][name] for name in ('word', 'focus'))
    native = timing['native_operation']
    checks = unittest.TestCase()
    checks.assertEqual(native['kind'], 'native_phase')
    order = [focus['enter_before_ns'], focus['entered_ns'], word['enter_before_ns'],
             word['entered_ns'], observations[0], native['started_ns'], native['returned_ns'],
             observations[1], word['exit_before_ns'], word['exited_ns'],
             focus['exit_before_ns'], focus['exited_ns']]
    checks.assertEqual(order, sorted(order))
    checks.assertEqual(native['elapsed_ns'], native['returned_ns'] - native['started_ns'])
    for marks in (word, focus):
        checks.assertEqual(marks['held_lower_bound_ns'], marks['exit_before_ns'] - marks['entered_ns'])
        checks.assertEqual(marks['enclosing_upper_bound_ns'], marks['exited_ns'] - marks['enter_before_ns'])
        checks.assertLessEqual(native['elapsed_ns'], marks['held_lower_bound_ns'])
        checks.assertLessEqual(marks['held_lower_bound_ns'], marks['enclosing_upper_bound_ns'])
    checks.assertIsNone(timing['physical_flock_duration_ns'])
    if supports_measurement(runtime.word_lock):
        checks.assertLessEqual(word['held_lower_bound_ns'], timing['physical_hold_lower_ns'])
        checks.assertLessEqual(timing['physical_hold_lower_ns'], timing['physical_hold_upper_ns'])
        checks.assertLessEqual(timing['physical_hold_upper_ns'], word['enclosing_upper_bound_ns'])
    else:
        checks.assertIsNone(timing['physical_hold_lower_ns'])
        checks.assertIsNone(timing['physical_hold_upper_ns'])
    checks.assertEqual(timing['logical_reservation'], dict(ticket_id=lease['id'], duration_ns=None,
                                                        source='original_broker_required'))
    native_result = json.loads((Path(prepared['manifest']['path']).parent / 'native-closed.json').read_text())
    checks.assertEqual(timing['service_inner_context_seconds'],
                       dict(wait=native_result['os_lock_wait_seconds'], held=native_result['os_lock_held_seconds']))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('office_scripts', type=Path)
    parser.add_argument('--worker-input', type=Path)
    args = parser.parse_args()
    scripts = args.office_scripts.resolve(strict=True)
    sys.path.insert(0, str(scripts))
    import word_pdf_service as service
    import word_runtime as runtime

    if args.worker_input:
        print(json.dumps(run_worker(service, runtime, json.loads(args.worker_input.read_text()))))
        return

    checks = unittest.TestCase()
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, HOME=str(Path(tmp).resolve())):
        root = Path.home()
        source, output = root / 'sample.docx', root / 'sample.pdf'
        source.write_bytes(b'Synthetic document for prepared export')
        broker = Broker(root / 'queue')
        try:
            focus = root / 'focus.lock'
            focus.touch()
            broker.configure('word-zotero', [focus])
            prepared = prepare_bound_export(service, source, output)
            contract = prepared['contract']
            owned = Path(contract['owned_document'])
            inode = owned.stat().st_ino
            checks.assertEqual(owned.read_bytes(), source.read_bytes())
            checks.assertFalse(output.exists())
            checks.assertEqual(broker.db.execute('SELECT count(*) FROM tickets').fetchone()[0], 0)
            ticket = broker.request('word-zotero', 'synthetic-prepared-export', str(uuid.uuid4()),
                                    str(uuid.uuid4()), word_transaction=contract)
            lease = broker.grant(ticket['id'])
            job = dict(prepared=prepared, approved=contract, lease=lease, focus=str(focus))
            with checks.assertRaisesRegex(OwnedReleaseError, 'ORIGINAL_APPROVED_CONTRACT_REQUIRED'):
                run_worker(service, runtime, dict(job, approved=dict(contract, input_sha256='0' * 64)))
            evidence = Path(prepared['manifest']['path']).parent
            checks.assertFalse((evidence / 'prepared-dispatch.json').exists())
            job_path = root / 'job.json'
            job_path.write_text(json.dumps(job))
            argv = [sys.executable, '-B', str(Path(__file__).resolve()), str(scripts),
                    '--worker-input', str(job_path)]
            capture = dict(text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            result = broker.run(ticket['id'], lease['token'], argv, **capture)
            checks.assertEqual(result['exit_code'], 0, result['stderr'])
            checks.assertTrue(result['process_group_empty'])
            receipt = json.loads(result['stdout'])['native_receipt']
            observed = json.loads(Path(receipt['path']).read_text())
            checks.assertNotIn('timing', observed)  # Original native receipt schema stays unchanged.
            checks.assertEqual(json.loads(result['stdout'])['timing']['run_id'], contract['run_id'])
            checks.assertEqual(observed['run_id'], contract['run_id'])
            checks.assertEqual(observed['resource_lease']['id'], ticket['id'])
            checks.assertEqual(observed['output']['path'], contract['frozen_output'])
            checks.assertEqual(owned.stat().st_ino, inode)
            with checks.assertRaisesRegex(ResourceBusy, 'OWNED_TRANSACTION_ALREADY_INVOKED'):
                broker.run(ticket['id'], lease['token'], argv, **capture)
            release = broker.release(ticket['id'], lease['token'],
                                     dict(pending=False, own_processes_empty=True, observed_receipt=receipt))
            checks.assertEqual((release['status'], release['invocations']), ('RELEASED', 1))
            checks.assertTrue(release['release_proof']['owned_native_closed'])
            checks.assertFalse(output.exists())  # The native-only worker leaves publication to QA.
            print('PASS: pregrant staging, contract mismatch refusal, child dispatch, nested context timing, '
                  'unchanged receipt, replay refusal, RELEASED/1')
        finally:
            broker.db.close()


if __name__ == '__main__':
    main()
