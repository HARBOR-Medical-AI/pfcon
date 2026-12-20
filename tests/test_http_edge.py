"""Unit tests of what the web framework decides at the edge of pfcon's API.

FastAPI and Starlette read each request and write each answer, by rules that their
releases change now and then. A client can meet every rule tested here:
- the routes: their slashes and methods, and the URLs that pfcon does not have;
- the token request and the forms: a field that is missing, empty, repeated or wrong;
- the limits of a form, which pfcon lifts, and the limit of a token request;
- the bytes and the shape of an answer, and what an answer never holds;
- requests at the same time, each with a resource of its own, and the threads they take;
- the compute manager of a worker, which its requests share;
- the same application behind the adapter that makes it a WSGI one.
"""

import functools
import importlib
import io
import json
import logging
import os
import sys
import threading
import time
import unittest
from unittest import mock
from wsgiref.util import setup_testing_defaults

import anyio
import jwt
from a2wsgi import ASGIMiddleware
from fastapi.testclient import TestClient

from pfcon.app import CREDENTIALS_SIZE, create_app
from pfcon.base_resources import SharedManager
from pfcon.compute.abstractmgr import MAX_CONNECTIONS, JobStatus, ManagerException

from test_job_steps import MISSING, PLUGIN, JobStepsTestBase

FOLDERS = {"input_dirs": ["home/foo/in"], "output_dir": "home/foo/out"}


class HttpEdgeTestBase(JobStepsTestBase):
    """Base class of the tests, with a client that follows no redirect."""

    def setUp(self):
        super().setUp()
        self.client = TestClient(self.app, follow_redirects=False)

    def _production(self):
        """Return a client of the same pfcon with production's way to answer."""
        env = {"STOREBASE": self.tmpdir, "STOREBASE_MOUNT": self.tmpdir}
        env |= {"CONTAINER_ENV": "docker", "COMPUTE_VOLUME_TYPE": "host"}
        with mock.patch.dict(os.environ, {"APPLICATION_MODE": "dev", **env}):
            app = create_app({**self.app.state.config, "DEBUG": False})
        return TestClient(app, raise_server_exceptions=False)

    def _post_form(self, step, data, **kwargs):
        url = self._url(f"{step}joblist")
        return self.client.post(url, data=data, headers=self.headers, **kwargs)


class TestRoutes(HttpEdgeTestBase):
    def test_a_url_without_its_last_slash_redirects_to_the_one_with_it(self):
        for method in ("GET", "POST"):
            with self.subTest(method):
                response = self.client.request(method, "/api/v1/copyjobs")
                self.assertEqual(response.status_code, 307)
                target = response.headers["location"]
                self.assertTrue(target.endswith("/api/v1/copyjobs/"), target)

    def test_a_url_that_pfcon_does_not_have_is_a_404(self):
        for url in ("/", "/api/v1/", "/api/v1/nope/", "/api/v1//health/", "/docs/x"):
            for headers in ({}, self.headers):
                with self.subTest(url, token=bool(headers)):
                    response = self.client.get(url, headers=headers)
                    self.assertEqual(response.status_code, 404)
                    self.assertEqual(response.json(), {"message": "Not Found"})

    def test_a_method_that_a_route_does_not_take_is_a_405(self):
        requests = (
            ("POST", "healthcheck", {}, "GET"),
            ("GET", "auth", {}, "POST"),
            ("PUT", "copyjoblist", {}, "GET"),
            ("OPTIONS", "pluginjoblist", {}, "GET"),
            ("POST", "pluginjob", {"job_id": "jid-1"}, "GET"),
            ("DELETE", "pluginjobfile", {"job_id": "jid-1"}, "GET"),
        )
        for method, endpoint, values, allowed in requests:
            # without a token: no route was found for which to check one
            with self.subTest(method, endpoint=endpoint):
                response = self.client.request(method, self._url(endpoint, **values))
                self.assertEqual(response.status_code, 405)
                self.assertEqual(response.json(), {"message": "Method Not Allowed"})
                # the first method of the URL alone, even when it takes others
                self.assertEqual(response.headers["allow"], allowed)

    def test_a_head_gets_what_a_get_does(self):
        self._jobs_there(plugin=JobStatus.started)
        urls = (
            self._url("healthcheck"),
            self._url("copyjoblist"),
            self._url("pluginjob", job_id="jid-1"),
        )
        for url in urls:
            with self.subTest(url):
                head = self.client.head(url, headers=self.headers)
                get = self.client.get(url, headers=self.headers)
                self.assertEqual(head.status_code, 200)
                self.assertEqual(head.content, b"")
                self.assertEqual(dict(head.headers), dict(get.headers))
        no_token = self.client.head(self._url("copyjob", job_id="jid-1"))
        self.assertEqual(no_token.status_code, 401)

    def test_only_the_health_and_token_routes_take_no_token(self):
        self.assertEqual(self.client.get(self._url("healthcheck")).status_code, 200)
        requests = (
            ("GET", "copyjoblist", {}),
            ("POST", "pluginjoblist", {}),
            ("GET", "uploadjob", {"job_id": "jid-1"}),
            ("DELETE", "deletejob", {"job_id": "jid-1"}),
            ("GET", "pluginjobfile", {"job_id": "jid-1"}),
        )
        for method, endpoint, values in requests:
            with self.subTest(method, endpoint=endpoint):
                response = self.client.request(method, self._url(endpoint, **values))
                self.assertEqual(response.status_code, 401)
                message = {"message": "Missing authorization header."}
                self.assertEqual(response.json(), message)

    def test_a_bad_token_is_refused_before_the_form_is_judged(self):
        """A client that sends a wrong form with an old token must get the 401."""
        url = self._url("copyjoblist")
        response = self.client.post(url, data={}, headers={"Authorization": "Bearer x"})
        self.assertEqual(response.status_code, 401)

    def test_a_request_without_a_token_is_refused_before_its_body_is_read(self):
        """A stranger's body could have any size, since pfcon limits no form."""
        url = self._url("pluginjoblist")
        read = []

        def body():
            read.append(True)  # the test client sends it once pfcon asks for it
            yield b"junk"

        # a body that is not the form its header says: to read it is a 400
        broken = {"Content-Type": "multipart/form-data; boundary=x"}
        for name, token in (("none", {}), ("bad", {"Authorization": "Bearer x"})):
            with self.subTest(token=name):
                headers = {**broken, **token}
                response = self.client.post(url, content=body(), headers=headers)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(read, [])
        headers = {**broken, **self.headers}
        response = self.client.post(url, content=body(), headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(read, [True])


class TestTokenRequest(HttpEdgeTestBase):
    def _ask(self, **kwargs):
        return self.client.post(self._url("auth"), **kwargs)

    def test_json_credentials_get_a_token_of_two_days(self):
        response = self._ask(
            json={"pfcon_user": "pfcon", "pfcon_password": "pfcon1234"}
        )
        self.assertEqual(response.status_code, 200)
        key = self.app.state.config["SECRET_KEY"]
        claims = jwt.decode(response.json()["token"], key, algorithms=["HS256"])
        self.assertEqual(claims["pfcon_user"], "pfcon")
        self.assertAlmostEqual(claims["exp"] - time.time(), 2 * 86400, delta=60)

    def test_wrong_credentials_are_a_400(self):
        response = self._ask(json={"pfcon_user": "pfcon", "pfcon_password": "no"})
        self.assertEqual(response.status_code, 400)
        message = "Unable to log in with provided credentials."
        self.assertEqual(response.json(), {"message": message})

    def test_a_missing_field_is_named(self):
        response = self._ask(json={"pfcon_user": "pfcon"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"message": {"pfcon_password": MISSING}})

    def test_credentials_that_are_not_a_json_object_are_a_400(self):
        credentials = {"pfcon_user": "pfcon", "pfcon_password": "pfcon1234"}
        text = json.dumps(credentials)
        requests = {
            "a form": {"data": credentials},
            "a query string": {"params": credentials},
            "JSON sent as text": {
                "content": text,
                "headers": {"Content-Type": "text/plain"},
            },
            "no body": {},
            "broken JSON": {
                "content": "{",
                "headers": {"Content-Type": "application/json"},
            },
            "a JSON list": {"json": ["pfcon", "pfcon1234"]},
            "a JSON text": {"json": "pfcon"},
            "a number for a text": {"json": {**credentials, "pfcon_password": 1234}},
            "a list for a text": {"json": {**credentials, "pfcon_user": ["pfcon"]}},
        }
        for name, request in requests.items():
            with self.subTest(name):
                response = self._ask(**request)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(list(response.json()), ["message"])
                self.assertNotIn("pfcon1234", response.text)

    def test_credentials_over_64_kib_are_refused(self):
        """It is the one body that pfcon reads for a client without a token."""
        json_type = {"Content-Type": "application/json"}
        large = b'{"pfcon_user": "' + b"x" * CREDENTIALS_SIZE + b'"}'
        announced = self._ask(content=large, headers=json_type)
        self.assertEqual(announced.status_code, 413)
        # without a Content-Length, pfcon learns the size as it reads
        in_chunks = self._ask(content=iter([large]), headers=json_type)
        self.assertEqual(in_chunks.status_code, 413)
        self.assertEqual(in_chunks.json(), {"message": "Content Too Large"})


class TestForms(HttpEdgeTestBase):
    def test_what_a_form_lacks_is_listed_field_by_field(self):
        response = self._post_form("plugin", {"jid": "jid-1"})
        self.assertEqual(response.status_code, 400)
        required = ("auid", "number_of_workers", "cpu_limit", "memory_limit")
        required += ("gpu_limit", "image", "entrypoint", "type")
        self.assertEqual(response.json(), {"message": dict.fromkeys(required, MISSING)})

    def test_an_empty_single_value_is_a_missing_one(self):
        """FastAPI's rule since 0.149: pfcon schedules no job with an empty path."""
        forms = (
            ("copy", {"jid": "jid-1", "output_dir": ""}, "output_dir"),
            ("copy", {"jid": "", **FOLDERS}, "jid"),
            ("upload", {"jid": "jid-1", "job_output_path": ""}, "job_output_path"),
            ("plugin", {"jid": "jid-1", **PLUGIN, "image": ""}, "image"),
        )
        for step, form, field in forms:
            with self.subTest(step, field=field), self._mode("swift"):
                self._jobs_there(plugin=JobStatus.finishedSuccessfully)
                response = self._post_form(step, form)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json(), {"message": {field: MISSING}})
                self.mgr.schedule_job.assert_not_called()

    def test_an_empty_value_stays_in_a_list(self):
        """A plugin can take an empty text as an argument."""
        self._jobs_there(copy=JobStatus.finishedSuccessfully)
        form = {"jid": "jid-1", **PLUGIN, "args": ["", "--name", ""], "env": ["A="]}
        response = self._post_form("plugin", form)
        self.assertEqual(response.status_code, 201, response.content)
        scheduled = self.mgr.schedule_job.call_args.args
        self.assertEqual(scheduled[1][2:5], ["", "--name", ""])
        self.assertEqual(scheduled[4], ["A="])

    def test_a_single_field_sent_twice_gives_its_last_value(self):
        form = {"jid": ["jid-0", "jid-1"], **FOLDERS, "output_dir": ["first", "last"]}
        response = self._post_form("copy", form)
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["compute"]["jid"], "jid-1")
        with open(os.path.join(self.key_dir, "job_params.json")) as f:
            self.assertEqual(json.load(f)["output_dir"], "last")

    def test_a_query_parameter_sent_twice_gives_its_last_value(self):
        self._write("home/foo/first/a.txt", "home/foo/last/b.txt")
        url = self._url("pluginjobfile", job_id="jid-1")
        folders = ("home/foo/first", "home/foo/last")
        query = [("job_output_path", folder) for folder in folders]
        response = self.client.get(url, params=query, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["rel_file_paths"], ["b.txt"])

    def test_a_url_encoded_form_holds_utf8_as_percent_escapes_only(self):
        """Starlette reads the raw bytes as Latin-1: clients send escapes."""
        url = self._url("copyjoblist")
        url_encoded = {"Content-Type": "application/x-www-form-urlencoded"}
        for folder, read in (("caf%C3%A9", "café"), ("café", "cafÃ©")):
            with self.subTest(folder):
                self._jobs_there()
                body = f"jid=jid-1&output_dir={folder}".encode()
                headers = {**self.headers, **url_encoded}
                response = self.client.post(url, content=body, headers=headers)
                self.assertEqual(response.status_code, 201, response.content)
                with open(os.path.join(self.key_dir, "job_params.json")) as f:
                    self.assertEqual(json.load(f)["output_dir"], read)

    def test_which_texts_are_a_number(self):
        numbers = {"1000": 1000, " 5 ": 5, "+5": 5, "-1": -1, "1_000": 1000, "5.0": 5}
        for text, number in numbers.items():
            with self.subTest(text):
                self._jobs_there(copy=JobStatus.finishedSuccessfully)
                form = {"jid": "jid-1", **PLUGIN, "cpu_limit": text}
                response = self._post_form("plugin", form)
                self.assertEqual(response.status_code, 201, response.content)
                resources = self.mgr.schedule_job.call_args.args[3]
                self.assertEqual(resources["cpu_limit"], number)
        # the last two are a 5 in the digits of other scripts
        for text in ("abc", "1.5", "0x10", "1e3", "true", "５", "٥"):
            with self.subTest(text):
                form = {"jid": "jid-1", **PLUGIN, "cpu_limit": text}
                response = self._post_form("plugin", form)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(list(response.json()["message"]), ["cpu_limit"])

    def test_a_json_body_is_no_form(self):
        url = self._url("copyjoblist")
        body = {"jid": "jid-1", **FOLDERS}
        response = self.client.post(url, json=body, headers=self.headers)
        self.assertEqual(response.status_code, 400)
        missing = {"jid": MISSING, "output_dir": MISSING}
        self.assertEqual(response.json(), {"message": missing})

    def test_a_multipart_form_is_read_as_a_url_encoded_one(self):
        fields = [("jid", "jid-1"), ("input_dirs", "a"), ("input_dirs", "b")]
        fields.append(("output_dir", "home/foo/out"))
        parts = [(name, (None, value)) for name, value in fields]
        url = self._url("copyjoblist")
        response = self.client.post(url, files=parts, headers=self.headers)
        self.assertEqual(response.status_code, 201, response.content)
        with open(os.path.join(self.key_dir, "job_params.json")) as f:
            self.assertEqual(json.load(f)["input_dirs"], ["a", "b"])

    def test_a_zip_that_is_no_file_is_refused(self):
        self._jobs_there(copy=JobStatus.finishedSuccessfully)
        form = {"jid": "jid-1", **PLUGIN, "data_file": "some text"}
        response = self._post_form("plugin", form)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(list(response.json()["message"]), ["data_file"])


class TestFormLimits(HttpEdgeTestBase):
    """FastAPI's own limits are 1,000 fields of 1 MiB each: pfcon lifts both."""

    def test_a_copy_job_may_name_thousands_of_folders(self):
        folders = [f"home/foo/in/folder{i}" for i in range(1500)]
        form = {"jid": "jid-1", "input_dirs": folders, "output_dir": "home/foo/out"}
        parts = [("jid", (None, "jid-1")), ("output_dir", (None, "home/foo/out"))]
        parts += [("input_dirs", (None, folder)) for folder in folders]
        for name, body in (
            ("url-encoded", {"data": form}),
            ("multipart", {"files": parts}),
        ):
            with self.subTest(name):
                self._jobs_there()
                url = self._url("copyjoblist")
                response = self.client.post(url, headers=self.headers, **body)
                self.assertEqual(response.status_code, 201, response.content[:200])
                with open(os.path.join(self.key_dir, "job_params.json")) as f:
                    self.assertEqual(json.load(f)["input_dirs"], folders)

    def test_one_value_may_be_larger_than_a_mebibyte(self):
        """An argument that lists the paths of a large feed, for one."""
        paths = ",".join(f"home/foo/series{i:07}/image.dcm" for i in range(50_000))
        self.assertGreater(len(paths), 1_500_000)
        form = {"jid": "jid-1", **PLUGIN, "args": ["--dir", paths, "--name", paths]}
        # a file makes the form a multipart one, which Starlette limits apart
        bodies = {"url-encoded": {}, "multipart": {"files": {"data_file": b"zip"}}}
        for name, body in bodies.items():
            with self.subTest(name):
                self._jobs_there(copy=JobStatus.finishedSuccessfully)
                response = self._post_form("plugin", form, **body)
                self.assertEqual(response.status_code, 201, response.content[:200])
                command = self.mgr.schedule_job.call_args.args[1]
                expected = ["--dir", "/share/incoming", "--name", paths]
                self.assertEqual(command[2:6], expected)


class TestAnswers(HttpEdgeTestBase):
    def test_production_answers_in_ascii_json_with_a_final_newline(self):
        self._jobs_there(copy=JobStatus.finishedSuccessfully)
        self.mgr.get_job_logs.return_value = "caf\u00e9 \u2603\n"
        client = self._production()
        health = client.get(self._url("healthcheck"))
        self.assertEqual(health.content, b'{"health": "OK"}\n')
        self.assertEqual(health.headers["content-type"], "application/json")
        status = client.get(self._url("copyjob", job_id="jid-1"), headers=self.headers)
        self.assertIn(rb'"logs": "caf\u00e9 \u2603\n"', status.content)
        self.assertTrue(status.content.endswith(b"}\n"))

    def test_development_answers_with_one_value_on_each_line(self):
        health = self.client.get(self._url("healthcheck"))
        self.assertEqual(health.content, b'{\n    "health": "OK"\n}\n')
        self.mgr.get_job.side_effect = ManagerException("why", 503)
        status_url = self._url("copyjob", job_id="jid-1")
        errors = {
            "no token": self.client.get(self._url("copyjoblist")),
            "a wrong form": self._post_form("copy", {}),
            "the cluster's": self.client.get(status_url, headers=self.headers),
        }
        for name, response in errors.items():
            with self.subTest(name):
                self.assertTrue(response.content.startswith(b'{\n    "message": '))

    def test_a_removal_answers_204_without_a_body(self):
        self._jobs_there(plugin=JobStatus.started)
        url = self._url("pluginjob", job_id="jid-1")
        response = self.client.delete(url, headers=self.headers)
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response.content, b"")

    def test_a_refused_form_says_nothing_of_the_values_it_held(self):
        """A plugin's environment and arguments can hold a password."""
        secret = "do-not-repeat-this"
        form = {"jid": "jid-1", **PLUGIN, "cpu_limit": "x", "type": "none"}
        form |= {"env": [f"TOKEN={secret}"], "args": ["--password", secret]}
        del form["image"]
        logging.disable(logging.NOTSET)
        with self.assertNoLogs("pfcon", "DEBUG"):
            response = self._post_form("plugin", form)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            sorted(response.json()["message"]), ["cpu_limit", "image", "type"]
        )
        self.assertNotIn(secret, response.text)

    def test_an_error_that_pfcon_did_not_expect_is_a_500_that_tells_nothing(self):
        """Its traceback goes to pfcon's log: no server writes it there."""
        error = RuntimeError("the cluster's password is x")
        self.mgr.get_job.side_effect = error
        client = self._production()
        url = self._url("copyjob", job_id="jid-1")
        with self.assertLogs("pfcon", "ERROR") as logs:
            response = client.get(url, headers=self.headers)
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.content, b'{"message": "Internal Server Error"}\n')
        (record,) = logs.records
        self.assertEqual(record.getMessage(), f"GET {url} failed")
        self.assertIs(record.exc_info[1], error)

    def test_development_answers_such_an_error_with_its_traceback(self):
        self.mgr.get_job.side_effect = RuntimeError("boom")
        client = TestClient(self.app, raise_server_exceptions=False)
        url = self._url("copyjob", job_id="jid-1")
        with self.assertLogs("pfcon", "ERROR") as logs:
            response = client.get(url, headers=self.headers)
        self.assertEqual(response.status_code, 500)
        self.assertEqual(len(logs.records), 1)
        self.assertTrue(response.text.startswith("Traceback (most recent call last)"))
        self.assertTrue(response.text.endswith("RuntimeError: boom\n"))

    def test_a_500_of_pfcon_itself_is_logged(self):
        """As one of its settings that is missing."""
        with (
            mock.patch.dict(self.app.state.config, {"PFCON_OP_IMAGE": ""}),
            self.assertLogs("pfcon", "ERROR") as logs,
        ):
            response = self._post_form("copy", {"jid": "jid-1", **FOLDERS})
        self.assertEqual(response.status_code, 500)
        message = response.json()["message"]
        line = f"ERROR:pfcon.app:POST /api/v1/copyjobs/ failed: {message}"
        self.assertEqual(logs.output, [line])

    def test_a_download_is_named_after_its_job(self):
        """In RFC 5987's encoding, for a folder with a name that no POST takes."""
        names = {
            "jid_1.x": "filename=jid_1.x.zip",
            "\u2603": "filename*=UTF-8''%E2%98%83.zip",
        }
        for job, name in names.items():
            with self.subTest(job), self._mode("zipfile"):
                self._write(f"key-{job}/outgoing/a.txt")
                url = self._url("pluginjobfile", job_id=job)
                response = self.client.get(url, headers=self.headers)
                self.assertEqual(response.status_code, 200, response.content)
                header = response.headers["content-disposition"]
                self.assertEqual(header, f"attachment; {name}")

    def test_a_request_for_a_range_gets_the_whole_output(self):
        self._write("key-jid-1/outgoing/a.txt")
        url = self._url("pluginjobfile", job_id="jid-1")
        with self._mode("zipfile"):
            whole = self.client.get(url, headers=self.headers)
            headers = {**self.headers, "Range": "bytes=0-9"}
            part = self.client.get(url, headers=headers)
        self.assertEqual(part.status_code, 200)
        self.assertNotIn("content-range", part.headers)
        self.assertEqual(len(part.content), len(whole.content))

    def test_only_development_serves_the_pages_that_describe_the_api(self):
        production = self._production()
        for url in ("/docs", "/openapi.json", "/redoc"):
            with self.subTest(url):
                there = url != "/redoc"
                found = self.client.get(url).status_code
                self.assertEqual(found, 200 if there else 404)
                self.assertEqual(production.get(url).status_code, 404)

    def test_the_description_names_every_route_and_form(self):
        """A route or a field that FastAPI stops reading from the classes shows here."""
        described = self.client.get("/openapi.json").json()
        operations = {
            f"{method.upper()} {path}"
            for path, methods in described["paths"].items()
            for method in methods
        }
        self.assertEqual(len(operations), 19, sorted(operations))
        self.assertIn("POST /api/v1/pluginjobs/", operations)
        self.assertIn("GET /api/v1/pluginjobs/{job_id}/file/", operations)
        fields = described["components"]["schemas"]["PluginForm"]["properties"]
        self.assertEqual(set(fields), {"jid", "data_file", *PLUGIN})
        plugin_post = described["paths"]["/api/v1/pluginjobs/"]["post"]
        body_types = list(plugin_post["requestBody"]["content"])
        self.assertEqual(body_types, ["multipart/form-data"])
        statuses = {
            status
            for methods in described["paths"].values()
            for operation in methods.values()
            for status in operation["responses"]
        }
        # no 422 of FastAPI, which pfcon never sends: its errors are the 4XX
        self.assertEqual(statuses, {"200", "201", "204", "4XX"})


class TestRequestsAtTheSameTime(HttpEdgeTestBase):
    """An ASGI server runs pfcon's requests in threads of one process."""

    def test_each_request_has_a_resource_and_an_answer_of_its_own(self):
        jobs = [f"job-{i}" for i in range(24)]
        started = threading.Barrier(len(jobs), timeout=10)
        scheduled, answers = {}, {}

        def schedule_job(*args, **kwargs):
            # every request is in the cluster's hands at once, each in its thread
            started.wait()
            scheduled[args[2]] = (threading.get_ident(), args[7]["outputdir_source"])
            return args[2]

        self.mgr.schedule_job.side_effect = schedule_job
        self.mgr.get_job_info.side_effect = None
        self.mgr.get_job_info.return_value.status = JobStatus.notStarted

        def make(config):
            time.sleep(0.05)  # the first requests of a worker come while it is made
            return self.mgr

        self.made.side_effect = make

        def post(job):
            form = {
                "jid": job,
                "input_dirs": [f"home/{job}"],
                "output_dir": f"out/{job}",
            }
            url = self._url("copyjoblist")
            answers[job] = client.post(url, data=form, headers=self.headers)

        # One client, so one event loop, as in a worker of the server. A handler
        # that held the loop would keep the others from the cluster: all would fail.
        with TestClient(self.app, raise_server_exceptions=False) as client:
            threads = [threading.Thread(target=post, args=(job,)) for job in jobs]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(60)

        self.assertEqual(len({thread for thread, _ in scheduled.values()}), len(jobs))
        self.made.assert_called_once()  # one manager, which every request used

        for job in jobs:
            with self.subTest(job):
                self.assertEqual(answers[job].status_code, 201, answers[job].content)
                self.assertEqual(answers[job].json()["compute"]["jid"], job)
                folder = os.path.join(self.tmpdir, f"key-{job}")
                self.assertEqual(scheduled[f"{job}-copy"][1], folder)
                with open(os.path.join(folder, "job_params.json")) as f:
                    params = json.load(f)
                self.assertEqual(params["jid"], job)
                self.assertEqual(params["input_dirs"], [f"home/{job}"])

    def test_health_answers_while_every_thread_is_held(self):
        """As a readiness probe needs it to: Kubernetes waits a second for it."""
        inside = threading.Semaphore(0)
        release = threading.Event()
        ended = []

        def held(name):
            inside.release()
            release.wait(10)
            ended.append(name)
            raise ManagerException(f"no job {name}", status_code=404)

        self.mgr.get_job.side_effect = held
        url = self._url("copyjob", job_id="jid-1")
        # one client, so one event loop with its 40 threads, as in a worker
        with TestClient(self.app, raise_server_exceptions=False) as client:
            get = functools.partial(client.get, url, headers=self.headers)
            threads = [threading.Thread(target=get) for _ in range(MAX_CONNECTIONS)]
            for thread in threads:
                thread.start()
            try:
                for _ in threads:
                    self.assertTrue(inside.acquire(timeout=10))
                health = client.get(self._url("healthcheck"))
                answered_while_held = not ended
            finally:
                release.set()
                for thread in threads:
                    thread.join(30)
        self.assertEqual(health.status_code, 200)
        self.assertTrue(answered_while_held)

    def test_a_job_request_takes_one_thread_and_health_none(self):
        """A resource is made on the event loop, and its handler runs in a thread."""
        self._jobs_there(copy=JobStatus.started)
        run_sync = anyio.to_thread.run_sync
        functions = []

        async def counted(function, *args, **kwargs):
            functions.append(function)
            return await run_sync(function, *args, **kwargs)

        status = self._url("copyjob", job_id="jid-1")
        requests = {
            "/health/": (lambda: self.client.get(self._url("healthcheck")), 0),
            "a status": (lambda: self.client.get(status, headers=self.headers), 1),
            "a copy job": (lambda: self._post("copy"), 1),
        }
        with mock.patch.object(anyio.to_thread, "run_sync", counted):
            for name, (request, threads) in requests.items():
                with self.subTest(name):
                    functions.clear()
                    self.assertLess(request().status_code, 300)
                    self.assertEqual(len(functions), threads, functions)


class TestTheWorkersManager(HttpEdgeTestBase):
    """A worker keeps one compute manager, which the threads of its requests share."""

    def _status(self, client=None):
        url = self._url("copyjob", job_id="jid-1")
        return (client or self.client).get(url, headers=self.headers)

    def test_the_first_job_request_makes_it(self):
        """Not create_app: gunicorn's --preload imports the app before the workers."""
        self._jobs_there(copy=JobStatus.started)
        self.client.get(self._url("healthcheck"))
        self.client.get(self._url("copyjoblist"), headers=self.headers)
        self.made.assert_not_called()
        for _ in range(2):
            self.assertEqual(self._status().status_code, 200)
        self.made.assert_called_once_with(self.app.state.config)

    def test_one_that_could_not_be_made_is_tried_again(self):
        """As when the engine was down: pfcon started and answered all the same."""
        self._jobs_there(copy=JobStatus.started)
        self.made.side_effect = [RuntimeError("no engine"), self.mgr]
        client = TestClient(self.app, raise_server_exceptions=False)
        with self.assertLogs("pfcon", "ERROR"):
            self.assertEqual(self._status(client).status_code, 500)
        self.assertEqual(self._status(client).status_code, 200)
        self.assertEqual(self.made.call_count, 2)

    def test_the_end_of_the_worker_closes_it(self):
        """A lifespan runs in gunicorn's ASGI worker, and in a TestClient's with."""
        self._jobs_there(copy=JobStatus.started)
        with TestClient(self.app) as client:
            self._status(client)
            self.mgr.close.assert_not_called()
        self.mgr.close.assert_called_once_with()

    def test_a_worker_without_one_closes_nothing(self):
        with TestClient(self.app) as client:
            client.get(self._url("healthcheck"))
        self.made.assert_not_called()
        self.mgr.close.assert_not_called()

    def test_a_request_keeps_its_manager_when_the_worker_closes_it(self):
        """As when gunicorn's graceful wait ends while a request still runs."""
        self._jobs_there()
        find = self.mgr.get_job.side_effect

        def closed_meanwhile(name):
            self.app.state.compute.close()
            return find(name)

        self.mgr.get_job.side_effect = closed_meanwhile
        self.assertEqual(self._post("copy").status_code, 201)
        self.made.assert_called_once()


class TestSharedManager(unittest.TestCase):
    """The holder of a worker's compute manager, without the application."""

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
        self.assertIsInstance(errors["first"], RuntimeError)
        self.assertEqual(errors["waiter"].status_code, 503)
        self.assertIn("the engine did not answer", str(errors["waiter"]))
        make.side_effect, make.return_value = None, mock.sentinel.manager
        self.assertIs(shared.get(), mock.sentinel.manager)  # the next one tries again
        self.assertEqual(make.call_count, 2)

    def test_max_connections_is_anyios_number_of_threads(self):
        """AnyIO runs a worker's handlers in 40 threads at most."""

        async def threads():
            return anyio.to_thread.current_default_thread_limiter().total_tokens

        self.assertEqual(anyio.run(threads), MAX_CONNECTIONS)


def _wsgi_request(application, method, path, body=None, **environ):
    """Send a request to a WSGI application, and return its status and its answer."""
    environ |= {"REQUEST_METHOD": method, "PATH_INFO": path}
    if body is not None:
        environ |= {"wsgi.input": io.BytesIO(body), "CONTENT_LENGTH": str(len(body))}
    setup_testing_defaults(environ)
    status = []
    chunks = application(environ, lambda line, *_: status.append(line))
    content = b"".join(chunks)
    return int(status[0].split()[0]), content


class TestBehindTheWsgiAdapter(HttpEdgeTestBase):
    """CUBE's command serves ``pfcon.wsgi:application`` with gunicorn's sync workers."""

    def test_pfcon_wsgi_is_the_application_behind_the_adapter(self):
        env = {"STOREBASE": self.tmpdir, "STOREBASE_MOUNT": self.tmpdir}
        env |= {"CONTAINER_ENV": "docker", "COMPUTE_VOLUME_TYPE": "host"}
        with (
            mock.patch.dict(os.environ, {"APPLICATION_MODE": "dev", **env}),
            mock.patch.dict(sys.modules),
        ):
            for name in ("pfcon.asgi", "pfcon.wsgi"):
                sys.modules.pop(name, None)
            application = importlib.import_module("pfcon.wsgi").application
        status, content = _wsgi_request(application, "GET", self._url("healthcheck"))
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(content), {"health": "OK"})
        # gunicorn's --preload imports it before it makes the workers
        self.made.assert_not_called()
        self._jobs_there(copy=JobStatus.started)
        token = self.headers["Authorization"]
        url = self._url("copyjob", job_id="jid-1")
        for _ in range(2):
            status, _ = _wsgi_request(application, "GET", url, HTTP_AUTHORIZATION=token)
            self.assertEqual(status, 200)
        self.made.assert_called_once()  # a2wsgi runs no lifespan: the first request

    def test_a_form_schedules_its_job(self):
        application = ASGIMiddleware(self.app)
        body = b"jid=jid-1&input_dirs=home%2Ffoo%2Fin&output_dir=home%2Ffoo%2Fout"
        status, content = _wsgi_request(
            application,
            "POST",
            self._url("copyjoblist"),
            body,
            CONTENT_TYPE="application/x-www-form-urlencoded",
            HTTP_AUTHORIZATION=self.headers["Authorization"],
        )
        self.assertEqual(status, 201, content)
        self.assertEqual(json.loads(content)["compute"]["jid"], "jid-1")
        with open(os.path.join(self.key_dir, "job_params.json")) as f:
            self.assertEqual(json.load(f)["input_dirs"], ["home/foo/in"])

    def test_no_body_is_read_before_the_token_is_checked(self):
        application = ASGIMiddleware(self.app)
        unread = mock.Mock(spec=io.BytesIO)
        environ = {"wsgi.input": unread, "CONTENT_LENGTH": "1000000"}
        environ["CONTENT_TYPE"] = "multipart/form-data; boundary=x"
        url = self._url("pluginjoblist")
        status, content = _wsgi_request(application, "POST", url, **environ)
        self.assertEqual(status, 401)
        unread.read.assert_not_called()
