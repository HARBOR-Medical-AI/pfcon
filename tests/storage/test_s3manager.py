"""Tests of S3Manager, with a mocked, an in-memory or a stubbed boto3 client.

S3ManagerListingTests are CUBE's, for the operations pfcon keeps. They keep CUBE's test
names, but its tests of walk test tree, and those of copies test the transfers. The
other tests are pfcon's own. S3ManagerRequestTests check what the manager asks its
client. S3ManagerPathOpsTests, CUBE's name, runs the contracts on a fake client that
keeps objects in memory. A real botocore client on a Stubber checks the requests
against botocore's model of S3.
"""

import io
import os
import threading
from unittest import TestCase, mock

import boto3
import pytest
from botocore.exceptions import (
    ClientError,
    EndpointConnectionError,
    IncompleteReadError,
    ResponseStreamingError,
)
from botocore.exceptions import ReadTimeoutError as BotoReadTimeoutError
from botocore.response import StreamingBody
from botocore.stub import ANY, Stubber
from urllib3.exceptions import ProtocolError, ReadTimeoutError

from path_contract import PathContractTests
from pfcon.storage.retry import Retry
from pfcon.storage.s3manager import _S3_CLIENT_CONFIG, S3Manager
from transfer_contract import TransferContractTests

from .helpers import local_files, temporary_folder, without_waits


def body(data):
    """Return a response body as botocore gives it."""
    return StreamingBody(io.BytesIO(data), len(data))


class S3ManagerListingTests(TestCase):
    """What ``S3Manager.ls`` and ``tree`` ask their client, a mock.

    No S3 service is needed.
    """

    def setUp(self):
        self.manager = without_waits(S3Manager("bucket", {}))
        self.manager._client = mock.Mock()
        self.list = self.manager._client.list_objects_v2

    @staticmethod
    def page(keys, token=None):
        """Return a listing response holding ``keys``.

        Another one follows it when ``token`` is given.
        """
        resp = {
            "Contents": [{"Key": key, "Size": len(key)} for key in keys],
            "IsTruncated": token is not None,
        }
        if token is not None:
            resp["NextContinuationToken"] = token
        return resp

    def test_a_limit_asks_for_that_many_keys_at_most(self):
        self.list.side_effect = [
            self.page(["a/1", "a/2"]),
            self.page(["a/1"] * 1000, "t"),
            self.page(["a/2"] * 500),
            self.page(["a/1"]),
        ]

        self.assertEqual(self.manager.ls("a/", limit=2), ["a/1", "a/2"])
        self.assertEqual(len(self.manager.ls("a/", limit=1500)), 1500)
        self.manager.ls("a/")

        self.assertEqual(
            self.list.call_args_list,
            [
                mock.call(Bucket="bucket", Prefix="a/", MaxKeys=2),
                mock.call(Bucket="bucket", Prefix="a/", MaxKeys=1000),
                mock.call(
                    Bucket="bucket", Prefix="a/", MaxKeys=500, ContinuationToken="t"
                ),
                mock.call(Bucket="bucket", Prefix="a/", MaxKeys=1000),
            ],
        )

    def test_a_request_that_fails_is_made_again_on_its_own(self):
        error = ClientError({"Error": {"Code": "SlowDown"}}, "ListObjectsV2")
        self.list.side_effect = [self.page(["a/1"], "t"), error, self.page(["a/2"])]

        with self.assertLogs("pfcon.storage.retry", "ERROR"):
            self.assertEqual(self.manager.ls("a/"), ["a/1", "a/2"])

        tokens = [c.kwargs.get("ContinuationToken") for c in self.list.call_args_list]
        self.assertEqual(tokens, [None, "t", "t"])

    def test_a_tree_lists_the_folder_with_sizes_a_page_at_a_time(self):
        self.list.side_effect = [
            self.page(["a/data/x", "a/data/sub/y"], "t"),
            self.page(["a/data/z"]),
        ]

        objects = list(self.manager.tree("a/data/"))

        self.assertEqual(
            objects, [("a/data/x", 8), ("a/data/sub/y", 12), ("a/data/z", 8)]
        )
        # not a/data_2's objects
        self.assertEqual(
            {c.kwargs["Prefix"] for c in self.list.call_args_list}, {"a/data/"}
        )

    def test_a_tree_leaves_the_markers_of_folders_out(self):
        self.list.side_effect = [self.page(["a/data/sub/", "a/data/sub/x"])]

        self.assertEqual(list(self.manager.tree("a/data/")), [("a/data/sub/x", 12)])

    def test_a_listing_cut_short_without_a_token_says_so(self):
        cut = self.page(["a/1"])
        cut["IsTruncated"] = True
        self.list.side_effect = [cut]

        with self.assertRaisesRegex(ValueError, "without a continuation token"):
            self.manager.ls("a/")

    def test_is_missing_says_s3_has_no_such_key(self):
        for code, missing in (
            ("NoSuchKey", True),
            ("404", True),
            ("SlowDown", False),
            ("AccessDenied", False),
            ("403", False),
            ("NoSuchBucket", False),
        ):
            with self.subTest(code=code):
                error = ClientError({"Error": {"Code": code}}, "GetObject")
                self.assertEqual(self.manager.is_missing(error), missing)

    def asked(self):
        return [
            (c.kwargs["Prefix"], c.kwargs["MaxKeys"]) for c in self.list.call_args_list
        ]

    def test_a_path_exists_when_its_object_or_its_folder_does(self):
        self.list.side_effect = [
            self.page(["a"]),
            self.page(["a-b"]),
            self.page(["a/1"]),
            self.page(["a-b"]),
            self.page([]),
        ]

        self.assertTrue(self.manager.path_exists("a"))  # the object at a, listed first
        self.assertTrue(self.manager.path_exists("a"))  # its folder
        self.assertFalse(self.manager.path_exists("a"))  # a sibling, not a

        self.assertEqual(
            self.asked(), [("a", 1), ("a", 1), ("a/", 1), ("a", 1), ("a/", 1)]
        )
        self.assertFalse(self.manager.path_exists(""))

    def test_deleting_a_key_s3_does_not_have_is_no_error(self):
        delete = self.manager._client.delete_object
        delete.side_effect = ClientError(
            {"Error": {"Code": "NoSuchKey"}}, "DeleteObject"
        )

        with self.assertNoLogs(level="ERROR"):
            self.manager.delete_obj("a/1")

        delete.assert_called_once_with(Bucket="bucket", Key="a/1")  # not made again

    def test_downloading_a_key_s3_does_not_have_raises_at_once(self):
        get = self.manager._client.get_object
        get.side_effect = ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")

        with (
            self.assertNoLogs(level="ERROR"),
            self.assertRaises(ClientError) as raised,
        ):
            self.manager.download_obj("a/1")

        self.assertTrue(self.manager.is_missing(raised.exception))
        get.assert_called_once_with(Bucket="bucket", Key="a/1")  # not made again

    def test_many_transfers_share_one_client_made_before_them(self):
        self.manager._client = None
        made_in = []
        paths = local_files(temporary_folder(self), 40)

        with mock.patch("pfcon.storage.s3manager.boto3.client") as client:
            client.side_effect = lambda *args, **kwargs: (
                made_in.append(threading.get_ident()) or mock.DEFAULT
            )
            self.manager.upload_objs((f"b/{i}", path) for i, path in enumerate(paths))

        # in the calling thread: boto3's default session may not make two at once
        self.assertEqual(made_in, [threading.get_ident()])
        self.assertEqual(
            sorted(
                call.kwargs["Key"]
                for call in client.return_value.put_object.call_args_list
            ),
            sorted(f"b/{i}" for i in range(40)),
        )

    def test_a_transfer_that_fails_in_a_thread_raises_its_error(self):
        missing = ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")

        def get_object(**kwargs):
            if kwargs["Key"] == "a/7":
                raise missing
            return {"Body": body(b"data")}

        self.manager._client.get_object.side_effect = get_object
        folder = temporary_folder(self)

        with self.assertRaises(ClientError) as raised:
            self.manager.download_objs(
                (f"a/{i}", os.path.join(folder, "down", str(i))) for i in range(40)
            )

        self.assertIs(raised.exception, missing)  # not made again: it is missing
        asked = [
            c.kwargs["Key"] for c in self.manager._client.get_object.call_args_list
        ]
        self.assertEqual(asked.count("a/7"), 1)


class S3ManagerRequestTests(TestCase):
    """What the manager asks its client, a mock: pfcon's own tests.

    Each request is made again after an error, but one that says a key is missing.
    """

    def setUp(self):
        self.manager = without_waits(S3Manager("bucket", {}))
        self.client = self.manager._client = mock.Mock()

    def test_client_errors_are_tried_five_times_but_a_missing_object(self):
        # the errors of a body cut short: botocore tries a request's again itself
        self.assertEqual(
            self.manager.retry,
            Retry(
                (ClientError, ResponseStreamingError, IncompleteReadError),
                attempts=5,
                delay=0,
                gives_up_on=self.manager.is_missing,
            ),
        )
        self.assertEqual(S3Manager("bucket", {}).retry.delay, 0.4)

    def test_a_page_holds_s3s_most_keys(self):
        self.assertEqual(S3Manager.PAGE_SIZE, 1000)

    def test_a_limit_met_on_a_page_cut_short_asks_for_no_more(self):
        self.client.list_objects_v2.side_effect = [
            S3ManagerListingTests.page(["a/1", "a/2"], "t")
        ]

        self.assertEqual(self.manager.ls("a/", limit=2), ["a/1", "a/2"])
        self.client.list_objects_v2.assert_called_once_with(
            Bucket="bucket", Prefix="a/", MaxKeys=2
        )

    def test_a_missing_bucket_is_made_in_the_region_given(self):
        missing = ClientError({"Error": {"Code": "404"}}, "HeadBucket")
        for region, made in (
            ("us-east-1", {"Bucket": "bucket"}),
            (
                "eu-west-1",
                {
                    "Bucket": "bucket",
                    "CreateBucketConfiguration": {"LocationConstraint": "eu-west-1"},
                },
            ),
        ):
            with self.subTest(region=region):
                manager = S3Manager("bucket", {"region_name": region})
                manager._client = client = mock.Mock()
                client.head_bucket.side_effect = missing

                manager.create_container()

                client.create_bucket.assert_called_once_with(**made)

    def test_a_bucket_that_cannot_be_checked_is_not_made(self):
        self.client.head_bucket.side_effect = ClientError(
            {"Error": {"Code": "403"}}, "HeadBucket"
        )

        with (
            self.assertLogs("pfcon.storage.s3manager", "ERROR"),
            self.assertRaises(ClientError),
        ):
            self.manager.create_container()
        self.client.create_bucket.assert_not_called()
        self.client.head_bucket.assert_called_once_with(Bucket="bucket")

    def test_text_is_uploaded_as_utf8_with_its_content_type(self):
        self.manager.upload_obj("a/1", "é", content_type="text/plain")

        self.client.put_object.assert_called_once_with(
            Bucket="bucket", Key="a/1", Body="é".encode(), ContentType="text/plain"
        )

    def test_each_request_is_made_again_after_an_error(self):
        busy = ClientError({"Error": {"Code": "SlowDown"}}, "Request")
        for method, operation, answer, result in (
            ("put_object", lambda m: m.upload_obj("a/1", b"data"), {}, None),
            (
                "get_object",
                lambda m: m.download_obj("a/1"),
                {"Body": body(b"data")},
                b"data",
            ),
            ("head_object", lambda m: m.obj_exists("a/1"), {}, True),
            ("delete_object", lambda m: m.delete_obj("a/1"), {}, None),
        ):
            with self.subTest(method=method):
                request = getattr(self.client, method)
                request.side_effect = [busy, answer]

                with self.assertLogs("pfcon.storage.retry", "ERROR"):
                    self.assertEqual(operation(self.manager), result)
                self.assertEqual(request.call_count, 2)

    def test_a_request_that_botocore_gave_up_on_is_not_made_again(self):
        # botocore tried it again already: more tries would only delay the failure
        self.client.head_object.side_effect = EndpointConnectionError(
            endpoint_url="http://s3-service:9000"
        )

        with self.assertRaises(EndpointConnectionError):
            self.manager.obj_exists("a/1")
        self.assertEqual(self.client.head_object.call_count, 1)

    def test_a_request_that_stalls_is_not_made_again(self):
        # botocore tried it again already: only a body that stalls is cut short
        self.client.get_object.side_effect = BotoReadTimeoutError(
            endpoint_url="http://s3-service:9000"
        )
        file_path = os.path.join(temporary_folder(self), "a.txt")

        with self.assertRaises(BotoReadTimeoutError):
            self.manager.download_objs([("a/1", file_path)])
        self.assertEqual(self.client.get_object.call_count, 1)

    def test_a_download_is_retried(self):
        self.client.get_object.side_effect = [
            ClientError({"Error": {"Code": "500"}}, "GetObject"),
            {"Body": body(b"data")},
        ]

        with self.assertLogs("pfcon.storage.retry", "ERROR"):
            self.assertEqual(self.manager.download_obj("a/1"), b"data")
        self.assertEqual(self.client.get_object.call_count, 2)


class FakeS3:
    """An S3 bucket in memory, whose client lists keys as S3 does.

    A listing request returns ``page_size`` keys at most, then a continuation token.
    It records each request but a listing's, with its key.
    """

    page_size = 2

    def __init__(self):
        self.objects = {}
        self.requests = []
        self.listed = []  # the parameters of each listing request

    def list_objects_v2(self, Bucket, Prefix, MaxKeys=1000, ContinuationToken=None):
        self.listed.append(dict(Prefix=Prefix, ContinuationToken=ContinuationToken))
        keys = sorted(key for key in self.objects if key.startswith(Prefix))
        start = int(ContinuationToken or 0)
        end = start + min(MaxKeys, self.page_size)
        resp = {"KeyCount": len(keys[start:end]), "IsTruncated": end < len(keys)}
        if keys[start:end]:  # S3 leaves Contents out of an empty page
            resp["Contents"] = [
                {"Key": key, "Size": len(self.objects[key])} for key in keys[start:end]
            ]
        if resp["IsTruncated"]:
            resp["NextContinuationToken"] = str(end)
        return resp

    def get_paginator(self, operation):
        """Return a paginator of listings, as boto3 gives one to master's ls."""
        return mock.Mock(paginate=self.paginate)

    def paginate(self, **request):
        while True:
            resp = self.list_objects_v2(**request)
            yield resp
            if not resp["IsTruncated"]:
                return
            request["ContinuationToken"] = resp["NextContinuationToken"]

    def data(self, operation, key, code):
        """Return the bytes of an object, or raise S3's error for a missing key."""
        self.requests.append((operation, key))
        if key not in self.objects:
            raise ClientError({"Error": {"Code": code, "Message": key}}, operation)
        return self.objects[key]

    def head_object(self, Bucket, Key):
        self.data("HeadObject", Key, "404")
        return {}

    def get_object(self, Bucket, Key):
        return {"Body": body(self.data("GetObject", Key, "NoSuchKey"))}

    def put_object(self, Bucket, Key, Body, ContentType=None):
        self.requests.append(("PutObject", Key))
        self.objects[Key] = Body.read() if hasattr(Body, "read") else Body

    def delete_object(self, Bucket, Key):
        self.requests.append(("DeleteObject", Key))
        self.objects.pop(Key, None)  # S3 answers 204 for a key it does not have


class S3ManagerPathOpsTests(PathContractTests, TransferContractTests, TestCase):
    """The path contract on S3Manager's code, with S3 in memory."""

    def setUp(self):
        self.s3 = FakeS3()
        self.manager = without_waits(S3Manager("bucket", {}))
        self.manager._client = self.s3

    def test_a_listing_leaves_out_a_sibling_and_follows_every_page(self):
        self.upload(*(f"home/u/feeds/feed_1/{i}.txt" for i in range(5)))
        self.upload("home/u/feeds/feed_10/c.txt", "home/u/feeds/feed_1-x.txt")

        listed = self.manager.ls("home/u/feeds/feed_1")

        self.assertEqual(listed, [f"home/u/feeds/feed_1/{i}.txt" for i in range(5)])
        # one request for the object at the path, three for its folder's 5 keys
        tokens = [r["ContinuationToken"] for r in self.s3.listed]
        self.assertEqual(tokens, [None, None, "2", "4"])

    def test_a_transfer_tried_again_moves_its_whole_file(self):
        self.s3.objects["test/down.txt"] = b"0123456789"
        get_object, put_object, tries = self.s3.get_object, self.s3.put_object, []

        def get_fails_once(Bucket, Key):
            tries.append(("get", Key))
            if len(tries) == 1:  # before the body, as S3's errors come
                raise ClientError({"Error": {"Code": "SlowDown"}}, "GetObject")
            return get_object(Bucket, Key)

        def put_cut_once(Bucket, Key, Body, ContentType=None):
            tries.append(("put", Key))
            if len(tries) == 3:
                Body.read(4)  # as a request cut short has read part of the file
                raise ClientError({"Error": {"Code": "SlowDown"}}, "PutObject")
            put_object(Bucket, Key, Body, ContentType)

        folder = self.local_folder()
        sent = os.path.join(folder, "up.txt")
        with open(sent, "wb") as f:
            f.write(b"0123456789")
        self.s3.get_object, self.s3.put_object = get_fails_once, put_cut_once
        with self.assertLogs("pfcon.storage.retry", "ERROR"):
            self.manager.download_objs([("test/down.txt", os.path.join(folder, "d"))])
            self.manager.upload_objs([("test/up.txt", sent)])

        self.assertEqual(len(tries), 4)
        with open(os.path.join(folder, "d"), "rb") as f:
            self.assertEqual(f.read(), b"0123456789")
        self.assertEqual(self.s3.objects["test/up.txt"], b"0123456789")

    def test_a_missing_object_is_asked_for_once(self):
        with self.assertRaises(ClientError):
            self.manager.download_obj("test/none.txt")
        self.assertFalse(self.manager.obj_exists("test/none.txt"))

        self.assertEqual(
            self.s3.requests,
            [("GetObject", "test/none.txt"), ("HeadObject", "test/none.txt")],
        )

    def broken_bodies(self, times, broken):
        """Make the bodies of the first downloads broken ones, from their data."""
        get_object, tries = self.s3.get_object, []

        def get(Bucket, Key):
            tries.append(Key)
            resp = get_object(Bucket, Key)
            if len(tries) <= times:
                resp["Body"] = broken(self.s3.objects[Key])
            return resp

        self.s3.get_object = get
        return tries

    def test_a_body_cut_midway_is_downloaded_again(self):
        self.manager.CHUNK_SIZE = 4
        self.s3.objects["test/a.txt"] = b"0123456789"
        tries = self.broken_bodies(1, CutStream.body)
        file_path = os.path.join(self.local_folder(), "a.txt")

        with self.assertLogs("pfcon.storage.retry", "ERROR") as logs:
            self.manager.download_objs([("test/a.txt", file_path)])

        self.assertEqual(len(tries), 2)
        self.assertIn("Connection broken", logs.output[0])
        with open(file_path, "rb") as f:
            self.assertEqual(f.read(), b"0123456789")

    def test_a_body_that_stalls_midway_is_downloaded_again(self):
        self.manager.CHUNK_SIZE = 4
        self.s3.objects["test/a.txt"] = b"0123456789"
        tries = self.broken_bodies(1, StalledStream.body)
        file_path = os.path.join(self.local_folder(), "a.txt")

        with self.assertLogs("pfcon.storage.retry", "ERROR") as logs:
            self.manager.download_objs([("test/a.txt", file_path)])

        self.assertEqual(len(tries), 2)
        self.assertIn("Read timeout on endpoint URL", logs.output[0])
        with open(file_path, "rb") as f:
            self.assertEqual(f.read(), b"0123456789")

    def test_a_link_file_whose_body_stalls_is_read_again(self):
        # the walk reads each link file with download_obj
        self.s3.objects["test/x.chrislink"] = b"home/u/uploads"
        tries = self.broken_bodies(1, StalledStream.body)

        with self.assertLogs("pfcon.storage.retry", "ERROR"):
            self.assertEqual(
                self.manager.download_obj("test/x.chrislink"), b"home/u/uploads"
            )
        self.assertEqual(len(tries), 2)

    def test_a_body_shorter_than_its_length_is_downloaded_again(self):
        self.s3.objects["test/a.txt"] = b"0123456789"
        tries = self.broken_bodies(
            1, lambda data: StreamingBody(io.BytesIO(data[:5]), 10)
        )
        file_path = os.path.join(self.local_folder(), "a.txt")

        with self.assertLogs("pfcon.storage.retry", "ERROR"):
            self.manager.download_objs([("test/a.txt", file_path)])

        self.assertEqual(len(tries), 2)
        with open(file_path, "rb") as f:
            self.assertEqual(f.read(), b"0123456789")

    def test_a_download_cut_at_each_try_leaves_no_part_of_its_file(self):
        self.manager.CHUNK_SIZE = 4
        self.s3.objects["test/a.txt"] = b"0123456789"
        tries = self.broken_bodies(5, CutStream.body)
        file_path = os.path.join(self.local_folder(), "a.txt")

        with (
            self.assertLogs("pfcon.storage.retry", "ERROR"),
            self.assertRaises(ResponseStreamingError),
        ):
            self.manager.download_objs([("test/a.txt", file_path)])

        self.assertEqual(len(tries), 5)
        self.assertFalse(os.path.exists(file_path))


class CutStream(io.BytesIO):
    """A raw response stream whose connection breaks after its first 4 bytes."""

    def read(self, size=-1):
        if self.tell() >= 4:
            raise ProtocolError("Connection broken: IncompleteRead")
        return super().read(4 if size is None or size < 0 else min(size, 4))

    @classmethod
    def body(cls, data):
        """Return a body of botocore's whose stream breaks, holding the data."""
        return StreamingBody(cls(data), len(data))


@pytest.fixture
def stubbed():
    """Return an S3Manager on a stubbed botocore client, and the requests it makes.

    Each request is the operation's name and its parameters. The stubber checks each
    against botocore's model of S3, and answers with the responses added to it.
    """
    client = boto3.client(
        "s3",
        endpoint_url="http://s3-service:9000",
        aws_access_key_id="key",
        aws_secret_access_key="secret",
        region_name="us-east-1",
        config=_S3_CLIENT_CONFIG,
    )
    requests = []
    client.meta.events.register(
        "before-parameter-build.s3",
        lambda params, model, **kwargs: requests.append((model.name, dict(params))),
    )
    manager = without_waits(S3Manager("users", {}))
    manager._client = client
    with Stubber(client) as stubber:
        yield manager, stubber, requests


def test_a_listing_cut_short_without_a_token_raises(stubbed):
    manager, stubber, _ = stubbed
    stubber.add_response(
        "list_objects_v2",
        {"Contents": [{"Key": "a/1", "Size": 1}], "IsTruncated": True, "KeyCount": 1},
    )

    with pytest.raises(ValueError, match="without a continuation token"):
        manager.ls("a/")


def test_a_page_that_fails_is_asked_for_again_alone(stubbed, caplog):
    manager, stubber, requests = stubbed
    stubber.add_response(
        "list_objects_v2",
        {
            "Contents": [{"Key": "a/1", "Size": 1}],
            "IsTruncated": True,
            "NextContinuationToken": "t",
        },
    )
    stubber.add_client_error(
        "list_objects_v2", service_error_code="SlowDown", http_status_code=503
    )
    stubber.add_response(
        "list_objects_v2",
        {"Contents": [{"Key": "a/2", "Size": 1}], "IsTruncated": False},
    )

    assert manager.ls("a/") == ["a/1", "a/2"]
    assert [params.get("ContinuationToken") for _, params in requests] == [
        None,
        "t",
        "t",
    ]
    assert [r.levelname for r in caplog.records] == ["ERROR"]


def test_a_missing_key_is_asked_for_once(stubbed, caplog):
    manager, stubber, requests = stubbed
    for _ in range(5):
        stubber.add_client_error(
            "get_object", service_error_code="NoSuchKey", http_status_code=404
        )

    with pytest.raises(ClientError) as raised:
        manager.download_obj("a/1")

    assert requests == [("GetObject", {"Bucket": "users", "Key": "a/1"})]
    assert caplog.records == []
    assert manager.is_missing(raised.value)


class RecordingBody(StreamingBody):
    """A response body that records the chunk sizes asked of it, and its closing."""

    def __init__(self, data):
        super().__init__(io.BytesIO(data), len(data))
        self.chunk_sizes, self.ended = [], False

    def iter_chunks(self, chunk_size=1024):
        self.chunk_sizes.append(chunk_size)
        return super().iter_chunks(chunk_size)

    def close(self):
        self.ended = True
        super().close()


def test_a_download_streams_its_body_a_chunk_at_a_time(stubbed, tmp_path):
    manager, stubber, _ = stubbed
    manager.CHUNK_SIZE = 3
    data = RecordingBody(b"0123456789")
    stubber.add_response(
        "get_object", {"Body": data}, {"Bucket": "users", "Key": "a/1"}
    )

    manager.download_objs([("a/1", str(tmp_path / "a" / "1"))])

    assert (tmp_path / "a" / "1").read_bytes() == b"0123456789"
    assert data.chunk_sizes == [3]
    assert data.ended


def test_an_upload_sends_the_open_file(stubbed, tmp_path):
    manager, stubber, requests = stubbed
    (tmp_path / "a.txt").write_bytes(b"0123456789")
    stubber.add_response(
        "put_object", {}, {"Bucket": "users", "Key": "a/1", "Body": ANY}
    )

    manager.upload_objs([("a/1", str(tmp_path / "a.txt"))])

    [(operation, params)] = requests
    assert operation == "PutObject"
    assert type(params["Body"]).__name__ == "BufferedReader"
    assert params["Body"].name == str(tmp_path / "a.txt")


class StalledStream(CutStream):
    """A raw response stream that stops sending after its first 4 bytes."""

    def read(self, size=-1):
        # a read of the whole body waits for its end, which never comes
        if self.tell() >= 4 or size is None or size < 0:
            raise ReadTimeoutError(None, "http://s3-service:9000", "Read timed out.")
        return io.BytesIO.read(self, min(size, 4))
