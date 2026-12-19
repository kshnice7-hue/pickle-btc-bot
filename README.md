# PickleBTCBot — Render (Singapore / Frankfurt) Bybit V5 API 서버

`PickleBTCBot` 서브계정(UID `608594076`) 전용 초경량 자동매매·중계 서버입니다.
미국 IP는 Bybit V5 API 가 HTTP 403으로 막히기 때문에 **비미국 리전(Render Singapore 또는 Frankfurt)** 에서 실행합니다.

- 프레임워크: FastAPI + uvicorn + httpx (비동기, 메모리 사용량 매우 적음 → Render Free 512MB에서 충분)
- 파일: `app.py`(HTTP API), `bybit_client.py`(V5 서명·요청), `manager.py`(5초 포지션 관리 루프), `decision.py`(본절·트레일링 규칙), `util.py`

## 환경변수

| 이름 | 필수 | 설명 |
|---|---|---|
| `BYBIT_API_KEY` | 예 | Bybit V5 API 키 (Unified Trading, Read-Write) |
| `BYBIT_API_SECRET` | 예 | Bybit V5 API 시크릿 |
| `BOT_ADMIN_TOKEN` | 예 | `/health`를 제외한 모든 엔드포인트의 `Authorization: Bearer <token>` 값 |
| `BYBIT_BASE_URL` | 아니오 | 기본 `https://api.bybit.com` |
| `STATE_FILE` | 아니오 | 포지션 상태 파일 경로 (기본 `/tmp/pickle-btc-bot-state.json`) |

## 엔드포인트

### `GET /health` (인증 불필요)
서버 상태 + 마지막 Bybit API 핑(`GET /v5/market/time`, 공개) 결과. Render 무료 티어 슬립 방지를 위해 15분 안에 한 번씩 호출해 주면 됩니다.
`bybit_api_ok: true` 이면 해당 리전 IP에서 `api.bybit.com` 이 403 없이 응답한다는 뜻입니다.
프로세스가 살아 있으면 항상 HTTP 200을 돌려주고(재시작 루프 방지), Bybit 핑 결과는 `bybit_api_ok`/`bybit_last_ping_error` 로 알립니다.

### `GET /status?symbol=BTCUSDT` (Bearer 인증)
- `wallet`: Unified Trading 잔고 (`total_equity_usd`, `total_wallet_balance_usd`, `total_available_balance_usd`, `total_perp_upl_usd`, 코인별 `coins[]`)
- `positions`: 열린 포지션 (`side`, `size`, `avgPrice`, `leverage`, `unrealisedPnl`, `takeProfit`, `stopLoss`, `liqPrice` …)
- `open_orders`: 미체결 주문 (`orderId`, `side`, `orderType`, `price`, `qty`, `takeProfit`, `stopLoss` …)
- `ticker`: 최신 BTCUSDT 시세 (`last_price`, `mark_price`, `price_24h_pct`, `funding_rate_pct` …)
- `atr`: 4H/1H ATR(14) (가격·가격 대비 %)
- `manager`: 5초 루프 상태, 추적 중인 포지션 상태(`r_dist`, `initial_sl`, `peak/trough` …), 최근 이벤트

### `POST /order` (Bearer 인증)
```bash
curl -X POST "$BASE/order" -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" -d '{
  "symbol": "BTCUSDT", "side": "Sell", "order_type": "Limit", "qty": 0.031, "price": 47350,
  "take_profit": 45500, "stop_loss": 48250, "leverage": 19.8, "time_in_force": "GTC"
}'
```
- `side`: `Buy`/`Sell` (또는 `long`/`short`), `order_type`: `Limit`/`Market`
- `qty`는 `qtyStep`으로 내림, `price`/`take_profit`/`stop_loss`는 `tickSize`로 반올림
- `leverage`를 주면 주문 전에 `POST /v5/position/set-leverage` 실행 (같은 값이면 무시)
- TP/SL은 주문에 함께 부착 (`tpslMode=Full`, `tpTriggerBy/slTriggerBy=LastPrice`, 시장가 체결)
- TP/SL이 가격 방향과 어긋나면 Bybit에 보내기 전에 422로 거부

### `POST /cancel` (Bearer 인증)
```bash
# 단일 주문
{"symbol":"BTCUSDT","order_id":"..."}   # 또는 "order_link_id":"..."
# 해당 심볼 전체 취소
{"symbol":"BTCUSDT","all":true}
```

### `POST /tpsl` (Bearer 인증) — 열린 포지션의 TP/SL 수정
```bash
{"symbol":"BTCUSDT","stop_loss":47500}            # SL만 변경(기존 TP 유지)
{"symbol":"BTCUSDT","take_profit":0}              # TP 취소(0), SL 유지
{"symbol":"BTCUSDT","trailing_stop":300}          # 거래소 트레일링 스탑(가격 거리)
```
- 지정하지 않은 쪽은 기존 거래소 값을 그대로 유지합니다. `0`을 보내면 해당 조건을 취소합니다.
- 열린 포지션이 없으면 409.

## 백그라운드 5초 루프 (포지션 관리)

체결된 포지션이 있을 때만 동작합니다. `GET /v5/position/list?category=linear&settleCoin=USDT` 로 열린 포지션을 읽고:

1. **초기 위험(R)**: 포지션 진입 시 거래소 SL과의 거리 `|entry - initial_sl|`. 거래소 SL이 없으면 `1.5 × ATR(4H)`로 계산해 SL을 즉시 부착합니다.
2. **수익 ≥ 1R**: 손절선을 **본절(entry)** 로 이동. 동시에 `2 × ATR(4H)` 트레일링 후보(`peak − 2×ATR4H` / 단타는 `trough + 2×ATR4H`)를 계산해 더 유리한 쪽으로 SL을 옮깁니다.
3. **수익 ≥ 2R**: 트레일링을 `2 × ATR(1H)`로 타이트하게 좁힙니다(4H 트레일보다 유리할 때만).
4. **절대 느슨하게 하지 않음**: 기존 SL보다 유리할 때만 이동하며, 개선폭이 `max(2틱, 가격의 0.05%)` 미만이면 API 호출을 생략합니다.
5. **거래소 SL/TP 항상 유지**: `POST /v5/position/trading-stop` 호출 시 기존 TP를 항상 함께 넘겨 TP가 지워지지 않게 합니다. 거래소에서 TP가 사라졌으면 마지막 TP를 다시 붙입니다.
6. 가격 기준 검증: 새 SL이 현재가 반대편이면 이번 틱은 건너뜁니다. ATR은 60초 캐시, 완성된 캔들만 사용합니다.

포지션이 청산되면 상태를 지우고(`position_closed` 이벤트), 열린 포지션이 없으면 5초마다 포지션 조회만 합니다.

## 배포 (Render)

- Region: **Singapore** (또는 Frankfurt) — 미국 리전 금지
- Build: `pip install -r requirements.txt`
- Start: `uvicorn app:app --host 0.0.0.0 --port $PORT`
- Health check path: `/health`
- Instance: Free ($0/월). 무료 인스턴스는 15분간 인바운드 트래픽이 없으면 슬립하므로, `/health`를 5~10분 간격으로 호출해 깨워 두세요(예: `scheduled-actions/⚡-바이비트-btc-선물-자동매매/check.sh`).
- 슬립에서 깨면 프로세스가 새로 시작되어 메모리 상태(초기 SL, peak/trough)는 초기화됩니다. 재시작 후 첫 틱에서 현재 거래소 SL을 기준으로 다시 추적을 시작합니다.

## 로컬 테스트

```bash
cd trading/render_bot
python -m pytest -q tests
```
