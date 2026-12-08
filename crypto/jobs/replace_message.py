from __future__ import annotations

import json
import logging
import os
from datetime import datetime

logger = logging.getLogger(__name__)

_STATE_PATH = os.getenv("REPORT_MESSAGE_STATE_PATH", "data/report_messages.json")


class DailyReplacingPoster:
    """
    같은 날(로컬 날짜) 안에서는 직전 리포트 메시지를 지우고 새 메시지를 보낸다.
    날짜가 바뀌면 이전 메시지는 남겨두고(그날의 마지막 리포트로 보존) 새로 보낸다.

    마지막 message_id/날짜는 파일에 저장해서 봇을 재시작해도 이어서 교체한다.
    key: 리포트 종류별 구분자 (예: "pnl_binance", "pnl_okx")
    """

    def __init__(self, messenger, key: str, state_path: str = _STATE_PATH):
        self.messenger = messenger
        self.key = key
        self.state_path = state_path

    # ---------- state file ----------
    def _load_all(self) -> dict:
        try:
            with open(self.state_path, encoding="utf-8") as f:
                return json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def _save(self, chat_id: str, message_id: int, date_str: str) -> None:
        data = self._load_all()
        data[f"{self.key}:{chat_id}"] = {"message_id": message_id, "date": date_str}
        parent = os.path.dirname(self.state_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = f"{self.state_path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.state_path)

    # ---------- post ----------
    async def post(self, chat_id: str, text: str) -> None:
        today = datetime.now().date().isoformat()
        prev = self._load_all().get(f"{self.key}:{chat_id}")

        # 새 메시지를 먼저 보내고(공백 방지) 성공하면 이전 것을 삭제
        message_id = await self.messenger.post_message(chat_id, text)
        if message_id is None:
            return  # 전송 실패 시 이전 메시지 유지

        if prev and prev.get("date") == today and prev.get("message_id"):
            delete = getattr(self.messenger, "delete_message", None)
            if callable(delete):
                await delete(chat_id, prev["message_id"])

        try:
            self._save(chat_id, message_id, today)
        except Exception as e:
            logger.warning("report message state 저장 실패: %s", e)
