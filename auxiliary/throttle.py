"""
throttle.py - persistent per-account authentication failure counters.

The 2FA lockout used to be a process-local dict: with N Waitress workers an
attacker effectively got N times the intended number of guesses, and a restart
forgot every failure. These counters live in SQLite, which every worker already
shares, and the increment is a single atomic upsert so parallel guesses cannot
each read the same old count.
"""
import time

from sqlalchemy import case, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from config import db
from models import LoginThrottle


def is_locked(key: str) -> bool:
    """True while the stored lock for `key` has not expired."""
    try:
        row = db.session.get(LoginThrottle, key)
        if row is None:
            return False
        return int(row.locked_until or 0) > int(time.time())
    except Exception:
        try:
            db.session.rollback()
        except Exception:
            pass
        return False


def register_failure(key: str, limit: int = 10, window_seconds: int = 900) -> bool:
    """Count one failure and return whether the key is now locked.

    A window is fixed at its first failure. Once `limit` failures land inside
    the window the key stays locked until that window ends, matching the old
    rolling-window behaviour but without a Python list of timestamps.
    """
    now = int(time.time())
    cutoff = now - int(window_seconds)
    try:
        stmt = sqlite_insert(LoginThrottle).values(
            key=key,
            failures=1,
            window_started_at=now,
            locked_until=0,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[LoginThrottle.key],
            set_={
                'failures': case(
                    (LoginThrottle.window_started_at <= cutoff, 1),
                    else_=LoginThrottle.failures + 1,
                ),
                'window_started_at': case(
                    (LoginThrottle.window_started_at <= cutoff, now),
                    else_=LoginThrottle.window_started_at,
                ),
                'locked_until': case(
                    (LoginThrottle.window_started_at <= cutoff, 0),
                    else_=LoginThrottle.locked_until,
                ),
            },
        )
        db.session.execute(stmt)
        db.session.execute(
            update(LoginThrottle)
            .where(
                LoginThrottle.key == key,
                LoginThrottle.failures >= int(limit),
                LoginThrottle.locked_until == 0,
            )
            .values(locked_until=LoginThrottle.window_started_at + int(window_seconds))
        )
        db.session.commit()
        return is_locked(key)
    except Exception:
        try:
            db.session.rollback()
        except Exception:
            pass
        return False


def clear_failures(key: str) -> None:
    """Forget every recorded failure for `key` (used after a valid code)."""
    try:
        db.session.query(LoginThrottle).filter(
            LoginThrottle.key == key
        ).delete(synchronize_session=False)
        db.session.commit()
    except Exception:
        try:
            db.session.rollback()
        except Exception:
            pass
