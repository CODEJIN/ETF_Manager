from flask import Flask, render_template, request, redirect, url_for, session, flash
import csv
import os
import re
import math
import shutil
from datetime import datetime, timedelta
import requests
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from werkzeug.security import check_password_hash, generate_password_hash
from dotenv import load_dotenv

import kis_api

# .env 파일 로드
load_dotenv()

app = Flask(__name__)
app.secret_key = os.getenv('FLASK_SECRET_KEY') or os.urandom(24).hex()

# .env에서 해시된 비밀번호를 가져옵니다. 없으면 기본값(admin1234)의 해시를 사용합니다.
ADMIN_PASSWORD_HASH = os.getenv('ADMIN_PASSWORD_HASH', generate_password_hash('admin1234'))

# ── 파일 상수 ────────────────────────────────────────────────
LEDGER_FILES = {
    'ISA':    'ISA_ledger.tsv',
    'IRP':    'IRP_ledger.tsv',
    '연금저축': 'Pension_Savings_Ledger.tsv',
}
SETTINGS_FILE = 'portfolio_settings.tsv'   # 레거시: 최초 마이그레이션 소스
SETTINGS_FILES = {
    'ISA':    'ISA_settings.tsv',
    'IRP':    'IRP_settings.tsv',
    '연금저축': 'Pension_settings.tsv',
}
TELEGRAM_FILE = 'telegram_config.tsv'
ALERT_FILE    = 'alert_settings.tsv'
HISTORY_FILE  = 'portfolio_history.tsv'
ACCOUNTS      = ['ISA', 'IRP', '연금저축']

TSV_HEADER = ['timestamp', 'type', 'ticker', 'quantity', 'price',
              'cash_delta', 'balance_after', 'ref_id', 'note']

TYPE_KO = {
    'BUY':        '매수',
    'SELL':       '매도',
    'DEPOSIT':    '입금',
    'WITHDRAWAL': '출금',
    'DIVIDEND':   '분배금',
    'INTEREST':   '이자',
    'ADJUST':     '수량조정',
    'OTHER':      '기타',
}

# ── 절세계좌 한도 (세법이 바뀌면 이 값만 고치면 됩니다) ─────────
ISA_ANNUAL_LIMIT     = 20_000_000     # ISA 연 납입한도 (미사용분 이월)
ISA_TOTAL_LIMIT      = 100_000_000    # ISA 총 납입한도
PENSION_ANNUAL_LIMIT = 18_000_000     # 연금저축 + IRP 합산 연 납입한도
PENSION_DEDUCT_LIMIT = 6_000_000      # 연금저축 세액공제 한도
TOTAL_DEDUCT_LIMIT   = 9_000_000      # 연금저축 + IRP 합산 세액공제 한도
IRP_RISKY_LIMIT      = 70.0           # IRP 위험자산 한도(%)
SAFE_CLASSES         = {'채권', '현금성', '현금'}   # 그 외 자산군은 위험자산으로 추정
BENCHMARKS           = {'069500': 'KODEX 200', '379800': 'KODEX 미국S&P500'}

# ── 시세 갱신 주기 ───────────────────────────────────────────
PRICE_TTL_MARKET  = 180     # 장중 시세 캐시 유효시간(초)
PRICE_TTL_OFF     = 1800    # 장외 시세 캐시 유효시간(초)
PRICE_REFRESH_SEC = 100     # 장중 백그라운드 갱신 주기(초)
OFF_REFRESH_SEC   = 1500    # 장외 백그라운드 갱신 주기(초)
FX_TTL            = 300     # 환율 캐시 유효시간(초)
BACKUP_DIR        = 'backups'
BACKUP_KEEP       = 30      # 파일별 일일 백업 보관 개수

price_cache = {}
bench_cache = {'time': datetime.min, 'data': {}}
_file_lock  = threading.RLock()
_file_cache = {}


def is_market_hours(now=None):
    """국내 정규장(평일 09:00~15:45) 여부. 공휴일은 구분하지 않습니다."""
    now = now or datetime.now()
    if now.weekday() >= 5:
        return False
    hm = now.hour * 60 + now.minute
    return 9 * 60 <= hm <= 15 * 60 + 45


def _to_float(val):
    try:
        return float(str(val).replace(',', '') or 0)
    except (ValueError, TypeError):
        return 0.0
# HTTP 연결 재사용을 위한 글로벌 세션 설정
http_session = requests.Session()
http_session.headers.update({
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8',
    'Accept-Language': 'ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7'
})

# API 호출 타임아웃 설정 (초)
API_TIMEOUT = 5
# API 재시도 횟수
API_MAX_RETRIES = 1
# 재시도 대기 시간 (초)
API_RETRY_DELAY = 1


def _fetch_yahoo_chart(ticker):
    """야후 파이낸스에서 150일치 시계열 데이터를 가져와 {timestamp: close} 딕셔너리로 반환합니다."""
    for attempt in range(API_MAX_RETRIES + 1):
        try:
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?range=150d&interval=1d"
            res = http_session.get(url, timeout=API_TIMEOUT)
            if res.status_code == 200:
                data = res.json()
                result = data.get('chart', {}).get('result', [])
                if result:
                    timestamps = result[0].get('timestamp', [])
                    closes = result[0].get('indicators', {}).get('quote', [{}])[0].get('close', [])
                    return {t: c for t, c in zip(timestamps, closes) if c is not None}
        except Exception as e:
            print(f'⚠️ [{ticker}] 시계열 데이터 조회 예외: {e}')
        if attempt < API_MAX_RETRIES:
            time.sleep(API_RETRY_DELAY)
    return {}

# JPY/CNY는 야후에서 "1달러당 현지통화"로 고시되어 나눗셈으로 재정환율을 구하지만,
# EUR는 반대로 "1유로당 달러"로 고시되어 곱셈으로 구해야 함 (invert=False)
FX_CROSS_CONFIG = {
    'JPY': {'ticker': 'JPY=X',    'invert': True,  'scale': 100},  # 100엔 기준 표시
    'CNY': {'ticker': 'CNY=X',    'invert': True,  'scale': 1},
    'EUR': {'ticker': 'EURUSD=X', 'invert': False, 'scale': 1},
}


def _calc_fx_120d_ma(sym, charts):
    """미리 받아둔 야후 시계열(charts: {ticker: {ts: close}})로 재정환율 120일 이평선을 계산합니다."""
    usd_krw = charts.get('USDKRW=X') or {}
    if not usd_krw:
        return 0.0

    if sym == 'USD':
        closes = [usd_krw[t] for t in sorted(usd_krw.keys())][-120:]
        return round(sum(closes) / len(closes), 2) if closes else 0.0

    cfg = FX_CROSS_CONFIG.get(sym)
    if not cfg:
        return 0.0
    usd_target = charts.get(cfg['ticker']) or {}
    if not usd_target:
        print(f"❌ [FX 120MA] {cfg['ticker']} 데이터 수집 실패")
        return 0.0

    # 같은 날짜(timestamp)의 데이터끼리만 매칭하여 계산
    cross_closes = []
    for ts in sorted(set(usd_krw.keys()) & set(usd_target.keys())):
        tgt_val = usd_target[ts]
        if tgt_val > 0:
            # invert=True: 원/위안 = (원/달러) / (위안/달러) · invert=False: 원/유로 = (원/달러) × (달러/유로)
            cross_closes.append((usd_krw[ts] / tgt_val) if cfg['invert'] else (usd_krw[ts] * tgt_val))
    cross_closes = cross_closes[-120:]
    if cross_closes:
        return round(sum(cross_closes) / len(cross_closes) * cfg['scale'], 2)
    return 0.0

# ── 환율 크롤링 ──────────────────────────────────────────────
def _fetch_fx_current(ticker):
    """야후 파이낸스 v8 API에서 현재 환율과 전일 종가를 가져옵니다."""
    for attempt in range(API_MAX_RETRIES + 1):
        try:
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?range=2d&interval=1d"
            res = http_session.get(url, timeout=API_TIMEOUT)
            if res.status_code == 200:
                result = res.json().get('chart', {}).get('result', [])
                if result:
                    meta = result[0].get('meta', {})
                    cur  = float(meta.get('regularMarketPrice',  0) or 0)
                    prev = float(meta.get('chartPreviousClose', 0) or 0)
                    if cur > 0:
                        return cur, prev
            else:
                print(f'⚠️ [환율 Yahoo {ticker}] HTTP {res.status_code}')
        except Exception as e:
            print(f'⚠️ [환율 Yahoo {ticker}] {e}')
        if attempt < API_MAX_RETRIES:
            time.sleep(API_RETRY_DELAY)
    return 0.0, 0.0


def _make_rate(cur, prev, name):
    chg = round(cur - prev, 2) if prev > 0 else 0.0
    return {
        'name':   name,
        'value':  f"{cur:,.2f}",
        'change': f"{abs(chg):.2f}",
        'status': 'up' if chg > 0 else 'down' if chg < 0 else 'same',
    }


def get_exchange_rates(force=False):
    """야후 파이낸스 API를 이용해 USD·JPY·CNY·EUR 환율을 가져옵니다.
    JPY/CNY/EUR는 USD 기준 재정환율로 계산하여 네 통화 모두 동일한 기준(전일 종가 대비)을 사용합니다.
    네 통화를 병렬로 조회하며, 캐시 주기(FX_TTL)는 알림 주기와 무관합니다."""
    now = datetime.now()
    fx_tickers = ['USDKRW=X', 'JPY=X', 'CNY=X', 'EURUSD=X']

    # 1. 120일 이평선 캐시 업데이트 (12시간 주기, 시계열은 통화당 1회만 조회)
    fx_ma_cache = price_cache.get('FX_MA') or {'time': datetime.min, 'data': {}}
    if now - fx_ma_cache['time'] > timedelta(hours=12):
        with ThreadPoolExecutor(max_workers=4) as executor:
            charts = dict(zip(fx_tickers, executor.map(_fetch_yahoo_chart, fx_tickers)))
        all_ok = True
        for sym in ['USD', 'JPY', 'CNY', 'EUR']:
            val = _calc_fx_120d_ma(sym, charts)
            if val > 0:
                fx_ma_cache['data'][sym] = val
            else:
                all_ok = False
        # 실패 시 1시간 뒤 재시도 (이전 값은 유지)
        fx_ma_cache['time'] = now if all_ok else now - timedelta(hours=11)
        price_cache['FX_MA'] = fx_ma_cache

    def _with_ma(rates):
        for sym in rates:
            rates[sym]['ma120'] = fx_ma_cache['data'].get(sym, 0.0)
        return rates

    cached = price_cache.get('EXCHANGE_RATES')
    if cached and not force and now - cached['time'] < timedelta(seconds=FX_TTL):
        return _with_ma(cached['data'])

    rates = {
        'USD': {'name': '미국 USD',        'value': '0.00', 'change': '0.00', 'status': 'same'},
        'JPY': {'name': '일본 JPY (100엔)', 'value': '0.00', 'change': '0.00', 'status': 'same'},
        'CNY': {'name': '중국 CNY',        'value': '0.00', 'change': '0.00', 'status': 'same'},
        'EUR': {'name': '유럽 EUR',        'value': '0.00', 'change': '0.00', 'status': 'same'},
    }

    # USDKRW=X: 원/달러 · JPY=X: 엔/달러 · CNY=X: 위안/달러 · EURUSD=X: 달러/유로(고시 방향 반대)
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(_fetch_fx_current, fx_tickers))
    (usd_cur, usd_prev), (jpy_cur, jpy_prev), (cny_cur, cny_prev), (eur_cur, eur_prev) = results

    if usd_cur > 0:
        rates['USD'] = _make_rate(usd_cur, usd_prev, '미국 USD')

    # 재정환율: 원/100엔 = (원/달러) / (엔/달러) × 100
    if usd_cur > 0 and jpy_cur > 0:
        cur_100jpy  = (usd_cur / jpy_cur) * 100
        prev_100jpy = (usd_prev / jpy_prev) * 100 if usd_prev > 0 and jpy_prev > 0 else 0.0
        rates['JPY'] = _make_rate(cur_100jpy, prev_100jpy, '일본 JPY (100엔)')

    # 재정환율: 원/위안 = (원/달러) / (위안/달러)
    if usd_cur > 0 and cny_cur > 0:
        cur_cny  = usd_cur / cny_cur
        prev_cny = usd_prev / cny_prev if usd_prev > 0 and cny_prev > 0 else 0.0
        rates['CNY'] = _make_rate(cur_cny, prev_cny, '중국 CNY')

    # 재정환율: 원/유로 = (원/달러) × (달러/유로)
    if usd_cur > 0 and eur_cur > 0:
        cur_eur  = usd_cur * eur_cur
        prev_eur = usd_prev * eur_prev if usd_prev > 0 and eur_prev > 0 else 0.0
        rates['EUR'] = _make_rate(cur_eur, prev_eur, '유럽 EUR')

    if usd_cur > 0:
        price_cache['EXCHANGE_RATES'] = {'data': rates, 'time': now}
    else:
        print('❌ [환율] 야후 파이낸스 USD 조회 실패')
        if cached:
            return _with_ma(cached['data'])   # 0.00 대신 직전 값을 유지

    return _with_ma(rates)


# ── 현재가 크롤링 ────────────────────────────────────────────
def _fetch_chart_stats(ticker):
    """네이버 차트 API 한 번의 요청(최근 250거래일 일봉)으로
    52주 최고가·최저가와 120일 이동평균을 함께 계산합니다. 반환: (high52, low52, ma120)"""
    for attempt in range(API_MAX_RETRIES + 1):
        try:
            url = f"https://fchart.stock.naver.com/sise.nhn?symbol={ticker}&timeframe=day&count=250&requestType=0"
            headers = {'Referer': 'https://finance.naver.com/'}
            res = http_session.get(url, headers=headers, timeout=API_TIMEOUT)
            if res.status_code == 200:
                highs, lows, closes = [], [], []
                for line in res.text.split('\n'):
                    if '<item data=' in line:
                        # 형식: 날짜|시가|고가|저가|종가|거래량
                        parts = line.split('"')[1].split('|')
                        if len(parts) >= 5:
                            highs.append(float(parts[2]))
                            lows.append(float(parts[3]))
                            closes.append(float(parts[4]))
                if closes:
                    ma_closes = closes[-120:]
                    return int(max(highs)), int(min(lows)), int(sum(ma_closes) / len(ma_closes))
                print(f"⚠️ [차트 {ticker}] 데이터 파싱 실패. 응답 길이: {len(res.text)}")
            else:
                print(f"⚠️ [차트 {ticker}] HTTP {res.status_code} 에러")
        except Exception as e:
            print(f'⚠️ [차트 {ticker}] {e}')
        if attempt < API_MAX_RETRIES:
            time.sleep(API_RETRY_DELAY)
    return 0, 0, 0


def get_current_price(ticker, force=False):
    """현재가를 반환합니다. 평소에는 백그라운드 갱신 스레드가 채워둔 캐시를 그대로 쓰고,
    캐시가 없거나 오래된 경우(또는 force=True)에만 네이버에서 직접 조회합니다."""
    now = datetime.now()
    ttl = PRICE_TTL_MARKET if is_market_hours(now) else PRICE_TTL_OFF

    if not force and ticker in price_cache:
        if now - price_cache[ticker]['time'] < timedelta(seconds=ttl):
            return price_cache[ticker]['price']

    def safe_int(val):
        try:
            return int(float(str(val).replace(',', '')))
        except (ValueError, TypeError):
            return 0

    # 재시도 로직
    for attempt in range(API_MAX_RETRIES + 1):
        try:
            # 종목 코드는 반드시 6자리여야 합니다 (예: 5930 -> 005930)
            ticker_code = ticker.strip().zfill(6) if ticker.isdigit() else ticker
            
            # polling API: Referer 헤더를 추가하여 차단을 방지합니다.
            url = f"https://polling.finance.naver.com/api/realtime?query=SERVICE_ITEM:{ticker_code}"
            headers = {
                'Referer': 'https://finance.naver.com/'
            }
            res = http_session.get(url, headers=headers, timeout=API_TIMEOUT)

            if res.status_code == 200:
                data = res.json()
                if data.get('resultCode') == 'success':
                    item = data.get('result', {}).get('areas', [{}])[0].get('datas', [{}])[0]
                    price = safe_int(item.get('nv', 0))
                    if price > 0:
                        old_data = price_cache.get(ticker, {})
                        session_high = max(price, old_data.get('session_high', 0))

                        # 52주 고/저가는 자주 변하지 않으므로 12시간마다 한 번만 갱신합니다.
                        last_52w_update = old_data.get('52w_time', datetime.min)
                        if now - last_52w_update > timedelta(hours=12):
                            high52, low52, ma120 = _fetch_chart_stats(ticker_code)
                            if high52 > 0 and low52 > 0:
                                last_52w_update = now             # 성공 → 12시간 캐시 유지
                            else:
                                last_52w_update = now - timedelta(hours=11)  # 실패 → 1시간 후 재시도
                        else:
                            high52 = old_data.get('high52', 0)
                            low52  = old_data.get('low52',  0)
                            ma120  = old_data.get('ma120',  0)

                        high52 = high52 or old_data.get('high52', 0)
                        low52  = low52  or old_data.get('low52',  0)
                        ma120  = ma120  or old_data.get('ma120',  0)

                        price_cache[ticker] = {
                            'price':        price,
                            'high52':       high52,
                            'low52':        low52,
                            'ma120':        ma120,
                            'session_high': session_high,
                            'time':         now,
                            '52w_time':     last_52w_update
                        }
                        return price
                else:
                    print(f'⚠️ [{ticker}] API error (시도 {attempt+1}/{API_MAX_RETRIES+1})')
            else:
                print(f'⚠️ [{ticker}] HTTP {res.status_code} (시도 {attempt+1}/{API_MAX_RETRIES+1})')
        except Exception as e:
            print(f'⚠️ [{ticker}] {e} (시도 {attempt+1}/{API_MAX_RETRIES+1})')
        if attempt < API_MAX_RETRIES:
            time.sleep(API_RETRY_DELAY)
    # 모든 재시도 실패 시 캐시된 값 반환
    print(f'❌ [{ticker}] 모든 재시도 실패')
    return price_cache.get(ticker, {}).get('price', 0)


# ── 원장(Ledger) I/O ─────────────────────────────────────────
def _read_tsv_cached(path, as_dict=True):
    """TSV를 읽습니다. 파일이 바뀌지 않았으면(mtime·크기 동일) 메모리 캐시를 재사용합니다.
    호출 측이 수정해도 캐시가 오염되지 않도록 항상 복사본을 돌려줍니다."""
    try:
        st = os.stat(path)
    except OSError:
        return []
    key, sig = (path, as_dict), (st.st_mtime_ns, st.st_size)
    hit = _file_cache.get(key)
    if hit and hit[0] == sig:
        data = hit[1]
    else:
        with _file_lock:
            with open(path, encoding='utf-8-sig') as f:
                data = (list(csv.DictReader(f, delimiter='\t')) if as_dict
                        else list(csv.reader(f, delimiter='\t')))
        _file_cache[key] = (sig, data)
    return [dict(r) for r in data] if as_dict else [list(r) for r in data]


def _backup_file(path):
    """하루 1회, 그날 첫 변경 직전의 파일을 backups/ 에 보관합니다."""
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        base   = os.path.basename(path)
        target = os.path.join(BACKUP_DIR, f"{base}.{datetime.now().strftime('%Y%m%d')}")
        if not os.path.exists(target):
            shutil.copy2(path, target)
            old = sorted(f for f in os.listdir(BACKUP_DIR) if f.startswith(base + '.'))
            for name in old[:-BACKUP_KEEP]:
                os.remove(os.path.join(BACKUP_DIR, name))
    except OSError as e:
        print(f'⚠️ [백업] {path} 백업 실패: {e}')


def _atomic_write_rows(path, rows, backup=False):
    """임시 파일에 다 쓴 뒤 교체(rename)하여, 쓰는 도중 죽어도 원본이 깨지지 않게 합니다."""
    with _file_lock:
        existed = os.path.exists(path)
        if backup and existed:
            _backup_file(path)
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8', newline='') as f:
            csv.writer(f, delimiter='\t').writerows(rows)
            f.flush()
            os.fsync(f.fileno())
        if existed:
            # 기존 파일의 권한·소유자를 유지 (컨테이너/호스트 양쪽에서 계속 편집 가능하도록)
            try:
                st = os.stat(path)
                os.chmod(tmp, st.st_mode & 0o7777)
                os.chown(tmp, st.st_uid, st.st_gid)
            except OSError:
                pass
        os.replace(tmp, path)


def read_ledger(account):
    """계좌 원장 TSV를 읽어 dict 리스트로 반환합니다."""
    path = LEDGER_FILES.get(account, '')
    if not path or not os.path.exists(path):
        return []
    return _read_tsv_cached(path, as_dict=True)


def _row_signature(row):
    """수정/삭제 대상 행이 화면을 연 뒤 바뀌지 않았는지 확인하기 위한 식별 문자열."""
    return '|'.join(str(row.get(k, '')) for k in ('timestamp', 'type', 'ticker', 'cash_delta'))


def _row_matches(account, row_idx, expect):
    if not expect:
        return True
    rows = read_ledger(account)
    return 0 <= row_idx < len(rows) and _row_signature(rows[row_idx]) == expect


def get_cash_balance(account):
    """원장 마지막 행의 balance_after를 현재 예수금으로 반환합니다."""
    rows = read_ledger(account)
    if not rows:
        return 0.0
    try:
        return float(str(rows[-1].get('balance_after', 0)).replace(',', ''))
    except ValueError:
        return 0.0


_TS_FORMATS = ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%dT%H:%M', '%Y-%m-%d')


def _parse_ts(ts_str):
    """timestamp 파싱. 초가 없는 구형 형식('2024-07-18 0:00')도 인식합니다.
    어떤 형식으로도 읽을 수 없으면 가장 과거로 취급합니다."""
    s = str(ts_str or '').strip()
    for fmt in _TS_FORMATS:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return datetime.min


def _recalc_and_write(account, rows):
    """rows를 timestamp 기준으로 정렬(동시각은 기존 순서 유지)한 뒤
    balance_after/ref_id를 처음부터 다시 계산하여 파일 전체를 다시 씁니다.
    거래 입력/수정/삭제가 어느 시점을 건드리든 항상 이 함수 하나로 정합성을 보장합니다."""
    path = LEDGER_FILES[account]
    rows = sorted(rows, key=lambda r: _parse_ts(r.get('timestamp', '')))  # stable sort

    balance    = 0.0
    day_counts = {}
    out_rows   = []
    for r in rows:
        cash_delta = float(str(r.get('cash_delta', 0) or 0).replace(',', ''))
        balance    = round(balance + cash_delta)
        day        = str(r.get('timestamp', ''))[:10]
        day_counts[day] = day_counts.get(day, 0) + 1
        out_rows.append([
            r.get('timestamp', ''), r.get('type', ''), r.get('ticker', ''),
            r.get('quantity', 0), r.get('price', 0), cash_delta,
            balance, day_counts[day], r.get('note', ''),
        ])

    _atomic_write_rows(path, [TSV_HEADER] + out_rows, backup=True)


def append_ledger_row(account, tx_type, ticker, quantity, price, cash_delta, note, timestamp=None):
    """계좌 원장에 새 행을 추가합니다. 지정한 시각(과거 포함)에 맞춰 정렬되며
    balance_after는 전체 재계산됩니다."""
    rows = read_ledger(account)
    ts   = timestamp or datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    rows.append({
        'timestamp': ts, 'type': tx_type, 'ticker': ticker,
        'quantity': quantity, 'price': price,
        'cash_delta': cash_delta, 'note': note,
    })
    _recalc_and_write(account, rows)
    print(f'✅ [{account}] {tx_type} 기록 완료 ({ts})')


def update_ledger_row(account, row_idx, tx_type, ticker, quantity, price, cash_delta, note, timestamp):
    """원장의 임의 행을 수정합니다. 이후 balance_after는 전체 재계산됩니다."""
    rows = read_ledger(account)
    if row_idx < 0 or row_idx >= len(rows):
        return False
    rows[row_idx] = {
        'timestamp': timestamp, 'type': tx_type, 'ticker': ticker,
        'quantity': quantity, 'price': price,
        'cash_delta': cash_delta, 'note': note,
    }
    _recalc_and_write(account, rows)
    print(f'✅ [{account}] {row_idx}번 행 수정 완료')
    return True


def delete_ledger_row(account, row_idx):
    """원장의 임의 행을 삭제합니다 (마지막 행 제한 없음). balance_after는 전체 재계산됩니다."""
    rows = read_ledger(account)
    if row_idx < 0 or row_idx >= len(rows):
        return False
    del rows[row_idx]
    _recalc_and_write(account, rows)
    print(f'✅ [{account}] {row_idx}번 행 삭제 완료')
    return True


# ── 포트폴리오 설정 ──────────────────────────────────────────
def _migrate_global_settings(account):
    """글로벌 설정이 존재하고 계좌별 설정 파일이 없으면 최초 1회 복사합니다."""
    import shutil
    path = SETTINGS_FILES.get(account)
    if path and not os.path.exists(path) and os.path.exists(SETTINGS_FILE):
        shutil.copy2(SETTINGS_FILE, path)
        print(f'✅ [{account}] 글로벌 설정 마이그레이션: {SETTINGS_FILE} → {path}')


def read_settings_rows(account):
    """계좌별 설정 TSV를 읽어 (파일 내 행 인덱스, 행 리스트) 형태로 반환합니다."""
    _migrate_global_settings(account)
    path = SETTINGS_FILES.get(account, '')
    if not path or not os.path.exists(path):
        return []
    rows = _read_tsv_cached(path, as_dict=False)

    parsed = []
    for i in range(1, len(rows)):
        if len(rows[i]) >= 4:
            show_flag = str(rows[i][4]).strip() if len(rows[i]) >= 5 else 'Y'
            currency  = rows[i][5].strip() if len(rows[i]) >= 6 else 'KRW'
            row_data  = rows[i][:4] + [show_flag, currency]
            parsed.append((i, row_data))

    # 정렬: 표시('Y') 우선, 그 다음 티커 오름차순
    return sorted(parsed, key=lambda x: (0 if x[1][4] == 'Y' else 1, x[1][0]))


def get_portfolio_settings(account):
    """계좌별 설정을 {ticker: {name, class, weight, is_active, currency}} dict 로 반환합니다."""
    settings = {}
    for _, row in read_settings_rows(account):
        ticker = str(row[0]).strip().upper()
        if not ticker:
            continue
        try:
            weight = float(str(row[3]).strip().replace('%', ''))
        except ValueError:
            weight = 0.0
        is_active = (str(row[4]).strip() == 'Y') if len(row) > 4 else True
        currency  = str(row[5]).strip() if len(row) > 5 else 'KRW'
        settings[ticker] = {
            'name':      str(row[1]).strip(),
            'class':     str(row[2]).strip(),
            'weight':    weight,
            'is_active': is_active,
            'currency':  currency,
        }
    return settings


def get_all_ticker_info():
    """모든 계좌 설정의 종목 정보를 통합합니다 (드롭다운·이름 조회용)."""
    result = {}
    for acc in ACCOUNTS:
        for ticker, info in get_portfolio_settings(acc).items():
            if ticker not in result:
                result[ticker] = info
    return result


def delete_setting_row(account, row_idx):
    """계좌별 설정 파일에서 row_idx 행을 삭제합니다."""
    path = SETTINGS_FILES.get(account, '')
    if not path or not os.path.exists(path):
        return
    with open(path, encoding='utf-8-sig') as f:
        rows = list(csv.reader(f, delimiter='\t'))
    if 0 < row_idx < len(rows):
        del rows[row_idx]
        _atomic_write_rows(path, rows, backup=True)


# ── 텔레그램 알림 ──────────────────────────────────────────
def _telegram_env():
    token, chat_id = os.getenv('TELEGRAM_TOKEN'), os.getenv('TELEGRAM_CHAT_ID')
    return (token, chat_id) if token and chat_id else None


def get_telegram_config():
    """텔레그램·시스템 설정을 읽어옵니다.
    토큰/채팅ID/활성화/주기는 환경 변수가 있으면 그 값을 쓰고,
    신호등 임계값 등 나머지는 항상 TSV 파일 값을 사용합니다."""
    config = {'token': '', 'chat_id': '', 'enabled': 'N', 'interval': '3600',
              'warn_threshold': '3', 'danger_threshold': '5'}
    if os.path.exists(TELEGRAM_FILE):
        with open(TELEGRAM_FILE, encoding='utf-8') as f:
            rows = list(csv.DictReader(f, delimiter='\t'))
        if rows:
            config.update({k: v for k, v in rows[0].items() if k and v not in (None, '')})

    env = _telegram_env()
    if env:
        config.update({
            'token':   env[0],
            'chat_id': env[1],
            'enabled':  os.getenv('TELEGRAM_ENABLED', 'Y'),
            'interval': os.getenv('TELEGRAM_INTERVAL', '3600'),
            'managed_by_env': True,   # 환경 변수로 관리 중임을 표시
        })
    return config


def get_thresholds(config=None):
    config = config or get_telegram_config()
    try:
        return float(config.get('warn_threshold', 3)), float(config.get('danger_threshold', 5))
    except (ValueError, TypeError):
        return 3.0, 5.0

def send_telegram_notification(message):
    """설정된 텔레그램 봇으로 메시지를 전송합니다."""
    config = get_telegram_config()
    if config.get('enabled') != 'Y' or not config.get('token') or not config.get('chat_id'):
        return False
    
    try:
        url = f"https://api.telegram.org/bot{config['token']}/sendMessage"
        payload = {
            'chat_id': config['chat_id'],
            'text': message,
            'parse_mode': 'HTML'
        }
        res = requests.post(url, data=payload, timeout=5)
        return res.status_code == 200
    except Exception as e:
        print(f"❌ [텔레그램] 전송 실패: {e}")
        return False

def save_telegram_config(token, chat_id, enabled, interval, warn_threshold=None, danger_threshold=None):
    config = get_telegram_config()
    if warn_threshold   is None: warn_threshold   = config.get('warn_threshold',   '3')
    if danger_threshold is None: danger_threshold = config.get('danger_threshold', '5')
    if _telegram_env():
        # 환경 변수로 관리되는 비밀값은 파일에 복제하지 않습니다.
        token, chat_id = '', ''
    fieldnames = ['token', 'chat_id', 'enabled', 'interval', 'warn_threshold', 'danger_threshold']
    _atomic_write_rows(TELEGRAM_FILE, [fieldnames, [token, chat_id, enabled, interval,
                                                    warn_threshold, danger_threshold]])

def update_alert_triggered(alert_id):
    """알림 발송 시각을 기록하여 중복 발송을 방지합니다."""
    alerts = get_alert_settings()
    for a in alerts:
        if a['id'] == str(alert_id):
            a['last_triggered'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    with open(ALERT_FILE, 'w', encoding='utf-8', newline='') as f:
        w = csv.DictWriter(f, fieldnames=['id', 'type', 'ticker', 'ref_type', 'condition', 'value', 'last_triggered'], delimiter='\t')
        w.writeheader()
        w.writerows(alerts)

# ── 알림 조건 설정 관리 ─────────────────────────────────────
def get_alert_settings():
    if not os.path.exists(ALERT_FILE):
        return []
    with open(ALERT_FILE, encoding='utf-8') as f:
        return list(csv.DictReader(f, delimiter='\t'))

def save_alert_setting(alert_data):
    fieldnames = ['id', 'type', 'ticker', 'ref_type', 'condition', 'value', 'last_triggered']
    alerts = get_alert_settings()
    alert_data['id'] = str(int(time.time()))
    alert_data['last_triggered'] = ''
    alerts.append(alert_data)
    with open(ALERT_FILE, 'w', encoding='utf-8', newline='') as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, delimiter='\t')
        w.writeheader()
        w.writerows(alerts)

def delete_alert_setting(alert_id):
    alerts = [a for a in get_alert_settings() if a['id'] != str(alert_id)]
    with open(ALERT_FILE, 'w', encoding='utf-8', newline='') as f:
        w = csv.DictWriter(f, fieldnames=['id', 'type', 'ticker', 'ref_type', 'condition', 'value', 'last_triggered'], delimiter='\t')
        w.writeheader()
        w.writerows(alerts)

def get_last_purchase_price(ticker):
    """가장 최근 매수 가격을 찾습니다."""
    last_buy = None
    for acc in ACCOUNTS:
        rows = read_ledger(acc)
        for r in reversed(rows):
            if r.get('ticker') == ticker and r.get('type') == 'BUY':
                # 전체 계좌 중 시간상 가장 늦은(최신) 기록을 저장
                current_time = r.get('timestamp', '')
                if not last_buy or current_time > last_buy['time']:
                    last_buy = {'price': float(r.get('price', 0)), 'time': current_time}
                break # 해당 계좌의 가장 최신 기록을 찾았으므로 다음 계좌로
    return last_buy['price'] if last_buy else 0

def get_last_sale_price(ticker):
    """가장 최근 매도 가격을 찾습니다."""
    last_sell = None
    for acc in ACCOUNTS:
        rows = read_ledger(acc)
        for r in reversed(rows):
            if r.get('ticker') == ticker and r.get('type') == 'SELL':
                current_time = r.get('timestamp', '')
                if not last_sell or current_time > last_sell['time']:
                    last_sell = {'price': float(r.get('price', 0)), 'time': current_time}
                break
    return last_sell['price'] if last_sell else 0

def get_portfolio_history():
    if not os.path.exists(HISTORY_FILE):
        return []
    return _read_tsv_cached(HISTORY_FILE, as_dict=True)


def save_portfolio_snapshot(eval_total, deposit_total):
    """총 평가액·입금액을 기록합니다.
    가격이 움직이는 평일 장중(09:00~16:05)에만 1시간 간격으로 저장하고,
    15:40 이후에는 간격과 무관하게 한 번 더 저장해 그날의 종가 스냅샷을 남깁니다."""
    if eval_total <= 0:
        return False
    now = datetime.now()
    hm  = now.hour * 60 + now.minute
    if now.weekday() >= 5 or not (9 * 60 <= hm <= 16 * 60 + 5):
        return False

    history = get_portfolio_history()
    last_ts = _parse_ts(history[-1].get('timestamp')) if history else datetime.min
    close_cut  = now.replace(hour=15, minute=40, second=0, microsecond=0)
    need_close = now >= close_cut and last_ts < close_cut
    if (now - last_ts).total_seconds() < 3600 and not need_close:
        return False

    with _file_lock:
        write_header = not os.path.exists(HISTORY_FILE)
        with open(HISTORY_FILE, 'a', encoding='utf-8', newline='') as f:
            w = csv.writer(f, delimiter='\t')
            if write_header:
                w.writerow(['timestamp', 'eval', 'deposit'])
            w.writerow([now.strftime('%Y-%m-%d %H:%M:%S'), round(eval_total), round(deposit_total)])
    return True


_points_memo = {'sig': None, 'points': []}


def get_history_points():
    """히스토리를 [(datetime, 평가액, 순입금액), ...] 로 변환합니다 (파일이 그대로면 재사용)."""
    history = get_portfolio_history()
    sig = (len(history), history[-1].get('timestamp') if history else None)
    if _points_memo['sig'] == sig:
        return list(_points_memo['points'])
    points = []
    for row in history:
        ts = _parse_ts(row.get('timestamp'))
        try:
            ev, dep = int(float(row['eval'])), int(float(row['deposit']))
        except (KeyError, ValueError, TypeError):
            continue
        if ts > datetime.min and ev > 0:
            points.append((ts, ev, dep))
    _points_memo.update(sig=sig, points=points)
    return list(points)


def history_for_chart(points, recent_days=14):
    """차트용 다운샘플링: 최근 recent_days일은 전부, 그 이전은 하루 1개(그날 마지막 값)만 보냅니다."""
    cutoff = datetime.now() - timedelta(days=recent_days)
    out, last_old_day = [], None
    for ts, ev, dep in points:
        row = {'timestamp': ts.strftime('%Y-%m-%d %H:%M:%S'), 'eval': ev, 'deposit': dep}
        if ts >= cutoff:
            out.append(row)
        elif last_old_day == ts.date():
            out[-1] = row
        else:
            out.append(row)
            last_old_day = ts.date()
    return out


def background_price_refresher():
    """시세·환율을 주기적으로 미리 받아 캐시에 채워 둡니다.
    덕분에 페이지 요청은 외부 사이트를 기다리지 않고 캐시만 읽습니다.
    포트폴리오 스냅샷 저장과 벤치마크 갱신도 여기서 처리합니다."""
    print("🚀 시세 갱신 워커 시작")
    last_refresh = datetime.min
    while True:
        try:
            now      = datetime.now()
            interval = PRICE_REFRESH_SEC if is_market_hours(now) else OFF_REFRESH_SEC
            if (now - last_refresh).total_seconds() >= interval:
                last_refresh  = now
                alert_tickers = [a['ticker'] for a in get_alert_settings() if a.get('type') == 'PRICE']
                status = get_portfolio_status(extra_tickers=alert_tickers, force=True)
                get_exchange_rates(force=True)

                total_rows = status.get('통합', [])
                if total_rows and not any(i.get('시세오류') for i in total_rows):
                    total_s = get_portfolio_summary_stats(status).get('통합', {})
                    save_portfolio_snapshot(total_s.get('eval', 0), total_s.get('deposit', 0))

                points = get_history_points()
                if points:
                    refresh_benchmarks(points[0][0])
        except Exception as e:
            print(f"❌ [시세 갱신 워커 오류] {e}")
        time.sleep(20)


def background_alert_worker():
    """주기적으로 조건을 체크하여 알림을 보냅니다."""
    print("🚀 알림 감시 워커 시작")
    while True:
        try:
            config = get_telegram_config()

            status      = get_portfolio_status()
            summary_all = get_portfolio_summary_stats(status)
            total_s     = summary_all.get('통합', {})
            
            exchange_rates = get_exchange_rates()

            if config.get('enabled') == 'Y' and config.get('token'):
                alerts = get_alert_settings()
                total_status = status.get('통합', [])
                summary = total_s
                
                for alert in alerts:
                    # 중복 알림 방지 (최근 6시간 내 발송 여부 체크)
                    last_t_str = alert.get('last_triggered', '')
                    if last_t_str:
                        last_t = _parse_ts(last_t_str)
                        if datetime.now() - last_t < timedelta(hours=6):
                            continue

                    msg = None
                    # 1. 가격 알림 체크
                    if alert['type'] == 'PRICE':
                        ticker = alert['ticker']
                        cur_price = get_current_price(ticker)
                        if cur_price <= 0: continue
                        
                        # 기준가(Ref) 결정
                        ref_val = 0
                        ref_name = ""
                        if alert['ref_type'] == 'AVG':
                            item = next((i for i in total_status if i['티커'] == ticker), None)
                            ref_val = item['평단가'] if item else 0
                            ref_name = "통합 평단가"
                        elif alert['ref_type'] == 'LAST':
                            ref_val = get_last_purchase_price(ticker)
                            ref_name = "마지막 구매가"
                        elif alert['ref_type'] == 'LAST_SELL':
                            ref_val = get_last_sale_price(ticker)
                            ref_name = "마지막 판매가"
                        elif alert['ref_type'] == 'HIGH52':
                            ref_val = price_cache.get(ticker, {}).get('high52', 0)
                            ref_name = "52주 최고가"
                        elif alert['ref_type'] == 'LOW52':
                            ref_val = price_cache.get(ticker, {}).get('low52', 0)
                            ref_name = "52주 최저가"
                        elif alert['ref_type'] == 'MA120':
                            ref_val = price_cache.get(ticker, {}).get('ma120', 0)
                            ref_name = "120일 이평선"
                        elif alert['ref_type'] == 'SESSION_HIGH':
                            ref_val = price_cache.get(ticker, {}).get('session_high', 0)
                            ref_name = "최근 고점"
                        elif alert['ref_type'] == 'ROI':
                            item = next((i for i in total_status if i['티커'] == ticker), None)
                            ref_val = item['평단가'] if item else 0
                            ref_name = "평단가 수익률"
                        elif alert['ref_type'] == 'FIXED':
                            ref_val = float(alert['value'])
                            ref_name = "지정가"

                        if ref_val <= 0: continue

                        # 조건 비교
                        cur_roi = round(((cur_price / ref_val) - 1) * 100, 2) if alert['ref_type'] in ['ROI', 'AVG'] else 0
                        if alert['ref_type'] == 'ROI':
                            # ROI 모드는 +5%, +15% 등 목표 지점을 직접 계산
                            threshold = ref_val * (1 + float(alert['value'])/100)
                            if alert['condition'] == 'UP_PCT' and cur_price >= threshold:
                                msg = f"🔔 <b>[수익률 도달]</b> {ticker}\n현재가: {cur_price:,}원 (ROI: {cur_roi}%)\n목표: 평단가 대비 <b>+{alert['value']}%</b> 지점 상향 돌파"
                            elif alert['condition'] == 'DOWN_PCT' and cur_price <= threshold:
                                msg = f"⚠️ <b>[수익률 이탈]</b> {ticker}\n현재가: {cur_price:,}원 (ROI: {cur_roi}%)\n목표: 평단가 대비 <b>+{alert['value']}%</b> 하향 돌파"
                        elif alert['ref_type'] == 'FIXED':
                            # 지정 금액 모드: 퍼센트 계산 없이 절대가로 직접 비교
                            threshold = ref_val
                            if alert['condition'] == 'UP_PCT' and cur_price >= threshold:
                                msg = f"🔔 <b>[가격 알림]</b> {ticker}\n현재가({cur_price:,}원)가 지정가 {threshold:,.0f}원 이상으로 상승했습니다."
                            elif alert['condition'] == 'DOWN_PCT' and cur_price <= threshold:
                                msg = f"⚠️ <b>[가격 알림]</b> {ticker}\n현재가({cur_price:,}원)가 지정가 {threshold:,.0f}원 이하로 하락했습니다."
                        else:
                            # 일반 PCT 모드 (기준가 대비 변동폭)
                            if alert['condition'] == 'UP_PCT':
                                threshold = ref_val * (1 + float(alert['value'])/100)
                                if cur_price >= threshold:
                                    msg = f"🔔 <b>[가격 알림]</b> {ticker}\n현재가({cur_price:,}원)가 {ref_name} 대비 {alert['value']}% 상승했습니다."
                            elif alert['condition'] == 'DOWN_PCT':
                                threshold = ref_val * (1 - float(alert['value'])/100)
                                if cur_price <= threshold:
                                    msg = f"⚠️ <b>[가격 알림]</b> {ticker}\n현재가({cur_price:,}원)가 {ref_name} 대비 {alert['value']}% 하락했습니다."

                    # 2. 비중 알림 체크
                    elif alert['type'] == 'PORTFOLIO':
                        if alert['ref_type'] == 'TURNOVER':
                            # 전체 포트폴리오 비중 오차 합계 (Turnover)
                            cur_turnover = summary.get('turnover', 0)
                            if cur_turnover >= float(alert['value']):
                                msg = f"⚖️ <b>[비중 알림]</b> 통합 포트폴리오 오차가 {cur_turnover}%에 도달했습니다. (기준: {alert['value']}%)"
                        elif alert['ref_type'] == 'ITEM_DEV':
                            # 특정 종목 비중 오차 (티커 지정 가능)
                            target_ticker = alert.get('ticker')
                            for item in total_status:
                                if target_ticker and item['티커'] != target_ticker:
                                    continue
                                dev = item.get('비중오차(%p)', 0)
                                target_w = item.get('목표비중(%)', 0)
                                
                                if alert['condition'] == 'REL_OVER':
                                    # 상대적 괴리율 계산 (목표비중 대비 몇 %나 벗어났는가)
                                    rel_dev = (abs(dev) / target_w * 100) if target_w > 0 else 0
                                    if rel_dev >= float(alert['value']):
                                        msg = f"⚖️ <b>[비중 알림]</b> {item['종목명']} 비중이 목표({target_w}%) 대비 {round(rel_dev, 1)}% 괴리되었습니다."
                                        break
                                else: # OVER (절대적 %p 오차)
                                    if abs(dev) >= float(alert['value']):
                                        direction = "초과" if dev > 0 else "미달"
                                        msg = f"⚖️ <b>[비중 알림]</b> {item['종목명']} 비중이 목표 대비 {abs(dev)}%p {direction} 상태입니다."
                                        break
                                        
                    # 3. 환율 알림 체크
                    elif alert['type'] == 'EXCHANGE':
                        currency = alert.get('ticker')
                        if currency in exchange_rates:
                            try:
                                cur_rate = float(str(exchange_rates[currency]['value']).replace(',', ''))
                                currency_name = exchange_rates[currency]['name']
                                
                                ref_type = alert.get('ref_type')
                                if ref_type == 'MA120':
                                    target_rate = exchange_rates[currency].get('ma120', 0)
                                    target_desc = f"120일 이평선({target_rate:,.2f}원)"
                                else:
                                    target_rate = float(alert['value'])
                                    target_desc = f"설정하신 {target_rate:,.2f}원"
                                    
                                if target_rate > 0:
                                    if alert['condition'] == 'ABOVE' and cur_rate >= target_rate:
                                        msg = f"💱 <b>[환율 알림]</b> {currency_name}\n현재 환율({cur_rate:,.2f}원)이 {target_desc} 이상으로 상승했습니다."
                                    elif alert['condition'] == 'BELOW' and cur_rate <= target_rate:
                                        msg = f"💱 <b>[환율 알림]</b> {currency_name}\n현재 환율({cur_rate:,.2f}원)이 {target_desc} 이하로 하락했습니다."
                            except Exception:
                                pass

                    if msg:
                        if send_telegram_notification(msg):
                            update_alert_triggered(alert['id'])

            # 다음 감시까지 대기 (설정값 사용)
            try:
                sleep_interval = int(config.get('interval', 3600))
            except:
                sleep_interval = 3600
            time.sleep(max(10, sleep_interval)) # 최소 10초 제한

        except Exception as e:
            # 대기 없이 재시도하면 외부 사이트를 연속 호출하게 되므로 반드시 쉬었다가 재시도
            print(f"❌ [워커 오류] {e}")
            time.sleep(60)

_HEDGE_RE = re.compile(r'\((?:[^()]*\s)?H\)')


def is_hedged_name(name):
    """종목명에 (H), (합성 H) 표기가 있으면 환헤지 상품으로 봅니다."""
    return bool(_HEDGE_RE.search(str(name or '')))


def calc_dollar_exposure(portfolio_status, settings_data, exchange_rates):
    """USD 자산의 평가금액 비율과 환율 민감도를 계산합니다.
    통화가 USD여도 환헤지(H) 상품은 환율 영향을 받지 않으므로 노출액에서 제외합니다."""
    items      = portfolio_status.get('통합', [])
    total_eval = sum(i['평가금액'] for i in items)
    if total_eval <= 0:
        return None
    usd_eval, hedged_eval = 0, 0
    for i in items:
        if settings_data.get(i['티커'], {}).get('currency', 'KRW') != 'USD':
            continue
        if is_hedged_name(i['종목명']):
            hedged_eval += i['평가금액']
        else:
            usd_eval += i['평가금액']
    usd_pct = round(usd_eval / total_eval * 100, 1)
    try:
        usd_rate = float(str(exchange_rates.get('USD', {}).get('value', '0')).replace(',', ''))
    except Exception:
        usd_rate = 0
    sensitivity = round(usd_eval * 0.01)  # 환율 1% 변동 시 평가액 영향
    return {
        'usd_pct':     usd_pct,
        'usd_eval':    round(usd_eval),
        'hedged_eval': round(hedged_eval),
        'total_eval':  round(total_eval),
        'sensitivity': sensitivity,
        'usd_rate':    usd_rate,
    }


def _history_steps(points):
    """연속한 두 스냅샷 사이의 (시각, 운용손익, 수익률 계수)를 계산합니다.
    구간 사이에 들어온 입출금(flow)은 손익에서 빼고, 수익률은 flow 직전 가치 기준으로 구해
    입금 규모·시점에 영향받지 않는 시간가중수익률(TWR)을 만듭니다."""
    steps = []
    for (_, ev0, dep0), (ts, ev1, dep1) in zip(points, points[1:]):
        flow   = dep1 - dep0
        pnl    = (ev1 - ev0) - flow
        factor = (ev1 - flow) / ev0 if ev0 > 0 else 1.0
        steps.append((ts, pnl, factor if factor > 0 else 1.0))
    return steps


def calc_period_pnl(points):
    """월별/연도별 운용 손익과 시간가중수익률을 계산합니다.
    각 기간의 기준점은 '직전 기간의 마지막 스냅샷'이므로 월말~월초 사이 변동도 빠짐없이 반영됩니다."""
    steps = _history_steps(points)
    if not steps:
        return {'monthly': [], 'yearly': []}

    def compute(fmt, limit=None):
        agg = {}
        for ts, pnl, factor in steps:
            a = agg.setdefault(ts.strftime(fmt), {'pnl': 0.0, 'factor': 1.0})
            a['pnl']    += pnl
            a['factor'] *= factor
        result = [{'period': k, 'pnl': round(a['pnl']), 'roi': round((a['factor'] - 1) * 100, 2)}
                  for k, a in sorted(agg.items())]
        return result[-limit:] if limit else result

    return {'monthly': compute('%Y-%m', limit=12), 'yearly': compute('%Y')}


def calc_today_pnl(points):
    """전 거래일 마지막 스냅샷 대비 오늘 손익(입출금 효과 제거)을 계산합니다."""
    today = datetime.now().date()
    steps = [s for s in _history_steps(points) if s[0].date() == today]
    if not steps:
        return None
    factor = 1.0
    for _, _, f in steps:
        factor *= f
    return {'pnl': round(sum(s[1] for s in steps)), 'roi': round((factor - 1) * 100, 2)}


def calc_risk_stats(points):
    """기록 시작 이후의 누적 TWR, 최대낙폭(MDD), 연환산 변동성을 계산합니다.
    입출금 효과를 제거한 TWR 지수의 평일 일별 종가를 사용합니다."""
    steps = _history_steps(points)
    if not steps:
        return None
    index, daily = 1.0, {points[0][0].date(): 1.0}
    for ts, _, factor in steps:
        index *= factor
        daily[ts.date()] = index
    series = [daily[d] for d in sorted(daily) if d.weekday() < 5]
    if len(series) < 2:
        return None

    peak, mdd = series[0], 0.0
    for v in series:
        peak = max(peak, v)
        mdd  = min(mdd, v / peak - 1)
    rets = [b / a - 1 for a, b in zip(series, series[1:]) if a > 0]
    vol  = None
    if len(rets) >= 20:
        mean = sum(rets) / len(rets)
        var  = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
        vol  = round(math.sqrt(var) * math.sqrt(252) * 100, 2)

    span_days = (points[-1][0] - points[0][0]).days
    twr_annual = None
    if span_days >= 365 and index > 0:
        twr_annual = round((index ** (365.25 / span_days) - 1) * 100, 2)
    return {
        'twr':        round((index - 1) * 100, 2),
        'twr_annual': twr_annual,
        'mdd':        round(mdd * 100, 2),
        'vol':        vol,
        'start':      points[0][0].strftime('%Y-%m-%d'),
        'days':       span_days,
    }


def _fetch_daily_closes(ticker, count):
    """네이버 차트 API에서 일별 종가 [(YYYYMMDD, close), ...] 를 가져옵니다."""
    try:
        url = f"https://fchart.stock.naver.com/sise.nhn?symbol={ticker}&timeframe=day&count={count}&requestType=0"
        res = http_session.get(url, headers={'Referer': 'https://finance.naver.com/'}, timeout=API_TIMEOUT)
        if res.status_code == 200:
            out = []
            for line in res.text.split('\n'):
                if '<item data=' in line:
                    parts = line.split('"')[1].split('|')
                    if len(parts) >= 5:
                        out.append((parts[0], float(parts[4])))
            return out
    except Exception as e:
        print(f'⚠️ [벤치마크 {ticker}] {e}')
    return []


def refresh_benchmarks(start_dt):
    """벤치마크 일별 종가를 12시간마다 갱신합니다 (백그라운드 스레드에서만 호출)."""
    now = datetime.now()
    if now - bench_cache['time'] < timedelta(hours=12):
        return
    count, ok = min(1500, (now - start_dt).days + 15), False
    for ticker in BENCHMARKS:
        series = _fetch_daily_closes(ticker, count)
        if series:
            bench_cache['data'][ticker] = series
            ok = True
    bench_cache['time'] = now if ok else now - timedelta(hours=11)


def calc_benchmark_returns(start_dt):
    """기록 시작일 종가 대비 벤치마크 수익률(분배금 제외, 가격 기준)을 반환합니다."""
    start, out = start_dt.strftime('%Y%m%d'), []
    for ticker, name in BENCHMARKS.items():
        series = bench_cache['data'].get(ticker) or []
        base   = next((c for d, c in series if d >= start), None)
        if base and series:
            out.append({'name': name, 'ret': round((series[-1][1] / base - 1) * 100, 2)})
    return out


def calc_contribution_status():
    """올해 납입액과 절세계좌 한도 소진 현황을 계산합니다 (원장의 '입금' 거래 기준)."""
    year = datetime.now().year
    dep_year, dep_total, first_year = {}, {}, {}
    for acc in ACCOUNTS:
        y_sum, t_sum, first = 0.0, 0.0, None
        for r in read_ledger(acc):
            ts = _parse_ts(r.get('timestamp'))
            if ts > datetime.min and (first is None or ts.year < first):
                first = ts.year
            if r.get('type') == 'DEPOSIT':
                amt = _to_float(r.get('cash_delta'))
                t_sum += amt
                if ts.year == year:
                    y_sum += amt
        dep_year[acc], dep_total[acc], first_year[acc] = y_sum, t_sum, first

    def pct(used, limit):
        return round(min(100.0, used / limit * 100), 1) if limit > 0 else 0

    isa_years = (year - first_year['ISA'] + 1) if first_year.get('ISA') else 1
    isa_limit = min(ISA_TOTAL_LIMIT, ISA_ANNUAL_LIMIT * isa_years)
    isa_used  = dep_total.get('ISA', 0)
    pension, irp = dep_year.get('연금저축', 0), dep_year.get('IRP', 0)
    deduct = min(TOTAL_DEDUCT_LIMIT, min(pension, PENSION_DEDUCT_LIMIT) + irp)
    return {
        'year': year,
        'isa': {'year': dep_year.get('ISA', 0), 'used': isa_used, 'limit': isa_limit,
                'remain': max(0, isa_limit - isa_used), 'pct': pct(isa_used, isa_limit),
                'years': isa_years},
        'pension': {'pension': pension, 'irp': irp, 'used': pension + irp,
                    'limit': PENSION_ANNUAL_LIMIT,
                    'remain': max(0, PENSION_ANNUAL_LIMIT - pension - irp),
                    'pct': pct(pension + irp, PENSION_ANNUAL_LIMIT)},
        'deduct': {'used': deduct, 'limit': TOTAL_DEDUCT_LIMIT,
                   'remain': max(0, TOTAL_DEDUCT_LIMIT - deduct),
                   'pct': pct(deduct, TOTAL_DEDUCT_LIMIT)},
    }


def get_rebalance_status(portfolio_status, warn_threshold=3.0, danger_threshold=5.0):
    """비중 오차 기반 리밸런싱 신호등 상태를 반환합니다."""
    items = [i for i in portfolio_status.get('통합', []) if i['티커'] != 'CASH']
    if not items:
        return None
    max_dev      = max((abs(i['비중오차(%p)']) for i in items), default=0)
    count_warn   = sum(1 for i in items if abs(i['비중오차(%p)']) >= warn_threshold)
    count_danger = sum(1 for i in items if abs(i['비중오차(%p)']) >= danger_threshold)
    level = 'danger' if count_danger > 0 else 'warning' if count_warn > 0 else 'good'
    return {
        'level':           level,
        'max_dev':         round(max_dev, 2),
        'count_warn':      count_warn,
        'count_danger':    count_danger,
        'total':           len(items),
        'warn_threshold':  warn_threshold,
        'danger_threshold': danger_threshold,
    }


def xirr_calc(cashflows):
    """
    XIRR: 입금 날짜를 반영한 연환산 내부수익률 (Newton-Raphson)
    cashflows: list of (datetime, float) — 입금은 음수, 평가액은 양수
    returns: 연환산 수익률(%) 또는 None
    """
    if len(cashflows) < 2:
        return None
    dates, amounts = zip(*cashflows)
    if not any(a < 0 for a in amounts) or not any(a > 0 for a in amounts):
        return None

    t0 = min(dates)
    years = [(d - t0).days / 365.25 for d in dates]

    def npv(r):
        return sum(a / (1 + r) ** t for a, t in zip(amounts, years))

    def d_npv(r):
        return -sum(t * a / (1 + r) ** (t + 1) for a, t in zip(amounts, years))

    for r0 in [0.1, 0.0, 0.5, -0.05]:
        r = r0
        try:
            for _ in range(200):
                f, df = npv(r), d_npv(r)
                if abs(df) < 1e-12:
                    break
                r_new = max(r - f / df, -0.9999)
                if abs(r_new - r) < 1e-7:
                    r = r_new
                    break
                r = r_new
            if -0.9999 < r < 100:
                return round(r * 100, 2)
        except Exception:
            continue
    return None


def get_portfolio_summary_stats(portfolio_status):
    """수익률·비중 오차 통계와 손익 구성(평가손익·실현손익·분배금·이자·수수료)을 계산합니다."""
    account_stats = {}
    for acc in ACCOUNTS:
        deposit, dividend, interest_other, flows = 0.0, 0.0, 0.0, []
        for r in read_ledger(acc):
            tx_type = r.get('type')
            amount  = _to_float(r.get('cash_delta'))
            if tx_type in ('DEPOSIT', 'WITHDRAWAL'):
                # cash_delta 부호가 방향을 담고 있음 (입금 +, 출금 -)
                deposit += amount
                ts = _parse_ts(r.get('timestamp'))
                if ts > datetime.min:
                    # 투자자 입장 현금흐름 (입금 지출→음수, 출금 회수→양수)
                    flows.append((ts.replace(hour=0, minute=0, second=0), -amount))
            elif tx_type == 'DIVIDEND':
                dividend += amount
            elif tx_type in ('INTEREST', 'OTHER'):
                interest_other += amount
        positions = compute_positions(acc)
        account_stats[acc] = {
            'deposit': deposit, 'dividend': dividend, 'interest_other': interest_other,
            'flows': flows,
            'realized': sum(p['realized'] for p in positions.values()),
            'fee':      sum(p['fee']      for p in positions.values()),
        }

    def total(key):
        return sum(account_stats[a][key] for a in ACCOUNTS)

    today         = datetime.now()
    summary_stats = {}
    for acc in ['통합'] + ACCOUNTS:
        status_list = portfolio_status.get(acc, [])
        if not status_list:
            continue
        get = total if acc == '통합' else (lambda key, a=acc: account_stats[a][key])

        acc_eval = int(sum(i['평가금액'] for i in status_list))
        turnover = round(sum(abs(i['비중오차(%p)']) for i in status_list) / 2, 2)
        deposit  = float(get('deposit'))
        roi      = round(((acc_eval / deposit) - 1) * 100, 2) if deposit > 0 else 0.0

        # XIRR: 입금 내역(음수) + 오늘 평가액(양수)을 합쳐 연환산 수익률 계산
        flows = ([f for a in ACCOUNTS for f in account_stats[a]['flows']] if acc == '통합'
                 else account_stats[acc]['flows'])
        xirr  = xirr_calc(flows + [(today, acc_eval)]) if flows else None

        summary_stats[acc] = {
            'deposit': deposit, 'eval': acc_eval,
            'roi': roi, 'turnover': turnover, 'xirr': xirr,
            'pnl':            round(acc_eval - deposit),
            'unrealized':     round(sum(i['손익금액'] for i in status_list)),
            'realized':       round(get('realized')),
            'dividend':       round(get('dividend')),
            'interest_other': round(get('interest_other')),
            'fee':            round(get('fee')),
        }

    return summary_stats


# ── 포트폴리오 현황 계산 ─────────────────────────────────────
def compute_positions(account):
    """원장을 시간순으로 한 번 재생하여 티커별 포지션을 계산합니다 (이동평균법).

    반환: {ticker: {qty, cost, realized, dividend, fee}}
      - cost     : 보유분의 매입원가 (수량×단가 합, 증권사 평단가와 맞도록 수수료 제외)
      - realized : 매도로 확정된 손익 (매도가 - 평단가) × 수량
      - dividend : 해당 티커로 받은 분배금
      - fee      : 매매 시 현금변동과 수량×단가의 차이 (수수료·세금)
    ticker='-' (MMF 등 현금성)는 제외합니다."""
    rows = sorted(read_ledger(account), key=lambda r: _parse_ts(r.get('timestamp', '')))
    positions = {}
    for r in rows:
        tx_type = r.get('type', '')
        if tx_type not in ('BUY', 'SELL', 'ADJUST', 'DIVIDEND'):
            continue
        ticker = str(r.get('ticker', '')).strip().upper()
        if not ticker or ticker in ('-', 'NAN', 'CASH'):
            continue
        p = positions.setdefault(ticker, {'qty': 0.0, 'cost': 0.0, 'realized': 0.0,
                                          'dividend': 0.0, 'fee': 0.0})
        tx_qty   = _to_float(r.get('quantity'))
        tx_price = _to_float(r.get('price'))
        cash     = _to_float(r.get('cash_delta'))

        if tx_type == 'DIVIDEND':
            p['dividend'] += cash
        elif tx_type == 'BUY':
            p['cost'] += tx_qty * tx_price
            p['qty']  += tx_qty
            p['fee']  += (-cash) - tx_qty * tx_price
        elif tx_type == 'SELL':
            p['fee'] += tx_qty * tx_price - cash
            if p['qty'] > 0:
                avg  = p['cost'] / p['qty']
                sold = min(tx_qty, p['qty'])
                p['realized'] += sold * (tx_price - avg)
                p['cost'] -= sold * avg
                p['qty']  -= sold
                if p['qty'] < 0.001:
                    p['qty'], p['cost'] = 0.0, 0.0
        elif tx_type == 'ADJUST':
            # 수량 보정: 현금 흐름 없이 보유수량만 맞춤. tx_qty 부호가 방향을 담음
            # (양수=추가, 음수=차감). tx_price는 평단가를 유지하도록 입력 시점에
            # 서버에서 미리 계산해 넣어두므로 BUY와 동일한 수식으로 처리해도 평단가가 그대로 유지됨.
            if tx_qty >= 0:
                p['cost'] += tx_qty * tx_price
                p['qty']  += tx_qty
            elif p['qty'] > 0:
                remove_qty = min(-tx_qty, p['qty'])
                p['cost'] -= remove_qty * (p['cost'] / p['qty'])
                p['qty']  -= remove_qty
                if p['qty'] < 0.001:
                    p['qty'], p['cost'] = 0.0, 0.0
    return positions


def merge_positions(position_list):
    """계좌별 포지션을 합산합니다. 계좌마다 따로 재생한 결과를 더하므로
    한 계좌의 매도가 다른 계좌의 보유수량과 상계되지 않습니다."""
    merged = {}
    for positions in position_list:
        for ticker, p in positions.items():
            m = merged.setdefault(ticker, dict.fromkeys(p, 0.0))
            for k, v in p.items():
                m[k] += v
    return merged


def compare_with_broker(account, balance):
    """원장과 한투 실제 잔고(kis_api.fetch_balance 결과)를 비교합니다. 원장은 고치지 않습니다.

    수량과 예수금만 일치 여부를 판정합니다. 평단가는 계좌 이전이나 계산 방식에 따라
    달라질 수 있어 참고용으로 보여주기만 합니다."""
    ledger = {t: p for t, p in compute_positions(account).items() if abs(p['qty']) >= 0.001}
    broker = {}
    for h in balance['holdings']:
        # 같은 종목이 여러 행으로 나뉘어 와도 합산
        b = broker.setdefault(h['ticker'], {'name': h['name'], 'qty': 0.0, 'cost': 0.0})
        b['qty']  += h['qty']
        b['cost'] += h['cost']
    info = get_all_ticker_info()

    rows = []
    for ticker in sorted(set(ledger) | set(broker)):
        l = ledger.get(ticker, {'qty': 0.0, 'cost': 0.0})
        b = broker.get(ticker, {'name': '', 'qty': 0.0, 'cost': 0.0})
        diff = b['qty'] - l['qty']
        rows.append({
            'ticker':     ticker,
            'name':       b['name'] or info.get(ticker, {}).get('name', ''),
            'ledger_qty': l['qty'],
            'broker_qty': b['qty'],
            'diff':       diff,
            'ledger_avg': l['cost'] / l['qty'] if l['qty'] else 0.0,
            'broker_avg': b['cost'] / b['qty'] if b['qty'] else 0.0,
            'matched':    abs(diff) < 0.001,
        })
    rows.sort(key=lambda r: r['matched'])   # 불일치를 위로

    ledger_cash = get_cash_balance(account)
    cash_diff   = balance['deposit_d2'] - ledger_cash
    cash_ok     = abs(cash_diff) < 1
    return {
        'rows':         rows,
        'ledger_cash':  ledger_cash,
        'broker_cash':  balance['deposit_d2'],
        'cash_diff':    cash_diff,
        'cash_matched': cash_ok,
        'matched':      cash_ok and all(r['matched'] for r in rows),
        'product':      balance['product'],
        'fetched_at':   balance['fetched_at'].strftime('%H:%M:%S'),
    }


def _avg_cost_for(account, ticker):
    """계좌 내 특정 티커의 현재 평단가를 반환합니다 (수량조정 거래의 단가 자동 계산용)."""
    p = compute_positions(account).get(str(ticker).strip().upper())
    return (p['cost'] / p['qty']) if p and p['qty'] > 0 else 0.0


def _build_status_rows(positions, settings_data, all_ticker_info, cash_balance, target_map):
    """포트폴리오 현황 행 리스트를 빌드합니다.

    positions  : compute_positions()/merge_positions() 결과
    target_map : {ticker: 목표비중(%)} — 계좌별 또는 통합 가중 평균 목표
    보유 중이거나 목표비중이 있는 종목을 모두 표시합니다 (미보유 목표 종목은 매수 안내용)."""
    held_tickers   = {t for t, p in positions.items() if p['qty'] >= 0.001}
    target_tickers = {t for t, w in target_map.items() if w > 0}

    grouped = []
    for ticker in held_tickers | target_tickers:
        if not ticker or ticker in ('-', 'NAN', 'nan', 'CASH'):
            continue
        target_w = target_map.get(ticker, 0)
        p        = positions.get(ticker) or {'qty': 0.0, 'cost': 0.0, 'realized': 0.0,
                                             'dividend': 0.0, 'fee': 0.0}
        qty, cost = p['qty'], p['cost']

        avg_price   = cost / qty if qty > 0 else 0
        live_price  = get_current_price(ticker)
        # 시세 조회에 실패하면 평단가로 대체하되(평가액 0 방지), 화면과 스냅샷에서 구분할 수 있게 표시
        price_error = live_price <= 0
        cur_price   = live_price or avg_price
        buy_amt     = round(qty * avg_price)
        eval_amt    = round(qty * cur_price)
        info        = settings_data.get(ticker) or all_ticker_info.get(ticker, {})

        grouped.append({
            '티커':        ticker,
            '종목명':      info.get('name') or all_ticker_info.get(ticker, {}).get('name', ticker),
            '자산군':      info.get('class') or all_ticker_info.get(ticker, {}).get('class') or '미분류',
            '목표비중(%)': target_w,
            '보유수량':    round(qty, 2),
            '평단가':      round(avg_price),
            '현재가':      cur_price,
            '시세오류':    price_error,
            'high52':      price_cache.get(ticker, {}).get('high52', 0),
            'low52':       price_cache.get(ticker, {}).get('low52', 0),
            'ma120':       price_cache.get(ticker, {}).get('ma120', 0),
            '매수금액':    buy_amt,
            '평가금액':    eval_amt,
            '손익금액':    eval_amt - buy_amt,
            '손익률(%)':   round(((cur_price / avg_price) - 1) * 100, 2) if avg_price > 0 else 0,
            '실현손익':    round(p['realized']),
            '분배금':      round(p['dividend']),
            '총손익':      round((eval_amt - buy_amt) + p['realized'] + p['dividend'] - p['fee']),
        })

    grouped.sort(key=lambda g: (-g['목표비중(%)'], -g['평가금액'], g['티커']))
    grouped.append({
        '티커': 'CASH', '종목명': '현금(예수금)', '자산군': '현금',
        '목표비중(%)': target_map.get('CASH', 0),
        '보유수량': round(cash_balance), '평단가': 1, '현재가': 1, '시세오류': False,
        'high52': 0, 'low52': 0, 'ma120': 0,
        '매수금액': round(cash_balance), '평가금액': round(cash_balance),
        '손익률(%)': 0.0, '손익금액': 0, '실현손익': 0, '분배금': 0, '총손익': 0,
    })

    total_val = sum(g['평가금액'] for g in grouped)
    for g in grouped:
        g['현재비중(%)']  = round(g['평가금액'] / total_val * 100, 2) if total_val > 0 else 0
        g['비중오차(%p)'] = round(g['현재비중(%)'] - g['목표비중(%)'], 2)
    return grouped


def get_portfolio_status(extra_tickers=None, force=False):
    """계좌별·통합 포트폴리오 현황을 계산합니다. force=True면 캐시를 무시하고 시세를 새로 받습니다."""
    # 1. 계좌별 설정 로드
    acc_settings    = {acc: get_portfolio_settings(acc) for acc in ACCOUNTS}
    all_ticker_info = get_all_ticker_info()   # 종목명·통화 등 공통 참조

    # 2. 계좌별 포지션 (원장 1회 재생)
    acc_positions = {acc: compute_positions(acc) for acc in ACCOUNTS}

    # 3. 계좌별 목표비중: '사용' 체크된 종목만 반영
    acc_targets = {acc: {t: (v['weight'] if v.get('is_active', True) else 0)
                         for t, v in acc_settings[acc].items()}
                   for acc in ACCOUNTS}

    # 4. 시세 조회 대상 티커 (보유 종목 + 목표 종목 + 알림 종목)
    all_unique = set()
    for acc in ACCOUNTS:
        all_unique |= {t for t, p in acc_positions[acc].items() if p['qty'] >= 0.001}
        all_unique |= {t for t, w in acc_targets[acc].items() if w > 0}
    if extra_tickers:
        all_unique |= set(extra_tickers)
    all_unique = {t for t in all_unique if t and t not in ('-', 'NAN', 'nan', 'CASH')}

    # 5. 병렬 시세 조회 (캐시가 유효하면 네트워크 호출 없음)
    if all_unique:
        with ThreadPoolExecutor(max_workers=10) as executor:
            list(executor.map(lambda t: get_current_price(t, force=force), all_unique))

    # 6. 계좌별 현금 잔고
    cash_by_acc = {acc: get_cash_balance(acc) for acc in ACCOUNTS}

    # 7. 계좌별 현황 (각 계좌 설정 기반)
    result = {}
    for acc in ACCOUNTS:
        result[acc] = _build_status_rows(acc_positions[acc], acc_settings[acc], all_ticker_info,
                                         cash_by_acc[acc], acc_targets[acc])

    # 8. 통합 목표비중 = 계좌별 평가액 가중 평균
    acc_totals = {acc: sum(i['평가금액'] for i in result[acc]) for acc in ACCOUNTS}
    total_val  = sum(acc_totals.values())
    combined_target_map = {}
    if total_val > 0:
        for ticker in {t for acc in ACCOUNTS for t in acc_targets[acc]}:
            weighted = sum(acc_totals[acc] * acc_targets[acc].get(ticker, 0) / 100 for acc in ACCOUNTS)
            combined_target_map[ticker] = round(weighted / total_val * 100, 2)

    # 9. 통합 현황
    result['통합'] = _build_status_rows(
        merge_positions(acc_positions.values()), all_ticker_info, all_ticker_info,
        sum(cash_by_acc.values()), combined_target_map)

    return result


def calc_class_allocation(rows):
    """자산군(주식·채권·원자재·현금 등) 단위로 목표·현재 비중을 집계합니다.
    같은 자산군의 ETF가 여러 개여도 자산배분 관점에서 한눈에 볼 수 있습니다."""
    total = sum(r['평가금액'] for r in rows)
    if total <= 0:
        return []
    agg = {}
    for r in rows:
        a = agg.setdefault(r.get('자산군') or '미분류', {'target': 0.0, 'eval': 0})
        a['target'] += r['목표비중(%)']
        a['eval']   += r['평가금액']
    out = []
    for cls, a in agg.items():
        current = round(a['eval'] / total * 100, 2)
        if a['eval'] <= 0 and a['target'] <= 0:
            continue
        out.append({'cls': cls, 'target': round(a['target'], 2), 'current': current,
                    'dev': round(current - a['target'], 2), 'eval': a['eval']})
    return sorted(out, key=lambda x: -x['eval'])


def calc_rebalance_plans(portfolio_status):
    """계좌별 리밸런싱 안을 두 가지로 계산합니다 (각 계좌의 목표비중 기준).

    buys   : 매도 없이 예수금만으로 부족한 종목을 채우는 안
    trades : 초과 종목을 팔고 부족 종목을 사서 목표비중에 맞추는 안
    절세계좌 간에는 자금을 옮길 수 없으므로 계좌 단위로 따로 계산합니다."""
    plans = {}
    for acc in ACCOUNTS:
        rows  = portfolio_status.get(acc, [])
        total = sum(r['평가금액'] for r in rows)
        cash_row    = next((r for r in rows if r['티커'] == 'CASH'), None)
        cash        = cash_row['평가금액'] if cash_row else 0
        cash_target = total * (cash_row['목표비중(%)'] if cash_row else 0) / 100

        cands = []
        for r in rows:
            if r['티커'] == 'CASH' or r['현재가'] <= 0 or r.get('시세오류'):
                continue
            cands.append({'ticker': r['티커'], 'name': r['종목명'], 'price': r['현재가'],
                          'eval': r['평가금액'], 'held': int(r['보유수량']),
                          'target': r['목표비중(%)'],
                          'gap': total * r['목표비중(%)'] / 100 - r['평가금액']})
        under = sorted((c for c in cands if c['gap'] > 0), key=lambda c: -c['gap'])
        over  = [c for c in cands if c['gap'] < 0]

        def allocate(avail):
            """가용 현금을 부족분 비율대로 나눠 사고, 남는 돈은 부족분이 큰 종목부터 1주씩 더 삽니다."""
            qty     = {c['ticker']: 0 for c in under}
            gap_sum = sum(c['gap'] for c in under)
            if avail <= 0 or gap_sum <= 0:
                return qty, 0
            scale = min(1.0, avail / gap_sum)
            spent = 0
            for c in under:
                qty[c['ticker']] = int(c['gap'] * scale // c['price'])
                spent += qty[c['ticker']] * c['price']
            while True:
                left, best, best_gap = avail - spent, None, 0
                for c in under:
                    remain = c['gap'] - qty[c['ticker']] * c['price']
                    # 1주를 더 사도 목표를 반 주 이상 넘기지 않는 종목만 후보
                    if c['price'] <= left and remain >= c['price'] * 0.5 and remain > best_gap:
                        best, best_gap = c, remain
                if not best:
                    break
                qty[best['ticker']] += 1
                spent += best['price']
            return qty, spent

        def line(c, side, qty):
            amt   = qty * c['price']
            after = c['eval'] + (amt if side == 'BUY' else -amt)
            return {'ticker': c['ticker'], 'name': c['name'], 'price': c['price'], 'side': side,
                    'qty': qty, 'amt': amt, 'target': c['target'],
                    'after_pct': round(after / total * 100, 2) if total > 0 else 0}

        # 1) 예수금 매수안
        buy_qty, buy_total = allocate(max(0, cash - cash_target))
        buys = [line(c, 'BUY', buy_qty[c['ticker']]) for c in under if buy_qty[c['ticker']] > 0]

        # 2) 전체 리밸런싱안 (매도 포함)
        sells = []
        for c in over:
            q = min(c['held'], int(-c['gap'] // c['price']))
            if q > 0:
                sells.append(line(c, 'SELL', q))
        sell_total = sum(s['amt'] for s in sells)
        full_qty, full_buy = allocate(max(0, cash - cash_target + sell_total))
        trades = sells + [line(c, 'BUY', full_qty[c['ticker']]) for c in under if full_qty[c['ticker']] > 0]

        # 위험자산 비중 (자산군 기준 추정): 채권·현금성·예수금 외에는 위험자산으로 봄
        risky_eval   = sum(r['평가금액'] for r in rows if r.get('자산군') not in SAFE_CLASSES)
        risky_target = sum(r['목표비중(%)'] for r in rows if r.get('자산군') not in SAFE_CLASSES)
        plans[acc] = {
            'cash': cash, 'total': total,
            'buys': buys, 'buy_total': buy_total,
            'trades': trades, 'sell_total': sell_total, 'full_buy': full_buy,
            'cash_after': cash + sell_total - full_buy,
            'risky_pct':    round(risky_eval / total * 100, 1) if total > 0 else 0,
            'risky_target': round(risky_target, 1),
            'risky_limit':  IRP_RISKY_LIMIT if acc == 'IRP' else None,
        }
    return plans


# ── 라우트 ───────────────────────────────────────────────────
@app.before_request
def require_login():
    """로그인이 필요한 페이지에 대한 접근 제어"""
    allowed_routes = ['login', 'static', 'favicon']
    if request.endpoint not in allowed_routes and not session.get('logged_in'):
        return redirect(url_for('login'))

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        password = request.form.get('password')
        if check_password_hash(ADMIN_PASSWORD_HASH, password):
            session['logged_in'] = True
            session.permanent = True # 브라우저 종료 시 세션 유지 여부 (필요에 따라 설정)
            return redirect(url_for('index'))
        else:
            flash('비밀번호가 일치하지 않습니다.')
    return render_template('login.html')

@app.route('/logout')
def logout():
    session.pop('logged_in', None)
    return redirect(url_for('login'))

@app.route('/favicon.ico')
def favicon():
    # 브라우저의 아이콘 요청에 대해 '내용 없음(204)' 응답을 보내 로그 노출 방지
    return '', 204

@app.route('/', methods=['GET'])
def index():
    settings_data    = get_all_ticker_info()   # 종목 전체 통합 정보 (이름·통화 등)
    telegram_config  = get_telegram_config()
    alerts           = get_alert_settings()

    # 원장 데이터: 계좌별, 최신순
    ledger_data = {}
    for acc in ACCOUNTS:
        rows    = read_ledger(acc)
        n       = len(rows)
        display = []
        for i, r in enumerate(reversed(rows)):
            ticker = r.get('ticker', '-')
            name   = settings_data.get(ticker, {}).get('name', '') if ticker != '-' else ''
            ts     = _parse_ts(r.get('timestamp'))
            raw_ts = ts.strftime('%Y-%m-%d %H:%M') if ts > datetime.min else str(r.get('timestamp', ''))[:16]
            # 수수료·세금 = 현금변동과 (수량×단가)의 차이. 수정 시 그대로 유지되도록 폼에 채워 줍니다.
            gross = _to_float(r.get('quantity')) * _to_float(r.get('price'))
            cash  = _to_float(r.get('cash_delta'))
            fee   = (-cash - gross) if r.get('type') == 'BUY' else (gross - cash) if r.get('type') == 'SELL' else 0
            display.append({
                'row_idx':      n - 1 - i,
                'is_last':      (i == 0),
                'timestamp':    raw_ts,
                'dt_local':     raw_ts.replace(' ', 'T'),
                'type':         r.get('type', ''),
                'type_ko':      TYPE_KO.get(r.get('type', ''), r.get('type', '')),
                'ticker':       ticker,
                'name':         name or r.get('note', ''),
                'note':         r.get('note', ''),
                'quantity':     r.get('quantity', ''),
                'price':        r.get('price', ''),
                'cash_delta':   r.get('cash_delta', ''),
                'balance_after': r.get('balance_after', ''),
                'fee':          round(fee),
                'expect':       _row_signature(r),
            })
        ledger_data[acc] = display

    # 계좌별 설정 행 (설정 탭 테이블용)
    settings_rows_by_account = {acc: read_settings_rows(acc) for acc in ACCOUNTS}
    # 거래 입력 드롭다운용: 전체 계좌 설정 중복 제거 합집합
    seen_drop = set()
    all_settings_rows = []
    for acc in ACCOUNTS:
        for idx, row in settings_rows_by_account[acc]:
            if row[0] not in seen_drop:
                all_settings_rows.append((idx, row))
                seen_drop.add(row[0])
    
    # 알림 대상 종목들도 시세 조회 대상에 포함하여 52주 데이터 등을 확보
    alert_tickers = [a['ticker'] for a in alerts if a.get('type') == 'PRICE']
    portfolio_status = get_portfolio_status(extra_tickers=alert_tickers)
    
    exchange_data    = get_exchange_rates()

    # ── 정보 갱신 시간 계산 ──
    update_times = [v['time'] for v in price_cache.values() if isinstance(v, dict) and 'time' in v]
    last_updated_dt = max(update_times) if update_times else None
    
    # UI 상단의 '다음 갱신' 표시는 백그라운드 시세 갱신 주기를 따릅니다.
    ui_interval = PRICE_REFRESH_SEC if is_market_hours() else OFF_REFRESH_SEC
        
    last_updated_str = last_updated_dt.strftime('%H:%M:%S') if last_updated_dt else "-"
    next_update_str = (last_updated_dt + timedelta(seconds=ui_interval)).strftime('%H:%M:%S') if last_updated_dt else "즉시"

    # 알림 목록에 표시할 목표 가격 계산
    for alert in alerts:
        if alert.get('type') == 'PRICE':
            ticker = alert.get('ticker')
            ref_val = 0
            if alert.get('ref_type') == 'AVG':
                item = next((i for i in portfolio_status.get('통합', []) if i['티커'] == ticker), None)
                ref_val = item['평단가'] if item else 0
            elif alert.get('ref_type') == 'LAST':
                ref_val = get_last_purchase_price(ticker)
            elif alert.get('ref_type') == 'LAST_SELL':
                ref_val = get_last_sale_price(ticker)
            elif alert.get('ref_type') == 'HIGH52':
                ref_val = price_cache.get(ticker, {}).get('high52', 0)
            elif alert.get('ref_type') == 'LOW52':
                ref_val = price_cache.get(ticker, {}).get('low52', 0)
            elif alert.get('ref_type') == 'MA120':
                ref_val = price_cache.get(ticker, {}).get('ma120', 0)
            elif alert.get('ref_type') == 'SESSION_HIGH':
                ref_val = price_cache.get(ticker, {}).get('session_high', 0)
            elif alert.get('ref_type') == 'ROI':
                item = next((i for i in portfolio_status.get('통합', []) if i['티커'] == ticker), None)
                ref_val = item['평단가'] if item else 0
            elif alert.get('ref_type') == 'FIXED':
                # 지정 금액: 별도 기준가 없이 입력값 자체가 목표가
                try:
                    alert['target_price'] = float(alert.get('value', 0))
                except (TypeError, ValueError):
                    pass

            if ref_val > 0:
                try:
                    # 기준가 저장 (화면 표시용)
                    alert['ref_price'] = ref_val
                    val_f = float(alert.get('value', 0))
                    if alert.get('ref_type') == 'ROI':
                        alert['target_price'] = ref_val * (1 + val_f / 100)
                    else:
                        if alert.get('condition') == 'UP_PCT':
                            alert['target_price'] = ref_val * (1 + val_f / 100)
                        elif alert.get('condition') == 'DOWN_PCT':
                            alert['target_price'] = ref_val * (1 - val_f / 100)
                except: pass
        elif alert.get('type') == 'EXCHANGE' and alert.get('ref_type') == 'MA120':
            currency = alert.get('ticker')
            if currency in exchange_data:
                alert['ref_price'] = exchange_data[currency].get('ma120', 0)


    cash_balances    = {acc: get_cash_balance(acc) for acc in ACCOUNTS}
    cash_balances['통합'] = sum(cash_balances.values())
    summary_stats    = get_portfolio_summary_stats(portfolio_status)
    total_s          = summary_stats.get('통합', {})

    # 시세 조회에 실패해 평단가로 대체된 종목 (화면 경고용)
    price_errors = [i['종목명'] for i in portfolio_status.get('통합', []) if i.get('시세오류')]

    # ── 히스토리: 저장은 백그라운드 워커가 담당하고, 여기서는 현재 값을 임시로 덧붙여 계산만 합니다 ──
    points = get_history_points()
    if total_s.get('eval', 0) > 0 and not price_errors:
        points.append((datetime.now(), int(total_s['eval']), int(total_s.get('deposit', 0))))
    history = history_for_chart(points)

    # ── 인사이트 카드 계산 ──
    dollar_exposure  = calc_dollar_exposure(portfolio_status, settings_data, exchange_data)
    period_pnl       = calc_period_pnl(points)
    today_pnl        = calc_today_pnl(points)
    risk_stats       = calc_risk_stats(points)
    benchmarks       = calc_benchmark_returns(points[0][0]) if points else []
    contribution     = calc_contribution_status()
    warn_th, danger_th = get_thresholds(telegram_config)
    rebalance_status = get_rebalance_status(portfolio_status, warn_th, danger_th)

    # ── 자산군별 배분 / 리밸런싱 안 (계좌별 목표 기준) ──
    class_alloc          = {acc: calc_class_allocation(portfolio_status.get(acc, []))
                            for acc in ['통합'] + ACCOUNTS}
    rebalance_by_account = calc_rebalance_plans(portfolio_status)
    total_buy_amt_all    = sum(p['buy_total'] for p in rebalance_by_account.values())

    # 계좌별 목표비중 합계 (사용 체크된 종목만) — 100%가 아니면 설정 탭에서 경고
    weight_sums = {}
    for acc in ACCOUNTS:
        weight_sums[acc] = round(sum(v['weight'] for v in get_portfolio_settings(acc).values()
                                     if v.get('is_active', True)), 2)

    return render_template('index.html',
                           ledger_data=ledger_data,
                           all_settings_rows=all_settings_rows,
                           settings_rows_by_account=settings_rows_by_account,
                           settings_data=settings_data,
                           status=portfolio_status,
                           summary_stats=summary_stats,
                           cash_balances=cash_balances,
                           exchange=exchange_data,
                           telegram_config=telegram_config,
                           alerts=alerts,
                           rebalance_by_account=rebalance_by_account,
                           total_buy_amt=total_buy_amt_all,
                           last_updated=last_updated_str,
                           next_update=next_update_str,
                           history=history,
                           dollar_exposure=dollar_exposure,
                           period_pnl=period_pnl,
                           today_pnl=today_pnl,
                           risk_stats=risk_stats,
                           benchmarks=benchmarks,
                           contribution=contribution,
                           class_alloc=class_alloc,
                           weight_sums=weight_sums,
                           price_errors=price_errors,
                           rebalance_status=rebalance_status,
                           accounts=ACCOUNTS,
                           type_ko=TYPE_KO)


@app.route('/reconcile')
def reconcile():
    """원장과 한투 실제 잔고 비교. 열 때마다 한투 API를 호출합니다 (조회 전용)."""
    balances, errors = kis_api.fetch_all()
    return render_template('reconcile.html',
                           accounts=ACCOUNTS,
                           results={acc: compare_with_broker(acc, b) for acc, b in balances.items()},
                           errors=errors)


def _parse_tx_fields(form, settings_data):
    """거래 입력/수정 폼에서 공통 필드를 파싱합니다."""
    tx_type = form.get('tx_type', '').strip()
    ticker  = form.get('ticker', '').strip() or '-'

    quantity    = _to_float(form.get('quantity', '0'))
    price       = _to_float(form.get('price', '0'))
    cash_amount = _to_float(form.get('cash_amount', '0'))
    fee         = _to_float(form.get('fee', '0'))    # 매매 수수료·세금 (없으면 0)

    # 거래 유형별 현금 변동 계산
    if tx_type == 'BUY':
        cash_delta = -round(quantity * price + fee)
    elif tx_type == 'SELL':
        cash_delta = round(quantity * price - fee)
    elif tx_type == 'DIVIDEND':
        # 분배금: 티커 유지, 수량/단가 없음, 금액만
        quantity   = 0
        price      = 0
        cash_delta = round(cash_amount)
    elif tx_type == 'WITHDRAWAL':
        # 출금: 입력한 금액의 부호와 무관하게 항상 현금 유출로 기록
        ticker     = '-'
        quantity   = 0
        price      = 0
        cash_delta = -abs(round(cash_amount))
    elif tx_type == 'ADJUST':
        # 수량조정: 실제 매매가 아니므로 현금 흐름 없음. 단가는 평단가를 유지하도록
        # add_tx/edit_tx 라우트에서 실제 값으로 덮어쓴다 (여기선 계좌 정보가 없어 계산 불가).
        price      = 0
        cash_delta = 0
    else:
        # DEPOSIT / INTEREST / OTHER: 티커 없음
        ticker     = '-'
        quantity   = 0
        price      = 0
        cash_delta = round(cash_amount)

    note = form.get('note', '').strip()
    if not note and ticker != '-':
        note = settings_data.get(ticker, {}).get('name', ticker)

    return tx_type, ticker, quantity, price, cash_delta, note


def _parse_form_datetime(value):
    """<input type=datetime-local> 값('YYYY-MM-DDTHH:MM')을 저장 형식으로 변환합니다.
    비어있거나 형식이 잘못되면 현재 시각을 사용합니다."""
    value = (value or '').strip()
    if value:
        try:
            return datetime.strptime(value[:16], '%Y-%m-%dT%H:%M').strftime('%Y-%m-%d %H:%M:%S')
        except ValueError:
            pass
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


@app.route('/add_tx/<account>', methods=['POST'])
def add_tx(account):
    if account not in ACCOUNTS:
        return redirect(url_for('index'))

    settings_data = get_all_ticker_info()
    tx_type, ticker, quantity, price, cash_delta, note = _parse_tx_fields(request.form, settings_data)
    timestamp = _parse_form_datetime(request.form.get('tx_datetime', ''))

    if tx_type == 'ADJUST' and ticker != '-':
        price = _avg_cost_for(account, ticker)

    if tx_type:
        append_ledger_row(account, tx_type, ticker,
                          quantity, price, cash_delta, note, timestamp)

        # 알림 전송
        msg = (f"<b>[거래 발생: {account}]</b>\n"
               f"일시: {timestamp}\n"
               f"유형: {TYPE_KO.get(tx_type, tx_type)}\n"
               f"종목: {note} ({ticker if ticker != '-' else '현금'})\n"
               f"금액/수량: {cash_delta:+,}원 / {quantity}")
        send_telegram_notification(msg)

    tab = {'ISA': 'ISA', 'IRP': 'IRP', '연금저축': 'pension'}.get(account, 'status')
    return redirect(url_for('index') + f'?tab={tab}')


STALE_MSG = '거래 내역이 화면을 연 뒤에 변경되었습니다. 최신 내역을 확인한 후 다시 시도해주세요.'


@app.route('/edit_tx/<account>/<int:row_idx>', methods=['POST'])
def edit_tx(account, row_idx):
    if account not in ACCOUNTS:
        return redirect(url_for('index'))
    tab = {'ISA': 'ISA', 'IRP': 'IRP', '연금저축': 'pension'}.get(account, 'status')

    # 행 번호만으로 수정하면 그 사이 원장이 바뀌었을 때 엉뚱한 행을 덮어쓰므로 내용까지 대조
    if not _row_matches(account, row_idx, request.form.get('expect', '')):
        flash(STALE_MSG, 'error')
        return redirect(url_for('index') + f'?tab={tab}')

    settings_data = get_all_ticker_info()
    tx_type, ticker, quantity, price, cash_delta, note = _parse_tx_fields(request.form, settings_data)
    timestamp = _parse_form_datetime(request.form.get('tx_datetime', ''))

    if tx_type == 'ADJUST' and ticker != '-':
        price = _avg_cost_for(account, ticker)

    if tx_type:
        update_ledger_row(account, row_idx, tx_type, ticker,
                          quantity, price, cash_delta, note, timestamp)

    return redirect(url_for('index') + f'?tab={tab}')


@app.route('/delete_row/<account>/<int:row_idx>', methods=['POST'])
def delete_row(account, row_idx):
    tab = {'ISA': 'ISA', 'IRP': 'IRP', '연금저축': 'pension'}.get(account, 'status')
    if account in ACCOUNTS:
        if _row_matches(account, row_idx, request.form.get('expect', '')):
            delete_ledger_row(account, row_idx)
        else:
            flash(STALE_MSG, 'error')
    return redirect(url_for('index') + f'?tab={tab}')


@app.route('/add_setting/<account>', methods=['POST'])
def add_setting(account):
    if account not in ACCOUNTS:
        return redirect(url_for('index') + '?tab=settings')
    ticker   = request.form.get('set_ticker',   '').strip()
    name     = request.form.get('set_name',     '').strip()
    cls      = request.form.get('set_class',    '').strip()
    show     = request.form.get('set_show',    'Y').strip()
    currency = request.form.get('set_currency', 'KRW').strip()
    try:
        weight = float(request.form.get('set_weight', '0'))
    except ValueError:
        weight = 0.0
    if ticker and name:
        path = SETTINGS_FILES[account]
        write_header = not os.path.exists(path)
        with open(path, 'a', encoding='utf-8', newline='') as f:
            w = csv.writer(f, delimiter='\t')
            if write_header:
                w.writerow(['티커', '종목명', '자산군', '목표비중', '활성화', '통화'])
            w.writerow([ticker, name, cls, weight, show, currency])
    return redirect(url_for('index') + '?tab=settings')


@app.route('/delete_setting/<account>/<int:row_idx>', methods=['POST'])
def delete_setting(account, row_idx):
    if account in ACCOUNTS:
        delete_setting_row(account, row_idx)
    return redirect(url_for('index') + '?tab=settings')


@app.route('/update_all_settings/<account>', methods=['POST'])
def update_all_settings(account):
    """계좌별 설정 탭에서 체크박스 및 비중 변경 사항을 일괄 저장합니다."""
    if account not in ACCOUNTS:
        return redirect(url_for('index') + '?tab=settings')
    tickers    = request.form.getlist('ticker')
    names      = request.form.getlist('name')
    classes    = request.form.getlist('class')
    weights    = request.form.getlist('weight')
    actives    = request.form.getlist('active')
    currencies = request.form.getlist('currency')

    path = SETTINGS_FILES[account]
    out  = [['티커', '종목명', '자산군', '목표비중', '활성화', '통화']]
    for i in range(len(tickers)):
        t         = tickers[i]
        is_active = 'Y' if t in actives else 'N'
        currency  = currencies[i] if i < len(currencies) else 'KRW'
        out.append([t, names[i], classes[i], weights[i], is_active, currency])
    _atomic_write_rows(path, out, backup=True)

    return redirect(url_for('index') + '?tab=settings')

@app.route('/update_telegram', methods=['POST'])
def update_telegram():
    config = get_telegram_config()
    token = request.form.get('token', '').strip()
    chat_id = request.form.get('chat_id', '').strip()
    # interval과 enabled는 기존 설정을 유지
    save_telegram_config(token, chat_id, config['enabled'], config['interval'])
    return redirect(url_for('index') + '?tab=bot')

@app.route('/update_global_config', methods=['POST'])
def update_global_config():
    """시스템 전반의 감시 및 캐시 주기를 업데이트합니다."""
    interval        = request.form.get('interval',        '3600').strip()
    warn_threshold  = request.form.get('warn_threshold',  '3').strip()
    danger_threshold = request.form.get('danger_threshold', '5').strip()
    config = get_telegram_config()
    save_telegram_config(config['token'], config['chat_id'], config['enabled'],
                         interval, warn_threshold, danger_threshold)
    flash("설정이 저장되었습니다.")
    return redirect(url_for('index') + '?tab=settings')

@app.route('/add_alert', methods=['POST'])
def add_alert():
    val = request.form.get('value', '').strip()
    alert_data = {
        'type':      request.form.get('alert_type'),
        'ticker':    request.form.get('ticker', ''),
        'ref_type':  request.form.get('ref_type'),
        'condition': request.form.get('condition'),
        'value':     val if val else '0'
    }
    save_alert_setting(alert_data)
    return redirect(url_for('index') + '?tab=bot')

@app.route('/delete_alert/<alert_id>', methods=['POST'])
def delete_alert(alert_id):
    delete_alert_setting(alert_id)
    return redirect(url_for('index') + '?tab=bot')

@app.route('/test_telegram', methods=['POST'])
def test_telegram():
    send_telegram_notification("🔔 포트폴리오 관리 시스템 테스트 메시지입니다.")
    return redirect(url_for('index') + '?tab=bot')

@app.route('/check_rebalancing', methods=['POST'])
def check_rebalancing():
    """비중 오차가 설정한 주의 임계값 이상인 종목이 있다면 알림을 보냅니다."""
    warn_th, _ = get_thresholds()
    status = get_portfolio_status()
    total_status = status.get('통합', [])
    alerts = []
    for item in total_status:
        if abs(item.get('비중오차(%p)', 0)) >= warn_th:
            direction = "초과" if item['비중오차(%p)'] > 0 else "미달"
            alerts.append(f"- {item['종목명']}: {item['비중오차(%p)']} %p ({direction})")

    if alerts:
        msg = f"<b>⚠️ 리밸런싱 필요 알림 (오차 {warn_th:g}%p 이상)</b>\n\n" + "\n".join(alerts)
        send_telegram_notification(msg)
    else:
        send_telegram_notification(f"✅ 현재 모든 종목의 비중 오차가 {warn_th:g}%p 이내입니다.")
    return redirect(url_for('index') + '?tab=bot')

@app.route('/refresh_prices', methods=['POST'])
def refresh_prices():
    price_cache.clear()
    print('🔄 현재가 및 환율 강제 갱신 (캐시 초기화)')
    return redirect(url_for('index'))


# 백그라운드 워커 시작 (Gunicorn 등 WSGI 서버 환경에서도 스레드가 시작되도록 메인 블록 밖에 둠)
# ETF_DISABLE_WORKERS=1 이면 시작하지 않습니다 (테스트·점검용).
if os.getenv('ETF_DISABLE_WORKERS') != '1':
    threading.Thread(target=background_price_refresher, daemon=True).start()
    threading.Thread(target=background_alert_worker, daemon=True).start()

if __name__ == '__main__':
    # 운영 환경 설정
    # os.getenv의 두 번째 인자는 키가 아예 없을 때만 작동하므로, 빈 문자열 체크를 추가합니다.
    host = os.getenv('FLASK_HOST') or '0.0.0.0'
    port_env = os.getenv('FLASK_PORT')
    port = int(port_env) if port_env and port_env.isdigit() else 5000
    debug_mode = (os.getenv('FLASK_DEBUG') or 'False').lower() in ['true', '1', 't']
    
    print(f"🚀 서버를 시작합니다: http://{host}:{port} (Debug: {debug_mode})")
    app.run(host=host, port=port, debug=debug_mode)
