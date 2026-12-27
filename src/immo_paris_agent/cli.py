from __future__ import annotations

import argparse
import logging
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from .analyzer import ListingAnalyzer
from .commute import CommuteCalculator, commute_status
from .config import load_config
from .costs import render_cost_report_html
from .discord import DiscordNotifier
from .models import AnalyzedListing, Listing
from .pipeline import AgentPipeline
from .sources import get_source_adapter, list_registered_sources
from .sources.gmail_imap import GmailIMAPSource
from .sources.jinka_api import JinkaAPISource
from .sources.leboncoin_api import LeboncoinAPISource
from .storage import Storage, _parse_iso


def _configure_console_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _setup_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def cmd_init(args: argparse.Namespace) -> int:
    root = Path(args.config).resolve().parent
    example_cfg = root / "config.example.toml"
    target_cfg = Path(args.config).resolve()
    example_env = root / ".env.example"
    target_env = root / ".env"

    if not target_cfg.exists() and example_cfg.exists():
        shutil.copyfile(example_cfg, target_cfg)
        print(f"Créé : {target_cfg}")
    else:
        print(f"Déjà présent : {target_cfg}")

    if not target_env.exists() and example_env.exists():
        shutil.copyfile(example_env, target_env)
        print(f"Créé : {target_env}")
    else:
        print(f"Déjà présent : {target_env}")

    print("\nProchaines étapes :")
    print("1. Renseigne .env (Discord Webhook, Gmail App Password, IDFM_API_KEY, JINKA_ACCESS_TOKEN)")
    print("2. Adapte tes critères dans config.toml")
    print("3. Teste chaque brique :")
    print("   uv run immo-agent test-discord")
    print("   uv run immo-agent test-gmail")
    print("   uv run immo-agent test-commute")
    print("   uv run immo-agent test-source seloger --include-seen")
    print("   uv run immo-agent test-source leboncoin")
    print("   uv run immo-agent test-source jinka")
    print("4. Marque l'existant comme vu : uv run immo-agent baseline")
    print("5. Lance la veille dans un pane Herdr : uv run immo-agent watch")
    return 0


def cmd_test_discord(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    notifier = DiscordNotifier(cfg)
    sample = AnalyzedListing(
        source="gensdeconfiance",
        title="Test de connexion — 4 pièces lumineux, 3 chambres (Paris 15e)",
        url="https://gensdeconfiance.com/",
        price=2650,
        surface=78.0,
        rooms=4,
        bedrooms=3,
        zipcode="75015",
        neighborhood="Vaugirard",
        real_bedrooms_ok="oui",
        colocation_ok="oui",
        equipments={"washing_machine": "oui", "dishwasher": "oui", "full_kitchen": "oui", "separate_wc": "inconnu"},
        score=9,
        summary="Ceci est un message de test d'immo-paris-agent. Votre salon Discord est bien connecté !",
        pros=["3 vraies chambres indépendantes", "Dans le budget (2 650 € CC)", "Métro à 2 min"],
        red_flags=["Annonce fictive de test"],
        draft_message=(
            "Bonjour,\n"
            "Votre appartement nous plaît beaucoup ! Nous sommes trois en recherche d'une colocation "
            "longue durée avec un dossier complet prêt sur DossierFacile.\n"
            "Serait-il possible de convenir d'une visite ?\nBien cordialement"
        ),
    )
    target = notifier.send_listing(sample, force_primary=True)
    print(f"Message de test envoyé avec succès sur Discord ({target}) !")
    return 0


def cmd_test_gmail(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    source = GmailIMAPSource(cfg.gmail, cfg.secrets)
    emails = source.fetch_recent_emails()
    print(f"Connexion Gmail IMAP OK ! {len(emails)} e-mail(s) récent(s) correspondant aux domaines configurés :")
    for m in emails[:10]:
        print(f"  - [{m.source}] {m.subject} ({len(m.candidate_urls)} lien(s))")
    return 0


def cmd_test_ai(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    analyzer = ListingAnalyzer(cfg)
    sample = Listing(
        site="seloger",
        site_id="TEST001",
        url="https://www.seloger.com/annonces/locations/appartement/paris-15eme-75/test.htm",
        title="Appartement 4 pièces 80 m² Paris 15e — Idéal colocation",
        description=(
            "Quartier Vaugirard, au 3e étage avec ascenseur, appartement meublé de 80 m² comprenant "
            "un grand séjour lumineux et 3 vraies chambres indépendantes de 10, 11 et 12 m². "
            "Cuisine séparée avec plan de travail, plaques 4 feux, four et lave-vaisselle. "
            "Emplacement et arrivée d'eau pour lave-linge. WC séparés de la salle de bain. "
            "Bail meublé 1 an renouvelable. Colocation de 3 personnes acceptée. DPE D. "
            "Loyer : 2 650 € charges comprises."
        ),
        price=2650,
        surface=80.0,
        rooms=4,
        bedrooms=3,
        zipcode="75015",
        city="Paris 15e",
        furnished=True,
    )
    print(f"Test du backend IA '{cfg.ai.backend}' (modèle : {cfg.ai.model})...")
    result = analyzer.analyze_listing(sample)
    print(f"OK ! Score : {result.score}/10 | Chambres : {result.real_bedrooms_ok} | Coloc : {result.colocation_ok}")
    print(f"Équipements : {result.equipments}")
    print(f"Résumé : {result.summary}")
    print(f"Points forts : {result.pros}")
    print(f"Vigilance : {result.red_flags}")
    print(f"\nBrouillon généré :\n{result.draft_message}")
    return 0


def cmd_baseline(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    storage = Storage(cfg.db_path)
    if cfg.gmail.enabled:
        source = GmailIMAPSource(cfg.gmail, cfg.secrets)
        headers = source.fetch_all_matching_headers()
        added = storage.mark_emails_seen_bulk(headers)
        storage.record_source_run("gmail")
        storage.record_source_run("seloger")
        print(
            f"Baseline Gmail ({cfg.gmail.mailbox}) : {len(headers)} e-mail(s) trouvés "
            f"({added} nouvellement marqués comme vus, sans analyse ni envoi Discord)."
        )

    if cfg.leboncoin_api.enabled and cfg.leboncoin_api.search_urls:
        ready, reason = storage.is_source_ready("leboncoin", max(600, cfg.leboncoin_api.min_interval_seconds))
        if not ready:
            print(
                f"ATTENTION : Baseline Leboncoin ignoré ({reason}). "
                "Relance `baseline` après ce délai pour marquer l'existant Leboncoin."
            )
        else:
            lbc_src = LeboncoinAPISource(cfg.leboncoin_api)
            batch = lbc_src.fetch(storage, include_seen=True)
            for ev in batch.events:
                storage.record_source_event(ev)
                if ev.kind != "ok":
                    print(f"[Leboncoin {ev.kind}] {ev.message}")
            added_lbc = sum(
                1 for item in batch.listings if storage.save_raw_listing(item, status="baseline")
            )
            print(
                f"Baseline Leboncoin : {len(batch.listings)} annonce(s) récupérées "
                f"({added_lbc} marquées en baseline, 0 envoi Discord)."
            )

    if cfg.jinka_api.enabled:
        ready, reason = storage.is_source_ready("jinka", max(300, cfg.jinka_api.min_interval_seconds))
        if not ready:
            print(
                f"ATTENTION : Baseline Jinka ignoré ({reason}). "
                "Relance `baseline` après ce délai pour marquer l'existant Jinka."
            )
        else:
            jinka_src = JinkaAPISource(cfg.jinka_api, cfg.secrets)
            j_batch = jinka_src.fetch(storage, include_seen=True)
            for ev in j_batch.events:
                storage.record_source_event(ev)
                if ev.kind != "ok":
                    print(f"[Jinka {ev.kind}] {ev.message}")
            added_jinka = sum(
                1 for item in j_batch.listings if storage.save_raw_listing(item, status="baseline")
            )
            print(
                f"Baseline Jinka : {len(j_batch.listings)} annonce(s) récupérées "
                f"({added_jinka} marquées en baseline, 0 envoi Discord)."
            )
    return 0


def cmd_once(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    pipeline = AgentPipeline(cfg)
    report = pipeline.run_once()
    print(
        f"Cycle terminé — e-mails: {report.emails_fetched}, direct: {report.direct_listings_fetched}, "
        f"analysées: {report.listings_analyzed}, nouvelles: {report.listings_new}, "
        f"envoyées Discord: {report.discord_sent}, erreurs: {report.errors}"
    )
    return 0 if report.errors == 0 else 1


def cmd_watch(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    pipeline = AgentPipeline(cfg)
    interval = max(30, cfg.polling.interval_seconds)
    logging.info(
        "Démarrage de la veille immo-paris-agent (intervalle: %ds, backend IA: %s / %s). Ctrl+C pour arrêter.",
        interval,
        cfg.ai.backend,
        cfg.ai.model,
    )
    try:
        while True:
            report = pipeline.run_once()
            logging.info(
                "Cycle OK — mails: %d | nouvelles: %d | Discord: %d | erreurs: %d",
                report.emails_fetched,
                report.listings_new,
                report.discord_sent,
                report.errors,
            )
            time.sleep(interval)
    except KeyboardInterrupt:
        logging.info("Arrêt propre demandé (Ctrl+C).")
        return 0


def cmd_test_commute(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    calc = CommuteCalculator(cfg)
    provider = calc.active_provider()
    if not provider:
        print(
            "Aucun provider de trajet actif. Renseigne GOOGLE_MAPS_API_KEY (Google Routes API) "
            "ou IDFM_API_KEY (PRIM Île-de-France Mobilités, gratuit sans CB) dans .env."
        )
        return 1
    origin = args.origin
    print(f"Calcul des trajets depuis '{origin}' via '{provider}' (départ {cfg.commute.departure_hour:02d}h{cfg.commute.departure_minute:02d})...")
    commutes = calc.compute_for_origin(origin)
    if not commutes:
        print("Aucun itinéraire trouvé.")
        return 1
    for c in commutes:
        limit, reject = cfg.commute.thresholds(c.destination_name)
        state = commute_status(c, cfg)
        if state == "TROP_LOIN":
            status = f"REJET (> {reject} min)"
        elif state == "LIMITE":
            status = f"LIMITE ({limit}-{reject} min)"
        else:
            status = "OK"
        via = f" ({' -> '.join(c.lines)})" if c.lines else ""
        print(f"  - {c.destination_name} : {c.duration_minutes} min{via} [{status}]")
    return 0


def cmd_test_source(args: argparse.Namespace) -> int:
    """Interroge un adaptateur enregistré sans écrire d'annonces ni appeler l'IA (met à jour last_run)."""
    cfg = load_config(args.config)
    storage = Storage(cfg.db_path)
    adapter = get_source_adapter(args.name, cfg)
    batch = adapter.fetch(storage, include_seen=args.include_seen)
    if batch.events or batch.listings:
        storage.record_source_run(adapter.name)
    for ev in batch.events:
        if ev.kind in ("blocked", "auth_expired", "error"):
            storage.record_source_event(ev)
        print(f"[événement {ev.source}] {ev.kind} : {ev.message or 'OK'} (items={ev.items_count})")

    raw_keys = getattr(adapter, "last_raw_sample_keys", None)
    if raw_keys:
        print(f"Clés brutes de la 1re annonce (valeurs masquées) : {raw_keys}")

    limit = max(1, args.limit)
    print(f"\nSource '{adapter.name}' : {len(batch.listings)} annonce(s) normalisée(s) (affichage max {limit}) :")
    for item in batch.listings[:limit]:
        origin = f" via {item.source_label}" if item.source_label else ""
        print(
            f"  - [{item.site}:{item.site_id or '?'}]{origin} {item.title} | "
            f"{item.price}€ | {item.surface}m² | {item.rooms}p / {item.bedrooms}ch | "
            f"{item.zipcode or ''} {item.city or ''} | {item.url}"
        )
    return 0


def cmd_forget_rejected(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    storage = Storage(cfg.db_path)
    deleted = storage.forget_rejected()
    print(f"{deleted} annonce(s) rejetée(s) supprimée(s) de la base (les annonces postées/baseline sont conservées).")
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    storage = Storage(cfg.db_path)
    stats = storage.get_stats()
    print("=== Statistiques globales (SQLite) ===")
    for k, v in stats.items():
        print(f"  - {k}: {v}")

    states = storage.get_all_source_states()
    counts_24h = storage.get_source_listing_counts_24h()
    print("\n=== État par source ===")
    if not states and not counts_24h:
        print("  (aucune activité enregistrée pour l'instant)")
    else:
        all_sources = sorted({s["source"] for s in states} | set(counts_24h.keys()))
        state_map = {s["source"]: s for s in states}
        for src in all_sources:
            st = state_map.get(src, {})
            c24 = counts_24h.get(src, {})
            total_24 = sum(c24.values())
            err = int(st.get("consecutive_errors") or 0)
            status = "OK" if err == 0 else f"ERREUR ({err}x : {st.get('last_error') or ''})"
            cd_dt = _parse_iso(st.get("cooldown_until"))
            if cd_dt and cd_dt > datetime.now(timezone.utc):
                status += f" [pause jusqu'à {st['cooldown_until']}]"
            print(
                f"  - {src}: {status} | dernier passage={st.get('last_run_at') or '-'} "
                f"| dernier élément={st.get('last_item_at') or '-'} | 24h={total_24} ({c24 or '0'})"
            )

    daily = storage.get_daily_counters()
    print("\n=== Compteurs du jour (UTC) ===")
    if not daily:
        print("  (aucun compteur aujourd'hui)")
    else:
        for k, v in daily.items():
            print(f"  - {k}: {v}")

    reasons = storage.get_rejection_reasons()
    if reasons:
        print("\n=== Rejets par raison (total) ===")
        for r, cnt in reasons.items():
            print(f"  - {r}: {cnt}")

    c_today = storage.get_ai_cost_summary(days=1)
    c_week = storage.get_ai_cost_summary(days=7)
    c_total = storage.get_ai_cost_summary(days=None)
    print("\n=== Coûts IA estimés (1 crédit = 0,01 $) ===")
    print(
        f"  - 24 h  : {c_today['ai_credits']:.2f} cr (${c_today['cost_usd']:.4f}) "
        f"| {c_today['calls']} appel(s), {c_today['listings']} annonce(s)"
    )
    print(
        f"  - 7 j   : {c_week['ai_credits']:.2f} cr (${c_week['cost_usd']:.4f}) "
        f"| {c_week['calls']} appel(s), {c_week['listings']} annonce(s)"
    )
    print(
        f"  - Total : {c_total['ai_credits']:.2f} cr (${c_total['cost_usd']:.4f}) "
        f"| {c_total['calls']} appel(s), {c_total['listings']} annonce(s)"
    )
    return 0


def cmd_cost_report(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    storage = Storage(cfg.db_path)
    out = Path(args.output)
    if not out.is_absolute():
        out = cfg.base_dir / out
    written = render_cost_report_html(storage, out)
    print(f"Rapport des coûts IA généré : {written}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="immo-agent",
        description="Agent IA de veille immobilière à Paris (SeLoger, Jinka, Gens de Confiance, Leboncoin) -> Discord.",
    )
    parser.add_argument("-c", "--config", default="config.toml", help="Chemin vers config.toml (défaut: config.toml)")
    parser.add_argument("-v", "--verbose", action="store_true", help="Active les logs détaillés")

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="Crée config.toml et .env depuis les exemples")
    sub.add_parser("baseline", help="Marque l'existant comme vu sans analyse ni envoi Discord")
    sub.add_parser("watch", help="Lance la surveillance en continu (idéal dans un pane Herdr)")
    sub.add_parser("once", help="Exécute un seul cycle puis s'arrête")
    sub.add_parser("test-discord", help="Envoie une fausse annonce de test sur Discord")
    sub.add_parser("test-gmail", help="Vérifie la connexion IMAP Gmail et liste les alertes récentes")
    sub.add_parser("test-ai", help="Teste l'analyse IA sur une annonce de colocation fictive")
    ts_p = sub.add_parser("test-source", help="Teste un adaptateur de source sans écrire d'annonce ni appeler l'IA")
    ts_p.add_argument("name", help=f"Nom de la source ({', '.join(list_registered_sources()) or 'seloger|leboncoin|jinka'})")
    ts_p.add_argument("--include-seen", action="store_true", help="Inclut les mails/annonces déjà vus")
    ts_p.add_argument("--limit", type=int, default=5, help="Nombre max d'annonces affichées (défaut: 5)")
    sub.add_parser("forget-rejected", help="Purge les annonces rejetées (utile après un changement de critères)")
    commute_p = sub.add_parser("test-commute", help="Teste le calcul de temps de trajet (Google Routes ou IDFM)")
    commute_p.add_argument(
        "--origin",
        default="Pernety, 75014 Paris, France",
        help="Adresse ou quartier de départ pour le test",
    )
    sub.add_parser("stats", help="Affiche les statistiques, l'état par source et les coûts IA")
    cr_p = sub.add_parser("cost-report", help="Génère un rapport HTML autonome des coûts IA (docs/couts-ia.html)")
    cr_p.add_argument("-o", "--output", default="docs/couts-ia.html", help="Chemin du rapport HTML (défaut: docs/couts-ia.html)")
    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_console_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_logging(args.verbose)

    handlers = {
        "init": cmd_init,
        "baseline": cmd_baseline,
        "watch": cmd_watch,
        "once": cmd_once,
        "test-discord": cmd_test_discord,
        "test-gmail": cmd_test_gmail,
        "test-ai": cmd_test_ai,
        "test-source": cmd_test_source,
        "forget-rejected": cmd_forget_rejected,
        "test-commute": cmd_test_commute,
        "stats": cmd_stats,
        "cost-report": cmd_cost_report,
    }
    try:
        return handlers[args.command](args)
    except Exception as exc:
        logging.error("%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
