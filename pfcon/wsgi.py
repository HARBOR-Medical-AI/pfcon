"""pfcon as a WSGI application, for the commands that still name it.

pfcon's own application is `pfcon.asgi:application`, which the image serves with
gunicorn's ASGI worker. A deployment's own command may name this module instead, as
CUBE's does: `gunicorn ... pfcon.wsgi:application`, with gunicorn's sync workers. Each
worker then answers one request at a time.

The adapter, a2wsgi, reads a request's body by its Content-Length alone. So a body sent
in chunks, without that header, comes empty: pfcon's clients send none.
"""

from a2wsgi import ASGIMiddleware

from pfcon.asgi import application as asgi_application

# FastAPI types an ASGI scope and its messages as mappings, a2wsgi as its TypedDicts
application = ASGIMiddleware(asgi_application)  # type: ignore[arg-type]
