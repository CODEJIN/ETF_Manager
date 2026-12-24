"""원장과 한투 잔고 비교 테스트. 임시 폴더의 가짜 원장을 사용합니다."""
import csv
import os
import sys
from datetime import datetime

import pytest

os.environ['ETF_DISABLE_WORKERS'] = '1'
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as etf


def balance(holdings, cash):
    return {'account': 'ISA', 'product': '01', 'fetched_at': datetime.now(), 'deposit': 0,
            'deposit_d2': cash, 'securities': 0, 'total': 0,
            'holdings': [{'ticker': t, 'name': f'종목{t}', 'qty': q, 'cost': c} for t, q, c in holdings]}


@pytest.fixture
def ledger(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    rows = [etf.TSV_HEADER,
            ['2026-01-02 09:00:00', 'DEPOSIT', '-', '0', '0', '1000000', '1000000', '1', ''],
            ['2026-01-03 09:00:00', 'BUY', '069500', '10', '30000', '-300000', '700000', '2', ''],
            ['2026-01-04 09:00:00', 'BUY', '379800', '5', '20000', '-100000', '600000', '3', ''],
            ['2026-01-05 09:00:00', 'SELL', '379800', '5', '20000', '100000', '700000', '4', '']]
    with open('ISA_ledger.tsv', 'w', encoding='utf-8', newline='') as f:
        csv.writer(f, delimiter='\t').writerows(rows)
    etf._file_cache.clear()
    return tmp_path / 'ISA_ledger.tsv'


def test_match_ignores_sold_out_and_avg_price(ledger):
    r = etf.compare_with_broker('ISA', balance([('069500', 10, 310000)], 700000))
    assert r['matched'] and [x['ticker'] for x in r['rows']] == ['069500']
    assert (r['rows'][0]['ledger_avg'], r['rows'][0]['broker_avg']) == (30000, 31000)


def test_mismatches_come_first(ledger):
    r = etf.compare_with_broker('ISA', balance([('069500', 10, 300000), ('411060', 3, 30000)], 670000))
    assert not r['matched'] and not r['cash_matched'] and r['cash_diff'] == -30000
    assert [(x['ticker'], x['diff'], x['matched']) for x in r['rows']] == [
        ('411060', 3, False), ('069500', 0, True)]


def test_holding_missing_at_broker(ledger):
    r = etf.compare_with_broker('ISA', balance([], 700000))
    assert r['rows'][0]['diff'] == -10 and not r['matched']


def test_page(ledger, monkeypatch):
    before = ledger.read_bytes()
    monkeypatch.setattr(etf.kis_api, 'fetch_all', lambda: (
        {'ISA': balance([('069500', 12, 360000)], 700000)}, {'IRP': '[X] <거절>'}))
    client = etf.app.test_client()
    assert client.get('/reconcile').status_code == 302      # 로그인 필요
    with client.session_transaction() as s:
        s['logged_in'] = True
    html = client.get('/reconcile').get_data(as_text=True)
    assert '불일치' in html and '+2' in html
    assert '[X] &lt;거절&gt;' in html and '연동 안 됨' in html
    assert ledger.read_bytes() == before
