"""Domain error taxonomy: callers catch these, never bare Exception."""


class TollboothError(Exception):
    """Root of every error this package raises on purpose."""


class TransportError(TollboothError):
    """An injected I/O transport failed."""
