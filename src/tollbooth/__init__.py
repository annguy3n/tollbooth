"""Package entry point."""

import os

import uvicorn

from tollbooth.api import create_app


def main() -> None:
    uvicorn.run(create_app(), host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
