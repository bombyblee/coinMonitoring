from __future__ import annotations

import json
import logging
import os

logger = logging.getLogger(__name__)

SUPPORTED_CEX = ("binance", "okx")
_STATE_PATH = os.getenv("CEX_STATE_PATH", "data/active_cex.json")


class ExchangeRouter:
    """
    현재 선택된 거래소(/cex)의 트레이더로 모든 호출을 넘기는 프록시.

    주문 경로(OrderService, SignalExecutor, SlTpMonitor, close/orders 명령, TradeLogger)는
    이 라우터를 trader로 받아서, 코드 변경 없이 /cex 전환을 따라간다.
      router.client.get_position_risk()  → 현재 거래소의 client
      router.new_market_order(...)       → 현재 거래소의 트레이더
    특정 거래소가 필요할 때(예: 진입했던 거래소의 체결 조회)는 for_exchange(name).

    선택한 거래소는 파일에 저장해서 재시작 후에도 유지 (최초값: ACTIVE_CEX 환경변수, 기본 binance).
    """

    def __init__(self, traders: dict, state_path: str = _STATE_PATH):
        self._traders = {k: v for k, v in traders.items() if v is not None}
        self._state_path = state_path
        self._active = self._load_active()

    # ── 선택 상태 ───────────────────────────────────────────────────────────
    def _load_active(self) -> str:
        name = os.getenv("ACTIVE_CEX", "binance").lower()
        try:
            with open(self._state_path, encoding="utf-8") as f:
                name = json.load(f).get("active", name)
        except (FileNotFoundError, json.JSONDecodeError):
            pass
        return name if name in self._traders else "binance"

    def _save_active(self) -> None:
        try:
            parent = os.path.dirname(self._state_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(self._state_path, "w", encoding="utf-8") as f:
                json.dump({"active": self._active}, f)
        except Exception as e:
            logger.warning("active cex 저장 실패: %s", e)

    @property
    def active(self) -> str:
        return self._active

    @property
    def available(self) -> list[str]:
        return list(self._traders)

    def set_active(self, name: str) -> None:
        name = name.lower()
        if name not in self._traders:
            raise ValueError(f"사용 불가 거래소: {name} (가능: {', '.join(self._traders)})")
        self._active = name
        self._save_active()

    # ── 위임 ────────────────────────────────────────────────────────────────
    @property
    def current(self):
        return self._traders[self._active]

    def for_exchange(self, name: str | None):
        return self._traders.get((name or self._active).lower(), self.current)

    @property
    def exchange(self) -> str:
        return self._active

    def __getattr__(self, item):
        # __init__ 이전 속성 접근(복사/피클 등) 시 무한 재귀 방지
        if item.startswith("_"):
            raise AttributeError(item)
        return getattr(self.current, item)
