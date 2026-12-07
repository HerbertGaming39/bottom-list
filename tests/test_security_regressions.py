"""Regression tests for the fixes made during the security pass."""
import os
import stat
import time

from conftest import grant_rank_permissions, login_as, make_user

from config import db
from models import LoginThrottle, Page, User


def _post(client, path, **fields):
    data = {'_csrf_token': 'testtoken'}
    data.update(fields)
    return client.post(path, data=data)


# ── Maintenance shortcut ─────────────────────────────────────────────────────

def test_maintenance_shortcut_targets_its_panel(client):
    admin = make_user('admin', admin=True)
    login_as(client, admin)
    resp = client.get('/admin')
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert 'id="sec-maintenance"' in html
    assert "window.addEventListener('hashchange', revealMaintenancePanel);" in html


def test_maintenance_action_runs(client):
    admin = make_user('admin', admin=True)
    login_as(client, admin)
    resp = _post(client, '/admin/maintenance', action='prune_logs', log_days='30')
    assert resp.status_code == 302
    assert resp.headers['Location'].endswith('/admin')


def test_maintenance_requires_manage_settings(client):
    mod = make_user('mod', mod=True)
    login_as(client, mod)
    resp = _post(client, '/admin/maintenance', action='prune_logs', log_days='30')
    assert resp.status_code == 403


# ── Delegated database editor permissions ───────────────────────────────────

def test_delegated_db_editor_cannot_empty_drop_or_delete_accounts(client):
    mod = make_user('mod', mod=True)
    victim = make_user('victim')
    db.session.add(Page(title='Test', slug='test-page', body='hello'))
    db.session.commit()
    grant_rank_permissions('mod', ['access_admin', 'admin_db', 'manage_settings'])
    login_as(client, mod)

    resp = _post(client, '/admin/db/Page/operations', action='empty')
    assert resp.status_code == 302
    assert Page.query.count() == 1

    resp = _post(
        client,
        '/admin/db/Page/operations',
        action='drop',
        confirm='DROP',
        confirm2='page',
    )
    assert resp.status_code == 302
    assert Page.query.count() == 1

    victim_id = victim.id
    resp = _post(client, f'/admin/db/User/{victim_id}/delete')
    assert resp.status_code == 302
    db.session.expire_all()
    assert db.session.get(User, victim_id) is not None


def test_full_admin_can_empty_table_and_delete_account(client):
    admin = make_user('admin', admin=True)
    victim = make_user('victim')
    db.session.add(Page(title='Test', slug='test-page', body='hello'))
    db.session.commit()
    login_as(client, admin)

    resp = _post(client, '/admin/db/Page/operations', action='empty')
    assert resp.status_code == 302
    assert Page.query.count() == 0

    victim_id = victim.id
    resp = _post(client, f'/admin/db/User/{victim_id}/delete')
    assert resp.status_code == 302
    db.session.expire_all()
    assert db.session.get(User, victim_id) is None


# ── Persistent 2FA throttle ─────────────────────────────────────────────────

def test_totp_lockout_is_stored_and_shared(app_ctx):
    from blueprints.auth import _clear_totp_failures, _totp_locked, _totp_ok
    from utils.security import _totp_code, totp_generate_secret

    secret = totp_generate_secret()
    user = make_user('totp-user', totp_secret=secret)
    key = f'totp:{user.id}'

    for _ in range(10):
        assert _totp_ok(user, '00000') is False

    row = db.session.get(LoginThrottle, key)
    assert row is not None
    assert row.failures == 10
    assert row.locked_until > int(time.time())

    # The lock is read from the database, so another worker (and a restart)
    # sees the same state. A correct code is refused while the lock is active.
    db.session.expire_all()
    assert _totp_locked(user) is True
    code = _totp_code(secret, int(time.time()) // 30)
    assert _totp_ok(user, code) is False

    _clear_totp_failures(user)
    assert db.session.get(LoginThrottle, key) is None
    assert _totp_ok(user, code) is True


# ── Forwarding headers ──────────────────────────────────────────────────────

def test_forwarding_headers_cannot_choose_host_or_ip():
    from app import _DropSpoofableForwarding

    captured = {}

    def inner(environ, start_response):
        captured.update(environ)
        start_response('200 OK', [('Content-Type', 'text/plain')])
        return [b'ok']

    def start_response(status, headers, exc_info=None):
        return None

    environ = {
        'REQUEST_METHOD': 'GET',
        'PATH_INFO': '/',
        'wsgi.url_scheme': 'http',
        'HTTP_X_FORWARDED_HOST': 'evil.test',
        'HTTP_X_FORWARDED_FOR': '203.0.113.9',
        'HTTP_X_FORWARDED_PORT': '444',
        'HTTP_X_FORWARDED_PREFIX': '/evil',
        'HTTP_X_FORWARDED_PROTO': 'https',
    }
    body = b''.join(_DropSpoofableForwarding(inner)(environ, start_response))
    assert body == b'ok'
    assert 'HTTP_X_FORWARDED_HOST' not in captured
    assert 'HTTP_X_FORWARDED_FOR' not in captured
    assert 'HTTP_X_FORWARDED_PORT' not in captured
    assert 'HTTP_X_FORWARDED_PREFIX' not in captured
    # The scheme header is safe to keep: it only selects http vs https here.
    assert captured['HTTP_X_FORWARDED_PROTO'] == 'https'


# ── User settings ───────────────────────────────────────────────────────────

def test_settings_persist_and_private_profile_is_enforced(client):
    alice = make_user('alice', bio='SECRET BIO')
    login_as(client, alice)

    resp = _post(
        client,
        '/settings',
        private_profile='1',
        reduce_motion='1',
    )
    assert resp.status_code == 302

    db.session.expire_all()
    alice = db.session.get(User, alice.id)
    assert alice.private_profile is True
    assert alice.reduce_motion is True
    assert alice.show_discord_tag is False

    resp = client.get('/settings')
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert 'name="private_profile"' in html
    assert 'name="show_discord_tag"' in html
    assert 'name="reduce_motion"' in html

    resp = client.get(f'/user/{alice.id}')
    assert resp.status_code == 200
    assert 'class="reduce-motion"' in resp.get_data(as_text=True)
    assert 'SECRET BIO' in resp.get_data(as_text=True)

    viewer = make_user('viewer')
    login_as(client, viewer)
    resp = client.get(f'/user/{alice.id}')
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert 'This profile is private.' in html
    assert 'SECRET BIO' not in html

    # Staff still need the profile for moderation.
    admin = make_user('admin', admin=True)
    login_as(client, admin)
    resp = client.get(f'/user/{alice.id}')
    assert 'SECRET BIO' in resp.get_data(as_text=True)


def test_discord_tag_visibility_setting(client):
    alice = make_user(
        'alice',
        discord_id='123',
        discord_tag='alice#0001',
        private_profile=False,
        show_discord_tag=True,
    )
    viewer = make_user('viewer')
    login_as(client, viewer)

    html = client.get(f'/user/{alice.id}').get_data(as_text=True)
    assert 'alice#0001' in html

    alice.show_discord_tag = False
    db.session.commit()
    html = client.get(f'/user/{alice.id}').get_data(as_text=True)
    assert 'Discord linked' in html
    assert 'alice#0001' not in html


# ── Session key file permissions ────────────────────────────────────────────

def test_secret_key_file_is_private_and_reused(tmp_path):
    from utils.secret_key import load_or_create_secret_key

    instance = tmp_path / 'instance'
    key = load_or_create_secret_key(str(instance))
    key_path = instance / 'secret_key.txt'
    assert key_path.read_text(encoding='utf-8') == key
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600

    assert load_or_create_secret_key(str(instance)) == key
    os.chmod(key_path, 0o644)
    assert load_or_create_secret_key(str(instance)) == key
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
