"""Output writers: trades CSV, equity-curve CSV, metrics JSON and a self-contained HTML report."""

import csv
import html
import json
import os
from typing import Optional

from backtest.data import iso_utc
from backtest.metrics import full_report

TRADE_FIELDS = [
    "id", "headline_id", "headline", "source", "category", "instrument", "direction", "confidence",
    "signal_source", "signal_time", "entry_time", "exit_time", "entry_price", "exit_price", "quantity",
    "position_usd", "stop_loss", "take_profit", "reason", "gross_pnl", "fees", "pnl", "pnl_pct",
]


def write_trades_csv(result, path: str):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=TRADE_FIELDS)
        w.writeheader()
        for t in result.trades:
            d = t.to_dict()
            d["signal_time"], d["entry_time"], d["exit_time"] = (
                iso_utc(d.pop("signal_ts")), iso_utc(d.pop("entry_ts")), iso_utc(d.pop("exit_ts")))
            w.writerow({k: d[k] for k in TRADE_FIELDS})


def write_equity_csv(result, path: str):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["timestamp", "equity"])
        for ts, eq in result.equity_curve:
            w.writerow([iso_utc(ts), f"{eq:.4f}"])


# ─── HTML ───────────────────────────────────────────────────────

def _fmt(v, nd=2, suffix="") -> str:
    if v is None:
        return "n/a"
    if isinstance(v, float):
        return f"{v:,.{nd}f}{suffix}"
    return f"{v}{suffix}"


def _svg_equity(curve, w=860, h=260) -> str:
    if len(curve) < 2:
        return "<p class='muted'>Not enough points for an equity curve.</p>"
    xs = [c[0] for c in curve]
    ys = [c[1] for c in curve]
    x0, x1 = min(xs), max(xs)
    y0, y1 = min(ys), max(ys)
    if y1 == y0:
        y0, y1 = y0 - 1, y1 + 1
    pad = 36

    def px(x):
        return pad + (x - x0) / ((x1 - x0) or 1) * (w - 2 * pad)

    def py(y):
        return h - pad - (y - y0) / (y1 - y0) * (h - 2 * pad)

    # Step curve: equity only changes when a trade closes.
    pts, prev = [], None
    for x, y in curve:
        if prev is not None:
            pts.append(f"{px(x):.1f},{py(prev):.1f}")
        pts.append(f"{px(x):.1f},{py(y):.1f}")
        prev = y
    return (
        f"<svg viewBox='0 0 {w} {h}' role='img' aria-label='Equity curve' class='chart'>"
        f"<line x1='{pad}' y1='{h - pad}' x2='{w - pad}' y2='{h - pad}' class='axis'/>"
        f"<line x1='{pad}' y1='{pad}' x2='{pad}' y2='{h - pad}' class='axis'/>"
        f"<polyline fill='none' class='line' points='{' '.join(pts)}'/>"
        f"<text x='{pad}' y='{pad - 8}' class='lbl'>{y1:,.0f}</text>"
        f"<text x='{pad}' y='{h - pad + 16}' class='lbl'>{y0:,.0f}</text>"
        f"<text x='{pad}' y='{h - 8}' class='lbl'>{html.escape(iso_utc(x0))}</text>"
        f"<text x='{w - pad}' y='{h - 8}' class='lbl' text-anchor='end'>{html.escape(iso_utc(x1))}</text>"
        f"</svg>"
    )


def _table(rows, cols, labels=None) -> str:
    if not rows:
        return "<p class='muted'>No data.</p>"
    labels = labels or cols
    head = "".join(f"<th>{html.escape(l)}</th>" for l in labels)
    body = []
    for r in rows:
        tds = []
        for c in cols:
            v = r[c]
            cls = ""
            if c in ("pnl", "total_pnl") and isinstance(v, (int, float)):
                cls = " class='pos'" if v > 0 else " class='neg'" if v < 0 else ""
            tds.append(f"<td{cls}>{html.escape(_fmt(v) if isinstance(v, float) else str(v))}</td>")
        body.append("<tr>" + "".join(tds) + "</tr>")
    return f"<table><thead><tr>{head}</tr></thead><tbody>{''.join(body)}</tbody></table>"


CSS = """
:root{--bg:#fff;--fg:#1c2330;--muted:#667085;--line:#d9dee7;--pos:#0a7d4b;--neg:#b42318;--acc:#2554d1;--warn:#fff4d6;--warnfg:#7a5200}
@media (prefers-color-scheme:dark){:root{--bg:#10141c;--fg:#e6e9ef;--muted:#98a2b3;--line:#2a3140;--pos:#47c98b;--neg:#f97066;--acc:#7b9cff;--warn:#3a2f10;--warnfg:#ffd479}}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,Segoe UI,sans-serif}
main{max-width:980px;margin:0 auto;padding:24px 16px 64px}
h1{font-size:24px;margin:0 0 4px}h2{font-size:17px;margin:32px 0 8px}
.muted{color:var(--muted)}.pos{color:var(--pos)}.neg{color:var(--neg)}
.banner{background:var(--warn);color:var(--warnfg);padding:10px 14px;border-radius:6px;margin:12px 0;font-weight:600}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px;margin:14px 0}
.card{border:1px solid var(--line);border-radius:8px;padding:10px 12px}
.card b{display:block;font-size:20px}.card span{color:var(--muted);font-size:12px}
table{border-collapse:collapse;width:100%;font-size:13px;display:block;overflow-x:auto}
th,td{border-bottom:1px solid var(--line);padding:5px 8px;text-align:left;white-space:nowrap}
th{color:var(--muted);font-weight:600}
.chart{width:100%;height:auto;border:1px solid var(--line);border-radius:8px}
.chart .axis{stroke:var(--line)}.chart .line{stroke:var(--acc);stroke-width:2}.chart .lbl{fill:var(--muted);font-size:11px}
code{background:var(--line);padding:1px 5px;border-radius:4px}
"""


def render_html(result, title: str = "Squawk Box backtest", params: Optional[dict] = None) -> str:
    rep = full_report(result)
    s = rep["summary"]
    c = result.config
    pf = "n/a" if s["profit_factor"] is None else f"{s['profit_factor']:.2f}"
    cards = [
        ("Trades", str(s["trades"])), ("Win rate", f"{s['win_rate_pct']:.1f}%"), ("Profit factor", pf),
        ("Expectancy / trade", f"${s['expectancy']:,.2f}"), ("Total P&L", f"${s['total_pnl']:,.2f}"),
        ("Return", f"{s['return_pct']:.2f}%"), ("Max drawdown", f"${s['max_drawdown']:,.2f} ({s['max_drawdown_pct']:.2f}%)"),
        ("Sharpe (daily, ann.)", _fmt(s["sharpe_daily"])), ("Sharpe (per trade)", _fmt(s["sharpe_per_trade"])),
        ("Fees paid", f"${s['fees_paid']:,.2f}"), ("Avg hold", f"{s['avg_hold_min']:.1f} min"),
        ("Ending equity", f"${s['ending_equity']:,.2f}"),
    ]
    cards_html = "".join(f"<div class='card'><b>{html.escape(v)}</b><span>{html.escape(k)}</span></div>" for k, v in cards)
    banner = ("<div class='banner'>SYNTHETIC SAMPLE DATA - generated by a script, not real market history. "
              "These numbers demonstrate the harness and say nothing about profitability.</div>"
              if result.synthetic else "")
    assumptions = (
        f"fee {c.fee_bps:g} bps per side, slippage {c.slippage_bps:g} bps on market fills, latency {c.latency_sec:g}s, "
        f"signals: {c.signal_mode}"
        + (f" (confidence cap {c.rules_confidence_cap:g})" if c.signal_mode == "rules" else "")
        + ". Fills at the next bar open; when a stop and a target are both touched in one bar the stop fills first."
    )
    trades_rows = [
        {"entry": iso_utc(t.entry_ts), "instrument": t.instrument, "direction": t.direction,
         "category": t.category, "source": t.source, "entry_price": round(t.entry_price, 4),
         "exit_price": round(t.exit_price, 4), "reason": t.reason, "pnl": round(t.pnl, 2), "headline": t.headline[:90]}
        for t in result.trades
    ]
    cnt = result.counters
    counters_html = " &middot; ".join(f"{html.escape(k)}: {v}" for k, v in cnt.items())
    rej_html = " &middot; ".join(f"{html.escape(k)}: {v}" for k, v in sorted(result.rejections.items())) or "none"
    params_html = ""
    if params:
        params_html = "<p class='muted'>" + " &middot; ".join(
            f"{html.escape(str(k))}=<code>{html.escape(str(v))}</code>" for k, v in params.items()) + "</p>"
    breakdown_cols = ["trades", "win_rate_pct", "total_pnl", "expectancy", "profit_factor"]
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title><style>{CSS}</style></head>
<body><main>
<h1>{html.escape(title)}</h1>
<p class="muted">{html.escape(assumptions)}</p>{params_html}
{banner}
<div class="cards">{cards_html}</div>
<h2>Equity curve</h2>{_svg_equity(result.equity_curve)}
<h2>By category</h2>{_table(rep['by_category'], ['category'] + breakdown_cols)}
<h2>By source</h2>{_table(rep['by_source'], ['source'] + breakdown_cols)}
<h2>By instrument</h2>{_table(rep['by_instrument'], ['instrument'] + breakdown_cols)}
<h2>Pipeline</h2><p class="muted">{counters_html}</p><p class="muted">Risk rejections: {rej_html}</p>
<h2>Trades</h2>{_table(trades_rows, list(trades_rows[0].keys())) if trades_rows else "<p class='muted'>No trades.</p>"}
<p class="muted">Past performance of a simulation is not a prediction. Max drawdown is measured on the realised equity curve (after each close).</p>
</main></body></html>
"""


def write_outputs(result, out_dir: str, params: Optional[dict] = None) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    paths = {
        "trades_csv": os.path.join(out_dir, "trades.csv"),
        "equity_csv": os.path.join(out_dir, "equity_curve.csv"),
        "metrics_json": os.path.join(out_dir, "metrics.json"),
        "report_html": os.path.join(out_dir, "report.html"),
    }
    write_trades_csv(result, paths["trades_csv"])
    write_equity_csv(result, paths["equity_csv"])
    with open(paths["metrics_json"], "w", encoding="utf-8") as fh:
        json.dump(full_report(result), fh, indent=2)
    with open(paths["report_html"], "w", encoding="utf-8") as fh:
        fh.write(render_html(result, params=params))
    return paths
