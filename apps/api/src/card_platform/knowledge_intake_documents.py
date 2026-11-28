"""Capture raw documents for the curated Donruss Optic pilot evidence routes."""

import csv
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import time
from uuid import uuid4

import httpx

from card_platform.knowledge_intake_sources import content_hash


_ENDPOINTS = {
    'manufacturer': {
        'https://blog.paniniamerica.net/donruss-optic-basketball-is-back-and-as-eye-catching-as-ever/': {'html'},
        'https://www.paniniamerica.net/checklist.html': {'html'},
        'https://www.paniniamerica.net/2023-24-donruss-optic-basketball-trading-card-box-hobby': {'html'},
        ('https://support.paniniamerica.net/get-product-checklist?'
         'sport=Basketball&year=2023&brand=Donruss&program=Donruss+Optic+%2823-24%29'): {'csv', 'html', 'pdf'},
    },
    'specialist': {
        'https://www.checklistinsider.com/2023-24-donruss-optic-basketball': {'html'},
        'https://www.tcdb.com/Inserts.cfm/sid/415872/2023-24-Donruss-Optic': {'html'},
    },
    'dealer_manufacturer_assets': {
        'https://www.blowoutcards.net/images/ss/2324pndonrussopticBKH.pdf': {'pdf'},
    },
}
_HEADERS = {
    'Accept': 'text/html,text/csv,application/pdf,application/octet-stream;q=0.9',
    'Accept-Encoding': 'identity',
    'User-Agent': 'CardPlatformKnowledgeIntake/2.0',
}
_BLOCKED_HTTP = {401, 403, 404, 407, 410, 429, 451}
_HTML = re.compile(rb'<(?:!doctype\s+html|html[\s>]|head[\s>]|body[\s>])', re.I)
_CHALLENGE_TITLE = re.compile(rb'<title[^>]*>\s*(?:just a moment|access denied|captcha|verify you are human)\b', re.I)


def _now():
    return datetime.now(timezone.utc).isoformat()


def _media_kind(data):
    if data.startswith(b'%PDF-'):
        return 'pdf'
    if _HTML.search(data[:1024]):
        return 'html'
    try:
        first_line = data.split(b'\n', 1)[0][:2048].decode('utf-8-sig')
        columns = {column.strip().upper() for column in next(csv.reader([first_line]))}
    except (UnicodeDecodeError, csv.Error):
        return None
    if {'SPORT', 'BRAND', 'PROGRAM', 'CARD NUMBER'} <= columns:
        return 'csv'
    return None


class ProductDocumentSource:
    """Only exact pilot URLs can be fetched. A response is never an accepted fact."""

    def __init__(self, output, *, client=None, delay=1.5, max_bytes=12 * 1024 * 1024):
        if delay < 0 or not 1 <= max_bytes <= 32 * 1024 * 1024:
            raise ValueError('invalid_document_capture_limits')
        self.output = Path(output).resolve()
        self.directory = self.output / 'captures'
        self.directory.mkdir(parents=True, exist_ok=True)
        if not self.directory.resolve().is_relative_to(self.output):
            raise ValueError('capture_directory_outside_batch')
        self.client = client if client is not None else httpx.Client(timeout=25, follow_redirects=False)
        self.owned_client = client is None
        self.delay, self.max_bytes = delay, max_bytes
        self.last_request = None

    def close(self):
        if self.owned_client:
            self.client.close()

    def _store(self, data, *, name_prefix='', suffix='.bin'):
        digest = sha256(data).hexdigest()
        location = self.directory / f'{name_prefix}{digest}{suffix}'
        if location.is_symlink():
            raise ValueError('unsafe_capture_symlink')
        if location.exists():
            if location.stat().st_size != len(data) or sha256(location.read_bytes()).hexdigest() != digest:
                raise ValueError('existing_capture_checksum_mismatch')
        else:
            temporary = location.with_name(f'.{digest}.{uuid4().hex}.tmp')
            try:
                temporary.write_bytes(data)
                temporary.replace(location)
            finally:
                temporary.unlink(missing_ok=True)
        return {'path': str(location.relative_to(self.output)), 'sha256': digest, 'bytes': len(data)}

    def _read_body(self, response):
        length = response.headers.get('content-length', '')
        if length.isdecimal() and int(length) > self.max_bytes:
            raise ValueError('capture_size_limit')
        data = bytearray()
        for chunk in response.iter_bytes():
            if len(data) + len(chunk) > self.max_bytes:
                raise ValueError('capture_size_limit')
            data.extend(chunk)
        return bytes(data)

    def _attempt(self, scope_key, route, url, expected):
        if self.last_request is not None:
            time.sleep(max(0, self.delay - (time.monotonic() - self.last_request)))
        self.last_request = time.monotonic()
        attempt = dict(scope_key=scope_key, route=route, query=url, executed_at=_now(),
                       request=dict(url=url, method='GET', headers=_HEADERS))
        kind = None
        try:
            with self.client.stream('GET', url, headers=_HEADERS, follow_redirects=False) as response:
                capture = dict(original_url=url, url=str(response.url), final_url=str(response.url),
                               status_code=response.status_code, captured_at=_now(),
                               content_type=response.headers.get('content-type', ''),
                               body_representation='decoded_http_entity',
                               redirect_location=response.headers.get('location'))
                attempt['capture'] = capture
                data = self._read_body(response)
                capture.update(self._store(data))
                kind = _media_kind(data)
                if response.is_redirect:
                    attempt.update(outcome='blocked', diagnostic='source_redirect_not_followed')
                elif response.status_code in _BLOCKED_HTTP:
                    attempt.update(outcome='blocked', diagnostic=f'HTTP {response.status_code}')
                elif (response.headers.get('cf-mitigated') == 'challenge'
                      or (kind == 'html' and _CHALLENGE_TITLE.search(data[:8192]))):
                    attempt.update(outcome='blocked', diagnostic='source_challenge')
                elif response.status_code != 200:
                    attempt.update(outcome='error', diagnostic=f'HTTP {response.status_code}')
                elif kind not in expected:
                    attempt.update(outcome='error', diagnostic='unexpected_document_format')
                else:
                    attempt.update(outcome='captured', media_kind=kind)
        except httpx.HTTPError as error:
            attempt.update(outcome='error', diagnostic=type(error).__name__)
        except (OSError, ValueError) as error:
            attempt.update(outcome='error', diagnostic=str(error))
        receipt = self._store(json.dumps(attempt, ensure_ascii=False, sort_keys=True).encode('utf-8'),
                              name_prefix='receipt-', suffix='.json')
        return dict(attempt, receipt_path=receipt['path'], receipt_sha256=receipt['sha256'])

    def capture(self, *, scope_key, route, urls):
        endpoints = _ENDPOINTS.get(route, {})
        urls = tuple(dict.fromkeys(urls))
        if not scope_key.strip() or not urls or any(url not in endpoints for url in urls):
            raise ValueError('unapproved_document_source_url')
        attempts = [self._attempt(scope_key, route, url, endpoints[url]) for url in urls]
        candidates = []
        for attempt in attempts:
            if attempt['outcome'] != 'captured':
                continue
            source = {**attempt['capture'], 'receipt_path': attempt['receipt_path'],
                      'receipt_sha256': attempt['receipt_sha256']}
            candidate = dict(scope_key=scope_key, route=route, source_url=attempt['request']['url'],
                             media_kind=attempt['media_kind'], status='pending_review', source_capture=source)
            candidate['content_sha256'] = content_hash(candidate)
            candidates.append(candidate)
        outcomes = {attempt['outcome'] for attempt in attempts}
        status = 'error' if 'error' in outcomes else 'blocked' if 'blocked' in outcomes else 'captured'
        return dict(status=status, attempts=attempts, candidates=candidates, http_requests=len(attempts))
