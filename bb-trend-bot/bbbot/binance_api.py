"""바이낸스 USDⓈ-M 선물 REST 최소 클라이언트 (requests + HMAC 서명).

쓰는 엔드포인트만 담았다. 키는 환경변수에서만 받고 로그에 남기지 않는다.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import time
from urllib.parse import urlencode

import requests

log = logging.getLogger(__name__)


class BinanceError(RuntimeError):
    def __init__(self, status: int, code, msg: str):
        super().__init__(f"HTTP {status} code={code} {msg}")
        self.status, self.code, self.msg = status, code, msg


class FuturesREST:
    def __init__(self, base_url: str, api_key: str = "", api_secret: str = "", timeout: float = 10.0):
        self.base = base_url.rstrip("/")
        self.key, self.secret = api_key, api_secret.encode()
        self.s = requests.Session()
        if api_key:
            self.s.headers["X-MBX-APIKEY"] = api_key
        self.timeout = timeout
        self._time_offset_ms = 0

    # --- 저수준 ---
    def _request(self, method: str, path: str, params: dict | None = None, signed: bool = False, retries: int = 4):
        params = {k: v for k, v in (params or {}).items() if v is not None}
        for attempt in range(retries + 1):
            q = dict(params)
            if signed:
                q["timestamp"] = int(time.time() * 1000) + self._time_offset_ms
                q["recvWindow"] = 5000
                qs = urlencode(q)
                qs += "&signature=" + hmac.new(self.secret, qs.encode(), hashlib.sha256).hexdigest()
            else:
                qs = urlencode(q)
            url = f"{self.base}{path}?{qs}" if qs else f"{self.base}{path}"
            try:
                r = self.s.request(method, url, timeout=self.timeout)
            except requests.RequestException as e:
                if attempt == retries:
                    raise
                wait = 2 ** attempt
                log.warning("%s %s 네트워크 오류 (%s), %ss 후 재시도", method, path, e, wait)
                time.sleep(wait)
                continue
            if r.status_code == 200:
                return r.json()
            try:
                body = r.json()
                code, msg = body.get("code"), body.get("msg", r.text)
            except ValueError:
                code, msg = None, r.text[:300]
            if code == -1021 and attempt < retries:          # 타임스탬프 어긋남 → 서버 시각 다시 맞춤
                self.sync_time()
                continue
            # 주문(POST)은 재시도하면 중복 체결 위험 → 5xx라도 재시도하지 않고 호출자가 포지션을 다시 읽어 확인
            retryable = r.status_code in (418, 429) or (r.status_code >= 500 and method == "GET")
            if retryable and attempt < retries:
                wait = int(r.headers.get("Retry-After", 2 ** (attempt + 1)))
                log.warning("%s %s HTTP %s, %ss 후 재시도", method, path, r.status_code, wait)
                time.sleep(wait)
                continue
            raise BinanceError(r.status_code, code, msg)

    def sync_time(self) -> None:
        t0 = time.time() * 1000
        st = self._request("GET", "/fapi/v1/time")["serverTime"]
        self._time_offset_ms = int(st - (t0 + time.time() * 1000) / 2)

    # --- 공개 ---
    def klines(self, symbol: str, interval: str, start_ms: int | None = None, end_ms: int | None = None, limit: int = 1500):
        return self._request("GET", "/fapi/v1/klines", dict(symbol=symbol, interval=interval, startTime=start_ms,
                                                             endTime=end_ms, limit=limit))

    def funding_rates(self, symbol: str, start_ms: int | None = None, end_ms: int | None = None, limit: int = 1000):
        return self._request("GET", "/fapi/v1/fundingRate", dict(symbol=symbol, startTime=start_ms, endTime=end_ms,
                                                                 limit=limit))

    def exchange_info(self):
        return self._request("GET", "/fapi/v1/exchangeInfo")

    def ticker_price(self, symbol: str) -> float:
        return float(self._request("GET", "/fapi/v1/ticker/price", dict(symbol=symbol))["price"])

    # --- 서명 ---
    def account(self):
        return self._request("GET", "/fapi/v2/account", signed=True)

    def position_risk(self):
        return self._request("GET", "/fapi/v2/positionRisk", signed=True)

    def position_mode_dual(self) -> bool:
        return bool(self._request("GET", "/fapi/v1/positionSide/dual", signed=True)["dualSidePosition"])

    def set_leverage(self, symbol: str, leverage: int):
        return self._request("POST", "/fapi/v1/leverage", dict(symbol=symbol, leverage=leverage), signed=True)

    def set_margin_type(self, symbol: str, margin_type: str = "CROSSED"):
        try:
            return self._request("POST", "/fapi/v1/marginType", dict(symbol=symbol, marginType=margin_type), signed=True)
        except BinanceError as e:
            if e.code == -4046:                       # 이미 그 증거금 방식
                return None
            raise

    def market_order(self, symbol: str, side: str, quantity: str, reduce_only: bool, client_id: str):
        return self._request("POST", "/fapi/v1/order", dict(
            symbol=symbol, side=side, type="MARKET", quantity=quantity,
            reduceOnly="true" if reduce_only else None, newClientOrderId=client_id, newOrderRespType="RESULT",
        ), signed=True, retries=0)

    def query_order(self, symbol: str, client_id: str):
        return self._request("GET", "/fapi/v1/order", dict(symbol=symbol, origClientOrderId=client_id), signed=True)
