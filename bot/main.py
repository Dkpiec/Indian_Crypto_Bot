"""
Main entry point for Indian_Crypto_Bot.
Loads config, initializes exchange/strategy/wallets/RPC, starts worker loop.
"""

import asyncio
import logging
import sys

from config.loader import load_config
from exchange.binance_papi import BinancePapiExchange
from strategy.loader import load_strategy
from wallets.wallets import Wallets
from rpc.telegram import TelegramRPC
from bot.worker import BotWorker


def apply_config_to_strategy(strategy, strategy_conf: dict) -> list:
    """Apply `strategy:` config onto a strategy instance.

    Copies the freqtrade-style scalar attributes and then merges the per-strategy
    `params` mapping over the strategy's own defaults. Returns the list of param
    keys that were overridden (empty when none), so the caller can log it.

    Extracted from main() so it can be tested without booting the whole bot.
    """
    strategy_conf = strategy_conf or {}
    for key in ("timeframe", "max_open_trades", "stake_currency", "stoploss"):
        if key in strategy_conf:
            setattr(strategy, key, strategy_conf[key])

    overrides = strategy_conf.get("params") or {}
    if not isinstance(overrides, dict) or not overrides:
        return []
    merged = dict(getattr(strategy, "params", {}) or {})
    merged.update(overrides)
    strategy.params = merged
    return sorted(overrides)


def setup_logging() -> None:
    """Configure structured logging with console output."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[logging.StreamHandler(sys.stdout)],
    )
    # Suppress noisy libraries
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("requests").setLevel(logging.WARNING)


def main() -> None:
    """Initialize and run the trading bot."""
    setup_logging()
    logger = logging.getLogger(__name__)

    logger.info("Indian Crypto Bot starting...")

    # 1. Load configuration
    try:
        config = load_config()
        logger.info("Configuration loaded successfully")
    except Exception as e:
        logger.error(f"Failed to load config: {e}")
        sys.exit(1)

    # 2. Initialize exchange
    exchange_config = config.get("exchange", {})
    dry_run = config.get("dry_run", False)
    exchange = BinancePapiExchange(
        api_key=exchange_config.get("api_key", ""),
        secret_key=exchange_config.get("secret_key", ""),
        dry_run=dry_run,
    )

    # 3. Load strategy
    strategy_name = config.get("strategy", {}).get("name", "ATR_CHANNEL_2H")
    try:
        strategy_cls = load_strategy(strategy_name)
        strategy = strategy_cls()
        # Override strategy params from config if provided
        strategy_params_config = config.get("strategy", {})
        overridden = apply_config_to_strategy(strategy, strategy_params_config)
        if overridden:
            logger.info(f"Strategy params overridden from config: {', '.join(overridden)}")
        logger.info(f"Strategy loaded: {strategy.name} (timeframe={strategy.timeframe})")
    except Exception as e:
        logger.error(f"Failed to load strategy {strategy_name}: {e}")
        sys.exit(1)

    # 4. Initialize wallets
    wallets = Wallets(
        exchange=exchange,
        dry_run=dry_run,
        dry_run_wallet=config.get("dry_run_wallet", 1000.0),
    )

    # 5. Initialize Telegram RPC — only when a token is actually present.
    # An empty token must disable the RPC (trading continues) rather than
    # constructing a TelegramRPC that raises on start() and takes the whole
    # bot down with it.
    telegram_config = config.get("telegram", {})
    rpc_manager = None
    tg_token = (telegram_config.get("token") or "").strip()
    tg_chat = str(telegram_config.get("chat_id", ""))
    if tg_token and tg_chat:
        rpc_manager = TelegramRPC(token=tg_token, chat_id=tg_chat)
        logger.info("Telegram RPC enabled")
    else:
        logger.warning("Telegram token/chat_id empty — RPC command interface disabled; trading loop still runs")

    # 6. Create and start worker
    worker = BotWorker(
        config=config,
        exchange=exchange,
        strategy=strategy,
        wallets=wallets,
        rpc_manager=rpc_manager,
    )

    # Link worker to RPC so commands can control it
    if rpc_manager:
        rpc_manager.bot_worker = worker

    # Run async Telegram RPC alongside sync worker loop.
    # worker.start() is blocking/sync, so it MUST run in a separate thread;
    # otherwise it blocks the asyncio event loop and Telegram update callbacks
    # (which are coroutines on that loop) can never be processed.
    import threading

    # Supervisor around the worker thread: if it dies (e.g. an unexpected
    # exception in the loop's finally block) we restart it with backoff
    # instead of letting the whole bot exit. The Telegram RPC loop stays up.
    _worker_thread_holder = {}

    async def _run_worker_once() -> None:
        t = threading.Thread(target=worker.start, daemon=True)
        _worker_thread_holder["t"] = t
        t.start()
        while t.is_alive():
            await asyncio.sleep(1)

    async def run_with_telegram():
        if rpc_manager:
            await rpc_manager.start()
        try:
            backoff = 5
            while not worker._stop_forever:
                # SIGTERM/SIGINT (Coolify restart) → worker._handle_signal
                # sets _stop_requested. Release the Telegram token BEFORE
                # the process exits: cancel the polling loop here so the
                # next container's getUpdates does not race a still-polling
                # old instance (the 409 Conflict seen on every deploy).
                if worker._stop_requested:
                    logger.info("Stop requested — releasing Telegram token before exit")
                    break
                try:
                    await _run_worker_once()
                    backoff = 5  # clean stop — no restart
                    break
                except Exception as e:
                    logger.error(f"Worker thread crashed: {e}", exc_info=True)
                    if rpc_manager:
                        try:
                            rpc_manager.send_message(f"⚠️ *Worker crashed, restarting in {backoff}s*")
                        except Exception:
                            pass
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 120)
        finally:
            if rpc_manager:
                try:
                    await asyncio.wait_for(rpc_manager.stop(), timeout=10)
                except Exception as e:
                    logger.warning(f"Telegram RPC stop timed out/failed: {e}")

    try:
        asyncio.run(run_with_telegram())
    except KeyboardInterrupt:
        logger.info("Keyboard interrupt received")
    except Exception as e:
        logger.error(f"Fatal error: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()