"""
blueprints/auth.py – Authentication: login, register, logout, guidelines, Discord OAuth.
"""
import uuid
import secrets
import hmac
import urllib.parse
import urllib.request
import urllib.error
import json
import time
from datetime import datetime

from flask import (Blueprint, render_template, redirect, url_for, flash,
                   request, session, abort)
from flask_login import login_user, logout_user, login_required, current_user

from config import db, bcrypt
from models import User
from auxiliary.settings_helpers import (
    needs_guidelines_acceptance, get_guidelines_url,
    get_guidelines_reset_ts
)
from auxiliary.discord_webhooks import add_site_log, discord_oauth_ready
from auxiliary.discord_webhooks import (
    get_discord_client_id, get_discord_client_secret, get_discord_redirect_uri
)
from auxiliary.throttle import (
    is_locked as totp_throttle_locked,
    register_failure as totp_throttle_failure,
    clear_failures as totp_throttle_clear,
)
from utils.security import (
    get_csrf_token, validate_csrf, verify_captcha, trim_pw,
    get_captcha_provider, get_captcha_site_key, validate_username, client_ip
)

auth_bp = Blueprint('auth', __name__)


def _safe_next(raw: str, fallback: str = '') -> str:
    """Only same-origin paths or absolute URLs on this host may be used as a
    post-login redirect; everything else falls back to the given default."""
    nxt = (raw or '').strip()
    if not nxt:
        return fallback
    # A tab or newline survives .strip() but is dropped from the Location
    # header, turning '/<tab>/host' into '//host' (open redirect) or raising a
    # ValueError on newline. Reject the whole C0 range and DEL up front.
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in nxt):
        return fallback
    if nxt.startswith('/'):
        # //host and /\\host are protocol-relative open redirects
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


# The address-based rate limit alone lets an attacker who holds the Discord
# account try codes from many addresses. Count failures on the account too.
# The counter is stored in SQLite so every worker shares one budget, and a
# restart cannot hand an attacker a fresh set of guesses.
_TOTP_FAIL_LIMIT = 10
_TOTP_FAIL_WINDOW = 900


def _totp_failure_key(user) -> str:
    try:
        ident = str(int(user.id))
    except Exception:
        ident = str(getattr(user, 'id', ''))
    return f'totp:{ident}'


def _totp_locked(user) -> bool:
    return totp_throttle_locked(_totp_failure_key(user))


def _note_totp_failure(user) -> None:
    totp_throttle_failure(
        _totp_failure_key(user),
        limit=_TOTP_FAIL_LIMIT,
        window_seconds=_TOTP_FAIL_WINDOW,
    )


def _clear_totp_failures(user) -> None:
    totp_throttle_clear(_totp_failure_key(user))


def _totp_ok(user, code: str) -> bool:
    """Verify a TOTP code and make it single-use.

    The matched 30-second counter is stored on the user; a code whose counter
    is not greater than the last accepted one is rejected. That closes replay
    inside the +/-1 step drift window (a code stays valid ~90s otherwise).
    Failures are also counted per account, not only per client address.
    """
    from utils.security import (
        totp_verify_counter, encrypt_totp_secret, decrypt_totp_secret,
        totp_secret_is_encrypted,
    )
    if _totp_locked(user):
        return False
    raw_secret = getattr(user, 'totp_secret', None)
    counter = totp_verify_counter(raw_secret, code)
    if counter is None:
        _note_totp_failure(user)
        return False
    # Claim the counter with a single conditional UPDATE. A read-check-write
    # lets two concurrent requests submit the same code and both succeed.
    from sqlalchemy import update as _sa_update, func as _sa_func
    values = {'totp_last_counter': counter}
    if raw_secret and not totp_secret_is_encrypted(raw_secret):
        # Plaintext row from before encryption: re-save it encrypted now that
        # we know the secret is valid.
        values['totp_secret'] = encrypt_totp_secret(decrypt_totp_secret(raw_secret))
    try:
        claimed = db.session.execute(
            _sa_update(User)
            .where(User.id == user.id, _sa_func.coalesce(User.totp_last_counter, 0) < counter)
            .values(**values)
        )
        if claimed.rowcount != 1:
            db.session.rollback()
            _note_totp_failure(user)
            return False
        db.session.commit()
        # The UPDATE bypassed the identity map; reload before the caller uses it.
        db.session.expire(user)
    except Exception:
        try:
            db.session.rollback()
        except Exception:
            pass
        return False
    _clear_totp_failures(user)
    return True


def _complete_pending_migration(user) -> bool:
    """Finish a magic-link migration that was paused for a 2FA code.

    The Discord identity is held in the session by the callback. Binding only
    happens after the code has been accepted, so a leaked link alone can no
    longer take over a two-factor protected account.
    """
    data = session.get('pending_migrate') or None
    session.pop('pending_migrate', None)
    if not isinstance(data, dict):
        return False
    token = str(data.get('token') or '')
    discord_id = str(data.get('discord_id') or '')
    if not token or not discord_id:
        return False
    from models import LoginLink
    link = LoginLink.query.filter_by(token=token).first()
    now = datetime.utcnow()
    if not link or link.used_at or not link.expires_at or link.expires_at < now:
        return False
    if int(link.user_id) != int(user.id):
        return False
    clash = User.query.filter(User.discord_id == discord_id, User.id != user.id).first()
    if clash:
        return False
    user.discord_id = discord_id
    user.discord_username = str(data.get('username') or '')[:100]
    user.discord_avatar = str(data.get('avatar') or '')[:100]
    if not user.discord_tag:
        user.discord_tag = str(data.get('tag') or '')[:100]
    link.used_at = now
    try:
        db.session.commit()
    except Exception:
        try:
            db.session.rollback()
        except Exception:
            pass
        return False
    add_site_log('account_link', f'{user.username} migrated to Discord via login link after 2FA.',
                 actor_user_id=user.id)
    return True


# ── Login ─────────────────────────────────────────────────────────────────────

@auth_bp.route('/login', methods=['GET'])
def login():
    """Discord-only login. Password authentication has been retired."""
    if current_user.is_authenticated:
        return redirect(url_for('main.home'))
    return render_template('login.html', captcha_provider='', captcha_site_key='', discord_oauth_ready=discord_oauth_ready())


@auth_bp.route('/register', methods=['GET'])
def register():
    """Registration happens automatically through Discord OAuth."""
    return redirect(url_for('auth.discord_login') if discord_oauth_ready() else url_for('auth.login'))


def _login_allowed(user) -> bool:
    """A disabled account may still sign in while its own scheduled deletion
    grace period is running, so that the owner can cancel it."""
    if not bool(getattr(user, 'is_disabled', False)):
        return True
    sched = getattr(user, 'scheduled_deletion_at', None)
    try:
        return bool(sched and sched > datetime.utcnow())
    except Exception:
        return False


def _set_pending_2fa(user, extra=None):
    session['pending_2fa_user_id'] = user.id
    # The pending step must not stay valid forever: a stolen session cookie
    # would otherwise sit in front of the code prompt indefinitely.
    import time as _tp
    session['pending_2fa_at'] = _tp.time()
    if extra:
        session['pending_migrate'] = extra
    else:
        # Never carry a migration payload over from an abandoned flow.
        session.pop('pending_migrate', None)


@auth_bp.route('/login/2fa', methods=['GET', 'POST'])
def verify_2fa():
    uid = session.get('pending_2fa_user_id')
    if not uid:
        return redirect(url_for('auth.login'))
    import time as _tp
    started = float(session.get('pending_2fa_at') or 0)
    if not started or (_tp.time() - started) > 600:
        session.pop('pending_2fa_user_id', None)
        session.pop('pending_2fa_at', None)
        flash('That verification session expired. Please log in again.', 'warning')
        return redirect(url_for('auth.login'))
    user = db.session.get(User, int(uid))
    if not user or not getattr(user, 'totp_secret', None):
        session.pop('pending_2fa_user_id', None)
        return redirect(url_for('auth.login'))
    if request.method == 'POST':
        from utils.security import rate_limited
        if rate_limited('2fa_verify', limit=10, window_seconds=300):
            abort(429)
        code = (request.form.get('totp_code') or '').strip()
        if _totp_ok(user, code):
            if not _login_allowed(user):
                flash('Your account has been disabled.', 'danger')
                return redirect(url_for('auth.login'))
            _complete_pending_migration(user)
            session.clear()
            login_user(user)
            import time as _t
            session['login_ts'] = _t.time()
            session.pop('pending_2fa_user_id', None)
            add_site_log('login', f'{user.username} logged in with Discord + 2FA.', actor_user_id=user.id)
            if getattr(user, 'scheduled_deletion_at', None):
                flash('Your account is scheduled for deletion. Use Cancel deletion to keep it.', 'warning')
                return redirect(url_for('profile.edit_profile'))
            return redirect(url_for('main.home'))
        flash('Invalid authenticator code.', 'danger')
        return redirect(url_for('auth.verify_2fa'))
    return render_template('verify_2fa.html')


# ── Magic-link migration (legacy accounts) ────────────────────────────────────

@auth_bp.route('/migrate/<token>')
def migrate_claim(token):
    """Landing page for an admin-generated 15-minute Discord login link."""
    from models import LoginLink
    link = LoginLink.query.filter_by(token=token).first()
    now = datetime.utcnow()
    if not link or link.used_at or not link.expires_at or link.expires_at < now:
        return render_template('migrate_claim.html', valid=False, username=None)
    user = db.session.get(User, link.user_id)
    if not user:
        return render_template('migrate_claim.html', valid=False, username=None)
    # Start the OAuth flow with the token carried through the session
    session['migrate_token'] = token
    state = uuid.uuid4().hex
    session['discord_oauth_state'] = state
    session['discord_oauth_mode'] = 'login'
    session['discord_oauth_next'] = url_for('main.home')
    params = {
        'client_id': get_discord_client_id(),
        'redirect_uri': get_discord_redirect_uri(),
        'response_type': 'code',
        'scope': 'identify',
        'state': state,
        'prompt': 'consent'
    }
    oauth_url = 'https://discord.com/api/oauth2/authorize?' + urllib.parse.urlencode(params)
    return render_template('migrate_claim.html', valid=True, username=user.username, oauth_url=oauth_url)


# ── Logout ────────────────────────────────────────────────────────────────────

@auth_bp.route('/logout', methods=['POST'])
def logout():
    # POST + CSRF: a plain GET link let any third-party page sign users out.
    logout_user()
    return redirect(url_for('main.home'))


# ── Guidelines ────────────────────────────────────────────────────────────────

@auth_bp.route('/guidelines', methods=['GET', 'POST'])
@login_required
def guidelines():
    if request.method == 'POST':
        if not (request.form.get('agree') or '').strip():
            flash('You must agree to continue.', 'danger')
            return redirect(url_for('auth.guidelines', next=request.args.get('next') or ''))
        current_user.guidelines_accepted_at = datetime.utcnow()
        db.session.commit()
        add_site_log('guidelines_accept', f'{current_user.username} accepted guidelines.', actor_user_id=current_user.id)
        return redirect(_safe_next(request.args.get('next'), url_for('main.home')))
    nxt = _safe_next(request.args.get('next'), '')
    return render_template('guidelines_accept.html', guidelines_url=get_guidelines_url(), next=nxt)


# ── Discord OAuth ─────────────────────────────────────────────────────────────

@auth_bp.route('/discord/login')
def discord_login():
    if getattr(current_user, 'is_authenticated', False):
        return redirect(url_for('main.home'))
    if not discord_oauth_ready():
        flash('Discord login is not configured.', 'danger')
        return redirect(url_for('auth.login'))
    state = uuid.uuid4().hex
    session['discord_oauth_state'] = state
    session['discord_oauth_mode'] = 'login'
    session['discord_oauth_next'] = _safe_next(request.args.get('next'), url_for('main.home'))
    params = {
        'client_id': get_discord_client_id(),
        'redirect_uri': get_discord_redirect_uri(),
        'response_type': 'code',
        'scope': 'identify',
        'state': state,
        'prompt': 'consent'
    }
    url = 'https://discord.com/api/oauth2/authorize?' + urllib.parse.urlencode(params)
    return redirect(url)


@auth_bp.route('/discord/link')
def discord_link():
    mode = (request.args.get('mode') or '').strip().lower() or 'profile'
    if not getattr(current_user, 'is_authenticated', False) and mode != 'register':
        return redirect(url_for('auth.login'))
    if not discord_oauth_ready():
        flash('Discord linking is not configured.', 'danger')
        return redirect(_safe_next(request.referrer, url_for('main.home')))
    state = uuid.uuid4().hex
    session['discord_oauth_state'] = state
    session['discord_oauth_mode'] = mode
    session['discord_oauth_next'] = _safe_next(request.args.get('next') or request.referrer, url_for('main.home'))
    params = {
        'client_id': get_discord_client_id(),
        'redirect_uri': get_discord_redirect_uri(),
        'response_type': 'code',
        'scope': 'identify',
        'state': state,
        'prompt': 'consent'
    }
    url = 'https://discord.com/api/oauth2/authorize?' + urllib.parse.urlencode(params)
    return redirect(url)


@auth_bp.route('/discord/callback')
def discord_callback():
    err = (request.args.get('error') or '').strip()
    if err:
        flash('Discord linking cancelled.', 'warning')
        return redirect(_safe_next(session.get('discord_oauth_next'), url_for('main.home')))
    code = (request.args.get('code') or '').strip()
    state = (request.args.get('state') or '').strip()
    want_state = (session.get('discord_oauth_state') or '').strip()
    if not code or not state or not want_state or not hmac.compare_digest(state, want_state):
        add_site_log('account_link_fail', 'Discord linking failed: state mismatch or missing code.',
                     actor_user_id=(current_user.id if getattr(current_user, 'is_authenticated', False) else None))
        flash('Discord linking failed.', 'danger')
        return redirect(url_for('main.home'))
    session.pop('discord_oauth_state', None)
    mode = (session.get('discord_oauth_mode') or '').strip().lower() or 'profile'
    nxt = _safe_next(session.get('discord_oauth_next'), url_for('main.home'))
    session.pop('discord_oauth_mode', None)
    session.pop('discord_oauth_next', None)
    try:
        me = _exchange_discord_code(code)
    except Exception:
        flash('Discord linking failed.', 'danger')
        return redirect(nxt)
    if not me:
        flash('Discord linking failed.', 'danger')
        return redirect(nxt)

    discord_id = str(me.get('id') or '').strip()
    username = str(me.get('username') or '').strip()
    discrim = str(me.get('discriminator') or '').strip()
    avatar = str(me.get('avatar') or '').strip()
    if not discord_id:
        flash('Discord linking failed.', 'danger')
        return redirect(nxt)
    tag = username if not discrim or discrim == '0' else f'{username}#{discrim}'

    if mode == 'login':
        u = User.query.filter(User.discord_id == discord_id).first()
        if u:
            if not _login_allowed(u):
                flash('Your account has been disabled.', 'danger')
                return redirect(url_for('auth.login'))
            # Two-factor verification applies to Discord login too. The code is
            # accepted from the form body only: a URL query parameter leaks into
            # access logs, browser history and Referer headers.
            if getattr(u, 'totp_secret', None):
                totp_code = (request.form.get('totp_code') or '').strip()
                # A redirect with no code is not a failed attempt. Counting it
                # let abandoned/repeated Discord logins exhaust the persistent
                # TOTP budget and lock the real owner out.
                if not totp_code:
                    _set_pending_2fa(u)  # retry via password form hint
                    flash('Enter your authenticator code to finish logging in.', 'warning')
                    return redirect(url_for('auth.verify_2fa'))
                if not _totp_ok(u, totp_code):
                    _set_pending_2fa(u)
                    flash('Invalid authenticator code.', 'danger')
                    return redirect(url_for('auth.verify_2fa'))
            session.clear()
            login_user(u)
            import time as _t2
            session['login_ts'] = _t2.time()
            if getattr(u, 'scheduled_deletion_at', None):
                flash('Your account is scheduled for deletion. Use Cancel deletion to keep it.', 'warning')
                return redirect(url_for('profile.edit_profile'))
            add_site_log('login', f'{u.username} logged in with Discord.', actor_user_id=u.id)
            flash('Logged in with Discord.', 'success')
            if needs_guidelines_acceptance(u):
                return redirect(url_for('auth.guidelines', next=nxt or url_for('main.home')))
            return redirect(nxt or url_for('main.home'))
        # MAGIC-LINK MIGRATION: admin-issued link binds this Discord to the
        # pre-existing legacy account instead of creating a new one.
        migrate_token = (session.get('migrate_token') or '').strip()
        if migrate_token:
            from models import LoginLink
            session.pop('migrate_token', None)
            link = LoginLink.query.filter_by(token=migrate_token).first()
            now = datetime.utcnow()
            if not link or link.used_at or not link.expires_at or link.expires_at < now:
                flash('That login link has expired or was already used. Ask an admin for a new one.', 'danger')
                return redirect(url_for('auth.login'))
            target = db.session.get(User, link.user_id)
            if not target:
                flash('Linked account no longer exists.', 'danger')
                return redirect(url_for('auth.login'))
            # A magic link is a bearer credential. Accounts protected by 2FA
            # must still present a code before the Discord binding (which grants
            # future logins) is written and the session is created.
            if getattr(target, 'totp_secret', None):
                _set_pending_2fa(target, extra={
                    'token': migrate_token,
                    'discord_id': discord_id,
                    'username': username[:100],
                    'avatar': avatar[:100],
                    'tag': tag[:100],
                })
                flash('Enter your authenticator code to finish linking this account.', 'warning')
                return redirect(url_for('auth.verify_2fa'))
            clash = User.query.filter(User.discord_id == discord_id, User.id != target.id).first()
            if clash:
                flash('That Discord is already linked to a different account.', 'warning')
                return redirect(url_for('auth.login'))
            target.discord_id = discord_id
            target.discord_username = username[:100]
            target.discord_avatar = avatar[:100]
            if not target.discord_tag:
                target.discord_tag = tag[:100]
            link.used_at = now
            db.session.commit()
            add_site_log('account_link', f'{target.username} migrated to Discord {tag} via login link.', actor_user_id=target.id)
            session.clear()
            login_user(target)
            import time as _tm
            session['login_ts'] = _tm.time()
            flash(f'Discord linked! Welcome back, {target.username}. You can log in with Discord from now on.', 'success')
            if needs_guidelines_acceptance(target):
                return redirect(url_for('auth.guidelines', next=nxt or url_for('main.home')))
            return redirect(nxt or url_for('main.home'))

        # AUTO-REGISTRATION: no account linked to this Discord -> create one
        # instantly. Original username derived from the Discord name (made
        # unique); user can change it later in profile settings.
        base_name = ''.join(ch for ch in username if ch.isalnum() or ch in ('_', '.', '-'))[:24] or 'player'
        if len(base_name) < 2 or validate_username(base_name):
            base_name = 'player'
        candidate = base_name
        suffix = 1
        while User.query.filter(db.func.lower(User.username) == candidate.lower()).first():
            candidate = f'{base_name}{suffix}'
            suffix += 1
            if suffix > 999:
                candidate = f"{base_name}{secrets.token_hex(3)}"
                break
        new_user = User(
            username=candidate,
            password='',  # Discord-only account: no password
            discord_id=discord_id,
            discord_username=username[:100],
            discord_avatar=avatar[:100],
            discord_tag=tag[:100],
            bcoins=50,
            register_ip=(client_ip() or '')[:100],
        )
        db.session.add(new_user)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            flash('Account creation failed. Please try again.', 'danger')
            return redirect(url_for('auth.login'))
        add_site_log('account_create', f'Account auto-created via Discord: {new_user.username}.', actor_user_id=new_user.id)
        session.clear()
        login_user(new_user)
        import time as _t3
        session['login_ts'] = _t3.time()
        flash(f'Welcome! Your account "{new_user.username}" is ready. You can change your display name in Settings.', 'success')
        return redirect(url_for('auth.guidelines', next=url_for('profile.edit_profile')))

    # Logged-in user manually linking a Discord account (profile settings)
    if getattr(current_user, 'is_authenticated', False):
        other = User.query.filter(User.discord_id == discord_id, User.id != current_user.id).first()
        if other:
            flash('That Discord account is already linked to another user.', 'warning')
            return redirect(url_for('profile.edit_profile'))
        current_user.discord_id = discord_id
        current_user.discord_username = username[:100]
        current_user.discord_avatar = avatar[:100]
        if not current_user.discord_tag:
            current_user.discord_tag = tag[:100]
        db.session.commit()
        add_site_log('account_link', f'{current_user.username} linked Discord {tag}.', actor_user_id=current_user.id)
        flash('Discord linked.', 'success')
        return redirect(url_for('profile.edit_profile'))

    flash('Discord linking failed.', 'danger')
    return redirect(url_for('auth.login'))


@auth_bp.route('/discord/unlink', methods=['POST'])
@login_required
def discord_unlink():
    if current_user.discord_id:
        # Password login is retired, so Discord is the only self-service way in.
        # TOTP is a second factor, not a login method, and a stored password has
        # no login route: unlinking would lock the account out. Account recovery
        # is an admin action instead.
        flash('Discord is your only login method and cannot be unlinked.', 'danger')
        return redirect(url_for('profile.edit_profile'))
    flash('No Discord account is linked.', 'info')
    return redirect(url_for('profile.edit_profile'))


def _exchange_discord_code(code: str) -> dict:
    """Exchange an OAuth2 code for user info. Returns the /users/@me dict or None."""
    base_headers = {'Accept': 'application/json', 'User-Agent': 'Mozilla/5.0'}
    token_payload = urllib.parse.urlencode({
        'client_id': get_discord_client_id(),
        'client_secret': get_discord_client_secret(),
        'grant_type': 'authorization_code',
        'code': code,
        'redirect_uri': get_discord_redirect_uri(),
        'scope': 'identify'
    }).encode('utf-8')
    token_req = urllib.request.Request(
        'https://discord.com/api/oauth2/token',
        data=token_payload,
        headers={'Content-Type': 'application/x-www-form-urlencoded', **base_headers}
    )
    with urllib.request.urlopen(token_req, timeout=8) as resp:
        token_json = json.loads(resp.read().decode('utf-8', 'ignore') or '{}')
    access = token_json.get('access_token')
    if not access:
        return None
    me_req = urllib.request.Request(
        'https://discord.com/api/users/@me',
        headers={'Authorization': f'Bearer {access}', **base_headers}
    )
    with urllib.request.urlopen(me_req, timeout=8) as resp:
        return json.loads(resp.read().decode('utf-8', 'ignore') or '{}')


# ── Account deletion (soft-delete with grace period) ──────────────────────────

from datetime import timedelta

@auth_bp.route('/profile/delete', methods=['GET', 'POST'])
@login_required
def delete_account():
    try:
        user_obj = current_user._get_current_object()
    except Exception:
        user_obj = None
    if not user_obj or not getattr(user_obj, 'id', None):
        flash('You must be logged in to delete your account.', 'danger')
        return redirect(url_for('auth.login'))
    uid = int(user_obj.id)
    uname = str(getattr(user_obj, 'username', '') or '')
    u = db.session.get(User, uid)
    if not u:
        flash('Account not found.', 'danger')
        return redirect(url_for('main.home'))
    if bool(getattr(u, 'is_admin', False)) or str(getattr(u, 'rank', '') or '') == 'admin':
        flash('Admin accounts cannot be deleted from here.', 'danger')
        return redirect(url_for('main.home'))
    if request.method == 'GET':
        return render_template('confirm_delete.html', username=uname)
    confirm = (request.form.get('confirm_username') or '').strip()
    if confirm != uname:
        flash('Username did not match. Account deletion cancelled.', 'danger')
        return redirect(url_for('profile.edit_profile'))
    grace_days = 7
    u.scheduled_deletion_at = datetime.utcnow() + timedelta(days=grace_days)
    u.is_disabled = True
    try:
        db.session.commit()
    except Exception:
        try:
            db.session.rollback()
        except Exception:
            pass
        flash('Could not schedule account deletion. Try again.', 'danger')
        return redirect(url_for('main.home'))
    logout_user()
    add_site_log('account_delete', f'Account deletion scheduled for {uname} (grace period {grace_days}d).', actor_user_id=None)
    flash(f'Your account has been disabled and will be permanently deleted in {grace_days} days. Log in within that time to cancel.', 'success')
    return redirect(url_for('main.home'))


@auth_bp.route('/profile/delete/cancel', methods=['POST'])
@login_required
def cancel_delete():
    try:
        user_obj = current_user._get_current_object()
    except Exception:
        user_obj = None
    if not user_obj or not getattr(user_obj, 'id', None):
        flash('You must be logged in to cancel deletion.', 'danger')
        return redirect(url_for('auth.login'))
    u = db.session.get(User, int(user_obj.id))
    if not u or not u.scheduled_deletion_at:
        flash('No deletion is scheduled for your account.', 'info')
        return redirect(url_for('profile.edit_profile'))
    u.scheduled_deletion_at = None
    u.is_disabled = False
    try:
        db.session.commit()
        add_site_log('account_delete', f'Account deletion cancelled for {u.username}.', actor_user_id=u.id)
        flash('Account deletion has been cancelled.', 'success')
    except Exception:
        try:
            db.session.rollback()
        except Exception:
            pass
        flash('Could not cancel deletion. Try again.', 'danger')
    return redirect(url_for('profile.edit_profile'))
