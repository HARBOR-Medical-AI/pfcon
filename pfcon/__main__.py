import os
import sys

from gunicorn.app.wsgiapp import run


def main():
    """Run pfcon in development mode."""
    if "APPLICATION_MODE" not in os.environ:
        os.environ["APPLICATION_MODE"] = "dev"
    port = os.getenv("PORT", "5005")
    # The server of production, with what development adds: a new worker when pfcon's
    # code changes, and a line for each request. Only the workers import pfcon's code.
    sys.argv = [
        "gunicorn",
        f"--bind=0.0.0.0:{port}",
        "--worker-class=asgi",
        "--reload",
        "--access-logfile=-",
        "pfcon.asgi:application",
    ]
    run()


if __name__ == "__main__":
    main()
