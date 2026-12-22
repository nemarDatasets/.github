"""Keep dataset content out of the public Actions log.

These workflows also run on datasets that are not published yet, and anyone can
read their logs. A message may hold counts, sizes and fixed words, never a path,
an annex key or a value from a file.
"""

from __future__ import annotations

import sys
import traceback
from collections.abc import Callable


def run(main: Callable[[], int], name: str) -> int:
    """main(), with an unexpected error reported by its type and place.

    A traceback ends with the error's own text, which can quote a path or file content.
    """
    try:
        return main()
    except Exception as error:  # noqa: BLE001 - reported below, and the exit code stays 1
        place = traceback.extract_tb(error.__traceback__)[-1]
        # The innermost frame of the script itself, not of a library it called. Matched by its
        # code object: sys.argv[0] is relative when the script was started by a relative path.
        script = main.__code__.co_filename
        for frame in traceback.extract_tb(error.__traceback__):
            if frame.filename == script:
                place = frame
        print(
            f"::error::[{name}] {type(error).__name__} in {place.name}, line {place.lineno} "
            "(details withheld: this log is public)",
            file=sys.stderr,
            flush=True,
        )
        return 1
