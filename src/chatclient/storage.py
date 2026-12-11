"""Small helpers shared by the config and session stores."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any


def now_iso() -> str:
    """Current local time as an ISO 8601 string with UTC offset."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def read_json(path: Path) -> Any:
    """Read and parse a UTF-8 JSON file. Raises OSError or ValueError."""
    return json.loads(path.read_text(encoding="utf-8"))


def atomic_write_json(path: Path, data: Any, *, private: bool = False) -> None:
    """Write JSON to ``path`` so that readers never see a partial file.

    The data goes to a temporary file in the same directory, is flushed to
    disk, and then replaces the target in one step.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        if private:
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass  # best effort; not meaningful on Windows
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
