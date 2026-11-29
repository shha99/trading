"""미래참조 검사: 시각 t까지만 있는 데이터로 계산한 목표 비중이 전체 데이터로 계산한 값과 같아야 한다.

실거래 봇은 매시간 '지금까지의 데이터'로 target_weights를 다시 계산한다. 그래서 이 테스트가
통과하면 (1) 백테스트에 미래참조가 없고 (2) 실거래 봇이 백테스트와 같은 비중을 낸다는 뜻이다.
추가로, 진행 중인 마지막 봉(t)의 고가·저가·종가를 바꿔도 t의 목표가 그대로인지도 본다.
"""
import numpy as np
import pandas as pd

import bb_trend_breakout as bt


def _cut(H, t, perturb=False):
    out = {}
    for s, h in H.items():
        x = h[h.index <= t].copy()
        if perturb:                                    # 진행 중 봉의 값은 아직 모른다
            x.loc[t, ["high", "low", "close"]] = x.loc[t, ["high", "low", "close"]] * [1.3, 0.7, 0.75]
            x.loc[t, "settle_rate"] = np.nan
        out[s] = x
    return out


def test_targets_are_causal(hourly, cfg):
    W_full, parts = bt.target_weights(hourly, cfg)
    idx = hourly["BTC"].index
    rng = np.random.default_rng(0)
    # 자정 경계, 돌파가 켜져 있던 시각, 휴식 중 시각, 무작위 시각을 섞는다
    cand = list(rng.choice(idx[idx >= "2022-07-01"], 25, replace=False))
    cand += [pd.Timestamp("2023-01-01 00:00"), pd.Timestamp("2023-01-01 01:00"), pd.Timestamp("2023-05-17 23:00")]
    bo = parts["breakout"]["BTC"]
    cand += list(bo[bo != 0].index[::997][:5])
    for s in bt.ASSETS:
        ps = pd.Series(parts["pause"][s], idx)
        if ps.any():
            cand.append(ps[ps].index[len(ps[ps]) // 2])
    for t in cand:
        for perturb in (False, True):
            W_cut, _ = bt.target_weights(_cut(hourly, t, perturb), cfg)
            for s in bt.ASSETS:
                a, b = float(W_cut[s].loc[t]), float(W_full[s].loc[t])
                assert abs(a - b) < 1e-12, f"{s} {t} perturb={perturb}: 잘린 데이터 {a} != 전체 {b}"


def test_all_legs_exercised(hourly, cfg):
    """합성 데이터가 각 다리를 실제로 건드리는지 (테스트가 헛돌지 않게)."""
    W, parts = bt.target_weights(hourly, cfg)
    assert (parts["breakout"]["BTC"] != 0).mean() > 0.02
    assert any(parts["signals"][s]["crash"].sum() > 0 for s in bt.ASSETS)
    assert parts["pause"]["BTC"].dtype == bool and parts["pause"]["ETH"].dtype == bool
