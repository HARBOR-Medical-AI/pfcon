"""Tests of S3Manager's requests, with a fake boto3 client."""

import dataclasses
from unittest import mock

from botocore.exceptions import ClientError

from pfcon.storage.retry import Retry
from pfcon.storage.s3manager import S3Manager


def manager(client):
    """Return an S3Manager on the fake client, with its own retries but no waits."""
    mgr = S3Manager("users", {"endpoint_url": "http://s3-service:9000"})
    mgr._client = client
    mgr.retry = dataclasses.replace(S3Manager.retry, delay=0)
    return mgr


def error(code):
    return ClientError({"Error": {"Code": code, "Message": code}}, "Request")


def test_client_errors_are_tried_five_times():
    assert S3Manager.retry == Retry(ClientError, attempts=5, delay=0.4)


def test_a_listing_that_fails_on_a_page_lists_each_key_once():
    attempts = []

    def paginate(**kwargs):
        attempts.append(kwargs)
        yield {"Contents": [{"Key": "a/1"}, {"Key": "a/2"}]}
        if len(attempts) == 1:
            raise error("500")
        yield {"Contents": [{"Key": "a/3"}]}

    client = mock.Mock()
    client.get_paginator.return_value.paginate.side_effect = paginate

    assert manager(client).ls("a") == ["a/1", "a/2", "a/3"]
    assert attempts == [{"Bucket": "users", "Prefix": "a"}] * 2


def test_a_missing_object_is_asked_for_once():
    client = mock.Mock()
    client.head_object.side_effect = error("404")

    assert manager(client).obj_exists("a/1") is False
    client.head_object.assert_called_once_with(Bucket="users", Key="a/1")


def test_a_download_is_retried():
    body = mock.Mock()
    body.read.return_value = b"data"
    client = mock.Mock()
    client.get_object.side_effect = [error("500"), {"Body": body}]

    assert manager(client).download_obj("a/1") == b"data"
    assert client.get_object.call_count == 2


def test_text_is_uploaded_as_utf8():
    client = mock.Mock()

    manager(client).upload_obj("a/1", "é", content_type="text/plain")
    client.put_object.assert_called_once_with(
        Bucket="users", Key="a/1", Body="é".encode(), ContentType="text/plain"
    )
