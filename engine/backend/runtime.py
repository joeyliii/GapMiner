"""Run shared computation on the server pool or inside a dedicated browser worker."""
import asyncio
import sys

IN_BROWSER = sys.platform == "emscripten"


async def run_cpu(function, *args, **kwargs):
    if IN_BROWSER:
        await asyncio.sleep(0)
        return function(*args, **kwargs)
    return await asyncio.to_thread(function, *args, **kwargs)


class ReviewError(ValueError):
    def __init__(self, status_code, message):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
