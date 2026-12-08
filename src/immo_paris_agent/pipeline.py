from __future__ import annotations

import logging
from dataclasses import dataclass

from .analyzer import ListingAnalyzer
from .commute import CommuteCalculator
from .config import AppConfig
from .discord import DiscordNotifier
from .models import AnalyzedListing, SourceEvent
from .sources.gmail_imap import GmailIMAPSource
from .sources.jinka_api import JinkaAPISource
from .sources.leboncoin_api import LeboncoinAPISource
from .storage import Storage

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class CycleReport:
    emails_fetched: int = 0
    direct_listings_fetched: int = 0
    listings_analyzed: int = 0
    listings_new: int = 0
    discord_sent: int = 0
    errors: int = 0


class AgentPipeline:
    """Orchestre un cycle complet : collecte -> déduplication -> analyse IA -> Discord."""

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self.storage = Storage(cfg.db_path)
        self.analyzer = ListingAnalyzer(cfg)
        self.commute = CommuteCalculator(cfg)
        self.discord = DiscordNotifier(cfg)
        self.gmail = GmailIMAPSource(cfg.gmail, cfg.secrets)
        self.jinka = JinkaAPISource(cfg.jinka_api, cfg.secrets)
        self.leboncoin = LeboncoinAPISource(cfg.leboncoin_api)

    def run_once(self) -> CycleReport:
        report = CycleReport()

        # 1. Alertes Gmail (SeLoger, Gens de Confiance, Jinka, Leboncoin)
        if self.cfg.gmail.enabled:
            try:
                lookback = self.storage.gmail_lookback_days(self.cfg.gmail.lookback_days)
                emails = self.gmail.fetch_recent_emails(
                    already_seen_check=self.storage.is_email_seen,
                    lookback_days=lookback,
                )
                report.emails_fetched = len(emails)
                processed_uids: list[str] = []

                for mail in emails:
                    logger.info("Nouvel e-mail [%s] : %s", mail.source, mail.subject)
                    analyzed = self.analyzer.analyze_email(mail)
                    report.listings_analyzed += len(analyzed)

                    all_ok = True
                    for item in analyzed:
                        if not self._handle_analyzed_listing(item, report):
                            all_ok = False

                    if all_ok:
                        self.storage.mark_email_seen(mail.message_id, mail.source, mail.sender, mail.subject)
                        processed_uids.append(mail.uid)
                    else:
                        logger.warning(
                            "E-mail '%s' non marqué comme traité suite à un échec Discord (sera retenté).",
                            mail.subject,
                        )

                if processed_uids and self.cfg.gmail.mark_as_read:
                    self.gmail.mark_as_read(processed_uids)
                self.storage.record_source_event(
                    SourceEvent(source="gmail", kind="ok", items_count=len(emails))
                )
            except Exception as exc:
                report.errors += 1
                logger.error("Erreur source Gmail IMAP : %s", exc)
                self.storage.record_source_event(
                    SourceEvent(source="gmail", kind="error", message=str(exc))
                )

        # 2. API Jinka directe (optionnel)
        if self.cfg.jinka_api.enabled:
            try:
                raw_listings = self.jinka.fetch_listings()
                report.direct_listings_fetched += len(raw_listings)
                for raw in raw_listings:
                    if self.storage.is_listing_seen(
                        raw.url, raw.site, raw.title, raw.price, site_id=raw.site_id
                    ):
                        continue
                    analyzed_one = self.analyzer.analyze_listing(raw)
                    report.listings_analyzed += 1
                    self._handle_analyzed_listing(analyzed_one, report)
            except Exception as exc:
                report.errors += 1
                logger.error("Erreur source Jinka API : %s", exc)

        # 3. API Leboncoin directe (optionnel)
        if self.cfg.leboncoin_api.enabled:
            try:
                raw_listings = self.leboncoin.fetch_listings()
                report.direct_listings_fetched += len(raw_listings)
                for raw in raw_listings:
                    if self.storage.is_listing_seen(
                        raw.url, raw.site, raw.title, raw.price, site_id=raw.site_id
                    ):
                        continue
                    analyzed_one = self.analyzer.analyze_listing(raw)
                    report.listings_analyzed += 1
                    self._handle_analyzed_listing(analyzed_one, report)
            except Exception as exc:
                report.errors += 1
                logger.error("Erreur source Leboncoin API : %s", exc)

        return report

    def _handle_analyzed_listing(self, item: AnalyzedListing, report: CycleReport) -> bool:
        if self.storage.is_listing_seen(
            item.url, item.source, item.title, item.price, site_id=item.site_id
        ):
            logger.debug("Annonce déjà vue (site:id / URL), ignorée : %s", item.title)
            return True

        similar = self.storage.find_similar_listing(item.price, item.surface, item.zipcode)
        if similar:
            prev_source, prev_url = similar
            if prev_source != item.source:
                item.duplicate_hint = f"{prev_source} ({prev_url})"

        self.commute.enrich_listing(item)
        report.listings_new += 1
        channel_used: str | None = None
        try:
            channel_used = self.discord.send_listing(item)
            if channel_used:
                report.discord_sent += 1
                logger.info(
                    "Envoyé sur Discord (%s) [%s | %d/10] : %s",
                    channel_used,
                    item.source,
                    item.score,
                    item.title,
                )
            else:
                logger.info(
                    "Annonce filtrée (score %d/10 < seuil) : %s",
                    item.score,
                    item.title,
                )
        except Exception as exc:
            report.errors += 1
            logger.error("Échec envoi Discord pour '%s' : %s", item.title, exc)
            return False

        self.storage.save_listing(item, discord_channel=channel_used)
        return True
