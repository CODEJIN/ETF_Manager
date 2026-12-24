"""한국투자증권 Open API 조회 전용 모듈.

계좌 잔고(보유종목)와 예수금만 읽습니다. 주문 기능은 없으며, _READ_TRS 에 등록된
조회 TR 외에는 호출할 수 없습니다.

.env 설정 (연동할 계좌만 적으면 됩니다)
    KIS_APP_KEY / KIS_APP_SECRET            모든 계좌에 공통으로 쓸 앱키
    KIS_ISA_ACCOUNT=12345678-01             계좌번호 8자리-상품코드 2자리
    KIS_PENSION_ACCOUNT=12345678-22
    KIS_IRP_ACCOUNT=12345678-29
    KIS_ISA_APP_KEY / KIS_ISA_APP_SECRET    계좌별 앱키가 따로 있을 때만 (PENSION, IRP 동일)
    KIS_TOKEN_FILE                          토큰 저장 위치 (기본: 이 파일 옆 .kis_token.json)

연결 확인:  python kis_api.py [ISA|IRP|연금저축 ...]
"""
import hashlib
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta

import requests

BASE_URL = 'https://openapi.koreainvestment.com:9443'
ACCOUNT_ENV = {'ISA': 'ISA', 'IRP': 'IRP', '연금저축': 'PENSION'}

PRODUCT_IRP = '29'
PRODUCT_DC  = '55'   # DC 가입자계좌: 한국투자증권이 Open API를 지원하지 않음

TIMEOUT       = 10      # 요청 타임아웃(초)
MIN_INTERVAL  = 0.15    # 같은 앱키의 호출 간격(초)
MAX_RETRIES   = 3       # 호출 한도 초과 시 재시도 횟수
MAX_PAGES     = 20      # 연속조회 최대 페이지
TOKEN_MARGIN  = timedelta(minutes=10)   # 만료 전 미리 재발급하는 여유
TOKEN_BACKOFF = 60      # 토큰 발급 실패 후 재시도까지 대기(초). 발급은 1분당 1회 제한

ERR_RATE_LIMIT = 'EGW00201'                    # 초당 거래건수 초과
ERR_TOKEN      = {'EGW00121', 'EGW00123'}      # 유효하지 않은/만료된 토큰

# 호출을 허용하는 조회 TR: 이름 → (경로, TR ID)
_READ_TRS = {
    'balance':     ('/uapi/domestic-stock/v1/trading/inquire-balance', 'TTTC8434R'),
    'irp_balance': ('/uapi/domestic-stock/v1/trading/pension/inquire-balance', 'TTTC2208R'),
}


class KisError(Exception):
    """한투 API 호출 실패. 계좌번호·앱키는 메시지에 담지 않습니다."""

    def __init__(self, message, code=''):
        super().__init__(f'[{code}] {message}' if code else message)
        self.code = code


class KisConfigError(KisError):
    """설정이 없거나 잘못됨."""


class KisUnsupportedAccount(KisError):
    """API가 지원하지 않는 계좌 (DC 등)."""


# ── 토큰 저장 ────────────────────────────────────────────────
_token_file_lock = threading.Lock()


def _token_path():
    return (os.getenv('KIS_TOKEN_FILE')
            or os.path.join(os.path.dirname(os.path.abspath(__file__)), '.kis_token.json'))


def _read_tokens():
    try:
        with open(_token_path(), encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_token(key_id, token, expires):
    """본인만 읽을 수 있는 권한(0600)으로 저장합니다. 실패해도 조회는 계속합니다."""
    path = _token_path()
    tmp  = f'{path}.{os.getpid()}.tmp'
    with _token_file_lock:
        tokens = _read_tokens()
        tokens[key_id] = {'token': token, 'expires': expires.strftime('%Y-%m-%d %H:%M:%S')}
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(tokens, f)
            os.replace(tmp, path)
        except OSError as e:
            print(f'⚠️ [KIS] 토큰 저장 실패: {e.strerror}')


# ── API 클라이언트 ───────────────────────────────────────────
class KisClient:
    """앱키 하나에 대응하는 클라이언트. 토큰과 호출 간격을 관리합니다."""

    def __init__(self, app_key, app_secret, session=None):
        self._app_key    = app_key
        self._app_secret = app_secret
        self._session    = session or requests.Session()
        # 토큰 파일에 앱키 원문을 남기지 않도록 해시로 구분
        self._key_id     = hashlib.sha256(app_key.encode()).hexdigest()[:16]
        self._lock       = threading.RLock()
        self._token      = None
        self._expires    = datetime.min
        self._last_call  = 0.0
        self._token_fail = None   # 마지막 토큰 발급 실패 시각(monotonic)

    def _send(self, method, path, **kwargs):
        """요청을 보내고 (응답 헤더, JSON 본문)을 돌려줍니다."""
        wait = self._last_call + MIN_INTERVAL - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        try:
            res = self._session.request(method, BASE_URL + path, timeout=TIMEOUT, **kwargs)
        except requests.RequestException as e:
            # 원본 예외에는 계좌번호가 든 URL이 있으므로 종류만 남김
            raise KisError(f'네트워크 오류 ({type(e).__name__})') from None
        finally:
            self._last_call = time.monotonic()
        try:
            body = res.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise KisError(f'응답을 해석할 수 없습니다 (HTTP {res.status_code})')
        return res.headers, body, res.status_code

    def _get_token(self):
        now = datetime.now()
        if self._token and now < self._expires - TOKEN_MARGIN:
            return self._token

        saved = _read_tokens().get(self._key_id) or {}
        try:
            expires = datetime.strptime(saved['expires'], '%Y-%m-%d %H:%M:%S')
            if now < expires - TOKEN_MARGIN:
                self._token, self._expires = saved['token'], expires
                return self._token
        except (KeyError, TypeError, ValueError):
            pass

        if self._token_fail is not None and time.monotonic() - self._token_fail < TOKEN_BACKOFF:
            raise KisError('토큰 발급에 실패해 잠시 대기 중입니다. 1분 뒤 다시 시도하세요.')
        try:
            _, body, status = self._send('POST', '/oauth2/tokenP', json={
                'grant_type': 'client_credentials',
                'appkey':     self._app_key,
                'appsecret':  self._app_secret,
            })
            token = body.get('access_token')
            if not token:
                raise KisError(f"토큰 발급 실패: {body.get('error_description') or f'HTTP {status}'}",
                               body.get('error_code', ''))
        except KisError:
            self._token_fail = time.monotonic()
            raise
        try:
            expires = datetime.strptime(body['access_token_token_expired'], '%Y-%m-%d %H:%M:%S')
        except (KeyError, TypeError, ValueError):
            expires = now + timedelta(hours=23)
        self._token, self._expires, self._token_fail = token, expires, None
        _save_token(self._key_id, token, expires)
        return token

    def _drop_token(self):
        self._token = None
        _save_token(self._key_id, '', datetime(2000, 1, 1))

    def _get(self, name, params, tr_cont=''):
        path, tr_id = _READ_TRS[name]
        token_retried = False
        attempt = 0
        while True:
            headers, body, status = self._send('GET', path, params=params, headers={
                'authorization': f'Bearer {self._get_token()}',
                'appkey':        self._app_key,
                'appsecret':     self._app_secret,
                'tr_id':         tr_id,
                'tr_cont':       tr_cont,
                'custtype':      'P',
            })
            if status == 200 and str(body.get('rt_cd')) == '0':
                return headers, body
            code = str(body.get('msg_cd') or body.get('error_code') or '')
            if code in ERR_TOKEN and not token_retried:
                token_retried = True
                self._drop_token()
                continue
            if code == ERR_RATE_LIMIT and attempt < MAX_RETRIES:
                attempt += 1
                time.sleep(0.5 * attempt)
                continue
            message = body.get('msg1') or body.get('error_description') or f'HTTP {status}'
            raise KisError(str(message).strip(), code)

    def get_pages(self, name, params):
        """연속조회를 끝까지 따라가 (보유종목 행 전체, 계좌 요약)을 돌려줍니다."""
        rows, summary = [], None
        ctx = {'CTX_AREA_FK100': '', 'CTX_AREA_NK100': ''}
        tr_cont = ''
        with self._lock:
            for _ in range(MAX_PAGES):
                headers, body = self._get(name, {**params, **ctx}, tr_cont)
                rows.extend(body.get('output1') or [])
                if summary is None:
                    out2 = body.get('output2')
                    summary = (out2[0] if out2 else None) if isinstance(out2, list) else out2
                if headers.get('tr_cont') not in ('M', 'F'):
                    return rows, summary or {}
                ctx = {'CTX_AREA_FK100': body.get('ctx_area_fk100', ''),
                       'CTX_AREA_NK100': body.get('ctx_area_nk100', '')}
                tr_cont = 'N'
        # 일부만 받은 잔고를 전체인 것처럼 돌려주지 않음
        raise KisError(f'연속조회가 {MAX_PAGES}페이지를 넘어 중단했습니다.')


# ── 설정 ─────────────────────────────────────────────────────
_clients = {}
_clients_lock = threading.Lock()


def configured_accounts():
    """.env에 계좌번호가 있는 계좌 이름 목록."""
    return [name for name, env in ACCOUNT_ENV.items() if os.getenv(f'KIS_{env}_ACCOUNT')]


def _account_config(account):
    """계좌 이름 → (클라이언트, 계좌번호 8자리, 상품코드 2자리)"""
    env = ACCOUNT_ENV.get(account)
    if not env:
        raise KisConfigError(f'알 수 없는 계좌입니다: {account}')
    number = (os.getenv(f'KIS_{env}_ACCOUNT') or '').strip()
    if not number:
        raise KisConfigError(f'KIS_{env}_ACCOUNT 가 설정되지 않았습니다.')
    m = re.fullmatch(r'([0-9]{8})-?([0-9]{2})', number)
    if not m:
        raise KisConfigError(f'KIS_{env}_ACCOUNT 형식이 잘못됐습니다 (예: 12345678-01).')
    cano, product = m.groups()
    if product == PRODUCT_DC:
        raise KisUnsupportedAccount('DC 가입자계좌(55)는 한국투자증권 Open API가 지원하지 않습니다.')

    # 키와 시크릿은 반드시 같은 쌍으로 사용 (계좌별 키에 공통 시크릿이 섞이지 않도록)
    prefix = f'KIS_{env}_' if os.getenv(f'KIS_{env}_APP_KEY') else 'KIS_'
    key    = (os.getenv(f'{prefix}APP_KEY') or '').strip()
    secret = (os.getenv(f'{prefix}APP_SECRET') or '').strip()
    if not key or not secret:
        raise KisConfigError(f'{prefix}APP_KEY / {prefix}APP_SECRET 이 설정되지 않았습니다.')
    with _clients_lock:
        client = _clients.setdefault((key, secret), KisClient(key, secret))
    return client, cano, product


# ── 잔고 조회 ────────────────────────────────────────────────
def _num(row, field):
    """숫자 필드를 읽습니다. 빠졌거나 숫자가 아니면 0으로 넘기지 않고 오류로 알립니다."""
    try:
        return float(str(row[field]).replace(',', ''))
    except (KeyError, ValueError):
        raise KisError(f'응답 형식이 예상과 다릅니다 (필드: {field})') from None


def fetch_balance(account):
    """계좌의 현재 잔고를 조회합니다.

    반환: {account, product, fetched_at, holdings, deposit, deposit_d2, securities, total}
      - holdings   : [{ticker, name, qty, avg_price, cost, price, value, pnl}]
      - deposit    : 예수금총금액 (결제 전 매매는 미반영)
      - deposit_d2 : 가수도정산금액(D+2). 매매가 반영된 값이라 원장 예수금과는 이쪽을 비교
      - securities : 유가증권 평가금액
      - total      : 총평가금액
    IRP 조회에는 주식·ETF·ETN만 나오고 펀드는 나오지 않습니다."""
    client, cano, product = _account_config(account)
    params = {'CANO': cano, 'ACNT_PRDT_CD': product}
    if product == PRODUCT_IRP:
        rows, summary = client.get_pages('irp_balance', {
            **params, 'ACCA_DVSN_CD': '00', 'INQR_DVSN': '00'})
    else:
        rows, summary = client.get_pages('balance', {
            **params,
            'AFHR_FLPR_YN': 'N',            # 시간외단일가 미사용
            'OFL_YN': '',
            'INQR_DVSN': '02',              # 종목별
            'UNPR_DVSN': '01',
            'FUND_STTL_ICLD_YN': 'N',
            'FNCG_AMT_AUTO_RDPT_YN': 'N',
            'PRCS_DVSN': '00',              # 전일매매 포함
        })

    holdings = []
    for r in rows:
        qty = _num(r, 'hldg_qty')
        if qty == 0:      # 당일 전량 매도한 종목도 수량 0으로 내려옴
            continue
        ticker = str(r.get('pdno') or '').strip().upper()
        if not ticker:
            raise KisError('응답 형식이 예상과 다릅니다 (필드: pdno)')
        holdings.append({
            'ticker':    ticker,
            'name':      str(r.get('prdt_name') or '').strip(),
            'qty':       qty,
            'avg_price': _num(r, 'pchs_avg_pric'),
            'cost':      _num(r, 'pchs_amt'),
            'price':     _num(r, 'prpr'),
            'value':     _num(r, 'evlu_amt'),
            'pnl':       _num(r, 'evlu_pfls_amt'),
        })
    return {
        'account':    account,
        'product':    product,
        'fetched_at': datetime.now(),
        'holdings':   holdings,
        'deposit':    _num(summary, 'dnca_tot_amt'),
        'deposit_d2': _num(summary, 'prvs_rcdl_excc_amt'),
        'securities': _num(summary, 'scts_evlu_amt'),
        'total':      _num(summary, 'tot_evlu_amt'),
    }


def fetch_all(accounts=None):
    """여러 계좌를 조회해 (잔고, 오류)를 돌려줍니다. 한 계좌가 실패해도 나머지는 조회합니다."""
    balances, errors = {}, {}
    for account in (configured_accounts() if accounts is None else accounts):
        try:
            balances[account] = fetch_balance(account)
        except KisError as e:
            errors[account] = str(e)
    return balances, errors


def main(argv):
    from dotenv import load_dotenv
    load_dotenv()
    accounts = argv or configured_accounts()
    if not accounts:
        print('연동할 계좌가 없습니다. .env에 KIS_ISA_ACCOUNT 등을 설정하세요.')
        return 1
    balances, errors = fetch_all(accounts)
    for b in balances.values():
        print(f"\n■ {b['account']} (상품코드 {b['product']})")
        for h in b['holdings']:
            print(f"  {h['ticker']}  {h['name']}  {h['qty']:,.0f}주  "
                  f"평단 {h['avg_price']:,.0f}  현재 {h['price']:,.0f}  평가 {h['value']:,.0f}원")
        print(f"  예수금 {b['deposit']:,.0f}원 (D+2 {b['deposit_d2']:,.0f}원)  "
              f"총평가 {b['total']:,.0f}원")
    for account, message in errors.items():
        print(f'\n❌ {account}: {message}')
    return 1 if errors else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
