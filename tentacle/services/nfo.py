"""
Tentacle - NFO Writer Service
Writes complete Jellyfin-compatible NFO files from TMDB metadata.
Tags are written here — this is the single source of truth for NFO content.
"""

import hashlib
import logging
import re
from pathlib import Path
from datetime import datetime
from typing import Optional, List
from xml.sax.saxutils import escape as _xml_escape

logger = logging.getLogger(__name__)

# Characters that are illegal in XML 1.0 (everything below 0x20 except
# tab/newline/carriage-return). These must be stripped, not escaped, or the
# resulting NFO is not well-formed and Jellyfin will fail to parse it.
_INVALID_XML_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _x(text) -> str:
    """Escape text for safe inclusion in XML element content/attributes.

    Uses xml.sax.saxutils.escape (handles &, <, >) plus an explicit quote
    map, and strips control characters that are illegal in XML 1.0. This
    prevents both malformed output and injection of closing tags via raw
    metadata (e.g. a title containing '</movie>').
    """
    if not text:
        return ""
    cleaned = _INVALID_XML_CHARS.sub("", str(text))
    return _xml_escape(cleaned, {'"': "&quot;", "'": "&apos;"})


def _date_added(metadata: dict) -> str:
    """<dateadded>, which Jellyfin reads as the item's DateCreated: the
    download's own date when the caller has one (metadata["date_added"], a
    datetime), else now. An NFO created today for a years-old download put it
    at the top of "Latest" (#266, #649)."""
    when = metadata.get("date_added")
    return (when if isinstance(when, datetime) else datetime.now()).strftime("%Y-%m-%d %H:%M:%S")

# A YouTube video id as TMDB gives it ("dQw4w9WgXcQ")
_YOUTUBE_KEY = re.compile(r"^[A-Za-z0-9_-]{6,32}$")
# The form Jellyfin's own NFO saver writes; its NFO reader turns it into the
# RemoteTrailer https://www.youtube.com/watch?v=<key>, the same URL its TMDB
# lookup adds, so a trailer Jellyfin already has isn't listed twice (#933).
# (The older "/?action=play_video&videoid=" is read too, with a "deprecated
# format" warning in Jellyfin's log at every read of the file.)
TRAILER_PREFIX = "plugin://plugin.video.youtube/play/?video_id="


def trailer_line(key) -> str:
    """The <trailer> line for a TMDB YouTube key; "" for none or a bad key."""
    if not key or not _YOUTUBE_KEY.match(str(key)):
        return ""
    return f"  <trailer>{_x(TRAILER_PREFIX + str(key))}</trailer>"


def rating_value(imdb_rating) -> str:
    """The <rating> text for an IMDb score: "7.8", or "0" when there is none."""
    try:
        value = round(float(imdb_rating), 1)
    except (TypeError, ValueError):
        return "0"
    return f"{value:.1f}" if 0 < value <= 10 else "0"


def rating_line(imdb_rating) -> str:
    """The NFO's <rating>, which Jellyfin reads as CommunityRating, and every
    Tentacle client shows as the IMDb score. Always written: with no IMDb
    score it is 0 (the clients hide 0), because an empty CommunityRating is
    filled by Jellyfin's TMDB fetcher with TMDB's own score, which would then
    be labelled IMDb. services/ratings.py puts the score in later."""
    return f"  <rating>{rating_value(imdb_rating)}</rating>"


_RATING_LINE = re.compile(r"^[ \t]*<(rating|votes)>[^<]*</\1>[ \t]*(?:\r?\n|$)", re.MULTILINE)


def nfo_rating(text: str) -> Optional[str]:
    """The NFO's top-level <rating> text, or None."""
    m = re.search(r"^[ \t]*<rating>([^<]*)</rating>", text, re.MULTILINE)
    return m.group(1).strip() if m else None


def known_imdb_score(metadata: dict, media_type: str) -> Optional[float]:
    """The IMDb score services/ratings.py already stored for this title (by
    imdb_id, else media_type + tmdb_id): the score, 0.0 when IMDb has none,
    None when it was never asked or the database can't be read."""
    try:
        from models.database import ImdbRating, SessionLocal
        db = SessionLocal()
        try:
            q = db.query(ImdbRating.rating, ImdbRating.fetched_at)
            row = None
            if metadata.get("imdb_id"):
                row = q.filter(ImdbRating.imdb_id == metadata["imdb_id"]).first()
            if row is None and metadata.get("tmdb_id"):
                row = q.filter(ImdbRating.media_type == media_type,
                               ImdbRating.tmdb_id == metadata["tmdb_id"]).first()
        finally:
            db.close()
    except Exception:
        return None
    if row is None or row.fetched_at is None:
        return None
    return row.rating or 0.0


def kept_rating(nfo_path: Path, metadata: dict, media_type: str = "movie"):
    """The IMDb score a (re)written NFO carries: the one in `metadata`, else
    the one Tentacle stored for the title, else the one services/ratings.py
    put into the file before (not from an NFO of another title, nor from one
    before IMDb scores, which has TMDB's <votes> next to its TMDB <rating>),
    so writing an NFO never takes the score away until the next pass."""
    if metadata.get("imdb_rating") is not None:
        return metadata["imdb_rating"]
    known = known_imdb_score(metadata, media_type)
    if known is not None:
        return known
    try:
        old = Path(nfo_path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError, TypeError):
        return None
    was = re.search(r"<tmdbid>\s*(\d+)\s*</tmdbid>", old)
    if was and metadata.get("tmdb_id") and was.group(1) != str(metadata["tmdb_id"]):
        return None         # a rematch into the same folder: the old film's score
    # A <ratings> block (Radarr's, Sonarr's) has its own <votes>: not TMDB's
    top = re.sub(r"<ratings>.*?</ratings>", "", old, flags=re.DOTALL)
    if re.search(r"^[ \t]*<votes>", top, re.MULTILINE):
        return None
    return nfo_rating(old)


def set_nfo_rating(nfo_path: Path, imdb_rating) -> str:
    """Make an existing NFO's <rating> the IMDb score (or 0), changing
    nothing else but dropping the top-level <votes> (TMDB's vote count). The line goes
    last, after any <ratings> block Radarr/Sonarr or Jellyfin wrote, so it is
    the one Jellyfin keeps. "written", "same" when it already says that,
    "skipped" when the file isn't one Tentacle can change (no </movie> or
    </tvshow>, unreadable)."""
    try:
        original = nfo_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return "skipped"
    close_tag = next((t for t in ("</movie>", "</tvshow>") if t in original), None)
    if close_tag is None:
        return "skipped"
    line = rating_line(imdb_rating)
    # Top-level lines only: a <ratings> block (Radarr's, Sonarr's) keeps its
    # own <votes>
    parts = re.split(r"(<ratings>.*?</ratings>)", original, flags=re.DOTALL)
    stripped = "".join(p if p.startswith("<ratings>") else _RATING_LINE.sub("", p) for p in parts)
    i = stripped.rindex(close_tag)
    head = stripped[:i].rstrip(" \t")
    content = head + ("" if head.endswith("\n") else "\n") + line + "\n" + stripped[i:]
    if content == original:
        return "same"
    try:
        # Changed since it was read (sync rewrote it with new tags): left for
        # the next pass rather than written back with the old tags
        if nfo_path.read_text(encoding="utf-8") != original:
            return "skipped"
        nfo_path.write_text(content, encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return "skipped"
    return "written"


def add_nfo_trailer(nfo_path: Path, key: str) -> str:
    """Put a trailer into an existing NFO that has none (#933), keeping
    everything else as it is. "written"; "has" when it already names a
    trailer (Jellyfin's NFO saver, an earlier pass); "skipped" when it is
    not ours to change (no </movie> or </tvshow>: Radarr's metadata-URL
    NFO, a release .nfo), the key is bad, or it can't be read."""
    line = trailer_line(key)
    if not line:
        return "skipped"
    try:
        original = nfo_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return "skipped"
    if re.search(r"<trailer>\s*[^<\s]", original):
        return "has"
    close_tag = next((t for t in ("</movie>", "</tvshow>") if t in original), None)
    if close_tag is None:
        return "skipped"
    i = original.rindex(close_tag)
    head = original[:i].rstrip(" \t")
    content = head + ("" if head.endswith("\n") else "\n") + line + "\n" + original[i:]
    try:
        nfo_path.write_text(content, encoding="utf-8")
    except OSError:
        return "skipped"
    return "written"


def write_movie_nfo(
    nfo_path: Path,
    metadata: dict,
    tags: List[str],
    stream_url: Optional[str] = None,
) -> bool:
    """
    Write a complete movie NFO file.
    metadata: dict from TMDBService.get_movie_details()
    tags: list of collection tags to apply
    """
    try:
        lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<movie>']

        # Core identity
        lines.append(f'  <title>{_x(metadata.get("title", ""))}</title>')
        lines.append(f'  <originaltitle>{_x(metadata.get("title", ""))}</originaltitle>')

        if metadata.get("year"):
            lines.append(f'  <year>{metadata["year"]}</year>')

        if metadata.get("tmdb_id"):
            lines.append(f'  <tmdbid>{metadata["tmdb_id"]}</tmdbid>')

        if metadata.get("imdb_id"):
            lines.append(f'  <imdbid>{metadata["imdb_id"]}</imdbid>')

        # Content
        if metadata.get("overview"):
            lines.append(f'  <plot>{_x(metadata["overview"])}</plot>')
            lines.append(f'  <outline>{_x(metadata["overview"][:200])}</outline>')

        if metadata.get("tagline"):
            lines.append(f'  <tagline>{_x(metadata["tagline"])}</tagline>')

        if metadata.get("runtime"):
            lines.append(f'  <runtime>{metadata["runtime"]}</runtime>')

        if metadata.get("status"):
            lines.append(f'  <status>{_x(metadata["status"])}</status>')

        # Genres
        for genre in (metadata.get("genres") or []):
            lines.append(f'  <genre>{_x(genre)}</genre>')

        # Studios
        for studio in (metadata.get("studios") or []):
            lines.append(f'  <studio>{_x(studio)}</studio>')

        # Tags (collections)
        for tag in tags:
            lines.append(f'  <tag>{_x(tag)}</tag>')

        # Date added
        lines.append(f'  <dateadded>{_date_added(metadata)}</dateadded>')

        # Directors
        for director in (metadata.get("directors") or []):
            lines.append(f'  <director>{_x(director)}</director>')

        # Cast
        for actor in (metadata.get("cast") or []):
            lines.append('  <actor>')
            lines.append(f'    <name>{_x(actor.get("name", ""))}</name>')
            if actor.get("character"):
                lines.append(f'    <role>{_x(actor["character"])}</role>')
            lines.append('  </actor>')

        # Poster/artwork
        if metadata.get("poster_path"):
            poster_url = f"https://image.tmdb.org/t/p/w500{metadata['poster_path']}"
            lines.append(f'  <thumb aspect="poster">{poster_url}</thumb>')

        if metadata.get("backdrop_path"):
            backdrop_url = f"https://image.tmdb.org/t/p/w1280{metadata['backdrop_path']}"
            lines.append(f'  <fanart><thumb>{backdrop_url}</thumb></fanart>')

        if metadata.get("logo_path"):
            # The logo in the household's language (#888); Jellyfin takes it
            # over its own pick, which falls back to any language.
            lines.append(f'  <thumb aspect="clearlogo">https://image.tmdb.org/t/p/original{metadata["logo_path"]}</thumb>')

        if trailer_line(metadata.get("nfo_trailer")):
            # The TMDB trailer in the household's or the title's own language (#933)
            lines.append(trailer_line(metadata["nfo_trailer"]))

        # The IMDb score (never TMDB's), last as set_nfo_rating keeps it
        lines.append(rating_line(kept_rating(nfo_path, metadata)))
        lines.append('</movie>')

        nfo_path.write_text('\n'.join(lines), encoding='utf-8')
        return True

    except Exception as e:
        logger.error(f"Failed to write movie NFO {nfo_path}: {e}")
        return False


def write_series_nfo(
    nfo_path: Path,
    metadata: dict,
    tags: List[str],
) -> bool:
    """Write a complete tvshow.nfo file"""
    try:
        lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<tvshow>']

        lines.append(f'  <title>{_x(metadata.get("title", ""))}</title>')
        lines.append(f'  <originaltitle>{_x(metadata.get("title", ""))}</originaltitle>')

        if metadata.get("year"):
            lines.append(f'  <year>{metadata["year"]}</year>')

        if metadata.get("tmdb_id"):
            lines.append(f'  <tmdbid>{metadata["tmdb_id"]}</tmdbid>')

        if metadata.get("tvdb_id"):
            # Preserve the TheTVDB id so Jellyfin keeps the cross-reference (and a
            # TheTVDB metadata plugin, if installed, can use it).
            lines.append(f'  <tvdbid>{metadata["tvdb_id"]}</tvdbid>')
            lines.append(f'  <uniqueid type="tvdb">{metadata["tvdb_id"]}</uniqueid>')

        if metadata.get("overview"):
            lines.append(f'  <plot>{_x(metadata["overview"])}</plot>')

        if metadata.get("status"):
            lines.append(f'  <status>{_x(metadata["status"])}</status>')

        for genre in (metadata.get("genres") or []):
            lines.append(f'  <genre>{_x(genre)}</genre>')

        for studio in (metadata.get("studios") or []):
            lines.append(f'  <studio>{_x(studio)}</studio>')

        for tag in tags:
            lines.append(f'  <tag>{_x(tag)}</tag>')

        lines.append(f'  <dateadded>{_date_added(metadata)}</dateadded>')

        for creator in (metadata.get("creators") or []):
            lines.append(f'  <director>{_x(creator)}</director>')

        for actor in (metadata.get("cast") or []):
            lines.append('  <actor>')
            lines.append(f'    <name>{_x(actor.get("name", ""))}</name>')
            if actor.get("character"):
                lines.append(f'    <role>{_x(actor["character"])}</role>')
            lines.append('  </actor>')

        if metadata.get("poster_path"):
            poster_url = f"https://image.tmdb.org/t/p/w500{metadata['poster_path']}"
            lines.append(f'  <thumb aspect="poster">{poster_url}</thumb>')

        if metadata.get("backdrop_path"):
            backdrop_url = f"https://image.tmdb.org/t/p/w1280{metadata['backdrop_path']}"
            lines.append(f'  <fanart><thumb>{backdrop_url}</thumb></fanart>')

        if metadata.get("logo_path"):
            # The logo in the household's language (#888); Jellyfin takes it
            # over its own pick, which falls back to any language.
            lines.append(f'  <thumb aspect="clearlogo">https://image.tmdb.org/t/p/original{metadata["logo_path"]}</thumb>')

        if trailer_line(metadata.get("nfo_trailer")):
            # The TMDB trailer in the household's or the title's own language (#933)
            lines.append(trailer_line(metadata["nfo_trailer"]))

        lines.append(rating_line(kept_rating(nfo_path, metadata, "series")))
        lines.append('</tvshow>')

        nfo_path.write_text('\n'.join(lines), encoding='utf-8')
        return True

    except Exception as e:
        logger.error(f"Failed to write series NFO {nfo_path}: {e}")
        return False


def update_nfo_tags(nfo_path: Path, tags: List[str], owned: Optional[set] = None) -> bool:
    """
    Update only the <tag> entries in an existing NFO. Preserves all other
    content. True when the file was written.

    With `owned` (Tentacle's own tag names, services.tagger.tentacle_owned_tags),
    only those tags are replaced by `tags`: an NFO Jellyfin's NFO saver wrote
    also carries its own tags (TMDB keywords, hand tags), and they stay. Without
    it every <tag> line is replaced. A file whose tags already match is not
    written at all: every Refresh Tags press rewrote about 25k NFOs, and
    Jellyfin re-read each of them (#165). A file with neither </movie> nor
    </tvshow> (Radarr's/Sonarr's metadata-URL NFO, a release .nfo) is left
    alone: there is nowhere to put the tags, and counting it as written made
    every Radarr/Sonarr scan trigger a full Jellyfin library scan (#628).
    """
    if not nfo_path.exists():
        return False

    try:
        import html
        import re
        original = nfo_path.read_text(encoding='utf-8')
        existing = [html.unescape(t) for t in re.findall(r'^[ \t]*<tag>(.*?)</tag>', original, flags=re.MULTILINE)]
        kept = [t for t in existing if owned is not None and t not in owned]
        final = kept + [t for t in tags if t not in kept]
        if set(final) == set(existing) and len(final) == len(existing):
            return False

        # Tags go in before the closing tag. A file with neither (a
        # metadata-URL NFO, a release .nfo) is not ours to rewrite.
        close_tag = next((t for t in ('</movie>', '</tvshow>') if t in original), None)
        if close_tag is None:
            logger.debug(f"{nfo_path}: no </movie> or </tvshow>, tags left to the Jellyfin API")
            return False

        # Remove existing tags, whole lines only. The old pattern also ate the
        # newline BEFORE each tag, so tags in the middle of the file glued the
        # lines around them together, a little more on every rewrite.
        content = re.sub(r'^[ \t]*<tag>.*?</tag>[ \t]*(?:\r?\n|$)', '', original, flags=re.MULTILINE)
        if final:
            tag_xml = '\n'.join(f'  <tag>{_x(t)}</tag>' for t in final)
            content = content.replace(close_tag, f'{tag_xml}\n{close_tag}')

        if content == original:
            return False
        nfo_path.write_text(content, encoding='utf-8')
        return True

    except Exception as e:
        logger.error(f"Failed to update NFO tags {nfo_path}: {e}")
        return False


def refresh_arr_nfo(nfo_path: Path, write, metadata: dict, tags: List[str],
                    owned: Optional[set] = None) -> bool:
    """The NFO beside a Radarr/Sonarr download: only Tentacle's tags change.

    An existing file keeps everything but Tentacle's <tag> lines, and is
    written only when those differ (update_nfo_tags). Rebuilding it from the
    template reset <dateadded>, which Jellyfin reads as the item's
    DateCreated, so every scan moved every old download to the top of
    "Latest", and dropped whatever Radarr/Sonarr or Jellyfin wrote there
    (#266). A missing one is written in full with `write` (write_movie_nfo or
    write_series_nfo), and owned like everything else Tentacle creates in a
    library (PUID/PGID, else the folder's owner): a root-owned NFO in
    Radarr's/Sonarr's folder blocked their own metadata writes (#239). True
    when the file was written.
    """
    if nfo_path.exists():
        return update_nfo_tags(nfo_path, tags, owned)
    if not write(nfo_path, metadata, tags):
        return False
    from services.sync import chown_path
    chown_path(nfo_path)
    return True


def sanitize_filename(name: str) -> str:
    """Make string filesystem-safe"""
    import re
    if not name:
        return "Unknown"
    s = re.sub(r'[<>:"/\\|?*]', '', name)
    s = re.sub(r'\s+', ' ', s).strip().rstrip('.')
    return s[:200] if s else "Unknown"


def make_folder_name(title: str, year: Optional[str]) -> str:
    safe = sanitize_filename(title)
    return f"{safe} ({year})" if year else safe


# One path component is at most 255 BYTES on ext4, XFS, btrfs and SMB, while
# sanitize_filename caps characters: 200 characters of CJK is 600 bytes, and
# such a title raised ENAMETOOLONG on every sync and never imported (#156).
MAX_NAME_BYTES = 255


def vod_folder_name(title: str, year: Optional[str], tag: str = "") -> str:
    """Folder (and file-stem) name for a title Tentacle writes into a VOD folder.

    Never starts with a dot. Jellyfin's library scanner ignores every path
    matching `**/.*` (Emby.Server.Implementations/Library/IgnorePatterns.cs),
    so "...And Justice for All (1979)" or ".hack//Sign" — both real titles —
    was written to disk and then never appeared in Jellyfin, with no error
    anywhere. Only for Tentacle's own VOD output: make_folder_name is also used
    to find folders Radarr/Sonarr named, which must not change.

    Always fits a path component with ".strm" on the end (#156): a name that
    fits is returned unchanged, so no existing folder moves; a longer one is
    cut on a UTF-8 boundary and given a stable hash, keeping " (year)" and
    `tag` (e.g. " [tmdbid-2002]", see sync._claim_vod_name).
    """
    safe = sanitize_filename(title).lstrip(". ")
    if not safe:
        # (The old check tested the whole name for a leading "(", which also
        # turned "(500) Days of Summer" into "Unknown (2009)".)
        safe = "Unknown"
    tail = (f" ({year})" if year else "") + tag
    name = f"{safe}{tail}"
    if len(name.encode("utf-8")) + _STEM_SUFFIX_BYTES <= MAX_NAME_BYTES:
        return name
    # Too long for the filesystem once ".strm" is added: ext4, XFS, btrfs and
    # SMB cap one name at 255 BYTES, and sanitize_filename's 200-character cap
    # is 600 bytes of CJK. mkdir raised ENAMETOOLONG and the title failed with
    # an ERROR on every sync. Only such names change — every name that fits
    # stays exactly as it was, so no existing Jellyfin item moves. The hash of
    # the full name keeps two long titles that share a prefix apart, and is
    # stable, so the same title lands in the same folder on every sync.
    digest = hashlib.sha1(name.encode("utf-8")).hexdigest()[:8]
    tail = f" {digest}{tail}"
    budget = MAX_NAME_BYTES - _STEM_SUFFIX_BYTES - len(tail.encode("utf-8"))
    return fit_bytes(safe, budget).rstrip(" .") + tail


# The longest suffix added to a VOD stem: ".strm" (".nfo" is shorter).
_STEM_SUFFIX_BYTES = len(".strm")


def fit_bytes(text: str, budget: int) -> str:
    """Truncate to `budget` bytes of UTF-8 without splitting a character."""
    encoded = text.encode("utf-8")
    if len(encoded) <= budget:
        return text
    return encoded[:max(budget, 0)].decode("utf-8", errors="ignore")


def fit_file_stem(stem: str, tail: str, suffix_bytes: int) -> str:
    """stem + tail, unchanged if it fits in one name with the suffix.

    Otherwise `stem` alone is shortened (plus a stable hash) and `tail` — an
    episode's " S01E02", which Jellyfin parses the episode from — is kept whole.
    """
    full = f"{stem}{tail}"
    if len(full.encode("utf-8")) + suffix_bytes <= MAX_NAME_BYTES:
        return full
    digest = hashlib.sha1(full.encode("utf-8")).hexdigest()[:8]
    budget = MAX_NAME_BYTES - suffix_bytes - len(tail.encode("utf-8")) - len(digest) - 1
    return f"{fit_bytes(stem, budget).rstrip(' .')} {digest}{tail}"

