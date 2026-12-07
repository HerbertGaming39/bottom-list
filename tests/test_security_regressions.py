"""Regression tests for the fixes made during the security pass."""
import io
import os
import stat
import time
from datetime import datetime, timedelta

from conftest import grant_rank_permissions, login_as, make_user

from config import db
from models import CustomList, Level, LevelSubmission, LoginThrottle, Page, Record, User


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
    level = Level(name='Test level', creator='creator', list_type='main', position=1,
                  video_url='https://www.youtube.com/watch?v=ok')
    db.session.add(level)
    db.session.commit()
    level_id = level.id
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

    # URL fields must go through the validated forms, not the delegated editor.
    resp = _post(client, f'/admin/db/Level/{level_id}/edit',
                 video_url='javascript:alert(document.cookie)')
    assert resp.status_code == 302
    db.session.expire_all()
    assert db.session.get(Level, level_id).video_url == 'https://www.youtube.com/watch?v=ok'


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

# ── Admin-supplied links ────────────────────────────────────────────────────

def test_admin_rejects_javascript_links(client):
    admin = make_user('admin', admin=True)
    victim = make_user('victim')
    level = Level(name='Link level', creator='creator', list_type='main', is_verified=True, position=1)
    db.session.add(level)
    db.session.commit()
    record = Record(user_id=victim.id, level_id=level.id, status='pending', video_url='')
    db.session.add(record)
    db.session.commit()
    login_as(client, admin)

    resp = _post(client, '/admin/custom-lists', action='add', name='Bad list', url='javascript:alert(1)')
    assert resp.status_code == 302
    assert CustomList.query.count() == 0

    resp = _post(
        client,
        f'/admin/edit_record/{record.id}',
        status='pending',
        device='pc',
        video_url='javascript:alert(1)',
        comment='',
    )
    assert resp.status_code == 302
    db.session.expire_all()
    assert db.session.get(Record, record.id).video_url == ''


# ── Level-submission metadata ───────────────────────────────────────────────

def test_level_submission_keeps_list_and_verification_metadata(client, monkeypatch):
    import blueprints.profile as profile_module

    monkeypatch.setattr(profile_module, 'verify_captcha', lambda: True)
    submitter = make_user('submitter')
    login_as(client, submitter)

    resp = _post(
        client,
        '/submit/level',
        name='Challenge Level',
        video_url='https://www.youtube.com/watch?v=showcase',
        verified_video_url='https://www.youtube.com/watch?v=verification',
        is_verified='on',
        list_type='challenge',
        proposed_position='1',
        collaborators='alice, bob',
    )
    assert resp.status_code == 302
    sub = LevelSubmission.query.one()
    assert sub.list_type == 'challenge'
    assert sub.is_verified is True
    assert sub.verified_video_url == 'https://www.youtube.com/watch?v=verification'
    assert sub.collaborators == 'alice, bob'

    admin = make_user('admin', admin=True)
    login_as(client, admin)
    resp = _post(client, f'/admin/approve_level_submission/{sub.id}')
    assert resp.status_code == 302
    db.session.expire_all()
    level = Level.query.filter_by(name='Challenge Level').one()
    assert level.list_type == 'challenge'
    assert level.is_verified is True


# ── 2FA disable ─────────────────────────────────────────────────────────────

def test_2fa_disable_requires_a_fresh_code_and_invalidates_other_sessions(client):
    from utils.security import _totp_code, totp_generate_secret

    secret = totp_generate_secret()
    alice = make_user('alice', totp_secret=secret, totp_last_counter=0)
    alice.password = ''
    db.session.commit()
    login_as(client, alice)

    code = _totp_code(secret, int(time.time()) // 30)
    resp = _post(client, '/settings', action='2fa_disable', totp_code=code)
    assert resp.status_code == 302
    db.session.expire_all()
    alice = db.session.get(User, alice.id)
    assert alice.totp_secret is None
    assert alice.password_changed_at is not None


# ── Upload cleanup ──────────────────────────────────────────────────────────

def test_record_submission_removes_proof_when_vc_proof_is_missing(client, monkeypatch, tmp_path):
    import blueprints.profile as profile_module

    monkeypatch.setattr(profile_module, 'verify_captcha', lambda: True)
    monkeypatch.setitem(client.application.config, 'RECORD_PROOF_UPLOAD_FOLDER', str(tmp_path))
    monkeypatch.setitem(client.application.config, 'VC_PROOF_UPLOAD_FOLDER', str(tmp_path / 'vc'))

    def fake_save(file_storage, folder, allowed_exts, mime_prefix):
        path = tmp_path / 'proof.png'
        path.write_bytes(b'fake image')
        return 'proof.png', ''

    monkeypatch.setattr(profile_module, 'save_uploaded_file', fake_save)

    user = make_user('uploader')
    level = Level(name='Below top 30', creator='creator', list_type='main', is_verified=True, position=31)
    db.session.add(level)
    db.session.commit()
    login_as(client, user)

    resp = _post(
        client,
        '/submit/record',
        level_id=level.id,
        list_type='main',
        rating_deco='5',
        rating_gameplay='5',
        rating_difficulty='5',
        beaten_on_vc='1',
        proof_image=(io.BytesIO(b'proof'), 'proof.png'),
    )
    assert resp.status_code == 302
    assert not (tmp_path / 'proof.png').exists()
    assert Record.query.count() == 0

def test_private_profile_hides_leaderboard_details(client):
    alice = make_user('alice', private_profile=True)
    viewer = make_user('viewer')
    level = Level(name='Private level', creator='creator', list_type='main', is_verified=True, position=1)
    db.session.add(level)
    db.session.commit()
    db.session.add(Record(user_id=alice.id, level_id=level.id, status='approved', video_url='https://www.youtube.com/watch?v=proof'))
    db.session.commit()

    login_as(client, viewer)
    assert client.get(f'/leaderboard/user/{alice.id}/details').status_code == 404

    login_as(client, alice)
    resp = client.get(f'/leaderboard/user/{alice.id}/details')
    assert resp.status_code == 200
    assert 'Private level' in resp.get_data(as_text=True)

    admin = make_user('admin', admin=True)
    login_as(client, admin)
    assert client.get(f'/leaderboard/user/{alice.id}/details').status_code == 200


# ── Private uploads must not bypass auth through /static ──────────────────────

def test_private_upload_static_paths_require_authorization(client):
    import os
    from app import app as flask_app

    owner = make_user('upload_owner')
    other = make_user('upload_other')
    mod = make_user('upload_mod', mod=True)
    level = Level(name='Upload test level', creator='creator', list_type='main',
                  position=1, video_url='https://www.youtube.com/watch?v=ok')
    db.session.add(level)
    db.session.commit()

    vc_name = '_test_private_vc_proof.png'
    pending_proof = '_test_pending_record_proof.png'
    approved_proof = '_test_approved_record_proof.png'
    pending_song = '_test_pending_song.mp3'
    written = []
    try:
        for folder, name in (
            ('vc_proofs', vc_name),
            ('record_proofs', pending_proof),
            ('record_proofs', approved_proof),
            ('pending_songs', pending_song),
        ):
            path = os.path.join(flask_app.static_folder, folder, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'wb') as fh:
                fh.write(b'test')
            written.append(path)

        pending = Record(user_id=owner.id, level_id=level.id, status='pending',
                         proof_image_filename=pending_proof,
                         vc_proof_filename=vc_name)
        approved = Record(user_id=other.id, level_id=level.id, status='approved',
                          proof_image_filename=approved_proof)
        db.session.add_all([pending, approved])
        db.session.commit()

        # VC proof images are verification evidence for staff, never public.
        assert client.get(f'/static/vc_proofs/{vc_name}').status_code == 403
        login_as(client, owner)
        assert client.get(f'/static/vc_proofs/{vc_name}').status_code == 200
        login_as(client, other)
        assert client.get(f'/static/vc_proofs/{vc_name}').status_code == 403
        login_as(client, mod)
        assert client.get(f'/static/vc_proofs/{vc_name}').status_code == 200

        # Pending record proofs are owner/staff only; approved proofs stay public.
        assert client.get(f'/static/record_proofs/{pending_proof}').status_code == 200
        assert client.get(f'/static/record_proofs/{approved_proof}').status_code == 200
        login_as(client, other)
        assert client.get(f'/static/record_proofs/{pending_proof}').status_code == 403
        login_as(client, owner)
        assert client.get(f'/static/record_proofs/{pending_proof}').status_code == 200

        # Unreviewed songs are staff-only previews.
        assert client.get(f'/static/pending_songs/{pending_song}').status_code == 403
        login_as(client, mod)
        assert client.get(f'/static/pending_songs/{pending_song}').status_code == 200

        # Dot-segment tricks must not select a protected folder.
        login_as(client, other)
        assert client.get('/static/vc_proofs/..%2frecord_proofs/' + approved_proof).status_code == 404

        # A disabled owner still cannot use an old session on private uploads.
        owner.is_disabled = True
        db.session.commit()
        login_as(client, owner)
        assert client.get(f'/static/vc_proofs/{vc_name}').status_code == 403
    finally:
        for path in written:
            try:
                os.remove(path)
            except OSError:
                pass


# ── Admin ban and delegated user-edit safeguards ──────────────────────────────

def test_admin_disable_clears_stale_deletion_schedule(client):
    admin = make_user('ban_admin', admin=True)
    target = make_user('ban_target')
    target.scheduled_deletion_at = datetime.utcnow() + timedelta(days=7)
    target.is_disabled = False
    db.session.commit()

    login_as(client, admin)
    resp = _post(client, f'/admin/toggle_disabled/{target.id}', reason='abuse')
    assert resp.status_code == 302
    db.session.expire_all()
    target = db.session.get(User, target.id)
    assert target.is_disabled is True
    assert target.scheduled_deletion_at is None


def test_admin_editor_disable_clears_stale_deletion_schedule(client):
    admin = make_user('edit_admin', admin=True)
    target = make_user('edit_target')
    target.scheduled_deletion_at = datetime.utcnow() + timedelta(days=7)
    target.is_disabled = True
    db.session.commit()

    login_as(client, admin)
    resp = _post(client, f'/admin/users/{target.id}/edit',
                 username=target.username, is_disabled='1', disable_reason='abuse')
    assert resp.status_code == 302
    db.session.expire_all()
    target = db.session.get(User, target.id)
    assert target.is_disabled is True
    assert target.scheduled_deletion_at is None


def test_manage_users_holder_cannot_change_own_currency(client):
    member = make_user('self_manager')
    grant_rank_permissions('member', ['access_admin', 'manage_users'])
    login_as(client, member)

    resp = _post(client, f'/admin/users/{member.id}/edit',
                 username=member.username, points='999', bcoins='999')
    assert resp.status_code == 302
    db.session.expire_all()
    member = db.session.get(User, member.id)
    assert float(member.points or 0) == 0.0
    assert int(member.bcoins or 0) == 0
