"""
Tentacle - Database Models
SQLAlchemy models for all entities
"""

from sqlalchemy import (
    create_engine, Column, Integer, String, Boolean, Float, BigInteger,
    DateTime, Text, JSON, ForeignKey, UniqueConstraint, or_
)
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker, relationship
from datetime import datetime
import os
import logging
import sqlite3
import secrets

logger = logging.getLogger(__name__)

_data_dir = os.getenv('DATA_DIR', '/data')
_db_name = "tentacle.db"
if not os.path.exists(os.path.join(_data_dir, _db_name)) and os.path.exists(os.path.join(_data_dir, "mediahub.db")):
    _db_name = "mediahub.db"
DATABASE_URL = f"sqlite:///{_data_dir}/{_db_name}"

engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False, "timeout": 30},
                       pool_size=10, max_overflow=20, pool_timeout=60)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


# Enable WAL mode for concurrent read/write access (critical for background sync threads)
from sqlalchemy import event

@event.listens_for(engine, "connect")
def _set_sqlite_pragma(dbapi_connection, connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA busy_timeout=30000")
    cursor.close()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ─── Settings ─────────────────────────────────────────────────────────────────

class Setting(Base):
    __tablename__ = "settings"
    key = Column(String, primary_key=True)
    value = Column(Text, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


# ─── Providers ────────────────────────────────────────────────────────────────

class Provider(Base):
    __tablename__ = "providers"
    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String, nullable=False)
    provider_type = Column(String, default="xtream")  # xtream, m3u_url, m3u_file
    server_url = Column(String, nullable=False)
    username = Column(String, nullable=False)
    password = Column(String, nullable=False)
    active = Column(Boolean, default=False)
    priority = Column(Integer, default=1)  # Lower = higher priority
    status = Column(String, default="untested")  # untested, ok, error
    last_tested = Column(DateTime, nullable=True)
    expiry = Column(DateTime, nullable=True)
    max_connections = Column(Integer, nullable=True)

    # Live TV settings
    m3u_url = Column(String, nullable=True)  # For m3u_url provider type
    epg_url = Column(String, nullable=True)  # Override EPG/XMLTV URL
    user_agent = Column(String, default="TiviMate/4.7.0 (Linux; Android 12)")
    live_tv_enabled = Column(Boolean, default=False)
    last_live_sync = Column(DateTime, nullable=True)

    # Auto-detected capabilities
    has_live = Column(Boolean, default=False)
    has_vod = Column(Boolean, default=False)
    has_series = Column(Boolean, default=False)
    require_tmdb_match = Column(Boolean, default=True)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Several addresses (services/provider_addresses.py). The address the
    # admin last chose ("Use this one", or Switch on the Health banner); the
    # card marks it "your choice". Nothing switches by itself.
    preferred_address = Column(String, nullable=True)
    # Live TV: streams this provider's account carries at once (None: the
    # account's own max_connections, else the Live TV default).
    live_max_streams = Column(Integer, nullable=True)
    # Live TV: added to this provider's own channel numbers, so two providers
    # never hand Jellyfin the same one (routers/livetv.py guide_number). The
    # first Live TV provider keeps its own (0); others get one once, kept.
    channel_number_offset = Column(Integer, nullable=True)

    categories = relationship("ProviderCategory", back_populates="provider", cascade="all, delete-orphan")
    sync_runs = relationship("SyncRun", back_populates="provider", cascade="all, delete-orphan")
    live_channels = relationship("LiveChannel", back_populates="provider", cascade="all, delete-orphan")
    addresses = relationship("ProviderAddress", back_populates="provider", cascade="all, delete-orphan",
                             order_by="ProviderAddress.id")


# ─── Provider addresses ───────────────────────────────────────────────────────

class ProviderAddress(Base):
    """One address a provider can be reached at. The one in use is the
    provider's server_url; the others are backups. Tests and the hourly
    health check keep what each answered (services/provider_addresses.py)."""
    __tablename__ = "provider_addresses"
    id = Column(Integer, primary_key=True, autoincrement=True)
    provider_id = Column(Integer, ForeignKey("providers.id"), nullable=False, index=True)
    url = Column(String, nullable=False)          # scheme://host[:port], no path, no login
    added_at = Column(DateTime, default=datetime.utcnow)
    last_result = Column(JSON, nullable=True)     # the latest test (see provider_addresses.test_address)
    history = Column(JSON, default=list)          # [{"at", "ok", "word"}], newest last, a few days' worth

    provider = relationship("Provider", back_populates="addresses")

    __table_args__ = (
        UniqueConstraint("provider_id", "url", name="uq_provider_address"),
    )


# ─── Provider Categories ──────────────────────────────────────────────────────

class ProviderCategory(Base):
    __tablename__ = "provider_categories"
    id = Column(Integer, primary_key=True, autoincrement=True)
    provider_id = Column(Integer, ForeignKey("providers.id"), nullable=False, index=True)
    category_id = Column(String, nullable=False)  # Provider's internal ID
    category_name = Column(String, nullable=False)
    type = Column(String, nullable=False)  # movie | series
    whitelisted = Column(Boolean, default=False)
    source_tag = Column(String, nullable=True)  # Netflix, Amazon, etc.
    title_count = Column(Integer, default=0)
    last_seen = Column(DateTime, default=datetime.utcnow)
    last_sync_matched = Column(Integer, nullable=True)  # Items matched TMDB last sync
    last_sync_skipped = Column(Integer, nullable=True)  # Items with no TMDB match last sync
    # Consecutive syncs where this category returned nothing while it was known
    # to hold titles. title_count keeps its last non-zero value throughout, so a
    # multi-night outage can't be mistaken for a genuinely emptied category.
    consecutive_empty_syncs = Column(Integer, default=0)
    # New from the provider (services/provider_new.py): review_state "new" /
    # "dismissed" / "reviewed" (NULL = there before reviews existed, or part
    # of the provider's first setup), when it first appeared and when the
    # admin dismissed or reviewed it.
    review_state = Column(String, nullable=True)
    first_seen_at = Column(DateTime, nullable=True)
    reviewed_at = Column(DateTime, nullable=True)

    provider = relationship("Provider", back_populates="categories")
    snapshots = relationship("CategorySnapshot", back_populates="category", cascade="all, delete-orphan")

    __table_args__ = (
        UniqueConstraint("provider_id", "category_id", "type", name="uq_provider_category"),
    )


# ─── Category Snapshots (for graphs) ─────────────────────────────────────────

class CategorySnapshot(Base):
    __tablename__ = "category_snapshots"
    id = Column(Integer, primary_key=True, autoincrement=True)
    category_id = Column(Integer, ForeignKey("provider_categories.id"), nullable=False)
    title_count = Column(Integer, default=0)
    new_count = Column(Integer, default=0)
    removed_count = Column(Integer, default=0)
    recorded_at = Column(DateTime, default=datetime.utcnow)

    category = relationship("ProviderCategory", back_populates="snapshots")


# ─── Movies ───────────────────────────────────────────────────────────────────

class Movie(Base):
    __tablename__ = "movies"
    id = Column(Integer, primary_key=True, autoincrement=True)
    tmdb_id = Column(Integer, unique=True, nullable=False)
    title = Column(String, nullable=False)
    year = Column(String, nullable=True)
    overview = Column(Text, nullable=True)
    runtime = Column(Integer, nullable=True)
    rating = Column(Float, nullable=True)
    genres = Column(JSON, default=list)  # ["Action", "Drama"]
    poster_path = Column(String, nullable=True)
    backdrop_path = Column(String, nullable=True)

    # Source info
    source = Column(String, nullable=False, index=True)  # "radarr" | "provider_{id}"
    provider_id = Column(Integer, ForeignKey("providers.id"), nullable=True, index=True)
    strm_path = Column(String, nullable=True)
    nfo_path = Column(String, nullable=True)
    radarr_path = Column(String, nullable=True)

    # Tags
    source_tag = Column(String, nullable=True)  # Netflix, Amazon etc
    tags = Column(JSON, default=list)  # All tags applied

    # Jellyfin
    jellyfin_item_id = Column(String, nullable=True)

    # First time each guard found this title gone. Deletion only happens once a
    # second, independent run of the SAME guard agrees it is still gone, so a
    # transient provider or mount outage can never destroy the library.
    #
    # The two are deliberately separate. They mean different things — "the
    # provider stopped listing it" vs "its .strm is not on disk" — and sharing
    # one column made them corrupt each other: the sweep cleared the prune's
    # mark every night (so a genuinely removed title was never pruned), and a
    # mark from one guard satisfied the other's second strike (so a title could
    # be deleted after a single night).
    provider_missing_since = Column(DateTime, nullable=True)
    file_missing_since = Column(DateTime, nullable=True)

    # #1069: a complete sync found the stream this film's .strm plays listed as
    # another film of ours and this film listed under another stream: "<old
    # ref>-><new ref>" and when. A later sync (the next night) that finds the
    # same is the second strike that repoints the .strm; any complete sync that
    # doesn't clears it. One bad provider answer never moves a file.
    renumbered_to = Column(String, nullable=True)
    renumbered_since = Column(DateTime, nullable=True)

    # "Keep this in the catalog but stop writing/repairing .strm files for it."
    # For titles the user has deliberately switched to downloaded copies — the
    # sync would otherwise regenerate the .strm every night and, in a merged
    # folder, leave two sources competing.
    strm_disabled = Column(Boolean, default=False)
    # On the duplicates rule's "prefer download" list (#872): with stream
    # first, a stream + download pair of this title keeps the download.
    prefer_download = Column(Boolean, default=False)

    # Dates
    date_added = Column(DateTime, default=datetime.utcnow)
    # When the downloaded copy arrived (Radarr's file import date / Sonarr's
    # latest episode import). date_added is when the title first entered the
    # library, which for a title that was VOD first is months earlier — sorting
    # "Downloaded Movies" by it buried every such download mid-row.
    downloaded_at = Column(DateTime, nullable=True)
    date_updated = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


# ─── Series ───────────────────────────────────────────────────────────────────

class Series(Base):
    __tablename__ = "series"
    id = Column(Integer, primary_key=True, autoincrement=True)
    tmdb_id = Column(Integer, unique=True, nullable=False)
    title = Column(String, nullable=False)
    year = Column(String, nullable=True)
    overview = Column(Text, nullable=True)
    genres = Column(JSON, default=list)
    poster_path = Column(String, nullable=True)
    backdrop_path = Column(String, nullable=True)
    rating = Column(Float, nullable=True)
    status = Column(String, nullable=True)  # Continuing, Ended etc

    source = Column(String, nullable=False, index=True)
    provider_id = Column(Integer, ForeignKey("providers.id"), nullable=True, index=True)
    strm_path = Column(String, nullable=True)
    nfo_path = Column(String, nullable=True)
    sonarr_path = Column(String, nullable=True)

    source_tag = Column(String, nullable=True)
    tags = Column(JSON, default=list)
    sonarr_monitored = Column(Boolean, default=False)  # True = following for new episodes
    # The provider's series ids (strings) its listings placed on this row: a
    # relabelled listing whose label no longer resolves is recognised by them (#621)
    provider_series_ids = Column(JSON, nullable=True)

    # Jellyfin
    jellyfin_item_id = Column(String, nullable=True)
    last_downloaded_episode = Column(String, nullable=True)  # e.g. "S02E05 · Episode Title"

    # See Movie.provider_missing_since / file_missing_since — each guard keeps
    # its own mark and deletion requires two runs of that guard to agree.
    provider_missing_since = Column(DateTime, nullable=True)
    file_missing_since = Column(DateTime, nullable=True)

    # See Movie.strm_disabled — opt this title out of .strm writing/repair.
    strm_disabled = Column(Boolean, default=False)
    # See Movie.prefer_download (the duplicates rule, #872).
    prefer_download = Column(Boolean, default=False)

    date_added = Column(DateTime, default=datetime.utcnow)
    # When the downloaded copy arrived (Radarr's file import date / Sonarr's
    # latest episode import). date_added is when the title first entered the
    # library, which for a title that was VOD first is months earlier — sorting
    # "Downloaded Movies" by it buried every such download mid-row.
    downloaded_at = Column(DateTime, nullable=True)
    date_updated = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


# ─── YouTube channels as a source ────────────────────────────────────────────
# Deliberately separate from Movie/Series. Those tables carry a unique, non-null
# tmdb_id and the VOD sync runs TMDB matching over them, so a video called
# "Frozen" would be imported as the real film and share its media folder — and
# the prune would then delete the IPTV movie. YouTube content also lives under
# its own media root so nothing else walks it.

class YouTubeChannel(Base):
    __tablename__ = "youtube_channels"
    id = Column(Integer, primary_key=True, autoincrement=True)
    input_url = Column(String, nullable=False)          # what the user pasted
    kind = Column(String, default="channel")            # channel | playlist
    channel_id = Column(String, nullable=True, index=True)   # UC…
    handle = Column(String, nullable=True)              # @handle
    playlist_id = Column(String, nullable=True)
    title = Column(String, nullable=False)
    slug = Column(String, unique=True, nullable=False)  # filesystem-safe, used in tags
    avatar_url = Column(String, nullable=True)
    banner_url = Column(String, nullable=True)

    # What to index. The one setting a user chooses is keep_count — "keep the
    # newest N" — which drives both how far back the listing is read and how
    # many videos survive retention. The rest are derived or advanced.
    include_videos = Column(Boolean, default=True)
    # Finished broadcasts. Set automatically on add: on for a channel with no
    # uploads (it only ever streams), off otherwise. Not a user-facing choice.
    include_streams = Column(Boolean, default=False)
    include_shorts = Column(Boolean, default=False)
    min_duration = Column(Integer, default=0)           # seconds; 0 = no length filter
    keep_count = Column(Integer, nullable=True, default=10)
    keep_days = Column(Integer, nullable=True)
    max_height = Column(Integer, default=1080)

    # Jellyfin-side metadata
    rating = Column(String, nullable=True)              # NFO <mpaa>, for parental controls
    extra_tags = Column(JSON, default=list)             # NFO <tag>, for allowed-tags policies

    enabled = Column(Boolean, default=True)
    # Expose this channel's live/upcoming streams as a Live TV channel.
    live_enabled = Column(Boolean, default=False)
    channel_number = Column(String, nullable=True)
    last_checked = Column(DateTime, nullable=True)
    # The last time the channel's tabs were listed in full. A scheduled check
    # reads the channel's feed first and lists the tabs only when something is
    # new, or when this is a day old (services.youtube.indexer._light_check).
    last_full_check = Column(DateTime, nullable=True)
    # The ids the feed showed when the tabs were last listed: already dealt
    # with, so the next feed check reacts only to ids beyond these.
    feed_ids = Column(JSON, nullable=True)
    # A playlist source's item count (Data API) at its last full listing. New
    # videos usually go to the bottom of a playlist, where its feed never shows
    # them; a change in size is what tells the light check to list it (#544).
    playlist_size = Column(Integer, nullable=True)
    last_error = Column(String, nullable=True)
    error_count = Column(Integer, default=0)
    # Why videos were passed over on the last index, as {reason: count}. Skips
    # were silent, so a setting quietly excluding every upload (a min duration
    # above the channel's typical video length, say) looked like nothing had
    # been indexed at all.
    last_skips = Column(JSON, default=dict)
    last_indexed_count = Column(Integer, default=0)
    # What each listing tab returned on the last index, e.g. {"videos": 12,
    # "streams": 6}. Separates "YouTube listed nothing" from "settings excluded
    # everything" — opposite problems that look identical from outside.
    last_listing = Column(JSON, default=dict)
    # Set when YouTube asks us to prove we're not a bot. Indexing backs off
    # until this passes rather than hammering and making it worse.
    blocked_until = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    videos = relationship("YouTubeVideo", back_populates="channel", cascade="all, delete-orphan")


class YouTubeVideo(Base):
    __tablename__ = "youtube_videos"
    id = Column(Integer, primary_key=True, autoincrement=True)
    channel_fk = Column(Integer, ForeignKey("youtube_channels.id"), nullable=False, index=True)
    video_id = Column(String, unique=True, nullable=False, index=True)  # 11 chars
    title = Column(String, nullable=False)
    description = Column(Text, nullable=True)
    published_at = Column(DateTime, nullable=True)
    duration = Column(Integer, nullable=True)           # seconds
    live_status = Column(String, nullable=True)
    media_type = Column(String, default="video")        # video | livestream
    thumbnail_url = Column(String, nullable=True)
    is_made_for_kids = Column(Boolean, nullable=True)   # unknown until details are fetched

    folder_path = Column(String, nullable=True)
    strm_path = Column(String, nullable=True)

    first_seen = Column(DateTime, default=datetime.utcnow)
    last_seen = Column(DateTime, default=datetime.utcnow)
    removed_at = Column(DateTime, nullable=True)
    # When to read this video's details again, and how many reads failed in a
    # row: a video that could not be read (members-only, private, a hiccup) is
    # retried later, not on every check; a live or upcoming stream the listing no
    # longer shows is re-read at most this often.
    next_check_at = Column(DateTime, nullable=True)
    check_failures = Column(Integer, default=0)
    # Why a video was passed over, recorded on the row so it is never detailed
    # again. Details are rate-limited to one every few seconds, and without this
    # a channel's excluded back catalogue was re-fetched on every single
    # refresh — minutes of work per run, to reach the same answer.
    skip_reason = Column(String, nullable=True)

    channel = relationship("YouTubeChannel", back_populates="videos")


class YouTubeFollow(Base):
    """Someone follows a YouTube channel: its videos and its Live TV channel
    are theirs to see (services/youtube/follows.py). The channel is fetched
    once for all its followers; when the last one leaves it is removed."""
    __tablename__ = "youtube_follows"
    id = Column(Integer, primary_key=True, autoincrement=True)
    channel_fk = Column(Integer, ForeignKey("youtube_channels.id"), nullable=False, index=True)
    jellyfin_user_id = Column(String, nullable=False, index=True)   # no dashes
    # The admin who added it for them (a kid's channels), else None: their own.
    added_by = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("channel_fk", "jellyfin_user_id", name="uq_youtube_follow"),
    )


# ─── Duplicates ───────────────────────────────────────────────────────────────

class Duplicate(Base):
    __tablename__ = "duplicates"
    id = Column(Integer, primary_key=True, autoincrement=True)
    tmdb_id = Column(Integer, nullable=False, index=True)
    media_type = Column(String, nullable=False)  # movie | series
    sources = Column(JSON, default=list)  # [{"source": "radarr", "path": "..."}, ...]
    resolution = Column(String, default="pending")  # pending | keep_radarr | keep_provider_1 | keep_both
    detected_at = Column(DateTime, default=datetime.utcnow)
    resolved_at = Column(DateTime, nullable=True)
    # Users' watched state saved before a same-folder copy was deleted, waiting
    # for the item Jellyfin creates for the kept copy (services/duplicates.py, #333)
    pending_user_data = Column(JSON(none_as_null=True), nullable=True)
    # "rule" when the automatic duplicates rule resolved it (services/
    # duplicates_auto.py, #872), with its reason in plain words; None by hand
    resolved_by = Column(String, nullable=True)
    resolved_why = Column(String, nullable=True)


# ─── Sync Runs ────────────────────────────────────────────────────────────────

class SyncRun(Base):
    __tablename__ = "sync_runs"
    id = Column(Integer, primary_key=True, autoincrement=True)
    provider_id = Column(Integer, ForeignKey("providers.id"), nullable=False, index=True)
    status = Column(String, default="running", index=True)  # running | completed | failed
    sync_type = Column(String, default="full")  # full | movies | series

    # Totals
    movies_new = Column(Integer, default=0)
    movies_existing = Column(Integer, default=0)
    movies_failed = Column(Integer, default=0)
    movies_skipped = Column(Integer, default=0)  # No TMDB match
    series_new = Column(Integer, default=0)
    series_existing = Column(Integer, default=0)
    series_failed = Column(Integer, default=0)
    series_skipped = Column(Integer, default=0)

    # Per-category breakdown
    category_stats = Column(JSON, default=dict)  # {cat_name: {new: x, existing: y}}

    # New additions feed
    new_movies = Column(JSON, default=list)  # [{tmdb_id, title, year, tags}]
    new_series = Column(JSON, default=list)

    # New unrecognized categories
    new_categories = Column(JSON, default=list)

    error_message = Column(Text, nullable=True)
    started_at = Column(DateTime, default=datetime.utcnow)
    completed_at = Column(DateTime, nullable=True)
    duration_seconds = Column(Integer, nullable=True)

    provider = relationship("Provider", back_populates="sync_runs")


# ─── List Subscriptions ───────────────────────────────────────────────────────

class ListSubscription(Base):
    __tablename__ = "list_subscriptions"
    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("tentacle_users.id"), nullable=True, index=True)
    name = Column(String, nullable=False)
    type = Column(String, nullable=False)  # trakt | letterboxd | imdb_rss
    url = Column(String, nullable=False)
    tag = Column(String, nullable=False)  # Tag to apply to matched content
    active = Column(Boolean, default=True)
    auto_add_radarr = Column(Boolean, default=False)
    playlist_enabled = Column(Boolean, default=False)  # Generate a Jellyfin playlist from this list
    last_fetched = Column(DateTime, nullable=True)
    last_item_count = Column(Integer, default=0)
    # What the user needs to know about the last refresh when it did not read
    # the whole list (a movies-only fallback, a page that failed), else NULL.
    last_fetch_note = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    user = relationship("TentacleUser", backref="list_subscriptions")
    items = relationship("ListItem", back_populates="list_subscription", cascade="all, delete-orphan")


# ─── List Items (cached TMDB IDs per list) ────────────────────────────────

class ListItem(Base):
    __tablename__ = "list_items"
    id = Column(Integer, primary_key=True, autoincrement=True)
    list_id = Column(Integer, ForeignKey("list_subscriptions.id"), nullable=False, index=True)
    tmdb_id = Column(Integer, nullable=True, index=True)
    imdb_id = Column(String, nullable=True, index=True)
    media_type = Column(String, default="movie")  # movie | series
    title = Column(String, nullable=True)
    year = Column(String, nullable=True)
    poster_path = Column(String, nullable=True)
    added_at = Column(DateTime, default=datetime.utcnow)

    list_subscription = relationship("ListSubscription", back_populates="items")

    # TMDB numbers films and shows separately: movie/N and tv/N are two titles,
    # and a mixed list may hold both (#365). Rows without a type are films.
    __table_args__ = (
        UniqueConstraint("list_id", "tmdb_id", "media_type", name="uq_list_item"),
    )

    @classmethod
    def of_type(cls, media_type: str):
        """Filter for the rows of one TMDB namespace ("series", else films)."""
        if media_type == "series":
            return cls.media_type == "series"
        return or_(cls.media_type.is_(None), cls.media_type != "series")


# ─── Tag Rules ────────────────────────────────────────────────────────────────

class TagRule(Base):
    __tablename__ = "tag_rules"
    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("tentacle_users.id"), nullable=True, index=True)
    name = Column(String, nullable=False)
    conditions = Column(JSON, default=list)  # [{field, operator, value}]
    output_tag = Column(String, nullable=False)
    active = Column(Boolean, default=True)
    apply_to = Column(String, default="both")  # movies | series | both
    created_at = Column(DateTime, default=datetime.utcnow)

    user = relationship("TentacleUser", backref="tag_rules")


# ─── Home Row Order (display_order persistence for SmartList rows) ───────────

class HomeRowOrder(Base):
    __tablename__ = "home_row_order"
    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("tentacle_users.id"), nullable=True, index=True)
    playlist_id = Column(String, nullable=False)
    display_order = Column(Integer, nullable=False, default=0)

    user = relationship("TentacleUser", backref="home_row_orders")

    __table_args__ = (
        UniqueConstraint("user_id", "playlist_id", name="uq_home_row_user_playlist"),
    )


# ─── Auto Playlist Toggles ────────────────────────────────────────────────────

class AutoPlaylistToggle(Base):
    __tablename__ = "auto_playlist_toggles"
    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("tentacle_users.id"), nullable=True, index=True)
    key = Column(String, nullable=False)  # e.g. "source:Netflix:movies", "builtin:recently_added_movies"
    enabled = Column(Boolean, default=False)

    user = relationship("TentacleUser", backref="auto_playlist_toggles")

    __table_args__ = (
        UniqueConstraint("user_id", "key", name="uq_auto_toggle_user_key"),
    )


# ─── Tentacle Users ──────────────────────────────────────────────────────────

class TentacleUser(Base):
    __tablename__ = "tentacle_users"
    id = Column(Integer, primary_key=True, autoincrement=True)
    jellyfin_user_id = Column(String, unique=True, nullable=False, index=True)
    display_name = Column(String, nullable=False)
    is_admin = Column(Boolean, default=False)
    profile_image_tag = Column(String, nullable=True)  # Jellyfin image tag for avatar
    notifications_enabled = Column(Boolean, default=True)  # Per-user download notifications
    # Bumped by logout: every session token carries the version it was issued
    # under, so a copy of a cookie stops working when its owner logs out.
    session_version = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.utcnow)
    # Family (services/family.py). A kids profile is an age level ("young",
    # "kids", "teens"); None = no limit. The Jellyfin policy fields it changes
    # are saved first (JSON) and put back when it's switched off.
    kids_level = Column(String, nullable=True)
    kids_saved_policy = Column(Text, nullable=True)
    # Requests from this person wait for an admin ("ask") or go straight to
    # Radarr/Sonarr/Lidarr ("direct"). Admins' own always go straight through.
    request_mode = Column(String, nullable=True, default="ask")
    invited_by = Column(String, nullable=True)   # the admin's name, for an account made in Tentacle
    invited_at = Column(DateTime, nullable=True)
    # Where they watch Live TV from (services/livetv_locations.py, a place's
    # slug: "vancouver"); None = the household's place. Set by an admin.
    livetv_location = Column(String, nullable=True)
    # An admin took Live TV away from them (People). Jellyfin's
    # EnableLiveTvAccess says it for grown-ups; a kid's follows the kids
    # channels too, so the admin's choice is kept here.
    live_tv_off = Column(Boolean, default=False)
    # When they finished (or skipped) the welcome shown at their first
    # sign-in; None = not yet. People from before the welcome count as welcomed.
    welcomed_at = Column(DateTime, nullable=True)
    # Admins: other people's downloads in their Activity and messages ("for
    # Sam"). Off = only their own (and what nobody in Tentacle asked for).
    show_others_downloads = Column(Boolean, default=True)
    # What they watch with (services/watch_prefs.py, their Subtitles & skipping
    # page). None = what the household starts people with (Server → People).
    # Subtitle languages: ISO 639-2 codes, comma-separated ("eng,fre").
    subtitle_languages = Column(String, nullable=True)
    subtitle_mode = Column(String, nullable=True)      # off | always | foreign
    skip_intro = Column(String, nullable=True)         # button | auto | off
    skip_credits = Column(String, nullable=True)       # button | auto | off
    skip_ads = Column(String, nullable=True)           # button | auto | off (ad breaks in recordings, #875)
    # "Films in" (#957): "original" or an ISO 639-2 code (their language's
    # version of a film first; services/dub_versions.py).
    audio_language = Column(String, nullable=True)


# ─── Subtitles (services/subtitles.py) ──────────────────────────────────────

class SubtitleJob(Base):
    """One title whose subtitles Tentacle gets ready ahead of time: the
    household's languages read out of the file (in the background, on the
    lowest-ranked provider slot), the missing ones fetched from a subtitle
    site, written beside the title."""
    __tablename__ = "subtitle_jobs"
    id = Column(Integer, primary_key=True, autoincrement=True)
    jellyfin_item_id = Column(String, nullable=False, unique=True, index=True)
    name = Column(String, nullable=True)               # "Show S01E02" / "Film (2020)", for the log and the page
    # queued | running | done | failed. A done job runs again when the
    # household wants a language it didn't cover (`languages`).
    state = Column(String, nullable=False, default="queued", index=True)
    # Lower first: 0 someone is watching it and asked, 1 someone is watching
    # it, 2 the rest of their season, 3 a title just added. Only what someone
    # watches (`wanted`) is fetched from the subtitle site; the rest is read
    # out of the file only.
    priority = Column(Integer, nullable=False, default=3)
    languages = Column(String, nullable=True)          # what it covered, "eng,fre"
    # Languages someone watching it wants from the subtitle site (they play it
    # with subtitles on and the file lacks them), and the ones already asked
    # for there: only these are ever fetched, never the whole household's
    # languages for every title (the site allows 5 downloads a day).
    wanted = Column(String, nullable=True)             # "eng,fre"
    fetched = Column(String, nullable=True)            # "eng"
    method = Column(String, nullable=True)             # file (local read) | stream (background read) | none
    bytes_read = Column(Integer, nullable=True)
    attempts = Column(Integer, default=0)
    error = Column(String, nullable=True)
    queued_at = Column(DateTime, default=datetime.utcnow)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)


class SubtitleFile(Base):
    """A subtitle file Tentacle wrote beside a title."""
    __tablename__ = "subtitle_files"
    id = Column(Integer, primary_key=True, autoincrement=True)
    jellyfin_item_id = Column(String, nullable=False, index=True)
    path = Column(String, nullable=False, unique=True)
    language = Column(String, nullable=False)          # ISO 639-2/B ("eng")
    hearing_impaired = Column(Boolean, default=False)
    forced = Column(Boolean, default=False)
    source = Column(String, nullable=False)            # embedded | opensubtitles
    # embedded: the file's stream index; a site's: its subtitle id (a
    # "Get another" skips the ones already tried).
    source_ref = Column(String, nullable=True)
    shifted_ms = Column(Integer, nullable=True)        # how far it was moved to line up with the sound
    created_at = Column(DateTime, default=datetime.utcnow)


class ArtworkCheck(Base):
    """A title whose logo in Jellyfin was checked against the household's
    artwork language (services/artwork_check.py, #888)."""
    __tablename__ = "artwork_checks"
    id = Column(Integer, primary_key=True, autoincrement=True)
    media_type = Column(String, nullable=False)        # movie | series
    tmdb_id = Column(Integer, nullable=False)
    language = Column(String, nullable=False)          # the household language it was checked for ("en")
    # The language of the logo it has now: "en", "de", "" (a logo without
    # text), None (none fits: no logo), "other" (one Tentacle can't place,
    # such as one an admin uploaded: left as it is).
    logo_language = Column(String, nullable=True)
    action = Column(String, nullable=True)             # kept | set | removed | left
    checked_at = Column(DateTime, default=datetime.utcnow)
    __table_args__ = (UniqueConstraint("media_type", "tmdb_id", name="uq_artwork_check"),)


class TrailerCheck(Base):
    """A title Jellyfin had no trailer for, checked against TMDB's videos
    (services/trailer_check.py, #933)."""
    __tablename__ = "trailer_checks"
    id = Column(Integer, primary_key=True, autoincrement=True)
    media_type = Column(String, nullable=False)        # movie | series
    tmdb_id = Column(Integer, nullable=False)
    # written (put into its .nfo) | has (its .nfo named one already) | none
    # (TMDB has no trailer or teaser) | no_nfo (no .nfo Tentacle may change)
    # | failed
    action = Column(String, nullable=True)
    checked_at = Column(DateTime, default=datetime.utcnow)
    __table_args__ = (UniqueConstraint("media_type", "tmdb_id", name="uq_trailer_check"),)


class ImdbRating(Base):
    """A title's IMDb score and its Rotten Tomatoes score, by IMDb id
    (services/ratings.py). Jellyfin shows CommunityRating as the IMDb score
    and CriticRating as Rotten Tomatoes on every Tentacle client."""
    __tablename__ = "imdb_ratings"
    id = Column(Integer, primary_key=True, autoincrement=True)
    imdb_id = Column(String, nullable=False, unique=True, index=True)
    media_type = Column(String, nullable=True)         # "movie" | "series": the title it was last seen on
    tmdb_id = Column(Integer, nullable=True, index=True)
    rating = Column(Float, nullable=True)              # IMDb's aggregate rating; None = IMDb has none
    fetched_at = Column(DateTime, nullable=True)       # when IMDb was last asked
    rt_score = Column(Integer, nullable=True)          # Rotten Tomatoes %, as Jellyfin's CriticRating has it
    rt_tried_at = Column(DateTime, nullable=True)      # last fill-only refresh asked for a missing RT score


class ReleaseCheck(Base):
    """What the release checks of a searching title have found so far
    (services/arr_insight.py, #907), kept across restarts: how often its
    automatic check runs (each answer the same as the last waits longer) and
    when Activity calls it "Not found yet" (nobody has uploaded it for days).
    key: arr_insight.title_key(). state: none | rejected | usable | delayed."""
    __tablename__ = "release_checks"
    id = Column(Integer, primary_key=True, autoincrement=True)
    key = Column(String, nullable=False, unique=True)
    media_type = Column(String, nullable=False)        # movie | series
    tmdb_id = Column(Integer, default=0)
    tvdb_id = Column(Integer, default=0)
    state = Column(String, nullable=True)              # the last check's answer
    short = Column(String, nullable=True)              # its card line
    summary = Column(String, nullable=True)
    scope = Column(String, nullable=True)              # the episode a show's check was for ("S02E03")
    checks = Column(Integer, default=0)                # every check of this title
    same = Column(Integer, default=0)                  # checks in a row with this answer (and scope)
    first_checked = Column(DateTime, nullable=True)
    last_checked = Column(DateTime, nullable=True)
    empty_since = Column(DateTime, nullable=True)      # first check of the current run of "none"
    last_seen = Column(DateTime, nullable=True)        # the last check that found any release
    # The last time the title was in Radarr/Sonarr's searching list. A title
    # away from it for a day was found or dropped: a new request starts afresh.
    present_at = Column(DateTime, nullable=True)


class OfflineSave(Base):
    """A title someone tapped Save offline on, whose copy the server makes
    first (services/offline_saves.py): one per person, title and kind of
    device. Gone once the device has it (or they removed it)."""
    __tablename__ = "offline_saves"
    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("tentacle_users.id"), nullable=False, index=True)
    jellyfin_item_id = Column(String, nullable=False, index=True)
    device = Column(String, nullable=False, default="pc")       # phone | pc (what kind of copy)
    caps = Column(String, nullable=False, default="")           # what its browser plays besides H.264 ("hevc")
    name = Column(String, nullable=True)                        # "Bluey S1E2" / "Madden (2026)", for the message
    copy_key = Column(String, nullable=False, index=True)       # the server's copy (services/offline_convert.job_key)
    state = Column(String, nullable=False, default="preparing")  # preparing | ready | failed
    error = Column(String, nullable=True)
    size = Column(BigInteger, nullable=True)                    # the finished copy's size
    push_endpoint = Column(String, nullable=True)               # the asking browser's push address, if it gave one
    created_at = Column(DateTime, default=datetime.utcnow)
    ready_at = Column(DateTime, nullable=True)
    notified_at = Column(DateTime, nullable=True)


class PushSubscription(Base):
    """A browser that may show this person Tentacle's messages with no page
    open (Web Push, services/web_push.py): "<title> is ready to save"."""
    __tablename__ = "push_subscriptions"
    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("tentacle_users.id"), nullable=False, index=True)
    endpoint = Column(String, nullable=False, unique=True)
    p256dh = Column(String, nullable=False)
    auth = Column(String, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    last_sent_at = Column(DateTime, nullable=True)


class SegmentJob(Base):
    """One episode (or film) whose intro and end credits Tentacle looks for
    (services/segments.py): its first and last minutes read in the
    background, compared with the other episodes of its season."""
    __tablename__ = "segment_jobs"
    id = Column(Integer, primary_key=True, autoincrement=True)
    jellyfin_item_id = Column(String, nullable=False, unique=True, index=True)
    season_id = Column(String, nullable=True, index=True)
    name = Column(String, nullable=True)
    state = Column(String, nullable=False, default="queued", index=True)   # queued | running | done | failed
    priority = Column(Integer, nullable=False, default=2)
    duration_s = Column(Integer, nullable=True)
    tail_start_s = Column(Integer, nullable=True)       # where its end fingerprint starts
    attempts = Column(Integer, default=0)
    error = Column(String, nullable=True)
    queued_at = Column(DateTime, default=datetime.utcnow)
    finished_at = Column(DateTime, nullable=True)


class MediaSegment(Base):
    """Where one copy's intro or end credits are (published to Jellyfin as
    media segments by the plugin). Per copy: a stream and a download of the
    same episode are separate Jellyfin items and can be cut differently."""
    __tablename__ = "media_segments"
    id = Column(Integer, primary_key=True, autoincrement=True)
    jellyfin_item_id = Column(String, nullable=False, index=True)
    kind = Column(String, nullable=False)              # intro | credits
    start_ms = Column(Integer, nullable=False)
    end_ms = Column(Integer, nullable=False)
    source = Column(String, nullable=False)            # chapters | audio | black
    created_at = Column(DateTime, default=datetime.utcnow)

    __table_args__ = (UniqueConstraint("jellyfin_item_id", "kind", name="uq_media_segment_item_kind"),)


class AdBreakJob(Base):
    """One finished Live TV recording whose ad breaks Tentacle looks for
    (services/ad_breaks.py, #875): read once in the background, at idle
    priority, when nothing plays or records. Its sound and picture series are
    kept in /data/cache/ad_breaks, so the breaks are worked out again cheaply
    when newer recordings arrive (an ad airs again)."""
    __tablename__ = "ad_break_jobs"
    id = Column(Integer, primary_key=True, autoincrement=True)
    jellyfin_item_id = Column(String, nullable=False, unique=True, index=True)
    name = Column(String, nullable=True)
    recorded_at = Column(DateTime, nullable=True)       # Jellyfin's DateCreated: newest first
    state = Column(String, nullable=False, default="queued", index=True)   # queued | running | done | failed
    attempts = Column(Integer, default=0)
    read_bytes = Column(Integer, default=0)             # how far the read got (a pause carries on here)
    duration_s = Column(Integer, nullable=True)
    cpu_s = Column(Integer, nullable=True)              # what reading it cost
    detector = Column(Integer, nullable=True)           # ad_detect version its breaks come from
    error = Column(String, nullable=True)
    queued_at = Column(DateTime, default=datetime.utcnow)
    finished_at = Column(DateTime, nullable=True)


class AdBreak(Base):
    """One ad break in a Live TV recording (published to Jellyfin as a
    Commercial media segment by the plugin). how: repeat (its sound airs
    elsewhere too) | black_silence (black frames with silence, logo off)."""
    __tablename__ = "ad_breaks"
    id = Column(Integer, primary_key=True, autoincrement=True)
    jellyfin_item_id = Column(String, nullable=False, index=True)
    start_ms = Column(Integer, nullable=False)
    end_ms = Column(Integer, nullable=False)
    how = Column(String, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)


class SubtitleTried(Base):
    """A site subtitle someone said was wrong: "Get another" never brings it back."""
    __tablename__ = "subtitle_tried"
    id = Column(Integer, primary_key=True, autoincrement=True)
    jellyfin_item_id = Column(String, nullable=False, index=True)
    language = Column(String, nullable=False)
    source_ref = Column(String, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)


# ─── Notifications ───────────────────────────────────────────────────────────

class Notification(Base):
    __tablename__ = "notifications"
    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("tentacle_users.id"), nullable=False, index=True)
    tmdb_id = Column(Integer, nullable=False)
    media_type = Column(String, nullable=False, default="movie")  # movie | series
    title = Column(String, nullable=False)
    message = Column(String, nullable=False)
    poster_path = Column(String, nullable=True)
    jellyfin_item_id = Column(String, nullable=True)  # For click-to-play navigation
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    dismissed_at = Column(DateTime, nullable=True)
    # "download" (ready to watch), "request" (asked for / approved / declined)
    # or "problem" (admins only: services/admin_alerts.py).
    kind = Column(String, nullable=True, default="download")
    # Whose download it is, when the message went to an admin about someone
    # else's ("for Sam"); None = the reader's own.
    for_user_id = Column(Integer, nullable=True)
    # The MediaRequest an admin's "asked for this" message is about (its
    # Approve / Decline buttons); None on every other message.
    request_id = Column(Integer, nullable=True)

    user = relationship("TentacleUser", backref="notifications")


# ─── Download Requests (track who requested a download via Tentacle UI) ──────

class DownloadRequest(Base):
    __tablename__ = "download_requests"
    id = Column(Integer, primary_key=True, autoincrement=True)
    tmdb_id = Column(Integer, nullable=False, index=True)
    media_type = Column(String, nullable=False, default="movie")  # movie | series
    user_id = Column(Integer, ForeignKey("tentacle_users.id"), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    user = relationship("TentacleUser", backref="download_requests")

    # One per person per title (#959): everyone who asked for it sees it in
    # their Activity and is told when it's ready. Radarr/Sonarr still get one
    # add; a non-admin's cancel drops only their own row while others remain.
    __table_args__ = (
        UniqueConstraint("tmdb_id", "media_type", "user_id", name="uq_download_request"),
    )


class PendingFavourite(Base):
    """A title someone asked for with "Add to my favourites too" (#956): it
    becomes a favourite of theirs in Jellyfin as soon as it is there, from a
    download or a provider stream alike (services/pending_favourites.py). One
    per person per title; the row goes once the favourite is set, or when
    nothing is coming any more (request cancelled or declined)."""
    __tablename__ = "pending_favourites"
    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("tentacle_users.id"), nullable=False, index=True)
    tmdb_id = Column(Integer, nullable=False, index=True)
    media_type = Column(String, nullable=False, default="movie")  # movie | series
    # The person had a request of their own when they asked (a download
    # request or one waiting for an admin): once it's gone, so is the wish.
    # False: Radarr/Sonarr already had it (the admin's own add).
    own_request = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("user_id", "tmdb_id", "media_type", name="uq_pending_favourite"),
    )


class DownloadHistory(Base):
    """Every download a person sent to Radarr/Sonarr, straight away or approved
    (services/download_history.py). Unlike DownloadRequest (one per person per title,
    deleted when the download goes) these rows stay: they are the admin's
    "everything each person has downloaded". Its status is worked out from the
    library when it's read."""
    __tablename__ = "download_history"
    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("tentacle_users.id"), nullable=False, index=True)
    tmdb_id = Column(Integer, nullable=False, index=True)
    media_type = Column(String, nullable=False, default="movie")  # movie | series
    via = Column(String, nullable=False, default="")    # "" straight away | "approved by <admin>" | "list '<name>' ..."
    title = Column(String, nullable=True)               # kept once known, so a removed title keeps its name
    year = Column(String, nullable=True)
    poster_path = Column(String, nullable=True)
    asked_at = Column(DateTime, default=datetime.utcnow, index=True)   # when the person asked
    created_at = Column(DateTime, default=datetime.utcnow)             # when it went to Radarr/Sonarr


# ─── Requests waiting for an admin (services/approvals.py) ────────────────────

class MediaRequest(Base):
    """A family member's request that waits for an admin's yes or no. `payload`
    is the original request body (JSON), replayed as that person on approval."""
    __tablename__ = "media_requests"
    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("tentacle_users.id"), nullable=False, index=True)
    kind = Column(String, nullable=False)           # movie | series | album
    tmdb_id = Column(Integer, nullable=True, index=True)
    tvdb_id = Column(Integer, nullable=True)
    title = Column(String, nullable=False, default="")
    year = Column(String, nullable=True)
    poster_path = Column(String, nullable=True)
    payload = Column(Text, nullable=False, default="{}")
    status = Column(String, nullable=False, default="pending", index=True)  # pending | approved | declined | failed
    note = Column(String, nullable=True)            # the admin's reason, or why the approved add failed
    decided_by = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    decided_at = Column(DateTime, nullable=True)

    user = relationship("TentacleUser", backref="media_requests")


# ─── Problems the admin was told about (services/admin_alerts.py) ─────────────

class AdminAlert(Base):
    """One problem, told to the admins once when it starts and once when it's over."""
    __tablename__ = "admin_alerts"
    id = Column(Integer, primary_key=True, autoincrement=True)
    key = Column(String, nullable=False, unique=True)   # e.g. "disk:/media/movies", "livetv:setup"
    area = Column(String, nullable=False)               # livetv | guide | library | requests | downloads | server | storage
    title = Column(String, nullable=False)
    message = Column(String, nullable=False)
    active = Column(Boolean, default=True, index=True)
    started_at = Column(DateTime, default=datetime.utcnow)
    last_seen_at = Column(DateTime, default=datetime.utcnow)
    resolved_at = Column(DateTime, nullable=True)


class MusicArtist(Base):
    """An artist in Lidarr, as Tentacle last saw it (music module)."""
    __tablename__ = "music_artists"
    id = Column(Integer, primary_key=True, autoincrement=True)
    mbid = Column(String, nullable=False, unique=True, index=True)   # MusicBrainz artist id
    lidarr_artist_id = Column(Integer, index=True)
    name = Column(String, nullable=False, default="")
    sort_name = Column(String, default="")
    disambiguation = Column(String, default="")
    path = Column(String, default="")          # the artist's folder, as Lidarr sees it
    updated_at = Column(DateTime, default=datetime.utcnow)
    # Artist picture (services/music/pictures.py): "" (not checked) | set | ok |
    # waiting (the player hasn't scanned the artist yet) | review | error
    picture_status = Column(String, default="", index=True)
    picture_source = Column(String, default="")    # artist.jpg | deezer | upload
    picture_note = Column(Text)                    # why it needs review / what failed
    picture_candidates = Column(JSON)              # Deezer candidates for the review page
    picture_checked_at = Column(DateTime)


class MusicAlbum(Base):
    """An album (MusicBrainz release group) in Lidarr, with Tentacle's verdict on
    its pinned release. A snapshot kept by the music module; Lidarr is the truth."""
    __tablename__ = "music_albums"
    id = Column(Integer, primary_key=True, autoincrement=True)
    mbid = Column(String, nullable=False, unique=True, index=True)   # release group id
    lidarr_album_id = Column(Integer, index=True)
    lidarr_artist_id = Column(Integer, index=True)
    artist_mbid = Column(String, index=True, default="")
    artist_name = Column(String, default="")
    title = Column(String, nullable=False, default="")
    album_type = Column(String, default="")          # Album | EP | Single | ...
    secondary_types = Column(String, default="")     # comma-separated: Live, Compilation, ...
    release_date = Column(String, default="")
    monitored = Column(Boolean, default=False)
    any_release_ok = Column(Boolean, default=True)
    track_count = Column(Integer, default=0)         # of the pinned release
    track_file_count = Column(Integer, default=0)
    size_on_disk = Column(Integer, default=0)
    cover_url = Column(String, default="")
    # Tentacle's verdict (services/music/original.py): right | repin | repin_trim |
    # repin_download | review; empty until checked.
    category = Column(String, default="", index=True)
    verdict = Column(JSON)
    checked_at = Column(DateTime)
    check_error = Column(Text)
    requested_by = Column(Integer, ForeignKey("tentacle_users.id"))
    requested_at = Column(DateTime)
    # A request whose pin and search haven't happened yet (jobs.finish_request):
    # kept in the database so a restart or a lost reply can't drop it (#242).
    request_pending = Column(Boolean, default=False)
    request_choice = Column(JSON)   # the user's pick of a tracklist, for that job
    updated_at = Column(DateTime, default=datetime.utcnow)


class MusicImport(Base):
    """A Spotify playlist imported by a user (music module): its songs and the
    original studio album each one resolved to (services/music/spotify.py)."""
    __tablename__ = "music_imports"
    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("tentacle_users.id"), index=True)
    name = Column(String, default="")
    source = Column(String, default="")          # spotify_url | exportify_csv
    url = Column(String, default="")             # the playlist link, for Refresh
    status = Column(String, default="resolving")  # resolving | ready | error
    done = Column(Integer, default=0)            # songs resolved so far
    total = Column(Integer, default=0)
    # [{title, artist, album, album_artist, result: {mbid, title, artist, artist_mbid,
    #   year} | {reason}}]
    tracks = Column(JSON)
    outcomes = Column(JSON)                      # {release group id: "requested" | why not}
    left_out = Column(Integer, default=0)        # songs past MAX_TRACKS, not imported (shown)
    error = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow)


# ─── Activity Log ─────────────────────────────────────────────────────────────

class ActivityLog(Base):
    __tablename__ = "activity_log"
    id = Column(Integer, primary_key=True, autoincrement=True)
    event = Column(String, nullable=False)       # e.g. "vod_sync", "radarr_scan", "radarr_add", "sonarr_add", "list_fetch", "jellyfin_push"
    message = Column(String, nullable=False)      # Human-readable: "VOD sync completed — 12 new movies, 3 new series"
    detail = Column(JSON, nullable=True)          # Optional extra data
    created_at = Column(DateTime, default=datetime.utcnow, index=True)


# ─── Mislabelled provider streams ─────────────────────────────────────────────

class BlockedStream(Base):
    """A provider stream that must never be imported again.

    IPTV providers mislabel streams: one called "The Decline of Western
    Civilization" served a different film entirely. Tentacle can only trust
    the provider's name, so the fix is to remember the stream and skip it on
    every sync. Keyed by the Xtream stream id, or the full stream URL for an M3U
    provider (whose entries have no stable id).
    """
    __tablename__ = "blocked_streams"
    id = Column(Integer, primary_key=True, autoincrement=True)
    provider_id = Column(Integer, ForeignKey("providers.id"), nullable=False, index=True)
    media_type = Column(String, nullable=False, default="movie")
    stream_key = Column(String, nullable=False)    # stream id, or the stream URL
    tmdb_id = Column(Integer, nullable=True)        # what it had been matched to
    title = Column(String, nullable=True)
    reason = Column(String, nullable=True)
    blocked_by = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    # The provider's own label of the stream ("<name>\t<container>"), stored by
    # the sync while it lists the stream: a stream re-listed under a new id
    # with this exact label is held for the admin, never imported silently.
    label = Column(String, nullable=True)

    __table_args__ = (
        UniqueConstraint("provider_id", "media_type", "stream_key", name="uq_blocked_stream"),
    )


class MatchOverride(Base):
    """"This provider stream is really this film." Set when an admin fixes a
    mislabelled stream; the sync uses it instead of matching the provider's
    label, so the fix survives every night."""
    __tablename__ = "match_overrides"
    id = Column(Integer, primary_key=True, autoincrement=True)
    provider_id = Column(Integer, ForeignKey("providers.id"), nullable=False, index=True)
    media_type = Column(String, nullable=False, default="movie")
    stream_key = Column(String, nullable=False)     # stream id, or the stream URL
    tmdb_id = Column(Integer, nullable=False)        # the film it really is
    previous_tmdb_id = Column(Integer, nullable=True)
    title = Column(String, nullable=True)
    set_by = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    # The provider's label of the stream ("<name>\t<container>"), stored by the
    # sync: when the provider re-lists the stream under a new id with this
    # exact label, the fix follows it (moved_from = the key it had before, for
    # the admin's Undo).
    label = Column(String, nullable=True)
    moved_from = Column(String, nullable=True)

    __table_args__ = (
        UniqueConstraint("provider_id", "media_type", "stream_key", name="uq_match_override"),
    )


class MatchSuspect(Base):
    """A VOD title whose real length is far from what TMDB says it should be —
    likely a different film under the provider's label. Found once Jellyfin has
    probed the stream (on first play); the admin removes it or dismisses it."""
    __tablename__ = "match_suspects"
    id = Column(Integer, primary_key=True, autoincrement=True)
    tmdb_id = Column(Integer, nullable=False)
    media_type = Column(String, nullable=False, default="movie")
    title = Column(String, nullable=True)
    expected_minutes = Column(Integer, nullable=True)   # TMDB runtime
    actual_minutes = Column(Integer, nullable=True)     # Jellyfin's probe of the stream
    jellyfin_item_id = Column(String, nullable=True)
    dismissed = Column(Boolean, default=False)
    detected_at = Column(DateTime, default=datetime.utcnow)
    # None: flagged by its played length. "relist_followed": a fixed stream was
    # re-listed and the fix followed it; "relist_blocked": a re-listed stream is
    # labelled like one the admin blocked. The runtime check leaves these alone.
    reason = Column(String, nullable=True)
    # "evidence" flags (#309): why, in words for the card ("Your provider says
    # this stream is ..."), and the film the evidence points to, offered first
    # in Fix it.
    detail = Column(String, nullable=True)
    suggested_tmdb_id = Column(Integer, nullable=True)

    __table_args__ = (
        UniqueConstraint("tmdb_id", "media_type", name="uq_match_suspect"),
    )


class StreamEvidence(Base):
    """What a provider itself says about one of its VOD streams (#309): its
    label, the TMDB id the panel attaches, and the length its get_vod_info
    answer gives. Kept from answers Tentacle already gets (the sync's listing,
    the health sweep's catalogue check), never from a request of its own, so a
    match can be checked without anybody playing the title."""
    __tablename__ = "stream_evidence"
    id = Column(Integer, primary_key=True, autoincrement=True)
    provider_id = Column(Integer, nullable=False, index=True)
    media_type = Column(String, nullable=False, default="movie")
    stream_key = Column(String, nullable=False)       # as MatchOverride/BlockedStream
    label = Column(String, nullable=True)             # the provider's name for it
    provider_tmdb_id = Column(Integer, nullable=True)
    provider_seconds = Column(Integer, nullable=True)  # get_vod_info's duration
    played_seconds = Column(Integer, nullable=True)    # Jellyfin's probe once played (the runtime check's)
    updated_at = Column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("provider_id", "media_type", "stream_key", name="uq_stream_evidence"),
    )


# ─── Deletion Log ─────────────────────────────────────────────────────────────

class DeletionLog(Base):
    """Audit trail for every destructive action Tentacle takes — manual deletes,
    webhook-driven cleanup, nightly sweeps, provider cascades, download fixes.
    Separate from ActivityLog: structured per-item records with size/reason,
    not feed messages."""
    __tablename__ = "deletion_log"
    id = Column(Integer, primary_key=True, autoincrement=True)
    kind = Column(String, nullable=False)         # download-delete | jellyfin-delete | provider-cascade | duplicate-resolve | orphan-sweep | vod-sweep | stale-cleanup | download-fix | stream-health
    name = Column(String, nullable=False)          # Title or item label
    media_type = Column(String, nullable=True)     # movie | series | None
    size_bytes = Column(Integer, nullable=True)
    reason = Column(String, nullable=False, default="manual")  # manual | auto | webhook
    detail = Column(Text, nullable=True)           # What exactly happened
    user_name = Column(String, nullable=True)      # Display name for manual actions
    created_at = Column(DateTime, default=datetime.utcnow, index=True)


# ─── Stream Health ────────────────────────────────────────────────────────────

class StreamHealth(Base):
    """Known-bad registry for VOD .strm files whose streams no longer work.
    Entries are re-verified periodically and auto-cleared if the stream
    recovers — a bad mark must never silently become permanent bookkeeping."""
    __tablename__ = "stream_health"
    id = Column(Integer, primary_key=True, autoincrement=True)
    media_type = Column(String, nullable=False)     # movie | series
    tmdb_id = Column(Integer, nullable=False, index=True)
    title = Column(String, nullable=False)
    episode = Column(String, nullable=True)          # "S01E02" for series entries
    strm_path = Column(String, nullable=False)
    stream_url = Column(String, nullable=True)
    fail_count = Column(Integer, default=1)
    first_failed_at = Column(DateTime, default=datetime.utcnow)
    last_checked_at = Column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("strm_path", name="uq_stream_health_path"),
    )


# ─── Live TV Channels ────────────────────────────────────────────────────────

class LiveChannel(Base):
    __tablename__ = "live_channels"
    id = Column(Integer, primary_key=True, autoincrement=True)
    provider_id = Column(Integer, ForeignKey("providers.id"), nullable=False, index=True)

    # Channel identity
    name = Column(String, nullable=False)
    # The user's own name for the channel. Channel syncs rewrite `name` from
    # the provider every time and never touch this, so a rename survives.
    custom_name = Column(String, nullable=True)
    channel_number = Column(Integer, nullable=True)  # User-assignable
    stream_id = Column(String, nullable=True)  # Xtream stream_id or M3U index
    # M3U only: the hash of the channel's CURRENT name + URL, what a sync
    # matches the playlist by. stream_id is the GuideNumber Jellyfin keys the
    # channel, its timers and favourites on, so it keeps its first value when
    # the URL changes (#259). NULL (rows from before it existed) = stream_id.
    m3u_key = Column(String, nullable=True)

    # Stream info
    stream_url = Column(String, nullable=False)

    # Metadata
    logo_url = Column(String, nullable=True)
    # The admin's own logo (a URL): channel syncs rewrite `logo_url` from the
    # provider and never touch this, so it wins (a provider's wrong logo).
    custom_logo_url = Column(String, nullable=True)
    # The logo the fallback chain found when the provider's is missing, dead,
    # not a picture, or one group picture many different channels share
    # (services/channel_logos.py, #137), and where it came from: "same
    # channel" (another feed of it), "guide" (the guide feed's icon),
    # "library" (the open logo library) or "cache" (Tentacle's copy of the
    # provider's logo from when it still worked). NULL: the provider's is fine.
    auto_logo_url = Column(String, nullable=True)
    auto_logo_source = Column(String, nullable=True)
    group_title = Column(String, nullable=True)  # Category/group from provider
    epg_channel_id = Column(String, nullable=True)  # tvg-id for EPG matching
    # The admin's own guide id for the channel. Channel syncs never touch it,
    # and it wins over everything below (#141).
    epg_id_override = Column(String, nullable=True)
    # The feed channel the last EPG sync matched by NAME, because the tvg-id
    # was missing or the feed did not carry it (#141), or the feed's spelling
    # of a tvg-id it lists only in other case (#523). Recomputed every sync.
    epg_name_match = Column(String, nullable=True)

    # Management
    enabled = Column(Boolean, default=False)  # User must enable channels
    sort_order = Column(Integer, default=0)

    # The background stream checker (services/livetv_checker.py): "works" /
    # "broken" (two failed checks in a row) / NULL = not checked yet; when it
    # last got a verdict (UTC), failed checks in a row, and the last outcome.
    check_state = Column(String, nullable=True)
    check_at = Column(DateTime, nullable=True)
    check_fails = Column(Integer, nullable=True)
    check_detail = Column(String, nullable=True)

    # Xtream: since when (UTC) a complete channel sync no longer found it in
    # its group (routers/livetv._mark_gone_channels); NULL = listed. The row
    # stays, with its number, names and switch, for when it comes back; after
    # GONE_DAYS it leaves the lineup.
    provider_missing_since = Column(DateTime, nullable=True)

    # Catch-up (#867, services/catchup.py): how many days of what the channel
    # aired the provider keeps (NULL = no archive), and how a replay is
    # addressed ("xc", or the M3U catchup mode and its template). Rewritten
    # by every channel sync from the provider's own fields.
    catchup_days = Column(Integer, nullable=True)
    catchup_source = Column(String, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    provider = relationship("Provider", back_populates="live_channels")

    __table_args__ = (
        UniqueConstraint("provider_id", "stream_id", name="uq_live_channel_stream"),
    )

    @property
    def guide_name(self) -> str:
        """The name Jellyfin's guide shows: the user's name, else the provider's."""
        return (self.custom_name or "").strip() or self.name

    @property
    def guide_logo(self):
        """The logo people see: the admin's, else the one the fallback chain
        found (services/channel_logos.py), else the provider's."""
        return (self.custom_logo_url or "").strip() or self.auto_logo_url or self.logo_url or None

    @property
    def automatic_logo(self):
        """guide_logo without the admin's: what the channel shows by itself."""
        return self.auto_logo_url or self.logo_url or None

    @property
    def guide_epg_id(self):
        """The guide id this channel's programmes are stored and served under:
        the override, else a name match, else the provider's tvg-id."""
        return ((self.epg_id_override or "").strip() or self.epg_name_match
                or (self.epg_channel_id or "").strip() or None)

    @property
    def epg_match(self):
        """How guide_epg_id was chosen: "override", "name", "tvg-id" or None.
        A name match that is the tvg-id in other case is a tvg-id match (#523)."""
        if (self.epg_id_override or "").strip():
            return "override"
        tvg = (self.epg_channel_id or "").strip()
        if self.epg_name_match and self.epg_name_match.casefold() != tvg.casefold():
            return "name"
        return "tvg-id" if tvg else None


class LiveChannelGroup(Base):
    __tablename__ = "live_channel_groups"
    id = Column(Integer, primary_key=True, autoincrement=True)
    provider_id = Column(Integer, ForeignKey("providers.id"), nullable=False, index=True)
    name = Column(String, nullable=False)
    category_id = Column(String, nullable=True)  # Provider's internal category ID
    enabled = Column(Boolean, default=False)  # Enable/disable entire group
    channel_count = Column(Integer, default=0)
    # New from the provider (services/provider_new.py): review_state "new" /
    # "dismissed" / "reviewed" (NULL = there before reviews existed, or part
    # of the provider's first setup), first_seen_at, reviewed_at, looked_at
    # (the admin ticked it to look at its channels: the checker tries them
    # first) and channels_read_at (its channels last read from the provider).
    review_state = Column(String, nullable=True)
    first_seen_at = Column(DateTime, nullable=True)
    reviewed_at = Column(DateTime, nullable=True)
    looked_at = Column(DateTime, nullable=True)
    channels_read_at = Column(DateTime, nullable=True)

    __table_args__ = (
        UniqueConstraint("provider_id", "name", name="uq_live_group"),
    )


class LiveUserLineup(Base):
    """One person's Live TV: everything the household has (the shared "All
    channels" tuner), or a list of their own (a tuner of their own in
    Jellyfin). No row = all channels."""
    __tablename__ = "live_user_lineups"
    id = Column(Integer, primary_key=True, autoincrement=True)
    jellyfin_user_id = Column(String, unique=True, nullable=False, index=True)  # no dashes
    own_list = Column(Boolean, default=False)
    # The address Jellyfin was given for this person's tuner, kept as it was
    # first given: Jellyfin keys every channel (and so its favourites and
    # recordings) on the tuner's URL, so it must never change by itself.
    tuner_url = Column(String, nullable=True)
    # What Jellyfin was last set up with (own_list as of the last sync), so a
    # switch is noticed and the person's favourites are carried across.
    synced_own_list = Column(Boolean, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class LiveUserChannel(Base):
    """A channel on someone's own list, in their order (their numbers are
    1, 2, 3... in this order). `channel_key` is "c<live_channels.id>" or
    "y<youtube_channels.id>"."""
    __tablename__ = "live_user_channels"
    id = Column(Integer, primary_key=True, autoincrement=True)
    jellyfin_user_id = Column(String, nullable=False, index=True)
    channel_key = Column(String, nullable=False)
    position = Column(Integer, nullable=False, default=0)

    __table_args__ = (
        UniqueConstraint("jellyfin_user_id", "channel_key", name="uq_live_user_channel"),
    )


class LiveNetwork(Base):
    """One network the provider lists many times (per city, quality or time
    zone feed): one pool entry, key "n<id>", streaming the variant the admin
    chose (services/livetv_catalog.py). Kept when it empties, so its key and
    Jellyfin channel stay the same if its channels come back."""
    __tablename__ = "live_networks"
    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String, nullable=False)
    # What the channels' names reduce to (services/livetv_names.fold_key);
    # NULL for a network the admin made by merging.
    fold_key = Column(String, nullable=True, index=True)
    # The admin's choice of variant; NULL = the default (auto_channel_id).
    chosen_channel_id = Column(Integer, ForeignKey("live_channels.id", ondelete="SET NULL"), nullable=True)
    # The default variant, chosen at every refresh.
    auto_channel_id = Column(Integer, ForeignKey("live_channels.id", ondelete="SET NULL"), nullable=True)
    # Merged into another network: its channels and key went there.
    merged_into = Column(Integer, ForeignKey("live_networks.id", ondelete="SET NULL"), nullable=True)
    name_set = Column(Boolean, default=False)    # the admin named it: refreshes keep the name
    excluded = Column(Boolean, default=False)    # the admin took it out of the pool
    dissolved = Column(Boolean, default=False)   # split up: never folded again
    types = Column(String, nullable=True)        # comma-separated, the admin's (NULL = automatic)
    custom_logo_url = Column(String, nullable=True)  # the admin's logo (NULL = the variants')


class LiveChannelCatalog(Base):
    """A channel's place in the catalog: the network it folds into (NULL =
    on its own)."""
    __tablename__ = "live_channel_catalog"
    channel_id = Column(Integer, ForeignKey("live_channels.id", ondelete="CASCADE"), primary_key=True)
    network_id = Column(Integer, ForeignKey("live_networks.id", ondelete="SET NULL"), nullable=True, index=True)
    pinned = Column(Boolean, default=False)      # the admin split or merged it: folding leaves it where it is
    types = Column(String, nullable=True)        # comma-separated, the admin's (NULL = automatic)
    # The pool key it was last served under, so a change leaves an alias
    # (NULL = never served under another key than c<channel_id>).
    pool_key = Column(String, nullable=True)


class LiveKeyAlias(Base):
    """A pool key that stopped being one (folded, merged, split) and the key
    it became: people's lists, favourites and recordings follow it."""
    __tablename__ = "live_key_aliases"
    old_key = Column(String, primary_key=True)
    new_key = Column(String, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)


class LiveLogo(Base):
    """A channel logo address Tentacle checked and keeps a copy of
    (services/channel_logos.py, #137), keyed by the address without its query
    (panels add a cache buster per channel). state: "ok" (a picture; its copy
    is `file` in the logo cache), "bad" (answers, but no picture or a tiny
    placeholder) or "dead" (fails twice in a row: `fails`). A copy outlives a
    logo that went dead, so the guide keeps it."""
    __tablename__ = "live_logos"
    url = Column(String, primary_key=True)
    state = Column(String, nullable=True)
    fails = Column(Integer, default=0)
    file = Column(String, nullable=True)
    detail = Column(String, nullable=True)
    checked_at = Column(DateTime, nullable=True)


class LivePoolArrival(Base):
    """Every key the pool has had and when it joined (services/livetv_catalog.py
    _mark_new): My channels marks the ones that joined lately New. added_at
    is NULL for the keys there when the record started, and for a key that
    took over a known one (folding)."""
    __tablename__ = "live_pool_arrivals"
    key = Column(String, primary_key=True)
    added_at = Column(DateTime, nullable=True)


class RecordingRule(Base):
    """What to record from the guide (services/recording_rules): a team of a
    league ("kind" team: league + team, from leagues.json) or typed words
    ("kind" keywords, in recording_rule_terms). New rules start in preview:
    they show what they would record and book nothing. owner_user_id is the
    person who made it (TentacleUser.id); recordings themselves are the
    household's, as Jellyfin's are."""
    __tablename__ = "recording_rules"
    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String, nullable=False)
    kind = Column(String, nullable=False, default="team")      # team | keywords | series
    league = Column(String, nullable=True)                      # leagues.json id ("nhl"), team and series rules
    team = Column(String, nullable=True)                        # the team's id in that league ("tor")
    home_away = Column(String, nullable=False, default="both")  # both | home | away (team rules)
    match_all = Column(Boolean, default=False)                  # keywords: every term, not any one
    search_description = Column(Boolean, default=False)         # keywords: also the programme's description
    min_minutes = Column(Integer, nullable=True)                # shorter listings aren't it (sports: a recap, a pregame)
    pre_padding_minutes = Column(Integer, nullable=False, default=5)
    post_padding_minutes = Column(Integer, nullable=False, default=60)
    playoff_extra_minutes = Column(Integer, nullable=False, default=0)   # added after a playoff game
    pregame_next = Column(Boolean, default=True)                # a matching pregame show: record what follows it
    skip_replays = Column(Boolean, default=True)
    mode = Column(String, nullable=False, default="preview")    # preview | record
    active = Column(Boolean, default=True)
    priority = Column(Integer, nullable=False, default=0)
    # what the recordings space limit (services/recording_space) never deletes:
    # everything it recorded, or its newest keep_last recordings
    keep_forever = Column(Boolean, default=False)
    keep_last = Column(Integer, nullable=True)
    owner_user_id = Column(Integer, nullable=True, index=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow)


class RecordingRuleTerm(Base):
    """A keyword rule's words: a term to find, or (exclude) one that rules a
    programme out."""
    __tablename__ = "recording_rule_terms"
    id = Column(Integer, primary_key=True, autoincrement=True)
    rule_id = Column(Integer, ForeignKey("recording_rules.id", ondelete="CASCADE"), nullable=False, index=True)
    term = Column(String, nullable=False)
    exclude = Column(Boolean, default=False)


class RecordingRuleChannel(Base):
    """Channels a rule is limited to (pool keys); none = every channel."""
    __tablename__ = "recording_rule_channels"
    id = Column(Integer, primary_key=True, autoincrement=True)
    rule_id = Column(Integer, ForeignKey("recording_rules.id", ondelete="CASCADE"), nullable=False, index=True)
    pool_key = Column(String, nullable=False)
    __table_args__ = (UniqueConstraint("rule_id", "pool_key", name="uq_recording_rule_channel"),)


class RecordingBooking(Base):
    """One airing a rule chose (or passed over, with the reason), keyed by
    (rule, pool key, UTC start) and, once booked, the Jellyfin timer's id;
    never by title. Times are the programme's (UTC, without padding).

    state: preview (the rule is in preview: it would record this), booked,
    recording, ended (the window passed; Jellyfin has the file), waiting
    (not booked yet: Jellyfin's guide doesn't have it, or no connection is
    free; reason says which), covered (someone's own Jellyfin recording
    already records it), lost (its timer went before the start without a
    cancel: booked again), skipped (a person said no: never booked again),
    failed (Jellyfin refused it)."""
    __tablename__ = "recording_bookings"
    id = Column(Integer, primary_key=True, autoincrement=True)
    rule_id = Column(Integer, ForeignKey("recording_rules.id", ondelete="SET NULL"), nullable=True, index=True)
    pool_key = Column(String, nullable=False)
    channel_name = Column(String, nullable=True)      # display only
    start = Column(DateTime, nullable=False)
    stop = Column(DateTime, nullable=False)
    title = Column(String, nullable=True)
    sub_title = Column(String, nullable=True)
    description = Column(Text, nullable=True)
    from_event = Column(Boolean, default=False)       # an event channel's slot, not a regular listing
    why = Column(String, nullable=True)               # what matched ("Maple Leafs in the title")
    state = Column(String, nullable=False, default="preview", index=True)
    reason = Column(String, nullable=True)            # the state in words
    jellyfin_timer_id = Column(String, nullable=True, index=True)
    jellyfin_channel_id = Column(String, nullable=True)
    jellyfin_program_id = Column(String, nullable=True)
    pre_padding_seconds = Column(Integer, nullable=True)
    post_padding_seconds = Column(Integer, nullable=True)
    attempts = Column(Integer, default=0)
    next_attempt_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow)
    __table_args__ = (UniqueConstraint("rule_id", "pool_key", "start", name="uq_recording_booking"),)


class RecordingBookingEvent(Base):
    """The journal: every Jellyfin write a rule makes, written before it is
    made, and what came of it."""
    __tablename__ = "recording_booking_events"
    id = Column(Integer, primary_key=True, autoincrement=True)
    booking_id = Column(Integer, ForeignKey("recording_bookings.id", ondelete="CASCADE"), nullable=True, index=True)
    at = Column(DateTime, default=datetime.utcnow)
    actor = Column(String, nullable=False)     # scan | person | jellyfin
    action = Column(String, nullable=False)    # book | cancel | skip | restore | adopt | lost
    http_status = Column(Integer, nullable=True)
    detail = Column(String, nullable=True)


class RecordingArtwork(Base):
    """A picture Tentacle gave a Live TV recording (or a title folder of
    them) in Jellyfin, with the image tags Jellyfin gave it, so it only ever
    replaces or removes its own (services/recording_art). state: set (ours,
    still there), left (a person changed or removed it: never touched
    again), theirs (it had a picture Tentacle didn't set: never touched),
    failed (no picture could be made or saved; tried again later).
    while_recording: 1 while it records (the live pass's), 2 finished with
    a picture from while it recorded that the finished pass makes again;
    path: the recording's file (to find the finished item, should it be a new one).
    item_id is Jellyfin's, without dashes."""
    __tablename__ = "recording_artwork"
    id = Column(Integer, primary_key=True, autoincrement=True)
    item_id = Column(String, nullable=False, unique=True)
    kind = Column(String, nullable=False, default="recording")   # recording | folder
    name = Column(String, nullable=True)                          # display only
    state = Column(String, nullable=False, default="set", index=True)
    source = Column(String, nullable=True)       # matchup | league | tmdb | guide | frame | title | child
    detail = Column(String, nullable=True)       # what it shows, or why it failed
    primary_tag = Column(String, nullable=True)
    thumb_tag = Column(String, nullable=True)
    made_from = Column(String, nullable=True)    # folders: what the picture came from (a child's id, a league)
    primary_shape = Column(String, nullable=True)   # the layout that drew it (recording_art.job.POSTER); empty: #827's 16:9
    team_logos = Column(Integer, nullable=True)     # matchup: 1 when drawn with both teams' logos
    while_recording = Column(Integer, nullable=True)   # 1 recording, 2 finished: the finished pass makes it again
    path = Column(String, nullable=True)               # while it records: its file, to find the finished item
    # #905: the details page's background (Backdrop: the 16:9 picture) and, on a
    # TMDB match, the title's logo, each with its own state: set (ours), left (a
    # person changed or removed it), theirs (one was there already), pending
    # (sent, not read back yet: ours), empty (none yet); logo_state "none": TMDB
    # has no logo for it (asked again when the artwork language changes)
    backdrop_tag = Column(String, nullable=True)
    backdrop_from = Column(String, nullable=True)      # the thumb_tag the Backdrop was made from
    backdrop_state = Column(String, nullable=True)
    logo_tag = Column(String, nullable=True)
    logo_state = Column(String, nullable=True)
    logo_lang = Column(String, nullable=True)          # the artwork language it was picked in (#888)
    attempts = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow)


class RecordingCheck(Base):
    """The after-recording check of a finished Live TV recording
    (services/recording_check, #869): its clock (a re-dial that came with
    another clock makes a 3 h game probe as 21 h; the plugin copies it with
    continuous timestamps) and its PremiereDate. state: ok, retimed,
    not_fixed (the copy wasn't right: left as it was), failed (tried again
    later), no_window, no_space, not_a_recording. Seconds as probed by the
    plugin. item_id is Jellyfin's, without dashes."""
    __tablename__ = "recording_checks"
    id = Column(Integer, primary_key=True, autoincrement=True)
    item_id = Column(String, nullable=False, unique=True)
    name = Column(String, nullable=True)                 # display only
    state = Column(String, nullable=False, index=True)
    duration = Column(Float, nullable=True)              # probed before
    wall = Column(Float, nullable=True)                  # the file's wall-clock window
    after = Column(Float, nullable=True)                 # probed after the copy
    detail = Column(String, nullable=True)               # why it failed
    premiere_set = Column(Integer, nullable=True)        # 1: Tentacle set PremiereDate; 0: Jellyfin had one
    attempts = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow)


class RecordingSize(Base):
    """The recordings Jellyfin had at the space limit's last read
    (services/recording_space, #868): one row per recording, rewritten by
    every pass that could read them all. The Recordings page's total and the
    "what would go" preview come from here, not from Jellyfin. kept: why the
    limit never deletes it (favourite, watching, keep, recording, playing),
    or empty. item_id is Jellyfin's, without dashes."""
    __tablename__ = "recording_sizes"
    id = Column(Integer, primary_key=True, autoincrement=True)
    item_id = Column(String, nullable=False, unique=True)
    name = Column(String, nullable=True)                 # display only
    recorded_at = Column(DateTime, nullable=False)       # Jellyfin's DateCreated: when it began recording
    size_bytes = Column(Integer, nullable=False)
    rule_id = Column(Integer, nullable=True)             # the recording rule it came from
    kept = Column(String, nullable=True)
    read_at = Column(DateTime, default=datetime.utcnow)


class EPGProgram(Base):
    __tablename__ = "epg_programs"
    id = Column(Integer, primary_key=True, autoincrement=True)
    channel_id = Column(String, nullable=False, index=True)  # Matches epg_channel_id

    title = Column(String, nullable=False)
    # The provider's <sub-title>: an episode or match name ("TOR vs MTL").
    sub_title = Column(String, nullable=True)
    description = Column(Text, nullable=True)
    start = Column(DateTime, nullable=False)
    stop = Column(DateTime, nullable=False)

    category = Column(String, nullable=True)
    icon_url = Column(String, nullable=True)
    # The feed's <previously-shown> (True) or <new> (False); None: it says neither.
    previously_shown = Column(Boolean, nullable=True)
    # The listing's titles in the feed's other languages, joined by
    # services.xmltv.CATEGORY_SEP: an extra guide (#960) can carry a local and
    # an English title; the household's is `title`, and recording rules match
    # these too. NULL for the provider's guide.
    other_titles = Column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint("channel_id", "start", name="uq_epg_program"),
    )


class GuideSource(Base):
    """An extra TV guide (#960): an XMLTV address the household's admin adds
    for channels the provider's guide leaves out. Its programmes are stored
    in epg_programs under "guide<id>:<the feed's channel id>"
    (services/extra_guides.py), so they never mix with a provider's."""
    __tablename__ = "guide_sources"
    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String, nullable=False)
    url = Column(String, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    # The last download that worked, the last try, failed tries in a row and
    # the last failure in a few words (never the address: it can hold a key).
    last_ok_at = Column(DateTime, nullable=True)
    last_try_at = Column(DateTime, nullable=True)
    failures = Column(Integer, default=0)
    last_error = Column(String, nullable=True)
    # What the last good download held: channels listed, programmes stored,
    # and how many of the household's channels take their listings from it.
    feed_channels = Column(Integer, nullable=True)
    programmes = Column(Integer, nullable=True)
    filled = Column(Integer, nullable=True)

    # Ids are never reused: "guide<id>:" names a guide's programmes, and a
    # read of a removed guide must not land in a newer one.
    __table_args__ = {"sqlite_autoincrement": True}


def log_activity(db, event: str, message: str, detail: dict = None):
    """Write an activity log entry.

    Messages often carry an exception's text, and httpx/requests put the whole
    URL in it -- /live/<user>/<pass>/ or ?username=&password= for an Xtream
    provider. The Activity feed is stored and served, so redact like the log."""
    from services.log_redaction import redact
    if isinstance(message, str):
        message = redact(message)
    if isinstance(detail, dict):
        detail = {k: (redact(v) if isinstance(v, str) else v) for k, v in detail.items()}
    db.add(ActivityLog(event=event, message=message, detail=detail))
    db.commit()


def log_deletion(db, kind: str, name: str, media_type: str = None,
                 size_bytes: int = None, reason: str = "manual",
                 detail: str = None, user_name: str = None):
    """Write a deletion-audit entry. The caller's own pending changes are
    committed first, outside the guard: if that commit fails, it raises, so
    the caller's action fails loudly instead of being rolled back here and
    reported as done (#774). The audit row itself is best-effort: its failure
    only rolls back that row and logs a warning."""
    db.commit()
    try:
        db.add(DeletionLog(
            kind=kind, name=name, media_type=media_type, size_bytes=size_bytes,
            reason=reason, detail=detail, user_name=user_name,
        ))
        db.commit()
    except Exception:
        db.rollback()
        logger.warning(f"Failed to write deletion log entry for {name}", exc_info=True)


def create_notification(db, user_id: int, tmdb_id: int, media_type: str,
                        title: str, message: str, poster_path: str = None,
                        jellyfin_item_id: str = None, kind: str = "download",
                        force: bool = False, for_user_id: int = None, request_id: int = None):
    """Create a notification for a user if they have notifications enabled.
    `force`: an admin's request or problem message, which their own
    "download notifications" switch doesn't turn off."""
    user = db.query(TentacleUser).filter(TentacleUser.id == user_id).first()
    if not user or not (user.notifications_enabled or force):
        return None
    notif = Notification(
        user_id=user_id, tmdb_id=tmdb_id, media_type=media_type,
        title=title, message=message, poster_path=poster_path,
        jellyfin_item_id=jellyfin_item_id, kind=kind, for_user_id=for_user_id,
        request_id=request_id,
    )
    db.add(notif)
    db.commit()
    from services import live_updates
    live_updates.changed("notifications", user_ids=[user_id], clients=True)
    return notif


def sees_others_downloads(user) -> bool:
    """An admin who wants other people's downloads in their Activity (the
    default). Never anyone else."""
    return bool(user is not None and user.is_admin and user.show_others_downloads is not False)


def requester_ids(db, tmdb_id: int, media_type: str) -> list:
    """Everyone who asked for this title, first asker first (#959)."""
    return [uid for (uid,) in db.query(DownloadRequest.user_id).filter(
        DownloadRequest.tmdb_id == tmdb_id, DownloadRequest.media_type == media_type,
    ).order_by(DownloadRequest.created_at, DownloadRequest.id).all()]


def drop_own_interest(db, user, tmdb_id: int, media_type: str):
    """A non-admin removing a title someone else asked for too (#959): only
    their own request goes, the title stays for the others. Returns the
    others' names (committed) when that is what happened, else None and
    nothing is changed: the caller removes the title as before."""
    if user.is_admin:
        return None
    others = [uid for uid in requester_ids(db, tmdb_id, media_type) if uid != user.id]
    if not others:
        return None
    db.query(DownloadRequest).filter(
        DownloadRequest.tmdb_id == tmdb_id, DownloadRequest.media_type == media_type,
        DownloadRequest.user_id == user.id,
    ).delete()
    db.commit()
    names = {u.id: u.display_name for u in db.query(TentacleUser).filter(TentacleUser.id.in_(others))}
    return [names.get(uid) for uid in others]


def names_text(names: list) -> str:
    """"Ann", "Ann and Ben", "Ann, Ben and Cy"; "Someone else" for none."""
    names = [n for n in names if n] or ["Someone else"]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def others_who_asked(db, user, tmdb_id: int, media_type: str) -> list:
    """The ids of everyone but `user` who asked for this title (#959)."""
    return [uid for uid in requester_ids(db, tmdb_id, media_type) if uid != user.id]


def acts_for_everyone_refusal(db, user, tmdb_id: int, media_type: str):
    """A change that acts on the title for everyone who asked for it (stop
    looking, pick a release, replace a copy, delete the files): a non-admin
    may make it only while nobody else asked for it too (#959). Returns the
    refusal text, or None when allowed (the caller checks their request)."""
    if user.is_admin:
        return None
    others = others_who_asked(db, user, tmdb_id, media_type)
    if not others:
        return None
    names = {u.id: u.display_name for u in db.query(TentacleUser).filter(TentacleUser.id.in_(others))}
    return f"{names_text([names.get(uid) for uid in others])} asked for it too, so only an admin can change it for everyone"


def notify_requesters(db, tmdb_id: int, media_type: str, title: str, message: str,
                      poster_path: str = None, jellyfin_item_id: str = None,
                      already: set = ()) -> set:
    """A requested title is ready: every person who asked for it is told
    (#959), then the admins who follow others' downloads, once each. Returns
    the requesters told."""
    told = set()
    ids = requester_ids(db, tmdb_id, media_type)
    for uid in ids:
        if uid in already or uid in told:
            continue
        create_notification(db, user_id=uid, tmdb_id=tmdb_id, media_type=media_type, title=title,
                            message=message, poster_path=poster_path, jellyfin_item_id=jellyfin_item_id)
        told.add(uid)
    if ids:
        tell_admins_ready(db, ids[0], tmdb_id, media_type, title, message, poster_path,
                          jellyfin_item_id, already=set(already) | set(ids))
    return told


def tell_admins_ready(db, requester_id: int, tmdb_id: int, media_type: str, title: str,
                      message: str, poster_path: str = None, jellyfin_item_id: str = None,
                      already: set = ()) -> None:
    """Someone's download is ready: the admins who follow other people's
    downloads get the message too, marked whose it is. Never raises."""
    try:
        admins = db.query(TentacleUser).filter(TentacleUser.is_admin == True,  # noqa: E712
                                               TentacleUser.id != requester_id).all()
        for admin in admins:
            if admin.id in already or not sees_others_downloads(admin):
                continue
            create_notification(db, admin.id, tmdb_id, media_type, title, message,
                                poster_path=poster_path, jellyfin_item_id=jellyfin_item_id,
                                for_user_id=requester_id)
    except Exception:
        db.rollback()
        logger.warning("Could not tell the admins about a download", exc_info=True)


# Settings whose readers parse or compare the stored value and need one: an
# empty string is not "unset" to them (int("") raises). Seeded with these, and
# a Save that sends an empty field stores these back instead of "".
NON_EMPTY_DEFAULTS = {
    "sync_schedule": "0 3 * * *",
    "recently_added_days": "30",
    "tmdb_match_threshold": "0.7",
    "hybrid_series_layout": "vod_root",
}
from services.music.settings import NON_EMPTY as _MUSIC_NON_EMPTY  # noqa: E402
NON_EMPTY_DEFAULTS.update(_MUSIC_NON_EMPTY)


def get_setting(db, key: str, default: str = "") -> str:
    """Get a single setting value by key"""
    s = db.query(Setting).filter(Setting.key == key).first()
    if s and key in NON_EMPTY_DEFAULTS and not (s.value or "").strip():
        return default or NON_EMPTY_DEFAULTS[key]
    return s.value if s else default


RECENTLY_ADDED_DAYS_MAX = 36500   # 100 years holds every title; timedelta overflows past year 1


def parse_recently_added_days(value):
    """Whole days from a stored or typed value, or None if no number can be read.

    The field is <input type="number">: "14.5", "7.0" and "1e2" arrive as
    typed, and a bare int() on them failed every sync and tag refresh (#536).
    """
    try:
        days = int(float(str(value).strip()))
    except (TypeError, ValueError, OverflowError):   # "abc"; nan, inf, 1e309 pass float() but not int()
        return None
    return min(max(days, 0), RECENTLY_ADDED_DAYS_MAX)


def get_recently_added_days(db) -> int:
    """The "Recently added" window in whole days, whatever an older save stored."""
    days = parse_recently_added_days(get_setting(db, "recently_added_days"))
    return int(NON_EMPTY_DEFAULTS["recently_added_days"]) if days is None else days


# A "Recently added" row never has fewer titles than this while the library
# has them: when the window holds fewer (a new or quiet server), it reaches
# back to the newest titles whatever their date (Lucas, 2026-10-26).
RECENTLY_ADDED_MIN = 20


def recently_added_cutoff(db, model):
    """The date from which a Movie or Series counts as recently added: the
    "Recently added" window, or further back so at least RECENTLY_ADDED_MIN
    titles are in it."""
    from datetime import datetime, timedelta
    cutoff = datetime.utcnow() - timedelta(days=get_recently_added_days(db))
    if RECENTLY_ADDED_MIN <= 0:
        return cutoff
    nth = (db.query(model.date_added).filter(model.date_added.isnot(None))
           .order_by(model.date_added.desc()).offset(RECENTLY_ADDED_MIN - 1).limit(1).scalar())
    if nth is None:
        # Fewer titles than that in all: every one of them
        return datetime.min if db.query(model.id).filter(model.date_added.isnot(None)).first() else cutoff
    return min(cutoff, nth)


def set_setting(db, key: str, value: str):
    """Set a single setting value"""
    s = db.query(Setting).filter(Setting.key == key).first()
    if s:
        s.value = value
    else:
        db.add(Setting(key=key, value=value))
    db.commit()


def _sqlite_type_for(column) -> str:
    """Map a SQLAlchemy column to a SQLite column-type string for ALTER TABLE.

    Used by the generic migration pass to add model-defined columns that are
    absent on an upgraded DB. Best-effort — falls back to the SQLAlchemy
    compiled type, then TEXT.
    """
    from sqlalchemy import Integer as _Int, Boolean as _Bool, Float as _Float, DateTime as _DT
    t = column.type
    if isinstance(t, _Bool):
        base = "BOOLEAN"
    elif isinstance(t, _Int):
        base = "INTEGER"
    elif isinstance(t, _Float):
        base = "REAL"
    elif isinstance(t, _DT):
        base = "DATETIME"
    else:
        try:
            base = t.compile(dialect=engine.dialect)
        except Exception:
            base = "TEXT"
    return base


def _backfill_default(cursor, conn, table: str, col) -> None:
    """Give existing rows the model's default for a newly added column.

    ALTER TABLE ADD COLUMN fills existing rows with NULL. A model default is
    applied by SQLAlchemy at INSERT time only, so it never reaches rows that
    were already there — and for a column that defaults to True, NULL is read
    as False. A boolean like `include_videos` flipping to False on upgrade
    silently stops work happening at all, with nothing in the logs to say why.
    Only plain scalar defaults are backfilled; callables (datetime.utcnow,
    dict) are left to the application. In the caller's transaction (the ALTER's): the
    caller commits.
    """
    default = getattr(col.default, "arg", None) if col.default is not None else None
    if default is None or callable(default):
        return
    if not isinstance(default, (bool, int, float, str)):
        return
    cursor.execute(
        f"UPDATE {table} SET {col.name} = ? WHERE {col.name} IS NULL", (default,))
    if cursor.rowcount:
        logger.info(
            f"[migrate] Backfilled {cursor.rowcount} row(s) of "
            f"{table}.{col.name} with {default!r}")


def _existing_columns(cursor, table: str) -> set:
    """Return the set of existing column names for a table (empty if no table)."""
    try:
        cursor.execute(f"PRAGMA table_info({table})")
        return {row[1] for row in cursor.fetchall()}
    except sqlite3.OperationalError:
        return set()


def _migrate_columns():
    """Add columns that may be missing from older databases.

    Two passes:
      1. An explicit list for columns that need a specific SQL default / FK.
      2. A generic pass that introspects each mapped table and adds any
         model-defined column that's absent — so newly added model columns
         don't silently go missing on upgraded DBs.
    """
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    # As long as the engine waits for a lock: a column given up on after
    # sqlite3's own 5 s was missing until the next restart.
    conn = sqlite3.connect(db_path, timeout=30)
    cursor = conn.cursor()
    migrations = [
        ("list_subscriptions", "playlist_enabled", "BOOLEAN DEFAULT 0"),
        ("providers", "provider_type", "TEXT DEFAULT 'xtream'"),
        ("providers", "m3u_url", "TEXT"),
        ("providers", "epg_url", "TEXT"),
        ("providers", "user_agent", "TEXT DEFAULT 'TiviMate/4.7.0 (Linux; Android 12)'"),
        ("providers", "live_tv_enabled", "BOOLEAN DEFAULT 0"),
        ("providers", "last_live_sync", "DATETIME"),
        ("providers", "has_live", "BOOLEAN DEFAULT 0"),
        ("providers", "has_vod", "BOOLEAN DEFAULT 0"),
        ("providers", "has_series", "BOOLEAN DEFAULT 0"),
        ("provider_categories", "last_sync_matched", "INTEGER"),
        ("provider_categories", "last_sync_skipped", "INTEGER"),
        ("providers", "require_tmdb_match", "BOOLEAN DEFAULT 1"),
        # Multi-user: add user_id columns
        ("list_subscriptions", "user_id", "INTEGER REFERENCES tentacle_users(id)"),
        ("tag_rules", "user_id", "INTEGER REFERENCES tentacle_users(id)"),
        ("series", "sonarr_monitored", "BOOLEAN DEFAULT 0"),
        ("movies", "jellyfin_item_id", "TEXT"),
        ("series", "jellyfin_item_id", "TEXT"),
        ("series", "last_downloaded_episode", "TEXT"),
        ("tentacle_users", "notifications_enabled", "BOOLEAN DEFAULT 1"),
    ]
    # Recreate tables that need PK changes (HomeRowOrder, AutoPlaylistToggle)
    # before the generic pass, which would otherwise give their old layout a
    # user_id column and nothing else (#295).
    _migrate_home_row_order(cursor, conn)
    _migrate_auto_playlist_toggles(cursor, conn)
    _migrate_welcomed(cursor, conn)
    _migrate_youtube_follows(cursor, conn)
    for table, column, col_type in migrations:
        existing = _existing_columns(cursor, table)
        if not existing:
            continue  # table doesn't exist yet (create_all handles it)
        if column in existing:
            continue
        try:
            cursor.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")
            conn.commit()
        except sqlite3.OperationalError as e:
            # Only "duplicate column" is benign; surface anything else.
            if "duplicate column" in str(e).lower():
                pass
            else:
                logger.error(f"[migrate] ALTER {table}.{column} failed: {e}")

    # Generic pass: add any model-defined column missing from the live table.
    # SQLite can't add NOT NULL columns without a default, so skip those.
    for table_name, table_obj in Base.metadata.tables.items():
        existing = _existing_columns(cursor, table_name)
        if not existing:
            continue  # table not created yet
        for col in table_obj.columns:
            if col.name in existing:
                continue
            if not col.nullable and col.default is None and col.server_default is None:
                logger.warning(
                    f"[migrate] Skipping NOT NULL column {table_name}.{col.name} "
                    f"(no default — needs a manual migration)"
                )
                continue
            col_type = _sqlite_type_for(col)
            try:
                # The column and its default together: a start cut between
                # the two left the old rows without the default for good.
                conn.commit()
                cursor.execute("BEGIN IMMEDIATE")
                cursor.execute(f"ALTER TABLE {table_name} ADD COLUMN {col.name} {col_type}")
                _backfill_default(cursor, conn, table_name, col)
                conn.commit()
                logger.info(f"[migrate] Added missing column {table_name}.{col.name} ({col_type})")
            except sqlite3.OperationalError as e:
                conn.rollback()
                if "duplicate column" not in str(e).lower():
                    logger.error(f"[migrate] ALTER {table_name}.{col.name} failed: {e}")

    _migrate_list_items_key(conn)
    _migrate_download_requests_key(conn)
    _migrate_live_catalog_data(conn)
    _drop_retired_tables(cursor, conn)
    _drop_retired_columns(cursor, conn)
    _reset_guessed_made_for_kids(cursor, conn)
    conn.close()


def _reset_guessed_made_for_kids(cursor, conn):
    """Forget the Made for Kids values the age_limit guess wrote (#130).

    Until this fix the indexer stored True for any unrestricted video whose
    details came back without is_live, which is not what the designation
    means, and never stored False. yt-dlp does not report the designation, so
    none of the stored True values came from YouTube: reset them to NULL
    ("unknown"). Runs once, recorded in settings, so values a later extractor
    supplies for real are never touched.
    """
    import sqlite3
    marker = "migrated_youtube_made_for_kids_reset"
    try:
        cursor.execute("SELECT 1 FROM settings WHERE key = ?", (marker,))
        if cursor.fetchone():
            return
        cursor.execute("UPDATE youtube_videos SET is_made_for_kids = NULL "
                       "WHERE is_made_for_kids IS NOT NULL")
        if cursor.rowcount:
            logger.info(f"[migrate] Cleared {cursor.rowcount} guessed youtube_videos.is_made_for_kids value(s)")
        cursor.execute("INSERT INTO settings (key, value) VALUES (?, ?)", (marker, "1"))
        conn.commit()
    except sqlite3.OperationalError as e:
        logger.error(f"[migrate] Could not reset youtube_videos.is_made_for_kids: {e}")


# Columns whose setting no longer exists: (table, column, why).
_RETIRED_COLUMNS = (
    # Tentacle switched a failing provider address by itself ("switch", the
    # default; "switch_back"; "off"). It no longer does: the Health banner
    # offers Switch / Keep and nothing changes until the admin chooses
    # (Lucas, 25 Oct 2026). Every old value means the same now.
    ("providers", "address_auto_switch", "providers no longer switch address by themselves"),
)


def _drop_retired_columns(cursor, conn):
    """Drop columns no code reads any more (_RETIRED_COLUMNS), so nothing is
    tempted to read them again. An older build adds its column back."""
    import sqlite3
    for table, column, why in _RETIRED_COLUMNS:
        if column not in _existing_columns(cursor, table):
            continue
        try:
            cursor.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
            conn.commit()
            logger.info(f"[migrate] Dropped {table}.{column}: {why}")
        except sqlite3.OperationalError as e:
            logger.error(f"[migrate] Could not drop {table}.{column}: {e}")


def _drop_retired_tables(cursor, conn):
    """Remove tables whose concept no longer exists.

    youtube_row_subscriptions held a per-user opt-in to a channel's playlist.
    A channel's playlist now exists for every user and the per-user choice is
    the home row itself, so the table is meaningless; leaving it would only
    invite something to read it again.
    """
    import sqlite3
    try:
        cursor.execute("DROP TABLE IF EXISTS youtube_row_subscriptions")
        conn.commit()
    except sqlite3.OperationalError as e:
        logger.error(f"[migrate] Could not drop youtube_row_subscriptions: {e}")


def _recreate_per_user_table(conn, table, old_name, columns):
    """Recreate a pre-multi-user table with the model's id primary key (#295).

    Before multi-user support home_row_order and auto_playlist_toggles were
    keyed by playlist_id / key alone. The recreate is decided by the id
    column: user_id is no proof, because the generic pass adds it on its own.
    The whole copy is one transaction, and a copy left half done by an older
    build (its data only in `old_name`) is finished from there.
    """
    import sqlite3
    from sqlalchemy.schema import CreateIndex, CreateTable

    cursor = conn.cursor()
    model = Base.metadata.tables[table]
    has_old = bool(cursor.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (old_name,)).fetchone())
    existing = _existing_columns(cursor, table)
    if not has_old and (not existing or "id" in existing):
        return  # current schema, a fresh install, or no table yet
    conn.commit()
    try:
        cursor.execute("BEGIN IMMEDIATE")
        if existing and "id" not in existing:
            if has_old:
                raise RuntimeError(f"both {table} (old layout) and {old_name} exist")
            cursor.execute(f"ALTER TABLE {table} RENAME TO {old_name}")
            existing = set()
        old_cols = _existing_columns(cursor, old_name)
        if not existing:
            cursor.execute(str(CreateTable(model).compile(dialect=engine.dialect)))
        keep = [c for c in columns if c in old_cols]
        cols = ", ".join(f'"{c}"' for c in keep)
        cursor.execute(f"INSERT OR IGNORE INTO {table} ({cols}) SELECT {cols} FROM {old_name}")
        copied = cursor.rowcount
        cursor.execute(f"DROP TABLE {old_name}")
        if not existing:
            for index in model.indexes:
                cursor.execute(str(CreateIndex(index).compile(dialect=engine.dialect)))
        conn.commit()
        logger.info(f"[migrate] Recreated {table} for per-user rows ({copied} row(s) kept)")
    except (sqlite3.Error, RuntimeError) as e:
        conn.rollback()
        logger.error(f"[migrate] Could not recreate {table} with an id column: {e}")


def _migrate_list_items_key(conn):
    """Rebuild list_items with the unique key (list_id, tmdb_id, media_type) (#365).

    The old key (list_id, tmdb_id) let a list hold only one of a film and a
    show with the same TMDB number. SQLite can't change a constraint in place,
    so the table is recreated in one transaction. Rows without a type are
    copied as films: SQLite treats NULLs as distinct in a UNIQUE key, so an
    untyped row would escape it. Existing rows already satisfy the new key.
    """
    import sqlite3
    from sqlalchemy.schema import CreateIndex, CreateTable

    cursor = conn.cursor()
    old_key = False
    for index in cursor.execute("PRAGMA index_list(list_items)").fetchall():
        if index[2]:  # unique
            cols = [r[2] for r in conn.execute(f'PRAGMA index_info("{index[1]}")')]
            old_key = old_key or cols == ["list_id", "tmdb_id"]
    if not old_key:
        return  # current schema, a fresh install, or no table yet
    model = Base.metadata.tables["list_items"]
    old_cols = _existing_columns(cursor, "list_items")
    cols = [c.name for c in model.columns if c.name in old_cols]
    select = ", ".join("COALESCE(media_type, 'movie')" if c == "media_type" else f'"{c}"' for c in cols)
    conn.commit()
    try:
        cursor.execute("BEGIN IMMEDIATE")
        cursor.execute("ALTER TABLE list_items RENAME TO _list_items_old")
        cursor.execute(str(CreateTable(model).compile(dialect=engine.dialect)))
        cursor.execute(f"INSERT INTO list_items ({', '.join(cols)}) SELECT {select} FROM _list_items_old")
        copied = cursor.rowcount
        cursor.execute("DROP TABLE _list_items_old")
        for index in model.indexes:
            cursor.execute(str(CreateIndex(index).compile(dialect=engine.dialect)))
        conn.commit()
        logger.info(f"[migrate] Rebuilt list_items with a key per film/show ({copied} row(s) kept)")
    except sqlite3.Error as e:
        conn.rollback()
        logger.error(f"[migrate] Could not rebuild list_items with a key per film/show: {e}")


def _migrate_download_requests_key(conn):
    """Rebuild download_requests with the key (tmdb_id, media_type, user_id) (#959).

    The old key (tmdb_id, media_type) allowed one requester per title, so a
    second person who asked for it got no request and never saw it in their
    Activity. Existing rows already satisfy the new key.
    """
    import sqlite3
    from sqlalchemy.schema import CreateIndex, CreateTable

    cursor = conn.cursor()
    old_key = False
    for index in cursor.execute("PRAGMA index_list(download_requests)").fetchall():
        if index[2]:  # unique
            cols = [r[2] for r in conn.execute(f'PRAGMA index_info("{index[1]}")')]
            old_key = old_key or cols == ["tmdb_id", "media_type"]
    if not old_key:
        return  # current schema, a fresh install, or no table yet
    model = Base.metadata.tables["download_requests"]
    old_cols = _existing_columns(cursor, "download_requests")
    cols = ", ".join(f'"{c.name}"' for c in model.columns if c.name in old_cols)
    conn.commit()
    try:
        cursor.execute("BEGIN IMMEDIATE")
        cursor.execute("ALTER TABLE download_requests RENAME TO _download_requests_old")
        cursor.execute(str(CreateTable(model).compile(dialect=engine.dialect)))
        cursor.execute(f"INSERT INTO download_requests ({cols}) SELECT {cols} FROM _download_requests_old")
        copied = cursor.rowcount
        cursor.execute("DROP TABLE _download_requests_old")
        for index in model.indexes:
            cursor.execute(str(CreateIndex(index).compile(dialect=engine.dialect)))
        conn.commit()
        logger.info(f"[migrate] Rebuilt download_requests with a request per person ({copied} row(s) kept)")
    except sqlite3.Error as e:
        conn.rollback()
        logger.error(f"[migrate] Could not rebuild download_requests with a request per person: {e}")


# What the first Live TV catalog build (Plan B) kept in a JSON `data` column,
# and the plain column each value moved to: {table: {key: (column, kind)}}.
_LIVE_CATALOG_DATA = {
    "live_networks": {"name_set": ("name_set", "bool"), "auto_channel_id": ("auto_channel_id", "int"),
                      "excluded": ("excluded", "bool"), "dissolved": ("dissolved", "bool"),
                      "types": ("types", "list")},
    "live_channel_catalog": {"pinned": ("pinned", "bool"), "types": ("types", "list"),
                             "key": ("pool_key", "str")},
    "live_key_aliases": {"at": ("created_at", "datetime")},
}


def _live_catalog_value(value, kind):
    if value is None:
        return None
    if kind == "bool":
        return 1 if value else 0
    if kind == "int":
        return int(value)
    if kind == "list":
        return ",".join(str(v) for v in value) or None
    if kind == "datetime":
        return datetime.fromisoformat(str(value)).strftime("%Y-%m-%d %H:%M:%S.%f")
    return str(value)


def _migrate_live_catalog_data(conn):
    """Move the Live TV catalog's JSON `data` values into plain columns.

    The first catalog build kept its flags, default variant, types, last
    pool key and alias times in a JSON `data` column per row. The generic
    pass has added the plain columns by now; each table's values are copied
    and its `data` column dropped in one transaction, so a table that still
    has `data` is one not migrated yet. A key this code doesn't know keeps
    the column (nothing is lost) and is logged.
    """
    import json
    cursor = conn.cursor()
    for table, keys in _LIVE_CATALOG_DATA.items():
        cols = _existing_columns(cursor, table)
        if "data" not in cols:
            continue  # migrated, a fresh install, or no table yet
        pk = [c.name for c in Base.metadata.tables[table].primary_key.columns][0]
        conn.commit()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            rows = cursor.execute(f"SELECT {pk}, data FROM {table} WHERE data IS NOT NULL").fetchall()
            unknown, copied = set(), 0
            for row_id, raw in rows:
                d = json.loads(raw) if isinstance(raw, str) else (raw or {})
                d = d if isinstance(d, dict) else {}
                unknown |= set(d) - set(keys)
                values = {col: _live_catalog_value(d.get(k), kind) for k, (col, kind) in keys.items() if k in d}
                if values:
                    sets = ", ".join(f"{c} = ?" for c in values)
                    cursor.execute(f"UPDATE {table} SET {sets} WHERE {pk} = ?", (*values.values(), row_id))
                    copied += 1
            if unknown:
                conn.commit()
                logger.error(f"[migrate] {table}.data holds keys with no column ({', '.join(sorted(unknown))}): "
                             f"values copied, data kept")
                continue
            cursor.execute(f"ALTER TABLE {table} DROP COLUMN data")
            conn.commit()
            logger.info(f"[migrate] {table}: moved data into plain columns ({copied} row(s))")
        except (sqlite3.Error, ValueError, TypeError) as e:
            conn.rollback()
            logger.error(f"[migrate] Could not move {table}.data into plain columns: {e}")


def _migrate_home_row_order(cursor, conn):
    """Recreate home_row_order with id PK + user_id column."""
    _recreate_per_user_table(conn, "home_row_order", "_home_row_order_old",
                             ("user_id", "playlist_id", "display_order"))


def _migrate_auto_playlist_toggles(cursor, conn):
    """Recreate auto_playlist_toggles with id PK + user_id column."""
    _recreate_per_user_table(conn, "auto_playlist_toggles", "_auto_toggles_old",
                             ("user_id", "key", "enabled"))


def _create_missing_indexes():
    """Make the models' indexes a table lacks. create_all() makes a new table
    and then its indexes, each committed alone, and passes over a table that
    is there: a first start cut in between (a kill, a power cut) left the
    table without them for good, the UNIQUE ones too."""
    from sqlalchemy import text
    with engine.connect() as c:
        have = {(kind, name) for kind, name in c.execute(text("SELECT type, name FROM sqlite_master"))}
    for table in Base.metadata.tables.values():
        if ("table", table.name) not in have:
            continue
        for index in table.indexes:
            if ("index", index.name) in have:
                continue
            try:
                index.create(bind=engine)
                logger.info(f"[migrate] Made the missing index {index.name}")
            except Exception as e:   # doubles in the way of a unique one: run without it, as until now
                logger.error(f"[migrate] Could not make the index {index.name}: {e}")


def create_tables():
    Base.metadata.create_all(bind=engine)
    _migrate_columns()
    _create_missing_indexes()


def seed_defaults(db):
    """Seed default settings if not present"""
    defaults = {
        # YouTube source. Off by default: it needs its own media mount and a
        # Jellyfin library, so it should never start indexing unasked.
        "youtube_enabled": "false",
        "youtube_base_url": "",          # what goes in .strm; must be reachable BY Jellyfin
        "youtube_index_interval_minutes": "60",
        # Scheduled checks for new uploads and live streams (on by default: the
        # feature is about the latest uploads). Off: only "Refresh now".
        "youtube_background_checks": "true",
        # Optional: a YouTube Data API key (metadata from Google's API instead of
        # YouTube's pages) and an HTTP proxy for YouTube traffic only.
        "youtube_api_key": "",
        "youtube_proxy": "",
        "tmdb_bearer_token": "",
        "tmdb_api_key": "",
        "radarr_url": "",
        "radarr_api_key": "",
        "sonarr_url": "",
        "sonarr_api_key": "",
        "jellyfin_url": "",
        "jellyfin_api_key": "",
        "sync_schedule": NON_EMPTY_DEFAULTS["sync_schedule"],
        "recently_added_days": NON_EMPTY_DEFAULTS["recently_added_days"],
        "tmdb_match_threshold": NON_EMPTY_DEFAULTS["tmdb_match_threshold"],
        "smartlists_path": "/data/smartlists",
        "jellyfin_user_id": "",
        "jellyfin_user_name": "",
        "logodev_api_key": "",
        "trakt_client_id": "",
        "home_row_limit": "20",
        # How hybrid VOD+downloaded series are unified in Jellyfin:
        #   vod_root       - Sonarr downloads INTO the VOD show folder (needs a
        #                    VOD root folder registered in Sonarr)
        #   shared_library - Sonarr downloads to its own root using the SAME
        #                    folder name as the VOD show; Jellyfin merges the
        #                    two folders (both must be in ONE Jellyfin library)
        "hybrid_series_layout": NON_EMPTY_DEFAULTS["hybrid_series_layout"],
        "setup_complete": "false",
        "data_dir": os.getenv("DATA_DIR", "/data"),
        "hdhr_tuner_count": "3",
        "hdhr_device_id": "TENTACLE1",
        "session_secret": secrets.token_hex(32),
        # Shared secret for trusted server-to-server callers (the Jellyfin plugin's
        # delete/plugin-keys calls, Radarr/Sonarr webhooks) that cannot present a
        # user session. Copied into the plugin config / webhook URL by the operator.
        "internal_secret": secrets.token_hex(32),
        # Secret Lidarr's webhook presents (?secret=) to /api/music/webhook.
        "music_webhook_secret": secrets.token_urlsafe(24),
    }
    # The music module's settings: off by default, every value a setting.
    from services.music.settings import DEFAULTS as MUSIC_DEFAULTS
    defaults.update(MUSIC_DEFAULTS)
    # Insert each missing default in its own transaction so a concurrent
    # worker seeding the same key (IntegrityError on the PK) doesn't abort the
    # whole batch — we just roll back and move on (get-or-create semantics).
    from sqlalchemy.exc import IntegrityError
    for key, value in defaults.items():
        existing = db.query(Setting).filter(Setting.key == key).first()
        if existing:
            continue
        db.add(Setting(key=key, value=value))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()  # another worker inserted it first — fine
    _forget_stored_builtin_tmdb_token(db)
    _one_tentacle_address(db)


# Tentacle's own address used to be asked in six places. One is kept, saved
# as `youtube_base_url` (Settings → Services, "Tentacle's address"); the
# others were filled in by older dashboards and the setup wizard.
_OLD_ADDRESS_KEYS = ("vod_base_url", "hdhr_base_url", "external_url", "webhook_host", "sonarr_webhook_host")


def _migrate_welcomed(cursor, conn):
    """The first-sign-in welcome is for people who join from now on: everyone
    already here counts as welcomed when the column arrives."""
    existing = _existing_columns(cursor, "tentacle_users")
    if not existing or "welcomed_at" in existing:
        return
    conn.commit()
    cursor.execute("BEGIN IMMEDIATE")      # both or neither: without the UPDATE everyone is welcomed again
    cursor.execute("ALTER TABLE tentacle_users ADD COLUMN welcomed_at DATETIME")
    cursor.execute("UPDATE tentacle_users SET welcomed_at = CURRENT_TIMESTAMP")
    conn.commit()


YOUTUBE_FOLLOWS_MIGRATED = "youtube_follows_migrated"


def _migrate_youtube_follows(cursor, conn):
    """YouTube channels were the whole household's until follows (Oct 2026):
    once, every channel becomes followed by the household's admin only (the
    one who added them; services/family.admin_of), so nobody else sees them.
    Waits for a start with an admin when there is none yet."""
    cursor.execute("SELECT value FROM settings WHERE key = ?", (YOUTUBE_FOLLOWS_MIGRATED,))
    if cursor.fetchone():
        return
    cursor.execute("SELECT id FROM youtube_channels")
    channels = [r[0] for r in cursor.fetchall()]
    if channels:
        cursor.execute("SELECT value FROM settings WHERE key = 'jellyfin_user_id'")
        row = cursor.fetchone()
        owner = ((row[0] if row else "") or "").replace("-", "")
        cursor.execute("SELECT jellyfin_user_id FROM tentacle_users WHERE is_admin = 1 ORDER BY id")
        admins = [r[0] for r in cursor.fetchall()]
        if not admins:
            return
        admin = owner if owner in admins else admins[0]
        for cid in channels:
            cursor.execute("INSERT OR IGNORE INTO youtube_follows (channel_fk, jellyfin_user_id, created_at) "
                           "VALUES (?, ?, CURRENT_TIMESTAMP)", (cid, admin))
    cursor.execute("INSERT INTO settings (key, value) VALUES (?, ?)", (YOUTUBE_FOLLOWS_MIGRATED, "true"))
    conn.commit()


def tentacle_address(db) -> str:
    """Tentacle's address as Jellyfin and the Arr apps reach it, or ""."""
    return (get_setting(db, "youtube_base_url", "") or "").strip().rstrip("/")


def _one_tentacle_address(db):
    """Once: an install that has no Tentacle address yet takes the first one
    an older setting holds (with http:// for a bare host:port). The old keys
    are left as they are: vod_base_url is what the .strm files carry, and
    changing it repoints every file, which is the admin's call (Services)."""
    if tentacle_address(db):
        return
    for key in _OLD_ADDRESS_KEYS:
        val = (get_setting(db, key, "") or "").strip().rstrip("/")
        if not val:
            continue
        if not val.lower().startswith(("http://", "https://")):
            val = f"http://{val}"
        set_setting(db, "youtube_base_url", val)
        logger.info(f"[migrate] Tentacle's address is now kept in one place: {val} (was {key})")
        return


def _forget_stored_builtin_tmdb_token(db):
    """A stored tmdb_bearer_token equal to the built-in token means "none of
    my own": until #383 any Settings save stored the built-in token that
    GET /api/settings/raw filled into the field. Clear it, so the field shows
    "Using built-in key" again and a later built-in token reaches this install.
    The token every TMDB call uses stays the same (get_tmdb_token falls back
    to the built-in one), and a token of the user's own is never equal to it.
    """
    from services.tmdb import TMDB_DEFAULT_TOKEN
    row = db.query(Setting).filter(Setting.key == "tmdb_bearer_token",
                                   Setting.value == TMDB_DEFAULT_TOKEN).first()
    # With a v3 tmdb_api_key stored, /plugin-keys stops adding the built-in
    # bearer once none is stored: the plugin would switch to that key. Keep it.
    if row is not None and not get_setting(db, "tmdb_api_key"):
        row.value = ""
        db.commit()
        logger.info("[migrate] Cleared a stored copy of the built-in TMDB token (Settings shows the built-in key again)")


def migrate_orphaned_data_to_user(db, user_id: int):
    """Assign any user_id=NULL rows to a user (called on first admin login for migration)."""
    for model in [ListSubscription, TagRule, HomeRowOrder, AutoPlaylistToggle]:
        db.query(model).filter(model.user_id == None).update({"user_id": user_id})
    db.commit()
