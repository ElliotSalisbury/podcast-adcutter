"""Settings, read from environment variables (see .env.example)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field

DEFAULT_AD_CHAPTER_PATTERN = (
    r"(?i)\b("
    r"ads?|advert\w*|sponsor\w*|ad[ -]?break|commercials?|"
    r"paid (promotion|partnership)|brought to you by|"
    r"mid-?roll|pre-?roll|post-?roll|a word from our"
    r")\b"
)


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _list(name: str) -> list[str]:
    return [p.strip() for p in os.getenv(name, "").split(",") if p.strip()]


@dataclass
class Config:
    abs_url: str = ""
    abs_token: str = ""
    # Audiobookshelf reports file paths as it sees them inside its own container.
    # If this container mounts the podcast folder at a different path, map it here.
    abs_path_prefix: str = ""
    local_path_prefix: str = ""
    library_ids: list[str] = field(default_factory=list)
    exclude_podcasts: list[str] = field(default_factory=list)

    poll_interval_seconds: int = 15 * 60
    live_updates: bool = True   # react as soon as Audiobookshelf announces something
    max_episode_age_days: float = 3
    dry_run: bool = False
    ad_action: str = "cut"   # "cut" removes ads; "speed" plays them faster
    ad_speed: float = 3.0
    # Episodes someone is partway through: "process" anyway, only when "safe"
    # (their place wouldn't move), or "skip".
    started_episodes: str = "process"

    # Download settings given to each podcast newly added to Audiobookshelf.
    new_podcast_defaults: bool = True
    new_podcast_hour: int = 6       # check the feed daily at this hour
    new_podcast_download: int = 3   # episodes to download when added, and per check
    new_podcast_keep: int = 3       # episodes kept on disk (0 = all)

    ad_chapter_pattern: str = DEFAULT_AD_CHAPTER_PATTERN

    whisper_model: str = "tiny.en"
    whisper_language: str = "en"
    whisper_threads: int = 2

    ollama_url: str = ""
    ollama_model: str = "qwen2.5:1.5b"

    min_ad_seconds: float = 8
    max_ad_seconds: float = 240
    merge_gap_seconds: float = 5

    backup_days: int = 7
    max_attempts: int = 3
    data_dir: str = "/data"

    @classmethod
    def from_env(cls) -> "Config":
        # Both optional: they can be entered on the web UI's Settings tab instead,
        # which then takes precedence.
        url = os.getenv("ABS_URL", "").strip().rstrip("/")
        token = os.getenv("ABS_TOKEN", "").strip()
        return cls(
            abs_url=url,
            abs_token=token,
            abs_path_prefix=os.getenv("ABS_PATH_PREFIX", ""),
            local_path_prefix=os.getenv("LOCAL_PATH_PREFIX", ""),
            library_ids=_list("LIBRARY_IDS"),
            exclude_podcasts=[t.lower() for t in _list("EXCLUDE_PODCASTS")],
            poll_interval_seconds=int(float(os.getenv("POLL_INTERVAL_MINUTES", "15")) * 60),
            live_updates=_bool("LIVE_UPDATES", True),
            max_episode_age_days=float(os.getenv("MAX_EPISODE_AGE_DAYS", "3")),
            dry_run=_bool("DRY_RUN", False),
            ad_action=os.getenv("AD_ACTION", "cut").strip().lower(),
            ad_speed=float(os.getenv("AD_SPEED", "3")),
            started_episodes=os.getenv("STARTED_EPISODES", "process").strip().lower(),
            new_podcast_defaults=_bool("NEW_PODCAST_DEFAULTS", True),
            new_podcast_hour=int(os.getenv("NEW_PODCAST_HOUR", "6")),
            new_podcast_download=int(os.getenv("NEW_PODCAST_DOWNLOAD", "3")),
            new_podcast_keep=int(os.getenv("NEW_PODCAST_KEEP", "3")),
            ad_chapter_pattern=os.getenv("AD_CHAPTER_PATTERN") or DEFAULT_AD_CHAPTER_PATTERN,
            whisper_model=os.getenv("WHISPER_MODEL", "tiny.en"),
            whisper_language=os.getenv("WHISPER_LANGUAGE", "en"),
            whisper_threads=int(os.getenv("WHISPER_THREADS", "2")),
            ollama_url=os.getenv("OLLAMA_URL", "").rstrip("/"),
            ollama_model=os.getenv("OLLAMA_MODEL", "qwen2.5:1.5b"),
            min_ad_seconds=float(os.getenv("MIN_AD_SECONDS", "8")),
            max_ad_seconds=float(os.getenv("MAX_AD_SECONDS", "240")),
            merge_gap_seconds=float(os.getenv("MERGE_GAP_SECONDS", "5")),
            backup_days=int(os.getenv("BACKUP_DAYS", "7")),
            max_attempts=int(os.getenv("MAX_ATTEMPTS", "3")),
            data_dir=os.getenv("DATA_DIR", "/data"),
        )

    def to_local_path(self, abs_path: str) -> str:
        if self.abs_path_prefix and abs_path.startswith(self.abs_path_prefix):
            return self.local_path_prefix + abs_path[len(self.abs_path_prefix):]
        return abs_path
