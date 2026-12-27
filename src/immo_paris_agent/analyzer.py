from __future__ import annotations

import json
import logging
import re
import subprocess
import uuid
from typing import Any

import httpx

from .config import AppConfig
from .costs import AIUsageRecord, build_usage_record
from .models import AnalyzedListing, Listing, RawEmail

logger = logging.getLogger(__name__)

_PRICE_RE = re.compile(r"(\d[\d\s\u202f\xa0]{2,5})\s*€")
_SURFACE_RE = re.compile(r"(\d{2,3}(?:[.,]\d)?)\s*m[²2]", re.IGNORECASE)
_ZIP_RE = re.compile(r"\b(75\d{3}|92\d{3}|93\d{3}|94\d{3})\b")


_EQUIPMENT_BONUS = {"washing_machine": 2, "dishwasher": 1, "full_kitchen": 1, "separate_wc": 1}
_MAX_EQUIPMENT_BONUS = 3
_NO_WASHER_MAX_SCORE = 2  # sous le seuil du salon secondaire : non posté

_EQUIPMENT_SCHEMA = (
    '      "equipments": {"washing_machine": "oui | branchement | non | inconnu", '
    '"dishwasher": "oui | non | inconnu", "full_kitchen": "oui | non | inconnu", '
    '"separate_wc": "oui | non | inconnu"},\n'
)
_EQUIPMENT_RULES = (
    "ÉQUIPEMENTS (champ `equipments`) : remplis-le uniquement d'après le texte de l'annonce, "
    "`inconnu` si elle n'en parle pas.\n"
    "- washing_machine : `oui` = machine présente ; `branchement` = emplacement ou arrivée d'eau seulement ; "
    "`non` = UNIQUEMENT si l'annonce dit qu'on ne peut pas en installer une.\n"
    "- full_kitchen : `oui` = plan de travail, au moins 2 plaques et un four.\n"
    "- separate_wc : `oui` = toilettes dans une pièce séparée de la salle de bain.\n"
    "Ne tiens PAS compte des équipements dans `score` : le bonus est ajouté ensuite par le programme.\n"
)


def _normalize_equipments(val: Any) -> dict[str, str]:
    raw = val if isinstance(val, dict) else {}
    out: dict[str, str] = {}
    for key in _EQUIPMENT_BONUS:
        v = str(raw.get(key) or "").strip().lower()
        allowed = {"oui", "non", "branchement"} if key == "washing_machine" else {"oui", "non"}
        out[key] = v if v in allowed else "inconnu"
    return out


def apply_equipment_score(score: int, equipments: dict[str, str]) -> int:
    """Ajoute le bonus d'équipement (plafonné) ; un lave-linge impossible écarte l'annonce."""
    bonus = sum(points for key, points in _EQUIPMENT_BONUS.items() if equipments.get(key) == "oui")
    score = min(10, score + min(bonus, _MAX_EQUIPMENT_BONUS))
    if equipments.get("washing_machine") == "non":
        score = min(score, _NO_WASHER_MAX_SCORE)
    return score


def _build_criteria_block(cfg: AppConfig) -> str:
    s = cfg.search
    a = cfg.applicants
    areas = ", ".join(s.target_areas) if s.target_areas else s.city
    surface_line = f"{s.surface_min} m²" if s.surface_min > 0 else "aucune surface minimum"
    rooms_line = f"de {s.min_rooms or '?'} à {s.max_rooms or '?'}" if (s.min_rooms or s.max_rooms) else "libre"
    bedrooms_line = f"au moins {s.min_bedrooms}" + (f", au plus {s.max_bedrooms}" if s.max_bedrooms else "")
    comfort_line = f", idéalement {s.budget_comfort} € ou moins (note plus haute)" if s.budget_comfort else ""
    commute_block = ""
    if cfg.commute.destinations:
        lines = []
        for d in cfg.commute.destinations:
            limit, reject = cfg.commute.thresholds(d.name)
            lines.append(f"  * {d.name} ({d.address}) : confortable {limit} min, maximum {reject} min")
        commute_block = "- Trajets en transports en commun :\n" + "\n".join(lines) + "\n"
    applicants_block = (
        "PROFIL DES CANDIDATS : non renseigné pour l'instant -> laisse `draft_message` vide (\"\").\n"
        if a.has_placeholders
        else (
            f"PROFIL DES CANDIDATS (pour le message de candidature) :\n"
            f"- Prénoms : {a.names}\n"
            f"- Situation : {a.situation}\n"
            f"- Revenus : {a.combined_income}\n"
            f"- Garants : {a.guarantors}\n"
            f"- Date d'entrée : {a.move_in_date}\n"
            f"- Lien DossierFacile : {a.dossier_facile_url or '(non fourni)'}\n"
        )
    )
    return (
        f"CRITÈRES DE RECHERCHE :\n"
        f"- Zone principale : {s.city} ({'Paris intra-muros uniquement (75)' if s.paris_only else 'Paris et banlieue'})\n"
        f"- Secteurs préférés : {areas}\n"
        f"- Colocataires : {s.roommates}\n"
        f"- Budget total (CC) : entre {s.budget_min} € et {s.budget_max} €/mois{comfort_line}\n"
        f"- Surface minimum : {surface_line}\n"
        f"- Pièces : {rooms_line}\n"
        f"- Vraies chambres indépendantes : {bedrooms_line}\n"
        f"- Meublé : {s.furnished}\n"
        f"- Longue durée uniquement : {'oui' if s.long_term_only else 'non'}\n"
        f"- Colocation de {s.roommates} personnes requise : {'oui' if s.colocation_required else 'non'}\n"
        f"{commute_block}"
        f"- Préférences supplémentaires :\n{s.extra_preferences.strip() or '(aucune)'}\n\n"
        "BARÈME :\n"
        "- Une information absente ou une description courte ou tronquée NE BAISSE PAS la note sous 5 : "
        "signale seulement ce qui manque dans `red_flags`.\n"
        "- Note 0 à 2 UNIQUEMENT si l'annonce le dit explicitement : colocation refusée, pas assez de vraies "
        "chambres (enfilade, séjour compté comme chambre), une seule chambre à louer, ou bail court.\n"
        "- `colocation_ok` vaut `non` uniquement si l'annonce refuse explicitement la colocation.\n\n"
        f"{applicants_block}"
    )


def _build_email_prompt(cfg: AppConfig, mail: RawEmail) -> str:
    urls_text = "\n".join(f"- {u}" for u in mail.candidate_urls) or "(aucune URL extraite)"
    draft_rule = (
        '- Laisse `draft_message` à "" (les infos candidats ne sont pas encore renseignées).'
        if cfg.applicants.has_placeholders
        else (
            "- Rédige un `draft_message` court (4 à 6 lignes) en français prêt à envoyer. "
            + (
                "Ton chaleureux et humain (Gens de Confiance)."
                if mail.source == "gensdeconfiance"
                else "Ton clair, concis et rassurant pour une agence ou un propriétaire parisien."
            )
        )
    )
    return (
        "Tu es un assistant expert de la recherche locative à Paris.\n"
        "Analyse cet e-mail d'alerte immobilière et extrais TOUTES les annonces de logement qu'il contient.\n"
        "Si l'e-mail n'est PAS une annonce de logement (newsletter promo, confirmation de compte), "
        'renvoie {"listings": []}.\n\n'
        f"{_build_criteria_block(cfg)}\n"
        "CONSIGNES D'ANALYSE :\n"
        f"- Vérifie qu'il y a au moins {cfg.search.min_bedrooms} VRAIES chambres indépendantes "
        "(méfie-toi des doubles séjours sans porte, chambres en enfilade, ou location d'une seule chambre "
        "en coloc existante).\n"
        "- Donne un score entier de 0 à 10.\n"
        f"{draft_rule}\n"
        "- Choisis la meilleure URL d'annonce parmi les URLs candidates fournies (ne l'invente jamais).\n\n"
        f"{_EQUIPMENT_RULES}\n"
        "RÉPONDS UNIQUEMENT avec un objet JSON valide (sans texte autour) :\n"
        "{\n"
        '  "listings": [\n'
        "    {\n"
        '      "title": "string",\n'
        '      "url": "string",\n'
        '      "price": 2100,\n'
        '      "surface": 58.0,\n'
        '      "rooms": null,\n'
        '      "bedrooms": null,\n'
        '      "zipcode": "75011",\n'
        '      "neighborhood": "Oberkampf / Parmentier",\n'
        '      "real_bedrooms_ok": "oui | non | a_verifier | inconnu",\n'
        '      "colocation_ok": "oui | non | a_verifier | inconnu",\n'
        f"{_EQUIPMENT_SCHEMA}"
        '      "score": 8,\n'
        '      "summary": "Résumé concis en 1-2 phrases.",\n'
        '      "pros": ["point fort 1"],\n'
        '      "red_flags": ["point de vigilance"],\n'
        '      "draft_message": ""\n'
        "    }\n"
        "  ]\n"
        "}\n\n"
        f"--- E-MAIL D'ALERTE ({mail.source}) ---\n"
        f"Expéditeur : {mail.sender}\n"
        f"Objet : {mail.subject}\n"
        f"Date : {mail.date}\n\n"
        f"URLs candidates :\n{urls_text}\n\n"
        f"Contenu :\n{mail.text_body}\n"
    )


def _build_batch_scoring_prompt(cfg: AppConfig, listings: list[Listing]) -> str:
    draft_rule = (
        '- Laisse `draft_message` à "" pour chaque annonce (profil candidats non renseigné).'
        if cfg.applicants.has_placeholders
        else "- Rédige un `draft_message` court (4 à 6 lignes) en français adapté au site et à l'annonce."
    )
    items_payload = [
        {
            "index": idx,
            "site": item.site,
            "source_label": item.source_label,
            "title": item.title,
            "price": item.price,
            "surface": item.surface,
            "rooms": item.rooms,
            "bedrooms": item.bedrooms,
            "zipcode": item.zipcode,
            "city": item.city,
            "neighborhood": item.neighborhood,
            "furnished": item.furnished,
            "description": item.description[:4000],
        }
        for idx, item in enumerate(listings)
    ]
    return (
        "Tu es un assistant expert de la recherche locative à Paris.\n"
        "Les annonces ci-dessous ont DÉJÀ été extraites et pré-filtrées par des règles dures.\n"
        "Ta mission est UNIQUEMENT de les NOTER (0 à 10), évaluer les vraies chambres, la colocation et les "
        "équipements, résumer points forts / points de vigilance, et rédiger un brouillon si demandé.\n"
        "Ne modifie pas les faits structurés fournis ; renvoie EXACTEMENT une entrée par `index` reçu.\n\n"
        f"{_build_criteria_block(cfg)}\n"
        f"{_EQUIPMENT_RULES}\n"
        f"{draft_rule}\n\n"
        "RÉPONDS UNIQUEMENT avec un objet JSON valide respectant exactement ce schéma :\n"
        "{\n"
        '  "results": [\n'
        "    {\n"
        '      "index": 0,\n'
        '      "neighborhood": "quartier si déductible sinon null",\n'
        '      "real_bedrooms_ok": "oui | non | a_verifier | inconnu",\n'
        '      "colocation_ok": "oui | non | a_verifier | inconnu",\n'
        f"{_EQUIPMENT_SCHEMA}"
        '      "score": 8,\n'
        '      "summary": "Résumé concis en 1-2 phrases.",\n'
        '      "pros": ["point fort 1"],\n'
        '      "red_flags": ["point de vigilance"],\n'
        '      "draft_message": ""\n'
        "    }\n"
        "  ]\n"
        "}\n\n"
        f"--- ANNONCES ({len(listings)}) ---\n"
        f"{json.dumps(items_payload, ensure_ascii=False, indent=2)}\n"
    )


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Extrait un objet JSON même si le LLM ajoute des balises Markdown ou du texte autour."""
    text = raw_text.strip()
    if not text:
        raise ValueError("Réponse LLM vide.")

    fence_match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    if fence_match:
        text = fence_match.group(1).strip()

    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    start = text.find("{")
    if start == -1:
        raise ValueError(f"Aucun objet JSON trouvé dans la réponse : {text[:200]}")
    depth = 0
    in_string = False
    escape = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if escape:
            escape = False
            continue
        if ch == "\\" and in_string:
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                candidate = text[start : idx + 1]
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    return parsed
                break
    raise ValueError(f"Impossible de parser le JSON dans la réponse : {text[:200]}")


def extract_usage_from_opencode_json(stdout: str) -> dict[str, Any]:
    """Extrait les compteurs de tokens (et éventuel coût) depuis `opencode run --format json`."""
    totals = {
        "input_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "cost_usd": 0.0,
    }
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        part = event.get("part")
        if not isinstance(part, dict):
            continue
        tokens = part.get("tokens")
        if isinstance(tokens, dict):
            totals["input_tokens"] += int(tokens.get("input") or 0)
            totals["output_tokens"] += int(tokens.get("output") or 0)
            totals["reasoning_tokens"] += int(tokens.get("reasoning") or 0)
            cache = tokens.get("cache")
            if isinstance(cache, dict):
                totals["cache_read_tokens"] += int(cache.get("read") or 0)
                totals["cache_write_tokens"] += int(cache.get("write") or 0)
        if isinstance(part.get("cost"), (int, float)):
            totals["cost_usd"] += float(part["cost"])
    return totals


def extract_text_from_opencode_json(stdout: str) -> str:
    """Extrait le texte assistant depuis le flux JSONL de `opencode run --format json`."""
    chunks: list[str] = []
    parsed_any_event = False
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        parsed_any_event = True
        part = event.get("part")
        if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
            chunks.append(part["text"])
        elif event.get("type") == "text" and isinstance(event.get("text"), str):
            chunks.append(event["text"])
    if chunks:
        return "".join(chunks).strip()
    if not parsed_any_event:
        return stdout.strip()
    return stdout.strip()


def _clean_number_str(val: Any) -> str:
    return (
        str(val)
        .replace("\u202f", "")
        .replace("\xa0", "")
        .replace(" ", "")
        .replace("€", "")
        .replace(",", ".")
        .strip()
    )


def _coerce_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(float(_clean_number_str(val)))
    except (ValueError, TypeError):
        return None


def _coerce_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(_clean_number_str(val))
    except (ValueError, TypeError):
        return None


def _coerce_str_list(val: Any) -> list[str]:
    if not isinstance(val, list):
        return []
    return [str(x).strip() for x in val if str(x).strip()][:5]


def _normalize_flag(val: Any) -> str:
    v = str(val or "inconnu").strip().lower()
    if v in {"oui", "yes", "true"}:
        return "oui"
    if v in {"non", "no", "false"}:
        return "non"
    if "verif" in v or "vérif" in v or v == "maybe":
        return "a_verifier"
    return "inconnu"


def _parse_analyzed_listings(
    payload: dict[str, Any],
    default_source: str,
    fallback_url: str = "",
    suppress_draft: bool = False,
) -> list[AnalyzedListing]:
    items = payload.get("listings")
    if not isinstance(items, list):
        return []
    results: list[AnalyzedListing] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        url = str(item.get("url") or fallback_url or "").strip()
        if not title and not url:
            continue
        score = _coerce_int(item.get("score"))
        score = max(0, min(10, score if score is not None else 5))
        draft = "" if suppress_draft else str(item.get("draft_message") or "").strip()
        equipments = _normalize_equipments(item.get("equipments"))
        score = apply_equipment_score(score, equipments)
        results.append(
            AnalyzedListing(
                source=default_source,
                title=title or f"Annonce {default_source}",
                url=url,
                price=_coerce_int(item.get("price")),
                surface=_coerce_float(item.get("surface")),
                rooms=_coerce_int(item.get("rooms")),
                bedrooms=_coerce_int(item.get("bedrooms")),
                zipcode=str(item.get("zipcode") or "").strip() or None,
                neighborhood=str(item.get("neighborhood") or "").strip() or None,
                real_bedrooms_ok=_normalize_flag(item.get("real_bedrooms_ok")),
                equipments=equipments,
                colocation_ok=_normalize_flag(item.get("colocation_ok")),
                score=score,
                summary=str(item.get("summary") or "").strip(),
                pros=_coerce_str_list(item.get("pros")),
                red_flags=_coerce_str_list(item.get("red_flags")),
                draft_message=draft,
            )
        )
    return results


def _merge_scoring_result(
    listing: Listing,
    scored: dict[str, Any],
    suppress_draft: bool,
) -> AnalyzedListing:
    """Fusionne la notation IA SANS jamais écraser les champs structurés issus de l'adaptateur."""
    score = _coerce_int(scored.get("score"))
    score = max(0, min(10, score if score is not None else 5))
    equipments = _normalize_equipments(scored.get("equipments"))
    score = apply_equipment_score(score, equipments)
    llm_neighborhood = str(scored.get("neighborhood") or "").strip() or None
    draft = "" if suppress_draft else str(scored.get("draft_message") or "").strip()

    return AnalyzedListing(
        source=listing.site,
        site_id=listing.site_id,
        source_label=listing.source_label,
        title=listing.title,
        url=listing.url,
        price=listing.price,
        surface=listing.surface,
        rooms=listing.rooms,
        bedrooms=listing.bedrooms,
        zipcode=listing.zipcode,
        neighborhood=listing.neighborhood or llm_neighborhood or listing.city,
        real_bedrooms_ok=_normalize_flag(scored.get("real_bedrooms_ok")),
        equipments=equipments,
        colocation_ok=_normalize_flag(scored.get("colocation_ok")),
        score=score,
        summary=str(scored.get("summary") or "").strip(),
        pros=_coerce_str_list(scored.get("pros")),
        red_flags=_coerce_str_list(scored.get("red_flags")),
        draft_message=draft,
    )


class ListingAnalyzer:
    """Note les annonces en lots (OpenCode / GitHub Copilot, Gemini, OpenAI ou heuristique)."""

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self.last_ai_calls: int = 0
        self.last_usage_records: list[AIUsageRecord] = []
        self._last_call_usage: dict[str, Any] = {}

    def _record_call_usage(self, context: str, listings_count: int) -> None:
        u = self._last_call_usage or {}
        rec = build_usage_record(
            backend=self.cfg.ai.backend,
            model=self.cfg.ai.model,
            context=context,
            listings_count=listings_count,
            input_tokens=int(u.get("input_tokens") or 0),
            output_tokens=int(u.get("output_tokens") or 0),
            reasoning_tokens=int(u.get("reasoning_tokens") or 0),
            cache_read_tokens=int(u.get("cache_read_tokens") or 0),
            cache_write_tokens=int(u.get("cache_write_tokens") or 0),
            reported_cost_usd=float(u.get("cost_usd") or 0.0) or None,
        )
        self.last_usage_records.append(rec)

    def analyze_email(self, mail: RawEmail) -> list[AnalyzedListing]:
        """Chemin IA de secours pour les expéditeurs sans adaptateur structuré (ex. GDC)."""
        self.last_ai_calls = 0
        self.last_usage_records = []
        if self.cfg.ai.backend == "none":
            return self._heuristic_from_email(mail)
        prompt = _build_email_prompt(self.cfg, mail)
        try:
            self.last_ai_calls = 1
            raw = self._call_llm(prompt)
            data = extract_json_object(raw)
            fallback_url = mail.candidate_urls[0] if mail.candidate_urls else ""
            parsed = _parse_analyzed_listings(
                data,
                default_source=mail.source,
                fallback_url=fallback_url,
                suppress_draft=self.cfg.applicants.has_placeholders,
            )
            self._record_call_usage("email_fallback", len(parsed))
            return parsed
        except Exception as exc:
            self._record_call_usage("email_fallback", 0)
            logger.error("Erreur d'analyse IA sur l'e-mail '%s' : %s — bascule heuristique.", mail.subject, exc)
            return self._heuristic_from_email(mail)

    def analyze_listing(self, listing: Listing) -> AnalyzedListing:
        """Note une seule annonce structurée sans écraser ses champs factuels."""
        self.last_ai_calls = 0
        self.last_usage_records = []
        if self.cfg.ai.backend == "none":
            return self._heuristic_from_listing(listing)
        prompt = _build_batch_scoring_prompt(self.cfg, [listing])
        try:
            self.last_ai_calls = 1
            raw = self._call_llm(prompt)
            self._record_call_usage("single", 1)
            data = extract_json_object(raw)
            items = data.get("results") or data.get("listings")
            if isinstance(items, list) and items and isinstance(items[0], dict):
                return _merge_scoring_result(
                    listing,
                    items[0],
                    suppress_draft=self.cfg.applicants.has_placeholders,
                )
        except Exception as exc:
            if not self.last_usage_records:
                self._record_call_usage("single", 1)
            logger.error("Erreur d'analyse IA sur l'annonce '%s' : %s — bascule heuristique.", listing.title, exc)
        return self._heuristic_from_listing(listing)

    def analyze_listings_batch(self, listings: list[Listing]) -> list[AnalyzedListing]:
        """Note les annonces par lots de `ai.batch_size` (défaut 5) avec reprise unitaire si un lot échoue."""
        self.last_ai_calls = 0
        self.last_usage_records = []
        if not listings:
            return []
        if self.cfg.ai.backend == "none":
            return [self._heuristic_from_listing(item) for item in listings]

        batch_size = max(1, self.cfg.ai.batch_size)
        results: list[AnalyzedListing] = []
        total_calls = 0
        all_records: list[AIUsageRecord] = []

        for start in range(0, len(listings), batch_size):
            chunk = listings[start : start + batch_size]
            if len(chunk) == 1:
                results.append(self.analyze_listing(chunk[0]))
                total_calls += self.last_ai_calls
                all_records.extend(self.last_usage_records)
                continue

            prompt = _build_batch_scoring_prompt(self.cfg, chunk)
            try:
                total_calls += 1
                raw = self._call_llm(prompt)
                self.last_usage_records = []
                self._record_call_usage("batch", len(chunk))
                all_records.extend(self.last_usage_records)
                data = extract_json_object(raw)
                items = data.get("results") or data.get("listings")
                if not isinstance(items, list):
                    raise ValueError("Clé 'results' absente ou invalide dans la réponse de lot.")

                by_index: dict[int, dict[str, Any]] = {}
                for pos, entry in enumerate(items):
                    if not isinstance(entry, dict):
                        continue
                    idx_val = _coerce_int(entry.get("index"))
                    if idx_val is None:
                        idx_val = pos
                    if 0 <= idx_val < len(chunk) and idx_val not in by_index:
                        by_index[idx_val] = entry

                if len(by_index) != len(chunk):
                    raise ValueError(
                        f"Réponse de lot incomplète ({len(by_index)}/{len(chunk)} annonces)."
                    )

                for idx, item in enumerate(chunk):
                    results.append(
                        _merge_scoring_result(
                            item,
                            by_index[idx],
                            suppress_draft=self.cfg.applicants.has_placeholders,
                        )
                    )
            except Exception as exc:
                logger.warning(
                    "Lot IA de %d annonces échoué (%s) — reprise annonce par annonce.",
                    len(chunk),
                    exc,
                )
                for item in chunk:
                    results.append(self.analyze_listing(item))
                    total_calls += self.last_ai_calls
                    all_records.extend(self.last_usage_records)

        self.last_ai_calls = total_calls
        self.last_usage_records = all_records
        return results

    def _call_llm(self, prompt: str) -> str:
        self._last_call_usage = {}
        backend = self.cfg.ai.backend.lower()
        if backend == "opencode":
            return self._call_opencode(prompt)
        if backend == "gemini":
            return self._call_gemini(prompt)
        if backend == "openai":
            return self._call_openai(prompt)
        raise ValueError(f"Backend IA inconnu : {self.cfg.ai.backend}")

    def _call_opencode(self, prompt: str) -> str:
        tmp_dir = self.cfg.base_dir / "data" / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_file = tmp_dir / f"prompt_{uuid.uuid4().hex[:10]}.txt"
        tmp_file.write_text(prompt, encoding="utf-8")
        try:
            cmd = [
                "opencode",
                "run",
                "--archived",
                "--format",
                "json",
                "--model",
                self.cfg.ai.model,
                "--file",
                str(tmp_file),
                "Lis le fichier joint et réponds UNIQUEMENT avec le JSON demandé, sans utiliser d'outils ni de texte autour.",
            ]
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.cfg.ai.timeout_seconds,
                check=False,
            )
            if proc.returncode != 0:
                stderr = (proc.stderr or "").strip()
                raise RuntimeError(f"opencode run a échoué (code {proc.returncode}) : {stderr[:300]}")
            self._last_call_usage = extract_usage_from_opencode_json(proc.stdout)
            return extract_text_from_opencode_json(proc.stdout)
        finally:
            try:
                tmp_file.unlink(missing_ok=True)
            except OSError:
                pass

    def _call_gemini(self, prompt: str) -> str:
        api_key = self.cfg.secrets.gemini_api_key
        if not api_key:
            raise ValueError("GEMINI_API_KEY manquant dans .env pour backend='gemini'.")
        model = self.cfg.ai.model
        if "/" in model:
            model = model.split("/", 1)[1]
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        body = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
        }
        with httpx.Client(timeout=float(self.cfg.ai.timeout_seconds)) as client:
            resp = client.post(url, params={"key": api_key}, json=body)
            resp.raise_for_status()
            data = resp.json()
        um = data.get("usageMetadata")
        if isinstance(um, dict):
            self._last_call_usage = {
                "input_tokens": int(um.get("promptTokenCount") or 0),
                "output_tokens": int(um.get("candidatesTokenCount") or 0),
                "reasoning_tokens": int(um.get("thoughtsTokenCount") or 0),
                "cache_read_tokens": int(um.get("cachedContentTokenCount") or 0),
                "cache_write_tokens": 0,
                "cost_usd": 0.0,
            }
        candidates = data.get("candidates") or []
        if not candidates:
            raise ValueError("Réponse Gemini sans candidat (bloqué ou vide).")
        parts = (candidates[0].get("content") or {}).get("parts") or []
        text = parts[0].get("text") if parts else None
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Réponse Gemini sans contenu texte.")
        return text

    def _call_openai(self, prompt: str) -> str:
        base_url = self.cfg.ai.openai_base_url.rstrip("/")
        headers = {"Content-Type": "application/json"}
        if self.cfg.secrets.openai_api_key:
            headers["Authorization"] = f"Bearer {self.cfg.secrets.openai_api_key}"
        model = self.cfg.ai.model
        if "/" in model and "openai" in base_url:
            model = model.split("/", 1)[1]
        body = {
            "model": model,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": "Tu réponds uniquement en JSON valide."},
                {"role": "user", "content": prompt},
            ],
        }
        with httpx.Client(headers=headers, timeout=float(self.cfg.ai.timeout_seconds)) as client:
            resp = client.post(f"{base_url}/chat/completions", json=body)
            resp.raise_for_status()
            data = resp.json()
        usage = data.get("usage")
        if isinstance(usage, dict):
            self._last_call_usage = {
                "input_tokens": int(usage.get("prompt_tokens") or 0),
                "output_tokens": int(usage.get("completion_tokens") or 0),
                "reasoning_tokens": 0,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "cost_usd": 0.0,
            }
        choices = data.get("choices") or []
        if not choices:
            raise ValueError("Réponse OpenAI sans choix.")
        content = (choices[0].get("message") or {}).get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("Réponse OpenAI sans contenu texte.")
        return content

    def _heuristic_from_email(self, mail: RawEmail) -> list[AnalyzedListing]:
        text = f"{mail.subject}\n{mail.text_body}"
        price_m = _PRICE_RE.search(text)
        surface_m = _SURFACE_RE.search(text)
        zip_m = _ZIP_RE.search(text)

        price = _coerce_int(price_m.group(1)) if price_m else None
        surface = _coerce_float(surface_m.group(1)) if surface_m else None
        zipcode = zip_m.group(1) if zip_m else None
        url = mail.candidate_urls[0] if mail.candidate_urls else ""

        score = self._heuristic_score(price, surface, zipcode, text)
        draft = "" if self.cfg.applicants.has_placeholders else self._default_draft_message(mail.source)
        return [
            AnalyzedListing(
                source=mail.source,
                title=mail.subject or f"Alerte {mail.source}",
                url=url,
                price=price,
                surface=surface,
                zipcode=zipcode,
                score=score,
                summary="Extraction heuristique (sans IA). Vérifie l'annonce directement via le lien.",
                draft_message=draft,
                needs_check=["équipements non vérifiés"],
            )
        ]

    def _heuristic_from_listing(self, listing: Listing) -> AnalyzedListing:
        text = f"{listing.title}\n{listing.description}"
        score = self._heuristic_score(listing.price, listing.surface, listing.zipcode, text)
        draft = "" if self.cfg.applicants.has_placeholders else self._default_draft_message(listing.site)
        return AnalyzedListing(
            source=listing.site,
            site_id=listing.site_id,
            source_label=listing.source_label,
            title=listing.title,
            url=listing.url,
            price=listing.price,
            surface=listing.surface,
            rooms=listing.rooms,
            bedrooms=listing.bedrooms,
            zipcode=listing.zipcode,
            neighborhood=listing.neighborhood or listing.city,
            score=score,
            summary="Extraction heuristique (sans IA).",
            draft_message=draft,
            needs_check=["équipements non vérifiés"],
        )

    def _heuristic_score(
        self, price: int | None, surface: float | None, zipcode: str | None, text: str
    ) -> int:
        score = 6
        low = text.lower()
        if price is not None:
            s = self.cfg.search
            tolerance = s.budget_tolerance_pct / 100
            if price > s.budget_max * (1 + tolerance):
                score -= 3
            elif price < s.budget_min * (1 - tolerance):
                score -= 1
            elif s.budget_min <= price <= (s.budget_comfort or s.budget_max):
                score += 1
        if surface is not None and self.cfg.search.surface_min > 0:
            if surface < self.cfg.search.surface_min:
                score -= 2
            elif surface >= self.cfg.search.surface_min + 10:
                score += 1
        if zipcode and self.cfg.search.target_areas and zipcode in self.cfg.search.target_areas:
            score += 1
        if "colocation refus" in low or "pas de colocation" in low:
            score -= 4
        if "bail mobilité" in low or "bail mobilite" in low:
            if self.cfg.search.long_term_only:
                score -= 3
        return max(0, min(10, score))

    def _default_draft_message(self, source: str) -> str:
        a = self.cfg.applicants
        dossier = f"\nNotre DossierFacile complet : {a.dossier_facile_url}" if a.dossier_facile_url else ""
        intro = (
            "Bonjour,\nNous venons de voir votre annonce sur Gens de Confiance et elle correspond vraiment à ce que nous cherchons !"
            if source == "gensdeconfiance"
            else "Bonjour,\nVotre appartement correspond à notre recherche d'une colocation longue durée."
        )
        return (
            f"{intro}\n"
            f"Nous sommes {a.names} ({a.situation}).\n"
            f"Revenus / garanties : {a.combined_income} ({a.guarantors}). Entrée souhaitée : {a.move_in_date}.{dossier}\n"
            f"Serait-il possible d'organiser une visite prochainement ?\n"
            f"Bien cordialement,\n{a.names}"
        )
