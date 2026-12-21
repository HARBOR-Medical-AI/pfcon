"""Tests of the manager that the settings name, and of the holder of a worker's one."""

import contextlib
import threading
import unittest
from unittest import mock

from pfcon.compute.abstractmgr import SharedManager
from pfcon.compute.managers import get_compute_mgr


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
        with self.assertLogs("pfcon.compute.abstractmgr", "ERROR") as logs:
            first.start()
            self.assertTrue(entered.wait(10))  # the first holds the lock, in make
            waiter.start()
            self.assertTrue(at_lock.acquire(timeout=10))  # the first's own arrival
            self.assertTrue(at_lock.acquire(timeout=10))  # the waiter's
            release.set()
            first.join(10)
            waiter.join(10)
        self.assertEqual(len(logs.records), 1)  # the try's traceback, not the waiter's
        for name in ("first", "waiter"):  # one outage, one answer
            self.assertEqual(errors[name].status_code, 503)
            self.assertIn("the engine did not answer", str(errors[name]))
        self.assertIsInstance(errors["first"].__cause__, RuntimeError)
        make.side_effect, make.return_value = None, mock.sentinel.manager
        self.assertIs(shared.get(), mock.sentinel.manager)  # the next one tries again
        self.assertEqual(make.call_count, 2)


class TestComputeManagerOfTheSettings(unittest.TestCase):
    """The manager that ``CONTAINER_ENV`` names, and its aliases."""

    def test_the_settings_choose_the_manager(self):
        names = ("DockerManager", "SwarmManager", "KubernetesManager")
        chosen = {
            "docker": "DockerManager",
            "podman": "DockerManager",
            "swarm": "SwarmManager",
            "kubernetes": "KubernetesManager",
            "openshift": "KubernetesManager",
        }
        with contextlib.ExitStack() as patches:
            classes = {
                name: patches.enter_context(
                    mock.patch(f"pfcon.compute.managers.{name}")
                )
                for name in names
            }
            for container_env, name in chosen.items():
                with self.subTest(container_env):
                    made = get_compute_mgr(container_env, {})
                    self.assertIs(made, classes[name].return_value)

    def test_another_environment_is_refused(self):
        """Config refuses it first, at startup."""
        with self.assertRaises(ValueError):
            get_compute_mgr("cromwell", {})
