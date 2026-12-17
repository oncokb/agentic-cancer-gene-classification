"""Child process of ``convert``: SVG on stdin, PDF or PNG on stdout.

Run as ``python -I convert_worker.py pdf|png <pixels per inch> <parent pid>``. It imports
nothing of the app, reads no file but the bundled fonts, and writes none: the SVG
holds patient-derived data. Typst has no network access without packages, and the
fixed document below asks for none.
"""

import os
import sys
import threading
import time
from pathlib import Path

FONTS = Path(__file__).with_name("fonts")
# 612 pt is US letter width. The page is as tall as the report.
DOCUMENT = b"""#set document(title: "RNA sample report", date: none)
#set page(width: auto, height: auto, margin: 0pt)
#image(bytes(sys.inputs.svg), format: "svg", width: 612pt, alt: "RNA sample report")
"""
# Backstops for a runaway conversion; the parent's timeout normally ends it first.
CPU_SECONDS = 120
MEMORY_BYTES = 4 * 1024 ** 3


def die_with_parent(parent: int) -> None:
    """End when the app does. A forced shutdown can end the app before it can
    kill this process (uvicorn re-raises the signal before tasks are cancelled).

    ``parent`` is the app's pid as the app gave it: if the app ended before this
    ran, this process already has another parent, and ``getppid`` alone would
    take that one for the app."""
    if os.getppid() != parent:
        os._exit(1)
    if sys.platform == "linux":  # the kernel does it, even while Typst holds the GIL
        import ctypes
        import signal

        ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG
        if os.getppid() != parent:  # ended before prctl took effect
            os._exit(1)

    def watch() -> None:
        while os.getppid() == parent:
            time.sleep(0.2)
        os._exit(1)

    threading.Thread(target=watch, daemon=True).start()


def main() -> None:
    kind, ppi, parent = sys.argv[1], float(sys.argv[2]), int(sys.argv[3])
    die_with_parent(parent)
    if sys.platform == "linux":
        import resource

        resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS))
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_BYTES, MEMORY_BYTES))
    import typst

    fonts = typst.Fonts(include_system_fonts=False, include_embedded_fonts=False,
                        font_paths=[str(FONTS)])
    output = typst.compile(
        DOCUMENT, root=str(FONTS), font_paths=fonts, format=kind, ppi=ppi, timestamp=0,
        sys_inputs={"svg": sys.stdin.buffer.read().decode("utf-8")},
    )
    sys.stdout.buffer.write(output)


if __name__ == "__main__":
    main()
