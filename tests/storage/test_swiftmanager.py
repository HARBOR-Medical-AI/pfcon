"""Tests of SwiftManager, with a mocked or an in-memory swiftclient connection.

SwiftManagerListingTests are CUBE's, for the operations pfcon keeps. They keep CUBE's
test names, but its tests of walk test tree, and those of copies test the transfers.
SwiftManagerPathOpsTests, CUBE's name, runs the contracts on a fake connection. That
keeps objects in memory and lists them as Swift does. The other tests are pfcon's own.
SwiftManagerRequestTests check what the manager asks its connection, for instance.
"""

import os
import threading
import time
from unittest import TestCase, mock

from requests.exceptions import ConnectionError as RequestsConnectionError
from swiftclient.client import Connection
from swiftclient.exceptions import ClientException
from urllib3.exceptions import HTTPError, ProtocolError

from path_contract import PathContractTests
from pfcon.storage.retry import Retry
from pfcon.storage.swiftmanager import SwiftManager
from transfer_contract import TransferContractTests

from .helpers import local_files, temporary_folder, without_waits


def body(*chunks):
    """Return a response body of swiftclient's that holds the given chunks."""
    return (chunk for chunk in chunks)  # a generator, which closes as a body does


class SwiftManagerListingTests(TestCase):
    """What ``SwiftManager.ls`` and ``tree`` ask their connection, a mock.

    No Swift service is needed.
    """

    def setUp(self):
        self.manager = without_waits(SwiftManager("container", {}))
        self.manager._conn = mock.Mock()
        self.get_container = self.manager._conn.get_container

    def pages(self, *pages):
        """Have the connection answer with pages of names given, then an empty one."""
        self.get_container.side_effect = [
            ({}, [{"name": name, "bytes": len(name)} for name in page])
            for page in (*pages, [])
        ]

    def test_a_limit_asks_for_that_many_objects_and_none_for_all_of_them(self):
        self.pages(["a/1", "a/2"])
        self.assertEqual(self.manager.ls("a/", limit=2), ["a/1", "a/2"])
        self.pages(["a/1", "a/2"], ["a/3"])
        self.assertEqual(self.manager.ls("a/"), ["a/1", "a/2", "a/3"])

        self.assertEqual(
            self.get_container.call_args_list,
            [
                mock.call("container", prefix="a/", marker="", limit=2),
                mock.call("container", prefix="a/", marker="", limit=None),
                mock.call("container", prefix="a/", marker="a/2", limit=None),
                mock.call("container", prefix="a/", marker="a/3", limit=None),
            ],
        )

    def test_a_limit_past_one_page_asks_for_the_rest_after_it(self):
        self.manager.PAGE_SIZE = 2
        self.pages(["a/1", "a/2"], ["a/3"])

        self.assertEqual(self.manager.ls("a/", limit=3), ["a/1", "a/2", "a/3"])
        self.assertEqual(
            [c.kwargs["limit"] for c in self.get_container.call_args_list], [2, 1]
        )
        self.assertEqual(
            [c.kwargs["marker"] for c in self.get_container.call_args_list], ["", "a/2"]
        )

    def test_a_tree_lists_the_folder_with_sizes_a_page_at_a_time(self):
        self.pages(["a/data/x", "a/data/sub/y"], ["a/data/z"])

        objects = list(self.manager.tree("a/data/"))

        self.assertEqual(
            objects, [("a/data/x", 8), ("a/data/sub/y", 12), ("a/data/z", 8)]
        )
        # not a/data_2's objects
        self.assertEqual(
            {c.kwargs["prefix"] for c in self.get_container.call_args_list}, {"a/data/"}
        )

    def test_a_request_that_fails_is_made_again_on_its_own(self):
        error = ClientException("busy", http_status=503)
        self.get_container.side_effect = [
            ({}, [{"name": "a/1", "bytes": 1}]),
            error,
            ({}, [{"name": "a/2", "bytes": 1}]),
            ({}, []),
        ]

        with self.assertLogs("pfcon.storage.retry", "ERROR"):
            self.assertEqual(self.manager.ls("a/"), ["a/1", "a/2"])

        markers = [c.kwargs["marker"] for c in self.get_container.call_args_list]
        self.assertEqual(markers, ["", "a/1", "a/1", "a/2"])

    def test_a_limit_past_what_there_is_takes_one_request(self):
        self.pages(["a/1", "a/2"])

        self.assertEqual(self.manager.ls("a/", limit=101), ["a/1", "a/2"])
        self.get_container.assert_called_once_with(
            "container", prefix="a/", marker="", limit=101
        )

    def test_a_tree_leaves_the_markers_of_folders_out(self):
        self.pages(["a/data/sub/", "a/data/sub/x"])

        self.assertEqual(list(self.manager.tree("a/data/")), [("a/data/sub/x", 12)])

    def test_is_missing_says_swift_answered_404(self):
        self.assertTrue(self.manager.is_missing(ClientException("x", http_status=404)))
        for status in (401, 403, 503):
            with self.subTest(status=status):
                error = ClientException("x", http_status=status)
                self.assertFalse(self.manager.is_missing(error))
        self.assertFalse(self.manager.is_missing(FileNotFoundError("x")))

    def answers(self, *pages):
        """Have the connection answer each request with the next page of names."""
        self.get_container.side_effect = [
            ({}, [{"name": name, "bytes": len(name)} for name in page])
            for page in pages
        ]

    def asked(self):
        return [
            (c.kwargs["prefix"], c.kwargs["limit"])
            for c in self.get_container.call_args_list
        ]

    def test_a_path_exists_when_its_object_or_its_folder_does(self):
        self.answers(["a"])
        self.assertTrue(self.manager.path_exists("a"))  # the object at a, listed first
        self.answers(["a-b"], ["a/1"])
        self.assertTrue(self.manager.path_exists("a"))  # its folder
        self.answers(["a-b"], [])
        self.assertFalse(self.manager.path_exists("a"))  # a sibling, not a

        self.assertEqual(
            self.asked(), [("a", 1), ("a", 1), ("a/", 1), ("a", 1), ("a/", 1)]
        )
        self.assertFalse(self.manager.path_exists(""))

    def test_a_listing_keeps_to_the_object_and_the_folder_its_path_names(self):
        self.answers(["a/data"], ["a/data/x"], [])
        self.assertEqual(self.manager.ls("a/data"), ["a/data", "a/data/x"])
        self.answers(["a/data_2"], ["a/data/x"], [])
        self.assertEqual(self.manager.ls("a/data"), ["a/data/x"])
        self.answers(["a/data"])
        self.assertEqual(self.manager.ls("a/data", limit=1), ["a/data"])

        self.assertEqual(
            self.asked(),
            [
                ("a/data", 1),
                ("a/data/", None),
                ("a/data/", None),
                ("a/data", 1),
                ("a/data/", None),
                ("a/data/", None),
                ("a/data", 1),
            ],
        )

    def test_deleting_an_object_swift_does_not_have_is_no_error(self):
        delete = self.manager._conn.delete_object
        delete.side_effect = ClientException("not found", http_status=404)

        with self.assertNoLogs(level="ERROR"):
            self.manager.delete_obj("a/1")

        delete.assert_called_once_with("container", "a/1")  # not made again

    def test_downloading_an_object_swift_does_not_have_raises_at_once(self):
        get = self.manager._conn.get_object
        get.side_effect = ClientException("not found", http_status=404)

        with (
            self.assertNoLogs(level="ERROR"),
            self.assertRaises(ClientException) as raised,
        ):
            self.manager.download_obj("a/1")

        self.assertTrue(self.manager.is_missing(raised.exception))
        get.assert_called_once_with("container", "a/1")  # not made again

    def connections(self, get_object=None):
        """Have the manager make mock connections, and return the list it adds them to.

        Each one has the thread that made it and the parameters it was given. Each
        answers a download with ``get_object`` when given.
        """
        connections = []

        def connect(**params):
            conn = mock.Mock(thread=threading.get_ident(), params=params)
            conn.get_object.side_effect = get_object or (lambda *a, **k: ({}, body()))

            def put_object(*args, **kwargs):
                # a connection serves the thread that made it, and no other
                assert threading.get_ident() == conn.thread
                time.sleep(0.002)

            conn.put_object.side_effect = put_object
            connections.append(conn)
            return conn

        self.manager._new_connection = connect
        return connections

    def test_a_new_connection_has_the_managers_parameters_and_those_given(self):
        manager = SwiftManager(
            "container", {"authurl": "http://auth/v1.0", "user": "u", "key": "k"}
        )

        conn = manager._new_connection(
            preauthurl="http://swift/v1/AUTH_x", preauthtoken="token"
        )

        # what swiftclient needs to authenticate again when Swift refuses the token
        self.assertEqual(
            (conn.authurl, conn.user, conn.key, conn.url, conn.token),
            ("http://auth/v1.0", "u", "k", "http://swift/v1/AUTH_x", "token"),
        )

    def test_many_transfers_go_out_with_a_connection_of_each_thread_closed_after(self):
        connections = self.connections()
        main = self.manager._conn
        paths = local_files(temporary_folder(self), 40)

        self.manager.upload_objs((f"b/{i}", path) for i, path in enumerate(paths))

        uploaded = sorted(
            call.args[1]
            for conn in connections
            for call in conn.put_object.call_args_list
        )
        self.assertEqual(uploaded, sorted(f"b/{i}" for i in range(40)))
        self.assertGreater(len(connections), 1)
        self.assertLessEqual(len(connections), SwiftManager.TRANSFER_THREADS)
        self.assertEqual(len({conn.thread for conn in connections}), len(connections))
        self.assertTrue(all(conn.close.called for conn in connections))
        main.put_object.assert_not_called()  # not shared by the threads
        # each starts with the token of the manager's, which had one: none asked for
        self.assertTrue(
            all(
                conn.params == {"preauthurl": main.url, "preauthtoken": main.token}
                for conn in connections
            )
        )
        main.head_account.assert_not_called()

    def test_the_manager_gets_a_token_for_the_transfers_when_it_has_none(self):
        connections = self.connections()
        main = self.manager._conn
        main.url = main.token = None

        def head_account():
            main.url, main.token = "http://swift/v1/AUTH_x", "token"
            return {}

        main.head_account.side_effect = head_account
        self.manager.upload_objs([("b/1", local_files(temporary_folder(self), 1)[0])])

        main.head_account.assert_called_once_with()
        main.get_auth.assert_not_called()  # a request, which swiftclient tries again
        self.assertEqual(
            connections[0].params,
            {"preauthurl": "http://swift/v1/AUTH_x", "preauthtoken": "token"},
        )

    def test_the_transfers_fail_with_no_connection_made_when_swift_gives_no_token(self):
        connections = self.connections()
        main = self.manager._conn
        main.url = main.token = None
        down = ClientException("auth down", http_status=503)
        main.head_account.side_effect = down

        with (
            self.assertLogs("pfcon.storage.retry", "ERROR"),
            self.assertRaises(ClientException) as raised,
        ):
            self.manager.upload_objs(
                [("b/1", local_files(temporary_folder(self), 1)[0])]
            )

        self.assertIs(raised.exception, down)
        self.assertEqual(main.head_account.call_count, 5)  # the manager's retries
        self.assertEqual(connections, [])

    def test_a_token_swift_does_not_give_at_first_is_asked_for_again(self):
        self.manager._conn = Connection(
            authurl="http://auth/v1.0", user="u", key="k", retries=2, starting_backoff=0
        )
        connections = self.connections()
        token = ("http://swift/v1/AUTH_x", "token")

        with (
            mock.patch(
                "swiftclient.client.get_auth",
                side_effect=[RequestsConnectionError("auth down"), token],
            ) as get_auth,
            mock.patch("swiftclient.client.head_account", return_value={}),
            mock.patch.object(
                Connection, "http_connection", return_value=(None, mock.Mock())
            ),
        ):
            self.manager.upload_objs(
                [("b/1", local_files(temporary_folder(self), 1)[0])]
            )

        self.assertEqual(get_auth.call_count, 2)
        self.assertEqual(
            connections[0].params, {"preauthurl": token[0], "preauthtoken": token[1]}
        )

    def test_a_transfer_that_fails_in_a_thread_raises_with_every_connection_closed(
        self,
    ):
        missing = ClientException("not found", http_status=404)

        def get_object(container, obj_path, **kwargs):
            if obj_path == "a/7":
                raise missing
            return {}, body(b"data")

        connections = self.connections(get_object)
        folder = temporary_folder(self)

        with self.assertRaises(ClientException) as raised:
            self.manager.download_objs(
                (f"a/{i}", os.path.join(folder, "down", str(i))) for i in range(40)
            )

        self.assertIs(raised.exception, missing)
        self.assertTrue(connections)
        self.assertTrue(all(conn.close.called for conn in connections))
        # not made again: it is missing
        asked = [
            call.args[1]
            for conn in connections
            for call in conn.get_object.call_args_list
        ]
        self.assertEqual(asked.count("a/7"), 1)


class SwiftManagerRequestTests(TestCase):
    """What the manager asks its connection, a mock: pfcon's own tests.

    Each request is made again after an error, but a missing object's.
    """

    def setUp(self):
        self.manager = without_waits(SwiftManager("container", {}))
        self.conn = self.manager._conn = mock.Mock()

    def test_client_errors_are_tried_five_times_but_a_missing_object(self):
        # urllib3's errors come from a body: requests wraps those of a request
        self.assertEqual(
            self.manager.retry,
            Retry(
                (ClientException, HTTPError),
                attempts=5,
                delay=0,
                gives_up_on=self.manager.is_missing,
            ),
        )
        self.assertEqual(SwiftManager("container", {}).retry.delay, 0.4)

    def test_a_request_that_swiftclient_gave_up_on_is_not_made_again(self):
        # swiftclient tried it again already: more tries would only delay the failure
        self.conn.get_object.side_effect = RequestsConnectionError("connection refused")

        with self.assertRaises(RequestsConnectionError):
            self.manager.download_obj("a/1")
        self.assertEqual(self.conn.get_object.call_count, 1)

    def test_each_request_is_made_again_after_an_error(self):
        busy = ClientException("busy", http_status=503)
        for method, operation, answer, result in (
            ("put_object", lambda m: m.upload_obj("a/1", b"data"), "etag", None),
            ("get_object", lambda m: m.download_obj("a/1"), ({}, b"data"), b"data"),
            ("head_object", lambda m: m.obj_exists("a/1"), {}, True),
            ("delete_object", lambda m: m.delete_obj("a/1"), None, None),
        ):
            with self.subTest(method=method):
                request = getattr(self.conn, method)
                request.side_effect = [busy, answer]

                with self.assertLogs("pfcon.storage.retry", "ERROR"):
                    self.assertEqual(operation(self.manager), result)
                self.assertEqual(request.call_count, 2)

    def test_a_page_holds_swifts_default_listing_limit(self):
        self.assertEqual(SwiftManager.PAGE_SIZE, 10000)

    def test_the_container_is_made_once_with_no_retry(self):
        self.conn.put_container.side_effect = ClientException("busy", http_status=503)

        with (
            self.assertLogs("pfcon.storage.swiftmanager", "ERROR"),
            self.assertRaises(ClientException),
        ):
            self.manager.create_container()
        self.conn.put_container.assert_called_once_with("container")

    def test_an_upload_sends_its_content_type(self):
        self.manager.upload_obj("a/1", "text", content_type="text/plain")

        self.conn.put_object.assert_called_once_with(
            "container", "a/1", contents="text", content_type="text/plain"
        )

    def test_an_upload_that_keeps_failing_gives_up(self):
        self.conn.put_object.side_effect = ClientException("down")

        with (
            self.assertLogs("pfcon.storage.retry", "ERROR"),
            self.assertRaises(ClientException),
        ):
            self.manager.upload_obj("a/1", b"data")
        self.assertEqual(self.conn.put_object.call_count, 5)


class FakeSwift:
    """A Swift container in memory, which lists names as Swift does.

    A listing request returns ``listing_limit`` names at most, after its marker. Its
    connections share the objects, and count the requests made for each name.
    """

    listing_limit = 2

    def __init__(self):
        self.objects = {}
        self.requests = []  # (method, name) of each request but a listing's

    def connection(self, **params):
        return FakeConnection(self)


class FakeConnection:
    """A swiftclient connection to a ``FakeSwift``."""

    def __init__(self, swift):
        self.swift = swift
        self.url, self.token = "http://swift/v1/AUTH_x", "token"
        self.listed = []  # the keyword arguments of each listing request

    def get_container(self, container, prefix="", marker="", limit=None, **kwargs):
        self.listed.append(dict(prefix=prefix, marker=marker, limit=limit, **kwargs))
        names = sorted(n for n in self.swift.objects if n.startswith(prefix))
        # master's ls asks for the full listing, so that its bug tests run there too
        if kwargs.get("full_listing"):
            page = names
        else:
            asked = min(limit or self.swift.listing_limit, self.swift.listing_limit)
            page = [n for n in names if n > marker][:asked]
        return {}, [{"name": n, "bytes": len(self.swift.objects[n])} for n in page]

    def data(self, method, name):
        """Return the bytes of an object, or raise Swift's 404."""
        self.swift.requests.append((method, name))
        if name not in self.swift.objects:
            raise ClientException(f"{method} {name}", http_status=404)
        return self.swift.objects[name]

    def head_object(self, container, name):
        self.data("HEAD", name)
        return {}

    def get_object(self, container, name, resp_chunk_size=None, **kwargs):
        data = self.data("GET", name)
        if resp_chunk_size is None:
            return {}, data
        chunks = range(0, len(data), resp_chunk_size)
        return {}, (data[i : i + resp_chunk_size] for i in chunks)

    def put_object(self, container, name, contents, content_length=None, **kwargs):
        self.swift.requests.append(("PUT", name))
        if hasattr(contents, "read"):
            data = contents.read()
            assert content_length == len(data)
        else:
            data = contents.encode() if isinstance(contents, str) else contents
        self.swift.objects[name] = data

    def delete_object(self, container, name):
        self.data("DELETE", name)
        del self.swift.objects[name]

    def close(self):
        pass


def fake_manager(swift):
    """Return a manager whose connections reach a fake Swift."""
    manager = without_waits(SwiftManager("container", {}))
    manager._conn = swift.connection()
    manager._new_connection = swift.connection
    return manager


class SwiftManagerPathOpsTests(PathContractTests, TransferContractTests, TestCase):
    """The path contract on SwiftManager's code, with Swift in memory."""

    def setUp(self):
        self.swift = FakeSwift()
        self.manager = fake_manager(self.swift)

    def test_a_listing_leaves_out_a_sibling_and_follows_every_page(self):
        self.upload(*(f"home/u/feeds/feed_1/{i}.txt" for i in range(5)))
        self.upload("home/u/feeds/feed_10/c.txt", "home/u/feeds/feed_1-x.txt")

        listed = self.manager.ls("home/u/feeds/feed_1")

        self.assertEqual(listed, [f"home/u/feeds/feed_1/{i}.txt" for i in range(5)])
        # a page at a time, after a marker, as Swift lists past its listing limit
        self.assertFalse(any("full_listing" in c for c in self.manager._conn.listed))

    def test_a_missing_object_is_asked_for_once(self):
        with self.assertRaises(ClientException):
            self.manager.download_obj("test/none.txt")
        self.assertFalse(self.manager.obj_exists("test/none.txt"))

        self.assertEqual(
            self.swift.requests, [("GET", "test/none.txt"), ("HEAD", "test/none.txt")]
        )

    def test_an_upload_asks_what_is_stored_with_its_threads_connection(self):
        # threads may not share the manager's connection
        self.swift.objects["test/a.txt"] = b"stored"
        file_path = os.path.join(self.local_folder(), "a.txt")
        with open(file_path, "wb") as f:
            f.write(b"new")

        with mock.patch.object(self.manager._conn, "head_object") as shared:
            self.manager.upload_objs([("test/a.txt", file_path)], skip_stored=True)

        shared.assert_not_called()
        self.assertEqual(self.swift.requests, [("HEAD", "test/a.txt")])

    def test_a_download_writes_each_chunk_as_it_comes_then_closes_the_body(self):
        # chunks larger than a file's buffer, so that each goes to the file at once
        self.manager.CHUNK_SIZE = 2**16
        data = os.urandom(3 * 2**16)
        self.swift.objects["test/a.dat"] = data
        file_path = os.path.join(self.local_folder(), "a.dat")
        asked, sizes, closed = [], [], []

        class Body:
            """A body of swiftclient's, which records the file's size at each chunk."""

            def __init__(self, chunks):
                self.chunks = chunks

            def __iter__(self):
                for chunk in self.chunks:
                    sizes.append(os.path.getsize(file_path))
                    yield chunk

            def close(self):
                closed.append(True)

        get_object = FakeConnection.get_object

        def recorded(conn, container, name, resp_chunk_size=None, **kwargs):
            asked.append(resp_chunk_size)
            headers, chunks = get_object(conn, container, name, resp_chunk_size)
            return headers, Body(chunks)

        with mock.patch.object(FakeConnection, "get_object", recorded):
            self.manager.download_objs([("test/a.dat", file_path)])

        self.assertEqual(asked, [2**16])
        self.assertEqual(sizes, [0, 2**16, 2 * 2**16])
        self.assertEqual(closed, [True])
        with open(file_path, "rb") as f:
            self.assertEqual(f.read(), data)

    def test_a_download_cut_short_is_written_again_from_its_start(self):
        self.swift.objects["test/a.txt"] = b"0123456789"
        self.manager.CHUNK_SIZE = 4
        get_object, tries = FakeConnection.get_object, []

        def cut_once(conn, container, name, resp_chunk_size=None, **kwargs):
            tries.append(name)
            headers, chunks = get_object(conn, container, name, resp_chunk_size)

            def body():
                yield next(chunks)
                if len(tries) == 1:
                    raise ClientException("cut short", http_status=503)
                yield from chunks

            return headers, body()

        file_path = os.path.join(self.local_folder(), "a.txt")
        with (
            mock.patch.object(FakeConnection, "get_object", cut_once),
            self.assertLogs("pfcon.storage.retry", "ERROR"),
        ):
            self.manager.download_objs([("test/a.txt", file_path)])

        self.assertEqual(len(tries), 2)
        with open(file_path, "rb") as f:
            self.assertEqual(f.read(), b"0123456789")

    def cut_midway(self, times):
        """Make a body fail after its first chunk, that many times."""
        get_object, tries = FakeConnection.get_object, []

        def cut(conn, container, name, resp_chunk_size=None, **kwargs):
            tries.append(name)
            headers, chunks = get_object(conn, container, name, resp_chunk_size)

            def body():
                yield next(chunks)
                if len(tries) <= times:
                    # as swiftclient raises it once it stops resuming the body
                    raise ProtocolError("Connection broken: IncompleteRead")
                yield from chunks

            return headers, body()

        self.enterContext(mock.patch.object(FakeConnection, "get_object", cut))
        return tries

    def test_a_body_cut_once_swiftclient_stops_resuming_it_is_downloaded_again(self):
        self.swift.objects["test/a.txt"] = b"0123456789"
        self.manager.CHUNK_SIZE = 4
        tries = self.cut_midway(times=1)
        file_path = os.path.join(self.local_folder(), "a.txt")

        with self.assertLogs("pfcon.storage.retry", "ERROR"):
            self.manager.download_objs([("test/a.txt", file_path)])

        self.assertEqual(len(tries), 2)
        with open(file_path, "rb") as f:
            self.assertEqual(f.read(), b"0123456789")

    def test_a_download_cut_at_each_try_leaves_no_part_of_its_file(self):
        self.swift.objects["test/a.txt"] = b"0123456789"
        self.manager.CHUNK_SIZE = 4
        tries = self.cut_midway(times=5)
        file_path = os.path.join(self.local_folder(), "a.txt")

        with (
            self.assertLogs("pfcon.storage.retry", "ERROR"),
            self.assertRaises(ProtocolError),
        ):
            self.manager.download_objs([("test/a.txt", file_path)])

        self.assertEqual(len(tries), 5)
        self.assertFalse(os.path.exists(file_path))

    def test_an_upload_tried_again_sends_its_file_from_the_start(self):
        put_object, tries = FakeConnection.put_object, []

        def cut_once(conn, container, name, contents, content_length=None, **kwargs):
            tries.append(name)
            if len(tries) == 1:
                contents.read(4)  # as a request cut short has read part of the file
                raise ClientException("cut short", http_status=503)
            put_object(conn, container, name, contents, content_length)

        file_path = os.path.join(self.local_folder(), "a.txt")
        with open(file_path, "wb") as f:
            f.write(b"0123456789")
        with (
            mock.patch.object(FakeConnection, "put_object", cut_once),
            self.assertLogs("pfcon.storage.retry", "ERROR"),
        ):
            self.manager.upload_objs([("test/a.txt", file_path)])

        self.assertEqual(len(tries), 2)
        self.assertEqual(self.swift.objects["test/a.txt"], b"0123456789")

    def test_an_upload_sends_an_open_file_with_its_length(self):
        sent = []
        put_object = FakeConnection.put_object

        def recorded(conn, container, name, contents, content_length=None, **kwargs):
            sent.append((type(contents).__name__, content_length))
            put_object(conn, container, name, contents, content_length)

        file_path = os.path.join(self.local_folder(), "a.txt")
        with open(file_path, "wb") as f:
            f.write(b"0123456789")
        with mock.patch.object(FakeConnection, "put_object", recorded):
            self.manager.upload_objs([("test/a.txt", file_path)])

        self.assertEqual(sent, [("BufferedReader", 10)])
        self.assertEqual(self.swift.objects["test/a.txt"], b"0123456789")
