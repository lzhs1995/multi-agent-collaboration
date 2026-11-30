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
import unittest
from unittest.mock import patch
import uuid

from resource_broker import Broker, ResourceBusy
from word_owned_release import OwnedReleaseError
from word_owned_worker import prepare_bound_export, run_prepared_export


def run_worker(service, runtime, job):
    prepared = job['prepared']
    lease = job['lease']
    paths = json.loads(Path(prepared['manifest']['path']).read_text())['paths']
    focus = Path(job['focus'])
    identity = focus.stat()
    instance = {'pid': 9001, 'birth': 'fixture start'}

    def observe(owned, expected_instance=None):
        if owned != prepared['contract']['owned_document'] or expected_instance not in (None, instance):
            raise AssertionError('Unexpected observer target')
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

    return run_prepared_export(service, prepared, task_id=lease['task_id'], ticket=lease['id'],
                               token=lease['token'], contract=job['approved'], runtime=runtime,
                               focus_lock=focus, focus_identity=[identity.st_dev, identity.st_ino],
                               observer=observe, runner=runner)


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
            print('PASS: pregrant staging, contract mismatch refusal, child dispatch, replay refusal, RELEASED/1')
        finally:
            broker.db.close()


if __name__ == '__main__':
    main()
