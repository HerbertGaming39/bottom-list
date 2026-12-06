"""
blueprints/roulette.py - Roulette single-player and multiplayer room API.

Rooms live in memory (one process). Filters use list position ranges instead of
fixed "top N" buckets, platformer levels are selectable, and tags come from the
level table so nothing on the site is missing from the picker.
"""
import math
import os
import secrets
import string
import threading
import time
import uuid

from flask import Blueprint, current_app, jsonify, request, session, url_for
from flask_login import current_user

from config import db
from models import Level, User
from utils.security import save_uploaded_file, _ALLOWED_IMAGE_EXTS

roulette_bp = Blueprint('roulette', __name__)

ROULETTE_ROOMS: dict = {}
ROULETTE_ROOMS_LOCK = threading.Lock()

LIST_TYPES = ('main', 'challenge', 'platformer')
VERIFIED_MODES = ('verified', 'unverified', 'both')
MODES = ('beat', 'percent')
GAMES = ('classic', 'gun')
DEFAULT_LIVES = 3

# A player is dropped from a room when they stop polling for this long. The page
# polls every ~2s, so this only removes closed tabs.
PLAYER_TIMEOUT_SECONDS = 45
ROOM_IDLE_SECONDS = 6 * 60 * 60
MAX_PLAYERS = 64

ROULETTE_TAGS = [
    '2.1', '2.2', 'Medium', 'Long', 'XL', 'XXL+', 'Ship', 'Cube', 'Wave',
    'Robot', 'UFO', 'Spider', 'Swing Copter', 'Dual', 'Timings', 'Memory',
    'Nerve Control', 'Slow Paced', 'Fast Paced', 'High CPS', 'Chokepoints',
    'buffer click abuse', 'buffer click', 'ball', 'spam', 'unballanced',
    'Click Pattern', 'Consistency', 'Low Refresh Friendly', 'NONG', 'Precision',
    'Unbalanced',
]

_TAG_CACHE = {'at': 0.0, 'tags': []}


# ── Helpers ───────────────────────────────────────────────────────────────────

def all_roulette_tags():
    """Canonical tags first, then any tag that exists on a level but isn't listed."""
    now = time.time()
    if _TAG_CACHE['tags'] and now - _TAG_CACHE['at'] < 300:
        return list(_TAG_CACHE['tags'])
    seen = set()
    ordered = []

    def add(raw):
        text = str(raw or '').strip()
        if not text or text.lower() in seen:
            return
        seen.add(text.lower())
        ordered.append(text)

    for tag in ROULETTE_TAGS:
        add(tag)
    try:
        extra = []
        for (categories,) in db.session.query(Level.categories).distinct().all():
            for part in str(categories or '').split(','):
                part = part.strip()
                if part and part.lower() not in seen:
                    extra.append(part)
        for tag in sorted(extra, key=lambda s: s.lower()):
            add(tag)
    except Exception:
        pass
    _TAG_CACHE['tags'] = ordered
    _TAG_CACHE['at'] = now
    return list(ordered)


def _parse_tags(raw):
    allowed = {t.lower(): t for t in all_roulette_tags()}
    out = []
    seen = set()
    for tag in (raw or []):
        key = str(tag or '').strip().lower()
        if key in allowed and key not in seen:
            out.append(allowed[key])
            seen.add(key)
    return out


def _level_tag_set(level):
    tags = set()
    for part in str(level.categories or '').split(','):
        part = part.strip()
        if part:
            tags.add(part.lower())
    return tags


def _require_user():
    if not getattr(current_user, 'is_authenticated', False):
        return None, ('login_required', 401)
    if bool(getattr(current_user, 'is_disabled', False)):
        return None, ('forbidden', 403)
    return current_user, None


def _clean_category(category):
    category = (category or 'all').lower()
    return category if category in ('all',) + LIST_TYPES else 'all'


def _clean_verified(verified_mode):
    verified_mode = (verified_mode or 'verified').lower()
    return verified_mode if verified_mode in VERIFIED_MODES else 'verified'


def _clean_mode(mode):
    mode = (mode or 'beat').lower()
    return mode if mode in MODES else 'beat'


def _to_int(value, default=0, low=0, high=10 ** 6):
    try:
        return max(low, min(high, int(float(value))))
    except Exception:
        return default


def _to_bool(value):
    if isinstance(value, bool):
        return value
    return str(value or '').strip().lower() in ('1', 'true', 'yes', 'on')


def _position_range(top_min, top_max):
    top_min = _to_int(top_min, 0)
    top_max = _to_int(top_max, 0)
    if top_min and top_max and top_max < top_min:
        top_min, top_max = top_max, top_min
    return top_min, top_max


def _ids_for_room(category='all', verified_mode='verified', tags=None, top_min=0, top_max=0):
    category = _clean_category(category)
    verified_mode = _clean_verified(verified_mode)
    top_min, top_max = _position_range(top_min, top_max)
    q = Level.query
    if category != 'all':
        q = q.filter(Level.list_type == category)
    if verified_mode == 'verified':
        q = q.filter(Level.is_verified.is_(True))
    elif verified_mode == 'unverified':
        q = q.filter(Level.is_verified.is_(False))
    if top_min > 0:
        q = q.filter(Level.position.isnot(None), Level.position >= top_min)
    if top_max > 0:
        q = q.filter(Level.position.isnot(None), Level.position <= top_max)
    levels = q.all()
    want = {t.lower() for t in _parse_tags(tags)}
    if want:
        levels = [lv for lv in levels if _level_tag_set(lv) & want]
    return [lv.id for lv in levels]


def _levels_for_ids(ids):
    if not ids:
        return []
    levels = Level.query.filter(Level.id.in_(ids)).all()
    by_id = {lv.id: lv for lv in levels}
    return [by_id[i] for i in ids if i in by_id]


def _level_payload(level):
    if not level:
        return None
    return {
        'id': level.id,
        'gd_level_id': level.gd_level_id,
        'name': level.name,
        'creator': level.creator,
        'position': level.position,
        'list_type': level.list_type,
        'video_url': level.video_url,
    }


def _single_settings_key(category, verified_mode, tags, top_min, top_max):
    tag_key = ','.join(sorted(t.lower() for t in _parse_tags(tags)))
    return f'{_clean_category(category)}|{_clean_verified(verified_mode)}|{top_min}|{top_max}|{tag_key}'


def _request_player(payload_player_id, payload_player_name):
    try:
        if getattr(current_user, 'is_authenticated', False):
            return f"user:{int(getattr(current_user, 'id', 0) or 0)}", str(getattr(current_user, 'username', '') or '')
    except Exception:
        pass
    # Guest identity is minted and kept server-side. It used to come from the
    # payload, so anyone in a room could re-join under another guest's id and
    # act as them (spin, kick, reconfigure or own the room).
    pid = (session.get('roulette_guest_id') or '').strip()
    if not pid.startswith('guest:'):
        pid = 'guest:' + secrets.token_hex(16)
        session['roulette_guest_id'] = pid
    supplied_name = (payload_player_name or '').strip()[:32]
    if supplied_name:
        session['roulette_guest_name'] = supplied_name
    name = supplied_name or (session.get('roulette_guest_name') or 'Guest')
    return pid, name


def _new_room_code():
    alphabet = string.ascii_uppercase + string.digits
    while True:
        code = ''.join(secrets.choice(alphabet) for _ in range(6))
        if code not in ROULETTE_ROOMS:
            return code


def _is_staff():
    try:
        if not getattr(current_user, 'is_authenticated', False):
            return False
        # Use the shared rank helper: the raw rank column ignores is_admin and
        # any rank_permissions configuration.
        from auxiliary.settings_helpers import get_user_rank
        return get_user_rank(current_user) in ('mod', 'elder_moderator', 'admin')
    except Exception:
        return False


# ── Room presence ─────────────────────────────────────────────────────────────

def _player_state(room):
    state = room.get('player_state')
    if not isinstance(state, dict):
        state = {}
        room['player_state'] = state
    return state


def _touch_player(room, player_id, player_name, now_ts):
    pid = (player_id or '').strip()[:64] or uuid.uuid4().hex
    name = (player_name or '').strip()[:32] or 'Player'
    players = list(room.get('players') or [])
    found = False
    for player in players:
        if player.get('id') == pid:
            player['name'] = name
            player['last_seen'] = now_ts
            found = True
            break
    if not found:
        players.append({'id': pid, 'name': name, 'last_seen': now_ts})
    room['players'] = players[:MAX_PLAYERS]
    return pid


def _prune_players(room, now_ts):
    """Drop players whose tab stopped polling; hand ownership to someone present."""
    cutoff = now_ts - PLAYER_TIMEOUT_SECONDS
    keep = []
    dropped = []
    for player in (room.get('players') or []):
        try:
            last_seen = float(player.get('last_seen') or 0)
        except Exception:
            last_seen = 0
        if last_seen >= cutoff:
            keep.append(player)
        else:
            dropped.append(player)
    if not dropped:
        return
    state = _player_state(room)
    dropped_ids = {p.get('id') for p in dropped}
    for pid in dropped_ids:
        state.pop(pid, None)
    room['players'] = keep
    if (room.get('owner_player_id') or '') in dropped_ids:
        room['owner_player_id'] = keep[0].get('id') if keep else ''
    if _clean_game(room.get('game')) == 'gun':
        rs = _gun_state(room)
        if (rs.get('shot_player_id') or '') in dropped_ids:
            _gun_clear_shot(room)
        else:
            _gun_check_winner(room)


def _public_players(room):
    owner_pid = room.get('owner_player_id') or ''
    state = _player_state(room)
    gun = _clean_game(room.get('game')) == 'gun'
    rs = _gun_state(room) if gun else None
    rows = []
    for player in (room.get('players') or []):
        pid = player.get('id') or ''
        mine = state.get(pid) or {}
        row = {
            'id': pid,
            'name': player.get('name') or 'Player',
            'is_owner': pid == owner_pid,
            'round': int(mine.get('round') or 0),
            'has_level': bool(mine.get('level_id')),
            'avatar': _player_avatar(pid),
        }
        if rs is not None:
            row['lives'] = int(rs['lives'].get(pid) or 0)
            row['out'] = pid in (rs.get('out') or [])
        rows.append(row)
    return rows


def _clean_kicked(room, now_ts):
    kicked = {pid: until for pid, until in (room.get('kicked') or {}).items() if float(until or 0) > now_ts}
    room['kicked'] = kicked
    return kicked


def _is_kicked(room, player_id, now_ts):
    return (player_id or '').strip() in _clean_kicked(room, now_ts)


def _room_cleanup(now_ts):
    """Prune idle players and delete empty or abandoned rooms."""
    for code in list(ROULETTE_ROOMS.keys()):
        room = ROULETTE_ROOMS.get(code)
        if not room:
            continue
        _prune_players(room, now_ts)
        idle = now_ts - float(room.get('updated_at') or 0)
        if not room.get('players') and idle > 60:
            del ROULETTE_ROOMS[code]
        elif idle > ROOM_IDLE_SECONDS:
            del ROULETTE_ROOMS[code]


def _room_member(room, player_id):
    return any((p.get('id') or '') == (player_id or '') for p in (room.get('players') or []))


def _is_room_owner(room, player_id):
    return bool(player_id) and (player_id or '').strip() == (room.get('owner_player_id') or '').strip()


def _roll_target(room):
    """Beat mode is always 100; percentage mode rolls a fresh target each round."""
    if _clean_mode(room.get('mode')) == 'beat':
        return 100
    return secrets.randbelow(99) + 1


def _clean_game(game):
    game = (game or 'classic').lower()
    return game if game in GAMES else 'classic'


# ── Gun Game state ────────────────────────────────────────────────────

def _gun_state(room):
    """Per-room gun state: who is under the gun, lives left, eliminated players."""
    rs = room.get('gun')
    if not isinstance(rs, dict):
        rs = {}
        room['gun'] = rs
    rs.setdefault('shot_player_id', '')
    rs.setdefault('level_id', None)
    rs.setdefault('target', 0)
    rs.setdefault('lives', {})
    rs.setdefault('out', [])
    rs.setdefault('pending', None)
    rs.setdefault('round_no', 0)
    rs.setdefault('winner', '')
    rs.setdefault('last_shot', '')
    rs.setdefault('log', [])
    lives = int(room.get('lives') or DEFAULT_LIVES)
    members = {p.get('id') for p in (room.get('players') or []) if p.get('id')}
    for pid in members:
        rs['lives'].setdefault(pid, lives)
    for pid in list(rs['lives']):
        if pid not in members:
            rs['lives'].pop(pid, None)
    rs['out'] = [pid for pid in rs['out'] if pid in members]
    return rs


def _gun_alive(room):
    rs = _gun_state(room)
    out = set(rs.get('out') or [])
    return [p for p in (room.get('players') or []) if (p.get('id') or '') and p.get('id') not in out]


def _gun_check_winner(room):
    rs = _gun_state(room)
    alive = _gun_alive(room)
    if len(alive) == 1 and len(room.get('players') or []) >= 2:
        rs['winner'] = alive[0].get('id') or ''
    return rs


def _gun_clear_shot(room, survived=False):
    rs = _gun_state(room)
    if survived:
        rs['log'].append({'player_id': rs.get('shot_player_id') or '', 'text': 'survived', 'lives_left': None})
    rs['shot_player_id'] = ''
    rs['level_id'] = None
    rs['target'] = 0
    rs['pending'] = None
    rs['log'] = rs['log'][-50:]
    _gun_check_winner(room)


def _gun_lose_life(room, player_id, reason='shot'):
    rs = _gun_state(room)
    left = max(0, int(rs['lives'].get(player_id) or 0) - 1)
    rs['lives'][player_id] = left
    if left <= 0 and player_id not in rs['out']:
        rs['out'].append(player_id)
    rs['log'].append({'player_id': player_id, 'text': reason, 'lives_left': left})
    rs['log'] = rs['log'][-50:]
    _gun_check_winner(room)
    return left


def _gun_view(room):
    """JSON-safe snapshot of the gun game for the page."""
    rs = _gun_state(room)
    state = 'idle'
    if rs.get('winner'):
        state = 'finished'
    elif rs.get('pending'):
        state = 'approval'
    elif rs.get('shot_player_id'):
        state = 'playing'
    level = db.session.get(Level, int(rs['level_id'])) if rs.get('level_id') else None
    return {
        'state': state,
        'shot_player_id': rs.get('shot_player_id') or '',
        'target': int(rs.get('target') or 0),
        'level': _level_payload(level),
        'lives': {pid: int(n) for pid, n in (rs.get('lives') or {}).items()},
        'out': list(rs.get('out') or []),
        'pending': rs.get('pending'),
        'winner': rs.get('winner') or '',
        'round_no': int(rs.get('round_no') or 0),
        'log': list(rs.get('log') or [])[-8:],
    }


def _player_avatar(player_id):
    """Avatar URL for a registered player, '' when they have none."""
    if not (player_id or '').startswith('user:'):
        return ''
    try:
        uid = int(player_id.split(':', 1)[1])
    except Exception:
        return ''
    user = db.session.get(User, uid)
    if not user:
        return ''
    url = user.avatar_url
    if url:
        return url
    if user.discord_id and user.discord_avatar:
        return f'https://cdn.discordapp.com/avatars/{user.discord_id}/{user.discord_avatar}.png?size=64'
    return ''


def _room_state_dict(code, room, player_id=None):
    state = _player_state(room)
    mine = state.get(player_id or '') or {}
    mode = _clean_mode(room.get('mode'))
    split_spins = bool(room.get('split_spins'))
    # Shared rooms read the goal from the room, split rooms from the player.
    my_round = int(mine.get('round') or 0) if split_spins else int(room.get('current_round') or 0)
    my_target = int(mine.get('target') or 0) if split_spins else int(room.get('target_percent') or 0)
    return {
        'code': code,
        # The server is authoritative for guest identity; the page adopts this
        # id on the first response and uses it for ownership checks.
        'player_id': player_id or '',
        'category': room.get('category') or 'all',
        'verified_mode': room.get('verified_mode') or 'verified',
        'tags': list(room.get('tags') or []),
        'top_min': int(room.get('top_min') or 0),
        'top_max': int(room.get('top_max') or 0),
        'is_public': bool(room.get('is_public') or False),
        'closed': bool(room.get('closed') or False),
        'game': _clean_game(room.get('game')),
        'lives': int(room.get('lives') or DEFAULT_LIVES),
        'approve': bool(room.get('approve', True)),
        'mode': mode,
        'split_spins': split_spins,
        'max_rounds': int(room.get('max_rounds') or 15),
        'max_attempts': int(room.get('max_attempts') or 10),
        'current_round': int(room.get('current_round') or 0),
        'target_percent': int(room.get('target_percent') or 100),
        'my_round': my_round,
        'my_target': my_target,
        'require_proof': bool(room.get('require_proof') or False),
        'no_repeat': bool(room.get('no_repeat') or False),
        'results': list(room.get('results') or [])[-200:],
        'owner_player_id': room.get('owner_player_id') or '',
    }


def _room_snapshot(code, room, player_id=None):
    """Full room response: state, pool, the requester's level and players."""
    ids = list(room.get('pool') or [])
    state = _player_state(room)
    mine = state.get(player_id or '') or {}
    my_level = db.session.get(Level, int(mine['level_id'])) if mine.get('level_id') else None
    shared_level = db.session.get(Level, int(room['last_level_id'])) if room.get('last_level_id') else None
    return {
        **_room_state_dict(code, room, player_id),
        'levels': [_level_payload(lv) for lv in _levels_for_ids(ids)],
        'pool_size': len(ids),
        'players': _public_players(room),
        'my_level': _level_payload(my_level),
        'last_level': _level_payload(shared_level),
        'gun': _gun_view(room) if _clean_game(room.get('game')) == 'gun' else None,
    }


# ── Single-player endpoints ───────────────────────────────────────────────────

def _solo_params(args):
    tags_raw = (args.get('tags') or '').strip()
    tags = [t for t in tags_raw.split(',') if t.strip()] if tags_raw else []
    top_min, top_max = _position_range(args.get('top_min'), args.get('top_max'))
    return _clean_category(args.get('category')), _clean_verified(args.get('verified_mode')), tags, top_min, top_max


def api_roulette_pool():
    if not getattr(current_user, 'is_authenticated', False):
        return jsonify({'error': 'login_required'}), 401
    category, verified_mode, tags, top_min, top_max = _solo_params(request.args)
    no_repeat = _to_bool(request.args.get('no_repeat'))
    key = _single_settings_key(category, verified_mode, tags, top_min, top_max)
    data = session.get('roulette_pool_v2') or {}
    pool = list(data.get('pool') or [])
    if data.get('key') != key or 'pool' not in data or (not pool and not no_repeat):
        pool = _ids_for_room(category, verified_mode, tags, top_min, top_max)
        session['roulette_pool_v2'] = {'key': key, 'pool': pool}
    return jsonify({'levels': [_level_payload(lv) for lv in _levels_for_ids(pool)], 'pool_size': len(pool)})


def api_roulette_spin():
    if not getattr(current_user, 'is_authenticated', False):
        return jsonify({'error': 'login_required'}), 401
    category, verified_mode, tags, top_min, top_max = _solo_params(request.args)
    no_repeat = _to_bool(request.args.get('no_repeat'))
    key = _single_settings_key(category, verified_mode, tags, top_min, top_max)
    data = session.get('roulette_pool_v2') or {}
    pool = list(data.get('pool') or [])
    if data.get('key') != key or 'pool' not in data or (not pool and not no_repeat):
        pool = _ids_for_room(category, verified_mode, tags, top_min, top_max)
        session['roulette_pool_v2'] = {'key': key, 'pool': pool}
    if not pool:
        return jsonify({'error': 'empty_pool'}), 400
    chosen_id = secrets.choice(pool)
    lv = db.session.get(Level, chosen_id)
    if not lv:
        session['roulette_pool_v2'] = {'key': key, 'pool': [i for i in pool if i != chosen_id]}
        return jsonify({'error': 'invalid_level'}), 404
    if no_repeat:
        session['roulette_pool_v2'] = {'key': key, 'pool': [i for i in pool if i != chosen_id]}
    return jsonify({'level': _level_payload(lv), 'pool_size': len(pool)})


def api_roulette_skip():
    if not getattr(current_user, 'is_authenticated', False):
        return jsonify({'error': 'login_required'}), 401
    try:
        payload = request.get_json(silent=True) or {}
        level_id = int(payload.get('level_id'))
    except Exception:
        return jsonify({'error': 'bad_request'}), 400
    category, verified_mode, tags, top_min, top_max = _solo_params(request.args)
    no_refill = _to_bool(request.args.get('no_refill'))
    key = _single_settings_key(category, verified_mode, tags, top_min, top_max)
    data = session.get('roulette_pool_v2') or {}
    pool = list(data.get('pool') or []) if data.get('key') == key else _ids_for_room(category, verified_mode, tags, top_min, top_max)
    if level_id in pool:
        pool = [i for i in pool if i != level_id]
    if not pool and not no_refill:
        pool = _ids_for_room(category, verified_mode, tags, top_min, top_max)
    session['roulette_pool_v2'] = {'key': key, 'pool': pool}
    return jsonify({'pool_size': len(pool)})


def api_roulette_reset():
    if not getattr(current_user, 'is_authenticated', False):
        return jsonify({'error': 'login_required'}), 401
    session.pop('roulette_pool_v2', None)
    return jsonify({'ok': True})


# ── Room endpoints ────────────────────────────────────────────────────────────

@roulette_bp.route('/api/roulette/room/create', methods=['POST'])
def roulette_room_create():
    user, err = _require_user()
    if err:
        return jsonify({'error': err[0]}), err[1]
    payload = request.get_json(silent=True) or {}
    category = _clean_category(payload.get('category'))
    verified_mode = _clean_verified(payload.get('verified_mode'))
    tags = _parse_tags(payload.get('tags') or [])
    top_min, top_max = _position_range(payload.get('top_min'), payload.get('top_max'))
    mode = _clean_mode(payload.get('mode'))
    split_spins = _to_bool(payload.get('split_spins'))
    is_public = _to_bool(payload.get('is_public'))
    ids = _ids_for_room(category, verified_mode, tags, top_min, top_max)
    if not ids:
        return jsonify({'error': 'empty_pool'}), 400
    now_ts = time.time()
    owner_token = uuid.uuid4().hex
    player_id, player_name = _request_player(payload.get('player_id'), payload.get('player_name'))
    with ROULETTE_ROOMS_LOCK:
        _room_cleanup(now_ts)
        player_id = player_id or uuid.uuid4().hex
        for existing_code, existing in list(ROULETTE_ROOMS.items()):
            if (existing.get('owner_player_id') or '') != player_id or existing.get('closed'):
                continue
            untouched = (len(existing.get('players') or []) <= 1
                         and not existing.get('results')
                         and int(existing.get('current_round') or 0) == 0
                         and not existing.get('player_state'))
            if untouched:
                del ROULETTE_ROOMS[existing_code]
                continue
            return jsonify({'error': 'room_limit'}), 400
        code = _new_room_code()
        room = {
            'pool': ids,
            'category': category,
            'verified_mode': verified_mode,
            'tags': tags,
            'top_min': top_min,
            'top_max': top_max,
            'mode': mode,
            'game': _clean_game(payload.get('game')),
            'lives': _to_int(payload.get('lives'), DEFAULT_LIVES, 1, 10),
            # A win claim comes from the player's own client and cannot be
            # verified server-side, so approval is not optional in gun mode.
            'approve': True,
            'gun': {},
            'split_spins': split_spins,
            'is_public': is_public,
            'closed': False,
            'last_level_id': None,
            'target_percent': 100 if mode == 'beat' else 0,
            'current_round': 0,
            'max_rounds': 15,
            'max_attempts': 10,
            'require_proof': False,
            'no_repeat': False,
            'results': [],
            'players': [],
            'player_state': {},
            'kicked': {},
            'owner_token': owner_token,
            'owner_player_id': '',
            'created_at': now_ts,
            'updated_at': now_ts,
        }
        pid = _touch_player(room, player_id, player_name, now_ts)
        room['owner_player_id'] = pid
        ROULETTE_ROOMS[code] = room
        snapshot = _room_snapshot(code, room, pid)
    snapshot['owner_token'] = owner_token
    return jsonify(snapshot)


@roulette_bp.route('/api/roulette/room/join', methods=['POST'])
def roulette_room_join():
    user, err = _require_user()
    if err:
        return jsonify({'error': err[0]}), err[1]
    payload = request.get_json(silent=True) or {}
    code = (payload.get('code') or '').upper().strip()
    if not code:
        return jsonify({'error': 'bad_request'}), 400
    player_id, player_name = _request_player(payload.get('player_id'), payload.get('player_name'))
    now_ts = time.time()
    with ROULETTE_ROOMS_LOCK:
        _room_cleanup(now_ts)
        room = ROULETTE_ROOMS.get(code)
        if not room:
            return jsonify({'error': 'not_found'}), 404
        if room.get('closed') and not _is_staff():
            return jsonify({'error': 'closed'}), 403
        if player_id and _is_kicked(room, player_id, now_ts):
            return jsonify({'error': 'kicked'}), 403
        pid = _touch_player(room, player_id, player_name, now_ts)
        if not room.get('owner_player_id'):
            room['owner_player_id'] = pid
        room['updated_at'] = now_ts
        snapshot = _room_snapshot(code, room, pid)
    snapshot['owner_token'] = room.get('owner_token') if _is_room_owner(room, pid) else ''
    return jsonify(snapshot)


@roulette_bp.route('/api/roulette/room/state')
def roulette_room_state():
    user, err = _require_user()
    if err:
        return jsonify({'error': err[0]}), err[1]
    code = (request.args.get('code') or '').upper().strip()
    if not code:
        return jsonify({'error': 'bad_request'}), 400
    player_id, player_name = _request_player(request.args.get('player_id'), request.args.get('player_name'))
    now_ts = time.time()
    with ROULETTE_ROOMS_LOCK:
        _room_cleanup(now_ts)
        room = ROULETTE_ROOMS.get(code)
        if not room:
            return jsonify({'error': 'not_found'}), 404
        if player_id and _is_kicked(room, player_id, now_ts):
            return jsonify({'error': 'kicked'}), 403
        pid = player_id
        if player_id or player_name:
            pid = _touch_player(room, player_id, player_name, now_ts)
        room['updated_at'] = now_ts
        snapshot = _room_snapshot(code, room, pid)
    return jsonify(snapshot)


@roulette_bp.route('/api/roulette/room/spin', methods=['POST'])
def roulette_room_spin():
    user, err = _require_user()
    if err:
        return jsonify({'error': err[0]}), err[1]
    code = (request.args.get('code') or '').upper().strip()
    if not code:
        return jsonify({'error': 'bad_request'}), 400
    player_id, player_name = _request_player(request.args.get('player_id'), request.args.get('player_name'))
    now_ts = time.time()
    with ROULETTE_ROOMS_LOCK:
        _room_cleanup(now_ts)
        room = ROULETTE_ROOMS.get(code)
        if not room:
            return jsonify({'error': 'not_found'}), 404
        if player_id and _is_kicked(room, player_id, now_ts):
            return jsonify({'error': 'kicked'}), 403
        if not player_id or not _room_member(room, player_id):
            return jsonify({'error': 'not_in_room'}), 403
        _touch_player(room, player_id, player_name, now_ts)
        if _clean_game(room.get('game')) == 'gun':
            # The gun is always spun by the owner; it lands on a random live player.
            if not _is_room_owner(room, player_id) and not _is_staff():
                return jsonify({'error': 'owner_only'}), 403
            rs = _gun_state(room)
            if rs.get('winner'):
                return jsonify({'error': 'finished'}), 400
            if rs.get('shot_player_id'):
                return jsonify({'error': 'shot_in_progress'}), 400
            alive = _gun_alive(room)
            if len(alive) < 2:
                return jsonify({'error': 'need_players'}), 400
            pool = list(room.get('pool') or [])
            if not pool:
                if room.get('no_repeat'):
                    return jsonify({'error': 'empty_pool'}), 400
                pool = _ids_for_room(room.get('category'), room.get('verified_mode'),
                                     list(room.get('tags') or []), room.get('top_min'), room.get('top_max'))
                room['pool'] = pool
            if not pool:
                return jsonify({'error': 'empty_pool'}), 400
            # Never hand the gun to the same player twice in a row while there
            # is somebody else alive to take the shot.
            recent = rs.get('last_shot') or ''
            candidates = [p for p in alive if (p.get('id') or '') != recent] or alive
            victim = secrets.choice(candidates)
            rs['last_shot'] = victim.get('id') or ''
            level_id = secrets.choice(pool)
            lv = db.session.get(Level, level_id)
            if not lv:
                return jsonify({'error': 'invalid_level'}), 404
            if room.get('no_repeat'):
                room['pool'] = [i for i in pool if i != level_id]
            rs['shot_player_id'] = victim.get('id') or ''
            rs['level_id'] = level_id
            rs['target'] = _roll_target(room)
            rs['pending'] = None
            rs['round_no'] = int(rs.get('round_no') or 0) + 1
            room['updated_at'] = now_ts
            snapshot = _room_snapshot(code, room, player_id)
            snapshot['level'] = _level_payload(lv)
            return jsonify(snapshot)
        split_spins = bool(room.get('split_spins'))
        if not split_spins and not _is_room_owner(room, player_id) and not _is_staff():
            return jsonify({'error': 'owner_only'}), 403
        pool = list(room.get('pool') or [])
        if not pool:
            if room.get('no_repeat'):
                return jsonify({'error': 'empty_pool'}), 400
            pool = _ids_for_room(room.get('category'), room.get('verified_mode'),
                                 list(room.get('tags') or []), room.get('top_min'), room.get('top_max'))
            room['pool'] = pool
        if not pool:
            return jsonify({'error': 'empty_pool'}), 400
        max_rounds = int(room.get('max_rounds') or 15)
        state = _player_state(room)
        mine = state.get(player_id) or {}
        if split_spins:
            my_round = int(mine.get('round') or 0)
            if my_round >= max_rounds:
                return jsonify({'error': 'finished'}), 400
            taken = {int(other.get('level_id') or 0) for other_pid, other in state.items()
                     if other_pid != player_id and int(other.get('round') or 0) == my_round + 1}
            candidates = [i for i in pool if i not in taken] or pool
        else:
            shared_round = int(room.get('current_round') or 0)
            if shared_round >= max_rounds:
                return jsonify({'error': 'finished'}), 400
            candidates = pool
        chosen_id = secrets.choice(candidates)
        lv = db.session.get(Level, chosen_id)
        if not lv:
            return jsonify({'error': 'invalid_level'}), 404
        target = _roll_target(room)
        if split_spins:
            my_round += 1
            state[player_id] = {'round': my_round, 'level_id': chosen_id, 'target': target}
        else:
            shared_round += 1
            room['last_level_id'] = chosen_id
            room['current_round'] = shared_round
            room['target_percent'] = target
            my_round = shared_round
        if room.get('no_repeat'):
            room['pool'] = [i for i in pool if i != chosen_id]
        room['updated_at'] = now_ts
        snapshot = _room_snapshot(code, room, player_id)
    snapshot['level'] = _level_payload(lv)
    snapshot['round'] = my_round
    snapshot['target'] = target
    return jsonify(snapshot)


@roulette_bp.route('/api/roulette/room/gun/result', methods=['POST'])
def roulette_room_gun_result():
    """The player under the gun reports the outcome; the owner may have to approve it."""
    user, err = _require_user()
    if err:
        return jsonify({'error': err[0]}), err[1]
    payload = request.get_json(silent=True) or {}
    code = (payload.get('code') or '').upper().strip()
    if not code:
        return jsonify({'error': 'bad_request'}), 400
    player_id, _ = _request_player(None, None)
    now_ts = time.time()
    with ROULETTE_ROOMS_LOCK:
        _room_cleanup(now_ts)
        room = ROULETTE_ROOMS.get(code)
        if not room or _clean_game(room.get('game')) != 'gun':
            return jsonify({'error': 'not_found'}), 404
        rs = _gun_state(room)
        if (rs.get('shot_player_id') or '') != player_id:
            return jsonify({'error': 'not_your_shot'}), 403
        if rs.get('pending'):
            return jsonify({'error': 'awaiting_approval'}), 400
        claimed_percentage = None
        if _clean_mode(room.get('mode')) == 'percent' and payload.get('percentage') is not None:
            try:
                percentage = float(payload.get('percentage'))
                if not math.isfinite(percentage):
                    raise ValueError('non-finite')
            except Exception:
                return jsonify({'error': 'bad_request'}), 400
            percentage = min(100.0, max(0.0, percentage))
            claimed_percentage = percentage
            won = percentage >= int(rs.get('target') or 0)
        else:
            won = _to_bool(payload.get('won'))
        # The client reports the outcome; only a human can confirm it. A win
        # always waits for the owner, whatever the room setting says.
        if won:
            rs['pending'] = {'player_id': player_id, 'percentage': claimed_percentage}
        else:
            _gun_lose_life(room, player_id, 'failed the level')
            _gun_clear_shot(room)
        room['updated_at'] = now_ts
        snapshot = _room_snapshot(code, room, player_id)
    return jsonify(snapshot)


@roulette_bp.route('/api/roulette/room/gun/decline', methods=['POST'])
def roulette_room_gun_decline():
    """Refusing the assigned level costs a life."""
    user, err = _require_user()
    if err:
        return jsonify({'error': err[0]}), err[1]
    payload = request.get_json(silent=True) or {}
    code = (payload.get('code') or '').upper().strip()
    if not code:
        return jsonify({'error': 'bad_request'}), 400
    player_id, _ = _request_player(None, None)
    now_ts = time.time()
    with ROULETTE_ROOMS_LOCK:
        _room_cleanup(now_ts)
        room = ROULETTE_ROOMS.get(code)
        if not room or _clean_game(room.get('game')) != 'gun':
            return jsonify({'error': 'not_found'}), 404
        rs = _gun_state(room)
        if (rs.get('shot_player_id') or '') != player_id:
            return jsonify({'error': 'not_your_shot'}), 403
        _gun_lose_life(room, player_id, 'declined')
        _gun_clear_shot(room)
        room['updated_at'] = now_ts
        snapshot = _room_snapshot(code, room, player_id)
    return jsonify(snapshot)


@roulette_bp.route('/api/roulette/room/gun/approve', methods=['POST'])
def roulette_room_gun_approve():
    """Owner confirms the shot player really beat the level (or rejects the claim)."""
    user, err = _require_user()
    if err:
        return jsonify({'error': err[0]}), err[1]
    payload = request.get_json(silent=True) or {}
    code = (payload.get('code') or '').upper().strip()
    if not code:
        return jsonify({'error': 'bad_request'}), 400
    player_id, _ = _request_player(None, None)
    approve = _to_bool(payload.get('approve', True))
    now_ts = time.time()
    with ROULETTE_ROOMS_LOCK:
        _room_cleanup(now_ts)
        room = ROULETTE_ROOMS.get(code)
        if not room or _clean_game(room.get('game')) != 'gun':
            return jsonify({'error': 'not_found'}), 404
        if not _is_room_owner(room, player_id) and not _is_staff():
            return jsonify({'error': 'owner_only'}), 403
        rs = _gun_state(room)
        pending = rs.get('pending')
        if not pending:
            return jsonify({'error': 'nothing_pending'}), 400
        if approve:
            _gun_clear_shot(room, survived=True)
        else:
            _gun_lose_life(room, pending.get('player_id') or '', 'result rejected')
            _gun_clear_shot(room)
        room['updated_at'] = now_ts
        snapshot = _room_snapshot(code, room, player_id)
    return jsonify(snapshot)


@roulette_bp.route('/api/roulette/room/skip', methods=['POST'])
def roulette_room_skip():
    user, err = _require_user()
    if err:
        return jsonify({'error': err[0]}), err[1]
    code = (request.args.get('code') or '').upper().strip()
    if not code:
        return jsonify({'error': 'bad_request'}), 400
    payload = request.get_json(silent=True) or {}
    try:
        level_id = int(payload.get('level_id'))
    except Exception:
        return jsonify({'error': 'bad_request'}), 400
    no_refill = _to_bool(request.args.get('no_refill'))
    keep_round = _to_bool(request.args.get('keep_round'))
    player_id, player_name = _request_player(request.args.get('player_id'), request.args.get('player_name'))
    now_ts = time.time()
    with ROULETTE_ROOMS_LOCK:
        _room_cleanup(now_ts)
        room = ROULETTE_ROOMS.get(code)
        if not room:
            return jsonify({'error': 'not_found'}), 404
        if not player_id or not _room_member(room, player_id):
            return jsonify({'error': 'not_in_room'}), 403
        split_spins = bool(room.get('split_spins'))
        if not split_spins and not _is_room_owner(room, player_id) and not _is_staff():
            return jsonify({'error': 'owner_only'}), 403
        _touch_player(room, player_id, player_name, now_ts)
        pool = [i for i in (room.get('pool') or []) if i != level_id]
        if not pool and not no_refill:
            pool = _ids_for_room(room.get('category'), room.get('verified_mode'),
                                 list(room.get('tags') or []), room.get('top_min'), room.get('top_max'))
        room['pool'] = pool
        state = _player_state(room)
        if split_spins:
            mine = state.get(player_id) or {}
            if int(mine.get('level_id') or 0) == level_id:
                my_round = int(mine.get('round') or 0)
                state[player_id] = {'round': max(0, my_round - 1), 'level_id': None, 'target': 0}
                if my_round > 0:
                    room['results'] = [r for r in (room.get('results') or [])
                                       if not (int((r or {}).get('round_no') or 0) == my_round
                                               and (r.get('player_id') or '') == player_id)]
        elif not keep_round and int(room.get('last_level_id') or 0) == level_id:
            old_round = int(room.get('current_round') or 0)
            room['last_level_id'] = None
            room['current_round'] = max(0, old_round - 1)
            room['target_percent'] = 0
            room['results'] = [r for r in (room.get('results') or []) if int((r or {}).get('round_no') or 0) != old_round]
        room['updated_at'] = now_ts
        snapshot = _room_snapshot(code, room, player_id)
    return jsonify(snapshot)


@roulette_bp.route('/api/roulette/room/config', methods=['POST'])
def roulette_room_config():
    user, err = _require_user()
    if err:
        return jsonify({'error': err[0]}), err[1]
    payload = request.get_json(silent=True) or {}
    code = (payload.get('code') or '').upper().strip()
    owner_token = (payload.get('owner_token') or '').strip()
    if not code:
        return jsonify({'error': 'bad_request'}), 400
    now_ts = time.time()
    with ROULETTE_ROOMS_LOCK:
        _room_cleanup(now_ts)
        room = ROULETTE_ROOMS.get(code)
        if not room:
            return jsonify({'error': 'not_found'}), 404
        if not (owner_token and owner_token == room.get('owner_token')) and not _is_staff():
            return jsonify({'error': 'forbidden'}), 403
        changed_pool = False
        if 'category' in payload:
            value = _clean_category(payload.get('category'))
            if room.get('category') != value:
                room['category'] = value
                changed_pool = True
        if 'verified_mode' in payload:
            value = _clean_verified(payload.get('verified_mode'))
            if room.get('verified_mode') != value:
                room['verified_mode'] = value
                changed_pool = True
        if 'tags' in payload:
            tags = _parse_tags(payload.get('tags') or [])
            if list(room.get('tags') or []) != tags:
                room['tags'] = tags
                changed_pool = True
        if 'top_min' in payload or 'top_max' in payload:
            top_min, top_max = _position_range(payload.get('top_min', room.get('top_min')),
                                               payload.get('top_max', room.get('top_max')))
            if int(room.get('top_min') or 0) != top_min or int(room.get('top_max') or 0) != top_max:
                room['top_min'], room['top_max'] = top_min, top_max
                changed_pool = True
        if 'mode' in payload:
            room['mode'] = _clean_mode(payload.get('mode'))
            if room['mode'] == 'beat':
                room['target_percent'] = 100
        if 'split_spins' in payload:
            room['split_spins'] = _to_bool(payload.get('split_spins'))
            if room['split_spins']:
                room['last_level_id'] = None
        for int_field, ceiling in (('max_rounds', 200), ('max_attempts', 50)):
            if int_field in payload:
                room[int_field] = _to_int(payload.get(int_field), int(room.get(int_field) or 10), 1, ceiling)
        for bool_field in ('require_proof', 'no_repeat'):
            if bool_field in payload:
                room[bool_field] = _to_bool(payload.get(bool_field))
        if 'game' in payload:
            value = _clean_game(payload.get('game'))
            if _clean_game(room.get('game')) != value:
                room['game'] = value
                room['gun'] = {}
                room['last_level_id'] = None
                room['player_state'] = {}
        if 'lives' in payload:
            lives = _to_int(payload.get('lives'), int(room.get('lives') or DEFAULT_LIVES), 1, 10)
            if int(room.get('lives') or 0) != lives:
                room['lives'] = lives
                room['gun'] = {}
        if 'is_public' in payload:
            room['is_public'] = False if room.get('closed') else _to_bool(payload.get('is_public'))
        if changed_pool:
            room['pool'] = _ids_for_room(room.get('category'), room.get('verified_mode'),
                                         list(room.get('tags') or []), room.get('top_min'), room.get('top_max'))
            room['last_level_id'] = None
            room['player_state'] = {}
        room['updated_at'] = now_ts
        snapshot = _room_snapshot(code, room, room.get('owner_player_id'))
    return jsonify(snapshot)


@roulette_bp.route('/api/roulette/room/reset', methods=['POST'])
def roulette_room_reset():
    user, err = _require_user()
    if err:
        return jsonify({'error': err[0]}), err[1]
    code = (request.args.get('code') or '').upper().strip()
    if not code:
        return jsonify({'error': 'bad_request'}), 400
    player_id, player_name = _request_player(request.args.get('player_id'), request.args.get('player_name'))
    now_ts = time.time()
    with ROULETTE_ROOMS_LOCK:
        _room_cleanup(now_ts)
        room = ROULETTE_ROOMS.get(code)
        if not room:
            return jsonify({'error': 'not_found'}), 404
        if not _is_room_owner(room, player_id) and not _is_staff():
            return jsonify({'error': 'owner_only'}), 403
        room['pool'] = _ids_for_room(room.get('category'), room.get('verified_mode'),
                                     list(room.get('tags') or []), room.get('top_min'), room.get('top_max'))
        room['last_level_id'] = None
        room['player_state'] = {}
        room['current_round'] = 0
        room['target_percent'] = 100 if _clean_mode(room.get('mode')) == 'beat' else 0
        room['results'] = []
        room['gun'] = {}
        room['updated_at'] = now_ts
        snapshot = _room_snapshot(code, room, player_id)
    return jsonify(snapshot)


@roulette_bp.route('/api/roulette/room/close', methods=['POST'])
def roulette_room_close():
    user, err = _require_user()
    if err:
        return jsonify({'error': err[0]}), err[1]
    payload = request.get_json(silent=True) or {}
    code = (payload.get('code') or '').upper().strip()
    owner_token = (payload.get('owner_token') or '').strip()
    if not code:
        return jsonify({'error': 'bad_request'}), 400
    now_ts = time.time()
    with ROULETTE_ROOMS_LOCK:
        _room_cleanup(now_ts)
        room = ROULETTE_ROOMS.get(code)
        if not room:
            return jsonify({'error': 'not_found'}), 404
        if not (owner_token and owner_token == room.get('owner_token')) and not _is_staff():
            return jsonify({'error': 'forbidden'}), 403
        room['closed'] = True
        room['is_public'] = False
        room['updated_at'] = now_ts
        snapshot = _room_snapshot(code, room, room.get('owner_player_id'))
    return jsonify(snapshot)


@roulette_bp.route('/api/roulette/room/leave', methods=['POST'])
def roulette_room_leave():
    """Leaving also runs from navigator.sendBeacon on pagehide."""
    user, err = _require_user()
    if err:
        return jsonify({'error': err[0]}), err[1]
    payload = request.get_json(silent=True) or {}
    code = (payload.get('code') or request.form.get('code') or '').upper().strip()
    player_id, _ = _request_player(payload.get('player_id') or request.form.get('player_id'),
                                   payload.get('player_name'))
    if not code or not player_id:
        return jsonify({'error': 'bad_request'}), 400
    now_ts = time.time()
    with ROULETTE_ROOMS_LOCK:
        room = ROULETTE_ROOMS.get(code)
        if not room:
            return jsonify({'code': code, 'left': True})
        room['players'] = [p for p in (room.get('players') or []) if p.get('id') != player_id]
        _player_state(room).pop(player_id, None)
        if (room.get('owner_player_id') or '') == player_id:
            room['owner_player_id'] = room['players'][0]['id'] if room['players'] else ''
        room['updated_at'] = now_ts
        if not room['players']:
            ROULETTE_ROOMS.pop(code, None)
    return jsonify({'code': code, 'left': True})


@roulette_bp.route('/api/roulette/rooms/public')
def roulette_public_rooms():
    """Public rooms are listed without login: the codes are meant to be shared.
    Joining a room still requires an account."""
    now_ts = time.time()
    rooms = []
    with ROULETTE_ROOMS_LOCK:
        _room_cleanup(now_ts)
        for code, room in ROULETTE_ROOMS.items():
            if not room.get('is_public') or room.get('closed'):
                continue
            players = list(room.get('players') or [])
            owner_pid = room.get('owner_player_id') or ''
            owner_name = next((p.get('name') or '' for p in players if p.get('id') == owner_pid), '') or 'Owner'
            rooms.append({
                'code': code,
                'category': room.get('category') or 'all',
                'verified_mode': room.get('verified_mode') or 'verified',
                'tags': list(room.get('tags') or []),
                'top_min': int(room.get('top_min') or 0),
                'top_max': int(room.get('top_max') or 0),
                'mode': _clean_mode(room.get('mode')),
                'split_spins': bool(room.get('split_spins')),
                'owner_name': owner_name,
                'players_count': len(players),
                'created_at': int(room.get('created_at') or now_ts),
            })
    rooms.sort(key=lambda r: (-(r.get('players_count') or 0), -(r.get('created_at') or 0)))
    return jsonify({'rooms': rooms[:50]})


@roulette_bp.route('/api/roulette/room/kick', methods=['POST'])
def roulette_room_kick():
    user, err = _require_user()
    if err:
        return jsonify({'error': err[0]}), err[1]
    payload = request.get_json(silent=True) or {}
    code = (payload.get('code') or request.args.get('code') or '').upper().strip()
    owner_token = (payload.get('owner_token') or '').strip()
    target_player_id = (payload.get('player_id') or payload.get('target_player_id') or '').strip()[:64]
    if not code or not target_player_id:
        return jsonify({'error': 'bad_request'}), 400
    now_ts = time.time()
    with ROULETTE_ROOMS_LOCK:
        _room_cleanup(now_ts)
        room = ROULETTE_ROOMS.get(code)
        if not room:
            return jsonify({'error': 'not_found'}), 404
        allowed = (owner_token and owner_token == room.get('owner_token')) or _is_staff()
        if not allowed:
            return jsonify({'error': 'forbidden'}), 403
        room['players'] = [p for p in (room.get('players') or []) if p.get('id') != target_player_id]
        _player_state(room).pop(target_player_id, None)
        room['kicked'] = {**(room.get('kicked') or {}), target_player_id: now_ts + 30 * 60}
        room['updated_at'] = now_ts
        snapshot = _room_snapshot(code, room, room.get('owner_player_id'))
    return jsonify(snapshot)


@roulette_bp.route('/api/roulette/room/result', methods=['POST'])
def roulette_room_result():
    user, err = _require_user()
    if err:
        return jsonify({'error': err[0]}), err[1]
    code = (request.args.get('code') or request.form.get('code') or '').upper().strip()
    if not code:
        return jsonify({'error': 'bad_request'}), 400
    player_id, player_name = _request_player(request.form.get('player_id') or request.args.get('player_id'),
                                             request.form.get('player_name'))
    if not player_name:
        player_name = 'Player'
    try:
        level_id = int(request.form.get('level_id'))
        round_no = int(request.form.get('round_no'))
        first_try_percent = min(100.0, max(0.0, float(request.form.get('first_try_percent'))))
        best_percent = min(100.0, max(first_try_percent, float(request.form.get('best_percent'))))
        attempts_used = int(request.form.get('attempts_used'))
    except Exception:
        return jsonify({'error': 'bad_request'}), 400
    now_ts = time.time()
    proof_file = request.files.get('proof')
    with ROULETTE_ROOMS_LOCK:
        _room_cleanup(now_ts)
        room = ROULETTE_ROOMS.get(code)
        if not room:
            return jsonify({'error': 'not_found'}), 404
        if player_id and _is_kicked(room, player_id, now_ts):
            return jsonify({'error': 'kicked'}), 403
        if not player_id or not _room_member(room, player_id):
            return jsonify({'error': 'not_in_room'}), 403
        _touch_player(room, player_id, player_name, now_ts)
        max_attempts = int(room.get('max_attempts') or 10)
        require_proof = bool(room.get('require_proof'))
        mode = _clean_mode(room.get('mode'))
        if attempts_used < 1 or attempts_used > max_attempts:
            return jsonify({'error': 'attempts_out_of_range'}), 400
        if require_proof and not (proof_file and proof_file.filename):
            return jsonify({'error': 'proof_required'}), 400
        state = _player_state(room)
        if room.get('split_spins'):
            mine = state.get(player_id) or {}
            expected_level = int(mine.get('level_id') or 0)
            expected_round = int(mine.get('round') or 0)
            target = int(mine.get('target') or 0) or (100 if mode == 'beat' else 0)
        else:
            expected_level = int(room.get('last_level_id') or 0)
            expected_round = int(room.get('current_round') or 0)
            target = int(room.get('target_percent') or 0) or (100 if mode == 'beat' else 0)
        if expected_level != level_id:
            return jsonify({'error': 'level_mismatch'}), 400
        if expected_round != round_no:
            return jsonify({'error': 'round_mismatch'}), 400
        for row in (room.get('results') or []):
            if int((row or {}).get('round_no') or 0) == round_no and (row.get('player_id') or '') == player_id:
                return jsonify({'error': 'already_submitted'}), 409
        lv = db.session.get(Level, level_id)
        if not lv:
            return jsonify({'error': 'invalid_level'}), 404
    proof_url = None
    if proof_file and proof_file.filename:
        folder = os.path.join(current_app.root_path, 'static', 'roulette_proofs')
        unique, err_str = save_uploaded_file(proof_file, folder, _ALLOWED_IMAGE_EXTS, 'image/')
        if not unique:
            return jsonify({'error': 'rate_limited' if err_str == 'rate_limited' else 'bad_file'}), (429 if err_str == 'rate_limited' else 400)
        proof_url = url_for('static', filename=f'roulette_proofs/{unique}')
    passed = best_percent >= target if mode == 'percent' else best_percent >= 100.0
    entry = {
        'player_id': player_id,
        'player_name': player_name,
        'level': _level_payload(lv),
        'round_no': round_no,
        'mode': mode,
        'target': target,
        'passed': bool(passed),
        'first_try_percent': first_try_percent,
        'best_percent': best_percent,
        'attempts_used': attempts_used,
        'proof_url': proof_url,
        'submitted_at': int(now_ts),
    }
    with ROULETTE_ROOMS_LOCK:
        room = ROULETTE_ROOMS.get(code)
        if not room:
            return jsonify({'error': 'not_found'}), 404
        room.setdefault('results', []).append(entry)
        room['updated_at'] = now_ts
        snapshot = _room_snapshot(code, room, player_id)
    return jsonify({'code': code, 'results': snapshot['results'], 'my_round': snapshot['my_round'],
                    'target': target, 'passed': bool(passed), 'state': snapshot})


# Solo-mode routes (previously aliased through the removed API blueprint)
roulette_bp.add_url_rule('/api/roulette/pool', view_func=api_roulette_pool, methods=['GET'])
roulette_bp.add_url_rule('/api/roulette/spin', view_func=api_roulette_spin, methods=['POST'])
roulette_bp.add_url_rule('/api/roulette/skip', view_func=api_roulette_skip, methods=['POST'])
roulette_bp.add_url_rule('/api/roulette/reset', view_func=api_roulette_reset, methods=['POST'])
