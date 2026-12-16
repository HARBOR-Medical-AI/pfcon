import os
from pfcon.app import create_app


def main():
    """Run pfcon in development mode."""
    if "APPLICATION_MODE" not in os.environ:
        os.environ["APPLICATION_MODE"] = "dev"
    app = create_app()
    port = int(os.getenv("PORT", 5005))
    app.run(host="0.0.0.0", port=port)  # nosec B104 - all of its container's interfaces


if __name__ == "__main__":
    main()
