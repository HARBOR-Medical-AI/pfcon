"""The calls of Flask's test client that pfcon's tests make, on its FastAPI application.

The tests were written for Flask. Here they find the same names, so that their requests
and their assertions stay as they were while the application under them changes.
"""

import json
from contextlib import contextmanager

from fastapi import HTTPException
from fastapi.testclient import TestClient

import pfcon.app
import pfcon.base_resources

#: the applications whose request context a test has entered, innermost last
_entered = []


class NotFound(HTTPException):
    """The 404 that a test makes a storage raise, as werkzeug's NotFound was."""

    def __init__(self, description=None):
        super().__init__(404, detail=description)


class Response:
    """An answer of the application, with the attributes of Flask's test response."""

    def __init__(self, response):
        self.status_code = response.status_code
        self.headers = response.headers
        self.data = response.content
        self.mimetype = response.headers.get("content-type", "").split(";")[0]

    @property
    def json(self):
        return json.loads(self.data) if self.mimetype == "application/json" else None


class Client:
    """A test client that takes the arguments of Flask's."""

    def __init__(self, app):
        # like Flask's, it follows no redirect, and raises what the application raises
        self.http = TestClient(app, follow_redirects=False)

    def open(self, url, method="GET", **kwargs):
        return getattr(self, method.lower())(url, **kwargs)

    def get(self, url, headers=None, query_string=None):
        return Response(self.http.get(url, headers=headers, params=query_string))

    def head(self, url, headers=None):
        return Response(self.http.head(url, headers=headers))

    def delete(self, url, headers=None):
        return Response(self.http.delete(url, headers=headers))

    def post(self, url, data=None, headers=None, content_type=None):
        headers = dict(headers or {})
        if data is None or isinstance(data, (str, bytes)):
            if content_type:
                headers["Content-Type"] = content_type
            return Response(self.http.post(url, content=data, headers=headers))

        # a form: Flask sends a value that is a (file, name) pair as a file
        fields, files = [], []
        for name, value in data.items():
            if isinstance(value, tuple):
                files.append((name, (value[1], value[0].read())))
                continue
            values = value if isinstance(value, list) else [value]
            fields += [(name, str(item)) for item in values]
        if files or content_type == "multipart/form-data":
            parts = [(name, (None, value)) for name, value in fields] + files
            return Response(self.http.post(url, files=parts, headers=headers))
        form = {}
        for name, value in fields:
            form.setdefault(name, []).append(value)
        return Response(self.http.post(url, data=form, headers=headers))


class App:
    """pfcon's application, with what the tests ask of a Flask application."""

    def __init__(self, app):
        self.asgi = app
        self.config = app.state.config

    def test_client(self):
        return Client(self.asgi)

    @contextmanager
    def test_request_context(self):
        _entered.append(self)
        try:
            yield
        finally:
            _entered.pop()

    app_context = test_request_context


def create_app(config_dict=None):
    return App(pfcon.app.create_app(config_dict))


def url_for(endpoint, **values):
    """Return the path of a route of the application whose context is entered."""
    return str(_entered[-1].asgi.url_path_for(endpoint, **values))


def get_compute_mgr(container_env):
    """Return the compute manager of the application whose context is entered."""
    return pfcon.base_resources.get_compute_mgr(container_env, _entered[-1].config)
