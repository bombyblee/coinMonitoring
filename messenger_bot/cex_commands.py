from __future__ import annotations

import asyncio
import logging
import os

from telegram import Update
from telegram.ext import ContextTypes

logger = logging.getLogger(__name__)


def _allowed(update: Update) -> bool:
    allowed = os.getenv("ALLOWED_USER_IDS", "").strip()
    if not allowed:
        return False
    allowset = {int(x) for x in allowed.split(",") if x.strip()}
    return bool(update.effective_user and update.effective_user.id in allowset)


def make_cex_cmd(router, ohlcv_job, executor, messenger):
    """
    /cex            — 현재 거래소 조회
    /cex okx        — OKX로 전환
    /cex binance    — 바이낸스로 전환

    전환 시 바뀌는 것: 캔들 데이터(전략 시그널), 수동 주문, 시그널 진입, TP/SL, close, /orders
    전환과 무관하게 계속 동작: 양쪽 상태리포트, DB 저장, 진입했던 거래소 기준 청산 추적
    """

    async def cex_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _allowed(update):
            return
        chat_id = str(update.effective_chat.id)
        args = context.args or []

        if not args:
            await messenger.post_message(
                chat_id,
                f"🏦 현재 거래소: {router.active.upper()}\n"
                f"사용 가능: {', '.join(x.upper() for x in router.available)}\n"
                f"전환: /cex okx  또는  /cex binance",
            )
            return

        target = args[0].lower()
        old = router.active
        if target == old:
            await messenger.post_message(chat_id, f"ℹ️ 이미 {old.upper()} 사용 중")
            return
        try:
            router.set_active(target)
        except ValueError as e:
            await messenger.post_message(chat_id, f"❌ {e}")
            return

        dropped = executor.clear_pending() if executor else 0
        await messenger.post_message(
            chat_id,
            f"🔄 거래소 전환: {old.upper()} → {target.upper()}\n"
            f"이제 시그널·주문·TP/SL·close·/orders 가 {target.upper()} 기준으로 동작합니다.\n"
            + (f"대기 중이던 시그널 {dropped}건 폐기\n" if dropped else "")
            + "캔들 재로딩 중... (심볼 수에 따라 수십 초)",
        )

        async def _reload():
            try:
                await ohlcv_job.reload()
                syms = ohlcv_job.store.symbols()
                await messenger.post_message(
                    chat_id,
                    f"✅ {target.upper()} 캔들 로딩 완료 ({len(syms)}개): {', '.join(sorted(syms))}",
                )
            except Exception as e:
                logger.exception("cex reload failed")
                await messenger.post_message(chat_id, f"⚠️ 캔들 재로딩 실패: {e}")

        asyncio.create_task(_reload())

    return cex_cmd
