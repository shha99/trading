# BB 추세+돌파 봇 (BTC·ETH, 바이낸스 USDⓈ-M 선물, 24시간)

`bb_trend_breakout.py`(전략 원본, 수정 없음)를 매시간 실행해서 목표 포지션에 맞춰 시장가로 리밸런싱하는 봇.
전략 명세는 [`STRATEGY_SPEC.md`](STRATEGY_SPEC.md), 코드 리뷰 결과는 [`REVIEW.md`](REVIEW.md).

## 구조

```
매시 정각 + 20초 (UTC)
  ├─ market_data : 1시간봉·펀딩비를 2022-01-01부터 받아 CSV 캐시, 이후엔 새 봉만 증분
  ├─ bb_trend_breakout.target_weights(H)   ← 백테스트와 같은 함수를 그대로 호출
  ├─ broker.snapshot : 잔고(totalMarginBalance)·포지션·현재가
  ├─ 안전장치 : KILL/PAUSE 파일, 계좌 DD 차단기, 데이터 신선도, 주문 직전 최종 점검
  ├─ planner.plan : simulate()의 체결 규칙(0.001 단위, 버퍼 25%, 최소 금액, reduce-only) 그대로
  ├─ broker.execute : 시장가 주문 (줄이는 주문 먼저), 체결가로 슬리피지 실측
  └─ journal(SQLite) · 텔레그램 · heartbeat
```

| 파일 | 역할 |
|---|---|
| `bb_trend_breakout.py` | 전략 원본. 백테스트·실거래가 같은 코드를 씀 |
| `bbbot/runner.py` | 24시간 루프, 한 주기 처리, 안전장치 |
| `bbbot/planner.py` | 목표 비중 → 주문 (simulate()의 규칙을 옮긴 순수 함수) |
| `bbbot/brokers.py` | `PaperBroker`(가상, simulate와 같은 회계) / `BinanceBroker`(테스트넷·실계좌) |
| `bbbot/market_data.py` | 시세·펀딩비 동기화, 전략 입력 생성 |
| `bbbot/binance_api.py` | 서명 REST 클라이언트 (requests만 사용) |
| `bbbot/store.py` | SQLite 기록(cycles/orders/events), 상태 파일 |

### 왜 매시간 전체 히스토리로 다시 계산하나
DD 역발상 오버레이(2022-06-01부터의 그림자 손익곡선 고점), 연속 손실 휴식(연패 횟수), 일봉 매매 버퍼는
**과거 경로에 따라 현재 값이 달라진다**. 그래서 매시간 2022-01-01부터 전체를 다시 계산한다
(약 4.9년치 4.3만 봉, 0.2초 걸림). `HISTORY_START`를 바꾸면 백테스트와 다른 상태가 되니 바꾸지 말 것.

## 검증한 것 (`pytest -q`, 12개)

| 테스트 | 내용 |
|---|---|
| `test_no_lookahead` | 시각 t까지만 있는 데이터로 계산한 목표 비중 = 전체 데이터로 계산한 값 (30개 시점, 자정 경계·돌파 중·휴식 중 포함). 진행 중인 봉의 고가·저가·종가를 ±30% 바꿔도 같음 → **미래참조 없음, 실거래 봇이 백테스트와 같은 비중을 냄** |
| `test_parity` | `planner + PaperBroker`로 매시간 돌린 손익곡선 = `simulate()` (주문 수 동일, 상대오차 1e-9 미만). 펀딩비 처리를 일부러 망가뜨리면 실패하는 것도 확인 |
| `test_bot` | 페이퍼 72시간 연속 주기, 가짜 거래소에서 목표 도달, KILL → 전량 청산(reduce-only)·정지, 계좌 DD 차단, 데이터 지연 시 매매 중단, 최종 점검 차단, 실계좌 확인 플래그 |

합성 데이터로 돌린 검사다. 이 개발 환경에서는 바이낸스 접속이 막혀 있어서 실데이터 백테스트 재현은
서버에서 `python -m bbbot backtest`로 직접 해봐야 한다(아래).

## 설치·실행 순서

### 0. 서버
24시간 켜져 있는 리눅스 서버(VPS)가 필요하다. Render 무료 플랜처럼 잠드는 곳은 안 된다.
- 1 vCPU / 1GB RAM이면 충분 (메모리 사용 약 200MB)
- **바이낸스가 막지 않는 지역**으로 (미국 IP는 차단됨). 도쿄·싱가포르·서울 리전 권장
- 고정 IP가 있으면 API 키에 IP 화이트리스트를 걸 수 있어서 좋다

### 1. 바이낸스 계정 준비
- **서브계정을 따로 만들어 이 봇 전용으로** 쓰는 걸 권장 (교차 증거금이라 다른 포지션이 있으면 청산 위험이 같이 커짐. 봇은 다른 포지션을 발견하면 경고함)
- 포지션 모드: **단방향(One-way)**. 헤지 모드면 봇이 시작을 거부함
- API 키: **선물 거래 권한만**, 출금 권한 끔, IP 화이트리스트
- 증거금 방식(교차)·레버리지(3배)는 봇이 시작할 때 자동 설정

### 2. 서버에 설치 (도커)
```bash
git clone <이 저장소> && cd trading/bb-trend-bot
```
```bash
./deploy/setup_ubuntu.sh        # 처음엔 .env만 만들고 멈춤 → .env 채우고 한 번 더 실행
```
도커 없이 하려면 `python -m venv .venv && .venv/bin/pip install -r requirements.txt` 후
`deploy/bbbot.service`를 systemd에 등록.

### 3. 실데이터로 백테스트 재현 (서버에서 한 번)
```bash
docker compose run --rm bbbot python -m bbbot backtest --seed-usdt 714
```
바이낸스 API로 받은 1시간봉·펀딩비로 `simulate()`를 돌린다. 명세서 수치(월 +3.62%, MDD −27.7%)와
거의 같아야 한다. 크게 다르면 실거래 전에 원인부터 찾을 것.

### 4. 단계별 투입 (명세서 9장 권장 순서)
| 단계 | `.env` | 기간 | 확인할 것 |
|---|---|---|---|
| 페이퍼 | `MODE=paper` | 2~4주 | 매시간 목표·가상 체결이 정상인지, 알림 |
| 테스트넷 | `MODE=testnet` + 테스트넷 키 | 1주 | 실제 주문 흐름, 최소 금액·수량 거절이 없는지 |
| 소액 실계좌 | `MODE=live`, `LIVE_CONFIRM=I_UNDERSTAND` | 1~2개월 | `orders` 표의 슬리피지·수수료를 백테스트 가정(0.5bp / 4.5bp)과 비교 |

모드를 바꾸면 `docker compose up -d` (재시작). 기록·상태 파일은 모드별로 따로 저장됨.

## 운영

| 하고 싶은 것 | 방법 |
|---|---|
| 로그 보기 | `docker compose logs -f` 또는 `data/bot.log` |
| 상태 보기 | `docker compose exec bbbot python -m bbbot status` |
| 지금 목표 포지션 보기 (주문 없음) | `docker compose exec bbbot python -m bbbot targets` |
| 신규 주문만 멈추기 (포지션 유지) | `touch data/PAUSE` / 해제: `rm data/PAUSE` |
| **긴급 전량 청산 + 정지** | `touch data/KILL` (다음 정각에 실행) 또는 즉시 `docker compose exec bbbot python -m bbbot flatten` |
| 정지 해제 | `docker compose exec bbbot python -m bbbot resume` |
| 봇 끄기 | `docker compose down` (포지션은 그대로 남음) |

텔레그램 알림: 시작/종료, 매 주문(체결가·슬리피지), 경고·오류, 정지, 매일 09:00 KST 요약.

### 장애가 나면
- 목표 비중 방식이라 **봇이 몇 시간 꺼졌다 켜져도 다음 주기에 목표로 맞춰진다**. 켜지자마자 한 번 돈다.
- 네트워크 오류: GET은 자동 재시도. **주문(POST)은 중복 체결 위험 때문에 재시도하지 않고**, 주문 ID로 실제 체결 여부를 조회한 뒤 다음 주기에 다시 맞춤.
- 데이터가 늦게 들어오면(현재 봉 없음) 그 시간은 매매하지 않음.
- 하트비트가 2시간 넘게 멈추면 도커 상태가 `unhealthy`가 됨. 서버 밖에서 감시하려면 UptimeRobot 같은 외부 모니터를 붙이는 걸 권장.

## 전략 명세에 없던 것 (봇에서 추가)
백테스트 결과를 바꾸지 않는 비상용 장치만 넣었다. 전부 `.env`에서 끌 수 있다.
- **계좌 DD 차단기** `ACCOUNT_MAX_DD=0.40`: 봇이 본 최고 잔고 대비 −40%면 전량 청산 후 정지. 백테스트 MDD(−27.7%)보다 넓어서 백테스트 구간이었다면 한 번도 안 걸렸다. 명세서 9-8 "계좌 단위 최종 안전장치 없음"에 대한 대응
- **주문 직전 최종 점검**: 합산 목표가 잔고의 2.2배를 넘거나(전략 상한 2.0), 주문 하나가 잔고의 2.5배를 넘으면 그 시간 주문 취소 (데이터 오류·단위 실수 대비)
- **거래소 규칙 반영**: 시작할 때 거래소의 실제 수량 단위·최소 주문 금액을 읽어서, 백테스트 가정보다 까다로우면 거래소 값을 쓰고 경고
