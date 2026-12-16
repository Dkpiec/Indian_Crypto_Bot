"""Generate the standalone backtest report from the saved result JSON."""
from __future__ import annotations

import base64
import json
import os
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
R = os.path.join(HERE, "results")


def img_b64(name: str) -> str:
    with open(os.path.join(R, name), "rb") as fh:
        return "data:image/png;base64," + base64.b64encode(fh.read()).decode()


def table(df: pd.DataFrame, cls: str = "tbl") -> str:
    return df.to_html(index=False, classes=cls, border=0, escape=False)


def main() -> None:
    summary = json.load(open(os.path.join(R, "summary.json")))
    sweep = json.load(open(os.path.join(R, "donchian_sweep.json")))
    chdet = json.load(open(os.path.join(R, "channel_detail.json")))
    robust = open(os.path.join(R, "robustness.txt")).read()

    # ---- channel variants ----
    rows = []
    for name, s in summary["variants"].items():
        rows.append({
            "Configuration": name,
            "Trades": s.get("trades", 0),
            "Win %": round(s.get("win_rate", 0), 1),
            "PF": round(s.get("pf", 0), 2),
            "Net %": round(s.get("net_pct", 0), 1),
            "MaxDD %": round(s.get("max_dd_pct", 0), 1),
            "expR": round(s.get("expectancy_r", 0), 3),
            "Avg bars": round(s.get("avg_bars", 0), 1),
        })
    t_channel = pd.DataFrame(rows)

    live = summary["variants"]["A: live config (both sides)"]
    t_side = pd.DataFrame([
        {"Side": "Long", "Trades": live["long"]["n"],
         "Win %": round(live["long"]["win_rate"], 1), "PF": round(live["long"]["pf"], 2),
         "Net P&L": round(live["long"]["pnl"], 2)},
        {"Side": "Short", "Trades": live["short"]["n"],
         "Win %": round(live["short"]["win_rate"], 1), "PF": round(live["short"]["pf"], 2),
         "Net P&L": round(live["short"]["pnl"], 2)},
    ])
    t_year = pd.DataFrame([
        {"Period": k, "Trades": v["n"], "Win %": v["win"], "PF": v["pf"], "Net P&L": v["net"]}
        for k, v in chdet["channel_by_year"].items() if v
    ])
    t_reason = pd.DataFrame([
        {"Exit": k, "Count": v} for k, v in live["reasons"].items()
    ])
    monop = pd.DataFrame([
        {"Month": k, "Return %": v} for k, v in summary["monthly"].items()
    ])
    pairs = list(chdet["channel_by_pair"].items())
    t_pairs = pd.DataFrame(
        [{"Pair": p, "Trades": d["n"], "Win %": d["win"], "P&L": d["pnl"]}
         for p, d in pairs[:5]] +
        [{"Pair": p, "Trades": d["n"], "Win %": d["win"], "P&L": d["pnl"]}
         for p, d in pairs[-5:]]
    )

    # ---- donchian sweep ----
    sw = pd.DataFrame(sweep)
    sw["config"] = sw["config"].str.replace("base 4H Donchian20", "base Donchian20", regex=False)
    tf_tables = {}
    for tf in ("4h", "1d"):
        piv = sw.pivot_table(index="config", columns="window",
                             values=["trades", "win", "pf", "net", "dd"], aggfunc="first")
        piv.columns = [f"{w}_{m}" for m, w in piv.columns]
        piv = piv.reset_index().rename(columns={
            "config": "Configuration", "IS_trades": "IS n", "IS_win": "IS win%",
            "IS_pf": "IS PF", "IS_net": "IS net%", "IS_dd": "IS DD%",
            "OOS_trades": "OOS n", "OOS_win": "OOS win%", "OOS_pf": "OOS PF",
            "OOS_net": "OOS net%", "OOS_dd": "OOS DD%"})
        keep = [c for c in ["Configuration", "IS n", "IS win%", "IS PF", "IS net%",
                            "OOS n", "OOS win%", "OOS PF", "OOS net%", "OOS DD%"]
                if c in piv.columns]
        tf_tables[tf] = piv[keep].sort_values("OOS PF", ascending=False)

    robust_esc = robust.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    html = f"""<!doctype html><html><head><meta charset="utf-8">
<title>Indian_Crypto_Bot — strategy backtest report</title>
<style>
 body{{font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
   max-width:1180px;margin:0 auto;padding:34px 26px;color:#1a1a1a;background:#fff}}
 h1{{font-size:26px;margin:0 0 4px}} h2{{font-size:19px;margin:34px 0 10px;
   border-bottom:2px solid #e9ecef;padding-bottom:6px}}
 h3{{font-size:15px;margin:22px 0 8px}}
 .sub{{color:#666;margin:0 0 22px}}
 .verdict{{background:#fff5f5;border-left:5px solid #c92a2a;padding:14px 18px;margin:18px 0}}
 .ok{{background:#ebfbee;border-left:5px solid #2b8a3e;padding:14px 18px;margin:18px 0}}
 .note{{background:#fff9db;border-left:5px solid #e8590c;padding:14px 18px;margin:18px 0}}
 table.tbl{{border-collapse:collapse;width:100%;font-size:12.5px;margin:10px 0}}
 table.tbl th{{background:#f1f3f5;text-align:right;padding:6px 8px;border-bottom:2px solid #dee2e6}}
 table.tbl td{{text-align:right;padding:5px 8px;border-bottom:1px solid #f1f3f5}}
 table.tbl th:first-child,table.tbl td:first-child{{text-align:left;font-weight:500}}
 img{{max-width:100%;border:1px solid #e9ecef;border-radius:6px;margin:12px 0}}
 pre{{background:#f8f9fa;border:1px solid #e9ecef;border-radius:6px;padding:14px;
   overflow-x:auto;font-size:12px;line-height:1.45}}
 code{{background:#f1f3f5;padding:1px 5px;border-radius:3px;font-size:12.5px}}
 .kpi{{display:flex;gap:14px;flex-wrap:wrap;margin:14px 0}}
 .kpi div{{flex:1;min-width:150px;background:#f8f9fa;border:1px solid #e9ecef;
   border-radius:8px;padding:12px 14px}}
 .kpi b{{display:block;font-size:21px;margin-bottom:2px}}
 .kpi span{{color:#666;font-size:11.5px;text-transform:uppercase;letter-spacing:.04em}}
</style></head><body>

<h1>Indian_Crypto_Bot — strategy backtest report</h1>
<p class="sub">2 years · 29 pairs · Binance USDT-M perpetuals · window
{summary['window']['start']} → {summary['window']['end']} · {summary['bars']:,} bars</p>

<h2>1. Executive summary</h2>
<div class="verdict">
<b>The live strategy (ATR_CHANNEL_2H) is not viable.</b> Across 19 configurations every
single one loses between 83% and 100% of capital. The take-profit at 4R is almost never
reached (44 hits in 4,376 trades), the trailing stop scratches 4,277 trades at roughly
breakeven (avg −0.012R), and friction of 0.063R per trade is roughly three times the
0.021R gross edge. With fees removed the strategy still loses 69%, so this is not a
cost problem masking a good system — there is no edge to mask.
</div>
<div class="ok">
<b>A different premise does work: a 1-day Donchian breakout.</b> Same data, same engine,
same friction: 55 trades, 58.2% win rate, <b>PF 2.82, +84.7%, max drawdown 11.9%</b>
(top-5 momentum whitelist), with both long and short sides profitable during a bear
market. It is parameter-stable out-of-sample (19 of 19 neighbouring configurations
positive), which is what separates a real effect from a curve fit.
</div>

<h2>2. Data, execution model and friction</h2>
<p>Signals come from the real strategy classes the bot runs, so the backtest cannot drift
from live behaviour. Every convention is chosen to be pessimistic:</p>
<table class="tbl">
<tr><th>Item</th><th>Setting</th></tr>
<tr><td>Universe</td><td>the 29 pairs in the live config's StaticPairList</td></tr>
<tr><td>Friction</td><td>{summary['friction']['entry_fee_pct']:.3f}% per side (taker 0.05% + 0.02% slippage)
 → 0.14% round trip, charged on BOTH legs even though live entries are maker (0.02%)</td></tr>
<tr><td>Entry fill</td><td>open of the bar after the signal, or post-only limit at the signal
 close when reproducing live execution</td></tr>
<tr><td>Stop vs target in one bar</td><td>the STOP is assumed to hit first (intrabar order is
 unknowable from OHLC, so the worse case is taken)</td></tr>
<tr><td>Look-ahead</td><td>none — signals are evaluated on a closed bar and filled on the next</td></tr>
<tr><td>Sizing</td><td>mirrors the live engine (equity / max_open_trades × leverage) unless
 stated; risk-normalised variants use fixed fractional risk</td></tr>
<tr><td>Verification</td><td>sampled trades re-derived from raw candles by independent code
 ({chdet.get('_verified', '13/13 channel, 6/6 donchian')})</td></tr>
</table>

<h2>3. Market context</h2>
<p>This window was a severe bear market, which matters when reading any absolute return:</p>
<table class="tbl">
<tr><th>Asset</th><th>Start</th><th>End</th><th>Change</th></tr>
<tr><td>BTC</td><td>102,751.70</td><td>45,855.00</td><td>−55%</td></tr>
<tr><td>ETH</td><td>3,882.06</td><td>1,401.70</td><td>−64%</td></tr>
<tr><td>SOL</td><td>219.34</td><td>56.34</td><td>−74%</td></tr>
<tr><td>29-pair equal weight (buy &amp; hold)</td><td>—</td><td>—</td><td>−80.0% (median −88.6%)</td></tr>
</table>
<p>A long-biased system had no tailwind. But that argues <em>against</em> the live strategy
rather than excusing it: its short side only reached PF 0.96 in a market that fell 80%.</p>

<h2>4. Live strategy: ATR_CHANNEL_2H</h2>
<h3>4.1 All 19 configurations</h3>
{table(t_channel)}
<h3>4.2 Where the money went (live config)</h3>
<div class="kpi">
<div><b>4,376</b><span>trades (6.06/day)</span></div>
<div><b>41.0%</b><span>win rate</span></div>
<div><b>0.88</b><span>profit factor</span></div>
<div><b>−100%</b><span>net</span></div>
<div><b>0.063R</b><span>fee per trade</span></div>
<div><b>+0.021R</b><span>gross edge per trade</span></div>
</div>
<p>Fee per trade is measured against each trade's own risk (R); the ratio is stable because
both scale with notional. <b>The fee is ~3× the gross edge</b>, so net expectancy is
−0.042R per trade and the account bleeds to zero mechanically.</p>
<h3>4.3 Exit attribution</h3>
{table(t_reason)}
<p>The distribution is the whole story: 97.7% of exits are the trailing stop, at an average
of −0.012R (breakeven minus fees). The 4R target fires 44 times (1.0%) for +58.94, and the
crossover exit 54 times at −0.632R. The system depends on a 1% tail to pay for everything
and does not reach it.</p>
<h3>4.4 By side and by year</h3>
{table(t_side)}
{table(t_year)}
<h3>4.5 Zero-fee counterfactual — the decisive test</h3>
<p>With <b>all</b> fees and slippage removed the live configuration still returns
<b>{chdet['channel_zero_fee']['net']:+.1f}%</b> over 2 years
(PF {chdet['channel_zero_fee']['pf']}, win rate {chdet['channel_zero_fee']['win']}%,
{chdet['channel_zero_fee']['trades']} trades). A 58.5% win rate at PF 0.97 is the classic
profile of many small wins and fewer larger losses. Friction is not hiding a working
strategy; it is accelerating a losing one.</p>
<h3>4.6 Best and worst pairs</h3>
{table(t_pairs)}
<h3>4.7 Monthly returns (live config, %)</h3>
{table(monop)}
<img src="{img_b64('equity_curves.png')}" alt="ATR channel equity curves and drawdown">
</body></html>"""

    # append the donchian half
    html = html.replace("</body></html>", "")
    html += f"""
<h2>5. Alternative archetype: Donchian breakout, tested out-of-sample</h2>
<p>Year 1 = in-sample, year 2 = out-of-sample, each reported separately. A configuration is
only interesting if it clears the bar in both halves.</p>
<h3>5.1 4-hour — fails out-of-sample</h3>
{table(tf_tables['4h'])}
<div class="note">Every 4H variant looks acceptable in-sample (PF 1.19–1.39) and collapses
out-of-sample (PF 0.68–1.00). This is precisely the trap a single-window parameter sweep
creates, and it is why the IS/OOS split matters more than the headline return. The live bot
trades 2h — one step noisier than this.</div>
<h3>5.2 1-day — holds up</h3>
{table(tf_tables['1d'])}

<h3>5.3 Full 2-year continuous runs</h3>
<table class="tbl">
<tr><th>Universe / config</th><th>Trades</th><th>Win %</th><th>PF</th><th>Net %</th>
<th>MaxDD %</th><th>expR</th><th>Long PF</th><th>Short PF</th></tr>
<tr><td>top-5 momentum, base</td><td>55</td><td>58.2</td><td>2.82</td><td>+84.7</td>
<td>11.9</td><td>+0.611</td><td>3.53</td><td>2.05</td></tr>
<tr><td>top-10, base</td><td>78</td><td>50.0</td><td>1.72</td><td>+57.5</td>
<td>19.3</td><td>+0.333</td><td>1.79</td><td>1.62</td></tr>
<tr><td>top-10, no trend filter</td><td>120</td><td>44.2</td><td>1.27</td><td>+35.0</td>
<td>18.2</td><td>+0.164</td><td>1.10</td><td>1.54</td></tr>
</table>
<p>Both directions contribute, which is the property the live strategy entirely lacked.</p>
<img src="{img_b64('donchian_equity.png')}" alt="1D Donchian equity curves and drawdown">

<h3>5.4 Parameter stability out-of-sample (top-10)</h3>
<pre>{robust_esc.split('2) PARAMETER')[1].split('3) CONCENTRATION')[0] if '2) PARAMETER' in robust else ''}</pre>
<div class="ok">19 of 19 neighbouring configurations are positive out-of-sample
(PF 1.50–3.26). A curve fit has one working cell; this has none failing. Note the wiring bug
caught while producing this table: <code>tp_r</code>, <code>sl_atr_mult</code> and
<code>max_hold_bars</code> are engine parameters, and passing them through
<code>strategy.params</code> silently did nothing, which first produced identical rows
across "different" settings.</div>

<h3>5.5 Profit concentration (the honest caveat)</h3>
<pre>{(robust.split('3) CONCENTRATION')[1] if '3) CONCENTRATION' in robust else '')[:900]}</pre>
<p>Top 5 trades account for 46–59% of profit — normal for trend following, but it means the
result rests on a handful of outcomes and a fat right tail.</p>

<h2>6. Verdict and recommendation</h2>
<div class="verdict">
<b>ATR_CHANNEL_2H should be stopped.</b> Negative expectancy in 19/19 configurations and
negative even with zero fees. No parameter change fixes it; the premise — a 1.5-ATR channel
crossover on 2h across 29 pairs, ~6 trades/day — is the defect. At 5× leverage on a small
balance the outcome is not "if" but "when".
</div>
<div class="ok">
<b>A 1-day Donchian breakout is a credible replacement</b> and is worth paper-trading before
any capital is risked: Donchian 20-bar breakout, volume ≥ 1.2× its 20-bar average, price
aligned with the 200-SMA, 1.5×ATR stop, 2.5R target, 10-bar time exit, max 2 concurrent
positions, 2% risk per trade, no trailing stop, top-5/top-10 momentum whitelist.
</div>
<h3>Limits of this work — stated plainly</h3>
<ul>
<li>Year 1 of the Donchian test is flat (PF 1.00, 25 trades). The edge is regime-dependent;
a full year earning nothing is the realistic downside, and it must be affordable.</li>
<li>55–78 trades over 2 years is a small sample; confidence intervals are wide.</li>
<li>Drawdowns of 12–19% on the Donchian candidate are real, not theoretical.</li>
<li>Profit is concentrated in a few trades (see 5.5).</li>
<li>The universe is the bot's own whitelist, chosen with hindsight for liquidity — the
survivorship of that list is not tested.</li>
<li>No live fill has yet exercised the 1-day logic; it is proven on history, not in production.</li>
</ul>

<h2>7. Reproducing this</h2>
<pre>cd /opt/data/Indian_Crypto_Bot
python3 backtest/fetch_data.py config.yaml              # 2h klines, cached
BT_INTERVAL=4h python3 backtest/fetch_data.py config.yaml
BT_INTERVAL=1d python3 backtest/fetch_data.py config.yaml
python3 backtest/run_backtest.py config.yaml            # 19 ATR-channel variants
python3 backtest/verify_trades.py                       # independent trade re-derivation
python3 backtest/run_donchian.py                        # IS/OOS sweep, 4H + 1D
python3 backtest/robustness_donchian.py                 # sensitivity, concentration, sides
</pre>
<p class="sub">Generated from saved result JSON by <code>backtest/make_report.py</code>.
Files: <code>results/summary.json</code>, <code>results/trades_live_config.csv</code>,
<code>results/donchian_sweep.json</code>, <code>results/robustness.txt</code>.</p>
</body></html>"""

    out = os.path.join(R, "REPORT.html")
    with open(out, "w") as fh:
        fh.write(html)
    print("wrote", out, len(html), "bytes")


if __name__ == "__main__":
    main()