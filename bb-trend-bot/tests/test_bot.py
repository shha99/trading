"""봇 한 주기 전체 흐름 + 안전장치 (네트워크 없이, 가짜 시세·가짜 거래소)."""
import pandas as pd
import pytest

from bbbot.brokers import BinanceBroker, PaperBroker
from bbbot.config import BotSettings
from bbbot.market_data import build_hourly
from bbbot.notify import Notifier
from bbbot.runner import Bot


class FakeMarket:
    def __init__(self, H):
        self.H = H

    def sync(self, now=None):
        t = now.floor("1h")
        return {s: h[h.index <= t] for s, h in self.H.items()}


class FakeAPI:
    """바이낸스 선물 API 흉내: 시장가 주문을 현재가에 체결하고 포지션을 갱신."""

    def __init__(self, px, wallet=1000.0):
        self.px, self.wallet, self.pos, self.orders = dict(px), wallet, {"BTCUSDT": 0.0, "ETHUSDT": 0.0}, []

    def sync_time(self): pass
    def position_mode_dual(self): return False
    def set_margin_type(self, *a): pass
    def set_leverage(self, *a): pass

    def exchange_info(self):
        f = lambda step, mn: [{"filterType": "MARKET_LOT_SIZE", "stepSize": step, "maxQty": "1000"},  # noqa: E731
                              {"filterType": "MIN_NOTIONAL", "notional": mn}]
        return {"symbols": [{"symbol": "BTCUSDT", "filters": f("0.001", "100")},
                            {"symbol": "ETHUSDT", "filters": f("0.001", "20")}]}

    def account(self): return {"totalMarginBalance": str(self.wallet)}
    def position_risk(self): return [{"symbol": k, "positionAmt": str(v)} for k, v in self.pos.items()]
    def ticker_price(self, sym): return self.px[sym]

    def market_order(self, symbol, side, quantity, reduce_only, client_id):
        q = float(quantity) * (1 if side == "BUY" else -1)
        if reduce_only:
            assert abs(self.pos[symbol] + q) <= abs(self.pos[symbol]) + 1e-12, "reduceOnly인데 포지션이 커짐"
        self.pos[symbol] = round(self.pos[symbol] + q, 6)
        r = dict(status="FILLED", executedQty=quantity, avgPrice=str(self.px[symbol] * 1.0001), orderId=len(self.orders))
        self.orders.append((symbol, side, quantity, reduce_only))
        return r

    def query_order(self, symbol, client_id): raise AssertionError("호출되면 안 됨")


def _settings(tmp_path, mode="paper", **kw):
    s = BotSettings()
    s.mode, s.data_dir, s.api_key, s.api_secret = mode, tmp_path, "k", "s"
    s.telegram_token = ""
    for k, v in kw.items():
        setattr(s, k, v)
    return s


class Collect(Notifier):
    def __init__(self):
        super().__init__("", "")
        self.msgs = []

    def send(self, text):
        self.msgs.append(text)


def test_paper_cycles(hourly, cfg, tmp_path):
    s = _settings(tmp_path)
    n = Collect()
    bot = Bot(s, cfg=cfg, market=FakeMarket(hourly), notifier=n)
    bot.setup()
    statuses = []
    for t in pd.date_range("2023-02-01 00:00:20", periods=72, freq="1h"):
        statuses.append(bot.run_cycle(t)["status"])
    assert set(statuses) == {"ok"}
    assert len(bot.journal.last_cycles(100)) == 72
    assert (tmp_path / "heartbeat").exists()
    assert any("일일 요약" in m for m in n.msgs)
    assert isinstance(bot.broker, PaperBroker)


def test_stale_data_blocks_trading(hourly, cfg, tmp_path):
    bot = Bot(_settings(tmp_path), cfg=cfg, market=FakeMarket(hourly), notifier=Collect())
    t = pd.Timestamp("2023-02-01 05:00:20")
    H = {s: h[h.index <= t - pd.Timedelta("2h")] for s, h in hourly.items()}      # 2시간 늦은 데이터
    assert bot.run_cycle(t, H=H)["status"] == "stale"


def test_kill_file_flattens_and_halts(hourly, cfg, tmp_path):
    t = pd.Timestamp("2023-02-01 05:00:20")
    px = {"BTCUSDT": float(hourly["BTC"].close.loc[t.floor("1h") - pd.Timedelta("1h")]),
          "ETHUSDT": float(hourly["ETH"].close.loc[t.floor("1h") - pd.Timedelta("1h")])}
    api = FakeAPI(px)
    api.pos = {"BTCUSDT": 0.01, "ETHUSDT": -0.2}
    s = _settings(tmp_path, mode="testnet")
    bot = Bot(s, cfg=cfg, market=FakeMarket(hourly), broker=BinanceBroker(api, 3, cfg.taker_fee), notifier=Collect())
    bot.setup()
    (tmp_path / "KILL").write_text("")
    assert bot.run_cycle(t)["status"] == "killed"
    assert api.pos == {"BTCUSDT": 0.0, "ETHUSDT": 0.0} and all(o[3] for o in api.orders)
    assert bot.run_cycle(t + pd.Timedelta("1h"))["status"] == "halted"


def test_account_dd_breaker(hourly, cfg, tmp_path):
    t = pd.Timestamp("2023-02-01 05:00:20")
    api = FakeAPI({"BTCUSDT": 40000.0, "ETHUSDT": 3000.0}, wallet=1000.0)
    s = _settings(tmp_path, mode="testnet", account_max_dd=0.40)
    bot = Bot(s, cfg=cfg, market=FakeMarket(hourly), broker=BinanceBroker(api, 3, cfg.taker_fee), notifier=Collect())
    bot.setup()
    assert bot.run_cycle(t)["status"] == "ok"
    api.wallet = 590.0                                          # 최고 1000 → 590 (−41%)
    assert bot.run_cycle(t + pd.Timedelta("1h"))["status"] == "dd_halt"
    assert bot.state.d["halted"]


def test_live_cycle_reaches_target(hourly, cfg, tmp_path):
    t = pd.Timestamp("2023-02-01 05:00:20")
    api = FakeAPI({"BTCUSDT": 40000.0, "ETHUSDT": 3000.0}, wallet=5000.0)
    bot = Bot(_settings(tmp_path, mode="testnet"), cfg=cfg, market=FakeMarket(hourly),
              broker=BinanceBroker(api, 3, cfg.taker_fee), notifier=Collect())
    bot.setup()
    d = bot.run_cycle(t)
    assert d["status"] == "ok"
    assert len(api.orders) == 2, "이 시점엔 두 자산 모두 신규 진입이 나와야 함"
    for a, sym in (("BTC", "BTCUSDT"), ("ETH", "ETHUSDT")):
        dec = d["decisions"][a]
        if dec["reason"] not in ("목표와 같음",) and not dec["reason"].startswith(("수량 버퍼", "최소")):
            assert api.pos[sym] == pytest.approx(dec["target_qty"])


def test_sanity_block(hourly, cfg, tmp_path):
    t = pd.Timestamp("2023-02-01 05:00:20")
    api = FakeAPI({"BTCUSDT": 40000.0, "ETHUSDT": 3000.0}, wallet=5000.0)
    bot = Bot(_settings(tmp_path, mode="testnet", hard_gross_limit=0.0001), cfg=cfg, market=FakeMarket(hourly),
              broker=BinanceBroker(api, 3, cfg.taker_fee), notifier=Collect())
    bot.setup()
    w = bot.run_cycle(t)["weights"]
    if any(abs(v) > 0.01 for v in w.values()):
        assert not api.orders


def test_live_requires_confirm(tmp_path):
    s = _settings(tmp_path, mode="live")
    s.live_confirm = ""
    with pytest.raises(SystemExit):
        s.validate()


def test_build_hourly_from_binance_rows():
    t0 = pd.Timestamp("2024-01-01")
    ms = lambda t: int(pd.Timestamp(t).value // 1_000_000)  # noqa: E731
    k = pd.DataFrame([(ms(t0 + pd.Timedelta(hours=i)), 1, 2, 0.5, 1.5) for i in range(10) if i != 4],
                     columns=["open_time", "open", "high", "low", "close"])
    f = pd.DataFrame([(ms("2024-01-01 08:00:00.012"), 0.0001)], columns=["funding_time", "funding_rate"])
    h = build_hourly(k, f, "2024-01-01")
    assert len(h) == 10 and h.close.isna().sum() == 1          # 빠진 시간은 NaN 행
    assert h.settle_rate.dropna().index.tolist() == [pd.Timestamp("2024-01-01 08:00")]
