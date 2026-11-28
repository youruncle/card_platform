from datetime import datetime
from hashlib import sha256
import json

import httpx
import pytest

from card_platform.knowledge_intake_documents import ProductDocumentSource


BLOG = 'https://blog.paniniamerica.net/donruss-optic-basketball-is-back-and-as-eye-catching-as-ever/'
CHECKLIST = ('https://support.paniniamerica.net/get-product-checklist?'
             'sport=Basketball&year=2023&brand=Donruss&program=Donruss+Optic+%2823-24%29')
SPECIALIST = 'https://www.checklistinsider.com/2023-24-donruss-optic-basketball'
TCDB = 'https://www.tcdb.com/Inserts.cfm/sid/415872/2023-24-Donruss-Optic'
DEALER = 'https://www.blowoutcards.net/images/ss/2324pndonrussopticBKH.pdf'
SCOPE = 'panini-api-2023-1303'


def collect(output, handler, route, urls, **limits):
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        source = ProductDocumentSource(output, client=client, delay=0, **limits)
        return source.capture(scope_key=SCOPE, route=route, urls=urls)


def test_official_response_bytes_and_receipt_remain_unreviewed(tmp_path):
    payload = (b'"SPORT","YEAR","BRAND","PROGRAM","CARD SET","ATHLETE","CARD NUMBER"\r\n'
               b'"Basketball",2023,"Donruss","Optic","Base","Alexander","10"\r\n')

    def handler(request):
        assert str(request.url) == CHECKLIST
        return httpx.Response(200, content=payload, headers={'content-type': 'application/pdf'})

    result = collect(tmp_path, handler, 'manufacturer', [CHECKLIST, CHECKLIST])
    assert result['status'] == 'captured'
    assert result['http_requests'] == len(result['attempts']) == 1
    candidate, = result['candidates']
    assert (candidate['status'], candidate['media_kind'], candidate['scope_key']) == ('pending_review', 'csv', SCOPE)
    captured = candidate['source_capture']
    assert (tmp_path / captured['path']).read_bytes() == payload
    assert captured['sha256'] == sha256(payload).hexdigest()
    attempt, = result['attempts']
    receipt = (tmp_path / attempt['receipt_path']).read_bytes()
    assert sha256(receipt).hexdigest() == attempt['receipt_sha256']
    receipt = json.loads(receipt)
    assert receipt['request']['url'] == receipt['capture']['final_url'] == CHECKLIST
    assert receipt['capture']['status_code'] == 200
    assert datetime.fromisoformat(receipt['executed_at']).utcoffset().total_seconds() == 0


@pytest.mark.parametrize(('route', 'url'), [
    ('manufacturer', 'https://www.paniniamerica.net/admin'),
    ('manufacturer', CHECKLIST + '&year=2023'),
    ('manufacturer', CHECKLIST.replace('Optic', 'Clearly')),
    ('specialist', SPECIALIST + '?redirect=https://localhost/'),
    ('specialist', SPECIALIST.replace('https:', 'http:')),
    ('specialist', SPECIALIST.replace('https://', 'https://user@')),
    ('specialist', SPECIALIST.replace('.com/', '.com:443/')),
    ('specialist', SPECIALIST.replace('.com/', '.com.evil.test/')),
    ('manufacturer', TCDB),
    ('dealer_manufacturer_assets', DEALER.replace('/images/ss/', '/images/ss/%2e%2e/')),
])
def test_rejects_urls_outside_frozen_route_before_any_network_request(tmp_path, route, url):
    def handler(request):
        pytest.fail(f'Unexpected HTTP request for {request.url}')

    with pytest.raises(ValueError, match='unapproved_document_source_url'):
        collect(tmp_path, handler, route, [url])


def test_redirection_receipt_is_preserved_without_contacting_destination(tmp_path):
    def handler(request):
        assert str(request.url) == BLOG
        return httpx.Response(302, content=b'Moved', headers={'location': 'https://example.test/next'})

    result = collect(tmp_path, handler, 'manufacturer', [BLOG])
    assert result['status'] == 'blocked'
    assert result['http_requests'] == 1 and result['candidates'] == []
    attempt, = result['attempts']
    assert attempt['diagnostic'] == 'source_redirect_not_followed'
    assert attempt['capture']['redirect_location'] == 'https://example.test/next'
    assert (tmp_path / attempt['capture']['path']).read_bytes() == b'Moved'


def test_partial_capture_retains_candidates_and_blocked_response(tmp_path):
    def handler(request):
        if str(request.url) == TCDB:
            return httpx.Response(403, content=b'Access denied')
        return httpx.Response(200, content=b'<html><h1>Donruss Optic</h1></html>',
                              headers={'content-type': 'text/html'})

    result = collect(tmp_path, handler, 'specialist', [SPECIALIST, TCDB])
    assert result['status'] == 'blocked' and result['http_requests'] == 2
    assert [candidate['media_kind'] for candidate in result['candidates']] == ['html']
    assert [a['outcome'] for a in result['attempts']] == ['captured', 'blocked']
    assert result['attempts'][1]['capture']['status_code'] == 403


def test_dealer_pdf_requires_pdf_bytes_and_http_success(tmp_path):
    def pdf_handler(request):
        assert str(request.url) == DEALER
        return httpx.Response(200, content=b'%PDF-1.7\n% Test fixture\n%%EOF',
                              headers={'content-type': 'application/octet-stream'})

    record = collect(tmp_path, pdf_handler, 'dealer_manufacturer_assets', [DEALER])
    assert record['candidates'][0]['media_kind'] == 'pdf'

    def html_handler(request):
        return httpx.Response(200, content=b'<html>Not a PDF</html>')

    error = collect(tmp_path, html_handler, 'dealer_manufacturer_assets', [DEALER])
    assert error['status'] == 'error' and error['candidates'] == []
    assert error['attempts'][0]['diagnostic'] == 'unexpected_document_format'


class OversizeBody(httpx.SyncByteStream):
    def __iter__(self):
        yield b'a' * 8
        yield b'b' * 8
        pytest.fail('download must stop after exceeding its configured bound')


def test_body_is_bounded_without_discarding_response_evidence(tmp_path):
    def handler(request):
        return httpx.Response(200, stream=OversizeBody())

    result = collect(tmp_path, handler, 'manufacturer', [BLOG], max_bytes=10)
    attempt, = result['attempts']
    assert result['status'] == 'error' and result['http_requests'] == 1
    assert result['candidates'] == []
    assert attempt['diagnostic'] == 'capture_size_limit'
    assert attempt['capture']['status_code'] == 200
    assert not attempt['capture'].get('path')
    assert (tmp_path / attempt['receipt_path']).is_file()


def test_transport_timeout_records_attempt_without_treating_it_as_missing_source(tmp_path):
    def handler(request):
        raise httpx.ReadTimeout('test timeout', request=request)

    result = collect(tmp_path, handler, 'manufacturer', [BLOG])
    attempt, = result['attempts']
    assert result['status'] == 'error' and result['http_requests'] == 1
    assert attempt['diagnostic'] == 'ReadTimeout'
    assert (tmp_path / attempt['receipt_path']).is_file()
