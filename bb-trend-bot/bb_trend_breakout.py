"""
BTC·ETH 변동성 타깃 추세 + 국면별 변동성 돌파 전략 (바이낸스 USDⓈ-M 무기한 선물)
=====================================================================================

구성 요소
  1) 메인 추세: 20·60·120일 모멘텀 부호 평균 × 변동성 타깃 크기 × 변동성 국면 가중
  2) 급락 후 롱: 일 수익률이 전일까지 예측 변동성의 -3σ 아래면 3일간 25% 비중으로 롱
  3) 드로다운 역발상 오버레이: 추세 전략 손익곡선이 고점 대비 -15% 이하면 1.0배, 평소 0.5배
  4) 매매 버퍼(일봉): 목표 비중 변화가 60일 평균 |목표|의 20% 이하면 유지
  5) 변동성 돌파(일중): BTC 추세가 '약'(3개 기간 엇갈림)일 때만, 시가 ± 0.5×전일 변동폭 돌파 방향으로 당일 보유
  6) 연속 손실 휴식: 자산별 추세 매매가 5번 연속 손실이면, 20·60·120일 추세가 모두 한 방향이 될 때까지 추세 포지션 휴식
  7) 자산별 최종 배수: BTC 1.7, ETH 1.3
  8) 합산 노출 상한: BTC+ETH 명목 합계가 잔고의 2.0배를 넘으면 같은 비율로 축소
  9) 실계좌 체결 규칙: 수량 0.001 단위, 최소 주문 금액(BTC 100 / ETH 20 USDT, 줄이는 주문 제외),
     수량 버퍼 25%, 수수료 0.045% + 슬리피지 0.005%(분리), 펀딩비 반영, 교차 증거금 청산 점검(유지증거금 0.5%)
 10) 펀딩비 데이터 검증: 백테스트 전에 정산 시각·부과 시점·부호를 자동 점검, 실패 시 중단

사용법
  백테스트:  python bb_trend_breakout.py backtest <parquet 경로> [--seed-krw 1000000]
  자체 점검: python bb_trend_breakout.py selftest <parquet 경로>
  오늘 목표: python bb_trend_breakout.py targets  <parquet 경로> --equity-usdt 714

입력 데이터 (parquet, 5분봉, 두 심볼이 한 파일에)
  필수 컬럼: time(UTC), symbol(BTCUSDT/ETHUSDT), open, high, low, close, funding_rate
  funding_rate는 해당 시각에 확정된 최근 펀딩비가 앞으로 채워진(ffill) 값이어야 함

시간 규칙 (미래참조 방지)
  - 1시간봉 인덱스 = 봉 시작 시각(UTC). 봉 t의 포지션은 봉 t-1 종가까지의 정보로 결정
  - 일봉 D의 모든 값은 D일 1시간봉 24개로 계산, D+1 00:00 UTC(한국 09:00) 1시간봉부터 적용
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

ASSETS = ("BTC", "ETH")


# =============================================================================
# 설정
# =============================================================================
@dataclass
class Config:
    # 메인 추세
    vol_target: float = 0.60            # 자산별 연 목표 변동성
    mom_lookbacks: tuple = (20, 60, 120)
    rv_halflife: int = 10               # 실현분산 EWMA 반감기(일)
    regime_short: int = 7               # 국면 판단: 7일 vs 60일 실현변동성
    regime_long: int = 60
    regime_calm_weight: float = 0.5     # 변동성 확장 국면이 아닐 때 가중
    size_cap: float = 3.0               # 자산별 크기 상한 (일봉 단계)
    # 급락 후 롱
    crash_sigma: float = 3.0
    crash_hold_days: int = 3
    crash_weight: float = 0.25
    # 드로다운 역발상 오버레이
    dd_threshold: float = 0.15
    dd_normal_mult: float = 0.5
    dd_deep_mult: float = 1.0
    # 일봉 매매 버퍼
    daily_buffer: float = 0.20
    # 변동성 돌파 (일중)
    bo_k: float = 0.5
    bo_weight: float = 0.25
    # 연속 손실 휴식
    pause_losses: int = 5               # 추세 매매 연속 손실 횟수
    # 자산별 최종 배수와 합산 상한
    multiplier: dict = field(default_factory=lambda: {"BTC": 1.7, "ETH": 1.3})
    gross_cap: float = 2.0              # BTC+ETH 명목 합계 / 잔고 상한
    # 체결 규칙
    taker_fee: float = 0.00045          # 시장가 수수료 (0.05% × BNB 할인 10%)
    slippage: float = 0.00005           # 슬리피지 (체결가를 불리하게 조정)
    qty_step: dict = field(default_factory=lambda: {"BTC": 0.001, "ETH": 0.001})
    min_notional: dict = field(default_factory=lambda: {"BTC": 100.0, "ETH": 20.0})
    qty_buffer: float = 0.25            # 수량 기준 버퍼 (방향 전환은 항상 체결)
    maint_margin: float = 0.005         # 유지증거금률 (청산 점검용)
    # 구간
    start: str = "2022-06-01"           # 120일 모멘텀 워밍업 이후
    is_end: str = "2025-06-01"
    end: str = "2026-11-01"             # 펀딩비 데이터가 있는 마지막 시점


# =============================================================================
# 데이터
# =============================================================================
def load_hourly(path: str, end: str | None = None) -> dict[str, pd.DataFrame]:
    raw = pd.read_parquet(path, columns=["time", "symbol", "open", "high", "low", "close", "funding_rate"])
    raw["time"] = pd.to_datetime(raw["time"])
    out = {}
    for sym, g in raw.groupby("symbol"):
        g = g.set_index("time").sort_index()
        h = pd.DataFrame({
            "open": g.open.resample("1h").first(),
            "high": g.high.resample("1h").max(),
            "low": g.low.resample("1h").min(),
            "close": g.close.resample("1h").last(),
        })
        fr = g.funding_rate.resample("1h").last()
        h["settle_rate"] = np.where(h.index.hour % 8 == 0, fr, np.nan)   # 00/08/16 UTC 정산분
        if end:
            h = h[h.index < end]
        out[sym.replace("USDT", "")] = h
    return out


# =============================================================================
# 1) 일봉 신호: 메인 추세 + 급락 후 롱
# =============================================================================
def daily_signals(h: pd.DataFrame, cfg: Config) -> dict[str, pd.Series]:
    c = h.close
    r1h = np.log(c).diff()
    rv_d = (r1h ** 2).resample("1D").sum()                       # 일 실현분산
    dc = c.resample("1D").last()                                  # 일 종가 (= 다음날 00:00 가격)
    dret = np.log(dc).diff()
    sig_d = np.sqrt(rv_d.ewm(halflife=cfg.rv_halflife, adjust=False).mean())   # 예측 일변동성
    size = (cfg.vol_target / (sig_d * np.sqrt(365))).clip(upper=cfg.size_cap)

    trend = sum(np.sign(np.log(dc).diff(L)) for L in cfg.mom_lookbacks) / len(cfg.mom_lookbacks)
    v_s = np.sqrt(rv_d.rolling(cfg.regime_short).mean())
    v_l = np.sqrt(rv_d.rolling(cfg.regime_long).mean())
    regime_w = pd.Series(np.where(v_s > v_l, 1.0, cfg.regime_calm_weight), dc.index)
    main = trend * regime_w * size

    z = dret / sig_d.shift(1)                                     # 전일까지의 예측 변동성 대비
    crash = pd.Series(np.where(z < -cfg.crash_sigma, 1.0, np.nan), dc.index)
    crash = crash.ffill(limit=cfg.crash_hold_days - 1).fillna(0)
    daily = pd.Series(np.where(crash != 0, (1 - cfg.crash_weight) * main + cfg.crash_weight * crash * size, main),
                      dc.index)
    return dict(dc=dc, size=size, trend=trend, regime_w=regime_w, main=main, crash=crash, daily=daily, sig_d=sig_d)


def apply_daily_buffer(p: pd.Series, f: float) -> pd.Series:
    ref = p.abs().rolling(60, min_periods=10).mean().fillna(p.abs())
    out, cur = np.zeros(len(p)), 0.0
    for i, (tgt, r) in enumerate(zip(p.fillna(0).to_numpy(), ref.to_numpy())):
        if np.sign(tgt) != np.sign(cur) or abs(tgt - cur) > f * r:
            cur = tgt
        out[i] = cur
    return pd.Series(out, p.index)


def daily_to_hourly(p: pd.Series, hidx: pd.DatetimeIndex, cfg: Config) -> pd.Series:
    p = p.clip(-cfg.size_cap, cfg.size_cap).fillna(0).copy()
    p.index = p.index + pd.Timedelta("1D")                        # D일 결정 → D+1 00:00부터
    return 0.5 * p.reindex(hidx, method="ffill").fillna(0)        # 자산별 잔고 50% 배정


def weight_pnl(H: dict, pos: dict, cfg: Config) -> pd.Series:
    """비중 기반 1시간 손익 (오버레이용 그림자 손익곡선)."""
    tot = None
    for s, h in H.items():
        p = pos[s]
        r = h.close.pct_change().fillna(0)
        x = p * r - p.diff().abs().fillna(p.abs()) * (cfg.taker_fee + cfg.slippage) - p * h.settle_rate.shift(-1).fillna(0)
        tot = x if tot is None else tot.add(x, fill_value=0)
    return tot


# =============================================================================
# 2) 추세 다리 (일봉 신호 → 버퍼 → 1시간 → 드로다운 역발상 오버레이)
# =============================================================================
def trend_leg(H: dict, cfg: Config):
    sig = {s: daily_signals(H[s], cfg) for s in ASSETS}
    pre = {s: daily_to_hourly(apply_daily_buffer(sig[s]["daily"], cfg.daily_buffer), H[s].index, cfg) for s in ASSETS}
    r = weight_pnl(H, pre, cfg)
    eq = (1 + r[r.index >= cfg.start]).cumprod().resample("1D").last()
    dd = eq / eq.cummax() - 1
    mult = pd.Series(np.where(dd < -cfg.dd_threshold, cfg.dd_deep_mult, cfg.dd_normal_mult), dd.index)
    mult.index = mult.index + pd.Timedelta("1D")
    pos = {}
    for s in ASSETS:
        m = mult.reindex(H[s].index, method="ffill").fillna(cfg.dd_normal_mult)
        pos[s] = (pre[s] * m).clip(-0.5 * cfg.size_cap, 0.5 * cfg.size_cap)
    return pos, sig, dd


# =============================================================================
# 3) 변동성 돌파 다리 (일중, 추세 '약' 국면에서만)
# =============================================================================
def breakout_leg(H: dict, sig: dict, cfg: Config) -> dict[str, pd.Series]:
    weak = (sig["BTC"]["trend"].abs() < 0.999).astype(float)       # BTC 3개 기간 추세가 엇갈림
    weak.index = weak.index + pd.Timedelta("1D")
    pos = {}
    for s in ASSETS:
        h = H[s]
        d = pd.DataFrame({"open": h.open.resample("1D").first(), "high": h.high.resample("1D").max(),
                          "low": h.low.resample("1D").min()})
        rng = (d.high - d.low).shift(1)                           # 전일 변동폭
        size = sig[s]["size"].shift(1)                             # 전일까지의 변동성 기준 크기
        day = h.index.normalize()
        o, R, sz = d.open.reindex(day).to_numpy(), rng.reindex(day).to_numpy(), size.reindex(day).to_numpy()
        c, hr = h.close.to_numpy(), h.index.hour.to_numpy()
        p, state = np.zeros(len(h)), 0
        for i in range(len(h)):
            if hr[i] == 0:
                state = 0                                          # 매일 00시 UTC에 청산
            p[i] = state * (0 if np.isnan(sz[i]) else sz[i])
            if state == 0 and hr[i] < 23 and not np.isnan(R[i]):   # 이번 봉 종가로 판정 → 다음 봉부터 보유
                if c[i] >= o[i] + cfg.bo_k * R[i]:
                    state = 1
                elif c[i] <= o[i] - cfg.bo_k * R[i]:
                    state = -1
        gate = weak.reindex(h.index, method="ffill").fillna(0)
        pos[s] = 0.5 * cfg.bo_weight * pd.Series(p, h.index).clip(-cfg.size_cap, cfg.size_cap) * gate
    return pos


def trend_episodes(H: dict, tpos: dict, s: str) -> list[tuple]:
    """추세 다리의 방향 유지 구간 = 매매 1회. (시작일, 종료일, 방향, 포지션 기준 수익률)"""
    w = tpos[s].resample("1D").first()                    # D일 동안 보유한 비중
    dc = H[s].close.resample("1D").last()
    r = dc / dc.shift(1) - 1                               # D일 00:00 → D+1 00:00 수익률
    sg = np.sign(w).fillna(0).to_numpy(); days = w.index; out = []; i = 0
    while i < len(days):
        if sg[i] == 0:
            i += 1; continue
        j = i
        while j + 1 < len(days) and sg[j + 1] == sg[i]:
            j += 1
        ww, rr = w.iloc[i:j + 1], r.iloc[i:j + 1]
        out.append((days[i], days[j], sg[i], float((ww * rr).sum() / ww.abs().mean())))
        i = j + 1
    return out


def loss_streak_pause(H: dict, tpos: dict, sig: dict, cfg: Config) -> dict[str, pd.Series]:
    """자산별: 추세 매매가 pause_losses번 연속 손실 → 다음날부터 휴식,
    20·60·120일 추세가 모두 한 방향(|추세점수|=1)이 되면 재개. 반환: 1시간 단위 휴식 여부(bool)."""
    out = {}
    for s in ASSETS:
        trend = sig[s]["trend"]; ends = {e[1]: e[3] for e in trend_episodes(H, tpos, s)}
        paused = pd.Series(False, trend.index); on = False; streak = 0
        for d in trend.index:
            if on and abs(trend.get(d, 0)) >= 0.999:
                on = False
            if d in ends and not on:
                streak = streak + 1 if ends[d] < 0 else 0
                if streak >= cfg.pause_losses:
                    on = True; streak = 0
            paused[d] = on
        paused = paused.shift(1, fill_value=False)        # D일 판정 → D+1일부터 적용
        out[s] = paused.reindex(H[s].index.normalize()).fillna(False).to_numpy()
    return out


def target_weights(H: dict, cfg: Config):
    """자산별 1시간 목표 비중(잔고 대비 명목, 부호 = 방향). 휴식·배수·합산 상한까지 적용된 최종값."""
    tpos, sig, dd = trend_leg(H, cfg)
    bpos = breakout_leg(H, sig, cfg)
    pause = loss_streak_pause(H, tpos, sig, cfg)
    W = {s: (tpos[s].where(~pause[s], 0.0) + bpos[s].reindex(tpos[s].index).fillna(0)) * cfg.multiplier[s]
         for s in ASSETS}
    gross = sum(W[s].abs() for s in ASSETS)
    scale = np.minimum(1.0, cfg.gross_cap / gross.replace(0, np.nan)).fillna(1.0)
    W = {s: W[s] * scale for s in ASSETS}
    return W, dict(trend=tpos, breakout=bpos, signals=sig, strategy_dd=dd, pause=pause, cap_scale=scale)


# =============================================================================
# 4) 실계좌 규칙 체결 시뮬레이션
# =============================================================================
def simulate(H: dict, W: dict, cfg: Config, seed_usdt: float):
    idx = H["BTC"].index
    idx = idx[idx >= cfg.start]
    P = {s: H[s].close.reindex(idx).to_numpy() for s in ASSETS}
    HI = {s: H[s].high.reindex(idx).to_numpy() for s in ASSETS}
    LO = {s: H[s].low.reindex(idx).to_numpy() for s in ASSETS}
    FR = {s: H[s].settle_rate.shift(-1).fillna(0).reindex(idx).fillna(0).to_numpy() for s in ASSETS}
    Wv = {s: W[s].reindex(idx).fillna(0).to_numpy() for s in ASSETS}
    E, q = seed_usdt, {s: 0.0 for s in ASSETS}
    eq, fees, slip_tot, liq, min_room, n_orders = np.empty(len(idx)), 0.0, 0.0, [], np.inf, 0
    for t in range(len(idx)):
        if E <= 0:
            eq[t:] = 0
            break
        for s in ASSETS:                                            # 봉 시작(직전 종가)에 목표로 조정
            px = P[s][t - 1] if t > 0 else P[s][t]
            tgt = np.round(Wv[s][t] * E / px / cfg.qty_step[s]) * cfg.qty_step[s]
            d = tgt - q[s]
            if abs(d) < 1e-12:
                continue
            flip = np.sign(tgt) != np.sign(q[s])
            if not flip and abs(d) <= cfg.qty_buffer * max(abs(q[s]), abs(tgt)):
                continue                                            # 수량 버퍼
            reduce_only = abs(tgt) < abs(q[s]) and (tgt == 0 or not flip)   # 줄이기·전량 청산 (최소 금액 면제)
            if not reduce_only and abs(d) * px < cfg.min_notional[s]:
                continue                                            # 신규·증가·방향전환 주문은 최소 금액 적용
            fill = px * (1 + cfg.slippage * np.sign(tgt - q[s]))   # 살 때 비싸게, 팔 때 싸게
            slip = abs(tgt - q[s]) * abs(fill - px)
            c = abs(tgt - q[s]) * fill * cfg.taker_fee
            E -= c + slip; fees += c; slip_tot += slip; q[s] = tgt; n_orders += 1
        if t > 0:
            worst, notional = E, 0.0                                # 봉 내 최악 시점 청산 점검
            for s in ASSETS:
                adv = LO[s][t] if q[s] > 0 else HI[s][t]
                worst += q[s] * (adv - P[s][t - 1]); notional += abs(q[s]) * adv
            if notional > 0:
                min_room = min(min_room, (worst - cfg.maint_margin * notional) / E)
                if worst <= cfg.maint_margin * notional:
                    liq.append(idx[t]); E = 0.0; eq[t] = 0.0
                    continue
            for s in ASSETS:
                E += q[s] * (P[s][t] - P[s][t - 1]) - q[s] * P[s][t] * FR[s][t]
        eq[t] = E
    equity = pd.Series(eq, idx)
    return equity, dict(fees=fees, slippage=slip_tot, liquidations=liq, min_liq_room=min_room, orders=n_orders)


def metrics(equity: pd.Series, cfg: Config) -> dict:
    d = equity.resample("1D").last().pct_change().fillna(0)

    def one(x):
        e = (1 + x).cumprod()
        m = e.resample("ME").last(); mm = m.pct_change(); mm.iloc[0] = m.iloc[0] - 1
        yrs = (x.index[-1] - x.index[0]).days / 365
        return dict(monthly=(e.iloc[-1] ** (1 / len(mm)) - 1) * 100, annual=(e.iloc[-1] ** (1 / yrs) - 1) * 100,
                    mdd=(e / e.cummax() - 1).min() * 100, sharpe=x.mean() / x.std() * np.sqrt(365),
                    worst_day=x.min() * 100, loss_months=(mm < 0).mean() * 100)
    full = one(d)
    is_ = one(d[d.index < cfg.is_end]); oos = one(d[d.index >= cfg.is_end])
    yearly = ((1 + d).resample("YE").prod() - 1) * 100
    return dict(full=full, IS=is_, OOS=oos, yearly={k.year: round(v, 1) for k, v in yearly.items()})


# =============================================================================
# 펀딩비 데이터·시점 검증 (백테스트 전에 자동 실행)
# =============================================================================
def validate_funding(path: str) -> None:
    """① 원본 5분봉에서 펀딩비 값이 정산 시각(00·08·16시 UTC, 0~5분)에만 바뀌는지."""
    raw = pd.read_parquet(path, columns=["time", "symbol", "funding_rate"])
    raw["time"] = pd.to_datetime(raw["time"])
    for sym, g in raw.groupby("symbol"):
        fr = g.set_index("time").sort_index().funding_rate.dropna()
        ch = fr.index[1:][(fr.diff().iloc[1:] != 0).to_numpy()]
        bad = [t for t in ch if not (t.hour % 8 == 0 and t.minute <= 5)]
        assert not bad, f"{sym}: 정산 시각이 아닌 때 펀딩비가 바뀜 (예: {bad[:3]})"


def _synthetic(settle_hour: int, rate: float, w: float) -> tuple[dict, dict, Config]:
    idx = pd.date_range("2024-01-01", periods=24, freq="1h")
    H, W = {}, {}
    for s in ASSETS:
        h = pd.DataFrame({"open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0}, index=idx)
        h["settle_rate"] = np.where(idx.hour == settle_hour, rate, np.nan)
        H[s] = h; W[s] = pd.Series(w if s == "BTC" else 0.0, idx)
    cfg = Config(start="2024-01-01", is_end="2024-01-02", taker_fee=0.0, slippage=0.0, gross_cap=99, qty_buffer=0.0)
    cfg.min_notional = {"BTC": 0.0, "ETH": 0.0}; cfg.qty_step = {"BTC": 1e-9, "ETH": 1e-9}
    return H, W, cfg


def selftest_funding() -> None:
    """② 정산 펀딩비가 정산 직전 1시간 봉 보유분에 정확히 한 번 부과되는지, ③ 부호(롱 지불/숏 수취)가 맞는지."""
    for w, expect in [(1.0, -0.001), (-1.0, +0.001)]:          # 롱이면 0.1% 지불, 숏이면 0.1% 수취
        H, W, cfg = _synthetic(settle_hour=8, rate=0.001, w=w)
        eq, _ = simulate(H, W, cfg, seed_usdt=1000.0)
        chg = eq.pct_change().fillna(0)
        hit = chg[chg.abs() > 1e-12]
        assert len(hit) == 1, f"펀딩비가 {len(hit)}번 부과됨 (1번이어야 함)"
        assert hit.index[0].hour == 7, f"펀딩비가 {hit.index[0].hour}시 봉에 부과됨 (08:00 정산 → 07시 봉이어야 함)"
        assert abs(hit.iloc[0] - expect) < 1e-9, f"부호/크기 오류: {hit.iloc[0]} (기대 {expect})"


def selftest_settle_alignment(H: dict) -> None:
    """④ 손익용 정산 펀딩비가 00·08·16시 봉에만 들어가 있는지."""
    for s, h in H.items():
        hrs = h.settle_rate.dropna().index.hour
        assert set(hrs) <= {0, 8, 16}, f"{s}: 정산 시각이 아닌 봉에 펀딩비가 있음 {sorted(set(hrs) - {0, 8, 16})}"


# =============================================================================
# 5) 실거래용: 현재 시점 목표 포지션
# =============================================================================
def current_targets(H: dict, cfg: Config, equity_usdt: float) -> pd.DataFrame:
    W, parts = target_weights(H, cfg)
    t = H["BTC"].index[-1]
    rows = []
    for s in ASSETS:
        sg = parts["signals"][s]
        day = sg["dc"].index[sg["dc"].index <= t.normalize() - pd.Timedelta("1D")][-1]   # 적용 중인 일봉 신호
        w = float(W[s].iloc[-1]); px = float(H[s].close.iloc[-1])
        qty = np.round(w * equity_usdt / px / cfg.qty_step[s]) * cfg.qty_step[s]
        rows.append(dict(asset=s, 기준시각_UTC=t, 신호일=day.date(), 추세점수=round(float(sg["trend"][day]), 2),
                         변동성크기=round(float(sg["size"][day]), 2), 국면가중=float(sg["regime_w"][day]),
                         급락롱활성=bool(sg["crash"][day] != 0), 전략DD=round(float(parts["strategy_dd"].iloc[-1]) * 100, 1),
                         돌파비중=round(float(parts["breakout"][s].iloc[-1]), 3), 연속손실휴식=bool(parts["pause"][s][-1]),
                         배수=cfg.multiplier[s], 합산상한축소=round(float(parts["cap_scale"].iloc[-1]), 3),
                         목표비중=round(w, 3), 목표명목_USDT=round(w * equity_usdt, 1), 목표수량=qty,
                         방향="LONG" if qty > 0 else ("SHORT" if qty < 0 else "FLAT")))
    return pd.DataFrame(rows)


# =============================================================================
# CLI
# =============================================================================
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["backtest", "targets", "selftest"])
    ap.add_argument("parquet")
    ap.add_argument("--seed-krw", type=float, default=1_000_000)
    ap.add_argument("--krw-per-usdt", type=float, default=1400)
    ap.add_argument("--equity-usdt", type=float, default=None)
    a = ap.parse_args()
    cfg = Config()
    pd.set_option("display.width", 200)
    if a.mode in ("backtest", "selftest"):
        validate_funding(a.parquet); selftest_funding()
        H = load_hourly(a.parquet, end=cfg.end); selftest_settle_alignment(H)
        print("펀딩비 검증 통과: 정산 시각 / 부과 시점 / 부호 / 정렬")
        if a.mode == "selftest":
            return
        W, _ = target_weights(H, cfg)
        seed = a.seed_krw / a.krw_per_usdt
        eq, info = simulate(H, W, cfg, seed)
        m = metrics(eq, cfg)
        f = lambda x: {k: round(v, 2) for k, v in x.items()}
        print(f"시드 {a.seed_krw:,.0f}원 ({seed:,.1f} USDT), 기간 {cfg.start} ~ {cfg.end}")
        print("전체 :", f(m["full"])); print("설계 :", f(m["IS"])); print("검증 :", f(m["OOS"]))
        print("연도별(%):", m["yearly"])
        print(f"최종 잔고 {eq.iloc[-1] * a.krw_per_usdt:,.0f}원 | 주문 {info['orders']}회 | 누적 수수료 {info['fees']:.1f} USDT"
              f" | 슬리피지 누적 {info['slippage']:.1f} USDT | 청산 {len(info['liquidations'])}회 | 청산까지 최소 여유 {info['min_liq_room'] * 100:.0f}%")
    else:
        H = load_hourly(a.parquet)
        eq_usdt = a.equity_usdt or a.seed_krw / a.krw_per_usdt
        print(current_targets(H, cfg, eq_usdt).T.to_string())


if __name__ == "__main__":
    main()
