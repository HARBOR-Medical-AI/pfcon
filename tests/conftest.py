"""Settings of pytest for every test of pfcon."""

import pytest


def pytest_configure(config: pytest.Config) -> None:
    """Register the mark of the integration suites: `just test-unit` leaves them out."""
    config.addinivalue_line(
        "markers", "integration: needs the running stack, whose compute runs real jobs"
    )
