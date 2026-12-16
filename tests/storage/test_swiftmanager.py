"""Tests of SwiftManager's requests, with a fake swiftclient connection."""

import dataclasses
from unittest import mock

import pytest
from swiftclient.exceptions import ClientException

from pfcon.storage.retry import Retry
from pfcon.storage.swiftmanager import SwiftManager


def manager(conn):
    """Return a SwiftManager on the fake connection, with its retries but no waits."""
    mgr = SwiftManager("users", {"authurl": "http://swift_service:8080/auth/v1.0"})
    mgr._conn = conn
    mgr.retry = dataclasses.replace(SwiftManager.retry, delay=0)
    return mgr


def test_client_errors_are_tried_five_times():
    assert SwiftManager.retry == Retry(ClientException, attempts=5, delay=0.4)


def test_a_listing_is_retried():
    conn = mock.Mock()
    conn.get_container.side_effect = [ClientException("down"), ({}, [{"name": "a/1"}])]

    assert manager(conn).ls("a") == ["a/1"]
    conn.get_container.assert_called_with("users", prefix="a", full_listing=True)


def test_a_missing_object_is_asked_for_once():
    conn = mock.Mock()
    conn.head_object.side_effect = ClientException("gone", http_status=404)

    assert manager(conn).obj_exists("a/1") is False
    conn.head_object.assert_called_once_with("users", "a/1")


def test_an_upload_that_keeps_failing_gives_up():
    conn = mock.Mock()
    conn.put_object.side_effect = ClientException("down")

    with pytest.raises(ClientException):
        manager(conn).upload_obj("a/1", b"data")
    assert conn.put_object.call_count == 5
