from __future__ import annotations

from dataclasses import dataclass, field

from .config import SearchConfig


@dataclass(slots=True)
class RuleVerdict:
    """Résultat de l'application des règles dures avant appel IA."""

    accepted: bool
    reject_reason: str | None = None
    needs_check: list[str] = field(default_factory=list)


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
) -> RuleVerdict:
    """Applique les règles déterministes dérivées de `config.toml` avant toute notation IA."""
    needs_check: list[str] = []

    # 1. Budget (±10 % pour tolérer les écarts CC / HC selon les portails)
    if price is not None:
        max_allowed = cfg.budget_max * 1.10
        min_allowed = cfg.budget_min * 0.90 if cfg.budget_min > 0 else 0
        if price > max_allowed:
            return RuleVerdict(accepted=False, reject_reason=f"budget_trop_eleve ({price}€ > {int(max_allowed)}€)")
        if min_allowed > 0 and price < min_allowed:
            return RuleVerdict(accepted=False, reject_reason=f"budget_trop_bas ({price}€ < {int(min_allowed)}€)")
    else:
        needs_check.append("loyer inconnu")

    # 2. Chambres / pièces (dérivé de min_bedrooms)
    if bedrooms is not None:
        if bedrooms < cfg.min_bedrooms:
            return RuleVerdict(
                accepted=False,
                reject_reason=f"chambres_insuffisantes ({bedrooms} < {cfg.min_bedrooms})",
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
        if surface is not None:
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
