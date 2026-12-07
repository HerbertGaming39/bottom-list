from flask_login import UserMixin
from datetime import datetime, timezone
from config import db

def utcnow():
    """Returns naive UTC datetime."""
    return datetime.now(timezone.utc).replace(tzinfo=None)

class Clan(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), unique=True, nullable=False)
    description = db.Column(db.String(500), nullable=True)
    owner_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow)
    members = db.relationship('User', backref='clan', lazy=True, foreign_keys='User.clan_id')
    owner = db.relationship('User', foreign_keys=[owner_user_id], lazy=True)

class LoginLink(db.Model):
    """Single-use, time-limited magic link for migrating legacy accounts to Discord."""
    id = db.Column(db.Integer, primary_key=True)
    token = db.Column(db.String(64), unique=True, nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow)
    expires_at = db.Column(db.DateTime, nullable=False)
    used_at = db.Column(db.DateTime, nullable=True)
    user = db.relationship('User', foreign_keys=[user_id])

class ClanJoinRequest(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    clan_id = db.Column(db.Integer, db.ForeignKey('clan.id'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow)
    clan = db.relationship('Clan', backref=db.backref('join_requests', lazy=True, cascade="all, delete-orphan"))
    user = db.relationship('User', backref=db.backref('clan_join_requests', lazy=True, cascade="all, delete-orphan"))
    __table_args__ = (db.UniqueConstraint('clan_id', 'user_id', name='uq_clan_join_request'),)

class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(150), unique=True, nullable=False)
    display_name = db.Column(db.String(64), nullable=True)
    password = db.Column(db.String(150), nullable=False)
    is_admin = db.Column(db.Boolean, default=False)
    is_mod = db.Column(db.Boolean, default=False)
    is_disabled = db.Column(db.Boolean, default=False)
    disable_reason = db.Column(db.String(300), nullable=True)
    rank = db.Column(db.String(30), nullable=False, default='member')
    points = db.Column(db.Float, default=0.0)
    bio = db.Column(db.String(500), nullable=True)
    youtube_link = db.Column(db.String(200), nullable=True)
    discord_tag = db.Column(db.String(100), nullable=True)
    discord_id = db.Column(db.String(50), nullable=True)
    discord_username = db.Column(db.String(100), nullable=True)
    discord_avatar = db.Column(db.String(100), nullable=True)
    avatar_filename = db.Column(db.String(200), nullable=True)
    banner_filename = db.Column(db.String(200), nullable=True)
    equipped_avatar_item_id = db.Column(db.Integer, db.ForeignKey('shop_item.id'), nullable=True)
    equipped_background_item_id = db.Column(db.Integer, db.ForeignKey('shop_item.id'), nullable=True)
    equipped_deco_item_id = db.Column(db.Integer, db.ForeignKey('shop_item.id'), nullable=True)
    api_token = db.Column(db.String(128), unique=True, nullable=True)
    clan_id = db.Column(db.Integer, db.ForeignKey('clan.id'), nullable=True)
    last_seen_at = db.Column(db.DateTime, nullable=True)
    guidelines_accepted_at = db.Column(db.DateTime, nullable=True)
    register_ip = db.Column(db.String(100), nullable=True)
    bcoins = db.Column(db.Integer, default=0)
    total_bcoins_earned = db.Column(db.Integer, default=0)
    last_wheel_spin_at = db.Column(db.DateTime, nullable=True)
    found_clues = db.Column(db.Text, nullable=True)
    is_donor = db.Column(db.Boolean, default=False)
    scheduled_deletion_at = db.Column(db.DateTime, nullable=True)
    username_changed_at = db.Column(db.DateTime, nullable=True)
    # Encrypted (Fernet) when set; legacy rows may still hold a plaintext
    # Base32 seed and are upgraded on the next successful verification.
    totp_secret = db.Column(db.String(255), nullable=True)
    totp_last_counter = db.Column(db.Integer, nullable=True)
    password_changed_at = db.Column(db.DateTime, nullable=True)
    private_profile = db.Column(db.Boolean, default=False)
    show_discord_tag = db.Column(db.Boolean, default=True)
    reduce_motion = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=utcnow)

    @property
    def public_name(self):
        """Cosmetic name shown on profiles: display_name if set, else username."""
        return (self.display_name or '').strip() or self.username

    @property
    def avatar_url(self):
        """Return the resolved avatar image URL (equipped item > uploaded file > None)."""
        from flask import url_for
        if self.equipped_avatar_item_id:
            from models import ShopItem
            item = ShopItem.query.get(self.equipped_avatar_item_id)
            if item and item.image_filename:
                return url_for('static', filename='shop_images/' + item.image_filename)
        if self.avatar_filename:
            return url_for('static', filename='profile_media/' + self.avatar_filename)
        return None

class LoginThrottle(db.Model):
    """Per-account authentication failure counter shared by every worker.

    The TOTP lockout used to live in a process-local dict, so each Waitress
    worker allowed its own full budget of guesses. SQLite is the one store all
    workers already share, and the row survives a restart. Epoch seconds keep
    comparisons numeric instead of depending on datetime string formats.
    """
    __tablename__ = 'login_throttle'
    key = db.Column(db.String(120), primary_key=True)
    failures = db.Column(db.Integer, nullable=False, default=0)
    window_started_at = db.Column(db.Integer, nullable=False, default=0)
    locked_until = db.Column(db.Integer, nullable=False, default=0)


class NewsPost(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    body = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow)
    author_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    author = db.relationship('User', backref=db.backref('news_posts', lazy=True))

class Page(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    slug = db.Column(db.String(100), unique=True, nullable=False)
    body = db.Column(db.Text, nullable=False)
    is_published = db.Column(db.Boolean, default=True)
    is_html = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow)

class Event(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    body = db.Column(db.Text, nullable=True)
    starts_at = db.Column(db.DateTime, nullable=True)
    ends_at = db.Column(db.DateTime, nullable=True)
    is_published = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=utcnow)

class Setting(db.Model):
    key = db.Column(db.String(100), primary_key=True)
    value = db.Column(db.Text, nullable=True)

class SiteLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(50), nullable=False)
    body = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow)
    actor_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    actor = db.relationship('User', backref=db.backref('site_logs', lazy=True))

class CustomList(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow)
    creator_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    creator = db.relationship('User', backref=db.backref('custom_lists', lazy=True))

class MapPack(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)
    level_ids = db.Column(db.Text, nullable=True)
    thumbnail_filename = db.Column(db.String(200), nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow)

class Level(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    creator = db.Column(db.String(200), nullable=False)
    video_url = db.Column(db.String(500), nullable=True)
    description = db.Column(db.Text, nullable=True)
    gd_level_id = db.Column(db.String(50), nullable=True)
    song_id = db.Column(db.Integer, nullable=True)
    official_song_id = db.Column(db.Integer, nullable=True)
    points_reward = db.Column(db.Float, default=0.0)
    list_type = db.Column(db.String(20), default='main')
    difficulty = db.Column(db.String(50), nullable=True)
    is_verified = db.Column(db.Boolean, default=False)
    position = db.Column(db.Integer, nullable=True)
    thumbnail_filename = db.Column(db.String(200), nullable=True)
    categories = db.Column(db.String(500), nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow)

class Record(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    level_id = db.Column(db.Integer, db.ForeignKey('level.id'), nullable=False)
    video_url = db.Column(db.String(500), nullable=True)
    device = db.Column(db.String(20), nullable=True)
    comment = db.Column(db.String(500), nullable=True)
    beaten_on_vc = db.Column(db.Boolean, default=False)
    vc_proof_filename = db.Column(db.String(200), nullable=True)
    proof_image_filename = db.Column(db.String(200), nullable=True)
    status = db.Column(db.String(20), default='pending')
    rating_deco = db.Column(db.Integer, nullable=True)
    rating_gameplay = db.Column(db.Integer, nullable=True)
    rating_difficulty = db.Column(db.Integer, nullable=True)
    submitted_at = db.Column(db.DateTime, default=utcnow)
    bcoins_paid_at = db.Column(db.DateTime, nullable=True)
    
    user = db.relationship('User', backref=db.backref('records', lazy=True, cascade="all, delete-orphan"))
    level = db.relationship('Level', backref=db.backref('records', lazy=True, cascade="all, delete-orphan"))

class LevelSubmission(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    creator = db.Column(db.String(200), nullable=False)
    video_url = db.Column(db.String(500), nullable=True)
    gd_level_id = db.Column(db.String(50), nullable=True)
    list_type = db.Column(db.String(20), default='main')
    is_verified = db.Column(db.Boolean, default=False)
    verified_video_url = db.Column(db.String(500), nullable=True)
    collaborators = db.Column(db.String(500), nullable=True)
    proposed_position = db.Column(db.Integer, nullable=True)
    status = db.Column(db.String(20), default='pending')
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    submitted_at = db.Column(db.DateTime, default=utcnow)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    reviewed_by_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    
    thumbnail_filename = db.Column(db.String(200), nullable=True)

    user = db.relationship('User', foreign_keys=[user_id], backref=db.backref('level_submissions', lazy=True))
    reviewed_by = db.relationship('User', foreign_keys=[reviewed_by_user_id], lazy=True)

class SongSubmission(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    gd_level_id = db.Column(db.String(50), nullable=True)
    level_id = db.Column(db.Integer, db.ForeignKey('level.id'), nullable=True)
    discord_user_id = db.Column(db.String(50), nullable=True)
    discord_username = db.Column(db.String(100), nullable=True)
    song_name = db.Column(db.String(200), nullable=True)
    artist_name = db.Column(db.String(200), nullable=True)
    song_id = db.Column(db.String(50), nullable=True)  # Newgrounds/official song ID to replace
    song_filename = db.Column(db.String(200), nullable=False)
    original_filename = db.Column(db.String(200), nullable=True)
    file_size = db.Column(db.Integer, nullable=True)
    status = db.Column(db.String(20), default='pending')
    submitted_at = db.Column(db.DateTime, default=utcnow)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    reviewed_by_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    notes = db.Column(db.Text, nullable=True)

    level = db.relationship('Level', backref=db.backref('song_submissions', lazy=True))
    reviewed_by = db.relationship('User', foreign_keys=[reviewed_by_user_id], lazy=True)

class ShopItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)
    price = db.Column(db.Integer, nullable=False, default=0)
    item_type = db.Column(db.String(50), nullable=False, default='profile_deco')
    image_filename = db.Column(db.String(200), nullable=True)
    is_available = db.Column(db.Boolean, default=True)
    is_limited = db.Column(db.Boolean, default=False)
    expires_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow)

    @property
    def is_expired(self):
        if not self.expires_at:
            return False
        from datetime import datetime
        return datetime.utcnow() > self.expires_at

class MarketListing(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    item_id = db.Column(db.Integer, db.ForeignKey('shop_item.id'), nullable=False)
    seller_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    price = db.Column(db.Integer, nullable=False)
    is_sold = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=utcnow)

    item = db.relationship('ShopItem', lazy=True)
    seller = db.relationship('User', foreign_keys=[seller_id], lazy=True)


class Clue(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    clue_key = db.Column(db.String(80), unique=True, nullable=False)
    clue_text = db.Column(db.Text, nullable=False)
    location_hint = db.Column(db.String(200), nullable=True)
    is_found = db.Column(db.Boolean, default=False)
    order = db.Column(db.Integer, default=0)
    created_at = db.Column(db.DateTime, default=utcnow)


class SparkyImage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    filename = db.Column(db.String(200), nullable=False)
    level_id = db.Column(db.Integer, db.ForeignKey('level.id'), nullable=True)
    description = db.Column(db.String(500), nullable=True)
    submitted_by_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    is_approved = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=utcnow)
    discord_username = db.Column(db.String(100), nullable=True)
    submitted_by = db.relationship('User', backref=db.backref('sparky_images', lazy=True))
    level = db.relationship('Level', backref=db.backref('sparky_images', lazy=True))

class GuessGameScore(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    discord_user_id = db.Column(db.String(50), nullable=False)
    discord_username = db.Column(db.String(100), nullable=True)
    score = db.Column(db.Integer, default=0)
    last_guess_at = db.Column(db.DateTime, nullable=True)

class UserPurchase(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    item_id = db.Column(db.Integer, db.ForeignKey('shop_item.id'), nullable=False)
    purchased_at = db.Column(db.DateTime, default=utcnow)
    user = db.relationship('User', backref=db.backref('purchases', lazy=True, cascade="all, delete-orphan"))
    item = db.relationship('ShopItem', backref=db.backref('purchases', lazy=True))


class UserBlock(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    blocker_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    blocked_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow)
    block_options = db.Column(db.Text, nullable=True, default='{}')
    blocker = db.relationship('User', foreign_keys=[blocker_id], backref=db.backref('blocking', lazy=True))
    blocked = db.relationship('User', foreign_keys=[blocked_id], backref=db.backref('blocked_by', lazy=True))
    __table_args__ = (db.UniqueConstraint('blocker_id', 'blocked_id', name='uq_user_block'),)

    @property
    def options(self):
        import json
        try:
            return json.loads(self.block_options or '{}')
        except Exception:
            return {}

    def has_option(self, key):
        return self.options.get(key, True)


def delete_user_and_dependents(user):
    """Delete a user together with the rows that would block the delete.

    SQLite enforces NOT NULL foreign keys, while several relationships are
    declared without a cascade. Deleting the User first therefore fails (or
    silently re-enables the account) depending on load order. Purge the
    dependent rows explicitly, then remove the account.
    """
    uid = user.id
    db.session.query(UserBlock).filter(
        db.or_(UserBlock.blocker_id == uid, UserBlock.blocked_id == uid)
    ).delete(synchronize_session=False)
    db.session.query(MarketListing).filter_by(seller_id=uid).delete(synchronize_session=False)
    db.session.query(CustomList).filter_by(creator_user_id=uid).delete(synchronize_session=False)
    db.session.query(LevelSubmission).filter_by(user_id=uid).delete(synchronize_session=False)
    db.session.query(LevelSubmission).filter_by(reviewed_by_user_id=uid).update(
        {LevelSubmission.reviewed_by_user_id: None}, synchronize_session=False)
    db.session.query(SongSubmission).filter_by(reviewed_by_user_id=uid).update(
        {SongSubmission.reviewed_by_user_id: None}, synchronize_session=False)
    db.session.query(NewsPost).filter_by(author_user_id=uid).delete(synchronize_session=False)
    db.session.query(LoginLink).filter(db.or_(
        LoginLink.user_id == uid, LoginLink.created_by_user_id == uid
    )).delete(synchronize_session=False)
    db.session.query(ClanJoinRequest).filter_by(user_id=uid).delete(synchronize_session=False)
    db.session.query(SparkyImage).filter_by(submitted_by_user_id=uid).update(
        {SparkyImage.submitted_by_user_id: None}, synchronize_session=False)
    db.session.query(SiteLog).filter_by(actor_user_id=uid).update(
        {SiteLog.actor_user_id: None}, synchronize_session=False)
    db.session.query(Clan).filter_by(owner_user_id=uid).update(
        {Clan.owner_user_id: None}, synchronize_session=False)
    db.session.delete(user)
    db.session.commit()
