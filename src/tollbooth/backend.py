"""The backend seam. Slice 1 ships only the instant one; the simulated model comes later."""

from typing import Protocol


class Backend(Protocol):
    async def run(self, cost: int) -> int:
        """Run one call estimated at `cost` units; return the units it consumed.

        Raises TransportError when the call fails.
        """
        ...


class InstantBackend:
    """Finishes at once and consumes exactly the estimate."""

    async def run(self, cost: int) -> int:
        return cost
