"""Domain error taxonomy: callers catch these, never bare Exception."""


class TollboothError(Exception):
    """Root of every error this package raises on purpose."""


class TransportError(TollboothError):
    """An injected I/O transport failed."""


class TaskNotFound(TollboothError):
    """No task has this id (never created, or evicted)."""


class UnknownHold(TollboothError):
    """The hold was already released, or never existed: a hold is released exactly once."""


class BackendTimeout(TransportError):
    """The backend gave no answer in time: a sign of overload, not of an outage."""


class BadScenario(TollboothError, ValueError):
    """A scenario request names no scenario, or a parameter that is unknown or out of range."""


class TaskLimitReached(TollboothError):
    """The service holds its maximum number of tasks and every one has budget reserved."""
