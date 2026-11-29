"""목표 비중 → 주문 계획. bb_trend_breakout.simulate()의 체결 규칙을 그대로 옮긴 순수 함수.

simulate()의 해당 부분:
    tgt = round(W * E / px / step) * step
    d = tgt - q;  |d| < 1e-12 → 주문 없음
    방향 전환이 아니고 |d| <= qty_buffer * max(|q|, |tgt|) → 주문 없음 (수량 버퍼)
    reduce_only = |tgt| < |q| and (tgt == 0 or 방향 전환 아님)
    reduce_only가 아니고 |d| * px < min_notional → 주문 없음
tests/test_parity.py가 이 함수 + PaperBroker로 simulate()와 같은 손익곡선이 나오는지 검사한다.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

import numpy as np


@dataclass
class Order:
    asset: str
    side: str            # BUY / SELL
    qty: float           # 양수
    reduce_only: bool
    target_qty: float
    current_qty: float
    ref_price: float          # 주문 직전 현재가 (수량 계산·체결 슬리피지 기준)
    bar_close: float = 0.0    # 직전 봉 종가 (백테스트의 체결 기준가)

    @property
    def notional(self) -> float:
        return self.qty * self.ref_price


@dataclass
class Decision:
    asset: str
    weight: float
    target_qty: float
    current_qty: float
    order: Order | None
    reason: str          # 주문 없음/있음 사유


def round_step(x: float, step: float) -> float:
    v = np.round(x / step) * step
    return float(Decimal(str(v)).quantize(Decimal(str(step))))


def fmt_qty(x: float, step: float) -> str:
    return str(Decimal(str(x)).quantize(Decimal(str(step))))


def plan(asset: str, weight: float, equity: float, px: float, q: float,
         qty_step: float, min_notional: float, qty_buffer: float) -> Decision:
    tgt = round_step(weight * equity / px, qty_step)
    d = tgt - q
    if abs(d) < 1e-12:
        return Decision(asset, weight, tgt, q, None, "목표와 같음")
    flip = np.sign(tgt) != np.sign(q)
    if not flip and abs(d) <= qty_buffer * max(abs(q), abs(tgt)):
        return Decision(asset, weight, tgt, q, None, f"수량 버퍼 ({abs(d) / max(abs(q), abs(tgt)):.0%} ≤ {qty_buffer:.0%})")
    reduce_only = bool(abs(tgt) < abs(q) and (tgt == 0 or not flip))
    if not reduce_only and abs(d) * px < min_notional:
        return Decision(asset, weight, tgt, q, None, f"최소 주문 금액 미달 ({abs(d) * px:.1f} < {min_notional:.0f} USDT)")
    side = "BUY" if d > 0 else "SELL"
    kind = "방향 전환" if flip and q != 0 and tgt != 0 else ("청산" if tgt == 0 else ("신규" if q == 0 else ("축소" if reduce_only else "확대")))
    return Decision(asset, weight, tgt, q, Order(asset, side, round_step(abs(d), qty_step), reduce_only, tgt, q, px), kind)
