from __future__ import annotations

import re
from dataclasses import dataclass, field

from .config import SearchConfig


@dataclass(slots=True)
class RuleVerdict:
    """Résultat de l'application des règles dures avant appel IA."""

    accepted: bool
    reject_reason: str | None = None
    needs_check: list[str] = field(default_factory=list)


# Refus écrit noir sur blanc : inutile de dépenser un appel IA
_NO_COLOCATION_RE = re.compile(
    r"(?:"
    # « de plus de 3 » n'exclut pas une colocation à trois
    r"(?:pas de|aucune) colocations?(?!\s+de\s+plus\s+de\s+(?:[3-9]|trois|quatre))"
    r"|colocations?\s*(?:n['’]\s*(?:est|sont)\s+(?:\w+\s+)?pas|non|pas)\s+"
    r"(?:acceptée?|autorisée?|possible|souhaitée?|admise?|envisageable)"
    r"|colocations?\s+(?:est\s+|sont\s+)?(?:refusée?|interdite?|exclue?|impossible)"
    r"|colocations?\s*:\s*non\b(?![\s-]*(?:meubl|fumeur))"
    r"|colocations?\s*:?\s*s['’]\s*abstenir"
    r"|(?:n['’]\s*accept\w*|ne\s+souhaite)\s+pas\s+(?:la\s+|les\s+|de\s+|une\s+)?colocation"
    r"|(?:ne convient pas|non adaptée?|pas adaptée?)\s+(?:à|a|pour)\s+(?:la |une |de la )?colocation"
    r"|refuse?\s+(?:de\s+)?(?:la\s+|les\s+|toute\s+)?colocation"
    # « à la chambre » refuse les baux séparés, pas un bail unique à trois
    r")(?!s?\s+(?:à|a)\s+la\s+chambre)",
    re.IGNORECASE,
)


def _extract_zipcode5(zipcode: str | None) -> str | None:
    if not zipcode:
        return None
    digits = "".join(ch for ch in str(zipcode) if ch.isdigit())
    return digits[:5] if len(digits) >= 5 else None


def evaluate_hard_rules(
    *,
    price: int | None,
    surface: float | None,
    rooms: int | None,
    bedrooms: int | None,
    zipcode: str | None,
    cfg: SearchConfig,
    text: str = "",
) -> RuleVerdict:
    """Applique les règles déterministes dérivées de `config.toml` avant toute notation IA."""
    needs_check: list[str] = []

    if cfg.colocation_required and _NO_COLOCATION_RE.search(text):
        return RuleVerdict(accepted=False, reject_reason="colocation_refusee")

    # 1. Budget (tolérance configurable pour les écarts CC / HC selon les portails)
    if price is not None:
        tolerance = cfg.budget_tolerance_pct / 100
        max_allowed = cfg.budget_max * (1 + tolerance)
        min_allowed = cfg.budget_min * (1 - tolerance) if cfg.budget_min > 0 else 0
        if price > max_allowed:
            return RuleVerdict(accepted=False, reject_reason=f"budget_trop_eleve ({price}€ > {int(max_allowed)}€)")
        if min_allowed > 0 and price < min_allowed:
            return RuleVerdict(accepted=False, reject_reason=f"budget_trop_bas ({price}€ < {int(min_allowed)}€)")
    else:
        needs_check.append("loyer inconnu")

    # 2. Chambres / pièces : les deux sont vérifiées quand elles sont connues
    # « 0 » signifie souvent « non renseigné » selon les portails
    rooms = rooms or None
    if not bedrooms and (rooms is None or rooms > 1):
        bedrooms = None

    if rooms is not None:
        if cfg.min_rooms and rooms < cfg.min_rooms:
            return RuleVerdict(accepted=False, reject_reason=f"pieces_insuffisantes ({rooms} < {cfg.min_rooms})")
        if cfg.max_rooms and rooms > cfg.max_rooms:
            return RuleVerdict(accepted=False, reject_reason=f"pieces_trop_nombreuses ({rooms} > {cfg.max_rooms})")

    if bedrooms is not None:
        if bedrooms < cfg.min_bedrooms:
            return RuleVerdict(
                accepted=False,
                reject_reason=f"chambres_insuffisantes ({bedrooms} < {cfg.min_bedrooms})",
            )
        if cfg.max_bedrooms and bedrooms > cfg.max_bedrooms:
            return RuleVerdict(
                accepted=False,
                reject_reason=f"chambres_trop_nombreuses ({bedrooms} > {cfg.max_bedrooms})",
            )
    elif rooms is not None:
        if rooms < cfg.min_bedrooms + 1:
            return RuleVerdict(
                accepted=False,
                reject_reason=f"pieces_insuffisantes ({rooms} < {cfg.min_bedrooms + 1})",
            )
        needs_check.append(f"nombre de chambres non précisé ({rooms} pièces)")
    else:
        needs_check.append("nombre de chambres/pièces inconnu")

    # 3. Surface (si surface_min > 0)
    if cfg.surface_min > 0:
        if surface:
            if surface < cfg.surface_min:
                return RuleVerdict(
                    accepted=False,
                    reject_reason=f"surface_insuffisante ({surface}m² < {cfg.surface_min}m²)",
                )
        else:
            needs_check.append("surface inconnue")

    # 4. Paris uniquement (code postal 75xxx)
    if cfg.paris_only:
        z5 = _extract_zipcode5(zipcode)
        if z5 is not None:
            if not z5.startswith("75"):
                return RuleVerdict(accepted=False, reject_reason=f"hors_paris ({z5})")
        else:
            needs_check.append("code postal inconnu (vérifier Paris 75)")

    return RuleVerdict(accepted=True, reject_reason=None, needs_check=needs_check)
