"""Round-trip download intent without serializing credentials or execution state."""

from .presets import PRESETS
from .state import AppState, DownloadJob
from ..extractors.referer import auto_detect_referer

_FIELDS = ("custom_output_template", "custom_format_str", "force_playlist",
           "download_section", "playlist_items", "force_subs", "sub_lang", "skip_archive")


def retry_options(job: DownloadJob, preset_id: int) -> dict:
    options = {key: getattr(job, key) for key in _FIELDS if getattr(job, key)}
    if job.resume_id or job.retry_of:
        options["resume_id"] = job.resume_id or job.retry_of
    return {"version": 1, "preset_id": preset_id, **options}


def retry_job(entry: dict, state: AppState) -> DownloadJob:
    url = entry["url"]
    opts = entry.get("retry_options") or {}
    if not isinstance(opts, dict) or opts.get("version") != 1:
        opts = {}
    preset = opts.get("preset_id", entry.get("preset_id"))
    if not isinstance(preset, int) or preset not in PRESETS:
        preset = next((k for k, v in PRESETS.items() if v["name"] == entry.get("preset")), None)
    return DownloadJob(
        retry_of=str(entry["id"]) if entry.get("id") else None,
        resume_id=opts.get("resume_id"),
        url=url, display_title=entry.get("title") or None,
        preset_override=preset, target_dir=entry.get("target_dir") or None,
        referer=auto_detect_referer(url, last_seen_website=state.last_seen_website,
                                   default_referer=state.config.get("default_stream_referer", "https://movy.sx/")),
        **{key: opts[key] for key in _FIELDS if key in opts},
    )
