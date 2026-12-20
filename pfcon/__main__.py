import os
import sys

from gunicorn.app.wsgiapp import run


def main():
    """Run pfcon in development mode."""
    if "APPLICATION_MODE" not in os.environ:
        os.environ["APPLICATION_MODE"] = "dev"
    port = os.getenv("PORT", "5005")
    code = os.path.join(os.path.dirname(__file__), "**", "*.py")
    # The server of production, with what development adds: a new worker when pfcon's
    # code changes, and a line for each request. The pattern names pfcon's files to
    # gunicorn, which else forgets a module that failed to import for its syntax.
    sys.argv = [
        "gunicorn",
        f"--bind=0.0.0.0:{port}",
        "--worker-class=asgi",
        "--reload",
        f"--reload-extra-file={code}",
        "--access-logfile=-",
        "pfcon.asgi:application",
    ]
    run()


if __name__ == "__main__":
    main()
