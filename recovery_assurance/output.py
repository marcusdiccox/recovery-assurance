"""Exclusive text output with cleanup of identifiable owned files on failure."""

import os
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def new_text_output(path: Path):
    """Remove failed output only while the created file identity still matches."""
    path = Path(path)
    # An existing destination is never eligible for failure cleanup.
    stream = path.open("x", encoding="utf-8")
    created = None
    try:
        with stream:
            created = os.fstat(stream.fileno())
            yield stream
    except BaseException:
        if created is not None and created.st_ino:
            try:
                current = path.lstat()
            except FileNotFoundError:
                pass
            else:
                if (current.st_dev, current.st_ino) == (created.st_dev, created.st_ino):
                    path.unlink()
        raise
