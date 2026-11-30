"""Portable I/O and private runtime configuration; no platform SDK required."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

ROOT = Path(__file__).resolve().parents[1]
BEIJING = dt.timezone(dt.timedelta(hours=8))
# One ordered release list; every version gate is derived from it.
RELEASES = ('2.0.0', '2.0.1', '2.0.2', '2.0.3', '2.1.0', '2.1.1', '2.1.2', '2.1.3', '2.1.4', '2.1.5', '2.1.6', '2.1.7',
            '2.1.8', '2.1.9', '2.1.10', '2.1.11', '2.1.12', '2.1.13', '2.1.14', '2.2.0', '2.2.1', '2.2.2', '2.2.3', '2.2.4', '2.2.5', '2.2.6', '2.2.7', '2.2.8', '2.2.9')
VERSION = RELEASES[-1] + '-portable'


def since(first):
    """Project/receipt versions released at or after `first`."""
    return frozenset(name + '-portable' for name in RELEASES[RELEASES.index(first):])


class Failure(Exception):
    def __init__(self, code, **details):
        super().__init__(code)
        self.code, self.details = code, details


def now():
    return dt.datetime.now(BEIJING)


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False).encode('utf-8')
    fd, temporary = tempfile.mkstemp(prefix='.daily-', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def load(path, limit=8 * 1024 * 1024):
    path = Path(path)
    if path.stat().st_size > limit:
        raise Failure('INPUT_SIZE_LIMIT')
    return json.loads(path.read_text(encoding='utf-8-sig'))


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def credentials(path=None):
    """Environment wins. Private JSON stays outside public source/release ZIPs."""
    values = {}
    selected = path or os.getenv('ENERGY_DAILY_CREDENTIALS')
    source = Path(selected).expanduser() if selected else ROOT / '.private' / 'credentials.json'
    if selected or source.is_file():
        # Name the defect for the operator; the file content is never exported.
        try:
            values = load(source, 16384)
        except OSError:
            raise Failure('CREDENTIAL_FILE_UNREADABLE') from None
        except ValueError:
            raise Failure('CREDENTIAL_FILE_NOT_JSON') from None
    if not isinstance(values, dict):
        raise Failure('CREDENTIAL_FORMAT_INVALID')
    def setting(key):
        return os.environ.get(key) or values.get(key)
    url = setting('JKX_API_URL') or setting('JKX_API_ENDPOINT')
    password = setting('JKX_API_PASSWORD')
    if not isinstance(url, str) or not url:
        raise Failure('JKX_API_URL_REQUIRED')
    parsed = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qs(parsed.query)
    password = password or query.get('p', [None])[0]
    if not isinstance(password, str) or not password:
        raise Failure('JKX_API_PASSWORD_REQUIRED')
    if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
        raise Failure('JKX_API_URL_INVALID')
    # Existing author JSON uses JKX_API_ENDPOINT; accept both spellings.
    return parsed._replace(query='', fragment='').geturl(), password


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    def __init__(self, deadline, timeout=8):
        self.deadline, self.timeout = deadline, timeout
        # Default ProxyHandler respects HTTP_PROXY/HTTPS_PROXY/NO_PROXY.
        # Never silently force direct internet access in enterprise networks.
        dedicated_proxy = os.environ.get('ENERGY_DAILY_HTTP_PROXY')
        handlers = [NoRedirect()]
        if dedicated_proxy:
            parsed = urllib.parse.urlsplit(dedicated_proxy)
            if parsed.scheme not in ('http', 'https') or not parsed.hostname:
                raise Failure('ENERGY_DAILY_PROXY_INVALID')
            handlers.insert(0, urllib.request.ProxyHandler({'http': dedicated_proxy, 'https': dedicated_proxy}))
        self.opener = urllib.request.build_opener(*handlers)
        self.requests = 0
        self.transient_failures_in_a_row = 0

    def get(self, url, *, retries=1, retry_delay=1.0, **options):
        """Bounded retries for transient failures, inside the same deadline.

        A rejected request (4xx, redirect, invalid body) is never repeated. After
        two requests in a row stay unavailable the source is treated as down and
        later requests on this client get a single attempt, so one dead provider
        cannot spend the stage budget twice.
        """
        max_retries = max(0, int(retries))
        attempt = 0
        while True:
            try:
                value = self._once(url, **options)
                self.transient_failures_in_a_row = 0
                return value
            except Failure as exc:
                transient = (exc.code in ('TRANSPORT_REQUEST_FAILED', 'HTTP_REQUEST_DEADLINE')
                             or exc.code == 'HTTP_REQUEST_FAILED' and exc.details.get('http_status', 0) >= 500)
                if not transient:
                    raise
                if attempt >= max_retries or self.transient_failures_in_a_row >= 2 or self.deadline - time.monotonic() <= 1.5:
                    self.transient_failures_in_a_row += 1
                    raise
                attempt += 1
                wait = min(retry_delay * attempt, max(0.0, self.deadline - time.monotonic() - 1.0))
                if wait > 0:
                    time.sleep(wait)

    def _once(self, url, *, params=None, limit=4 * 1024 * 1024, redirects=0, allowed_hosts=None, compressed=False, headers=None):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise Failure('ACQUISITION_DEADLINE')
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
            raise Failure('SOURCE_URL_INVALID')
        if allowed_hosts and not any(parsed.hostname == host or parsed.hostname.endswith('.' + host) for host in allowed_hosts):
            raise Failure('SOURCE_HOST_REJECTED')
        if params:
            url += ('&' if parsed.query else '?') + urllib.parse.urlencode(params)
        req_headers = {'User-Agent': 'EnergyDaily/2.0 (+research)', 'Accept-Encoding': 'gzip' if compressed else 'identity'}
        if headers:
            req_headers.update(headers)
        request = urllib.request.Request(url, headers=req_headers)
        self.requests += 1
        request_deadline = min(self.deadline, time.monotonic() + self.timeout)
        try:
            with self.opener.open(request, timeout=max(0.2, min(self.timeout, remaining))) as response:
                chunks, size = [], 0
                while True:
                    remaining = request_deadline - time.monotonic()
                    if remaining <= 0:
                        raise Failure('HTTP_REQUEST_DEADLINE')
                    try:
                        response.fp.raw._sock.settimeout(max(0.1, remaining))
                    except AttributeError:
                        pass
                    chunk = response.read1(min(65536, limit + 1 - size))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    size += len(chunk)
                    if size > limit:
                        raise Failure('SOURCE_RESPONSE_TOO_LARGE')
                raw = b''.join(chunks)
                encoding = response.headers.get('Content-Encoding', '').strip().lower()
                if encoding == 'gzip':
                    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
                    raw = decoder.decompress(raw, limit + 1)
                    if len(raw) > limit or not decoder.eof or decoder.unconsumed_tail:
                        raise Failure('SOURCE_RESPONSE_TOO_LARGE_OR_INVALID')
                elif encoding not in ('', 'identity'):
                    raise Failure('SOURCE_ENCODING_UNSUPPORTED')
                return raw
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308) and redirects:
                destination = urllib.parse.urljoin(url, exc.headers.get('Location', ''))
                target = urllib.parse.urlsplit(destination)
                if target.scheme != 'https' or not target.hostname or target.username or target.password:
                    raise Failure('SOURCE_REDIRECT_REJECTED') from None
                # Credential-bearing provider requests are always redirects=0.
                return self._once(destination, limit=limit, redirects=redirects - 1, allowed_hosts=allowed_hosts, compressed=compressed)
            raise Failure('HTTP_REQUEST_FAILED', http_status=exc.code) from None
        except Failure:
            raise
        except Exception:
            # urllib exception strings can contain the credential-bearing URL.
            raise Failure('TRANSPORT_REQUEST_FAILED') from None


def evidence(project, name, raw, url, **extra):
    path = Path(project) / 'sources' / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return {'source_url': url, 'retrieved_at': now().isoformat(), 'file': str(path.relative_to(project)).replace('\\', '/'),
            'sha256': digest(raw), **extra}
