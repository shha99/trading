"""테스트 공용: 실데이터 없이 돌릴 수 있는 합성 BTC/ETH 1시간봉.

추세 국면(드리프트 부호가 수십 일마다 바뀜), 변동성 국면, 가끔 급락을 넣어서
전략의 모든 다리(추세·급락 롱·돌파·연속 손실 휴식·DD 오버레이)가 실제로 작동하게 한다.
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def make_hourly(seed: int = 7, start: str = "2022-01-01", end: str = "2023-10-01") -> dict[str, pd.DataFrame]:
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, end, freq="1h", inclusive="left")
    n = len(idx)
    # 공통 국면: 30~90일마다 드리프트·변동성 변경
    drift, vol = np.empty(n), np.empty(n)
    i = 0
    while i < n:
        L = int(rng.integers(30 * 24, 90 * 24))
        drift[i:i + L] = rng.choice([-1, 0, 1]) * rng.uniform(0.6, 1.5) / (365 * 24)
        vol[i:i + L] = rng.uniform(0.35, 0.9) / np.sqrt(365 * 24)
        i += L
    common = rng.standard_normal(n)
    out = {}
    for k, (s, p0) in enumerate([("BTC", 40000.0), ("ETH", 3000.0)]):
        eps = 0.85 * common + np.sqrt(1 - 0.85 ** 2) * rng.standard_normal(n)
        r = drift * (1.0 + 0.2 * k) + vol * (1.0 + 0.25 * k) * eps
        crash = rng.random(n) < 1 / (24 * 120)
        r[crash] -= rng.uniform(0.06, 0.12, crash.sum())
        close = p0 * np.exp(np.cumsum(r))
        open_ = np.r_[p0, close[:-1]]
        wig = np.abs(rng.standard_normal(n)) * vol * close * 0.6
        high = np.maximum(open_, close) + wig
        low = np.minimum(open_, close) - wig
        h = pd.DataFrame({"open": open_, "high": high, "low": low, "close": close}, index=idx)
        fr = rng.normal(0.0001, 0.0002, n)
        h["settle_rate"] = np.where(idx.hour % 8 == 0, fr, np.nan)
        out[s] = h
    return out


@pytest.fixture(scope="session")
def hourly():
    return make_hourly()


@pytest.fixture(scope="session")
def cfg():
    import bb_trend_breakout as bt
    return bt.Config(start="2022-06-01", is_end="2023-03-01", end="2023-10-01")
