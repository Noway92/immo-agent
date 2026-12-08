from __future__ import annotations

import logging
from dataclasses import dataclass

from .analyzer import ListingAnalyzer
from .commute import CommuteCalculator, CommuteEvaluation
from .config import AppConfig
from .discord import DiscordNotifier
from .models import AnalyzedListing, Listing, SourceEvent
from .rules import evaluate_hard_rules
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
    listings_rejected: int = 0
    ai_calls: int = 0
    discord_sent: int = 0
    errors: int = 0


class AgentPipeline:
    """Orchestre un cycle complet : collecte -> règles -> trajet -> lot IA -> Discord."""

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self.storage = Storage(cfg.db_path)
        self.analyzer = ListingAnalyzer(cfg)
        self.commute = CommuteCalculator(cfg)
        self.discord = DiscordNotifier(cfg)
        self.gmail = GmailIMAPSource(cfg.gmail, cfg.secrets)
        self.jinka = JinkaAPISource(cfg.jinka_api, cfg.secrets)
        self.leboncoin = LeboncoinAPISource(cfg.leboncoin_api)

        if self.cfg.commute.enabled and not self.commute.active_provider():
            logger.warning(
                "Aucun fournisseur de trajet actif (IDFM_API_KEY / GOOGLE_MAPS_API_KEY manquant) : "
                "les annonces seront marquées 'à vérifier' sans filtrage de trajet."
            )

    def run_once(self) -> CycleReport:
        report = CycleReport()
        cards_budget = max(1, self.cfg.polling.max_cards_per_cycle)

        # 1. Alertes Gmail (chemin IA de secours pour expéditeurs sans adaptateur structuré)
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
                    if report.discord_sent >= cards_budget:
                        logger.info("Plafond de %d cartes par cycle atteint : reliquat repris au cycle suivant.", cards_budget)
                        break
                    logger.info("Nouvel e-mail [%s] : %s", mail.source, mail.subject)
                    analyzed = self.analyzer.analyze_email(mail)
                    report.ai_calls += self.analyzer.last_ai_calls
                    report.listings_analyzed += len(analyzed)

                    all_ok = True
                    for item in analyzed:
                        if not self._process_fallback_analyzed_item(item, report, cards_budget):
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

        # 2. Sources structurées directes (Jinka API, Leboncoin API)
        structured_queue: list[Listing] = []
        if self.cfg.jinka_api.enabled:
            try:
                jinka_items = self.jinka.fetch_listings()
                report.direct_listings_fetched += len(jinka_items)
                structured_queue.extend(jinka_items)
            except Exception as exc:
                report.errors += 1
                logger.error("Erreur source Jinka API : %s", exc)

        if self.cfg.leboncoin_api.enabled:
            try:
                lbc_items = self.leboncoin.fetch_listings()
                report.direct_listings_fetched += len(lbc_items)
                structured_queue.extend(lbc_items)
            except Exception as exc:
                report.errors += 1
                logger.error("Erreur source Leboncoin API : %s", exc)

        if structured_queue:
            self.process_structured_listings(structured_queue, report, cards_budget=cards_budget)

        return report

    def process_structured_listings(
        self,
        listings: list[Listing],
        report: CycleReport,
        *,
        cards_budget: int | None = None,
    ) -> list[str]:
        """Pipeline strict : dédup -> règles dures -> trajet -> plafond -> lot IA -> Discord.

        Retourne la liste des clés d'annonces effectivement traitées (postées, filtrées ou rejetées).
        """
        budget = cards_budget if cards_budget is not None else max(1, self.cfg.polling.max_cards_per_cycle)
        survivors: list[tuple[Listing, list[str], CommuteEvaluation]] = []
        processed_ids: list[str] = []

        for raw in listings:
            if self.storage.is_listing_seen(
                raw.url, raw.site, raw.title, raw.price, site_id=raw.site_id
            ):
                if raw.site_id:
                    processed_ids.append(f"{raw.site}:{raw.site_id}")
                continue

            verdict = evaluate_hard_rules(
                price=raw.price,
                surface=raw.surface,
                rooms=raw.rooms,
                bedrooms=raw.bedrooms,
                zipcode=raw.zipcode,
                cfg=self.cfg.search,
            )
            if not verdict.accepted:
                if self.storage.save_raw_listing(raw, status="rejected", reason=verdict.reject_reason):
                    report.listings_rejected += 1
                    logger.info(
                        "Annonce rejetée [%s:%s] (%s) : %s",
                        raw.site,
                        raw.site_id or "?",
                        verdict.reject_reason,
                        raw.title,
                    )
                if raw.site_id:
                    processed_ids.append(f"{raw.site}:{raw.site_id}")
                continue

            commute_ev = self.commute.evaluate_item(raw)
            if commute_ev.rejected:
                if self.storage.save_raw_listing(raw, status="rejected", reason=commute_ev.reject_reason):
                    report.listings_rejected += 1
                    logger.info(
                        "Annonce rejetée trajet [%s:%s] (%s) : %s",
                        raw.site,
                        raw.site_id or "?",
                        commute_ev.reject_reason,
                        raw.title,
                    )
                if raw.site_id:
                    processed_ids.append(f"{raw.site}:{raw.site_id}")
                continue

            remaining_slots = budget - report.discord_sent - len(survivors)
            if remaining_slots <= 0:
                logger.info(
                    "Plafond de %d cartes/cycle atteint : '%s' reportée au cycle suivant.",
                    budget,
                    raw.title,
                )
                continue

            needs_check = list(dict.fromkeys(verdict.needs_check + commute_ev.needs_check))
            survivors.append((raw, needs_check, commute_ev))

        if not survivors:
            return processed_ids

        analyzed_batch = self.analyzer.analyze_listings_batch([s[0] for s in survivors])
        report.ai_calls += self.analyzer.last_ai_calls
        report.listings_analyzed += len(analyzed_batch)

        for (raw, needs_check, commute_ev), item in zip(survivors, analyzed_batch, strict=True):
            item.commutes = list(commute_ev.commutes)
            for warn in commute_ev.limit_warnings:
                if warn not in item.red_flags:
                    item.red_flags.append(warn)
            for chk in needs_check:
                if chk not in item.needs_check:
                    item.needs_check.append(chk)

            if self._deliver_analyzed_item(item, report) and raw.site_id:
                processed_ids.append(f"{raw.site}:{raw.site_id}")

        return processed_ids

    def _process_fallback_analyzed_item(
        self, item: AnalyzedListing, report: CycleReport, cards_budget: int
    ) -> bool:
        """Applique les mêmes règles dures + trajet sur les annonces extraites par le chemin IA de secours."""
        if self.storage.is_listing_seen(
            item.url, item.source, item.title, item.price, site_id=item.site_id
        ):
            return True

        verdict = evaluate_hard_rules(
            price=item.price,
            surface=item.surface,
            rooms=item.rooms,
            bedrooms=item.bedrooms,
            zipcode=item.zipcode,
            cfg=self.cfg.search,
        )
        if not verdict.accepted:
            if self.storage.save_listing(item, status="rejected", reason=verdict.reject_reason):
                report.listings_rejected += 1
                logger.info("Annonce e-mail rejetée [%s] (%s) : %s", item.source, verdict.reject_reason, item.title)
            return True

        commute_ev = self.commute.enrich_listing(item)
        if commute_ev.rejected:
            if self.storage.save_listing(item, status="rejected", reason=commute_ev.reject_reason):
                report.listings_rejected += 1
                logger.info("Annonce e-mail rejetée trajet [%s] (%s) : %s", item.source, commute_ev.reject_reason, item.title)
            return True

        for chk in verdict.needs_check:
            if chk not in item.needs_check:
                item.needs_check.append(chk)

        if report.discord_sent >= cards_budget:
            return False

        return self._deliver_analyzed_item(item, report)

    def _deliver_analyzed_item(self, item: AnalyzedListing, report: CycleReport) -> bool:
        similar = self.storage.find_similar_listing(item.price, item.surface, item.zipcode)
        if similar:
            prev_source, prev_url = similar
            if prev_source != item.source:
                item.duplicate_hint = f"{prev_source} ({prev_url})"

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

        self.storage.save_listing(
            item,
            discord_channel=channel_used,
            status="posted" if channel_used else "filtered_score",
        )
        return True
