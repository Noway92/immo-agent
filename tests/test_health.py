from datetime import datetime, timedelta, timezone
from pathlib import Path

from immo_paris_agent.cli import main
from immo_paris_agent.config import AppConfig, HealthConfig, JinkaSourceConfig, LeboncoinSourceConfig
from immo_paris_agent.health import evaluate_health_alerts
from immo_paris_agent.models import SourceEvent
from immo_paris_agent.storage import Storage


def test_silence_alert_daytime_once_no_repeat_resumes_and_silent_at_night(tmp_path: Path):
    cfg = AppConfig(
        base_dir=tmp_path,
        health=HealthConfig(
            enabled=True,
            active_start_hour=8,
            active_end_hour=22,
            min_hours_between_alerts=24,
            silence_hours={"seloger": 6, "jinka": 12, "leboncoin": 12, "gensdeconfiance": 0},
        ),
    )
    storage = Storage(tmp_path / "health.db")

    # Dernière annonce SeLoger vue à 08h00 UTC (09h00 Paris en décembre)
    t_seen = datetime(2026, 12, 8, 8, 0, tzinfo=timezone.utc)
    storage.record_source_event(SourceEvent(source="seloger", kind="ok", items_count=1), now=t_seen)

    # 3h plus tard -> pas de silence
    assert evaluate_health_alerts(cfg, storage, now=t_seen + timedelta(hours=3)) == []

    # 7h plus tard (15h00 UTC = 16h00 Paris, diurne) -> 1 alerte
    t_alert = t_seen + timedelta(hours=7)
    alerts1 = evaluate_health_alerts(cfg, storage, now=t_alert)
    assert len(alerts1) == 1
    assert alerts1[0][0] == "seloger"
    assert alerts1[0][1].startswith("⚠️")

    # Si l'envoi Discord échoue (on n'appelle pas set_source_alert_state), l'alerte est bien retentée
    alerts_retry = evaluate_health_alerts(cfg, storage, now=t_alert + timedelta(minutes=5))
    assert len(alerts_retry) == 1

    # Après succès Discord, on enregistre l'état d'alerte -> pas de répétition
    storage.set_source_alert_state("seloger", active=True, alerted_at=t_alert)
    assert evaluate_health_alerts(cfg, storage, now=t_alert + timedelta(hours=1)) == []

    # Reprise : une annonce arrive -> épisode clos
    t_resume = t_alert + timedelta(hours=2)
    storage.record_source_event(SourceEvent(source="seloger", kind="ok", items_count=1), now=t_resume)
    assert evaluate_health_alerts(cfg, storage, now=t_resume + timedelta(minutes=5)) == []
    assert storage.get_source_state("seloger")["alert_active"] == 0

    # Nouveau silence la nuit (02h00 UTC = 03h00 Paris) -> AUCUNE alerte la nuit !
    t_night = datetime(2026, 12, 10, 2, 0, tzinfo=timezone.utc)
    assert evaluate_health_alerts(cfg, storage, now=t_night) == []

    # Le lendemain matin à 09h00 Paris (> 24h depuis la dernière alerte) -> nouvelle alerte
    t_morning = datetime(2026, 12, 10, 8, 30, tzinfo=timezone.utc)
    alerts2 = evaluate_health_alerts(cfg, storage, now=t_morning)
    assert len(alerts2) == 1 and alerts2[0][0] == "seloger"


def test_silence_detected_even_when_zero_items_seen_since_baseline(tmp_path: Path):
    cfg = AppConfig(
        base_dir=tmp_path,
        health=HealthConfig(enabled=True, silence_hours={"seloger": 6, "jinka": 12, "leboncoin": 12, "gensdeconfiance": 0}),
    )
    storage = Storage(tmp_path / "zero.db")
    t0 = datetime(2026, 12, 8, 8, 0, tzinfo=timezone.utc)
    storage.record_source_run("seloger", now=t0)
    # Plusieurs cycles sans annonce ne doivent PAS repousser first_seen_at
    storage.record_source_run("seloger", now=t0 + timedelta(hours=3))
    storage.record_source_run("seloger", now=t0 + timedelta(hours=5))

    alerts = evaluate_health_alerts(cfg, storage, now=t0 + timedelta(hours=7))
    assert len(alerts) == 1 and alerts[0][0] == "seloger"


def test_auth_expired_and_blocked_and_consecutive_errors_alert_immediately(tmp_path: Path):
    cfg = AppConfig(
        base_dir=tmp_path,
        jinka_api=JinkaSourceConfig(enabled=True),
        leboncoin_api=LeboncoinSourceConfig(enabled=True),
        health=HealthConfig(enabled=True, consecutive_errors_threshold=3),
    )
    storage = Storage(tmp_path / "err.db")
    t0 = datetime(2026, 12, 8, 2, 0, tzinfo=timezone.utc)  # Même la nuit, les erreurs critiques alertent

    # Jinka : jeton expiré -> alerte immédiate mentionnant LA_API_TOKEN
    storage.record_source_event(
        SourceEvent(
            source="jinka",
            kind="auth_expired",
            message="Jeton Jinka expiré. Copie LA_API_TOKEN dans .env",
            cooldown_seconds=1800,
        ),
        now=t0,
    )
    # Leboncoin : 2 erreurs simples -> pas encore d'alerte (seuil 3)
    storage.record_source_event(SourceEvent(source="leboncoin", kind="error", message="timeout 1"), now=t0)
    storage.record_source_event(SourceEvent(source="leboncoin", kind="error", message="timeout 2"), now=t0)

    alerts = evaluate_health_alerts(cfg, storage, now=t0 + timedelta(seconds=10))
    assert len(alerts) == 1
    assert alerts[0][0] == "jinka"
    assert "LA_API_TOKEN" in alerts[0][1]
    storage.set_source_alert_state("jinka", active=True, alerted_at=t0 + timedelta(seconds=10))

    # 3e erreur Leboncoin -> alerte déclenchée
    storage.record_source_event(SourceEvent(source="leboncoin", kind="error", message="timeout 3"), now=t0 + timedelta(minutes=1))
    alerts2 = evaluate_health_alerts(cfg, storage, now=t0 + timedelta(minutes=2))
    assert len(alerts2) == 1 and alerts2[0][0] == "leboncoin"


def test_stats_cli_displays_per_source_and_daily_counters(tmp_path: Path, capsys):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text('[polling]\ndatabase_path = "immo.db"\n', encoding="utf-8")
    storage = Storage(tmp_path / "immo.db")
    storage.record_source_event(SourceEvent(source="seloger", kind="ok", items_count=3))
    storage.increment_counter("ai_calls", 2)
    storage.increment_counter("seloger_resolutions", 5)

    rc = main(["-c", str(cfg_file), "stats"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "seloger" in out
    assert "ai_calls: 2" in out
    assert "seloger_resolutions: 5" in out
