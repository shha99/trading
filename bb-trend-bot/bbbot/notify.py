"""텔레그램 알림. 토큰이 없으면 아무것도 안 한다. 실패해도 매매를 막지 않는다."""
from __future__ import annotations

import logging

import requests

log = logging.getLogger(__name__)


class Notifier:
    def __init__(self, token: str, chat_id: str, prefix: str = ""):
        self.token, self.chat_id, self.prefix = token, chat_id, prefix

    def send(self, text: str) -> None:
        log.info("[알림] %s", text.replace("\n", " | "))
        if not (self.token and self.chat_id):
            return
        try:
            r = requests.post(f"https://api.telegram.org/bot{self.token}/sendMessage",
                              json={"chat_id": self.chat_id, "text": f"{self.prefix}{text}"[:4000]}, timeout=10)
            if r.status_code != 200:
                log.warning("텔레그램 전송 실패 %s %s", r.status_code, r.text[:200])
        except Exception as e:  # noqa: BLE001
            log.warning("텔레그램 전송 오류: %s", e)
