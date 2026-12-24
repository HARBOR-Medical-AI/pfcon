"""pfcon's application, which gunicorn serves in production mode by default."""

from pfcon.app import create_app

application = create_app()
