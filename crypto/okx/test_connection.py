"""
OKX 연결 테스트:  python -m crypto.okx.test_connection [SYMBOL]
.env 필요: OKX_API_KEY, OKX_API_SECRET, OKX_API_PASSPHRASE
(선택) OKX_BASE_URL, OKX_SIMULATED=1 (데모 트레이딩 키일 때)
"""
import asyncio
import os
import sys

from dotenv import load_dotenv

from crypto.okx.futures_market_api import OkxFuturesMarketApi
from crypto.okx.futures_trader import OkxFuturesTrader

load_dotenv()

symbol = sys.argv[1] if len(sys.argv) > 1 else os.getenv("OKX_SYMBOL", "BTCUSDT")
base_url = os.getenv("OKX_BASE_URL", "https://www.okx.com")

# 1️⃣ 공개 시세
market = OkxFuturesMarketApi(base_url=base_url)
snap = market.fetch_snapshot(symbol)
print("Market OK")
print(snap)


async def main():
    trader = OkxFuturesTrader(
        api_key=os.getenv("OKX_API_KEY"),
        api_secret=os.getenv("OKX_API_SECRET"),
        passphrase=os.getenv("OKX_API_PASSPHRASE"),
        base_url=base_url,
        simulated=os.getenv("OKX_SIMULATED", "0") == "1",
    )

    # 2️⃣ 계좌 정보
    cfg = await trader.get_account_config()
    print("\nAccount OK")
    print("UID:", cfg.get("uid"), "| acctLv:", cfg.get("acctLv"), "| posMode:", cfg.get("posMode"))

    bal = await trader.get_balance()
    print("Total Equity (USD):", bal.get("totalEq"))
    print("Assets:")
    for d in bal.get("details", []):
        print(f"  {d['ccy']}: eq={d.get('eq')} avail={d.get('availBal')} upl={d.get('upl')}")

    # 3️⃣ 현재 포지션
    positions = await trader.get_positions()
    print(f"\nPositions ({len(positions)}):")
    for p in positions:
        print(
            f"  {p['symbol']} {p['side']} size={p['size_usdt']:.2f} USDT "
            f"(qty={p['position_amt']}) entry={p['entry_price']} mark={p['mark_price']} "
            f"upl={p['unrealized_pnl']} lever={p['leverage']} liq={p['liq_price']}"
        )


if __name__ == "__main__":
    if not os.getenv("OKX_API_KEY"):
        print("\nOKX_API_KEY 미설정 - 계좌 조회는 건너뜀")
    else:
        asyncio.run(main())
