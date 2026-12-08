import base64
import hashlib
import hmac
import json
import time
from datetime import datetime, timezone
from urllib.parse import urlencode

import requests


class OkxApiError(RuntimeError):
    def __init__(self, code: str, msg: str, path: str):
        super().__init__(f"OKX API error {code} on {path}: {msg}")
        self.code = code
        self.msg = msg
        self.path = path


class OkxHttpClient:
    """
    OKX v5 REST 클라이언트.
    - 공개 API: key 없이 get() 사용
    - 개인 API: api_key/secret/passphrase 설정 후 signed=True
    서명: base64(HMAC_SHA256(secret, timestamp + METHOD + requestPath(+query) + body))
    """

    def __init__(
        self,
        base_url: str = "https://www.okx.com",
        api_key: str | None = None,
        api_secret: str | None = None,
        passphrase: str | None = None,
        simulated: bool = False,
        timeout: int = 10,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.api_secret = api_secret
        self.passphrase = passphrase
        self.simulated = simulated
        self.timeout = timeout
        self.session = requests.Session()

    # ---------- signing ----------
    @staticmethod
    def _timestamp() -> str:
        # 예: 2020-12-08T09:08:57.715Z
        return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def _sign(self, ts: str, method: str, request_path: str, body: str) -> str:
        if not self.api_secret:
            raise RuntimeError("OKX api_secret missing")
        msg = f"{ts}{method.upper()}{request_path}{body}"
        mac = hmac.new(self.api_secret.encode(), msg.encode(), hashlib.sha256)
        return base64.b64encode(mac.digest()).decode()

    def _headers(self, method: str, request_path: str, body: str, signed: bool) -> dict:
        h = {"Content-Type": "application/json"}
        if self.simulated:
            h["x-simulated-trading"] = "1"
        if signed:
            if not (self.api_key and self.api_secret and self.passphrase):
                raise RuntimeError("OKX API key/secret/passphrase missing")
            ts = self._timestamp()
            h.update({
                "OK-ACCESS-KEY": self.api_key,
                "OK-ACCESS-SIGN": self._sign(ts, method, request_path, body),
                "OK-ACCESS-TIMESTAMP": ts,
                "OK-ACCESS-PASSPHRASE": self.passphrase,
            })
        return h

    # ---------- request ----------
    def request(
        self,
        method: str,
        path: str,
        params: dict | None = None,
        body: dict | None = None,
        signed: bool = False,
        retries: int = 2,
    ) -> list:
        """성공 시 응답의 data(list)를 반환. code != '0' 이면 OkxApiError."""
        method = method.upper()
        params = {k: v for k, v in (params or {}).items() if v is not None}
        query = f"?{urlencode(params)}" if params else ""
        request_path = f"{path}{query}"
        body_str = json.dumps(body) if body else ""

        last_err = None
        for i in range(retries + 1):
            try:
                # 타임스탬프가 서명에 들어가므로 재시도마다 헤더 재생성
                headers = self._headers(method, request_path, body_str, signed)
                r = self.session.request(
                    method,
                    f"{self.base_url}{request_path}",
                    data=body_str or None,
                    headers=headers,
                    timeout=self.timeout,
                )
                payload = r.json() if r.content else {}
                code = str(payload.get("code", ""))
                if code != "0":
                    if r.status_code >= 500 or r.status_code == 429:
                        r.raise_for_status()
                    # 4xx / 비즈니스 오류는 재시도하지 않음
                    msg = payload.get("msg", r.text)
                    details = [
                        f"{d.get('sCode')}: {d.get('sMsg')}"
                        for d in (payload.get("data") or [])
                        if isinstance(d, dict) and d.get("sMsg")
                    ]
                    if details:  # 주문 오류의 실제 사유는 data[].sMsg에 있음
                        msg = f"{msg} ({'; '.join(details)})"
                    raise OkxApiError(code, msg, path)
                return payload.get("data", [])
            except OkxApiError:
                raise
            except Exception as e:
                last_err = e
                time.sleep(0.5 * (i + 1))
        raise last_err

    def get(self, path: str, params: dict | None = None, signed: bool = False, retries: int = 2) -> list:
        return self.request("GET", path, params=params, signed=signed, retries=retries)

    def post(self, path: str, body: dict | None = None, signed: bool = True) -> list:
        # 주문 등 POST는 중복 실행 위험이 있어 재시도하지 않음
        return self.request("POST", path, body=body, signed=signed, retries=0)
