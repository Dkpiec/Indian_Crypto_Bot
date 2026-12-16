#!/bin/bash
set -e

echo "=== Indian Crypto Bot Starting ==="
echo "Time: $(date -u '+%Y-%m-%d %H:%M:%S UTC')"

# Generate config.yaml from environment variables at runtime
CONFIG_PATH="${CONFIG_PATH:-/app/config.yaml}"

# Always regenerate config from env vars to ensure credentials are injected
# (the committed config.yaml has empty placeholders)
echo "Generating config.yaml from environment variables..."
cat > "$CONFIG_PATH" <<EOF
exchange:
  name: binance
  api_key: "${BINANCE_API_KEY}"
  secret_key: "${BINANCE_SECRET_KEY}"
  trading_mode: futures
  margin_mode: cross

telegram:
  enabled: true
  token: "${FREQTRADE_TELEGRAM_TOKEN}"
  chat_id: "${FREQTRADE_TELEGRAM_CHAT_ID}"

strategy:
  # DONCHIAN_1D replaced ATR_CHANNEL_2H. The channel strategy measured negative
  # expectancy in 19/19 backtested configurations (-83% to -100%), and was still
  # -69% with ALL fees removed, so no parameter change could rescue it. The 1D
  # Donchian is the archetype that survived out-of-sample validation
  # (PF 1.72-2.82, 19/19 neighbouring configs positive OOS).
  # Revert with STRATEGY_NAME=ATR_CHANNEL_2H (and STRATEGY_TIMEFRAME=2h).
  name: ${STRATEGY_NAME:-DONCHIAN_1D}
  timeframe: ${STRATEGY_TIMEFRAME:-1d}
  max_open_trades: ${MAX_OPEN_TRADES:-2}
  stake_currency: USDT
  stoploss: -0.12
  # No ceiling on R. A 1-day ATR stop is 8-12%; truncating it at 5% put the stop
  # inside daily noise on this timeframe. Protection against a large loss comes
  # from risk-based sizing (trading.risk_pct), not from capping the stop —
  # capping it would move the stop into the noise band, not reduce the risk.
  # 99, not 100: the worker validates 0 < max_position_loss_pct < 100. 99 is
  # operationally "no cap" for a stop that is never above ~15% on 1D.
  max_position_loss_pct: ${MAX_POSITION_LOSS_PCT:-99.0}
  # Per-strategy parameter overrides. Anything omitted keeps the
  # strategy's own default. Wired in bot/main.py.
  params:
    donchian_n: ${DONCHIAN_N:-20}
    exit_donchian_n: ${EXIT_DONCHIAN_N:-10}
    vol_mult: ${VOL_MULT:-1.2}
    atr_period: ${ATR_PERIOD:-14}
    sl_atr_mult: ${SL_ATR_MULT:-1.5}
    tp_r: ${TP_R:-2.5}
    max_hold_bars: ${MAX_HOLD_BARS:-10}
    trend_sma: ${TREND_SMA:-200}
    trend_mode: ${TREND_MODE:-sma200}
    exit_mode: ${EXIT_MODE:-donchian}

risk:
  max_daily_loss_pct: ${MAX_DAILY_LOSS_PCT:-5.0}
  max_consecutive_losses: ${MAX_CONSECUTIVE_LOSSES:-3}
  # 0 disables the ADX regime gate. The strategy computes ADX, so a non-zero
  # value here actually takes effect on entries.
  min_adx_for_entry: ${MIN_ADX_FOR_ENTRY:-0}
  min_volume_usdt: ${MIN_VOLUME_USDT:-100000}
  # Where the daily-loss / consecutive-loss breaker state is kept, so a
  # restart does not forget a losing streak. Blank disables persistence.
  state_path: ${RISK_STATE_PATH:-/app/persistence/risk_state.json}

pairlists:
  - method: StaticPairList
    pairs:
      - BTC/USDT:USDT
      - ETH/USDT:USDT
      - SOL/USDT:USDT
      - BNB/USDT:USDT
      - XRP/USDT:USDT
      - DOGE/USDT:USDT
      - ADA/USDT:USDT
      - AVAX/USDT:USDT
      - DOT/USDT:USDT
      - LINK/USDT:USDT
      - POL/USDT:USDT
      - UNI/USDT:USDT
      - ATOM/USDT:USDT
      - LTC/USDT:USDT
      - FIL/USDT:USDT
      - APT/USDT:USDT
      - ARB/USDT:USDT
      - OP/USDT:USDT
      - NEAR/USDT:USDT
      - SUI/USDT:USDT
      - TRX/USDT:USDT
      - WIF/USDT:USDT
      - FET/USDT:USDT
      - RENDER/USDT:USDT
      - INJ/USDT:USDT
      - TIA/USDT:USDT
      - SEI/USDT:USDT
      - JUP/USDT:USDT
      - PENDLE/USDT:USDT

trading:
  margin_per_trade: 20.0
  leverage: 5
  # Risk-normalised sizing: notional is set so that R (the stop distance the
  # worker actually places) equals risk_pct of equity. REQUIRED for this
  # strategy: sized on full_balance the same 1D signal produced 80-88%
  # drawdowns, because a daily ATR stop is 8-12% of notional rather than the
  # ~2% the old 2h strategy used — leverage silently multiplies the stop.
  # The validated figure is 2.0%. On this balance the arithmetic is floored by
  # Binance's 5 USDT minimum notional: at 2% of ~17 USDT over a ~13% 1D stop the
  # order is ~2.6 USDT and the API rejects it, so only the lowest-volatility pair
  # would ever trade. 4.0% is the smallest value at which most of the universe
  # clears the floor (18 of 29 pairs).
  # CAVEAT: drawdown scales with the risk fraction. The backtest's 24.6% maxDD on
  # the full 29-pair universe was measured at 2% risk; ~4% implies roughly 45%.
  # Set this back to 2.0 (or lower) once equity clears ~50 USDT.
  sizing_mode: ${SIZING_MODE:-risk}
  risk_pct: ${RISK_PCT:-4.0}
  use_full_balance: false
  entry_max_deviation_pct: ${ENTRY_MAX_DEVIATION_PCT:-1.0}
  entry_limit_expires_secs: ${ENTRY_LIMIT_EXPIRES_SECS:-1800}
  exit_limit_expires_secs: ${EXIT_LIMIT_EXPIRES_SECS:-1800}
  exit_retry_secs: ${EXIT_RETRY_SECS:-5}
  force_exit_order_type: MARKET
  # Floor for the ATR-derived stop distance (R). A 1xATR stop on a 2h chart can
  # be a fraction of a percent — inside noise and fees — and the take-profit is
  # sized from R, so a tiny R yields a target one wiggle reaches.
  # Take both sides of a channel break. false = long-only book.
  allow_shorts: ${ALLOW_SHORTS:-true}
  # No artificial floor on R for the 1D Donchian: 1.5xATR on a daily chart is
  # already 8-12%, well clear of noise and fees. (The 2h channel needed a 2%
  # floor because a 1xATR 2h stop could be a fraction of a percent.)
  min_stop_pct: ${MIN_STOP_PCT:-0.0}
  # Trailing DISABLED (activation also 0). A tight trail is a documented failure
  # mode for this archetype: it scratches the small number of large winners that
  # pay for the system. The worker treats trail_distance_pct <= 0 as "no trailing".
  trail_activation_pct: ${TRAIL_ACTIVATION_PCT:-0.0}
  trail_distance_pct: ${TRAIL_DISTANCE_PCT:-0.0}
  # Breakeven floor for the trailing stop, in percent above entry. Activation
  # (1.0%) is smaller than the trail distance (1.5%), so without this floor the
  # first trail stop sits BELOW entry and stops a healthy winner at a loss.
  trail_breakeven_buffer_pct: ${TRAIL_BREAKEVEN_BUFFER_PCT:-0.1}
  trail_limit_expires_secs: ${TRAIL_LIMIT_EXPIRES_SECS:-3600}

internals:
  process_throttle_secs: 5
  heartbeat_interval: 60

dry_run: "${DRY_RUN:-false}"
dry_run_wallet: "${DRY_RUN_WALLET:-1000.0}"
EOF
echo "Config generated at $CONFIG_PATH"

# Validate required env vars for live trading
if [ "${DRY_RUN:-false}" = "false" ]; then
    if [ -z "$BINANCE_API_KEY" ]; then
        echo "ERROR: BINANCE_API_KEY not set (required for live trading)"
        exit 1
    fi
    if [ -z "$BINANCE_SECRET_KEY" ]; then
        echo "ERROR: BINANCE_SECRET_KEY not set (required for live trading)"
        exit 1
    fi
    echo "Live trading mode: credentials validated"
else
    echo "Dry run mode: no credentials required"
fi

if [ -z "$FREQTRADE_TELEGRAM_TOKEN" ]; then
    echo "WARNING: FREQTRADE_TELEGRAM_TOKEN not set; Telegram disabled"
fi

# Start health check endpoint in background
python3 -c "
from http.server import HTTPServer, BaseHTTPRequestHandler
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'ok')
    def log_message(self, *a): pass
HTTPServer(('0.0.0.0', 8080), H).serve_forever()
" &
HEALTH_PID=$!
echo "Health check running on :8080 (PID=$HEALTH_PID)"

# Start the bot.
#
# Do NOT `exec` the bot: run it in the foreground of THIS shell under a trap
# so that on SIGTERM/SIGINT (Coolify restart / container stop) we:
#   1. forward the signal to the bot process so its Python signal handler
#      (worker._handle_signal -> _stop_requested=True) fires,
#   2. wait up to GRACE_SECS for the bot to release the Telegram token
#      (bot.main cancels the RPC in its finally block),
#   3. kill the bot + health-checker if they are still alive.
#
# This is what stops the old container's Telegram polling loop from outliving
# the new one and causing a 409 Conflict on the shared bot token at the next
# deploy. `exec` (the old behaviour) replaced the shell, so a trap could not
# survive and the bot was only killed by the container runtime's SIGKILL.
echo "Starting bot process..."
python3 -m bot.main &
BOT_PID=$!

# Grace period: give the bot time to stop its Telegram polling loop before
# we escalate to SIGKILL. 20s covers the 10s RPC-stop timeout + margin.
GRACE_SECS="${STOP_GRACE_SECS:-20}"

_forward_signal() {
    local sig="$1"
    echo "entrypoint: forwarding ${sig} to bot (PID ${BOT_PID}) and health-checker (PID ${HEALTH_PID})"
    kill -"${sig}" "${BOT_PID}" 2>/dev/null
    kill -"${sig}" "${HEALTH_PID}" 2>/dev/null
}

trap '_forward_signal TERM; for _ in $(seq 1 '"$GRACE_SECS"'); do kill -0 "${BOT_PID}" 2>/dev/null || break; sleep 1; done; kill -KILL "${BOT_PID}" 2>/dev/null; kill -KILL "${HEALTH_PID}" 2>/dev/null; echo "entrypoint: shutdown complete, exiting"; exit 143' TERM
trap '_forward_signal INT;  for _ in $(seq 1 '"$GRACE_SECS"'); do kill -0 "${BOT_PID}" 2>/dev/null || break; sleep 1; done; kill -KILL "${BOT_PID}" 2>/dev/null; kill -KILL "${HEALTH_PID}" 2>/dev/null; echo "entrypoint: shutdown complete, exiting"; exit 130' INT

# Wait for the bot to finish (clean stop via SIGTERM handler, or crash).
wait "${BOT_PID}"
BOT_EXIT=$?
kill "${HEALTH_PID}" 2>/dev/null
exit "${BOT_EXIT}"