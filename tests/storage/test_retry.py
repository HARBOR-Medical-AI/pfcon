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


def test_an_error_that_no_attempt_mends_goes_to_the_caller_at_once(monkeypatch, caplog):
    sleeps = []
    monkeypatch.setattr("pfcon.storage.retry.time.sleep", sleeps.append)
    request = Flaky(failures=5, error=FileNotFoundError)

    with pytest.raises(FileNotFoundError, match="failure 1"):
        Retry(OSError, gives_up_on=lambda e: isinstance(e, FileNotFoundError))(request)
    assert request.calls == 1
    assert sleeps == []
    assert caplog.records == []  # the caller says what a missing object means


def test_an_error_not_given_up_on_is_tried_again():
    request = Flaky(failures=2, error=TimeoutError)

    retry = Retry(
        OSError, delay=0, gives_up_on=lambda e: isinstance(e, FileNotFoundError)
    )
    assert retry(request) == "answer"
    assert request.calls == 3


def test_by_default_every_error_is_tried_again():
    assert Retry(OSError).gives_up_on(FileNotFoundError("gone")) is False


def test_an_error_given_up_on_after_others_ends_the_tries(caplog):
    errors = iter([TimeoutError("busy"), FileNotFoundError("gone"), TimeoutError()])
    calls = []

    def request():
        calls.append(1)
        raise next(errors)

    retry = Retry(
        OSError, delay=0, gives_up_on=lambda e: isinstance(e, FileNotFoundError)
    )
    with pytest.raises(FileNotFoundError):
        retry(request)
    assert len(calls) == 2  # an object deleted between two tries
    assert [record.getMessage() for record in caplog.records] == ["busy"]
