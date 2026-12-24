"""Standard-library durable file publication shared by execution and native packages."""

import json
import os
import uuid
from pathlib import Path


def atomic_write_text(path, text, *, mode=0o600, gid=None):
    """Publish text by rename so readers never observe a partial file.

    The file is fsynced before the rename and the directory after it, so a
    crash leaves either the old or the new content. ``mode=None`` keeps the
    process umask (used for user-facing artifacts that predate this helper).
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    # Create the temporary file with `mode` already applied, so private content
    # is never readable by others, not even before the chmod below.
    created = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666 if mode is None else mode
    )
    try:
        with os.fdopen(created, "w", encoding="utf-8") as stream:
            if gid is not None:
                os.fchown(stream.fileno(), -1, gid)
            if mode is not None:
                os.fchmod(stream.fileno(), mode)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def atomic_json(path, value):
    """Durably publish a private (0600) JSON document; see atomic_write_text."""
    atomic_write_text(path, json.dumps(value, indent=2, default=str))
