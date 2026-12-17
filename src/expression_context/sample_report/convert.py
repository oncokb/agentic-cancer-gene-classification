"""PDF and PNG from the report's SVG, with time, size and concurrency limits.

Each conversion runs in its own process: a thread could not be stopped, and the
converter is native code working on uploaded values. The SVG goes through a pipe,
never through a file.
"""

from __future__ import annotations

import asyncio
import math
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Literal

WORKER = Path(__file__).with_name("convert_worker.py")
SVG_WIDTH = 1224  # px, drawn 612 pt wide: 144 ppi is one pixel per SVG unit
BASE_PPI = 144
PNG_SCALE = 1.5  # CPU time grows with the pixels; small text is still legible
MAX_PNG_PIXELS = 40_000_000
MAX_SVG_BYTES = 8 * 1024 * 1024
TIMEOUT_SECONDS = 60.0
CONCURRENCY = 1
MAX_WAITING = 8


class ConversionFailed(RuntimeError):
    """The message never quotes the converter: its errors can quote the SVG."""


class ReportBusy(RuntimeError):
    """Too many reports are being made in this process; try again later."""


class Limiter:
    """At most ``concurrency`` at once, and at most ``waiting`` in line."""

    def __init__(self, concurrency: int = CONCURRENCY, waiting: int = MAX_WAITING) -> None:
        self._slots = asyncio.Semaphore(concurrency)
        self._limit = concurrency + waiting
        self._inside = 0

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        if self._inside >= self._limit:
            raise ReportBusy
        self._inside += 1
        try:
            async with self._slots:
                yield
        finally:
            self._inside -= 1


def png_scale(height: float) -> float:
    """``PNG_SCALE`` times the SVG's size, or less for a report too tall for the pixel limit."""
    return min(PNG_SCALE, math.sqrt(MAX_PNG_PIXELS / (SVG_WIDTH * height)))


async def convert(svg: bytes, kind: Literal["pdf", "png"], height: float, *,
                  timeout: float = TIMEOUT_SECONDS) -> bytes:
    if len(svg) > MAX_SVG_BYTES:
        raise ConversionFailed("The report is too large to convert.")
    # Spawned on the event-loop thread, which outlives it (PR_SET_PDEATHSIG follows that thread).
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-I", str(WORKER), kind, f"{BASE_PPI * png_scale(height):.3f}",
        str(os.getpid()),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, env={},
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(svg), timeout)
    except TimeoutError as exc:
        raise ConversionFailed("Converting the report took too long.") from exc
    finally:
        if process.returncode is None:  # timed out, or the request was cancelled
            process.kill()
            await process.wait()
    if process.returncode != 0 or not output:
        raise ConversionFailed("The report could not be converted.")
    return output
