"""BTC·ETH 변동성 타깃 추세 + 국면별 돌파 전략의 24시간 실행 봇."""
import sys
from pathlib import Path

_root = str(Path(__file__).resolve().parent.parent)   # bb_trend_breakout.py 위치
if _root not in sys.path:
    sys.path.insert(0, _root)
