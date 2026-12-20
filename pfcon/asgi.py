"""pfcon as an ASGI application: what a server runs, in production unless told else."""

import os

from pfcon.app import create_app

os.environ.setdefault("APPLICATION_MODE", "production")

application = create_app()
