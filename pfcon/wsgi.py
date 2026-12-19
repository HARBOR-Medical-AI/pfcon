"""pfcon as a WSGI application, for the commands that still name it.

pfcon's own application is `pfcon.asgi:application`, which the image serves with
gunicorn's ASGI worker. A deployment's own command may name this module instead, as
CUBE's does: `gunicorn ... pfcon.wsgi:application`, with gunicorn's sync workers. Each
worker then answers one request at a time.
"""

from a2wsgi import ASGIMiddleware

from pfcon.asgi import application as asgi_application

# FastAPI types an ASGI message as a mapping, and a2wsgi as a dictionary of its own
application = ASGIMiddleware(asgi_application)  # type: ignore[arg-type]
