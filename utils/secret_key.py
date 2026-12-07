"""
secret_key.py - load or create the Flask session signing key.

The key is credential material: a copy lets the holder forge a session cookie
for any account. Older installs created it world-readable, and two workers
booting together could each generate a different key and overwrite each other.
This module keeps the file at 0600 and publishes a new key atomically.
"""
import os
import secrets


def load_or_create_secret_key(instance_path: str, environ=None) -> str:
    """Return the configured secret key, creating a private one if needed.

    `SECRET_KEY` wins when set. Otherwise the key lives in
    `<instance_path>/secret_key.txt` with mode 0600. The read path repairs the
    permissions of an inherited 0644 file, and the create path uses an
    exclusive temp file plus a hard link so a concurrent worker either wins
    cleanly or reads the winner's value.
    """
    env = ((environ or os.environ).get('SECRET_KEY') or '').strip()
    if env:
        return env
    try:
        os.makedirs(instance_path, mode=0o700, exist_ok=True)
    except Exception:
        pass
    key_path = os.path.join(instance_path, 'secret_key.txt')
    try:
        if os.path.exists(key_path):
            try:
                os.chmod(key_path, 0o600)
            except Exception:
                pass
            with open(key_path, 'r', encoding='utf-8') as f:
                s = (f.read() or '').strip()
                if s:
                    return s
    except Exception:
        pass
    generated = secrets.token_urlsafe(64)
    tmp_path = f'{key_path}.{os.getpid()}.{secrets.token_hex(8)}.tmp'
    chosen = ''
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(generated)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp_path, key_path)
            chosen = generated
        except FileExistsError:
            with open(key_path, 'r', encoding='utf-8') as f:
                chosen = (f.read() or '').strip()
    except Exception:
        pass
    finally:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass
    return chosen or generated
