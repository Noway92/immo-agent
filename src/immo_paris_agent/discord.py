from __future__ import annotations

import logging
import re
import time
from typing import Any

import httpx

from .commute import commute_status
from .config import AppConfig
from .models import AnalyzedListing

logger = logging.getLogger(__name__)

DISCORD_API_BASE = "https://discord.com/api/v10"

_SOURCE_LABELS = {
    "seloger": "SeLoger",
    "gensdeconfiance": "Gens de Confiance",
    "jinka": "Jinka",
    "leboncoin": "Leboncoin",
}

_COMMUTE_LABELS = {
    "OK": "OK",
    "LIMITE": "TRAJET LIMITE",
    "ESTIME": "ESTIMÉ, à vérifier",
    "TROP_LOIN": "TROP LOIN",
}

_EQUIPMENT_LABELS = {
    "washing_machine": "Lave-linge",
    "dishwasher": "Lave-vaisselle",
    "full_kitchen": "Cuisine complète",
    "separate_wc": "WC séparés",
}

_FLAG_DISPLAY = {
    "branchement": "Branchement",
    "oui": "Oui",
    "non": "Non",
    "a_verifier": "À vérifier",
    "inconnu": "Inconnu",
}


def _score_color(score: int) -> int:
    if score >= 8:
        return 0x2ECC71  # Vert (pépite)
    if score >= 6:
        return 0x3498DB  # Bleu (bon candidat)
    if score >= 4:
        return 0xF39C12  # Orange (à vérifier)
    return 0x95A5A6  # Gris


def _truncate(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def build_discord_payload(listing: AnalyzedListing, cfg: AppConfig) -> dict[str, Any]:
    """Construit le payload JSON (Embed + mention contrôlée) pour Discord."""
    source_label = _SOURCE_LABELS.get(listing.source.lower(), listing.source.capitalize())
    if listing.source_label and listing.source_label.lower() != source_label.lower():
        badge = f"{source_label} · {listing.source_label}"
    else:
        badge = source_label

    facts: list[str] = []
    if listing.price is not None:
        facts.append(f"**{listing.price} €/mois**")
    if listing.surface is not None:
        surf_str = f"{int(listing.surface)}" if listing.surface.is_integer() else f"{listing.surface:.1f}"
        facts.append(f"**{surf_str} m²**")
    if listing.rooms is not None:
        facts.append(f"{listing.rooms} pièces")
    if listing.bedrooms is not None:
        facts.append(f"{listing.bedrooms} ch.")
    loc_parts = [p for p in (listing.neighborhood, listing.zipcode) if p]
    if loc_parts:
        facts.append(" · ".join(loc_parts))

    desc_lines: list[str] = []
    if facts:
        desc_lines.append(" | ".join(facts))
    if listing.summary:
        desc_lines.append("")
        desc_lines.append(listing.summary)
    if listing.duplicate_hint:
        desc_lines.append("")
        desc_lines.append(f"Doublon possible déjà vu : {listing.duplicate_hint}")

    fields: list[dict[str, Any]] = [
        {
            "name": "Score IA",
            "value": f"**{listing.score}/10**",
            "inline": True,
        },
        {
            "name": f"{cfg.search.min_bedrooms} vraies chambres",
            "value": _FLAG_DISPLAY.get(listing.real_bedrooms_ok, listing.real_bedrooms_ok),
            "inline": True,
        },
        {
            "name": "Colocation OK",
            "value": _FLAG_DISPLAY.get(listing.colocation_ok, listing.colocation_ok),
            "inline": True,
        },
    ]

    if listing.equipments:
        fields.append(
            {
                "name": "Équipements",
                "value": " · ".join(
                    f"{label} : {_FLAG_DISPLAY.get(listing.equipments.get(key, 'inconnu'), 'Inconnu')}"
                    for key, label in _EQUIPMENT_LABELS.items()
                ),
                "inline": False,
            }
        )

    if listing.commutes:
        commute_lines: list[str] = []
        for c in listing.commutes:
            status = _COMMUTE_LABELS[commute_status(c, cfg)]
            via = f" ({' -> '.join(c.lines)})" if c.lines else ""
            commute_lines.append(f"- **{c.destination_name}** : {c.duration_minutes} min{via} [{status}]")
        fields.append(
            {
                "name": f"Temps de trajet (transports {cfg.commute.departure_hour:02d}h{cfg.commute.departure_minute:02d})",
                "value": _truncate("\n".join(commute_lines), 1024),
                "inline": False,
            }
        )

    if listing.needs_check:
        fields.append(
            {
                "name": "À vérifier",
                "value": _truncate("\n".join(f"? {item}" for item in listing.needs_check), 1024),
                "inline": False,
            }
        )

    if listing.pros:
        fields.append(
            {
                "name": "Points forts",
                "value": _truncate("\n".join(f"+ {p}" for p in listing.pros), 1024),
                "inline": False,
            }
        )
    if listing.red_flags:
        fields.append(
            {
                "name": "Points de vigilance",
                "value": _truncate("\n".join(f"! {r}" for r in listing.red_flags), 1024),
                "inline": False,
            }
        )

    if cfg.applicants.has_placeholders:
        fields.append(
            {
                "name": "Message de candidature",
                "value": "Brouillon indisponible — complète la section `[applicants]` dans `config.toml` avec tes colocs.",
                "inline": False,
            }
        )
    elif listing.draft_message:
        safe_msg = listing.draft_message.replace("```", "'''")
        fields.append(
            {
                "name": "Message prêt à envoyer (copier-coller)",
                "value": f"```\n{_truncate(safe_msg, 1000)}\n```",
                "inline": False,
            }
        )

    embed: dict[str, Any] = {
        "title": _truncate(f"[{badge}] {listing.title}", 256),
        "description": _truncate("\n".join(desc_lines), 4096),
        "color": _score_color(listing.score),
        "fields": fields,
        "footer": {"text": f"immo-paris-agent • Source : {badge}"},
    }
    if listing.url.startswith(("http://", "https://")):
        embed["url"] = listing.url

    content = ""
    allowed_mentions: dict[str, Any] = {"parse": []}
    if (
        cfg.discord.ping_on_top_score
        and listing.score >= cfg.discord.top_score_threshold
    ):
        content = cfg.discord.ping_on_top_score.strip()
        user_ids = re.findall(r"<@!?(\d+)>", content)
        role_ids = re.findall(r"<@&(\d+)>", content)
        if user_ids or role_ids:
            allowed_mentions = {"parse": []}
            if user_ids:
                allowed_mentions["users"] = user_ids
            if role_ids:
                allowed_mentions["roles"] = role_ids
        elif "@everyone" in content or "@here" in content:
            allowed_mentions = {"parse": ["everyone"]}

    payload: dict[str, Any] = {
        "embeds": [embed],
        "allowed_mentions": allowed_mentions,
    }
    if content:
        payload["content"] = content
    return payload


class DiscordNotifier:
    """Envoie les annonces et alertes de santé sur Discord (via Bot REST API v10 ou Webhook)."""

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg

    def route_target(self, score_or_listing: int | AnalyzedListing) -> str | None:
        """Retourne 'primary', 'secondary' ou None selon la note et la présence d'éléments à vérifier."""
        if isinstance(score_or_listing, AnalyzedListing):
            score = score_or_listing.score
            has_needs_check = bool(score_or_listing.needs_check)
        else:
            score = int(score_or_listing)
            has_needs_check = False

        if score >= self.cfg.discord.min_score_primary:
            return "primary"
        if score >= self.cfg.discord.min_score_secondary:
            if self.cfg.secrets.has_discord_secondary:
                return "secondary"
            if has_needs_check:
                return "primary"
        return None

    def send_listing(self, listing: AnalyzedListing, force_primary: bool = False) -> str | None:
        target = "primary" if force_primary else self.route_target(listing)
        if target is None:
            return None
        payload = build_discord_payload(listing, self.cfg)
        self._post(target, payload)
        return target

    def send_alert(self, message: str) -> None:
        """Envoie une alerte de surveillance préfixée ⚠️ sur le canal principal."""
        text = message if message.startswith("⚠️") else f"⚠️ {message}"
        payload = {
            "content": _truncate(text, 1950),
            "allowed_mentions": {"parse": []},
        }
        self._post("primary", payload)

    def _post(self, target: str, payload: dict[str, Any]) -> None:
        secrets = self.cfg.secrets
        headers = {"Content-Type": "application/json"}

        if target == "primary":
            channel_id = secrets.discord_channel_id
            webhook_url = secrets.discord_webhook_url
        else:
            channel_id = secrets.discord_secondary_channel_id
            webhook_url = secrets.discord_secondary_webhook_url

        if secrets.discord_bot_token and channel_id:
            url = f"{DISCORD_API_BASE}/channels/{channel_id}/messages"
            headers["Authorization"] = f"Bot {secrets.discord_bot_token}"
        elif webhook_url:
            url = webhook_url
        else:
            raise ValueError(
                "Configuration Discord manquante dans .env : renseigne soit "
                "DISCORD_BOT_TOKEN + DISCORD_CHANNEL_ID, soit DISCORD_WEBHOOK_URL."
            )

        with httpx.Client(timeout=20.0) as client:
            for _attempt in range(3):
                resp = client.post(url, headers=headers, json=payload)
                if resp.status_code == 429:
                    retry_after = float(resp.json().get("retry_after", 2.0))
                    logger.warning("Rate limit Discord (429), attente %.1fs…", retry_after)
                    time.sleep(min(retry_after + 0.5, 15.0))
                    continue
                if resp.status_code >= 400:
                    raise RuntimeError(f"Discord a refusé le message (HTTP {resp.status_code}) : {resp.text[:250]}")
                return
            raise RuntimeError("Échec d'envoi Discord après 3 tentatives (rate limit).")
