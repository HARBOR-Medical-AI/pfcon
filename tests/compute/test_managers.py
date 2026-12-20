"""Tests of the holder of a worker's compute manager, without the application."""

import threading
import unittest
from unittest import mock

from pfcon.compute.managers import SharedManager


class TestSharedManager(unittest.TestCase):
    def test_requests_that_waited_for_a_failed_try_do_not_try_again(self):
        """An engine that does not answer would hold them in turn, a minute each."""
        entered, release = threading.Event(), threading.Event()
        at_lock = threading.Semaphore(0)

        def fail():
            entered.set()
            release.wait(10)
            raise RuntimeError("the engine did not answer")

        class Lock:
            """The manager's lock, which tells when a request reaches it."""

            def __init__(self, lock):
                self.lock = lock

            def __enter__(self):
                at_lock.release()
                return self.lock.__enter__()

            def __exit__(self, *error):
                return self.lock.__exit__(*error)

        make = mock.Mock(side_effect=fail)
        shared, errors = SharedManager(make), {}
        shared._lock = Lock(shared._lock)

        def get(name):
            try:
                shared.get()
            except Exception as e:  # noqa: BLE001 - the test looks at every error
                errors[name] = e

        first = threading.Thread(target=get, args=("first",))
        waiter = threading.Thread(target=get, args=("waiter",))
        first.start()
        self.assertTrue(entered.wait(10))  # the first holds the lock, in make
        waiter.start()
        self.assertTrue(at_lock.acquire(timeout=10))  # the first's own arrival
        self.assertTrue(at_lock.acquire(timeout=10))  # the waiter's
        release.set()
        first.join(10)
        waiter.join(10)
        for name in ("first", "waiter"):  # one outage, one answer
            self.assertEqual(errors[name].status_code, 503)
            self.assertIn("the engine did not answer", str(errors[name]))
        self.assertIsInstance(errors["first"].__cause__, RuntimeError)
        make.side_effect, make.return_value = None, mock.sentinel.manager
        self.assertIs(shared.get(), mock.sentinel.manager)  # the next one tries again
        self.assertEqual(make.call_count, 2)
