from __future__ import annotations

import logging
from dataclasses import dataclass

from datetime import datetime, timezone

from .analyzer import ListingAnalyzer
from .commute import CommuteCalculator, CommuteEvaluation
from .config import AppConfig
from .costs import render_cost_report_html
from .discord import DiscordNotifier
from .health import evaluate_health_alerts
from .models import AnalyzedListing, Listing, SourceEvent
from .rules import evaluate_hard_rules
from .sources.gmail_imap import GmailIMAPSource
from .sources.jinka_api import JinkaAPISource
from .sources.leboncoin_api import LeboncoinAPISource
from .sources.seloger_mail import (
    ResolutionCapReached,
    SeLogerResolver,
    block_to_listing,
    is_seloger_sender,
    parse_seloger_email,
)
from .storage import Storage, listing_canonical_id

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class CycleReport:
    emails_fetched: int = 0
    direct_listings_fetched: int = 0
    listings_analyzed: int = 0
    listings_new: int = 0
    listings_rejected: int = 0
    listings_abandoned: int = 0
    seloger_resolutions: int = 0
    seloger_forbidden_urls: int = 0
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
        self.seloger_resolver = SeLogerResolver(
            max_resolutions=cfg.gmail.seloger_max_resolutions_per_run,
            delay_seconds=cfg.gmail.seloger_resolve_delay_seconds,
        )
        self.jinka = JinkaAPISource(cfg.jinka_api, cfg.secrets)
        self.leboncoin = LeboncoinAPISource(cfg.leboncoin_api)

        if self.cfg.commute.enabled and not self.commute.active_provider():
            logger.warning(
                "Aucun fournisseur de trajet actif (IDFM_API_KEY / GOOGLE_MAPS_API_KEY manquant) : "
                "les annonces seront marquées 'à vérifier' sans filtrage de trajet."
            )

    def _persist_ai_usage(self) -> None:
        records = self.analyzer.last_usage_records
        if not records:
            return
        for rec in records:
            self.storage.record_ai_usage(
                backend=rec.backend,
                model=rec.model,
                context=rec.context,
                listings_count=rec.listings_count,
                input_tokens=rec.input_tokens,
                output_tokens=rec.output_tokens,
                reasoning_tokens=rec.reasoning_tokens,
                cache_read_tokens=rec.cache_read_tokens,
                cache_write_tokens=rec.cache_write_tokens,
                cost_usd=rec.cost_usd,
                ai_credits=rec.ai_credits,
            )
        try:
            render_cost_report_html(self.storage, self.cfg.base_dir / "docs" / "couts-ia.html")
        except Exception as exc:
            logger.warning("Impossible de régénérer docs/couts-ia.html : %s", exc)

    def run_once(self) -> CycleReport:
        report = CycleReport()
        cards_budget = max(1, self.cfg.polling.max_cards_per_cycle)

        # 1. Alertes Gmail : SeLoger via adaptateur structuré, autres via chemin IA de secours
        if self.cfg.gmail.enabled:
            self.seloger_resolver.reset_cycle_counters()
            try:
                lookback = self.storage.gmail_lookback_days(self.cfg.gmail.lookback_days)
                emails = self.gmail.fetch_recent_emails(
                    already_seen_check=self.storage.is_email_seen,
                    lookback_days=lookback,
                )
                report.emails_fetched = len(emails)
                processed_uids: list[str] = []
                seloger_new_items = 0
                seloger_had_parse_fail = False

                for mail in emails:
                    if report.discord_sent >= cards_budget:
                        logger.info("Plafond de %d cartes par cycle atteint : reliquat repris au cycle suivant.", cards_budget)
                        break

                    if is_seloger_sender(mail.sender):
                        all_ok, n_new, parse_failed = self._process_seloger_email(mail, report, cards_budget)
                        seloger_new_items += n_new
                        if parse_failed:
                            seloger_had_parse_fail = True
                        if all_ok:
                            self.storage.mark_email_seen(mail.message_id, "seloger", mail.sender, mail.subject)
                            processed_uids.append(mail.uid)
                        continue

                    logger.info("Nouvel e-mail [%s] : %s", mail.source, mail.subject)
                    analyzed = self.analyzer.analyze_email(mail)
                    self._persist_ai_usage()
                    report.ai_calls += self.analyzer.last_ai_calls
                    if self.analyzer.last_ai_calls:
                        self.storage.increment_counter("ai_calls", self.analyzer.last_ai_calls)
                    report.listings_analyzed += len(analyzed)

                    all_ok = True
                    for item in analyzed:
                        if not self._process_fallback_analyzed_item(item, report, cards_budget):
                            all_ok = False

                    if all_ok:
                        self.storage.mark_email_seen(mail.message_id, mail.source, mail.sender, mail.subject)
                        processed_uids.append(mail.uid)
                        if mail.source != "autre":
                            self.storage.record_source_event(
                                SourceEvent(source=mail.source, kind="ok", items_count=len(analyzed))
                            )
                    else:
                        logger.warning(
                            "E-mail '%s' non marqué comme traité suite à un échec Discord (sera retenté).",
                            mail.subject,
                        )

                if processed_uids and self.cfg.gmail.mark_as_read:
                    self.gmail.mark_as_read(processed_uids)
                report.seloger_resolutions += self.seloger_resolver.resolutions_done
                report.seloger_forbidden_urls += self.seloger_resolver.forbidden_url_hits
                self.storage.record_source_event(
                    SourceEvent(source="gmail", kind="ok", items_count=len(emails))
                )
                if not seloger_had_parse_fail:
                    # Enregistre au moins first_seen_at / last_run pour que la surveillance de silence SeLoger soit active dès le 1er cycle
                    if seloger_new_items > 0:
                        self.storage.record_source_event(
                            SourceEvent(source="seloger", kind="ok", items_count=seloger_new_items)
                        )
                    else:
                        self.storage.record_source_run("seloger")
                if self.seloger_resolver.resolutions_done:
                    self.storage.increment_counter("seloger_resolutions", self.seloger_resolver.resolutions_done)
                if self.seloger_resolver.forbidden_url_hits:
                    self.storage.increment_counter("seloger_forbidden_urls", self.seloger_resolver.forbidden_url_hits)
            except Exception as exc:
                report.errors += 1
                logger.error("Erreur source Gmail IMAP : %s", exc)
                self.storage.increment_counter("errors:gmail")
                self.storage.record_source_event(
                    SourceEvent(source="gmail", kind="error", message=str(exc))
                )

        # 2. Sources structurées directes (Jinka API, Leboncoin API)
        structured_queue: list[Listing] = []
        if self.cfg.jinka_api.enabled:
            try:
                jinka_batch = self.jinka.fetch(self.storage)
                for ev in jinka_batch.events:
                    self.storage.record_source_event(ev)
                    for k, v in ev.counters.items():
                        self.storage.increment_counter(k, v)
                    if ev.kind in ("error", "blocked", "auth_expired"):
                        report.errors += 1
                        self.storage.increment_counter(f"errors:{ev.source}")
                report.direct_listings_fetched += len(jinka_batch.listings)
                structured_queue.extend(jinka_batch.listings)
            except Exception as exc:
                report.errors += 1
                logger.error("Erreur source Jinka API : %s", exc)
                self.storage.increment_counter("errors:jinka")
                self.storage.record_source_event(
                    SourceEvent(source="jinka", kind="error", message=str(exc))
                )

        if self.cfg.leboncoin_api.enabled:
            try:
                lbc_batch = self.leboncoin.fetch(self.storage)
                for ev in lbc_batch.events:
                    self.storage.record_source_event(ev)
                    for k, v in ev.counters.items():
                        self.storage.increment_counter(k, v)
                    if ev.kind in ("error", "blocked"):
                        report.errors += 1
                        self.storage.increment_counter(f"errors:{ev.source}")
                report.direct_listings_fetched += len(lbc_batch.listings)
                structured_queue.extend(lbc_batch.listings)
            except Exception as exc:
                report.errors += 1
                logger.error("Erreur source Leboncoin API : %s", exc)
                self.storage.increment_counter("errors:leboncoin")
                self.storage.record_source_event(
                    SourceEvent(source="leboncoin", kind="error", message=str(exc))
                )

        if structured_queue:
            self.process_structured_listings(structured_queue, report, cards_budget=cards_budget)

        # 3. Surveillance de santé (silences diurnes, blocages, jeton Jinka expiré)
        alert_now = datetime.now(timezone.utc)
        for src_name, alert_msg in evaluate_health_alerts(self.cfg, self.storage, now=alert_now):
            try:
                self.discord.send_alert(alert_msg)
                self.storage.set_source_alert_state(src_name, active=True, alerted_at=alert_now)
                self.storage.increment_counter(f"health_alerts:{src_name}")
            except Exception as exc:
                logger.error("Impossible d'envoyer l'alerte santé [%s] sur Discord : %s", src_name, exc)

        return report

    def _process_seloger_email(self, mail, report: CycleReport, cards_budget: int) -> tuple[bool, int, bool]:
        """Parse et résout un e-mail SeLoger. Retourne `(email_complet, nb_nouveaux_blocs, parse_failed)`."""
        parsed = parse_seloger_email(mail, self.cfg.gmail.seloger_ignore_subject_patterns)
        if parsed.is_newsletter:
            logger.info("Newsletter SeLoger ignorée : %s", mail.subject)
            return True, 0, False

        if parsed.parse_failed:
            logger.warning("Parseur SeLoger : 0 bloc trouvé sur '%s' — repli sur le chemin IA.", mail.subject)
            self.storage.record_source_event(
                SourceEvent(source="seloger", kind="parse_failed", message=mail.subject)
            )
            analyzed = self.analyzer.analyze_email(mail)
            self._persist_ai_usage()
            report.ai_calls += self.analyzer.last_ai_calls
            if self.analyzer.last_ai_calls:
                self.storage.increment_counter("ai_calls", self.analyzer.last_ai_calls)
            report.listings_analyzed += len(analyzed)
            all_ok = True
            for item in analyzed:
                if not self._process_fallback_analyzed_item(item, report, cards_budget):
                    all_ok = False
            return all_ok, len(analyzed), True

        resolved_listings: list[Listing] = []
        has_pending = False
        for block in parsed.blocks:
            if self.storage.is_resolution_abandoned(block.tracking_hash):
                continue
            try:
                resolved = self.seloger_resolver.resolve(block, storage=self.storage)
            except ResolutionCapReached:
                # Plafond atteint : reporté au cycle suivant SANS compter comme un échec
                has_pending = True
                continue

            if resolved is None:
                attempts, abandoned = self.storage.record_resolution_failure(
                    block.tracking_hash, mail.message_id, max_attempts=3
                )
                if abandoned:
                    report.listings_abandoned += 1
                    self.storage.increment_counter("abandoned_unresolved")
                    logger.warning(
                        "Lien SeLoger abandonné après %d essais (hash=%s) : %s",
                        attempts,
                        block.tracking_hash,
                        block.title,
                    )
                    self.storage.save_raw_listing(
                        Listing(
                            site="seloger",
                            site_id=f"unresolved-{block.tracking_hash}",
                            url="",
                            title=block.title,
                            price=block.price,
                            surface=block.surface,
                            rooms=block.rooms,
                            zipcode=block.zipcode,
                        ),
                        status="abandoned_unresolved",
                        reason="resolution_lien_echouee_3_essais",
                    )
                else:
                    has_pending = True
                    logger.info(
                        "Lien SeLoger non résolu (essai %d/3, hash=%s) — sera retenté au cycle suivant.",
                        attempts,
                        block.tracking_hash,
                    )
                continue

            clean_url, site_id = resolved
            resolved_listings.append(block_to_listing(block, clean_url, site_id, published_at=mail.date))

        all_delivered = True
        new_count = 0
        if resolved_listings:
            before_errors = report.errors
            before_seen = report.listings_new + report.listings_rejected
            done_ids = set(self.process_structured_listings(resolved_listings, report, cards_budget=cards_budget))
            new_count = (report.listings_new + report.listings_rejected) - before_seen
            expected_ids = {f"seloger:{it.site_id}" for it in resolved_listings if it.site_id}
            if report.errors > before_errors or not expected_ids.issubset(done_ids):
                all_delivered = False

        return (not has_pending and all_delivered), new_count, False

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
        seen_in_batch: set[str] = set()

        for raw in listings:
            cid = listing_canonical_id(raw.url, raw.site, raw.title, raw.price, site_id=raw.site_id)
            if cid in seen_in_batch or self.storage.is_listing_seen(
                raw.url, raw.site, raw.title, raw.price, site_id=raw.site_id
            ):
                if raw.site_id:
                    processed_ids.append(f"{raw.site}:{raw.site_id}")
                continue
            seen_in_batch.add(cid)
            # Un « 0 » de portail veut dire « non renseigné » (sauf 0 chambre pour un studio)
            raw.surface = raw.surface or None
            raw.rooms = raw.rooms or None
            if not raw.bedrooms and raw.rooms != 1:
                raw.bedrooms = None

            verdict = evaluate_hard_rules(
                price=raw.price,
                surface=raw.surface,
                rooms=raw.rooms,
                bedrooms=raw.bedrooms,
                zipcode=raw.zipcode,
                cfg=self.cfg.search,
                text=f"{raw.title}\n{raw.description}",
            )
            if not verdict.accepted:
                if self.storage.save_raw_listing(raw, status="rejected", reason=verdict.reject_reason):
                    report.listings_rejected += 1
                    reason_key = (verdict.reject_reason or "autre").split(" ", 1)[0]
                    self.storage.increment_counter(f"seen:{raw.site}")
                    self.storage.increment_counter(f"rejected:{reason_key}")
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
                    self.storage.increment_counter(f"seen:{raw.site}")
                    self.storage.increment_counter("rejected:trajet_trop_long")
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
        self._persist_ai_usage()
        report.ai_calls += self.analyzer.last_ai_calls
        if self.analyzer.last_ai_calls:
            self.storage.increment_counter("ai_calls", self.analyzer.last_ai_calls)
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
                reason_key = (verdict.reject_reason or "autre").split(" ", 1)[0]
                self.storage.increment_counter(f"seen:{item.source}")
                self.storage.increment_counter(f"rejected:{reason_key}")
                logger.info("Annonce e-mail rejetée [%s] (%s) : %s", item.source, verdict.reject_reason, item.title)
            return True

        commute_ev = self.commute.enrich_listing(item)
        if commute_ev.rejected:
            if self.storage.save_listing(item, status="rejected", reason=commute_ev.reject_reason):
                report.listings_rejected += 1
                self.storage.increment_counter(f"seen:{item.source}")
                self.storage.increment_counter("rejected:trajet_trop_long")
                logger.info("Annonce e-mail rejetée trajet [%s] (%s) : %s", item.source, commute_ev.reject_reason, item.title)
            return True

        for chk in verdict.needs_check:
            if chk not in item.needs_check:
                item.needs_check.append(chk)

        if report.discord_sent >= cards_budget:
            return False

        return self._deliver_analyzed_item(item, report)

    def _deliver_analyzed_item(self, item: AnalyzedListing, report: CycleReport) -> bool:
        if self.cfg.search.colocation_required and item.colocation_ok == "non":
            item.score = min(item.score, 2)  # refus vu par l'IA : jamais posté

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
        self.storage.increment_counter(f"seen:{item.source}")
        if channel_used:
            self.storage.increment_counter(f"posted:{item.source}")
        return True
