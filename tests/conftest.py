"""Shared pytest setup.

The app reads its instance folder at import time, so point it at a throwaway
directory before importing `app`. Nothing here opens the production database.
"""
import os
import tempfile
import time
from datetime import datetime

_INSTANCE_DIR = tempfile.mkdtemp(prefix='bottomlist-tests-')
_LOG_DIR = tempfile.mkdtemp(prefix='bottomlist-test-logs-')
os.environ['BOTTOMLIST_INSTANCE_PATH'] = _INSTANCE_DIR
os.environ['BOTTOMLIST_LOG_DIR'] = _LOG_DIR
os.environ['COOKIE_SECURE'] = '0'
for _name in (
    'DISCORD_WEBHOOK_URL',
    'DISCORD_LOGS_WEBHOOK_URL',
    'DISCORD_BOT_TOKEN',
    'SECRET_KEY',
):
    os.environ[_name] = ''

import pytest

from app import app as flask_app
from config import db
from models import Setting, User


@pytest.fixture()
def app_ctx():
    """Fresh database for every test, with an app context held open."""
    with flask_app.app_context():
        db.drop_all()
        db.create_all()
        from auxiliary.schema import ensure_schema
        ensure_schema()
        db.session.add(Setting(key='auto_backup_interval_hours', value='0'))
        db.session.commit()
        yield
        db.session.remove()


@pytest.fixture()
def client(app_ctx):
    return flask_app.test_client()


def make_user(username, *, admin=False, mod=False, rank=None, **fields):
    user = User(
        username=username,
        password='not-a-real-hash',
        is_admin=admin,
        is_mod=mod,
        rank=rank or ('admin' if admin else ('mod' if mod else 'member')),
        guidelines_accepted_at=datetime.utcnow(),
        bcoins=0,
        points=0.0,
        **fields,
    )
    db.session.add(user)
    db.session.commit()
    return user


def login_as(client, user):
    """Authenticate the test client without going through the login form."""
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True
        sess['_id'] = 'test-session'
        sess['_csrf_token'] = 'testtoken'
        sess['login_ts'] = time.time()
    # The fixture keeps one app context open for the whole test, so Flask-Login
    # caches its user on `g` across requests. In production each request gets a
    # fresh context. Drop the cache so switching accounts actually switches.
    try:
        from flask import g
        g.pop('_login_user', None)
    except Exception:
        pass
    return user


def grant_rank_permissions(rank, permissions):
    import json
    db.session.add(Setting(
        key='rank_permissions',
        value=json.dumps({rank: permissions}),
    ))
    db.session.commit()
