"""Local restart journal for the interactive queue. Only unfinished requests live here."""

import json
import sqlite3
from pathlib import Path

from ..core.state import DownloadJob


# Explicit allowlist keeps runtime state, cancellation tokens and headers off disk.
_FIELDS = (
    "id", "url", "display_title", "preset_override", "custom_format_str",
    "force_audio", "force_video", "force_playlist", "download_section",
    "playlist_items", "force_subs", "sub_lang", "referer", "target_dir",
    "custom_output_template", "extra_metadata", "spotify_thumbnail",
    "skip_archive", "subscription_video_id", "retry_of", "resume_id",
)


class QueueJournal:
    """One SQLite writer per data directory, serialized by QueueManager.lock."""

    def __init__(self, path: Path):
        self.db = sqlite3.connect(str(path), timeout=0, check_same_thread=False)
        try:
            # A second workstation must never replay this instance's active jobs.
            self.db.execute("PRAGMA locking_mode=EXCLUSIVE")
            with self.db:
                self.db.execute("BEGIN EXCLUSIVE")
                self.db.execute("CREATE TABLE IF NOT EXISTS requests (id TEXT UNIQUE, payload TEXT)")
        except Exception:
            self.db.close()
            raise

    def restore(self):
        for job_id, raw in self.db.execute("SELECT id, payload FROM requests ORDER BY rowid"):
            data = json.loads(raw)
            if data.get("id") != job_id or not data.get("url"):
                raise ValueError("Invalid saved job")
            yield DownloadJob(**{key: data[key] for key in _FIELDS if key in data})

    def add(self, job: DownloadJob):
        data = {key: getattr(job, key) for key in _FIELDS}
        with self.db:
            self.db.execute("INSERT INTO requests VALUES (?, ?)", (job.id, json.dumps(data)))

    def discard(self, ids):
        with self.db:
            self.db.executemany("DELETE FROM requests WHERE id = ?", ((key,) for key in ids))

    def close(self):
        self.db.close()
