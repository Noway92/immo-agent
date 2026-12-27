from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


@dataclass(slots=True)
class SearchConfig:
    city: str = "Paris"
    paris_only: bool = True
    target_areas: list[str] = field(
        default_factory=lambda: [f"750{i:02d}" for i in range(1, 21)]
    )
    budget_min: int = 1500
    budget_max: int = 2500
    surface_min: int = 0
    min_bedrooms: int = 2
    furnished: str = "indifferent"
    long_term_only: bool = True
    colocation_required: bool = True
    extra_preferences: str = ""
    roommates: int = 3
    budget_tolerance_pct: float = 10  # tolérance autour du budget, 0 = bornes strictes
    budget_comfort: int = 0  # loyer « confortable » (bonus de note), 0 = aucun
    min_rooms: int = 0  # 0 = pas de limite
    max_rooms: int = 0
    max_bedrooms: int = 0


@dataclass(slots=True)
class CommuteDestination:
    name: str
    address: str
    lat: float | None = None
    lon: float | None = None
    limit_minutes: int | None = None  # None = valeur de [commute]
    reject_minutes: int | None = None


@dataclass(slots=True)
class CommuteConfig:
    enabled: bool = True
    provider: str = "auto"  # "auto" | "google" | "idfm" | "none"
    limit_minutes: int = 60
    reject_minutes: int = 70
    departure_hour: int = 10
    departure_minute: int = 0
    # Marge d'incertitude quand l'annonce ne donne que le code postal (ni quartier ni coordonnées)
    imprecise_margin_minutes: int = 10
    destinations: list[CommuteDestination] = field(default_factory=list)

    def thresholds(self, destination_name: str) -> tuple[int, int]:
        """(limite, rejet) en minutes pour une destination."""
        for d in self.destinations:
            if d.name == destination_name:
                limit = self.limit_minutes if d.limit_minutes is None else d.limit_minutes
                reject = self.reject_minutes if d.reject_minutes is None else d.reject_minutes
                return limit, reject
        return self.limit_minutes, self.reject_minutes


@dataclass(slots=True)
class ApplicantsConfig:
    names: str = "Les colocataires"
    situation: str = "Colocation en recherche d'un appartement longue durée"
    combined_income: str = "Dossier complet sur DossierFacile"
    guarantors: str = "Garants solides"
    move_in_date: str = "Dès que possible"
    dossier_facile_url: str = ""

    @property
    def has_placeholders(self) -> bool:
        fields = (self.names, self.situation, self.combined_income, self.guarantors, self.move_in_date)
        return any("[" in f and "]" in f for f in fields)


@dataclass(slots=True)
class PollingConfig:
    interval_seconds: int = 120
    database_path: str = "data/immo.db"
    max_cards_per_cycle: int = 10


@dataclass(slots=True)
class GmailSourceConfig:
    enabled: bool = True
    imap_host: str = "imap.gmail.com"
    imap_port: int = 993
    mailbox: str = "INBOX"
    mark_as_read: bool = False
    max_emails_per_run: int = 20
    lookback_days: int = 2
    allowed_domains: list[str] = field(
        default_factory=lambda: [
            "seloger.com",
            "gensdeconfiance.com",
            "gensdeconfiance.fr",
            "jinka.fr",
            "loueragile.fr",
            "leboncoin.fr",
        ]
    )
    seloger_ignore_subject_patterns: list[str] = field(
        default_factory=lambda: [
            "vous adresse ses dernières exclusivités",
            "dernières exclusivités",
            "dernieres exclusivites",
        ]
    )
    seloger_max_resolutions_per_run: int = 30
    seloger_resolve_delay_seconds: float = 0.25


@dataclass(slots=True)
class JinkaSourceConfig:
    enabled: bool = False
    api_base_url: str = "https://api.jinka.fr/apiv2"
    min_interval_seconds: int = 300


@dataclass(slots=True)
class LeboncoinSourceConfig:
    enabled: bool = False
    search_urls: list[str] = field(default_factory=list)
    min_interval_seconds: int = 600


@dataclass(slots=True)
class AIConfig:
    backend: str = "opencode"  # "opencode" | "gemini" | "openai" | "none"
    model: str = "github-copilot/gpt-6-luna#low"
    openai_base_url: str = "https://api.openai.com/v1"
    timeout_seconds: int = 90
    batch_size: int = 5


@dataclass(slots=True)
class DiscordConfig:
    min_score_primary: int = 6
    min_score_secondary: int = 3
    ping_on_top_score: str = ""
    top_score_threshold: int = 8


@dataclass(slots=True)
class HealthConfig:
    enabled: bool = True
    active_start_hour: int = 8
    active_end_hour: int = 22
    min_hours_between_alerts: int = 24
    consecutive_errors_threshold: int = 3
    # 0 désactive la surveillance de silence pour une source (ex. gensdeconfiance mis à plus tard)
    silence_hours: dict[str, int] = field(
        default_factory=lambda: {
            "seloger": 6,
            "jinka": 12,
            "leboncoin": 12,
            "gensdeconfiance": 0,
        }
    )


@dataclass(slots=True)
class SecretsConfig:
    discord_bot_token: str = ""
    discord_channel_id: str = ""
    discord_secondary_channel_id: str = ""
    discord_webhook_url: str = ""
    discord_secondary_webhook_url: str = ""
    gmail_user: str = ""
    gmail_app_password: str = ""
    jinka_access_token: str = ""
    gemini_api_key: str = ""
    openai_api_key: str = ""
    google_maps_api_key: str = ""
    idfm_api_key: str = ""

    @property
    def has_discord_primary(self) -> bool:
        return bool(
            (self.discord_bot_token and self.discord_channel_id)
            or self.discord_webhook_url
        )

    @property
    def has_discord_secondary(self) -> bool:
        return bool(
            (self.discord_bot_token and self.discord_secondary_channel_id)
            or self.discord_secondary_webhook_url
        )


@dataclass(slots=True)
class AppConfig:
    base_dir: Path
    search: SearchConfig = field(default_factory=SearchConfig)
    commute: CommuteConfig = field(default_factory=CommuteConfig)
    applicants: ApplicantsConfig = field(default_factory=ApplicantsConfig)
    polling: PollingConfig = field(default_factory=PollingConfig)
    gmail: GmailSourceConfig = field(default_factory=GmailSourceConfig)
    jinka_api: JinkaSourceConfig = field(default_factory=JinkaSourceConfig)
    leboncoin_api: LeboncoinSourceConfig = field(default_factory=LeboncoinSourceConfig)
    ai: AIConfig = field(default_factory=AIConfig)
    discord: DiscordConfig = field(default_factory=DiscordConfig)
    health: HealthConfig = field(default_factory=HealthConfig)
    secrets: SecretsConfig = field(default_factory=SecretsConfig)

    @property
    def db_path(self) -> Path:
        p = Path(self.polling.database_path)
        return p if p.is_absolute() else (self.base_dir / p)


def _merge_dataclass(cls, data: dict | None):
    if not data:
        return cls()
    valid_fields = set(cls.__dataclass_fields__.keys())
    filtered = {k: v for k, v in data.items() if k in valid_fields}
    return cls(**filtered)


def load_config(config_path: str | Path = "config.toml", env_path: str | Path | None = ".env") -> AppConfig:
    cfg_file = Path(config_path).resolve()
    base_dir = cfg_file.parent

    if env_path is not None:
        env_file = Path(env_path)
        if not env_file.is_absolute():
            env_file = base_dir / env_file
        if env_file.exists():
            load_dotenv(env_file, override=False)

    raw: dict = {}
    if cfg_file.exists():
        with cfg_file.open("rb") as f:
            raw = tomllib.load(f)

    sources = raw.get("sources", {})
    secrets = SecretsConfig(
        discord_bot_token=os.getenv("DISCORD_BOT_TOKEN", "").strip(),
        discord_channel_id=os.getenv("DISCORD_CHANNEL_ID", "").strip(),
        discord_secondary_channel_id=os.getenv("DISCORD_SECONDARY_CHANNEL_ID", "").strip(),
        discord_webhook_url=os.getenv("DISCORD_WEBHOOK_URL", "").strip(),
        discord_secondary_webhook_url=os.getenv("DISCORD_SECONDARY_WEBHOOK_URL", "").strip(),
        gmail_user=os.getenv("GMAIL_USER", "").strip(),
        gmail_app_password=os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", "").strip(),
        jinka_access_token=os.getenv("JINKA_ACCESS_TOKEN", "").strip(),
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        openai_api_key=os.getenv("OPENAI_API_KEY", "").strip(),
        google_maps_api_key=os.getenv("GOOGLE_MAPS_API_KEY", "").strip(),
        idfm_api_key=os.getenv("IDFM_API_KEY", "").strip(),
    )

    commute_raw = dict(raw.get("commute") or {})
    if "max_minutes" in commute_raw and "limit_minutes" not in commute_raw:
        commute_raw["limit_minutes"] = commute_raw["max_minutes"]
    raw_dests = commute_raw.get("destinations") or []
    dests = [
        _merge_dataclass(CommuteDestination, d)
        for d in raw_dests
        if isinstance(d, dict) and d.get("name") and d.get("address")
    ]
    commute_cfg = _merge_dataclass(
        CommuteConfig, {k: v for k, v in commute_raw.items() if k != "destinations"}
    )
    commute_cfg.destinations = dests

    health_raw = dict(raw.get("health") or {})
    default_silence = HealthConfig().silence_hours
    if isinstance(health_raw.get("silence_hours"), dict):
        merged_silence = {**default_silence, **{k.lower(): int(v) for k, v in health_raw["silence_hours"].items()}}
        health_raw["silence_hours"] = merged_silence

    return AppConfig(
        base_dir=base_dir,
        search=_merge_dataclass(SearchConfig, raw.get("search")),
        commute=commute_cfg,
        applicants=_merge_dataclass(ApplicantsConfig, raw.get("applicants")),
        polling=_merge_dataclass(PollingConfig, raw.get("polling")),
        gmail=_merge_dataclass(GmailSourceConfig, sources.get("gmail")),
        jinka_api=_merge_dataclass(JinkaSourceConfig, sources.get("jinka_api")),
        leboncoin_api=_merge_dataclass(LeboncoinSourceConfig, sources.get("leboncoin_api")),
        ai=_merge_dataclass(AIConfig, raw.get("ai")),
        discord=_merge_dataclass(DiscordConfig, raw.get("discord")),
        health=_merge_dataclass(HealthConfig, health_raw),
        secrets=secrets,
    )
