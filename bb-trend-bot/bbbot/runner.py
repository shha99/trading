"""24시간 실행 루프.

매시 정각 + CYCLE_DELAY_SEC(기본 20초)에 한 번:
  1) 시세·펀딩비 동기화 (2022-01-01부터 전체, 증분)
  2) 데이터 신선도 점검 (현재 봉이 들어왔는지, 직전 봉 종가가 있는지)
  3) bb_trend_breakout.target_weights() → 현재 봉의 자산별 목표 비중
  4) 계좌 잔고·포지션 조회
  5) 안전장치: 수동 정지 파일, 계좌 DD 차단기
  6) planner.plan()으로 simulate()와 같은 규칙의 주문 계획 → 최종 점검 → 시장가 주문
  7) 기록(SQLite)·알림(텔레그램)·하트비트

목표 비중 기반이라 몇 시간 꺼졌다 켜져도 다음 주기에 목표로 맞춰진다(멱등).
"""
from __future__ import annotations

import logging
import signal
import time
from pathlib import Path

import numpy as np
import pandas as pd

import bb_trend_breakout as bt

from .binance_api import FuturesREST
from .brokers import BinanceBroker, PaperBroker
from .config import SYMBOL, BotSettings
from .market_data import MarketData, check_fresh
from .notify import Notifier
from .planner import Order, plan
from .store import BotState, Journal

log = logging.getLogger(__name__)
ASSETS = bt.ASSETS


class Bot:
    def __init__(self, s: BotSettings, cfg: bt.Config | None = None, market: MarketData | None = None,
                 broker=None, notifier: Notifier | None = None):
        s.validate()
        self.s, self.cfg = s, cfg or bt.Config()
        self.dir = Path(s.data_dir)
        self.md = market or MarketData(FuturesREST(s.market_data_url), self.dir, s.history_start)
        self.journal = Journal(self.dir / f"journal_{s.mode}.sqlite")
        self.state = BotState(self.dir / f"state_{s.mode}.json")
        self.notify = notifier or Notifier(s.telegram_token, s.telegram_chat_id, prefix=f"[BB봇 {s.mode}] ")
        if broker is not None:
            self.broker = broker
        elif s.mode == "paper":
            self.broker = PaperBroker(self.dir / "paper_account.json", s.paper_seed_usdt, self.cfg.taker_fee,
                                      self.cfg.slippage, self.cfg.maint_margin)
        else:
            self.broker = BinanceBroker(FuturesREST(s.trade_url, s.api_key, s.api_secret), s.leverage, self.cfg.taker_fee)
        self.step = dict(self.cfg.qty_step)
        self.min_notional = dict(self.cfg.min_notional)
        self._stop = False

    # ------------------------------------------------------------------ 준비
    def setup(self) -> None:
        if isinstance(self.broker, BinanceBroker):
            for w in self.broker.setup():
                self._warn(w)
            for a, f in self.broker.filters.items():
                # 거래소 값이 백테스트 가정보다 까다로우면 거래소 값을 따른다
                if f["step"] > self.step[a] + 1e-15 or f["min_notional"] > self.min_notional[a]:
                    self._warn(f"{a} 거래소 규칙이 백테스트 가정과 다름: step {f['step']} / 최소 {f['min_notional']} USDT"
                               f" (백테스트 {self.step[a]} / {self.min_notional[a]})")
                self.step[a] = max(self.step[a], f["step"])
                self.min_notional[a] = max(self.min_notional[a], f["min_notional"])

    def _warn(self, msg: str, level: str = "WARN", notify: bool = True) -> None:
        log.warning(msg)
        self.journal.event(level, msg)
        if notify:
            self.notify.send(f"⚠️ {msg}")

    # ------------------------------------------------------------------ 한 주기
    def run_cycle(self, now: pd.Timestamp | None = None, H: dict | None = None, final_attempt: bool = True) -> dict:
        """final_attempt=False면 데이터 지연 시 알림 없이 'stale'만 반환 (run_forever가 재시도)."""
        now = now or pd.Timestamp.now(tz="UTC").tz_localize(None)
        t = now.floor("1h")
        if self.state.d.get("halted"):
            log.info("정지 상태 (%s). 'python -m bbbot resume'으로 해제", self.state.d["halted"])
            return dict(status="halted")

        H = H or self.md.sync(now)
        block, warn = check_fresh(H, now)
        for w in warn:
            self._warn(w, notify=False)
        if block:
            if final_attempt:
                self._warn("데이터 문제로 이번 시간 매매 건너뜀: " + "; ".join(block))
            else:
                log.info("데이터 아직 없음, 재시도 예정: %s", "; ".join(block))
            return dict(status="stale", problems=block)

        W, parts = bt.target_weights(H, self.cfg)
        if W["BTC"].index[-1] != t:
            raise RuntimeError(f"목표 비중의 마지막 시각 {W['BTC'].index[-1]} != 현재 봉 {t}")
        w = {a: float(W[a].iloc[-1]) for a in ASSETS}
        if not all(np.isfinite(v) for v in w.values()):
            self._warn(f"목표 비중이 숫자가 아님 {w}, 건너뜀")
            return dict(status="bad_weights")

        E, q, px = self.broker.snapshot(H)
        detail = self._detail(t, H, parts, w, E, q, px)

        if getattr(self.broker, "liquidated_at", None) is not None:      # 페이퍼 계좌 청산
            self._halt(f"페이퍼 계좌 청산 ({self.broker.liquidated_at}, 봉 안 최악가 기준 유지증거금 미달)")
            return self._finish(t, E, detail, status="liquidated")

        # --- 안전장치 1: 수동 정지/청산 파일 ---
        if (self.dir / "KILL").exists():
            self._flatten(t, q, px, reason="KILL 파일")
            self._halt("KILL 파일 감지 → 전량 청산 후 정지")
            return self._finish(t, E, detail, status="killed")

        # --- 안전장치 2: 계좌 DD 차단기 (봇 기록상 최고 잔고 대비) ---
        peak = max(self.state.d.get("peak_equity") or E, E)
        self.state.d["peak_equity"] = peak
        self.state.save()
        dd = E / peak - 1
        detail["account_dd"] = round(dd, 4)
        if self.s.account_max_dd > 0 and dd <= -self.s.account_max_dd:
            self._flatten(t, q, px, reason="계좌 DD 차단")
            self._halt(f"계좌 잔고가 최고점 대비 {dd:.1%} (한도 −{self.s.account_max_dd:.0%}) → 전량 청산 후 정지")
            return self._finish(t, E, detail, status="dd_halt")

        if (self.dir / "PAUSE").exists():
            log.info("PAUSE 파일 있음: 주문 없이 기록만")
            return self._finish(t, E, detail, status="paused")

        # --- 주문 계획 (simulate()와 같은 순서·규칙) ---
        decisions, E_cur = [], E
        for a in ASSETS:
            d = plan(a, w[a], E_cur, px[a], q[a], self.step[a], self.min_notional[a], self.cfg.qty_buffer)
            decisions.append(d)
            if d.order:
                E_cur -= d.order.notional * (self.cfg.taker_fee + self.cfg.slippage)
        detail["decisions"] = {d.asset: dict(target_qty=d.target_qty, current_qty=d.current_qty, reason=d.reason)
                               for d in decisions}

        # --- 안전장치 3: 주문 직전 최종 점검 ---
        gross = sum(abs(d.target_qty) * px[d.asset] for d in decisions)
        orders = [d.order for d in decisions if d.order]
        too_big = [o for o in orders if o.notional > self.s.max_order_frac * E]
        if gross > self.s.hard_gross_limit * E or too_big or E <= 0:
            self._warn(f"최종 점검 실패, 주문 전부 취소: 목표 합산 {gross:.0f} USDT / 잔고 {E:.0f} USDT"
                       f" (한도 {self.s.hard_gross_limit}배), 과대 주문 {[o.asset for o in too_big]}")
            return self._finish(t, E, detail, status="sanity_block")

        for o in orders:                     # 백테스트 체결 기준가(직전 봉 종가)도 같이 기록
            o.bar_close = float(H[o.asset].close.iloc[-2])
        # 증거금 확보를 위해 줄이는 주문부터
        orders.sort(key=lambda o: not o.reduce_only)
        fills = []
        for n, o in enumerate(orders):
            kind = next(d.reason for d in decisions if d.asset == o.asset)
            tag = f"bb{self.s.mode[0]}-{o.asset}-{now:%y%m%d%H%M%S}-{n}"
            f = self.broker.execute(o, tag)
            fills.append((f, kind))
            self.journal.order(str(t), self.s.mode, f, kind)
            if not f.ok:
                self._warn(f"{o.asset} {o.side} {o.qty} 주문 실패: {f.error}", level="ERROR")
            elif abs(f.slippage_bps) > self.s.slippage_alert_bps:
                self._warn(f"{o.asset} 슬리피지 {f.slippage_bps:.1f}bp (기준 {self.s.slippage_alert_bps}bp)", notify=True)

        if fills:
            lines = [f"{f.asset} {k} {f.side} {f.qty:g} @ {f.avg_price:,.2f} (체결 {f.slippage_bps:+.1f}bp"
                     f" / 종가 대비 {f.slippage_vs_close_bps:+.1f}bp)"
                     + ("" if f.ok else " ❌실패") for f, k in fills]
            tq = " / ".join(f"{d.asset} {d.target_qty:+g}" for d in decisions)
            self.notify.send(f"🕐 {t:%m-%d %H}시 UTC 주문\n" + "\n".join(lines) + f"\n목표 수량: {tq}\n잔고 {E:,.1f} USDT")

        if isinstance(self.broker, BinanceBroker) and fills:   # 실제 포지션이 목표에 도달했는지 확인
            _, q2, _ = self.broker.snapshot(H)
            for d in decisions:
                if d.order and abs(q2[d.asset] - d.target_qty) > self.step[d.asset] / 2:
                    self._warn(f"{d.asset} 주문 후 포지션 {q2[d.asset]} != 목표 {d.target_qty}")
            detail["after_qty"] = q2
        detail["fills"] = [dict(asset=f.asset, side=f.side, qty=f.qty, avg=f.avg_price, bps=round(f.slippage_bps, 2),
                                close_bps=round(f.slippage_vs_close_bps, 2), ok=f.ok) for f, _ in fills]
        return self._finish(t, E, detail, status="ok")

    # ------------------------------------------------------------------ 보조
    def _detail(self, t, H, parts, w, E, q, px) -> dict:
        out = dict(weights={a: round(w[a], 4) for a in ASSETS}, equity=E, qty=q, px=px,
                   strategy_dd=round(float(parts["strategy_dd"].iloc[-1]), 4),
                   cap_scale=round(float(parts["cap_scale"].iloc[-1]), 4))
        for a in ASSETS:
            sg = parts["signals"][a]
            day = sg["dc"].index[sg["dc"].index <= t.normalize() - pd.Timedelta("1D")][-1]
            out[a] = dict(signal_day=str(day.date()), trend=round(float(sg["trend"][day]), 3),
                          size=round(float(sg["size"][day]), 3), regime_w=float(sg["regime_w"][day]),
                          crash=bool(sg["crash"][day] != 0), trend_w=round(float(parts["trend"][a].iloc[-1]), 4),
                          breakout_w=round(float(parts["breakout"][a].iloc[-1]), 4), paused=bool(parts["pause"][a][-1]))
        return out

    def _finish(self, t, E, detail, status) -> dict:
        detail["status"] = status
        self.broker.end_cycle(t)
        self.journal.cycle(str(t), self.s.mode, E, detail)
        (self.dir / "heartbeat").write_text(pd.Timestamp.now(tz="UTC").isoformat())
        if t.hour == 0 and status == "ok":
            self._daily_summary(t, E, detail)
        return detail

    def _flatten(self, t, q, px, reason: str) -> None:
        for a in ASSETS:
            if abs(q[a]) > 0:
                o = Order(a, "SELL" if q[a] > 0 else "BUY", abs(q[a]), True, 0.0, q[a], px[a])
                f = self.broker.execute(o, f"bb{self.s.mode[0]}-{a}-{pd.Timestamp.now():%y%m%d%H%M%S}-x")
                self.journal.order(str(t), self.s.mode, f, f"청산({reason})")
                if not f.ok:
                    self._warn(f"{a} 청산 주문 실패: {f.error} — 거래소에서 직접 확인 필요", level="ERROR")

    def _halt(self, reason: str) -> None:
        self.state.d["halted"] = reason
        self.state.save()
        self._warn(f"⛔ 봇 정지: {reason}", level="HALT")

    def _daily_summary(self, t, E, detail) -> None:
        prev = self.journal.equity_at_or_before(str(t - pd.Timedelta("1D")))
        chg = f"{(E / prev - 1):+.2%}" if prev else "n/a"
        n = len(self.journal.orders_since((t - pd.Timedelta("1D")).isoformat()))
        pos = " / ".join(f"{a} {detail['qty'][a]:+g} (목표비중 {detail['weights'][a]:+.2f})" for a in ASSETS)
        sig = " / ".join(f"{a} 추세 {detail[a]['trend']:+.2f}·국면 {detail[a]['regime_w']}"
                         + ("·휴식" if detail[a]["paused"] else "") for a in ASSETS)
        self.notify.send(f"📊 일일 요약 {t:%Y-%m-%d} (09:00 KST)\n잔고 {E:,.1f} USDT ({chg}, 24h)\n"
                         f"포지션: {pos}\n신호: {sig}\n전략 DD {detail['strategy_dd']:.1%} · 계좌 DD "
                         f"{detail.get('account_dd', 0):.1%} · 24h 주문 {n}회")

    # ------------------------------------------------------------------ 루프
    def _tick(self, now: pd.Timestamp) -> pd.Timestamp:
        """한 주기를 돌리고 다음 실행 시각을 반환.

        - 데이터 지연(stale): 정각 후 stale_retry_minutes(10분)까지 stale_retry_sec(30초) 간격으로 재시도,
          마지막 시도에서도 없을 때만 알림 → 그 시간 건너뜀
        - 오류: 3분 뒤 재시도 2번, 그 뒤로는 다음 정각
        """
        retry = pd.Timedelta(seconds=self.s.stale_retry_sec)
        deadline = now.floor("1h") + pd.Timedelta(minutes=self.s.stale_retry_minutes)
        final = now + retry > deadline
        try:
            res = self.run_cycle(now, final_attempt=final)
            log.info("주기 완료 %s: %s", now.floor("1h"), res.get("status"))
            self._errors = 0
            if res.get("status") == "stale" and not final:
                return now + retry
        except Exception as e:  # noqa: BLE001
            self._errors = getattr(self, "_errors", 0) + 1
            log.exception("주기 오류")
            self.journal.event("ERROR", repr(e))
            if self._errors in (1, 3) or self._errors % 12 == 0:
                self.notify.send(f"❗ 주기 오류 {self._errors}회 연속: {e!r}"[:500])
            if self._errors < 3:
                return now + pd.Timedelta(minutes=3)
        return now.floor("1h") + pd.Timedelta("1h") + pd.Timedelta(seconds=self.s.cycle_delay_sec)

    def run_forever(self) -> None:
        signal.signal(signal.SIGTERM, lambda *_: setattr(self, "_stop", True))
        signal.signal(signal.SIGINT, lambda *_: setattr(self, "_stop", True))
        self.setup()
        dd = f"−{self.s.account_max_dd:.0%}" if self.s.account_max_dd > 0 else "꺼짐"
        self.notify.send(f"▶️ 시작 (모드 {self.s.mode}, 레버리지 {self.s.leverage}배, 계좌 DD 차단 {dd})")
        self._errors = 0
        next_run = pd.Timestamp.now(tz="UTC").tz_localize(None)          # 켜지자마자 한 번 맞춤
        while not self._stop:
            now = pd.Timestamp.now(tz="UTC").tz_localize(None)
            if now < next_run:
                time.sleep(min(5.0, (next_run - now).total_seconds()))
                continue
            next_run = self._tick(now)
        self.notify.send("⏹️ 종료")


def flatten_now(bot: Bot) -> None:
    bot.setup()
    H = bot.md.sync()
    E, q, px = bot.broker.snapshot(H)
    t = pd.Timestamp.now(tz="UTC").tz_localize(None).floor("1h")
    bot._flatten(t, q, px, reason="수동")
    bot.broker.end_cycle(t)
    bot._halt("수동 전량 청산 (flatten 명령)")
