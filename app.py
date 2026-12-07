"""
app.py – Application entry point.

Initialises Flask, registers all blueprints, attaches before/after-request
hooks, Jinja2 globals, error handlers and the startup / shutdown lifecycle.
"""
import atexit
import logging
import os
import shutil
import sys
import time
import traceback
import uuid

from flask import (
    redirect, url_for, request, flash, abort, session
)
from flask_login import current_user, logout_user

from config import create_app, db, login_manager
from auxiliary.schema import ensure_schema
from auxiliary.settings_helpers import (
    get_setting, has_perm, get_user_rank, rank_label,
    RANKS, PERMISSIONS, get_rank_permissions,
    get_guidelines_url, get_guidelines_reset_ts,
)

from auxiliary.discord_webhooks import announce_site_launch, announce_site_shutdown, add_site_log
from utils.security import (
    get_csrf_token, validate_csrf, add_security_headers, _csp_nonce,
    get_captcha_provider, get_captcha_site_key, _safe_redirect_target,
)

# ── Create app ─────────────────────────────────────────────────────────────────
app = create_app()
application = app          # WSGI alias


class _DropSpoofableForwarding:
    """Remove forwarding headers that must never select host or client IP.

    Older/config-local wrappers applied ProxyFix with x_host=1 and x_for=1,
    which let a request choose request.host and request.remote_addr. Strip
    those headers before any such wrapper sees them. X-Forwarded-Proto is
    retained for the scheme-only ProxyFix below.
    """
    _UNTRUSTED = (
        'HTTP_X_FORWARDED_HOST', 'HTTP_X_FORWARDED_FOR',
        'HTTP_X_FORWARDED_PORT', 'HTTP_X_FORWARDED_PREFIX',
    )

    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        for key in self._UNTRUSTED:
            environ.pop(key, None)
        return self.wsgi_app(environ, start_response)


app.wsgi_app = _DropSpoofableForwarding(app.wsgi_app)

# Cloudflare Tunnel terminates TLS and forwards X-Forwarded-Proto. Trust it for
# scheme only (never the host), so generated absolute URLs are https:// instead
# of http://. The origin port stays bound to 127.0.0.1.
from werkzeug.middleware.proxy_fix import ProxyFix
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=0, x_proto=1, x_host=0, x_port=0, x_prefix=0)
app.config.setdefault('PREFERRED_URL_SCHEME', 'https')


@app.context_processor
def _inject_csp_nonce():
    # Templates tag their inline scripts with this value; the after_request hook
    # puts the same nonce into the CSP header.
    return {'csp_nonce': _csp_nonce}

# ── Logging setup ──────────────────────────────────────────────────────────────
# Tests and alternate deployments can point logs at a writable directory.
_log_dir = (os.environ.get('BOTTOMLIST_LOG_DIR') or '').strip() or \
    os.path.join(os.path.dirname(os.path.abspath(__file__)), 'logs')
os.makedirs(_log_dir, exist_ok=True)

from logging.handlers import RotatingFileHandler
_file_handler = RotatingFileHandler(os.path.join(_log_dir, 'app.log'), maxBytes=5 * 1024 * 1024,
                                    backupCount=5, encoding='utf-8')
_file_handler.setLevel(logging.WARNING)
_file_handler.setFormatter(logging.Formatter(
    '%(asctime)s %(levelname)s %(name)s: %(message)s', datefmt='%Y-%m-%d %H:%M:%S'
))
app.logger.addHandler(_file_handler)
app.logger.setLevel(logging.WARNING)
logging.getLogger('werkzeug').addHandler(_file_handler)
logging.getLogger('waitress').addHandler(_file_handler)
# Suppress waitress queue-depth spam (logged every 5s when backlog > 0)
logging.getLogger('waitress').setLevel(logging.ERROR)


def _notify_discord_error(title: str, body: str):
    """Send an error summary to the Discord logs webhook (best-effort).
    Local filesystem paths are scrubbed before leaving the server."""
    try:
        import re as _re
        # Tracebacks on Linux reveal the container layout and mounted paths just
        # as Windows paths did; scrub both, plus anything that looks like a
        # source/database/key file path.
        body = _re.sub(r'[A-Za-z]:\\\\[^`"\\s]+', '[path]', body)
        body = _re.sub(r'(?:/[A-Za-z0-9_.-]+){2,}/?(?=[\s`"\'():]|$)', '[path]', body)
        body = _re.sub(r'/app/[^`"\s]+', '[path]', body)
        from auxiliary.discord_webhooks import send_discord_log_message
        message = f'[{title}] {body}'[:1900]
        # Never hold the error response on a webhook timeout.
        import threading as _th

        def _send_error_log():
            try:
                with app.app_context():
                    send_discord_log_message(message)
            except Exception:
                pass

        _th.Thread(target=_send_error_log, daemon=True, name='error-log').start()
    except Exception:
        pass

# ── Blueprints ─────────────────────────────────────────────────────────────────
from blueprints.auth       import auth_bp
from blueprints.main       import main_bp
from blueprints.profile    import profile_bp
from blueprints.admin      import admin_bp
# API DISCONTINUED: blueprint removed entirely (blueprints/api.py deleted).
# Roulette keeps its own /api/roulette/* routes via roulette_bp.
from blueprints.roulette   import roulette_bp
from blueprints.leaderboard import leaderboard_bp
from blueprints.shop import shop_bp

app.register_blueprint(auth_bp)
app.register_blueprint(main_bp)
app.register_blueprint(profile_bp)
app.register_blueprint(admin_bp)
app.register_blueprint(roulette_bp)
app.register_blueprint(leaderboard_bp)
app.register_blueprint(shop_bp)

# Register recap blueprint only if year recap is conceptually possible
# (the route itself guards with _year_recap_enabled())
from blueprints.recap import recap_bp
app.register_blueprint(recap_bp)

# ── Schema migrations ──────────────────────────────────────────────────────────
with app.app_context():
    from config import db as _db
    import sqlalchemy as _sa
    from models import MarketListing
    _db.create_all()
    inspector = _sa.inspect(_db.engine)
    shop_cols = {c['name'] for c in inspector.get_columns('shop_item')}
    if 'is_limited' not in shop_cols:
        _db.session.execute(_sa.text('ALTER TABLE shop_item ADD COLUMN is_limited BOOLEAN DEFAULT 0'))
        _db.session.commit()
    if 'expires_at' not in shop_cols:
        _db.session.execute(_sa.text('ALTER TABLE shop_item ADD COLUMN expires_at DATETIME'))
        _db.session.commit()
    ls_cols = {c['name'] for c in inspector.get_columns('level_submission')}
    for col, col_type in [('song_name', 'TEXT'), ('artist_name', 'TEXT'), ('song_id', 'INTEGER'), ('official_song_id', 'INTEGER'), ('thumbnail_filename', 'TEXT')]:
        if col not in ls_cols:
            _db.session.execute(_sa.text(f'ALTER TABLE level_submission ADD COLUMN {col} {col_type}'))
            _db.session.commit()
    user_cols = {c['name'] for c in inspector.get_columns('user')}
    if 'is_donor' not in user_cols:
        _db.session.execute(_sa.text('ALTER TABLE user ADD COLUMN is_donor BOOLEAN DEFAULT 0'))
        _db.session.commit()
    if 'scheduled_deletion_at' not in user_cols:
        _db.session.execute(_sa.text('ALTER TABLE user ADD COLUMN scheduled_deletion_at DATETIME'))
        _db.session.commit()
    if 'username_changed_at' not in user_cols:
        _db.session.execute(_sa.text('ALTER TABLE user ADD COLUMN username_changed_at DATETIME'))
        _db.session.commit()
    if 'totp_secret' not in user_cols:
        _db.session.execute(_sa.text('ALTER TABLE user ADD COLUMN totp_secret VARCHAR(64)'))
        _db.session.commit()
    if 'password_changed_at' not in user_cols:
        _db.session.execute(_sa.text('ALTER TABLE user ADD COLUMN password_changed_at DATETIME'))
        _db.session.commit()
    if 'display_name' not in user_cols:
        _db.session.execute(_sa.text('ALTER TABLE user ADD COLUMN display_name VARCHAR(64)'))
        _db.session.commit()
    if 'disable_reason' not in user_cols:
        _db.session.execute(_sa.text('ALTER TABLE user ADD COLUMN disable_reason VARCHAR(300)'))
        _db.session.commit()
    if 'private_profile' not in user_cols:
        _db.session.execute(_sa.text('ALTER TABLE user ADD COLUMN private_profile BOOLEAN DEFAULT 0'))
        _db.session.commit()
    if 'show_discord_tag' not in user_cols:
        _db.session.execute(_sa.text('ALTER TABLE user ADD COLUMN show_discord_tag BOOLEAN DEFAULT 1'))
        _db.session.commit()
    if 'reduce_motion' not in user_cols:
        _db.session.execute(_sa.text('ALTER TABLE user ADD COLUMN reduce_motion BOOLEAN DEFAULT 0'))
        _db.session.commit()

# ── Login manager ──────────────────────────────────────────────────────────────
from models import User

@login_manager.user_loader
def load_user(user_id):
    try:
        return db.session.get(User, int(user_id))
    except Exception:
        return None


@login_manager.unauthorized_handler
def _unauthorized():
    if request.path.startswith('/api/'):
        abort(401)
    flash('Please log in to access this page.', 'warning')
    return redirect(url_for('auth.login', next=request.url))


# ── DB bootstrap (once per process) ───────────────────────────────────────────
_db_bootstrapped = False

@app.before_request
def _bootstrap_db_once():
    global _db_bootstrapped
    if _db_bootstrapped:
        return
    try:
        db.create_all()
        ensure_schema()
    except Exception:
        pass
    try:
        announce_site_launch(app)
    except Exception:
        pass
    _db_bootstrapped = True


# ── Auto Database Backup ──────────────────────────────────────────────────────

_last_backup_check_ts = 0

def _do_auto_backup():
    """Create an automatic database backup if enough time has passed."""
    try:
        from auxiliary.settings_helpers import get_setting, set_setting
        interval_hours = int(float(str(get_setting('auto_backup_interval_hours') or '24').strip() or '0'))
    except Exception:
        interval_hours = 24
    if interval_hours <= 0:
        return
    try:
        last_ts = float(str(get_setting('last_auto_backup_ts') or '0').strip() or '0')
    except Exception:
        last_ts = 0
    now_ts = time.time()
    if last_ts and (now_ts - last_ts) < interval_hours * 3600:
        return
    try:
        dst_dir = os.path.join(app.root_path, 'backups')
        os.makedirs(dst_dir, exist_ok=True)
        uri = app.config.get('SQLALCHEMY_DATABASE_URI', '')
        if uri.startswith('sqlite:///'):
            candidate = uri.replace('sqlite:///', '', 1)
            src = candidate if os.path.isabs(candidate) else os.path.join(app.instance_path, candidate)
        else:
            src = os.path.join(app.instance_path, 'database.db')
        if not os.path.exists(src):
            return
        from datetime import datetime
        ts = datetime.utcnow().strftime('%Y-%m-%d_%H-%M-%S')
        dst = os.path.join(dst_dir, f'auto-{ts}-{uuid.uuid4().hex[:8]}.db')
        # Use SQLite's online backup API - shutil.copy2 on a live DB can
        # produce torn/corrupt copies while requests are writing.
        import sqlite3 as _sq3
        src_conn = _sq3.connect(src)
        dst_conn = _sq3.connect(dst)
        try:
            with dst_conn:
                src_conn.backup(dst_conn)
        finally:
            src_conn.close()
            dst_conn.close()
        try:
            os.chmod(dst, 0o600)
        except Exception:
            pass
        # Keep the field key with the snapshot, otherwise a restore cannot
        # decrypt TOTP seeds. The backups directory is secret material.
        try:
            from utils.security import backup_db_encryption_key
            backup_db_encryption_key(dst_dir, os.path.splitext(os.path.basename(dst))[0])
        except Exception:
            app.logger.warning('could not save the database encryption key with the backup')
        # Retention: keep only the 10 most recent backups
        try:
            _bks = sorted(
                [f for f in os.listdir(dst_dir) if f.startswith('auto-') and f.endswith('.db')],
                reverse=True,
            )
            for _old in _bks[10:]:
                for _path in (_old, os.path.splitext(_old)[0] + '.key'):
                    try:
                        os.remove(os.path.join(dst_dir, _path))
                    except Exception:
                        pass
        except Exception:
            pass
        set_setting('last_auto_backup_ts', str(now_ts))
        try:
            add_site_log('admin_action', 'Auto-backup created.', actor_user_id=None, send_to_discord=False)
        except Exception:
            pass
    except Exception:
        pass

_backup_thread = None


@app.before_request
def _try_auto_backup():
    global _last_backup_check_ts, _backup_thread
    now = time.time()
    if now - _last_backup_check_ts < 3600:
        return
    if _backup_thread is not None and _backup_thread.is_alive():
        return
    _last_backup_check_ts = now
    # A multi-megabyte online backup must not stall a user's request. The SQLite
    # backup API is safe while the site keeps writing.
    import threading as _th

    def _run_backup():
        try:
            with app.app_context():
                _do_auto_backup()
        except Exception:
            pass

    _backup_thread = _th.Thread(target=_run_backup, daemon=True, name='auto-backup')
    _backup_thread.start()


# ── Rate limiting ──────────────────────────────────────────────────────────────
from utils.security import rate_limited

@app.before_request
def _rate_limit_requests():
    if request.path.startswith('/api/'):
        if rate_limited('api', limit=60, window_seconds=60):
            abort(429)
        return
    if request.method == 'POST':
        if request.endpoint in ('auth.login', 'auth.register'):
            if rate_limited(f'ep:{request.endpoint}', limit=10, window_seconds=60):
                abort(429)
        elif request.endpoint == 'auth.discord_callback':
            if rate_limited('ep:auth.discord_callback', limit=10, window_seconds=60):
                abort(429)
        else:
            if rate_limited('post', limit=90, window_seconds=60):
                abort(429)


# ── CSRF ───────────────────────────────────────────────────────────────────────
@app.before_request
def _enforce_csrf():
    # Every unsafe method needs a token, not just POST. A route declared
    # without methods=[...] answers GET, and the token check would be skipped.
    if request.method not in ('GET', 'HEAD', 'OPTIONS', 'TRACE'):
        if not validate_csrf():
            try:
                flash('Security check failed. Please refresh the page and try again.', 'danger')
                # Raw Referer is attacker-controlled: pin to this origin.
                return redirect(_safe_redirect_target(request.referrer, url_for('main.home')))
            except Exception:
                abort(403)


# ── Security headers ───────────────────────────────────────────────────────────
@app.after_request
def _security_headers(resp):
    return add_security_headers(resp)


# ── Request timing ─────────────────────────────────────────────────────────────
@app.before_request
def _start_timer():
    request._start_time = time.monotonic()

@app.after_request
def _log_request(resp):
    if getattr(request, '_start_time', None):
        elapsed = time.monotonic() - request._start_time
        if request.path.startswith('/api/'):
            _log_api_call(resp, elapsed)
        elif elapsed > 5.0 or resp.status_code >= 500:
            app.logger.warning('%s %s %s %.2fs', request.method, request.path, resp.status_code, elapsed)
    return resp


# ── API logging ────────────────────────────────────────────────────────────────
# Query-string values can carry tokens or passwords, so redact by key name.
_API_LOG_REDACT = ('token', 'password', 'secret', 'key', 'csrf', 'state')


def _api_query_summary() -> str:
    try:
        parts = []
        total = 0
        for key, value in request.args.items():
            if any(marker in key.lower() for marker in _API_LOG_REDACT):
                shown = '[redacted]'
            else:
                shown = str(value).replace('\n', ' ').replace('\r', ' ')[:80]
            segment = f'{key}={shown}'
            if total + len(segment) > 300:
                parts.append('…')
                break
            parts.append(segment)
            total += len(segment) + 2
        return ', '.join(parts)
    except Exception:
        return ''


def _api_error_detail(resp) -> str:
    try:
        data = resp.get_json(silent=True)
        if isinstance(data, dict):
            for key in ('error', 'message', 'detail'):
                value = data.get(key)
                if value:
                    return str(value).replace('\n', ' ')[:200]
    except Exception:
        pass
    return ''


def _current_actor_id():
    try:
        if getattr(current_user, 'is_authenticated', False):
            return current_user.id
    except Exception:
        pass
    return None


def _log_api_call(resp, elapsed):
    """Write a detailed api_call entry for meaningful API traffic.

    Successful polling GETs (roulette room state runs every two seconds) are
    skipped; writes, errors and slow requests are always recorded.
    """
    try:
        method = (request.method or 'GET').upper()
        if method in ('GET', 'HEAD') and resp.status_code < 400 and elapsed <= 2.0:
            return
        actor_id = _current_actor_id()
        bits = [f'{method} {request.path} -> {resp.status_code} in {elapsed:.2f}s']
        if request.endpoint:
            bits.append(f'endpoint={request.endpoint}')
        query = _api_query_summary()
        if query:
            bits.append(f'query: {query}')
        if actor_id:
            try:
                username = getattr(current_user, 'username', '') or ''
                rank = getattr(current_user, 'rank', '') or ''
                bits.append(f'user={username} (id={actor_id}, rank={rank})')
            except Exception:
                bits.append(f'user_id={actor_id}')
        else:
            bits.append('user=anonymous')
        try:
            from utils.security import client_ip
            ip = client_ip()
        except Exception:
            ip = ''
        if ip:
            bits.append(f'ip={ip}')
        error = _api_error_detail(resp)
        if error:
            bits.append(f'error={error}')
        add_site_log('api_call', ' | '.join(bits), actor_user_id=actor_id,
                     send_to_discord=False)
    except Exception as exc:
        try:
            app.logger.error('api log write failed: %s: %s', type(exc).__name__, exc)
        except Exception:
            pass


# ── Last-seen heartbeat ────────────────────────────────────────────────────────
from datetime import datetime, timezone

@app.before_request
def _touch_last_seen_at():
    if request.endpoint in ('static',):
        return
    if not getattr(current_user, 'is_authenticated', False):
        return
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    try:
        last = float(session.get('last_seen_ping_ts') or 0)
    except Exception:
        last = 0
    if last and (now.timestamp() - last) < 120:
        return
    try:
        current_user.last_seen_at = now
        db.session.commit()
        session['last_seen_ping_ts'] = now.timestamp()
    except Exception:
        try:
            db.session.rollback()
        except Exception:
            pass


# ── Guidelines / account-disabled enforcement ──────────────────────────────────
def _needs_guidelines_acceptance(user) -> bool:
    try:
        accepted_at = getattr(user, 'guidelines_accepted_at', None)
    except Exception:
        accepted_at = None
    if not accepted_at:
        return True
    reset_ts = get_guidelines_reset_ts()
    if not reset_ts:
        return False
    try:
        reset_dt = datetime.fromtimestamp(reset_ts, tz=timezone.utc).replace(tzinfo=None)
    except Exception:
        return False
    return accepted_at < reset_dt


# ── Process scheduled account deletions (throttled) ────────────────────────────

_last_deletion_check_ts = 0

@app.before_request
def _process_scheduled_deletions():
    global _last_deletion_check_ts
    now = time.time()
    if now - _last_deletion_check_ts < 300:
        return
    _last_deletion_check_ts = now
    from models import User, delete_user_and_dependents
    from datetime import datetime as _dt
    now_dt = _dt.utcnow()
    try:
        overdue = User.query.filter(
            User.scheduled_deletion_at.isnot(None),
            User.scheduled_deletion_at <= now_dt
        ).all()
        for u in overdue:
            uname = str(getattr(u, 'username', '') or '')
            try:
                delete_user_and_dependents(u)
                add_site_log('account_delete', f'Scheduled deletion processed for {uname}.', actor_user_id=None)
            except Exception:
                try:
                    db.session.rollback()
                except Exception:
                    pass
    except Exception:
        try:
            db.session.rollback()
        except Exception:
            pass


def _private_upload_account_ok() -> bool:
    """Private uploads still require a current, enabled account session."""
    if not getattr(current_user, 'is_authenticated', False):
        return False
    if bool(getattr(current_user, 'is_disabled', False)):
        return False
    changed = getattr(current_user, 'password_changed_at', None)
    issued = session.get('login_ts')
    if changed and issued:
        try:
            from datetime import timezone as _tz
            changed_ts = changed.replace(tzinfo=_tz.utc).timestamp() if getattr(changed, 'tzinfo', None) is None else changed.timestamp()
            if float(issued) < changed_ts:
                return False
        except (TypeError, ValueError, AttributeError):
            return False
    return True


@app.before_request
def _protect_private_uploads():
    """Do not let the default /static route bypass upload authorization."""
    prefix = '/static/'
    if not request.path.startswith(prefix):
        return
    rel = request.path[len(prefix):]
    parts = [part for part in rel.split('/') if part not in ('', '.')]
    if '..' in parts:
        abort(404)
    if len(parts) != 2:
        return
    folder, filename = parts
    if folder not in ('pending_songs', 'vc_proofs', 'record_proofs'):
        return
    if not filename or filename in ('.', '..') or '/' in filename or chr(92) in filename or chr(0) in filename:
        abort(404)

    if folder == 'pending_songs':
        if not _private_upload_account_ok() or not has_perm(current_user, 'moderate_submissions'):
            abort(403)
        return

    from models import Record
    record = Record.query.filter(db.or_(
        Record.proof_image_filename == filename,
        Record.vc_proof_filename == filename,
    )).first()
    if not record:
        abort(404)
    if folder == 'vc_proofs' and record.vc_proof_filename != filename:
        abort(404)
    if folder == 'record_proofs' and record.proof_image_filename != filename:
        abort(404)

    owner_id = int(getattr(record, 'user_id', 0) or 0)
    viewer_id = int(getattr(current_user, 'id', 0) or 0) if getattr(current_user, 'is_authenticated', False) else 0
    is_owner = bool(viewer_id and owner_id and viewer_id == owner_id)
    if folder == 'record_proofs' and str(getattr(record, 'status', '') or '').lower() == 'approved':
        return
    if _private_upload_account_ok() and (is_owner or has_perm(current_user, 'moderate_records')):
        return
    abort(403)


@app.before_request
def _enforce_account_state_and_guidelines():
    if request.endpoint in ('static',):
        return
    if not getattr(current_user, 'is_authenticated', False):
        return
    # SECURITY: invalidate sessions issued before a password/2FA change
    try:
        _pw_changed = getattr(current_user, 'password_changed_at', None)
        if _pw_changed and session.get('login_ts'):
            import time as _t2
            from datetime import timezone as _tz
            # The column is naive UTC. .timestamp() on a naive datetime uses the
            # server's local timezone, so a non-UTC host invalidated the wrong
            # sessions. Interpret it explicitly as UTC.
            if getattr(_pw_changed, 'tzinfo', None) is None:
                changed_ts = _pw_changed.replace(tzinfo=_tz.utc).timestamp()
            else:
                changed_ts = _pw_changed.timestamp()
            if float(session.get('login_ts')) < changed_ts:
                logout_user()
                flash('Your password or security settings changed. Please log in again.', 'warning')
                return redirect(url_for('auth.login'))
    except Exception:
        pass
    try:
        if bool(getattr(current_user, 'is_disabled', False)):
            from datetime import datetime as _dtnow
            sched = getattr(current_user, 'scheduled_deletion_at', None)
            pending_cancel = False
            if sched:
                try:
                    pending_cancel = sched > _dtnow.utcnow()
                except Exception:
                    pending_cancel = False
            if pending_cancel:
                # Grace period: allow ONLY cancellation-related endpoints.
                allowed = ('profile.edit_profile', 'auth.cancel_delete', 'auth.logout', 'static')
                if request.endpoint in allowed:
                    return
                flash('Your account is scheduled for deletion. Cancel below to keep it.', 'warning')
                return redirect(url_for('profile.edit_profile'))
            logout_user()
            _reason = getattr(current_user, 'disable_reason', None)
            if _reason:
                flash('Your account has been disabled. Reason: ' + str(_reason), 'danger')
            else:
                flash('Your account has been disabled.', 'danger')
            return redirect(url_for('auth.login'))
    except Exception:
        pass
    if not _needs_guidelines_acceptance(current_user):
        return
    if request.endpoint in ('auth.guidelines', 'auth.logout'):
        return
    nxt = request.full_path if (request.query_string or b'') else request.path
    return redirect(url_for('auth.guidelines', next=nxt))


# ── Jinja2 globals & context processors ───────────────────────────────────────
app.jinja_env.globals['csrf_token']          = get_csrf_token
app.jinja_env.globals['get_setting']         = get_setting
app.jinja_env.globals['get_captcha_provider'] = get_captcha_provider
app.jinja_env.globals['get_captcha_site_key'] = get_captcha_site_key

# REMOVED: 'evaluate' template filter (rendered arbitrary strings as Jinja
# templates with full context = SSTI/RCE footgun). Do not re-add. If dynamic
# content rendering is ever needed, use a strict allowlist sanitizer instead.


def _setting_truthy(key: str) -> bool:
    raw = str(get_setting(key) or '').strip().lower()
    return raw in ('1', 'true', 'yes', 'on')


@app.context_processor
def _inject_rank_helpers():
    try:
        disable_thumbs = str(
            request.cookies.get('disable_thumbnails') or ''
        ).strip().lower() in ('1', 'true', 'yes', 'on')
    except Exception:
        disable_thumbs = False
    return {
        'has_perm':           has_perm,
        'user_rank':          get_user_rank,
        'rank_label':         rank_label,
        'rank_permissions':   get_rank_permissions(),
        'permission_defs':    PERMISSIONS,
        'rank_list':          [(r, rank_label(r)) for r in RANKS],
        'year_recap_enabled': _setting_truthy('year_recap_enabled'),
        'disable_thumbnails': disable_thumbs,
        'footer_discord_url': str(get_setting('footer_discord_url') or '').strip(),
        'april_fools_enabled': _setting_truthy('april_fools_enabled'),
        'current_user_avatar_url': getattr(current_user, 'avatar_url', None) if getattr(current_user, 'is_authenticated', False) else None,
    }


# ── Error handlers ─────────────────────────────────────────────────────────────
from flask import render_template
from werkzeug.exceptions import RequestEntityTooLarge


def _site_error_summary(exc) -> str:
    """One line for the site log: the error, the line that raised it, and the
    request that was being served. No full traceback and no file paths."""
    error = getattr(exc, 'original_exception', None) or exc
    name = type(error).__name__
    detail = ' '.join(str(error).split())[:300] or 'no message'
    where = ''
    try:
        frames = traceback.extract_tb(error.__traceback__)
        if frames:
            last = frames[-1]
            where = f' ({os.path.basename(last.filename)}:{last.lineno} in {last.name})'
    except Exception:
        pass
    try:
        req = f'{request.method} {request.path}'
    except Exception:
        req = ''
    return f'{name}: {detail}{where}' + (f' | {req}' if req else '')


def _write_error_site_log(exc):
    try:
        add_site_log('error', _site_error_summary(exc),
                     actor_user_id=_current_actor_id(), send_to_discord=False)
    except Exception:
        pass


@app.errorhandler(RequestEntityTooLarge)
def _handle_too_large(_e):
    flash('File too large (max 10MB).', 'danger')
    try:
        return redirect(_safe_redirect_target(request.referrer, url_for('main.home')))
    except Exception:
        return 'File too large (max 10MB).', 413


@app.errorhandler(404)
def _handle_404(_e):
    return render_template('error.html', error_code=404, error_title='Page Not Found', error_message="The page you're looking for doesn't exist."), 404


@app.errorhandler(OverflowError)
def _handle_overflow(_e):
    # Huge integers in URLs (e.g. /level/99999999999999999999) would
    # otherwise crash SQLite queries with a 500 - treat them as 404.
    return render_template('error.html', error_code=404, error_title='Page Not Found', error_message="The page you're looking for doesn't exist."), 404


@app.errorhandler(403)
def _handle_403(_e):
    return render_template('error.html', error_code=403, error_title='Access Denied', error_message="You don't have permission to access this page."), 403


@app.errorhandler(500)
def _handle_500(_e):
    try:
        db.session.rollback()
    except Exception:
        pass
    import traceback, sys
    tb = traceback.format_exc()
    app.logger.error('500 error: %s', tb)
    _write_error_site_log(_e)
    _notify_discord_error('500 Server Error', f'`{request.method} {request.path}`\n```{tb[-1500:]}```')
    return render_template('error.html', error_code=500, error_title='Server Error', error_message='Something went wrong on our end. Please try again later.'), 500


@app.errorhandler(Exception)
def _handle_uncaught(exc):
    try:
        db.session.rollback()
    except Exception:
        pass
    import traceback, sys
    tb = traceback.format_exc()
    app.logger.error('Unhandled exception: %s', tb)
    _write_error_site_log(exc)
    _notify_discord_error('Unhandled Exception', f'`{request.method} {request.path}`\n```{tb[-1500:]}```')
    return render_template('error.html', error_code=500, error_title='Server Error', error_message='Something went wrong on our end. Please try again later.'), 500


@app.errorhandler(429)
def _handle_429(_e):
    return render_template('error.html', error_code=429, error_title='Too Many Requests', error_message='Please slow down and try again shortly.'), 429


@app.errorhandler(405)
def _handle_405(_e):
    return render_template('error.html', error_code=405, error_title='Method Not Allowed', error_message='This action is not supported.'), 405


# ── Shutdown hook ──────────────────────────────────────────────────────────────
import functools
atexit.register(functools.partial(announce_site_shutdown, app))


# ── Run ────────────────────────────────────────────────────────────────────────
if __name__ == '__main__':
    import os
    _workers = os.environ.get('WAITRESS_WORKERS', '4')
    try:
        _nworkers = max(1, int(_workers))
    except Exception:
        _nworkers = 4
    import waitress
    waitress.serve(app, host='0.0.0.0', port=6890, threads=_nworkers, channel_timeout=30)
