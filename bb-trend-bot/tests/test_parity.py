"""실거래 경로(planner.plan + PaperBroker)가 백테스트 simulate()와 같은 손익곡선을 내는지 검사."""
import numpy as np
import pandas as pd

import bb_trend_breakout as bt
from bbbot.brokers import PaperBroker
from bbbot.planner import plan


def _paper_run(H, W, cfg, seed, tmp_path):
    idx = H["BTC"].index
    i0 = int(np.searchsorted(idx, pd.Timestamp(cfg.start)))
    pb = PaperBroker(tmp_path / "paper.json", seed, cfg.taker_fee, cfg.slippage)
    eq_at_start, n_orders = {}, 0
    for i in range(i0, len(idx)):
        view = {s: H[s].iloc[: i + 1] for s in bt.ASSETS}         # 봉 i 시작 시점에 보이는 데이터
        t = idx[i]
        E, q, px = pb.snapshot(view)
        eq_at_start[t] = E
        for s in bt.ASSETS:
            d = plan(s, float(W[s].iloc[i]), E, px[s], q[s], cfg.qty_step[s], cfg.min_notional[s], cfg.qty_buffer)
            if d.order:
                f = pb.execute(d.order, "t")
                E -= f.fee + f.slippage_cost
                n_orders += 1
        pb.end_cycle(t)
    return pd.Series(eq_at_start), n_orders


def test_paper_matches_simulate(hourly, cfg, tmp_path):
    H = {s: h.copy() for s, h in hourly.items()}
    # simulate()는 첫 봉에서만 P[t-1] 대신 P[t]를 쓴다 → 첫 봉 종가를 직전 종가와 같게 맞춰 그 차이를 없앰
    i0 = int(np.searchsorted(H["BTC"].index, pd.Timestamp(cfg.start)))
    for s in bt.ASSETS:
        H[s].iloc[i0, H[s].columns.get_loc("close")] = H[s].close.iloc[i0 - 1]
    W, _ = bt.target_weights(H, cfg)
    seed = 714.0
    eq_sim, info = bt.simulate(H, W, cfg, seed)
    assert not info["liquidations"]
    eq_paper, n = _paper_run(H, W, cfg, seed, tmp_path)
    # simulate의 eq[t] = 봉 t 끝 잔고 = 페이퍼의 봉 t+1 시작 잔고
    a = eq_sim.iloc[:-1].to_numpy()
    b = eq_paper.iloc[1:].to_numpy()
    assert n == info["orders"], f"주문 수 다름: paper {n} vs simulate {info['orders']}"
    assert np.max(np.abs(a / b - 1)) < 1e-9, f"최대 상대오차 {np.max(np.abs(a / b - 1))}"
    assert info["orders"] > 100 and abs(eq_sim.iloc[-1] / seed - 1) > 0.01


def test_plan_rules():
    # 수량 버퍼: 25% 이하 변화는 무시
    assert plan("BTC", 0.5, 1000, 100.0, 5.0, 0.001, 100, 0.25).order is None
    d = plan("BTC", 0.5, 1000, 100.0, 3.0, 0.001, 100, 0.25)          # 3 → 5: 40% 증가
    assert d.order and d.order.side == "BUY" and abs(d.order.qty - 2.0) < 1e-12 and not d.order.reduce_only
    # 최소 주문 금액: 늘리는 주문만
    assert plan("BTC", 0.05, 1000, 100.0, 0.0, 0.001, 100, 0.25).order is None   # 50 USDT 신규 → 막힘
    d = plan("BTC", 0.0, 1000, 100.0, 0.3, 0.001, 100, 0.25)                   # 30 USDT 전량 청산 → 허용
    assert d.order and d.order.reduce_only and d.order.side == "SELL"
    # 방향 전환은 버퍼와 무관하게 한 번에
    d = plan("ETH", -0.01, 1000, 10.0, 0.5, 0.001, 0, 0.25)
    assert d.order and d.order.side == "SELL" and abs(d.order.qty - 1.5) < 1e-12 and not d.order.reduce_only
    # 수량 단위 반올림
    assert plan("BTC", 0.3333, 1000, 30000.0, 0.0, 0.001, 0, 0.25).target_qty == 0.011
