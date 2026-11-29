"""브로커: PaperBroker(가상 체결, simulate()와 같은 회계) / BinanceBroker(테스트넷·실계좌).

둘 다 같은 인터페이스:
    snapshot(H) -> (equity, {asset: qty}, {asset: 기준가})
    execute(order, tag) -> Fill
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from .binance_api import BinanceError, FuturesREST
from .config import SYMBOL
from .planner import Order, fmt_qty

log = logging.getLogger(__name__)


@dataclass
class Fill:
    asset: str
    side: str
    qty: float
    ref_price: float
    avg_price: float
    fee: float
    slippage_cost: float
    reduce_only: bool
    ok: bool
    order_id: str = ""
    error: str = ""
    bar_close: float = 0.0

    def _bps(self, base: float) -> float:
        if not self.ok or not base or not self.avg_price:
            return 0.0
        sgn = 1 if self.side == "BUY" else -1
        return (self.avg_price / base - 1) * sgn * 1e4          # +면 불리

    @property
    def slippage_bps(self) -> float:
        """주문 직전 현재가 대비 체결가 (순수 체결 비용)."""
        return self._bps(self.ref_price)

    @property
    def slippage_vs_close_bps(self) -> float:
        """직전 봉 종가 대비 체결가. 백테스트 가정(종가 + 0.5bp)과 비교할 값.
        종가 이후 주문까지의 가격 변동이 포함된다."""
        return self._bps(self.bar_close)


# =============================================================================
class PaperBroker:
    """가상 계좌. simulate()와 같은 방식으로 손익·펀딩비·청산 점검·수수료·슬리피지를 계산한다.

    지난 주기 봉 t0부터 이번 봉 t 직전(t-1)까지 한 봉씩 simulate()와 같은 순서로 처리한다:
      1) 봉 안 최악가(롱은 저가, 숏은 고가) 기준 청산 점검: 계좌가치 <= 유지증거금 × 명목 → 잔고 0
      2) 가격 손익 q × (종가_b − 종가_b-1)
      3) 정산 시각 b+1의 펀딩비 q × 종가_b × 펀딩비율
    봇이 오래 꺼져 있어도 그 사이 봉을 전부 같은 방식으로 처리한다(그동안 포지션은 그대로였으므로).
    정산 직후 펀딩비가 아직 API에 안 올라온 경우만, 다음 주기에 그 시각 보유 수량(pos_hist)으로 소급 부과한다.
    """

    def __init__(self, state_path: Path, seed_usdt: float, taker_fee: float, slippage: float,
                 maint_margin: float = 0.005):
        self.path, self.fee, self.slip, self.mm = Path(state_path), taker_fee, slippage, maint_margin
        self.liquidated_at = None
        if self.path.exists():
            self.st = json.loads(self.path.read_text())
        else:
            self.st = dict(equity=seed_usdt, q={a: 0.0 for a in SYMBOL}, last_px={}, last_bar=None,
                           last_funding={a: None for a in SYMBOL}, pos_hist=[], min_liq_room=None)

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.st, indent=1))
        tmp.replace(self.path)

    def _q_during(self, bar: pd.Timestamp, asset: str) -> float:
        """bar 동안 보유한 수량 (bar 시작 이전의 마지막 리밸런싱 결과)."""
        q = 0.0
        for t, qs in self.st["pos_hist"]:
            if pd.Timestamp(t) <= bar:
                q = qs[asset]
        return q

    def _late_funding(self, H, a: str, upto: pd.Timestamp) -> None:
        """지난 주기에 아직 안 올라왔던 정산분 (last_funding, upto] 소급 부과."""
        lf = self.st["last_funding"][a]
        if lf is None:                         # 아직 부과한 적 없음 → 첫 포지션 기록 이후 전부
            if not self.st["pos_hist"]:
                return
            lf = self.st["pos_hist"][0][0]
        sr = H[a].settle_rate.dropna()
        for T, rate in sr[(sr.index > pd.Timestamp(lf)) & (sr.index <= upto)].items():
            bar = T - pd.Timedelta("1h")
            qq, p = self._q_during(bar, a), H[a].close.get(bar, np.nan)
            if qq and np.isfinite(p):
                self.st["equity"] -= qq * p * rate
            self.st["last_funding"][a] = str(T)

    def snapshot(self, H: dict[str, pd.DataFrame]):
        t = H["BTC"].index[-1]
        px = {a: float(H[a].close.iloc[-2]) for a in SYMBOL}
        self.liquidated_at = None
        if self.st["last_bar"] is not None and pd.Timestamp(self.st["last_bar"]) < t:
            t0 = pd.Timestamp(self.st["last_bar"])
            for a in SYMBOL:
                self._late_funding(H, a, t0)
            idx = H["BTC"].index
            bars = idx[(idx >= t0) & (idx < t)]
            cols = {a: H[a].reindex(bars) for a in SYMBOL}
            q, E = self.st["q"], self.st["equity"]
            prev = {a: self.st["last_px"].get(a, np.nan) for a in SYMBOL}
            for i, b in enumerate(bars):
                worst, notional = E, 0.0
                for a in SYMBOL:
                    if q[a]:
                        adv = cols[a].low.iat[i] if q[a] > 0 else cols[a].high.iat[i]
                        if np.isfinite(adv) and np.isfinite(prev[a]):
                            worst += q[a] * (adv - prev[a])
                            notional += abs(q[a]) * adv
                if notional > 0:
                    room = (worst - self.mm * notional) / E
                    mr = self.st.get("min_liq_room")
                    self.st["min_liq_room"] = room if mr is None else min(mr, room)
                    if worst <= self.mm * notional:
                        E, self.liquidated_at = 0.0, b
                        self.st["q"] = q = {a: 0.0 for a in SYMBOL}
                        break
                for a in SYMBOL:
                    c = cols[a].close.iat[i]
                    if not np.isfinite(c):
                        continue                              # 빈 봉: 다음 정상 봉에서 한꺼번에 반영
                    if np.isfinite(prev[a]):
                        E += q[a] * (c - prev[a])
                    prev[a] = c
                    T = b + pd.Timedelta("1h")
                    rate = H[a].settle_rate.get(T, np.nan)
                    lf = self.st["last_funding"][a]
                    if np.isfinite(rate) and (lf is None or T > pd.Timestamp(lf)):
                        E -= q[a] * c * rate
                        self.st["last_funding"][a] = str(T)
            self.st["equity"] = E
        for a in SYMBOL:
            self.st["last_px"][a] = px[a]
        self.st["last_bar"] = str(t)
        return self.st["equity"], dict(self.st["q"]), px

    def execute(self, order: Order, tag: str) -> Fill:
        sgn = 1 if order.side == "BUY" else -1
        fill_px = order.ref_price * (1 + self.slip * sgn)
        slip = order.qty * abs(fill_px - order.ref_price)
        fee = order.qty * fill_px * self.fee
        self.st["equity"] -= fee + slip
        self.st["q"][order.asset] = order.target_qty
        return Fill(order.asset, order.side, order.qty, order.ref_price, fill_px, fee, slip, order.reduce_only, True,
                    tag, bar_close=order.bar_close or order.ref_price)

    def end_cycle(self, t: pd.Timestamp) -> None:
        self.st["pos_hist"].append([str(t), dict(self.st["q"])])
        self.st["pos_hist"] = self.st["pos_hist"][-24 * 14:]     # 소급 펀딩비용. 몇 시간치면 충분
        self.save()


# =============================================================================
class BinanceBroker:
    def __init__(self, api: FuturesREST, leverage: int, taker_fee: float):
        self.api, self.leverage, self.fee = api, leverage, taker_fee
        self.filters: dict[str, dict] = {}

    def setup(self) -> list[str]:
        """계좌 설정 확인·적용. 경고 목록 반환."""
        warns = []
        self.api.sync_time()
        if self.api.position_mode_dual():
            raise SystemExit("헤지 모드(dualSidePosition)가 켜져 있음. 바이낸스에서 단방향(One-way) 모드로 바꾼 뒤 다시 실행")
        info = {s["symbol"]: s for s in self.api.exchange_info()["symbols"]}
        for a, sym in SYMBOL.items():
            self.api.set_margin_type(sym, "CROSSED")
            self.api.set_leverage(sym, self.leverage)
            f = {x["filterType"]: x for x in info[sym]["filters"]}
            self.filters[a] = dict(step=float(f["MARKET_LOT_SIZE"]["stepSize"]),
                                   max_qty=float(f["MARKET_LOT_SIZE"]["maxQty"]),
                                   min_notional=float(f.get("MIN_NOTIONAL", {}).get("notional", 0)))
        others = [p for p in self.api.position_risk()
                  if p["symbol"] not in SYMBOL.values() and float(p["positionAmt"]) != 0]
        if others:
            warns.append("봇 대상이 아닌 포지션이 같은 계좌에 있음: " + ", ".join(p["symbol"] for p in others)
                         + " (교차 증거금을 같이 써서 청산 위험이 커짐. 서브계정 권장)")
        return warns

    def snapshot(self, H: dict[str, pd.DataFrame]):
        acc = self.api.account()
        equity = float(acc["totalMarginBalance"])
        pos = {p["symbol"]: float(p["positionAmt"]) for p in self.api.position_risk()}
        q = {a: pos.get(sym, 0.0) for a, sym in SYMBOL.items()}
        px = {a: self.api.ticker_price(sym) for a, sym in SYMBOL.items()}
        return equity, q, px

    def execute(self, order: Order, tag: str) -> Fill:
        sym = SYMBOL[order.asset]
        step = self.filters.get(order.asset, {}).get("step", 0.001)
        qty = fmt_qty(order.qty, step)
        try:
            r = self.api.market_order(sym, order.side, qty, order.reduce_only, tag)
        except Exception as e:                      # 네트워크 끊김 등 → 실제로 들어갔는지 조회로 확인
            log.warning("주문 응답 실패 (%s), 주문 존재 여부 확인", e)
            time.sleep(2)
            try:
                r = self.api.query_order(sym, tag)
            except BinanceError as e2:
                return Fill(order.asset, order.side, order.qty, order.ref_price, 0, 0, 0, order.reduce_only, False,
                            tag, f"{e} / 조회: {e2}", bar_close=order.bar_close)
        for _ in range(5):
            if r.get("status") in ("FILLED", "EXPIRED", "CANCELED", "REJECTED"):
                break
            time.sleep(1)
            r = self.api.query_order(sym, tag)
        filled = float(r.get("executedQty", 0) or 0)
        avg = float(r.get("avgPrice", 0) or 0)
        ok = r.get("status") == "FILLED"
        fee = filled * avg * self.fee
        slip = filled * abs(avg - order.ref_price) if avg else 0.0
        return Fill(order.asset, order.side, filled, order.ref_price, avg, fee, slip, order.reduce_only, ok,
                    str(r.get("orderId", tag)), "" if ok else f"status={r.get('status')}", bar_close=order.bar_close)

    def end_cycle(self, t) -> None:
        pass


def fill_to_dict(f: Fill) -> dict:
    d = asdict(f)
    d["slippage_bps"] = round(f.slippage_bps, 2)
    d["slippage_vs_close_bps"] = round(f.slippage_vs_close_bps, 2)
    return d
