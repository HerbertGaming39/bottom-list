"""
utils/security.py – CSRF validation, rate limiting, file upload helpers, captcha.
"""
import os
import re
import time
import uuid
import secrets
import threading
import urllib.request
import urllib.error
import urllib.parse
import json

from flask import request, session, abort, redirect, url_for, flash, g
from werkzeug.utils import secure_filename

from auxiliary.settings_helpers import get_setting

_RATE_LIMIT: dict = {}
_RATE_LIMIT_LOCK = threading.Lock()

_ALLOWED_IMAGE_EXTS = {'png', 'jpg', 'jpeg', 'webp', 'gif'}
_ALLOWED_AUDIO_EXTS = {'mp3', 'wav', 'ogg'}


def safe_int(value, default: int = 1, lo: int = 1, hi: int = 1_000_000_000) -> int:
    """Clamped integer parsing - prevents huge-offset overflow errors
    (e.g. ?page=999999999999999999 crashing SQLite queries)."""
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(v, hi))

_RESERVED_USERNAMES = {
    'admin', 'administrator', 'mod', 'moderator', 'staff', 'system',
    'root', 'support', 'help', 'official', 'owner', 'blist', 'bottomlist',
}

_USERNAME_RE = re.compile(r'^[A-Za-z0-9_.\-]{2,32}$')


def validate_username(name: str) -> str | None:
    """Returns an error string, or None if acceptable."""
    n = (name or '').strip()
    if not n:
        return 'Username is required'
    if len(n) < 2:
        return 'Username must be at least 2 characters long'
    if len(n) > 32:
        return 'Username must be at most 32 characters long'
    if not _USERNAME_RE.match(n):
        return 'Username may only contain letters, numbers, dots, dashes and underscores'
    if n.lower() in _RESERVED_USERNAMES:
        return 'That username is reserved'
    return None


def validate_url_scheme(url: str, allowed_hosts: tuple = ('youtube.com', 'youtu.be', 'www.youtube.com')) -> str | None:
    """Returns error string or None. Only http(s) with allowed hosts permitted
    for user-submitted links (blocks javascript:, data:, etc.)."""
    u = (url or '').strip()
    if not u:
        return None  # empty is fine (optional field)
    try:
        parsed = urllib.parse.urlparse(u)
    except Exception:
        return 'Invalid URL'
    if parsed.scheme not in ('http', 'https'):
        return 'URL must start with http:// or https://'
    host = (parsed.netloc or '').lower()
    if allowed_hosts and not any(host == h or host.endswith('.' + h) for h in allowed_hosts):
        return 'Only YouTube links are accepted'
    return None


# ── Rate limiting ─────────────────────────────────────────────────────────────

def _peer_is_trusted_proxy() -> bool:
    """Only a local/tunnel peer may set the client-IP headers we trust."""
    import ipaddress as _ipa
    addr = (request.remote_addr or '').strip()
    if not addr:
        return False
    try:
        ip = _ipa.ip_address(addr)
    except ValueError:
        return False
    return bool(ip.is_loopback or ip.is_private)


def client_ip() -> str:
    # Behind Cloudflare: trust only CF-Connecting-IP (set by CF edge), and only
    # when the request actually came from the local tunnel. A direct request to
    # the origin must not be able to choose its own rate-limit identity.
    peer_trusted = _peer_is_trusted_proxy()
    cf_ip = request.headers.get('CF-Connecting-IP', '')
    if cf_ip.strip() and peer_trusted:
        return cf_ip.strip()
    xff = request.headers.get('X-Forwarded-For', '')
    if xff and peer_trusted and app_trusted_proxy():
        return (xff.split(',')[0] or '').strip() or 'unknown'
    return request.remote_addr or 'unknown'


def app_trusted_proxy() -> bool:
    try:
        from flask import current_app
        return bool(current_app.config.get('TRUST_X_FORWARDED_FOR'))
    except Exception:
        return False


_RATE_LIMIT_MAX_KEYS = 10_000  # memory cap: prevents unbounded dict growth
_RATE_LIMIT_EVICTOR_STARTED = False


def _start_rate_limit_evictor():
    """Move the periodic expiry sweep out of the request path."""
    global _RATE_LIMIT_EVICTOR_STARTED
    if _RATE_LIMIT_EVICTOR_STARTED:
        return
    _RATE_LIMIT_EVICTOR_STARTED = True

    def _loop():
        while True:
            time.sleep(300)
            cutoff = time.time() - 3600
            try:
                with _RATE_LIMIT_LOCK:
                    for k, v in list(_RATE_LIMIT.items()):
                        if not v or v[-1] < cutoff:
                            _RATE_LIMIT.pop(k, None)
            except Exception:
                pass

    threading.Thread(target=_loop, daemon=True, name='rate-limit-evict').start()


def rate_limited(bucket: str, limit: int, window_seconds: int) -> bool:
    now = time.time()
    key = f'{bucket}:{client_ip()}'
    _start_rate_limit_evictor()
    with _RATE_LIMIT_LOCK:
        if len(_RATE_LIMIT) > _RATE_LIMIT_MAX_KEYS:
            # The background sweep handles expired entries. If a burst still
            # fills the table, evict the least recently used keys only; never
            # clear() every counter at once.
            while len(_RATE_LIMIT) > _RATE_LIMIT_MAX_KEYS:
                oldest = min(_RATE_LIMIT, key=lambda k: (_RATE_LIMIT[k] or [0])[-1])
                _RATE_LIMIT.pop(oldest, None)
        hits = [t for t in (_RATE_LIMIT.get(key) or []) if (now - t) < window_seconds]
        if len(hits) >= limit:
            _RATE_LIMIT[key] = hits
            return True
        hits.append(now)
        _RATE_LIMIT[key] = hits
    return False


# ── CSRF ──────────────────────────────────────────────────────────────────────

def get_csrf_token() -> str:
    token = session.get('_csrf_token')
    if not token:
        token = secrets.token_urlsafe(32)
        session['_csrf_token'] = token
    return token


# Methods that never mutate state. Everything else must carry a CSRF token,
# so a route accidentally declared without methods=['POST'] still cannot be
# driven cross-site.
_SAFE_METHODS = ('GET', 'HEAD', 'OPTIONS', 'TRACE')


def _safe_redirect_target(raw: str, fallback: str = '') -> str:
    """Return a same-origin path from an attacker-controlled URL, or fallback.

    Rejects protocol-relative targets (//host, /\\host), absolute URLs on
    another host, and any control characters (tab and newline in a Location
    header become protocol-relative or raise ValueError).
    """
    nxt = (raw or '').strip()
    if not nxt:
        return fallback
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in nxt):
        return fallback
    if nxt.startswith('/'):
        if nxt[1:2] in ('/', '\\'):
            return fallback
        return nxt
    try:
        parsed = urllib.parse.urlparse(nxt)
    except Exception:
        return fallback
    if parsed.scheme in ('http', 'https') and parsed.netloc.lower() == (request.host or '').lower():
        path = parsed.path or '/'
        return f'{path}?{parsed.query}' if parsed.query else path
    return fallback


def validate_csrf() -> bool:
    if request.method in _SAFE_METHODS:
        return True
    if request.path.startswith('/api/'):
        # API calls are JSON/multipart from our own pages. Browsers send Origin
        # on cross-site POSTs, so reject foreign origins instead of exempting
        # the whole namespace (which allowed CSRF against multipart endpoints).
        src = (request.headers.get('Origin') or request.headers.get('Referer') or '').strip()
        if src:
            try:
                host = (urllib.parse.urlparse(src).netloc or '').lower()
            except Exception:
                return False
            # An empty host means a sandboxed/null origin: not our page.
            if not host or host != (request.host or '').lower():
                return False
            return True
        # No Origin/Referer is not proof of a same-site request. Fall back to
        # the same session token the form routes use, so a client that strips
        # both headers cannot bypass the check.
        token = session.get('_csrf_token') or ''
        header_token = request.headers.get('X-CSRF-Token') or ''
        if not token or not header_token:
            return False
        try:
            return secrets.compare_digest(str(token), str(header_token))
        except Exception:
            return False
    token = session.get('_csrf_token') or ''
    # SECURITY: token is accepted from form body or header ONLY.
    # Never from request.args - URL-carried tokens leak via Referer,
    # browser history and access logs (fixed: was request.args.get).
    form_token = (
        request.form.get('_csrf_token')
        or request.headers.get('X-CSRF-Token')
        or ''
    )
    if not token or not form_token:
        return False
    try:
        return secrets.compare_digest(str(token), str(form_token))
    except Exception:
        return False


def _captcha_key() -> bytes:
    try:
        from flask import current_app
        return (current_app.config.get('SECRET_KEY') or 'captcha').encode('utf-8')
    except Exception:
        return b'captcha'


def captcha_answer_hash(answer) -> str:
    """Store only a keyed digest of the arithmetic answer in the session.

    The Flask session cookie is signed, not encrypted: a plaintext answer was
    readable (and reusable) by the very client it was meant to challenge.
    """
    import hashlib, hmac
    try:
        value = str(int(answer))
    except Exception:
        value = 'invalid'
    return hmac.new(_captcha_key(), f'captcha:{value}'.encode('utf-8'), hashlib.sha256).hexdigest()


def captcha_answer_matches(stored_hash, answer) -> bool:
    import hmac
    if not stored_hash:
        return False
    try:
        return hmac.compare_digest(str(stored_hash), captcha_answer_hash(answer))
    except Exception:
        return False


def enforce_csrf():
    """Call as a before_request hook."""
    if request.method not in _SAFE_METHODS:
        if not validate_csrf():
            try:
                flash('Security check failed. Please refresh the page and try again.', 'danger')
                # Never redirect to a raw Referer value: it is attacker-set.
                return redirect(_safe_redirect_target(request.referrer, url_for('main.home')))
            except Exception:
                abort(403)


# ── File uploads ──────────────────────────────────────────────────────────────

def file_ext(name: str) -> str:
    s = (name or '').rsplit('.', 1)
    if len(s) != 2:
        return ''
    return (s[1] or '').lower().strip()


_MAGIC_SIGNATURES = {
    'png': b'\x89PNG\r\n\x1a\n',
    'jpg': b'\xff\xd8\xff',
    'jpeg': b'\xff\xd8\xff',
    'gif': b'GIF87a',  # also GIF89a handled below
}


def _magic_bytes_ok(ext: str, head: bytes) -> bool:
    if ext == 'webp':
        return head[0:4] == b'RIFF' and head[8:12] == b'WEBP'
    if ext == 'gif':
        return head[0:6] in (b'GIF87a', b'GIF89a')
    sig = _MAGIC_SIGNATURES.get(ext)
    if not sig:
        return True  # type without a registered signature: extension check only
    return head[:len(sig)] == sig


def save_uploaded_file(f, folder: str, allowed_exts: set, want_mime_prefix: str):
    """Returns (unique_filename, error_string). error_string is '' on success."""
    if not f or not getattr(f, 'filename', None):
        return None, 'missing_file'
    if rate_limited('upload', limit=10, window_seconds=60):
        return None, 'rate_limited'
    filename = secure_filename(f.filename)
    if not filename:
        return None, 'bad_name'
    ext = file_ext(filename)
    if allowed_exts and ext not in allowed_exts:
        return None, 'bad_ext'
    mime = (getattr(f, 'mimetype', '') or '').lower()
    if want_mime_prefix and not mime.startswith(want_mime_prefix):
        return None, 'bad_mime'
    # Content sniffing: verify the real bytes match the claimed image type
    if ext in ('png', 'jpg', 'jpeg', 'gif', 'webp'):
        try:
            head = f.stream.read(16)
            f.stream.seek(0)
        except Exception:
            return None, 'bad_file'
        if not _magic_bytes_ok(ext, head):
            return None, 'bad_content'
    os.makedirs(folder, exist_ok=True)
    unique = f"{uuid.uuid4().hex}_{filename}"
    path = os.path.join(folder, unique)
    f.save(path)
    return unique, ''


# ── Security response headers ─────────────────────────────────────────────────

_SCRIPT_HOSTS = (
    "https://hcaptcha.com https://*.hcaptcha.com "
    "https://www.google.com https://www.recaptcha.net "
    "https://www.youtube.com https://www.youtube-nocookie.com "
    "https://fonts.googleapis.com "
    "https://cdn.tailwindcss.com "
    "https://cdn.jsdelivr.net "
    "https://html2canvas.hertzen.com"
)


def _csp_nonce() -> str:
    """Per-response CSP nonce shared by the header and the templates.

    The value is cached on ``g`` so the nonce written into <script> tags during
    rendering is the same one the after_request hook sends in the policy. If it
    is called outside a request (no app context) an empty string is returned and
    the policy falls back to allowing inline scripts.
    """
    try:
        nonce = getattr(g, 'csp_nonce', None)
        if not nonce:
            nonce = secrets.token_urlsafe(16)
            g.csp_nonce = nonce
        return nonce
    except Exception:
        return ''


def add_security_headers(resp):
    try:
        resp.headers['X-Content-Type-Options'] = 'nosniff'
        resp.headers['X-Frame-Options'] = 'DENY'
        resp.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
        resp.headers['Permissions-Policy'] = 'geolocation=(), microphone=(), camera=()'
        resp.headers['Cross-Origin-Opener-Policy'] = 'same-origin'
        resp.headers['Cross-Origin-Resource-Policy'] = 'same-site'
        resp.headers['Cross-Origin-Embedder-Policy'] = 'unsafe-none'
        # Host header validation
        host = request.host
        if host:
            import re
            if not re.match(r'^[a-zA-Z0-9._-]+(:\d+)?$', host):
                resp.headers['Content-Type'] = 'text/plain; charset=utf-8'
                resp.data = b'Bad Request'
                resp.status_code = 400
                return resp
        # Minimize OPTIONS response information disclosure
        if request.method == 'OPTIONS':
            resp.headers['Allow'] = resp.headers.get('Allow', 'GET, HEAD, OPTIONS')
            resp.headers.pop('Server', None)
            resp.headers.pop('X-Powered-By', None)
        if resp.mimetype and resp.mimetype.startswith('text/html'):
            nonce = _csp_nonce()
            if nonce:
                # Inline <script> blocks must carry the nonce. 'unsafe-inline' is
                # omitted from script-src/script-src-elem, so an injected script
                # tag cannot run even if some future sink stops escaping.
                script_src = f"'self' 'nonce-{nonce}' {_SCRIPT_HOSTS}"
            else:
                # No request context: keep the page usable rather than blank.
                script_src = f"'self' 'unsafe-inline' {_SCRIPT_HOSTS}"
            resp.headers['Content-Security-Policy'] = (
                "default-src 'self'; "
                "base-uri 'self'; "
                "form-action 'self'; "
                "frame-ancestors 'none'; "
                "object-src 'none'; "
                "frame-src 'self' https://hcaptcha.com https://*.hcaptcha.com "
                "https://www.google.com https://www.recaptcha.net "
                "https://www.youtube.com https://www.youtube-nocookie.com; "
                "media-src 'self'; "
                "font-src 'self' https://fonts.gstatic.com; "
                f"script-src {script_src}; "
                f"script-src-elem {script_src}; "
                # Inline event-handler attributes are never allowed: they are
                # the mechanism a stored-HTML payload needs to execute.
                "script-src-attr 'none'; "
                "style-src 'self' 'unsafe-inline' "
                "https://fonts.googleapis.com "
                "https://hcaptcha.com https://*.hcaptcha.com; "
                "img-src 'self' data: https://hcaptcha.com https://*.hcaptcha.com "
                "https://www.google.com https://www.recaptcha.net "
                "https://cdn.discordapp.com "
                "https://i.ytimg.com; "
                "connect-src 'self' "
                "https://hcaptcha.com https://*.hcaptcha.com "
                "https://www.google.com https://www.recaptcha.net;"
                "worker-src 'self' https://cdn.tailwindcss.com;"
            )
        # HSTS sent on every response; harmless over plain HTTP during local dev
        resp.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
        # Remove Server header to prevent info leak
        if 'Server' in resp.headers:
            del resp.headers['Server']
        # Remove X-Powered-By header
        if 'X-Powered-By' in resp.headers:
            del resp.headers['X-Powered-By']
        # Cache static assets aggressively (hashed filenames or versioned)
        if request.endpoint == 'static':
            resp.headers['Cache-Control'] = 'public, max-age=86400'
            resp.headers['Vary'] = 'Accept-Encoding'
        else:
            # Authenticated pages contain CSRF tokens and account data; never
            # let a shared cache or the back button serve them to someone else.
            try:
                from flask_login import current_user as _cu
                if getattr(_cu, 'is_authenticated', False):
                    resp.headers['Cache-Control'] = 'no-store, private'
                    resp.headers['Pragma'] = 'no-cache'
            except Exception:
                pass
    except Exception:
        pass
    return resp


# ── CAPTCHA ───────────────────────────────────────────────────────────────────

def get_recaptcha_site_key() -> str:
    from flask import current_app
    return (get_setting('recaptcha_site_key') or current_app.config.get('RECAPTCHA_SITE_KEY') or '').strip()


def get_recaptcha_secret_key() -> str:
    from flask import current_app
    return (get_setting('recaptcha_secret_key') or current_app.config.get('RECAPTCHA_SECRET_KEY') or '').strip()


def get_hcaptcha_site_key() -> str:
    from flask import current_app
    return (get_setting('hcaptcha_site_key') or current_app.config.get('HCAPTCHA_SITE_KEY') or '').strip()


def get_hcaptcha_secret_key() -> str:
    from flask import current_app
    return (get_setting('hcaptcha_secret_key') or current_app.config.get('HCAPTCHA_SECRET_KEY') or '').strip()


def get_captcha_provider() -> str:
    raw = str(get_setting('captcha_provider') or '').strip().lower()
    if raw in ('recaptcha', 'hcaptcha'):
        return raw
    if get_recaptcha_site_key() and get_recaptcha_secret_key():
        return 'recaptcha'
    if get_hcaptcha_site_key() and get_hcaptcha_secret_key():
        return 'hcaptcha'
    return ''


def get_captcha_site_key(provider=None) -> str:
    provider = (provider or get_captcha_provider() or '').strip().lower()
    if provider == 'hcaptcha':
        return get_hcaptcha_site_key()
    if provider == 'recaptcha':
        return get_recaptcha_site_key()
    return ''


def verify_captcha():
    """Returns True (ok), False (failed), or None (no captcha configured)."""
    provider = get_captcha_provider()
    if provider == 'recaptcha':
        site_key = get_recaptcha_site_key()
        secret = get_recaptcha_secret_key()
        if not site_key or not secret:
            return None
        token = (request.form.get('g-recaptcha-response') or '').strip()
        if not token:
            return False
        payload = urllib.parse.urlencode({
            'secret': secret, 'response': token, 'remoteip': request.remote_addr or ''
        }).encode('utf-8')
        req = urllib.request.Request(
            'https://www.google.com/recaptcha/api/siteverify',
            data=payload, headers={'Content-Type': 'application/x-www-form-urlencoded'}
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode('utf-8', 'ignore') or '{}')
            return bool(data.get('success'))
        except Exception:
            return False
    if provider == 'hcaptcha':
        site_key = get_hcaptcha_site_key()
        secret = get_hcaptcha_secret_key()
        if not site_key or not secret:
            return None
        token = (request.form.get('h-captcha-response') or request.form.get('g-recaptcha-response') or '').strip()
        if not token:
            return False
        payload = urllib.parse.urlencode({
            'secret': secret, 'response': token, 'remoteip': request.remote_addr or ''
        }).encode('utf-8')
        req = urllib.request.Request(
            'https://hcaptcha.com/siteverify',
            data=payload, headers={'Content-Type': 'application/x-www-form-urlencoded'}
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode('utf-8', 'ignore') or '{}')
            return bool(data.get('success'))
        except Exception:
            return False
    return None


# ── TOTP (2FA) – RFC 6238, dependency-free ────────────────────────────────────

import base64 as _b64
import hashlib as _hashlib
import hmac as _hmac
import struct as _struct

def totp_generate_secret() -> str:
    return _b64.b32encode(secrets.token_bytes(20)).decode('ascii').rstrip('=')

def _totp_code(secret: str, counter: int) -> str:
    pad = '=' * ((8 - len(secret) % 8) % 8)
    key = _b64.b32decode((secret + pad).upper())
    msg = _struct.pack('>Q', counter)
    digest = _hmac.new(key, msg, _hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (_struct.unpack('>I', digest[offset:offset + 4])[0] & 0x7FFFFFFF) % 1_000_000
    return f'{code:06d}'

def totp_verify_counter(secret: str, code: str, window: int = 1):
    """Return the matched 30s counter for a valid code, else None.

    The counter is what callers persist to make codes single-use: accepting a
    code and then rejecting any counter at or below the last accepted one
    closes replay inside the +/-1 step drift window.
    """
    if not secret or not (code or '').strip().isdigit() or len(code.strip()) != 6:
        return None
    secret = decrypt_totp_secret(secret)
    if not secret:
        return None
    import time as _time
    counter = int(_time.time()) // 30
    code = code.strip()
    matched = None
    for off in range(-window, window + 1):
        expected = _totp_code(secret, counter + off)
        if _hmac.compare_digest(code, expected):
            matched = counter + off
    return matched


def totp_verify(secret: str, code: str, window: int = 1) -> bool:
    """Verify a 6-digit code; allows +/- `window` 30s steps for clock drift."""
    return totp_verify_counter(secret, code, window) is not None

def totp_provisioning_uri(secret: str, account: str, issuer: str = 'The Bottom List') -> str:
    from urllib.parse import quote as _quote
    secret = decrypt_totp_secret(secret)
    pad = '=' * ((8 - len(secret) % 8) % 8)
    return (
        f'otpauth://totp/{_quote(issuer)}:{_quote(account)}'
        f'?secret={secret}{pad}&issuer={_quote(issuer)}&algorithm=SHA1&digits=6&period=30'
    )

# ── Password trimming ─────────────────────────────────────────────────────────

def trim_pw(s: str) -> str:
    try:
        return s.encode('utf-8')[:72].decode('utf-8', 'ignore')
    except Exception:
        return s


# ── Encryption helpers (for tokens stored in DB) ──────────────────────────────

_DB_ENCRYPTION_KEY: str | None = None

def _get_db_encryption_key() -> str:
    """Dedicated key for DB-field encryption, independent of SECRET_KEY so
    rotating the session key never destroys encrypted data."""
    global _DB_ENCRYPTION_KEY
    if _DB_ENCRYPTION_KEY is not None:
        return _DB_ENCRYPTION_KEY
    import os as _os
    from flask import current_app
    try:
        env = (_os.environ.get('DB_ENCRYPTION_KEY') or '').strip()
        if env:
            _DB_ENCRYPTION_KEY = env
            return _DB_ENCRYPTION_KEY
        key_path = _os.path.join(current_app.instance_path, 'db_encryption_key.txt')
        if _os.path.exists(key_path):
            try:
                _os.chmod(key_path, 0o600)
            except Exception:
                pass
            with open(key_path, 'r', encoding='utf-8') as f:
                s = (f.read() or '').strip()
                if s:
                    _DB_ENCRYPTION_KEY = s
                    return _DB_ENCRYPTION_KEY
        generated = secrets.token_urlsafe(64)
        _os.makedirs(current_app.instance_path, mode=0o700, exist_ok=True)
        # Two workers starting together must not generate different keys and
        # each encrypt with the one that happens to be in memory. Write a
        # complete private temp file, then publish it with link(): exactly one
        # process wins, and everyone else reads the winner's key.
        tmp_path = f'{key_path}.{_os.getpid()}.{secrets.token_hex(8)}.tmp'
        fd = _os.open(tmp_path, _os.O_WRONLY | _os.O_CREAT | _os.O_EXCL, 0o600)
        chosen = ''
        try:
            with _os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(generated)
                f.flush()
                _os.fsync(f.fileno())
            try:
                _os.link(tmp_path, key_path)
                chosen = generated
            except FileExistsError:
                with open(key_path, 'r', encoding='utf-8') as f:
                    chosen = (f.read() or '').strip()
        finally:
            try:
                _os.unlink(tmp_path)
            except Exception:
                pass
        if not chosen:
            raise RuntimeError('encryption key file could not be initialized')
        _DB_ENCRYPTION_KEY = chosen
        return _DB_ENCRYPTION_KEY
    except Exception:
        # Last resort only - keeps old behaviour rather than crashing, but it
        # must be visible: a changed SECRET_KEY makes existing field data
        # unreadable, and a silent fallback hides that.
        try:
            current_app.logger.critical(
                'database encryption key unavailable; falling back to SECRET_KEY')
        except Exception:
            pass
        return (current_app.config.get('SECRET_KEY') or 'insecure-fallback')


def backup_db_encryption_key(dst_dir: str, stem: str):
    """Write the DB field key beside a database backup, owner-readable only.

    Without this, a restored database cannot decrypt TOTP seeds or API tokens.
    The backup directory itself must therefore be treated as secret material.
    """
    import os as _os
    from flask import current_app
    env = (_os.environ.get('DB_ENCRYPTION_KEY') or '').strip()
    key_path = _os.path.join(current_app.instance_path, 'db_encryption_key.txt')
    if env:
        value = env
    elif _os.path.isfile(key_path):
        with open(key_path, 'r', encoding='utf-8') as f:
            value = (f.read() or '').strip()
    else:
        return None
    if not value:
        return None
    _os.makedirs(dst_dir, mode=0o700, exist_ok=True)
    dst = _os.path.join(dst_dir, f'{stem}.key')
    fd = _os.open(dst, _os.O_WRONLY | _os.O_CREAT | _os.O_TRUNC, 0o600)
    with _os.fdopen(fd, 'w', encoding='utf-8') as f:
        f.write(value)
    return dst


def get_fernet(secret_key: str | None = None):
    import base64
    import hashlib
    from cryptography.fernet import Fernet
    if secret_key is None:
        secret_key = _get_db_encryption_key()
    key = hashlib.sha256(secret_key.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def encrypt_token(token: str) -> str:
    if not token:
        return ''
    return get_fernet().encrypt(token.encode()).decode()


def decrypt_token(encrypted: str) -> str:
    if not encrypted:
        return ''
    try:
        return get_fernet().decrypt(encrypted.encode()).decode()
    except Exception:
        return ''


_TOTP_ENC_PREFIX = 'enc1:'


# ── TOTP secrets at rest ───────────────────────────────────────────────────────
# A TOTP secret is as sensitive as a password: whoever reads it can mint valid
# codes forever. Store it encrypted with the same key as other DB secrets, and
# accept legacy plaintext rows so existing 2FA users keep working.

def encrypt_totp_secret(secret: str) -> str:
    if not secret:
        return ''
    return _TOTP_ENC_PREFIX + encrypt_token(secret)


def decrypt_totp_secret(stored: str) -> str:
    stored = (stored or '').strip()
    if not stored:
        return ''
    if stored.startswith(_TOTP_ENC_PREFIX):
        return decrypt_token(stored[len(_TOTP_ENC_PREFIX):])
    return stored  # legacy plaintext Base32 secret


def totp_secret_is_encrypted(stored: str) -> bool:
    return bool(stored) and str(stored).startswith(_TOTP_ENC_PREFIX)
