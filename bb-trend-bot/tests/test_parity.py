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
    return pd.Series(eq_at_start), n_orders, pb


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
    eq_paper, n, pb = _paper_run(H, W, cfg, seed, tmp_path)
    # simulate의 eq[t] = 봉 t 끝 잔고 = 페이퍼의 봉 t+1 시작 잔고
    a = eq_sim.iloc[:-1].to_numpy()
    b = eq_paper.iloc[1:].to_numpy()
    assert n == info["orders"], f"주문 수 다름: paper {n} vs simulate {info['orders']}"
    assert np.max(np.abs(a / b - 1)) < 1e-9, f"최대 상대오차 {np.max(np.abs(a / b - 1))}"
    assert info["orders"] > 100 and abs(eq_sim.iloc[-1] / seed - 1) > 0.01
    # 봉 안 최악가 청산 점검도 같은 값 (청산선까지 최소 여유)
    assert abs(pb.st["min_liq_room"] - info["min_liq_room"]) < 1e-9


def _flat_market(n=48, rate=0.0, no_funding=False):
    idx = pd.date_range("2024-01-01", periods=n, freq="1h")
    H = {}
    for s in bt.ASSETS:
        h = pd.DataFrame({"open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0}, index=idx)
        h["settle_rate"] = np.nan if no_funding else np.where(idx.hour % 8 == 0, rate, np.nan)
        H[s] = h
    return H, idx


def test_paper_liquidation_matches_simulate(tmp_path):
    H, idx = _flat_market()
    H["BTC"].iloc[30, H["BTC"].columns.get_loc("low")] = 79.0     # 5배 롱이 봉 안에서 −21% → 청산
    W = {"BTC": pd.Series(5.0, idx), "ETH": pd.Series(0.0, idx)}
    cfg = bt.Config(start="2024-01-01", is_end="2024-01-02", gross_cap=99)
    cfg.min_notional = {"BTC": 0.0, "ETH": 0.0}
    eq, info = bt.simulate(H, W, cfg, 1000.0)
    assert info["liquidations"] == [idx[30]]
    pb = PaperBroker(tmp_path / "p.json", 1000.0, cfg.taker_fee, cfg.slippage, cfg.maint_margin)
    for i in range(1, len(idx)):
        view = {s: H[s].iloc[: i + 1] for s in bt.ASSETS}
        E, q, px = pb.snapshot(view)
        if pb.liquidated_at is not None:
            break
        d = plan("BTC", 5.0, E, px["BTC"], q["BTC"], cfg.qty_step["BTC"], 0.0, cfg.qty_buffer)
        if d.order:
            pb.execute(d.order, "t")
        pb.end_cycle(idx[i])
    assert pb.liquidated_at == idx[30] and pb.st["equity"] == 0.0


def test_paper_long_downtime_charges_all_funding(tmp_path):
    """봇이 20일 꺼져 있어도 그 사이 정산 60번의 펀딩비가 전부 부과된다."""
    H, idx = _flat_market(n=24 * 22, rate=0.0003)
    H["BTC"]["close"] = np.linspace(100, 120, len(idx))
    H["BTC"]["high"], H["BTC"]["low"] = H["BTC"].close + 1, H["BTC"].close - 1
    pb = PaperBroker(tmp_path / "p.json", 1000.0, 0.0, 0.0)
    v = {s: H[s].iloc[:3] for s in bt.ASSETS}
    pb.snapshot(v)
    pb.st["q"]["BTC"] = 2.0                                          # 봉 2부터 2 BTC 롱 보유
    pb.end_cycle(idx[2])
    E0, p0 = pb.st["equity"], pb.st["last_px"]["BTC"]
    E, _, px = pb.snapshot({s: H[s] for s in bt.ASSETS})             # 22일 뒤 한 번에
    c = H["BTC"].close
    settles = [T for T in idx if T.hour % 8 == 0 and idx[2] < T <= idx[-1]]
    expect = E0 + 2.0 * (px["BTC"] - p0) - sum(2.0 * c[T - pd.Timedelta("1h")] * 0.0003 for T in settles)
    assert len(settles) >= 60 and abs(E - expect) < 1e-9


def test_paper_late_funding_uses_position_at_settlement(tmp_path):
    """정산 직후 펀딩비가 늦게 올라와도, 다음 주기에 정산 시각 보유 수량으로 부과된다."""
    H, idx = _flat_market(n=12, no_funding=True)
    pb = PaperBroker(tmp_path / "p.json", 1000.0, 0.0, 0.0)
    pb.snapshot({s: H[s].iloc[:2] for s in bt.ASSETS}); pb.st["q"]["BTC"] = 1.0; pb.end_cycle(idx[1])
    pb.snapshot({s: H[s].iloc[:8] for s in bt.ASSETS}); pb.end_cycle(idx[7])
    late = {s: H[s].iloc[:9].copy() for s in bt.ASSETS}              # 08시 정산분이 아직 없음
    pb.snapshot(late); pb.st["q"]["BTC"] = -3.0; pb.end_cycle(idx[8])    # 08시에 숏으로 전환
    H["BTC"].loc[idx[8], "settle_rate"] = 0.001                       # 이제야 올라옴
    E, _, _ = pb.snapshot({s: H[s].iloc[:10] for s in bt.ASSETS})
    assert abs(E - (1000.0 - 1.0 * 100.0 * 0.001)) < 1e-9             # 07시 봉 보유분(롱 1)으로 부과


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
