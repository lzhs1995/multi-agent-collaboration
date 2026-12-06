import os
import threading
import unittest
from unittest.mock import patch

from word_owned_worker import measured_word_lock, physical_bounds


class WordTimingTests(unittest.TestCase):
    context = dict(enter_before_ns=1, entered_ns=5, exit_before_ns=10, exited_ns=14)

    def test_only_explicit_keyword_receives_the_sink(self):
        def old(owner, **kwargs):
            return kwargs

        def new(owner, *, measurement=None):
            return measurement

        def positional(owner, measurement='default'):
            return measurement

        sink = {}
        self.assertEqual(measured_word_lock(old, 'worker', sink), {})
        self.assertEqual(measured_word_lock(positional, 'worker', sink), 'default')
        self.assertIs(measured_word_lock(new, 'worker', sink), sink)
        with patch('inspect.signature', side_effect=ValueError):
            self.assertIsNone(measured_word_lock(new, 'worker', sink))

    def test_unknown_and_inconsistent_samples_have_no_bounds(self):
        data = dict(schema='word-lock-measurement-v1', kind='physical', state='RELEASED',
                    backend='flock', clock='monotonic_ns', pid=os.getpid(), thread_id=threading.get_ident(),
                    acquire_before_ns=2, acquire_after_ns=4, release_before_ns=11, release_after_ns=13,
                    physical_hold_lower_ns=7, physical_hold_upper_ns=11)
        self.assertEqual(physical_bounds(data, self.context), (7, 11))
        for changes in (dict(kind='reentrant'), dict(state='RELEASE_UNCONFIRMED'), dict(state='NOT_ACQUIRED'),
                        dict(physical_hold_lower_ns=True), dict(physical_hold_upper_ns=12), dict(pid=-1),
                        dict(thread_id=-1), dict(release_before_ns=8), dict(release_after_ns=None)):
            with self.subTest(changes=changes):
                self.assertEqual(physical_bounds(dict(data, **changes), self.context), (None, None))

    def test_lock_error_propagates_without_a_second_call(self):
        calls = []

        def broken(owner, *, measurement=None):
            calls.append(owner)
            raise TypeError('runtime error')

        with self.assertRaisesRegex(TypeError, 'runtime error'):
            measured_word_lock(broken, 'worker', {})
        self.assertEqual(calls, ['worker'])


if __name__ == '__main__':
    unittest.main()
