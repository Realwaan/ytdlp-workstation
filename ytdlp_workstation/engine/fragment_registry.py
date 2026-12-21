"""
Fragment ownership registry.

A manual recovery scan must skip destinations still being written by live jobs.
A job-specific scan may only use its own registered destinations.
"""

__all__ = ["claim", "release", "claimed_by_others", "fragment_base"]

import threading
from pathlib import Path
from typing import Dict, Optional, Set

_lock = threading.Lock()
_claims: Dict[str, Set[Path]] = {}


def fragment_base(filename: str) -> str:
    """Return the destination name a ``<name>-Frag<N>`` file belongs to."""
    return filename.rsplit("-Frag", 1)[0] if "-Frag" in filename else filename


def claim(job_id: str, destination: str) -> None:
    """Record that ``job_id`` is writing ``destination`` (path or bare name)."""
    if not job_id or not destination:
        return
    path = Path(destination.strip().strip('"'))
    if not path.name:
        return
    with _lock:
        _claims.setdefault(job_id, set()).add(path.absolute())


def release(job_id: str) -> None:
    """Drop all claims of a finished/cancelled job."""
    with _lock:
        _claims.pop(job_id, None)


def claimed_by_others(job_id: Optional[str] = None) -> Set[str]:
    """Destination names currently claimed by jobs other than ``job_id``."""
    with _lock:
        out: Set[str] = set()
        for jid, names in _claims.items():
            if jid != job_id:
                for path in names:
                    # The CLI reports the final name, native hooks can report the temp name.
                    out.add(path.name)
                    if path.suffix.lower() == ".part":
                        out.add(path.stem)
                    else:
                        out.add(path.name + ".part")
        return out


def owned_bases(job_id: str, directory: Path) -> Set[str]:
    """Only allow this job's destinations in this directory."""
    directory = directory.absolute()
    with _lock:
        return {p.name for p in _claims.get(job_id, ()) if p.parent == directory}
