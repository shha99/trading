"""CLI.

  python -m bbbot run        24시간 루프 (매시 정각 + 20초)
  python -m bbbot once       한 주기만 실행 (cron 방식으로 돌릴 때)
  python -m bbbot targets    현재 목표 포지션만 계산해서 출력 (주문 없음)
  python -m bbbot status     최근 기록·정지 여부
  python -m bbbot backtest   바이낸스에서 받은 데이터로 전략 백테스트 (parquet 불필요)
  python -m bbbot flatten    전량 청산 후 정지
  python -m bbbot resume     정지 해제
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))   # bb_trend_breakout.py

import pandas as pd  # noqa: E402

import bb_trend_breakout as bt  # noqa: E402

from .config import BotSettings  # noqa: E402


def _logging(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    fh = RotatingFileHandler(data_dir / "bot.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    root.handlers = [sh, fh]


def main() -> None:
    ap = argparse.ArgumentParser(prog="bbbot")
    ap.add_argument("cmd", choices=["run", "once", "targets", "status", "backtest", "flatten", "resume"])
    ap.add_argument("--seed-usdt", type=float, default=714.0, help="backtest 시드")
    a = ap.parse_args()

    s = BotSettings()
    _logging(s.data_dir)
    from .runner import Bot, flatten_now

    if a.cmd == "resume":
        from .store import BotState
        st = BotState(s.data_dir / f"state_{s.mode}.json")
        print("정지 해제:", st.d.get("halted"))
        st.d["halted"] = None
        st.d["peak_equity"] = None          # 차단기 기준점도 현재 잔고부터 다시
        st.save()
        for f in ("KILL",):
            (s.data_dir / f).unlink(missing_ok=True)
        return

    if a.cmd == "backtest":
        from .binance_api import FuturesREST
        from .market_data import MarketData
        cfg = bt.Config()
        H = MarketData(FuturesREST(s.market_data_url), s.data_dir, s.history_start).sync()
        H = {k: v[v.index < cfg.end] for k, v in H.items()}
        W, _ = bt.target_weights(H, cfg)
        eq, info = bt.simulate(H, W, cfg, a.seed_usdt)
        m = bt.metrics(eq, cfg)
        f = lambda x: {k: round(v, 2) for k, v in x.items()}  # noqa: E731
        print(f"기간 {cfg.start} ~ {H['BTC'].index[-1]}, 시드 {a.seed_usdt} USDT")
        print("전체:", f(m["full"]), "\n설계:", f(m["IS"]), "\n검증:", f(m["OOS"]), "\n연도별:", m["yearly"])
        print(f"최종 {eq.iloc[-1]:.1f} USDT | 주문 {info['orders']} | 수수료 {info['fees']:.1f} | 청산 {len(info['liquidations'])}")
        return

    bot = Bot(s)
    if a.cmd == "run":
        bot.run_forever()
    elif a.cmd == "once":
        bot.setup()
        print(json.dumps(bot.run_cycle(), ensure_ascii=False, indent=1, default=str))
    elif a.cmd == "targets":
        H = bot.md.sync()
        W, parts = bt.target_weights(H, bot.cfg)
        t = H["BTC"].index[-1]
        E, q, px = bot.broker.snapshot(H) if s.mode != "paper" else (s.paper_seed_usdt, {k: 0 for k in W}, None)
        d = bot._detail(t, H, parts, {k: float(W[k].iloc[-1]) for k in W}, E, q, px or {})
        print(json.dumps(d, ensure_ascii=False, indent=1, default=str))
    elif a.cmd == "status":
        print("모드:", s.mode, "| 정지:", bot.state.d.get("halted"), "| 최고 잔고:", bot.state.d.get("peak_equity"))
        hb = s.data_dir / "heartbeat"
        print("마지막 하트비트:", hb.read_text() if hb.exists() else "없음")
        since = (pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=30)).isoformat()
        rows = bot.journal.slippage_summary(since)
        if rows:
            print("최근 30일 슬리피지 (bp, +면 불리 / 백테스트 가정 +0.5bp):")
            for asset, n, ex, cl, clw in rows:
                print(f"  {asset}: {n}건 | 체결(주문 직전가 대비) {ex:+.2f} | 직전 종가 대비 {cl:+.2f}"
                      f" (금액 가중 {clw:+.2f})")
        for bar, eq, det in bot.journal.last_cycles(12):
            d = json.loads(det)
            print(bar, f"잔고 {eq:,.1f}", d.get("status"), "비중", d.get("weights"), "수량", d.get("qty"))
    elif a.cmd == "flatten":
        flatten_now(bot)


if __name__ == "__main__":
    main()
