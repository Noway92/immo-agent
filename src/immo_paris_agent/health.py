from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .config import AppConfig
from .storage import Storage, _parse_iso

try:
    from zoneinfo import ZoneInfo

    _PARIS_TZ = ZoneInfo("Europe/Paris")
except Exception:
    _PARIS_TZ = timezone(timedelta(hours=1))


def _is_in_active_window(cfg: AppConfig, now_utc: datetime) -> bool:
    paris_now = now_utc.astimezone(_PARIS_TZ)
    return cfg.health.active_start_hour <= paris_now.hour < cfg.health.active_end_hour


def _can_send_new_alert(state: dict, now_utc: datetime, min_hours: int) -> bool:
    if int(state.get("alert_active") or 0) == 1:
        return False
    last_alert = _parse_iso(state.get("last_alert_at"))
    if last_alert and (now_utc - last_alert) < timedelta(hours=min_hours):
        return False
    return True


def _enabled_sources(cfg: AppConfig) -> set[str]:
    enabled: set[str] = set()
    if cfg.gmail.enabled:
        enabled.add("gmail")
        enabled.add("seloger")
        if cfg.health.silence_hours.get("gensdeconfiance", 0) > 0:
            enabled.add("gensdeconfiance")
    if cfg.jinka_api.enabled:
        enabled.add("jinka")
    if cfg.leboncoin_api.enabled:
        enabled.add("leboncoin")
    return enabled


def evaluate_health_alerts(
    cfg: AppConfig,
    storage: Storage,
    now: datetime | None = None,
) -> list[tuple[str, str]]:
    """Évalue erreurs/blocages/jeton expiré et silences diurnes.

    Retourne une liste de `(source, message)` à envoyer sur Discord.
    L'appelant doit marquer `storage.set_source_alert_state(src, active=True, alerted_at=now)`
    UNIQUEMENT après le succès de l'envoi Discord (pour ne pas avaler une alerte sur erreur réseau).
    """
    if not cfg.health.enabled:
        return []

    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    active = _enabled_sources(cfg)
    min_gap = max(1, cfg.health.min_hours_between_alerts)
    err_threshold = max(1, cfg.health.consecutive_errors_threshold)
    in_daytime = _is_in_active_window(cfg, now_utc)

    alerts: list[tuple[str, str]] = []
    states = {s["source"]: s for s in storage.get_all_source_states()}

    for src in sorted(active):
        st = states.get(src)
        if not st:
            continue

        consec_err = int(st.get("consecutive_errors") or 0)
        last_err = str(st.get("last_error") or "")
        cooldown_dt = _parse_iso(st.get("cooldown_until"))
        in_cooldown = bool(cooldown_dt and now_utc < cooldown_dt)
        alert_active = int(st.get("alert_active") or 0) == 1

        # --- Signal 1 : Erreurs, blocage ou jeton expiré (24/7) ---
        is_auth_expired = last_err.startswith("auth_expired")
        is_blocked = last_err.startswith("blocked")
        is_error_episode = is_auth_expired or is_blocked or (consec_err >= err_threshold)

        if is_error_episode:
            if _can_send_new_alert(st, now_utc, min_gap):
                if is_auth_expired:
                    msg = f"⚠️ [{src}] {last_err.split(':', 1)[-1].strip()}"
                elif is_blocked:
                    until_str = (
                        f" (pause jusqu'à {cooldown_dt.astimezone(_PARIS_TZ).strftime('%H:%M')})"
                        if in_cooldown and cooldown_dt
                        else ""
                    )
                    msg = f"⚠️ [{src}] Source bloquée{until_str} : {last_err}"
                else:
                    msg = f"⚠️ [{src}] {consec_err} erreurs consécutives : {last_err}"
                alerts.append((src, msg))
            continue

        # --- Signal 2 : Silence (diurne 08h-22h Paris uniquement) ---
        # Utilise last_item_at, ou first_seen_at si aucun élément n'a encore été vu (ne recule jamais sur cycle vide)
        silence_h = int(cfg.health.silence_hours.get(src, 0))
        last_item_dt = _parse_iso(st.get("last_item_at"))
        first_seen_dt = _parse_iso(st.get("first_seen_at"))
        ref_dt = last_item_dt or first_seen_dt

        is_silent = False
        silent_hours_actual = 0.0
        if silence_h > 0 and ref_dt is not None:
            silent_hours_actual = (now_utc - ref_dt).total_seconds() / 3600.0
            is_silent = silent_hours_actual >= silence_h

        if is_silent:
            if in_daytime and _can_send_new_alert(st, now_utc, min_gap):
                msg = (
                    f"⚠️ [{src}] Aucune annonce vue depuis {int(silent_hours_actual)} h "
                    f"(seuil : {silence_h} h). Vérifie ton alerte ou la connexion."
                )
                alerts.append((src, msg))
        elif alert_active and consec_err == 0:
            # Reprise confirmée -> on clôt l'épisode pour permettre de futures alertes
            storage.set_source_alert_state(src, active=False)

    return alerts
