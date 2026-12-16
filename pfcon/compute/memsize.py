from dataclasses import dataclass


@dataclass
class Memsize:
    """A quantity of bytes."""

    mebibytes: int

    def as_mb(self) -> str:
        """Return the value in megabytes, ending in 'm'."""
        mb = int(1.048576 * self.mebibytes)
        return f"{mb}m"

    def as_mib(self) -> str:
        """Return the value in mebibytes, ending in 'Mi'."""
        return f"{self.mebibytes}Mi"
