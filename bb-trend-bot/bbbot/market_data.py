"""시세·펀딩비 히스토리 동기화 + 전략 입력(H) 생성.

전략 상태(DD 오버레이, 연속 손실 휴식, 매매 버퍼)는 경로 의존적이라, 매시간
HISTORY_START(기본 2022-01-01)부터의 전체 1시간봉으로 전략을 다시 계산한다.
첫 실행에 한 번 받아 CSV로 캐시하고, 이후엔 새 봉만 이어 받는다.

H 형식은 bb_trend_breakout.load_hourly()와 같다:
  index = 1시간봉 시작 시각(UTC, tz 없음), columns = open/high/low/close/settle_rate
  - 빠진 시간은 NaN 행으로 남김 (5분봉 resample과 같은 동작)
  - settle_rate는 정산 시각 봉에만 값 (fundingTime을 시간 단위로 내림)
  - 마지막 행은 진행 중인 현재 봉. 현재 봉의 목표 비중은 이 봉의 값에 의존하지 않는다
    (tests/test_no_lookahead.py에서 검증)
"""
from __future__ import annotations

import logging
from pathlib import Path

import numpy as np
import pandas as pd

from .binance_api import FuturesREST
from .config import SYMBOL

log = logging.getLogger(__name__)
HOUR_MS = 3_600_000


def _ms(ts: str | pd.Timestamp) -> int:
    return int(pd.Timestamp(ts).value // 1_000_000)


class MarketData:
    def __init__(self, api: FuturesREST, data_dir: Path, history_start: str):
        self.api, self.dir, self.start = api, Path(data_dir) / "market", history_start
        self.dir.mkdir(parents=True, exist_ok=True)

    # --- 캐시 ---
    def _path(self, kind: str, sym: str) -> Path:
        return self.dir / f"{sym}_{kind}.csv.gz"

    def _load(self, kind: str, sym: str) -> pd.DataFrame | None:
        p = self._path(kind, sym)
        return pd.read_csv(p) if p.exists() else None

    def _save(self, kind: str, sym: str, df: pd.DataFrame) -> None:
        tmp = self._path(kind, sym).with_suffix(".tmp")
        df.to_csv(tmp, index=False, compression="gzip")
        tmp.replace(self._path(kind, sym))

    # --- 동기화 ---
    def sync_klines(self, sym: str, now_ms: int) -> pd.DataFrame:
        old = self._load("1h", sym)
        cur = _ms(self.start) if old is None or old.empty else int(old.open_time.iloc[-1])   # 마지막 봉은 다시 받음
        rows = []
        while cur <= now_ms:
            batch = self.api.klines(sym, "1h", start_ms=cur, limit=1500)
            if not batch:
                break
            rows += [(int(k[0]), float(k[1]), float(k[2]), float(k[3]), float(k[4])) for k in batch]
            nxt = int(batch[-1][0]) + HOUR_MS
            if nxt <= cur or len(batch) < 1500:
                break
            cur = nxt
        new = pd.DataFrame(rows, columns=["open_time", "open", "high", "low", "close"])
        df = new if old is None else pd.concat([old, new])
        df = df.drop_duplicates("open_time", keep="last").sort_values("open_time").reset_index(drop=True)
        self._save("1h", sym, df)
        return df

    def sync_funding(self, sym: str, now_ms: int) -> pd.DataFrame:
        old = self._load("funding", sym)
        cur = _ms(self.start) if old is None or old.empty else int(old.funding_time.iloc[-1]) + 1
        rows = []
        while cur <= now_ms:
            batch = self.api.funding_rates(sym, start_ms=cur, limit=1000)
            if not batch:
                break
            rows += [(int(f["fundingTime"]), float(f["fundingRate"])) for f in batch]
            cur = int(batch[-1]["fundingTime"]) + 1
            if len(batch) < 1000:
                break
        new = pd.DataFrame(rows, columns=["funding_time", "funding_rate"])
        df = new if old is None else pd.concat([old, new])
        df = df.drop_duplicates("funding_time", keep="last").sort_values("funding_time").reset_index(drop=True)
        self._save("funding", sym, df)
        return df

    def sync(self, now: pd.Timestamp | None = None) -> dict[str, pd.DataFrame]:
        now = now or pd.Timestamp.now(tz="UTC").tz_localize(None)
        now_ms = _ms(now)
        H = {}
        for asset, sym in SYMBOL.items():
            k = self.sync_klines(sym, now_ms)
            f = self.sync_funding(sym, now_ms)
            H[asset] = build_hourly(k, f, self.start)
        return H


def build_hourly(klines: pd.DataFrame, funding: pd.DataFrame, start: str) -> pd.DataFrame:
    k = klines.copy()
    k.index = pd.to_datetime(k.pop("open_time"), unit="ms")
    k = k[k.index >= pd.Timestamp(start)]
    full = pd.date_range(k.index[0], k.index[-1], freq="1h")
    h = k[["open", "high", "low", "close"]].reindex(full)
    h["settle_rate"] = np.nan
    if funding is not None and not funding.empty:
        ft = pd.to_datetime(funding.funding_time, unit="ms").dt.floor("1h")
        fr = pd.Series(funding.funding_rate.to_numpy(), ft).groupby(level=0).last()
        fr = fr[fr.index.isin(h.index)]
        h.loc[fr.index, "settle_rate"] = fr.to_numpy()
    h.index.name = "time"
    return h


def check_fresh(H: dict[str, pd.DataFrame], now: pd.Timestamp) -> tuple[list[str], list[str]]:
    """(매매를 막을 문제, 경고) 반환. 현재 봉까지 들어왔는지, 직전 봉 종가가 있는지 본다."""
    cur = now.floor("1h")
    block, warn = [], []
    for s, h in H.items():
        if h.index[-1] != cur:
            block.append(f"{s}: 마지막 봉 {h.index[-1]} != 현재 봉 {cur}")
        elif len(h) < 2 or np.isnan(h.close.iloc[-2]):
            block.append(f"{s}: 직전 봉 종가 없음")
        bad = int(h.close.iloc[-24 * 7:-1].isna().sum())
        if bad:
            warn.append(f"{s}: 최근 7일 중 빈 봉 {bad}개")
    return block, warn
