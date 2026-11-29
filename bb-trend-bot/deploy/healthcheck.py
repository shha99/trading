"""하트비트가 2시간 넘게 갱신되지 않으면 비정상(1). 도커 HEALTHCHECK·외부 감시용."""
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

hb = Path(os.getenv("DATA_DIR", "data")) / "heartbeat"
if not hb.exists():
    sys.exit(1)
age = (datetime.now(timezone.utc) - datetime.fromisoformat(hb.read_text().strip())).total_seconds()
print(f"heartbeat age {age:.0f}s")
sys.exit(0 if age < 2 * 3600 else 1)
