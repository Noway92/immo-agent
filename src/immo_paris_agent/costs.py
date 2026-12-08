from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .storage import Storage

# Tarifs officiels GitHub Copilot / fournisseurs ($ USD par 1M tokens) : (input, output, cache_read, cache_write)
# 1 crédit IA GitHub Copilot = 0,01 $ USD.
_MODEL_PRICING_PER_1M: dict[str, tuple[float, float, float, float]] = {
    "gpt-6-luna": (0.10, 0.50, 0.01, 0.125),
    "claude-haiku-5.5": (0.10, 0.50, 0.01, 0.125),
    "mai-code-2-flash": (0.05, 0.25, 0.005, 0.0),
    "gemini-3.8-flash": (0.75, 3.75, 0.075, 0.0),
    "gemini-3.5-flash-lite": (0.0, 0.0, 0.0, 0.0),
    "gemini-3.1-flash-lite": (0.0, 0.0, 0.0, 0.0),
    "gpt-6.1-terra": (1.00, 5.00, 0.05, 1.25),
    "claude-sonnet-5.5": (2.00, 10.00, 0.10, 2.50),
    "gpt-6.2-sol": (2.00, 10.00, 0.10, 2.50),
    "gemini-4-neon": (3.00, 15.00, 0.15, 0.0),
    "claude-opus-5.5": (4.00, 20.00, 0.20, 5.00),
}
_DEFAULT_PRICING = (0.10, 0.50, 0.01, 0.125)


@dataclass(slots=True)
class AIUsageRecord:
    backend: str
    model: str
    context: str  # "batch" | "single" | "email_fallback"
    listings_count: int
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float = 0.0
    ai_credits: float = 0.0


def _normalize_model_key(model: str) -> str:
    m = (model or "").strip().lower()
    if "/" in m:
        m = m.split("/", 1)[1]
    if "#" in m:
        m = m.split("#", 1)[0]
    return m


def estimate_cost_usd(
    model: str,
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
    reasoning_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> tuple[float, float]:
    """Retourne `(cost_usd, ai_credits)` estimés (1 crédit = 0,01 $)."""
    key = _normalize_model_key(model)
    in_rate, out_rate, cr_rate, cw_rate = _MODEL_PRICING_PER_1M.get(key, _DEFAULT_PRICING)
    # Les jetons de raisonnement sont facturés au tarif de sortie
    total_out = max(0, output_tokens) + max(0, reasoning_tokens)
    usd = (
        max(0, input_tokens) * in_rate
        + total_out * out_rate
        + max(0, cache_read_tokens) * cr_rate
        + max(0, cache_write_tokens) * cw_rate
    ) / 1_000_000.0
    credits = usd * 100.0
    return round(usd, 6), round(credits, 4)


def build_usage_record(
    *,
    backend: str,
    model: str,
    context: str,
    listings_count: int,
    input_tokens: int = 0,
    output_tokens: int = 0,
    reasoning_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    reported_cost_usd: float | None = None,
) -> AIUsageRecord:
    if reported_cost_usd is not None and reported_cost_usd > 0:
        usd = round(float(reported_cost_usd), 6)
        credits = round(usd * 100.0, 4)
    else:
        usd, credits = estimate_cost_usd(
            model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            reasoning_tokens=reasoning_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
        )
    return AIUsageRecord(
        backend=backend,
        model=model,
        context=context,
        listings_count=listings_count,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        reasoning_tokens=reasoning_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
        cost_usd=usd,
        ai_credits=credits,
    )


def render_cost_report_html(storage: Storage, output_path: Path) -> Path:
    """Génère un rapport HTML autonome des coûts IA (GitHub AI Credits & USD)."""
    today = storage.get_ai_cost_summary(days=1)
    week = storage.get_ai_cost_summary(days=7)
    total = storage.get_ai_cost_summary(days=None)
    by_day = storage.get_ai_usage_by_day(days=14)
    recent = storage.get_recent_ai_usage(limit=40)
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    # Mini graphique SVG en barres (crédits / jour sur 14 jours)
    max_credits = max((d["ai_credits"] for d in by_day), default=0.0) or 1.0
    bar_svg_parts: list[str] = []
    chart_w = 720
    chart_h = 180
    if by_day:
        slot = chart_w / max(len(by_day), 1)
        bar_w = max(14.0, min(36.0, slot * 0.62))
        for idx, d in enumerate(by_day):
            h = max(3.0, (d["ai_credits"] / max_credits) * 125.0) if d["ai_credits"] > 0 else 2.0
            x = idx * slot + (slot - bar_w) / 2.0
            y = 140.0 - h
            label = html.escape(d["day"][5:])  # MM-DD
            val_txt = f"{d['ai_credits']:.2f}"
            bar_svg_parts.append(
                f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_w:.1f}" height="{h:.1f}" rx="4" fill="#2e5aa8"/>'
                f'<text x="{x + bar_w/2:.1f}" y="{y - 5:.1f}" font-size="10" text-anchor="middle" fill="#2d3142">{val_txt}</text>'
                f'<text x="{x + bar_w/2:.1f}" y="160" font-size="10" text-anchor="middle" fill="#5a6580">{label}</text>'
            )
    else:
        bar_svg_parts.append(
            '<text x="360" y="95" font-size="13" text-anchor="middle" fill="#5a6580">'
            "Aucun appel IA enregistré pour l'instant (lance watch ou once)."
            "</text>"
        )

    rows_html: list[str] = []
    for r in recent:
        ts = html.escape(str(r["created_at"])[:19].replace("T", " "))
        model = html.escape(str(r["model"]))
        ctx = html.escape(str(r["context"]))
        tok_in = int(r["input_tokens"])
        tok_out = int(r["output_tokens"]) + int(r["reasoning_tokens"])
        tok_cw = int(r["cache_write_tokens"])
        tok_cr = int(r["cache_read_tokens"])
        rows_html.append(
            f"<tr>"
            f"<td><code>{ts}</code></td>"
            f"<td><code>{model}</code></td>"
            f"<td>{ctx} ({int(r['listings_count'])})</td>"
            f"<td>{tok_in:,} / {tok_out:,}</td>"
            f"<td>{tok_cr:,} / {tok_cw:,}</td>"
            f"<td><strong>{float(r['ai_credits']):.3f} cr</strong> (${float(r['cost_usd']):.5f})</td>"
            f"</tr>"
        )
    table_body = (
        "\n".join(rows_html)
        if rows_html
        else '<tr><td colspan="6" style="text-align:center;color:#5a6580;">Aucun appel IA enregistré pour le moment.</td></tr>'
    )

    page = f"""<!DOCTYPE html>
<html lang="fr">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>immo-paris-agent — Suivi des coûts IA</title>
  <style>
    *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{ font-family: system-ui, -apple-system, Segoe UI, sans-serif; background: #f5f6f8; color: #2d3142; padding: 2rem 1.5rem; }}
    .wrap {{ max-width: 1080px; margin: 0 auto; }}
    .eyebrow {{ font-family: ui-monospace, Consolas, monospace; font-size: 0.72rem; letter-spacing: 0.14em; text-transform: uppercase; color: #5a6580; margin-bottom: 0.5rem; }}
    h1 {{ font-size: 1.9rem; font-weight: 700; margin-bottom: 0.35rem; }}
    .sub {{ color: #4f5d75; font-size: 0.95rem; margin-bottom: 1.75rem; }}
    .kpis {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 1rem; margin-bottom: 1.5rem; }}
    .card {{ background: #fff; border: 1px solid rgba(45,49,66,0.12); border-radius: 10px; padding: 1.15rem 1.25rem; }}
    .kpi-label {{ font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.06em; color: #5a6580; margin-bottom: 0.35rem; }}
    .kpi-val {{ font-size: 1.55rem; font-weight: 700; color: #1f2433; }}
    .kpi-meta {{ font-size: 0.82rem; color: #4f5d75; margin-top: 0.25rem; }}
    h2 {{ font-size: 1.05rem; margin-bottom: 0.85rem; }}
    .chart-box {{ margin-bottom: 1.5rem; overflow-x: auto; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 0.85rem; }}
    th, td {{ text-align: left; padding: 0.6rem 0.7rem; border-bottom: 1px solid rgba(45,49,66,0.08); }}
    th {{ font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.05em; color: #5a6580; background: #fafbfc; }}
    code {{ font-family: ui-monospace, Consolas, monospace; font-size: 0.82em; }}
    .foot {{ margin-top: 1.5rem; font-size: 0.78rem; color: #5a6580; display: flex; justify-content: space-between; flex-wrap: wrap; gap: 0.5rem; }}
  </style>
</head>
<body>
  <div class="wrap">
    <p class="eyebrow">immo-paris-agent · Observabilité coûts</p>
    <h1>Suivi des coûts IA (GitHub AI Credits)</h1>
    <p class="sub">Estimation basée sur les jetons réels renvoyés par OpenCode / Copilot (1 crédit IA = 0,01 $ USD ; Copilot Pro inclut 1 500 crédits/mois).</p>

    <div class="kpis">
      <div class="card">
        <div class="kpi-label">Dernières 24 h</div>
        <div class="kpi-val">{today['ai_credits']:.2f} cr</div>
        <div class="kpi-meta">${today['cost_usd']:.4f} · {today['calls']} appel(s) · {today['listings']} annonce(s)</div>
      </div>
      <div class="card">
        <div class="kpi-label">7 derniers jours</div>
        <div class="kpi-val">{week['ai_credits']:.2f} cr</div>
        <div class="kpi-meta">${week['cost_usd']:.4f} · {week['calls']} appel(s) · {week['listings']} annonce(s)</div>
      </div>
      <div class="card">
        <div class="kpi-label">Cumul total</div>
        <div class="kpi-val">{total['ai_credits']:.2f} cr</div>
        <div class="kpi-meta">${total['cost_usd']:.4f} · {total['calls']} appel(s) · {total['listings']} annonce(s)</div>
      </div>
      <div class="card">
        <div class="kpi-label">Part mensuelle (base 1 500 cr)</div>
        <div class="kpi-val">{(week['ai_credits'] / 7.0 * 30.0 / 1500.0 * 100.0):.1f} %</div>
        <div class="kpi-meta">Projection 30 j : ~{(week['ai_credits'] / 7.0 * 30.0):.1f} cr/mois</div>
      </div>
    </div>

    <div class="card chart-box">
      <h2>Crédits IA par jour (14 derniers jours)</h2>
      <svg viewBox="0 0 {chart_w} {chart_h}" width="100%" style="max-width:{chart_w}px;height:auto;display:block;">
        <line x1="0" y1="140" x2="{chart_w}" y2="140" stroke="rgba(45,49,66,0.18)" stroke-width="1"/>
        {"".join(bar_svg_parts)}
      </svg>
    </div>

    <div class="card">
      <h2>Derniers appels IA enregistrés</h2>
      <div style="overflow-x:auto;">
        <table>
          <thead>
            <tr>
              <th>Date (UTC)</th>
              <th>Modèle</th>
              <th>Type (annonces)</th>
              <th>In / Out (+raison.)</th>
              <th>Cache Read / Write</th>
              <th>Coût estimé</th>
            </tr>
          </thead>
          <tbody>
            {table_body}
          </tbody>
        </table>
      </div>
    </div>

    <div class="foot">
      <span>Base SQLite : <code>{html.escape(storage.db_path.name)}</code></span>
      <span>Généré le {generated_at} via <code>uv run immo-agent cost-report</code></span>
    </div>
  </div>
</body>
</html>
"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(page, encoding="utf-8")
    return output_path
