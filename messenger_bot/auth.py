from __future__ import annotations

import logging
import os

from telegram import Update
from telegram.ext import Application, ApplicationHandlerStop, ContextTypes, TypeHandler

logger = logging.getLogger(__name__)


def allowed_user_ids() -> set[int]:
    raw = os.getenv("ALLOWED_USER_IDS", "").strip()
    return {int(x) for x in raw.split(",") if x.strip()}


def install_auth_guard(app: Application) -> set[int]:
    """
    모든 업데이트(메시지·명령·버튼 등)를 각 핸들러보다 먼저 검사해서
    ALLOWED_USER_IDS에 없는 사용자는 응답 없이 차단한다 (group=-1 → 다른 그룹 처리 중단).
    ALLOWED_USER_IDS가 비어 있으면 전부 차단 (안전 기본값).
    """
    ids = allowed_user_ids()
    if not ids:
        logger.warning("ALLOWED_USER_IDS 비어 있음 — 모든 텔레그램 명령이 차단됩니다.")
    warned: set[int] = set()

    async def _guard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        if user is not None and user.id in ids:
            return  # 통과 → 일반 핸들러로
        uid = user.id if user else None
        if uid not in warned:  # 같은 사용자 로그 폭주 방지
            warned.add(uid)
            chat = update.effective_chat
            logger.warning(
                "미허용 사용자 차단: user_id=%s username=%s chat_id=%s",
                uid, getattr(user, "username", None), getattr(chat, "id", None),
            )
        raise ApplicationHandlerStop

    app.add_handler(TypeHandler(Update, _guard), group=-1)
    return ids
