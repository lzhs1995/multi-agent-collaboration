import base64
import hashlib
import importlib.util
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock, patch

import word_owned_observer as observer


OWNED = '/tmp/owned.docx'
INSTANCE = dict(pid=123, birth='Thu Nov 26 10:00:00 2026')


def b64(value):
    return base64.b64encode(value.encode()).decode()


def wire(*, document='/tmp/中文\t文稿.docx', content='原文\t中文\nsecond\rparagraph', saved=False):
    return '\n'.join([
        'WORD_OWNED_OBSERVATION_V1\t1\t1',
        '\t'.join(['DOC', '1', b64(document), str(saved).lower(), b64(content)]),
        '\t'.join(['WIN', '1', b64(document), b64('中文\t标题'), 'true', b64('window state normal')]),
        'ACTIVE\t' + b64(document), 'FRONT\t' + b64('com.apple.Terminal'),
        'MODAL\tfalse', 'END'])


def result(stdout='', code=0, stderr=''):
    return subprocess.CompletedProcess([], code, stdout, stderr)


class ObserverTests(unittest.TestCase):
    def test_unicode_tabs_and_line_endings_hash_exact_bytes(self):
        got = observer.parse(wire(), INSTANCE, OWNED)
        self.assertEqual(got['documents'][0], dict(path='/tmp/中文\t文稿.docx', saved=False,
            text_sha256=hashlib.sha256('原文\t中文\nsecond\rparagraph'.encode()).hexdigest()))
        self.assertEqual(got['windows'][0]['name'], '中文\t标题')
        self.assertEqual(got['frontmost_bundle'], 'com.apple.Terminal')
        self.assertFalse(got['modal'])

    def test_zero_documents_has_explicit_null_active(self):
        raw = '\n'.join(['WORD_OWNED_OBSERVATION_V1\t0\t0', 'ACTIVE\t-',
                         'FRONT\t' + b64('com.apple.Terminal'), 'MODAL\tfalse', 'END'])
        self.assertEqual(observer.parse(raw, INSTANCE, OWNED)['active_document'], None)

    def test_missing_extra_duplicate_or_reordered_records_refused(self):
        raw = wire()
        invalid = [raw.rsplit('\n', 1)[0], raw + '\nEND',
                   raw.replace('ACTIVE\t', 'FRONT\t', 1),
                   raw.replace('DOC\t1', 'DOC\t2'), raw.replace('WIN\t1', 'WIN\t0'),
                   raw.replace('V1\t1\t1', 'V1\t2\t1'),
                   raw.replace('MODAL\tfalse', 'MODAL\tUNKNOWN')]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                observer.parse(value, INSTANCE, OWNED)

    def test_unknown_dirty_modal_and_active_refused(self):
        for raw in [wire().replace('\tfalse\t', '\tUNKNOWN\t'),
                    wire().replace('MODAL\tfalse', 'MODAL\ttrue'),
                    wire().replace('ACTIVE\t' + b64('/tmp/中文\t文稿.docx'), 'ACTIVE\t-')]:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                observer.parse(raw, INSTANCE, OWNED)

    def test_relative_path_and_owned_target_refused(self):
        for p in ['unsaved.docx', OWNED]:
            with self.subTest(p=p), self.assertRaises(ValueError):
                observer.parse(wire(document=p), INSTANCE, OWNED)

    def test_bad_base64_invalid_utf8_and_noncanonical_padding_refused(self):
        raw = wire()
        for malformed in ['%%%', '/w==', 'Zh==']:
            value = raw.replace(b64('原文\t中文\nsecond\rparagraph'), malformed)
            with self.subTest(value=value), self.assertRaises(ValueError):
                observer.parse(value, INSTANCE, OWNED)

    def test_observe_binds_same_process_before_and_after(self):
        process = f"{os.getuid()} {INSTANCE['birth']}\n"
        runner = Mock(side_effect=[result('123\n'), result(process), result(wire()),
                                   result('123\n'), result(process)])
        got = observer.observe(OWNED, expected_instance=INSTANCE, runner=runner)
        self.assertEqual(got['word_instance'], INSTANCE)
        self.assertEqual(len(runner.call_args_list), 5)
        commands = [call.args[0] for call in runner.call_args_list]
        self.assertEqual(commands[2][:2], ['/usr/bin/osascript', '-e'])
        self.assertEqual(commands[2][-1], '123')
        self.assertEqual([call.kwargs['timeout'] for call in runner.call_args_list], [5, 5, 25, 5, 5])

    def test_process_replaced_during_observation_refused(self):
        process = f"{os.getuid()} {INSTANCE['birth']}\n"
        runner = Mock(side_effect=[result('123\n'), result(process), result(wire()),
                                   result('124\n'), result(process)])
        with self.assertRaisesRegex(ValueError, 'INSTANCE_CHANGED'):
            observer.observe(OWNED, runner=runner)

    def test_wrong_expected_process_stops_before_native_read(self):
        runner = Mock(side_effect=[result('123\n'), result(f"{os.getuid()} {INSTANCE['birth']}\n")])
        with self.assertRaisesRegex(ValueError, 'INSTANCE_CHANGED'):
            observer.observe(OWNED, expected_instance=dict(INSTANCE, pid=99), runner=runner)
        self.assertEqual(runner.call_count, 2)

    def test_nonunique_missing_or_wrong_user_process_refused(self):
        for values in [[result('123\n124\n')], [result('', code=1)],
                       [result('123\n'), result(f"{os.getuid()+1} {INSTANCE['birth']}\n")]]:
            with self.subTest(values=values), self.assertRaises(ValueError):
                observer.observe(OWNED, runner=Mock(side_effect=values))

    def test_timeout_is_not_retried(self):
        runner = Mock(side_effect=subprocess.TimeoutExpired('pgrep', 5, output=b'partial', stderr=b'waiting'))
        with self.assertRaises(observer.ObserverCommandError) as caught:
            observer.observe(OWNED, runner=runner)
        self.assertEqual(runner.call_count, 1)
        self.assertEqual(caught.exception.details, dict(stage='WORD_PID',
            argv=['/usr/bin/pgrep', '-x', 'Microsoft Word'], returncode=None,
            stdout='partial', stderr='waiting', timeout=5, timed_out=True,
            error_type='TimeoutExpired'))

    def test_native_error_is_not_parsed_or_retried(self):
        runner = Mock(side_effect=[result('123\n'), result(f"{os.getuid()} {INSTANCE['birth']}\n"),
                                   result(wire(), code=1, stderr='WORD_MODAL_OR_SHEET_UNKNOWN')])
        with self.assertRaises(observer.ObserverCommandError) as caught:
            observer.observe(OWNED, runner=runner)
        self.assertEqual(runner.call_count, 3)
        details = caught.exception.details
        self.assertEqual(details['stage'], 'WORD_OBSERVATION')
        self.assertEqual(details['argv'], ['/usr/bin/osascript', '-e', observer.SCRIPT, '123'])
        self.assertEqual(details['returncode'], 1)
        self.assertEqual(details['stdout'], wire())
        self.assertEqual(details['stderr'], 'WORD_MODAL_OR_SHEET_UNKNOWN')
        self.assertEqual(details['timeout'], 25)
        self.assertFalse(details['timed_out'])

    def test_launch_error_keeps_original_diagnostics(self):
        runner = Mock(side_effect=FileNotFoundError('missing command'))
        with self.assertRaises(observer.ObserverCommandError) as caught:
            observer.observe(OWNED, runner=runner)
        self.assertEqual(caught.exception.details['stage'], 'WORD_PID')
        self.assertEqual(caught.exception.details['error_type'], 'FileNotFoundError')
        self.assertEqual(caught.exception.details['stderr'], 'missing command')
        self.assertIsNone(caught.exception.details['returncode'])
        self.assertFalse(caught.exception.details['timed_out'])

    def test_import_does_not_call_subprocess(self):
        with patch('subprocess.run', side_effect=AssertionError('import must not execute')):
            spec = importlib.util.spec_from_file_location('isolated_observer_import', Path(observer.__file__))
            spec.loader.exec_module(importlib.util.module_from_spec(spec))


if __name__ == '__main__':
    unittest.main()
