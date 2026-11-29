"""운영 기록 (SQLite, 표준 라이브러리만 사용) + 봇 상태 파일.

cycles : 매시간 1행 — 잔고, 자산별 목표 비중·수량·현재 수량, 전략 내부 상태
orders : 주문 1건당 1행 — 수수료, 슬리피지 두 가지
         slippage_bps   = 주문 직전 현재가 대비 체결가 (순수 체결 비용)
         slip_close_bps = 직전 봉 종가 대비 체결가 (백테스트 가정 0.5bp와 비교할 값)
events : 경고·오류·정지 같은 사건
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS cycles (
  bar TEXT PRIMARY KEY, ran_at TEXT, mode TEXT, equity REAL, detail TEXT);
CREATE TABLE IF NOT EXISTS orders (
  id INTEGER PRIMARY KEY AUTOINCREMENT, bar TEXT, ran_at TEXT, mode TEXT, asset TEXT, side TEXT,
  qty REAL, ref_price REAL, avg_price REAL, slippage_bps REAL, fee REAL, reduce_only INTEGER,
  ok INTEGER, order_id TEXT, kind TEXT, error TEXT, bar_close REAL, slip_close_bps REAL);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, level TEXT, message TEXT);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Journal:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(str(path), timeout=30)
        self.db.executescript(SCHEMA)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(orders)")}
        for c in ("bar_close", "slip_close_bps"):                 # 이전 버전 DB 자동 보강
            if c not in cols:
                self.db.execute(f"ALTER TABLE orders ADD COLUMN {c} REAL")
        self.db.commit()

    def cycle(self, bar: str, mode: str, equity: float, detail: dict) -> None:
        self.db.execute("INSERT OR REPLACE INTO cycles VALUES (?,?,?,?,?)",
                        (bar, _now(), mode, equity, json.dumps(detail, ensure_ascii=False, default=str)))
        self.db.commit()

    def order(self, bar: str, mode: str, f, kind: str) -> None:
        self.db.execute(
            "INSERT INTO orders (bar, ran_at, mode, asset, side, qty, ref_price, avg_price, slippage_bps, fee,"
            " reduce_only, ok, order_id, kind, error, bar_close, slip_close_bps)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (bar, _now(), mode, f.asset, f.side, f.qty, f.ref_price, f.avg_price, round(f.slippage_bps, 2), f.fee,
             int(f.reduce_only), int(f.ok), f.order_id, kind, f.error, f.bar_close or None,
             round(f.slippage_vs_close_bps, 2) if f.bar_close else None))
        self.db.commit()

    def event(self, level: str, message: str) -> None:
        self.db.execute("INSERT INTO events (at, level, message) VALUES (?,?,?)", (_now(), level, message))
        self.db.commit()

    def last_cycles(self, n: int = 24):
        return self.db.execute("SELECT bar, equity, detail FROM cycles ORDER BY bar DESC LIMIT ?", (n,)).fetchall()

    def orders_since(self, since: str):
        return self.db.execute("SELECT asset, side, qty, avg_price, slippage_bps, fee, ok, kind FROM orders "
                               "WHERE ran_at >= ? ORDER BY id", (since,)).fetchall()

    def slippage_summary(self, since: str):
        """체결된 주문의 자산별 (건수, 평균 체결 슬리피지 bp, 평균 종가 대비 bp, 체결금액 가중 종가 대비 bp)."""
        return self.db.execute(
            "SELECT asset, COUNT(*), AVG(slippage_bps), AVG(slip_close_bps),"
            " SUM(slip_close_bps * qty * avg_price) / SUM(qty * avg_price) FROM orders"
            " WHERE ok = 1 AND ran_at >= ? AND slip_close_bps IS NOT NULL GROUP BY asset", (since,)).fetchall()

    def equity_at_or_before(self, bar: str):
        r = self.db.execute("SELECT equity FROM cycles WHERE bar <= ? ORDER BY bar DESC LIMIT 1", (bar,)).fetchone()
        return r[0] if r else None


class BotState:
    """정지 여부, 최고 잔고 등 재시작해도 유지돼야 하는 값."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.d = json.loads(self.path.read_text()) if self.path.exists() else dict(peak_equity=None, halted=None)

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.d, indent=1, ensure_ascii=False))
        tmp.replace(self.path)
