from crypto.binance.models import FuturesSnapshot, ms_to_dt
from .http_client import OkxHttpClient
from .symbols import to_okx_index, to_okx_swap


class OkxFuturesMarketApi:
    """
    OKX USDT 무기한(SWAP) 공개 시세. BinanceFuturesMarketApi와 동일 인터페이스.
    symbol은 'BTCUSDT' 또는 'BTC-USDT-SWAP' 둘 다 허용.
    """

    def __init__(self, base_url: str = "https://www.okx.com"):
        self.http = OkxHttpClient(base_url=base_url)

    def _ticker(self, inst_id: str) -> dict:
        return self.http.get("/api/v5/market/ticker", params={"instId": inst_id})[0]

    def fetch_snapshot(self, symbol: str) -> FuturesSnapshot:
        inst_id = to_okx_swap(symbol)

        last_price = float(self._ticker(inst_id)["last"])

        mark = self.http.get("/api/v5/public/mark-price", params={"instType": "SWAP", "instId": inst_id})
        mark_price = float(mark[0]["markPx"]) if mark and mark[0].get("markPx") else None

        idx = self.http.get("/api/v5/market/index-tickers", params={"instId": to_okx_index(inst_id)})
        index_price = float(idx[0]["idxPx"]) if idx and idx[0].get("idxPx") else None

        fr = self.http.get("/api/v5/public/funding-rate", params={"instId": inst_id})
        funding_rate = float(fr[0]["fundingRate"]) if fr and fr[0].get("fundingRate") else None
        # OKX fundingTime = 다가오는 정산 시각 (바이낸스 nextFundingTime에 대응)
        nft = ms_to_dt(int(fr[0]["fundingTime"])) if fr and fr[0].get("fundingTime") else None

        return FuturesSnapshot(
            symbol=symbol,
            last_price=last_price,
            mark_price=mark_price,
            index_price=index_price,
            funding_rate=funding_rate,
            next_funding_time=nft,
        )

    def fetch_last_price(self, symbol: str) -> float:
        return float(self._ticker(to_okx_swap(symbol))["last"])

    def fetch_klines(self, symbol: str, bar: str = "1m", limit: int = 100) -> list[list]:
        """
        캔들 조회 (최신순 -> 오래된순으로 뒤집어 반환).
        bar: 1m,3m,5m,15m,30m,1H,4H,1D ...  limit 최대 300
        각 행: [ts, open, high, low, close, vol(계약), volCcy, volCcyQuote, confirm]
        """
        rows = self.http.get(
            "/api/v5/market/candles",
            params={"instId": to_okx_swap(symbol), "bar": bar, "limit": limit},
        )
        return list(reversed(rows))
