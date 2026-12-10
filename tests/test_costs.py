from pathlib import Path
from unittest.mock import patch

from immo_paris_agent.analyzer import extract_usage_from_opencode_json
from immo_paris_agent.cli import main
from immo_paris_agent.config import AIConfig, AppConfig
from immo_paris_agent.costs import build_usage_record, estimate_cost_usd, render_cost_report_html
from immo_paris_agent.pipeline import AgentPipeline
from immo_paris_agent.storage import Storage


def test_extract_usage_and_estimate_cost_for_gpt6_luna():
    stdout = (
        '{"type":"step_start","part":{"type":"step-start"}}\n'
        '{"type":"text","part":{"type":"text","text":"{\\"results\\":[]}"}}\n'
        '{"type":"step_finish","part":{"type":"step-finish","tokens":{"input":3,"output":400,"reasoning":200,"cache":{"read":0,"write":9700}}}}\n'
    )
    usage = extract_usage_from_opencode_json(stdout)
    assert usage["input_tokens"] == 3
    assert usage["output_tokens"] == 400
    assert usage["reasoning_tokens"] == 200
    assert usage["cache_write_tokens"] == 9700

    usd, credits = estimate_cost_usd(
        "github-copilot/gpt-6-luna#low",
        input_tokens=3,
        output_tokens=400,
        reasoning_tokens=200,
        cache_read_tokens=0,
        cache_write_tokens=9700,
    )
    # 600*0.50/1e6 + 9700*0.125/1e6 ≈ 0.0003 + 0.0012125 = 0.001513 USD ≈ 0.1513 credits
    assert 0.0014 < usd < 0.0016
    assert 0.14 < credits < 0.16


def test_record_ai_usage_stats_and_html_cost_report(tmp_path: Path, capsys):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text('[polling]\ndatabase_path = "immo.db"\n', encoding="utf-8")
    storage = Storage(tmp_path / "immo.db")

    rec = build_usage_record(
        backend="opencode",
        model="github-copilot/gpt-6-luna#low",
        context="batch",
        listings_count=5,
        input_tokens=10,
        output_tokens=600,
        reasoning_tokens=100,
        cache_read_tokens=9700,
        cache_write_tokens=0,
    )
    storage.record_ai_usage(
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

    rc_stats = main(["-c", str(cfg_file), "stats"])
    assert rc_stats == 0
    stats_out = capsys.readouterr().out
    assert "Coûts IA estimés" in stats_out
    assert "1 appel(s), 5 annonce(s)" in stats_out

    report_path = tmp_path / "couts.html"
    written = render_cost_report_html(storage, report_path)
    assert written.exists()
    html_txt = written.read_text(encoding="utf-8")
    assert "Suivi des coûts IA (USD)" in html_txt
    assert "github-copilot/gpt-6-luna#low" in html_txt
    assert "batch (5)" in html_txt
    assert "$" in html_txt
    assert "crédit" not in html_txt.lower()
    assert "credit" not in html_txt.lower()
    assert " cr" not in html_txt


def test_pipeline_persist_ai_usage_auto_regenerates_cost_report(tmp_path: Path):
    cfg = AppConfig(base_dir=tmp_path, ai=AIConfig(backend="none"))
    pipeline = AgentPipeline(cfg)
    report_path = tmp_path / "docs" / "couts-ia.html"

    # Sans nouvel appel IA, le rapport n'est pas généré inutilement
    pipeline.analyzer.last_usage_records = []
    pipeline._persist_ai_usage()
    assert not report_path.exists()

    # Dès qu'un appel IA est enregistré, docs/couts-ia.html est généré/mis à jour
    rec = build_usage_record(
        backend="opencode",
        model="github-copilot/gpt-6-luna#low",
        context="batch",
        listings_count=3,
        input_tokens=50,
        output_tokens=300,
        reasoning_tokens=100,
    )
    pipeline.analyzer.last_usage_records = [rec]
    pipeline._persist_ai_usage()

    assert report_path.exists()
    html_txt = report_path.read_text(encoding="utf-8")
    assert "batch (3)" in html_txt
    assert "1 appel(s)" in html_txt


def test_pipeline_persist_ai_usage_ignores_html_write_failure(tmp_path: Path):
    cfg = AppConfig(base_dir=tmp_path, ai=AIConfig(backend="none"))
    pipeline = AgentPipeline(cfg)
    rec = build_usage_record(
        backend="opencode",
        model="github-copilot/gpt-6-luna#low",
        context="single",
        listings_count=1,
        input_tokens=20,
        output_tokens=100,
    )
    pipeline.analyzer.last_usage_records = [rec]

    with patch("immo_paris_agent.pipeline.render_cost_report_html", side_effect=OSError("disk full")):
        pipeline._persist_ai_usage()

    summary = pipeline.storage.get_ai_cost_summary(days=None)
    assert summary["calls"] == 1
    assert summary["listings"] == 1
