import os
import asyncio

from telegram import Bot
from telegram.ext import Application, CommandHandler, MessageHandler, filters
from messenger_bot.telegram_commands import make_handlers, make_orders_handler, make_help_handler
from messenger_bot.auth import install_auth_guard

from crypto.config import load_config
from crypto.binance.futures_market_api import BinanceFuturesMarketApi
from crypto.binance.futures_trader import BinanceFuturesTrader
from crypto.binance.user_stream import UserDataStream

from crypto.orders.service import OrderService, RiskConfig
from crypto.orders.fill_notifier import handle_user_stream_message

from crypto.jobs import ReportState, FuturesReporterJob, PnlReporterJob, OkxPnlReporterJob, JobGroup, FuturesDbJob, DrawdownGuard
from crypto.okx.futures_market_api import OkxFuturesMarketApi
from crypto.okx.compat_trader import OkxCompatTrader
from crypto.okx.http_client import OkxHttpClient
from crypto.exchange_router import ExchangeRouter
from crypto.market_data.position_watchlist import PositionWatchlistSync

from messenger_bot import (
    TelegramBot,
    make_text_router,
    make_trade_text_handler,
    make_freq_text_handler,
    make_sl_tp_handler,
    make_watchlist_handler,
    make_signal_handler,
    make_strategy_handler,
    make_strategy_cmd,
    make_drawdown_handler,
    make_close_handler,
    make_autolist_handler,
    make_liqtrap_handler,
    make_cex_cmd,
)
from crypto.orders.sl_tp_monitor import SlTpMonitor
from crypto.market_data import Watchlist, OhlcvStore, OhlcvJob, LiquidationStream, Ohlcv5mRepository, Ohlcv5mDbJob, DEFAULT_SYMBOLS
from strategies import MomentumBurst, RsiReversal, EmaCross, LevelAware, LiquidationTrap, ChronosStrategy
from crypto.strategies import StrategyRunner, SignalExecutor
from crypto.strategies.trade_logger import TradeLogger

async def main():
    cfg = load_config()

    # messenger (send용)
    tg_client = Bot(cfg.telegram_token)
    messenger = TelegramBot(tg_client)

    state = ReportState()
    
    # command listener (receive용)
    app = Application.builder().token(cfg.telegram_token).build()
    # 모든 명령/메시지는 ALLOWED_USER_IDS 사용자만 (그 외는 응답 없이 차단)
    install_auth_guard(app)
    start_cmd, stop_cmd = make_handlers(state, messenger)

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("stop", stop_cmd))

    await messenger.post_message(cfg.telegram_chat_id, "🤖 Reporter started")

    binance_trader = BinanceFuturesTrader(
    api_key=os.getenv("BINANCE_API_KEY"),
    api_secret=os.getenv("BINANCE_API_SECRET"),
    )

    # OKX 주문/조회 (바이낸스 호환 인터페이스) — OKX_API_KEY가 있을 때만
    okx_base_url = os.getenv("OKX_BASE_URL", "https://www.okx.com")
    okx_trader = None
    if os.getenv("OKX_API_KEY"):
        okx_trader = OkxCompatTrader(
            api_key=os.getenv("OKX_API_KEY"),
            api_secret=os.getenv("OKX_API_SECRET"),
            passphrase=os.getenv("OKX_API_PASSPHRASE"),
            base_url=okx_base_url,
            simulated=os.getenv("OKX_SIMULATED", "0") == "1",
        )

    # /cex 로 선택한 거래소로 주문 경로를 넘기는 라우터.
    # 주문·시그널 진입·TP/SL·close·/orders·체결 추적은 모두 trader(=라우터)를 사용한다.
    trader = ExchangeRouter({"binance": binance_trader, "okx": okx_trader})

    risk = RiskConfig(
        max_usdt_per_order=float(os.getenv("MAX_USDT_PER_ORDER")),
    )

    # trade logger (진입했던 거래소에서 userTrades 폴링)
    trade_logger = TradeLogger(trader=trader, messenger=messenger, chat_id=cfg.telegram_chat_id)
    await trade_logger.start()

    # (A) 체결 알림: user stream
    uds = UserDataStream(
        api_key=os.getenv("BINANCE_API_KEY"),
        rest_base=os.getenv("BINANCE_BASE_URL", "https://fapi.binance.com"),
        ws_base="wss://fstream.binance.com/ws",
    )

    async def on_user_stream(msg: dict):
        await handle_user_stream_message(msg, messenger, cfg.telegram_chat_id)

    await uds.start(on_user_stream)

    # (B) 가격/리포트 잡
    market_api = BinanceFuturesMarketApi()

    price_job = FuturesReporterJob(
        symbol=cfg.symbol,
        messenger=messenger,
        state=state,
        market_api=market_api
     ) 
    #await price_job.start(cfg.telegram_chat_id)
    
    pnl_job = PnlReporterJob(
        trader=binance_trader,
        messenger=messenger,
        state=state,
        market_api=market_api,  # ✅ 추가
    )
    await pnl_job.start(cfg.telegram_chat_id)

    # (B-0) OKX 선물 계좌 리포트 (OKX_API_KEY가 있을 때만, 바이낸스와 같은 포맷/주기)
    okx_pnl_job = None
    if okx_trader:
        okx_pnl_job = OkxPnlReporterJob(
            trader=okx_trader.base,  # 원본 OKX 클라이언트 (리포트/DB는 OKX 형식 그대로 사용)
            messenger=messenger,
            state=state,
            market_api=OkxFuturesMarketApi(base_url=okx_base_url),
        )
        await okx_pnl_job.start(cfg.telegram_chat_id)
    report_jobs = JobGroup(pnl_job, okx_pnl_job)

    # (B-0.5) 선물 계좌 스냅샷/펀딩비 DB 저장 (1시간마다, 손익 분해용)
    futures_db_job = FuturesDbJob(sources=[pnl_job, okx_pnl_job])
    await futures_db_job.start()

    # (B-1) 드로우다운 가드 — 거래소별로 각자의 시작 마진 기준 (drawdown on/off는 공통)
    drawdown_guards = []
    for t in (binance_trader, okx_trader):
        if t is None:
            continue
        g = DrawdownGuard(
            trader=t,
            messenger=messenger,
            chat_id=cfg.telegram_chat_id,
            threshold_usdt=float(os.getenv("DRAWDOWN_THRESHOLD_USDT", "200")),
            state=state,
        )
        await g.start()
        drawdown_guards.append(g)

    # trade handler 생성
    order_service = OrderService(trader, risk)
    trade_handler = make_trade_text_handler(order_service, messenger, state=state)

    # freq 텍스트 핸들러 (주기 변경)
    freq_handler = make_freq_text_handler(
        state=state,
        price_job=None,  # price_job은 안씀
        pnl_job=report_jobs,  # 바이낸스 + OKX 리포트 주기 동시 변경
        messenger=messenger,
        chat_id_getter=lambda u: str(u.effective_chat.id),
    )

    # sl/tp 모니터 & 핸들러
    sl_tp_monitor = SlTpMonitor(trader=trader, messenger=messenger, poll_interval=5.0)
    await sl_tp_monitor.start()
    sl_tp_handler = make_sl_tp_handler(sl_tp_monitor, messenger)

    # (C) OHLCV 워치리스트 & 잡
    watchlist = Watchlist(
        os.getenv("WATCHLIST_SYMBOLS", "BTCUSDT,ETHUSDT").split(",")
    )
    # 자동 진입(자동매매) 허용 심볼 (워치리스트의 부분집합).
    # 시그널 탐지/알림은 watchlist 전체 대상이며, autolist는 자동매매 실행 여부만 게이팅한다.
    autolist = Watchlist(
        os.getenv("AUTOLIST_SYMBOLS", "").split(",") if os.getenv("AUTOLIST_SYMBOLS") else []
    )
    # 양쪽 거래소 보유 포지션 심볼 자동 추가/제거 (5분마다)
    position_wl_sync = PositionWatchlistSync(
        watchlist, {"binance": binance_trader, "okx": okx_trader}
    )
    await position_wl_sync.start()

    ohlcv_store = OhlcvStore(max_len=7680)  # 512 × 15min봉 확보 (Chronos용)
    # 캔들 데이터 거래소는 /cex 선택을 따름 (전환 시 전체 재로딩)
    ohlcv_job = OhlcvJob(
        watchlist=watchlist,
        store=ohlcv_store,
        exchange_getter=lambda: trader.active,
        okx_base_url=okx_base_url,
    )
    await ohlcv_job.start()
    wl_handler = make_watchlist_handler(watchlist, ohlcv_job, autolist=autolist)

    # (C-1) 5분봉 로컬 DB 영구 저장 — 바이낸스·OKX 각각, /cex 선택과 무관하게 항상 동작
    # 대상 = DB_OHLCV_SYMBOLS(기본 BTC/ETH/XRP) ∪ 워치리스트(보유 포지션 자동 추가분 포함)
    db_symbols = os.getenv("DB_OHLCV_SYMBOLS", ",".join(DEFAULT_SYMBOLS)).split(",")
    ohlcv_db = Ohlcv5mRepository()
    ohlcv_db_job = Ohlcv5mDbJob(
        symbols=db_symbols,
        db=ohlcv_db,
        watchlist=watchlist,
        okx_http=OkxHttpClient(base_url=okx_base_url),
    )
    await ohlcv_db_job.start()

    signal_executor = SignalExecutor(
        order_service=order_service,
        trader=trader,
        store=ohlcv_store,
        messenger=messenger,
        chat_id=cfg.telegram_chat_id,
        auto_usdt=float(os.getenv("AUTO_TRADE_USDT", "50")),
        trade_logger=trade_logger,
    )

    strategy_runner = StrategyRunner(
        store=ohlcv_store,
        strategies=[MomentumBurst(), RsiReversal(), EmaCross(), LevelAware(), ChronosStrategy()],
        messenger=messenger,
        chat_id=cfg.telegram_chat_id,
        executor=signal_executor,
        max_symbol_usdt=float(os.getenv("MAX_SYMBOL_USDT_TOTAL", "0")),
        state=state,
        autolist=autolist,
    )
    await strategy_runner.start()

    # 청산 추적 전략 (바이낸스 청산 스트림·호가 기반 — /cex binance 일 때만 동작)
    _liq_kw = {}
    if os.getenv("LIQ_TRAP_BOOK_RATIO"):     _liq_kw["book_ratio"]     = float(os.getenv("LIQ_TRAP_BOOK_RATIO"))
    if os.getenv("LIQ_TRAP_BOOK_LEVELS"):    _liq_kw["book_levels"]    = int(os.getenv("LIQ_TRAP_BOOK_LEVELS"))
    if os.getenv("LIQ_TRAP_MIN_DEPTH_USDT"): _liq_kw["min_depth_usdt"] = float(os.getenv("LIQ_TRAP_MIN_DEPTH_USDT"))
    if os.getenv("LIQ_TRAP_WINDOW_SEC"):     _liq_kw["window_sec"]     = float(os.getenv("LIQ_TRAP_WINDOW_SEC"))
    if os.getenv("LIQ_TRAP_COOLDOWN_SEC"):   _liq_kw["cooldown_sec"]   = float(os.getenv("LIQ_TRAP_COOLDOWN_SEC"))
    liq_trap = LiquidationTrap(
        executor=signal_executor,
        trader=binance_trader,  # 호가(depth) 조회용 — 바이낸스 고정
        store=ohlcv_store,
        messenger=messenger,
        chat_id=cfg.telegram_chat_id,
        autolist=autolist,
        state=state,
        **_liq_kw,
    )
    liq_stream = LiquidationStream()

    async def _on_liquidation(msg: dict) -> None:
        # 바이낸스 청산 데이터로 다른 거래소 주문이 나가지 않도록 바이낸스 선택 시에만
        if trader.active == "binance":
            await liq_trap.on_liquidation(msg)

    await liq_stream.start(_on_liquidation)

    signal_hdl = make_signal_handler(signal_executor, messenger)
    strategy_hdl = make_strategy_handler(strategy_runner, messenger, liq_trap=liq_trap)
    drawdown_hdl = make_drawdown_handler(state, messenger)
    close_hdl = make_close_handler(trader, messenger)
    autolist_hdl = make_autolist_handler(autolist, watchlist, messenger, ohlcv_job=ohlcv_job)
    liqtrap_hdl = make_liqtrap_handler(liq_trap, messenger)

    # /orders, /help, /strategy 커맨드 핸들러
    app.add_handler(CommandHandler("orders", make_orders_handler(trader, messenger)))
    app.add_handler(CommandHandler("help", make_help_handler(messenger)))
    app.add_handler(CommandHandler("strategy", make_strategy_cmd(strategy_runner, messenger, liq_trap=liq_trap)))
    app.add_handler(CommandHandler("cex", make_cex_cmd(trader, ohlcv_job, signal_executor, messenger)))

    # text_router 생성 (각 명령어 핸들러 라우팅)
    text_router = make_text_router(
        trade_handler=trade_handler,
        freq_handler=freq_handler,
        sl_tp_handler=sl_tp_handler,
        watchlist_handler=wl_handler,
        signal_handler=signal_hdl,
        strategy_handler=strategy_hdl,
        drawdown_handler=drawdown_hdl,
        close_handler=close_hdl,
        autolist_handler=autolist_hdl,
        liqtrap_handler=liqtrap_hdl,
    )
    app.add_handler(MessageHandler(filters.TEXT & (~filters.COMMAND), text_router))

    # 앱 초기화 & 폴링 시작 (async 방식)
    await app.initialize()
    await app.start()
    await app.updater.start_polling()

    try:
        # 프로그램 계속 유지 (Ctrl+C로 종료)
        await asyncio.Event().wait()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        await trade_logger.stop()
        await uds.stop()
        await liq_stream.stop()
        await sl_tp_monitor.stop()
        await strategy_runner.stop()
        await position_wl_sync.stop()
        await ohlcv_job.stop()
        await ohlcv_db_job.stop()
        await report_jobs.stop()
        await futures_db_job.stop()
        for g in drawdown_guards:
            await g.stop()
        await price_job.stop()
        await app.updater.stop()
        await app.stop()
        await app.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
