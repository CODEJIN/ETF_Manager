"""kis_api 테스트. 실제 네트워크 대신 가짜 세션을 사용합니다.  실행: python -m pytest tests"""
import os
import stat
import sys
from datetime import datetime, timedelta

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import kis_api

SUMMARY = {'dnca_tot_amt': '1000000', 'prvs_rcdl_excc_amt': '700000',
           'scts_evlu_amt': '330000', 'tot_evlu_amt': '1030000'}


def holding(ticker='069500', qty='10'):
    return {'pdno': ticker, 'prdt_name': 'KODEX 200', 'hldg_qty': qty,
            'pchs_avg_pric': '30000.0000', 'pchs_amt': '300000', 'prpr': '33000',
            'evlu_amt': '330000', 'evlu_pfls_amt': '30000'}


class FakeResponse:
    def __init__(self, body, headers=None, status=200):
        self._body, self.headers, self.status_code = body, headers or {}, status

    def json(self):
        if self._body is None:
            raise ValueError
        return self._body


def ok(rows, summary=SUMMARY, tr_cont='', **extra):
    return FakeResponse({'rt_cd': '0', 'output1': rows, 'output2': summary, **extra},
                        {'tr_cont': tr_cont})


def fail(code, msg='오류', status=500):
    return FakeResponse({'rt_cd': '1', 'msg_cd': code, 'msg1': msg}, status=status)


class FakeSession:
    """토큰 요청에는 자동으로 응답하고, 조회 요청에는 준비된 응답을 차례로 돌려줍니다."""

    def __init__(self):
        self.replies, self.gets, self.tokens = [], [], 0
        self.token_reply = None

    def request(self, method, url, **kw):
        if url.endswith('/oauth2/tokenP'):
            assert method == 'POST'
            self.tokens += 1
            if self.token_reply:
                return self.token_reply
            expires = datetime.now() + timedelta(days=1)
            return FakeResponse({'access_token': f'tok{self.tokens}',
                                 'access_token_token_expired': expires.strftime('%Y-%m-%d %H:%M:%S')})
        assert method == 'GET'
        self.gets.append((url, kw))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.fixture
def session(monkeypatch, tmp_path):
    for k in list(os.environ):
        if k.startswith('KIS_'):
            monkeypatch.delenv(k)
    monkeypatch.setenv('KIS_TOKEN_FILE', str(tmp_path / 'token.json'))
    monkeypatch.setenv('KIS_APP_KEY', 'APPKEY')
    monkeypatch.setenv('KIS_APP_SECRET', 'SECRET')
    monkeypatch.setenv('KIS_ISA_ACCOUNT', '12345678-01')
    monkeypatch.setenv('KIS_IRP_ACCOUNT', '1234567829')
    monkeypatch.setenv('KIS_PENSION_ACCOUNT', '12345678-22')
    monkeypatch.setattr(kis_api, '_clients', {})
    monkeypatch.setattr(kis_api.time, 'sleep', lambda s: None)
    fake = FakeSession()
    monkeypatch.setattr(kis_api.requests, 'Session', lambda: fake)
    return fake


@pytest.mark.parametrize('account,product', [('ISA', '01'), ('연금저축', '22')])
def test_stock_balance(session, account, product):
    session.replies = [ok([holding(), holding('379800', '0')], [SUMMARY])]
    b = kis_api.fetch_balance(account)
    assert [h['ticker'] for h in b['holdings']] == ['069500']   # 수량 0은 제외
    assert b['holdings'][0]['qty'] == 10 and b['holdings'][0]['avg_price'] == 30000
    assert (b['deposit'], b['deposit_d2'], b['total']) == (1000000, 700000, 1030000)
    url, kw = session.gets[0]
    assert '/pension/' not in url and kw['headers']['tr_id'] == 'TTTC8434R'
    assert kw['params']['ACNT_PRDT_CD'] == product


def test_irp_uses_pension_api(session):
    session.replies = [ok([holding()], SUMMARY)]   # IRP의 output2는 배열이 아닌 객체
    assert kis_api.fetch_balance('IRP')['deposit'] == 1000000
    url, kw = session.gets[0]
    assert '/pension/inquire-balance' in url and kw['headers']['tr_id'] == 'TTTC2208R'
    assert kw['params']['CANO'] == '12345678' and kw['params']['ACNT_PRDT_CD'] == '29'


def test_dc_is_rejected_without_calling(session, monkeypatch):
    monkeypatch.setenv('KIS_IRP_ACCOUNT', '12345678-55')
    with pytest.raises(kis_api.KisUnsupportedAccount):
        kis_api.fetch_balance('IRP')
    assert session.gets == [] and session.tokens == 0


def test_pagination(session):
    session.replies = [ok([holding('A')], tr_cont='M', ctx_area_fk100='F1', ctx_area_nk100='N1'),
                       ok([holding('B')], tr_cont='D')]
    assert [h['ticker'] for h in kis_api.fetch_balance('ISA')['holdings']] == ['A', 'B']
    kw = session.gets[1][1]
    assert kw['headers']['tr_cont'] == 'N'
    assert (kw['params']['CTX_AREA_FK100'], kw['params']['CTX_AREA_NK100']) == ('F1', 'N1')


def test_endless_pagination_is_an_error(session):
    session.replies = [ok([holding()], tr_cont='M') for _ in range(kis_api.MAX_PAGES)]
    with pytest.raises(kis_api.KisError):
        kis_api.fetch_balance('ISA')


def test_token_reused_across_accounts_and_restart(session, monkeypatch):
    session.replies = [ok([]), ok([]), ok([])]
    kis_api.fetch_balance('ISA')
    kis_api.fetch_balance('IRP')
    monkeypatch.setattr(kis_api, '_clients', {})   # 프로세스 재시작 상황
    kis_api.fetch_balance('ISA')
    assert session.tokens == 1
    path = os.environ['KIS_TOKEN_FILE']
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    with open(path) as f:
        content = f.read()
    assert 'APPKEY' not in content and 'SECRET' not in content


def test_expired_token_is_reissued_once(session):
    session.replies = [fail('EGW00123'), ok([])]
    kis_api.fetch_balance('ISA')
    assert session.tokens == 2
    assert session.gets[1][1]['headers']['authorization'] == 'Bearer tok2'
    session.replies = [fail('EGW00123'), fail('EGW00123')]
    with pytest.raises(kis_api.KisError):
        kis_api.fetch_balance('ISA')
    assert session.tokens == 3


def test_token_failure_backs_off(session):
    session.token_reply = FakeResponse({'error_code': 'EGW00133', 'error_description': '1분당 1회'},
                                       status=403)
    for _ in range(3):
        with pytest.raises(kis_api.KisError):
            kis_api.fetch_balance('ISA')
    assert session.tokens == 1


def test_rate_limit_retry(session):
    session.replies = [fail('EGW00201'), fail('EGW00201'), ok([])]
    kis_api.fetch_balance('ISA')
    session.replies = [fail('EGW00201')] * (kis_api.MAX_RETRIES + 1)
    with pytest.raises(kis_api.KisError) as e:
        kis_api.fetch_balance('ISA')
    assert e.value.code == 'EGW00201'


def test_missing_field_is_an_error_not_zero(session):
    session.replies = [ok([], {'dnca_tot_amt': '1'})]
    with pytest.raises(kis_api.KisError, match='prvs_rcdl_excc_amt'):
        kis_api.fetch_balance('ISA')


def test_network_error_hides_account_number(session):
    session.replies = [requests.ConnectionError('https://x/?CANO=12345678')]
    with pytest.raises(kis_api.KisError) as e:
        kis_api.fetch_balance('ISA')
    assert '12345678' not in str(e.value) and e.value.__suppress_context__


def test_fetch_all_isolates_failures(session):
    session.replies = [fail('X', '조회 불가', 200), ok([]), FakeResponse(None, status=502)]
    balances, errors = kis_api.fetch_all()
    assert list(balances) == ['IRP']
    assert errors['ISA'] == '[X] 조회 불가' and '502' in errors['연금저축']


def test_account_key_never_pairs_with_shared_secret(session, monkeypatch):
    monkeypatch.setenv('KIS_ISA_APP_KEY', 'OTHER')
    with pytest.raises(kis_api.KisConfigError, match='KIS_ISA_APP_SECRET'):
        kis_api.fetch_balance('ISA')


def test_only_inquiry_trs_are_registered():
    """주문 TR은 U로, 조회 TR은 R로 끝납니다."""
    assert all(tr_id.endswith('R') for _, tr_id in kis_api._READ_TRS.values())
