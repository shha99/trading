"""봇 운영 설정 (전부 환경변수 / .env).

전략 파라미터는 여기 없다. 전략은 bb_trend_breakout.Config 한 곳에서만 정의해서,
백테스트와 실거래가 같은 숫자를 쓰도록 한다.

안전 기본값: MODE=paper (주문 안 냄). 실계좌는 MODE=live + LIVE_CONFIRM=I_UNDERSTAND 둘 다 필요.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv(Path(os.getenv("BBBOT_ENV_FILE", Path(__file__).resolve().parent.parent / ".env")))


def _f(name: str, default: str) -> float:
    return float(os.getenv(name, default))


@dataclass
class BotSettings:
    mode: str = field(default_factory=lambda: os.getenv("MODE", "paper").strip().lower())   # paper | testnet | live
    live_confirm: str = field(default_factory=lambda: os.getenv("LIVE_CONFIRM", ""))

    api_key: str = field(default_factory=lambda: os.getenv("BINANCE_API_KEY", ""))
    api_secret: str = field(default_factory=lambda: os.getenv("BINANCE_API_SECRET", ""))
    # 시세는 항상 실거래소 공개 데이터로 계산한다 (테스트넷 시세는 실제와 달라서 신호가 틀어짐)
    market_data_url: str = field(default_factory=lambda: os.getenv("MARKET_DATA_URL", "https://fapi.binance.com"))
    live_trade_url: str = field(default_factory=lambda: os.getenv("LIVE_TRADE_URL", "https://fapi.binance.com"))
    testnet_trade_url: str = field(default_factory=lambda: os.getenv("TESTNET_TRADE_URL", "https://testnet.binancefuture.com"))

    data_dir: Path = field(default_factory=lambda: Path(os.getenv("DATA_DIR", Path(__file__).resolve().parent.parent / "data")))
    # 백테스트 parquet과 같은 시작일이어야 DD 오버레이·연속 손실 휴식 상태가 백테스트와 같아진다
    history_start: str = field(default_factory=lambda: os.getenv("HISTORY_START", "2022-01-01"))

    leverage: int = field(default_factory=lambda: int(os.getenv("LEVERAGE", "3")))
    # 매시 정각 몇 초 뒤에 돌지 (바이낸스가 직전 봉을 확정할 시간)
    cycle_delay_sec: float = field(default_factory=lambda: _f("CYCLE_DELAY_SEC", "20"))
    # 현재 봉 데이터가 아직 없으면 이 간격으로, 정각 후 이 시간(분)까지 재시도
    stale_retry_sec: float = field(default_factory=lambda: _f("STALE_RETRY_SEC", "30"))
    stale_retry_minutes: float = field(default_factory=lambda: _f("STALE_RETRY_MINUTES", "10"))

    # --- 안전장치 (전략 명세 밖에서 추가한 것) ---
    # 계좌 DD 차단기: 봇 기록상 최고 잔고 대비 이만큼 빠지면 전량 청산 후 정지(재개는 수동 resume).
    # 기본은 꺼짐(0) — 고정 DD 정지 대신 전략 안의 동적 규칙(5연패 휴식)을 쓰기로 한 결정을 따름.
    # 비상용으로 켜려면 예: 0.40
    account_max_dd: float = field(default_factory=lambda: _f("ACCOUNT_MAX_DD", "0"))
    # 주문 직전 최종 점검: 합산 명목이 잔고의 이 배수를 넘으면 그 시간 주문 전부 취소
    hard_gross_limit: float = field(default_factory=lambda: _f("HARD_GROSS_LIMIT", "2.2"))
    # 1회 주문 명목이 잔고의 이 배수를 넘으면 주문 취소 (데이터 오류·단위 실수 방지)
    max_order_frac: float = field(default_factory=lambda: _f("MAX_ORDER_FRAC", "2.5"))
    # 슬리피지가 이 bp를 넘는 체결이 나오면 경고
    slippage_alert_bps: float = field(default_factory=lambda: _f("SLIPPAGE_ALERT_BPS", "10"))

    paper_seed_usdt: float = field(default_factory=lambda: _f("PAPER_SEED_USDT", "714"))

    telegram_token: str = field(default_factory=lambda: os.getenv("TELEGRAM_BOT_TOKEN", ""))
    telegram_chat_id: str = field(default_factory=lambda: os.getenv("TELEGRAM_CHAT_ID", ""))

    @property
    def trade_url(self) -> str:
        return self.testnet_trade_url if self.mode == "testnet" else self.live_trade_url

    def validate(self) -> None:
        if self.mode not in ("paper", "testnet", "live"):
            raise SystemExit(f"MODE는 paper/testnet/live 중 하나여야 함 (현재 {self.mode!r})")
        if self.mode == "live" and self.live_confirm != "I_UNDERSTAND":
            raise SystemExit("실계좌 모드는 LIVE_CONFIRM=I_UNDERSTAND 를 함께 설정해야 켜짐")
        if self.mode in ("testnet", "live") and not (self.api_key and self.api_secret):
            raise SystemExit(f"{self.mode} 모드에는 BINANCE_API_KEY / BINANCE_API_SECRET 필요")
        self.data_dir.mkdir(parents=True, exist_ok=True)


SYMBOL = {"BTC": "BTCUSDT", "ETH": "ETHUSDT"}
