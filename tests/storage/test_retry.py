"""Tests of Retry, the policy of retries of the object storage managers."""

import pytest

from pfcon.storage.retry import Retry


class Flaky:
    """A request that fails a number of times, then answers."""

    def __init__(self, failures, error=OSError):
        self.failures = failures
        self.error = error
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if self.calls <= self.failures:
            raise self.error(f"failure {self.calls}")
        return "answer"


def test_a_request_is_sent_again_after_an_error():
    request = Flaky(failures=2)

    assert Retry(OSError, delay=0)(request) == "answer"
    assert request.calls == 3


def test_the_last_error_goes_to_the_caller():
    request = Flaky(failures=5)

    with pytest.raises(OSError, match="failure 5"):
        Retry(OSError, delay=0)(request)
    assert request.calls == 5


def test_another_error_is_not_retried():
    request = Flaky(failures=1, error=ValueError)

    with pytest.raises(ValueError):
        Retry(OSError, delay=0)(request)
    assert request.calls == 1


def test_no_wait_follows_the_last_attempt(monkeypatch):
    sleeps = []
    monkeypatch.setattr("pfcon.storage.retry.time.sleep", sleeps.append)

    with pytest.raises(OSError):
        Retry(OSError)(Flaky(failures=5))
    assert sleeps == [0.4] * 4


def test_attempts_are_apart(monkeypatch):
    sleeps = []
    monkeypatch.setattr("pfcon.storage.retry.time.sleep", sleeps.append)

    Retry(OSError)(Flaky(failures=2))
    assert sleeps == [0.4, 0.4]
