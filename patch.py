"""
Dispatcharr VOD Merge & Enrich -- implementation
================================================

SEE `DESIGN.md` for the current, complete rationale. This docstring predates
movie support and describes the series path only; it is kept because the series
reasoning below is still accurate, but it is no longer the whole picture.

Problem
-------
Dispatcharr merges VOD series across providers ONLY at listing-scan time, by a
key derived from the raw `get_series` payload with strict priority
`tmdb_<id>` > `imdb_<id>` > `name_<name>_<year>` (apps/vod/tasks.py, in
`process_series_batch`). A provider that omits the TMDB id therefore keys by its
own junky name and creates a SEPARATE `Series` row -- a duplicate of a show you
already have. `lookup_by_name_year` only matches rows whose tmdb AND imdb are
both null, so the duplicate can never fall back onto the tmdb-bearing canonical.

There is no self-heal path for series: `handle_series_id_conflicts` exists in
tasks.py but has zero callers, and `refresh_series_episodes` reads the detailed
`get_series_info` payload (plot/rating/genre/year) while ignoring any id in it.

Why not "merge the rows afterwards"
-----------------------------------
Because the scan RE-DERIVES relation -> series from the provider payload on every
run (`bulk_update` includes `'series'`). Any after-the-fact row merge is undone
on the next VOD refresh, which re-keys the entry by name+year and mints a fresh
orphan. Durability requires injecting an id BEFORE the merge key is computed.

The signals: shared external artifacts
--------------------------------------
Neither signal is fuzzy similarity. Both are artifacts the providers copied from
the same upstream source, so a match is an equality test, not a judgement.

1. **TMDB poster basename.** Providers that omit the tmdb id very often still
   serve TMDB-hosted artwork, and a TMDB asset path is unique to a title. Only
   the size segment differs:

       Provider 1  .../t/p/w600_and_h900_bestv2/acYXu4KaDj1NIkMgObnhe4C4a0T.jpg
       Provider 2  .../t/p/w154/acYXu4KaDj1NIkMgObnhe4C4a0T.jpg
       Provider 3  .../t/p/w500/acYXu4KaDj1NIkMgObnhe4C4a0T.jpg

   Measured live over a full library: near-perfectly unique, a handful of
   collisions in total.

2. **Plot text.** The listing's `plot` (which is what core stores as
   `Series.description`) is usually TMDB's overview verbatim, so it matches
   byte-for-byte across providers. Measured live: a large usable index with
   only a handful of collisions.

Both beat name matching, and the plot tier beats it structurally -- in live
testing it matched a canonical titled in another language, one whose name was
truncated with an ellipsis, and one named entirely differently from the
duplicate. No name scheme reaches those.

Guard (identical for both tiers): a key is only usable if it maps to EXACTLY ONE
tmdb id across the tagged library. That single rule makes placeholder artwork and
boilerplate blurbs -- which would otherwise merge hundreds of unrelated titles in
one pass -- reject themselves automatically.

What we are trusting
--------------------
Not the provider's id (they supply none) but their metadata being INTERNALLY
CONSISTENT: that the plot/poster they attached belongs to the title they
attached. A provider that bolts the wrong synopsis onto a show would have that
error inherited. The tier is recorded on every log entry so plot-tier merges --
the only ones exposed to that failure -- can be reviewed as a class.

Mechanism
---------
`process_series_batch(account, batch, categories, relations, scan_start_time)` is
called INLINE from `refresh_series` (not via `.delay()`), and `batch` is a list
of the raw provider dicts whose `tmdb` key becomes the merge key. So this module
WRAPS the function and mutates entries in place before delegating -- it never
forks the function body. The compat surface is therefore just the signature plus
the dict keys read/written, not 300 lines that need re-diffing every release.

Injection failures are swallowed: a bug here degrades to "no merge", never to a
broken VOD ingest.

Durability (verified live over two consecutive refreshes)
---------------------------------------------------------
Once injected, every subsequent scan re-derives the same `tmdb_<id>` key, finds
the canonical, and repoints the existing relation onto it. The duplicate cannot
come back. New arrivals from an untagged provider are merged at first sight, so
no orphan is ever created for them. Orphan `Series` rows left with no relations
are pruned by the scan itself, and relation rows keep their ids (they are moved
by `bulk_update`, which does not even fire `auto_now`).

Author: andyj682
License: MIT
"""

import hashlib
import json
import os
import re
import threading
import time
from collections import namedtuple

import logging

logger = logging.getLogger("plugins.dispatcharr_vod_merge")


def _adopt_log_level() -> None:
    """Give this logger a level of its own instead of inheriting root's.

    Dispatcharr's logging config names every logger it cares about --
    `apps`, `celery`, `core.tasks` and so on -- and gives each an explicit
    handler with `propagate: False`. Plugin loggers are not in that list, so
    they carry no level and inherit whatever root happens to be set to.

    That is fine in the web workers, where root sits at the configured level.
    It is NOT fine in a Celery PREFORK CHILD: billiard reconfigures root in
    each forked child and leaves it at WARNING, so every `logger.info()` from
    a plugin is discarded at the logger, before any handler sees it. The VOD
    scan runs in exactly that process, which meant this plugin's scan-time
    output -- the install line, the wrapper-active line, the per-batch tally --
    was invisible precisely where it mattered, while core's own `apps.*` lines
    came through fine. The wrappers were running; only the evidence was gone.

    Measured on Dispatcharr 0.31.0: root level 20 in uWSGI, daphne and the
    prefork parent, but 30 in the prefork children, whose root handler
    identifies itself with billiard's SUBDEBUG level name.

    We adopt the level of the `apps` logger rather than forcing INFO, so
    `DISPATCHARR_LOG_LEVEL` is still respected -- `apps` keeps its explicitly
    configured level in the children, which is why its records survive. Only
    set it if nothing has set one already, so a caller (or a test) that
    deliberately silences this logger keeps control.
    """
    try:
        if logger.level != logging.NOTSET:
            return
        reference = logging.getLogger("apps").getEffectiveLevel()
        logger.setLevel(reference or logging.INFO)
    except Exception:  # never let logging setup break the import
        pass


_adopt_log_level()

try:
    from celery import shared_task
except Exception:  # pragma: no cover - celery is always present at runtime
    def shared_task(*dargs, **dkwargs):
        def deco(fn):
            return fn
        if len(dargs) == 1 and callable(dargs[0]) and not dkwargs:
            return dargs[0]
        return deco


# --------------------------------------------------------------------------- #
# Constants / tunables
# --------------------------------------------------------------------------- #

# Must match the installed plugin folder name.
PLUGIN_KEY = "dispatcharr_vod_merge"

# Durable audit trail (its own CoreSettings row). Every injection is recorded so
# a merged title surfaces for review instead of changing state silently.
LOG_CORE_KEY = "dispatcharr_vod_merge_log"
LOG_CORE_NAME = "Dispatcharr VOD Merge - injection log"
# Keep newest. Only actual moves are recorded (see is_new_merge), so this holds
# real history rather than re-derivations -- but a bulk import of new categories
# legitimately produces thousands of entries at once, and 500 evicted genuine
# history within a single sync. A few thousand small dicts in a JSONField is
# cheap; roughly 250 bytes each.
MAX_LOG_ENTRIES = 5000

# Poster and plot fields differ between the two listing shapes, so they are
# passed in rather than read from a global. Series listings expose `cover` and
# `plot`; movie listings expose `stream_icon` and (only after a detail fetch)
# `description`.
POSTER_FIELDS = ("cover", "cover_big")            # series
PLOT_FIELDS = ("plot", "description")             # series
MOVIE_POSTER_FIELDS = ("stream_icon", "cover_big", "cover")
MOVIE_PLOT_FIELDS = ("description", "plot")

# A TMDB image URL looks like https://image.tmdb.org/t/p/<size>/<asset>.jpg
_TMDB_URL_HINTS = ("image.tmdb.org", "/t/p/")
_IMAGE_EXT_RE = re.compile(r"\.(?:jpe?g|png|webp)$", re.I)
_NONALNUM_RE = re.compile(r"[^a-z0-9]+")

# Minimum normalized plot length. Short blurbs ("Season 2.", a stray genre word)
# collide easily; the full text of a real synopsis does not.
#
# 40, not the 80 originally guessed. Measured over a real library, collisions do
# not move at all as the floor drops -- 4 ambiguous hashes at every threshold
# from 80 down to 40 -- while the usable index grows by ~150 keys. The floor was
# costing reach and buying no safety, and it was excluding real one-line
# synopses: "The most miserable person on Earth must save the world from
# happiness." normalizes to 69 characters.
#
# The uniqueness guard is what actually protects against generic text, not this
# length; anything two shows share is rejected regardless of how long it is.
MIN_PLOT_CHARS = 40

# Variant editions are deliberately NOT merged: a separate Series row is the only
# way Dispatcharr can represent "same show, different edition", since relations
# carry no edition label. Merging would make the variant's streams silently
# selectable for the canonical's episodes. NOTE this guard is load-bearing for
# BOTH tiers -- an alternate cut shares the canonical's poster AND its plot.
DEFAULT_VARIANT_PATTERN = r"\[[^\]]*(?:b\s*&\s*w|black\s*/?\s*white|colou?ri[sz]ed)[^\]]*\]"

DEFAULT_DRY_RUN = True           # safe by default: report, do not inject
DEFAULT_INDEX_TTL_SECONDS = 600  # one scan's batches all fall inside this

# Movie detail sweep. Bounded per run so the action returns before any UI
# timeout; it is resumable, so the backlog is walked by running it again.
DEFAULT_SWEEP_LIMIT = 50
DEFAULT_SWEEP_DELAY_MS = 200     # spacing between provider calls

# Series and movies each have their own on/off switch, so either kind can be
# rolled out without the other. The defaults differ ON PURPOSE and the asymmetry
# is about upgrades, not about one being riskier: series merging predates the
# movie support and has always been on, so defaulting it off would silently stop
# it for anyone upgrading. Movies stayed opt-in for the same reason in reverse --
# turning them on by default would start merging for someone who had deliberately
# left them alone. `dry_run` is the actual safety gate for a fresh install; both
# switches sit behind it.
DEFAULT_MERGE_SERIES = True
DEFAULT_MERGE_MOVIES = False
# Injecting an id no other row holds does not merge anything -- it re-tags a
# title that already has its own entry, changing its Dispatcharr id. Useful
# long-term (it stops the row churning on provider renames) but it is churn
# without dedupe, so it is opt-in.
DEFAULT_TAG_UNIQUE_MOVIES = False
CONFIG_TTL_SECONDS = 5.0         # in-process cache of the plugin settings read

# One decided entry, carried from the decision loop to the audit phase. A plain
# tuple here cost a real bug: `tier` was added to it later and one comprehension
# kept unpacking four values, so every movie batch raised ValueError after the
# entries had already been mutated -- merges landed, the audit never ran, and the
# wrapper's own except swallowed it. Named fields make that class impossible.
Decision = namedtuple("Decision", "entry external_id action tmdb_id tier key")


# Which signal produced a match.
TIER_POSTER = "poster"
TIER_PLOT = "plot"
TIER_MANUAL = "manual"
TIER_DETAIL = "detail"   # movies: the tmdb the provider put in its own detail
TIER_PROTECT = "protect"  # not a match at all -- a prevented destructive merge
TIER_PRESERVE = "preserve"  # nor this -- essential detail a core write dropped
TIER_PRUNE = "prune"        # nor this -- a refused catalog-wide delete

# Decision outcomes (also the audit-log `action` values).
INJECT = "inject"
DRY_RUN = "dry_run"
HAS_ID = "has_id"
NO_SIGNAL = "no_signal"          # neither a usable poster nor a usable plot
NO_MATCH = "no_match"            # had a signal, nothing matched it
NO_CANONICAL = "no_canonical"    # movies: id known, but no existing row holds it
AMBIGUOUS = "ambiguous"          # signal hit a key claimed by >1 show
VARIANT = "variant"
DENIED = "denied"
TAGGED_LANGUAGE = "tagged_language"  # 0.33.0+: in a language-tagged category or row
PROTECTED = "protected"          # a destructive core merge was prevented
PRESERVED = "preserved"          # detail a core refresh dropped was put back
PRUNE_BLOCKED = "prune_blocked"  # a catalog-wide delete after an empty listing

# Values providers use to mean "no id" (mirrors the core cleaning in tasks.py).
_BLANK_IDS = ("", "0", "none", "null")


# --------------------------------------------------------------------------- #
# Module state
# --------------------------------------------------------------------------- #

_ACTIVE = False
_orig_process_series_batch = None
_orig_handle_movie_id_conflicts = None
_orig_process_movie_batch = None
_orig_refresh_movie_advanced_data = None
_orig_cleanup_orphaned_vod_content = None
_PATCH_TAG = "_vodmerge_patched"

_pid_logged = set()

_cfg_lock = threading.Lock()
_cfg_cache = None
_cfg_cache_ts = 0.0

_ix_lock = threading.Lock()
_ix_cache = None                 # series index bundle
_ix_cache_ts = 0.0

_mix_lock = threading.Lock()
_mix_cache = None                # movie index bundle
_mix_cache_ts = 0.0


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

_extra_logged = set()


def _note_unexpected_args(where: str, args, kwargs) -> None:
    """Report, once per shape, that core passed something this version predates.

    Every wrapper here ends `*args, **kwargs` and forwards them, so a new
    upstream parameter cannot break argument binding. That matters more than it
    sounds: a signature mismatch raises BEFORE the function body, so it lands
    ahead of any `_ACTIVE` check and ahead of our own `try/except` -- it is the
    one upstream change that turns "this plugin quietly stopped helping" into a
    hard failure. A sibling plugin took exactly that outage when a hooked
    function gained a keyword argument.

    But forwarding only buys us the crash. It does not make us CORRECT. If the
    new parameter carries meaning -- the release that caused that outage added a
    per-user permission allowlist -- then a wrapper that replaces core's work, or
    post-processes it, may now be silently dropping a constraint core was
    enforcing. Nothing useful can be decided automatically, so leave a trace
    instead of failing silently.

    Deduped by (site, arity, keyword names) because these are hot paths, and
    logged at WARNING so it survives a worker whose root logger sits above INFO.
    """
    try:
        if not args and not kwargs:
            return
        key = (where, len(args), tuple(sorted(kwargs)))
        if key in _extra_logged:
            return
        _extra_logged.add(key)
        logger.warning(
            "[VOD-MERGE] %s got arguments this plugin version does not know "
            "about (%d positional, keywords=%s). They were forwarded to core "
            "unchanged. If they carry meaning this wrapper may need to HONOR "
            "them -- check the Dispatcharr release notes.",
            where, len(args), sorted(kwargs) or "none",
        )
    except Exception:
        pass


def _log_pid_once(where: str) -> None:
    """Log once per (pid, where) so you can confirm the patch reached BOTH the
    uWSGI workers and the Celery prefork children that actually run the scan."""
    key = (os.getpid(), where)
    if key in _pid_logged:
        return
    _pid_logged.add(key)
    logger.info("[VOD-MERGE] %s in pid=%s", where, os.getpid())


def _as_bool(value, default):
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() not in ("false", "0", "no", "off", "")


def _as_int(value, default):
    try:
        out = int(value)
    except (TypeError, ValueError):
        return default
    return out if out >= 0 else default


def _sweep_hour(value, default=None):
    """Hour of day for a nightly timer; anything invalid falls back to default."""
    default = DEFAULT_SWEEP_HOUR if default is None else default
    try:
        hour = int(value)
    except (TypeError, ValueError):
        return default
    return hour if 0 <= hour <= 23 else default


def _enrich_minutes(value):
    """Nightly time limit. No "0 means unlimited" here: an unbounded night runs
    into the provider refreshes and anything else scheduled after it."""
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return DEFAULT_ENRICH_MINUTES
    return minutes if 1 <= minutes <= MAX_ENRICH_MINUTES else DEFAULT_ENRICH_MINUTES


def _csv_set(value):
    """Parse a comma/newline separated setting into a set of trimmed strings."""
    if not value:
        return set()
    parts = re.split(r"[,\n]", str(value))
    return {p.strip() for p in parts if p and p.strip()}


def parse_approvals(value):
    """Parse manual approvals: `Account:external_series_id=tmdb`, one per line or
    comma separated. Returns {(account, external_id_str): tmdb_str}."""
    out = {}
    for raw in re.split(r"[,\n]", str(value or "")):
        item = raw.strip()
        if not item or "=" not in item or ":" not in item.split("=", 1)[0]:
            continue
        left, tmdb = item.split("=", 1)
        account, ext = left.rsplit(":", 1)
        account, ext, tmdb = account.strip(), ext.strip(), tmdb.strip()
        if account and ext and tmdb:
            out[(account, ext)] = tmdb
    return out


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

def _read_plugin_settings() -> dict:
    from apps.plugins.models import PluginConfig
    row = PluginConfig.objects.filter(key=PLUGIN_KEY).values("settings").first()
    if not row:
        return {}
    return row.get("settings") or {}


def _compile_variant(pattern):
    if not pattern:
        return None
    try:
        return re.compile(pattern, re.I)
    except re.error as exc:
        logger.error(
            "[VOD-MERGE] invalid variant pattern %r (%s); falling back to default",
            pattern, exc,
        )
        try:
            return re.compile(DEFAULT_VARIANT_PATTERN, re.I)
        except re.error:
            return None


def _load_config(force: bool = False) -> dict:
    global _cfg_cache, _cfg_cache_ts
    now = time.time()
    with _cfg_lock:
        if not force and _cfg_cache is not None and (now - _cfg_cache_ts) < CONFIG_TTL_SECONDS:
            return _cfg_cache
    try:
        settings = _read_plugin_settings()
    except Exception as exc:
        logger.debug("[VOD-MERGE] settings read failed (%s); using defaults", exc)
        settings = {}

    cfg = {
        "dry_run": _as_bool(settings.get("dry_run"), DEFAULT_DRY_RUN),
        # Empty = every account. Populate it to bound the blast radius to the one
        # provider you actually mean to merge. Series and movies are scoped
        # SEPARATELY: the two domains roll out independently, and a shared list
        # would mean enabling a provider for one silently enabled it for the
        # other.
        "accounts": _csv_set(settings.get("allowed_accounts")),
        "movie_accounts": _csv_set(settings.get("movie_accounts")),
        "variant_re": _compile_variant(
            settings.get("variant_pattern") or DEFAULT_VARIANT_PATTERN
        ),
        "denylist": _csv_set(settings.get("denylist")),
        "approvals": parse_approvals(settings.get("approved_matches")),
        "index_ttl": _as_int(settings.get("index_ttl_seconds"), DEFAULT_INDEX_TTL_SECONDS),
        "sweep_limit": _as_int(settings.get("sweep_limit"), DEFAULT_SWEEP_LIMIT),
        "sweep_delay_ms": _as_int(settings.get("sweep_delay_ms"), DEFAULT_SWEEP_DELAY_MS),
        # NOT gated by dry_run on purpose: dry_run means "do not inject", and
        # letting it disable a PROTECTIVE patch would make dry run permit the
        # very data loss this exists to stop.
        "protect_merges": _as_bool(
            settings.get("protect_merges"), DEFAULT_PROTECT_MERGES),
        # Same reasoning: this one prevents data LOSS too, so dry_run must not
        # be able to switch it off either.
        "preserve_detail": _as_bool(
            settings.get("preserve_detail"), DEFAULT_PRESERVE_DETAIL),
        # And the same again -- this is the most destructive of the three, so it
        # is the last one that should be switchable by a flag meaning "do not
        # inject".
        "protect_prune": _as_bool(
            settings.get("protect_prune"), DEFAULT_PROTECT_PRUNE),
        "merge_series": _as_bool(settings.get("merge_series"), DEFAULT_MERGE_SERIES),
        "merge_movies": _as_bool(settings.get("merge_movies"), DEFAULT_MERGE_MOVIES),
        "scheduled_sweep": _as_bool(
            settings.get("scheduled_sweep"), DEFAULT_SCHEDULED_SWEEP),
        "sweep_hour": _sweep_hour(settings.get("sweep_hour")),
        "schedule_queue": (str(settings.get("schedule_queue") or "").strip()
                           or DEFAULT_SCHEDULE_QUEUE),
        "tag_unique_movies": _as_bool(
            settings.get("tag_unique_movies"), DEFAULT_TAG_UNIQUE_MOVIES),
        "wanted_set_path": (str(settings.get("wanted_set_path") or "").strip()
                            or DEFAULT_WANTED_SET_PATH),
        "enrich_movies": _as_bool(
            settings.get("enrich_movies"), DEFAULT_ENRICH_MOVIES),
        "enrich_nightly": _as_bool(
            settings.get("enrich_nightly"), DEFAULT_ENRICH_NIGHTLY),
        "enrich_hour": _sweep_hour(settings.get("enrich_hour"),
                                   DEFAULT_ENRICH_HOUR),
        "enrich_minutes": _enrich_minutes(settings.get("enrich_minutes")),
        "enrich_limit": _as_int(settings.get("enrich_limit"), DEFAULT_ENRICH_LIMIT),
        "enrich_delay_ms": _as_int(
            settings.get("enrich_delay_ms"), DEFAULT_ENRICH_DELAY_MS),
        "probe_movies": _as_bool(
            settings.get("probe_movies"), DEFAULT_PROBE_MOVIES),
        "probe_limit": _as_int(settings.get("probe_limit"), DEFAULT_PROBE_LIMIT),
        "probe_4k_dv": _as_bool(settings.get("probe_4k_dv"), DEFAULT_PROBE_4K_DV),
        "probe_delay_ms": _as_int(
            settings.get("probe_delay_ms"), DEFAULT_PROBE_DELAY_MS),
        "episode_mode": _episode_mode(
            _as_bool(settings.get("enrich_episodes"), DEFAULT_ENRICH_EPISODES),
            settings.get("episode_mode")),
        "episode_played_days": _clamp_int(
            settings.get("episode_played_days"), DEFAULT_EPISODE_PLAYED_DAYS,
            1, MAX_EPISODE_PLAYED_DAYS),
        "episode_ahead": _clamp_int(
            settings.get("episode_ahead"), DEFAULT_EPISODE_AHEAD,
            1, MAX_EPISODE_AHEAD),
    }
    with _cfg_lock:
        _cfg_cache = cfg
        _cfg_cache_ts = time.time()
    return cfg


def invalidate_config_cache() -> None:
    global _cfg_cache, _cfg_cache_ts
    with _cfg_lock:
        _cfg_cache = None
        _cfg_cache_ts = 0.0


def is_enabled() -> bool:
    """Whether this plugin's PluginConfig row is enabled.

    Missing row -> False (inert until Dispatcharr registers the plugin); a failed
    read -> True, so a transient DB hiccup does not silently stop merging.
    """
    try:
        from apps.plugins.models import PluginConfig
        row = PluginConfig.objects.filter(key=PLUGIN_KEY).values("enabled").first()
        return bool(row and row.get("enabled"))
    except Exception:
        return True


# --------------------------------------------------------------------------- #
# Signal extraction + indexes (pure functions -- see test_logic.py)
# --------------------------------------------------------------------------- #

def _poster_key(url):
    """Size-invariant TMDB asset basename, or None if `url` is not usable.

    Requires a real image filename: a cover URL that ends at the size segment
    (".../t/p/w600_and_h900_bestv2") would otherwise yield the SIZE as the key
    and collide across every title that used that size.
    """
    if not url or not isinstance(url, str):
        return None
    if not any(hint in url for hint in _TMDB_URL_HINTS):
        return None
    seg = url.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1].strip().lower()
    if not seg or not _IMAGE_EXT_RE.search(seg):
        return None
    return seg


def _plot_hash(text):
    """Normalized full plot text, or None when too short to be distinctive."""
    if not text or not isinstance(text, str):
        return None
    norm = _NONALNUM_RE.sub(" ", text.lower()).strip()
    return norm if len(norm) >= MIN_PLOT_CHARS else None


def _plot_digest(plot_hash):
    """Short stable digest, so the audit log records which plot matched without
    storing a paragraph per entry."""
    if not plot_hash:
        return None
    return "plot:" + hashlib.sha1(plot_hash.encode("utf-8")).hexdigest()[:10]


def entry_poster_key(entry, fields=POSTER_FIELDS):
    """First usable poster key from a listing payload dict."""
    for field in fields:
        key = _poster_key((entry or {}).get(field))
        if key:
            return key
    return None


def entry_plot_hash(entry, fields=PLOT_FIELDS):
    """First usable plot hash from a listing payload dict."""
    for field in fields:
        got = _plot_hash((entry or {}).get(field))
        if got:
            return got
    return None


def _add(index, ambiguous, key, tmdb_id):
    """Insert key->tmdb, demoting the key to `ambiguous` if two shows claim it."""
    if not key or key in ambiguous:
        return
    known = index.get(key)
    if known is None:
        index[key] = tmdb_id
    elif known != tmdb_id:
        ambiguous.add(key)
        index.pop(key, None)


def build_indexes_from_rows(rows, poster_fields=POSTER_FIELDS,
                            plot_fields=PLOT_FIELDS):
    """Reduce (custom_properties, tmdb_id, series_description) rows into a bundle.

    Both indexes contain ONLY keys that resolve to exactly one tmdb id; the
    rejected ones are collected for reporting. Plot text is taken from BOTH the
    relation's stored listing payload and the Series row, because a canonical's
    description may have been written by a different provider than the one whose
    listing we are matching against.
    """
    poster, poster_amb = {}, set()
    plot, plot_amb = {}, set()
    for custom_properties, tmdb_id, description in rows:
        if not tmdb_id:
            continue
        tmdb_id = str(tmdb_id)
        basic = ((custom_properties or {}).get("basic_data") or {})
        if not isinstance(basic, dict):
            basic = {}
        for field in poster_fields:
            _add(poster, poster_amb, _poster_key(basic.get(field)), tmdb_id)
        for text in ([basic.get(f) for f in plot_fields] + [description]):
            _add(plot, plot_amb, _plot_hash(text), tmdb_id)
    return {
        "poster": poster, "poster_amb": poster_amb,
        "plot": plot, "plot_amb": plot_amb,
    }


def _build_indexes():
    from apps.vod.models import M3USeriesRelation, Series

    qs = (
        M3USeriesRelation.objects
        .filter(**untagged(Series, "series__"))
        .exclude(series__tmdb_id=None)
        .exclude(series__tmdb_id="")
        .values_list("custom_properties", "series__tmdb_id", "series__description")
    )
    return build_indexes_from_rows(qs.iterator(chunk_size=2000))


def _get_indexes(force: bool = False):
    global _ix_cache, _ix_cache_ts
    cfg = _load_config()
    now = time.time()
    with _ix_lock:
        if (
            not force
            and _ix_cache is not None
            and (now - _ix_cache_ts) < max(1, cfg["index_ttl"])
        ):
            return _ix_cache

    idx = _build_indexes()
    if not idx["poster"] and not idx["plot"]:
        # Distinguish "nothing matched today" from "the plugin silently stopped
        # working" -- empty indexes mean no merge can ever happen.
        logger.warning(
            "[VOD-MERGE] indexes came back EMPTY -- no tagged series with usable "
            "TMDB artwork or plot text found. No merging will occur."
        )
    else:
        logger.info(
            "[VOD-MERGE] indexes built: poster=%d (%d ambiguous), plot=%d (%d ambiguous)",
            len(idx["poster"]), len(idx["poster_amb"]),
            len(idx["plot"]), len(idx["plot_amb"]),
        )
    with _ix_lock:
        _ix_cache = idx
        _ix_cache_ts = time.time()
    return _ix_cache


def _build_movie_indexes():
    from apps.vod.models import M3UMovieRelation, Movie

    qs = (
        M3UMovieRelation.objects
        .filter(**untagged(Movie, "movie__"))
        .exclude(movie__tmdb_id=None)
        .exclude(movie__tmdb_id="")
        .values_list("custom_properties", "movie__tmdb_id", "movie__description")
    )
    return build_indexes_from_rows(
        qs.iterator(chunk_size=2000),
        poster_fields=MOVIE_POSTER_FIELDS,
        plot_fields=MOVIE_PLOT_FIELDS,
    )


def _get_movie_indexes(force: bool = False):
    """Same shape and guard as the series index, over movie relations.

    Movies need this because a provider can be strong on one signal and absent
    on     the other: measured live, one provider's movie listings almost never carried
    TMDB artwork while another's carried it on nearly every entry, and the
    detail id runs the other way. Relying on any single signal leaves one of
    them unreachable.
    """
    global _mix_cache, _mix_cache_ts
    cfg = _load_config()
    now = time.time()
    with _mix_lock:
        if (
            not force
            and _mix_cache is not None
            and (now - _mix_cache_ts) < max(1, cfg["index_ttl"])
        ):
            return _mix_cache

    idx = _build_movie_indexes()
    logger.info(
        "[VOD-MERGE] movie indexes built: poster=%d (%d ambiguous), plot=%d (%d ambiguous)",
        len(idx["poster"]), len(idx["poster_amb"]),
        len(idx["plot"]), len(idx["plot_amb"]),
    )
    with _mix_lock:
        _mix_cache = idx
        _mix_cache_ts = time.time()
    return _mix_cache


def invalidate_index_cache() -> None:
    global _ix_cache, _ix_cache_ts, _mix_cache, _mix_cache_ts
    with _ix_lock:
        _ix_cache = None
        _ix_cache_ts = 0.0
    with _mix_lock:
        _mix_cache = None
        _mix_cache_ts = 0.0


# --------------------------------------------------------------------------- #
# Decision logic (pure -- see test_logic.py)
# --------------------------------------------------------------------------- #

def category_enabled(entry, categories, relations):
    """Whether core will actually keep this entry.

    A scan fetches the provider's ENTIRE listing, not just the categories you
    enabled, and discards the disabled ones itself -- after our wrapper has
    already seen them. Without this check we inject into (and log) thousands of
    entries that are then thrown away: on one library, 5,000 logged merges
    against 438 real relations.

    Mirrors the check in process_series_batch / process_movie_batch. Fails open:
    anything we cannot resolve is treated as enabled, so a shape we do not
    recognize costs a wasted lookup rather than a missed merge.
    """
    try:
        raw = (entry or {}).get("category_id")
        provider_cat_id = str(raw) if raw not in (None, "") else None
        category = None
        if provider_cat_id is not None and provider_cat_id in (categories or {}):
            category = categories[provider_cat_id]
        elif categories:
            category = categories.get("__uncategorized__")
        if category is None:
            return True
        relation = (relations or {}).get(getattr(category, "id", None))
        if relation is not None and not getattr(relation, "enabled", True):
            return False
        return True
    except Exception:
        return True


def existing_id(entry):
    """The entry's own tmdb/imdb id, applying core's blank-value cleaning."""
    for field in ("tmdb", "tmdb_id", "imdb", "imdb_id"):
        raw = (entry or {}).get(field)
        if raw is None:
            continue
        if str(raw).strip().lower() in _BLANK_IDS:
            continue
        return str(raw).strip()
    return None


def is_denied(denylist, account_name, external_id, tmdb_id):
    """Denylist entries are either `tmdb:<id>` (never merge INTO this show) or
    `<account>:<external_series_id>` (never merge THIS provider entry)."""
    if not denylist:
        return False
    if tmdb_id and f"tmdb:{tmdb_id}" in denylist:
        return True
    if external_id is not None and f"{account_name}:{external_id}" in denylist:
        return True
    return False


# --------------------------------------------------------------------------- #
# Language (Dispatcharr 0.33.0+)
# --------------------------------------------------------------------------- #
# 0.33.0 makes VOD identity per language. A category can be tagged with a
# language, and core then keys its entries by (tmdb, language) rather than by
# tmdb alone, keeping one Movie/Series row per language. Untagged is '' and is
# the default; nothing infers a language.
#
# The matching here knows nothing about languages, so the plugin stays out of
# tagged content entirely: it never injects into an entry that resolves to a
# tagged language, and it only matches against, and lands on, UNTAGGED rows.
# Otherwise a poster match against an English row could inject into a French
# entry, core would key it ('tmdb', X, 'fr'), find nothing there and MINT a
# row -- breaking the rule that poster and plot matches can only merge.
#
# On an untagged library every filter below is `language=''`, which every row
# satisfies, so behavior is exactly what it was before 0.33.0. On older
# versions the field does not exist and the filters are left out.
#
# Why the category AND the row. Core pins a stream that already has a relation
# to its current row's language for the batch and uses the category's language
# only for a new one; a reconcile pass after the refresh then moves relations
# whose category language no longer matches their row. Checking either side
# alone leaves a window in which an id we injected is carried into a tagged row
# by that reconcile, so either one being tagged is enough to stay out.


def category_language_of(entry, categories, relations):
    """Pure. The language core would take from this entry's category, '' when
    untagged. Resolves the category the way the scan does; anything we cannot
    resolve counts as untagged, as core counts a missing tag."""
    try:
        raw = (entry or {}).get("category_id")
        provider_cat_id = str(raw) if raw not in (None, "") else None
        if provider_cat_id is not None and provider_cat_id in (categories or {}):
            category = categories[provider_cat_id]
        else:
            category = (categories or {}).get("__uncategorized__")
        if category is None:
            return ""
        relation = (relations or {}).get(getattr(category, "id", None))
        props = getattr(relation, "custom_properties", None)
        language = props.get("language") if isinstance(props, dict) else None
        return language.lower() if isinstance(language, str) else ""
    except Exception:
        return ""


def language_blocks(category_language, on_tagged_row):
    """Pure. Should injection stay out of this entry? Yes if the category it
    arrives in is tagged, or the row it sits on now is."""
    return bool(category_language) or bool(on_tagged_row)


def has_language(model):
    """Does this Dispatcharr key VOD identity by language (0.33.0+)?"""
    try:
        model._meta.get_field("language")
        return True
    except Exception:
        return False


def untagged(model, prefix=""):
    """Filter kwargs limiting a queryset to UNTAGGED rows of `model`, reached
    through `prefix` (e.g. "movie__"). Empty before 0.33.0."""
    return {prefix + "language": ""} if has_language(model) else {}


def _tagged_relation_ids(relation_model, row_model, fk, account, id_field, ids):
    """Of these batch ids, the ones whose relation sits on a language-tagged
    row now. One query per batch; none before 0.33.0."""
    if not ids or not has_language(row_model):
        return set()
    return {
        str(x) for x in relation_model.objects
        .filter(m3u_account=account, **{id_field + "__in": [str(i) for i in ids]})
        .exclude(**{fk + "__language": ""})
        .values_list(id_field, flat=True)
    }


def decide(entry, account_name, external_id, idx, cfg):
    """Classify one listing entry. Returns (action, tmdb_id, tier, key).

    Pure: no DB, no mutation. Precedence is manual approval > poster > plot, on
    the principle that an explicit human decision outranks a derived one and the
    stronger signal outranks the weaker. The denylist overrides everything; the
    variant guard applies to derived matches but is bypassed by a manual
    approval, since approving a variant entry by name IS the override.
    """
    if existing_id(entry):
        return HAS_ID, None, None, None

    tmdb_id = tier = key = None
    saw_ambiguous = False

    approved = (cfg.get("approvals") or {}).get((account_name, str(external_id)))
    if approved:
        tmdb_id, tier = approved, TIER_MANUAL
    else:
        poster_key = entry_poster_key(entry)
        plot_hash = entry_plot_hash(entry)

        if poster_key:
            if poster_key in (idx.get("poster_amb") or ()):
                saw_ambiguous = True
            elif idx.get("poster", {}).get(poster_key):
                tmdb_id, tier, key = idx["poster"][poster_key], TIER_POSTER, poster_key

        if tmdb_id is None and plot_hash:
            if plot_hash in (idx.get("plot_amb") or ()):
                saw_ambiguous = True
            elif idx.get("plot", {}).get(plot_hash):
                tmdb_id, tier = idx["plot"][plot_hash], TIER_PLOT
                key = _plot_digest(plot_hash)

        if tmdb_id is None:
            if not poster_key and not plot_hash:
                return NO_SIGNAL, None, None, None
            return (AMBIGUOUS if saw_ambiguous else NO_MATCH), None, None, poster_key

    if is_denied(cfg.get("denylist"), account_name, external_id, tmdb_id):
        return DENIED, tmdb_id, tier, key

    if tier != TIER_MANUAL:
        variant_re = cfg.get("variant_re")
        if variant_re is not None and variant_re.search(str(entry.get("name") or "")):
            return VARIANT, tmdb_id, tier, key

    return (DRY_RUN if cfg.get("dry_run") else INJECT), tmdb_id, tier, key


# --------------------------------------------------------------------------- #
# Audit trail (dedicated CoreSettings row)
# --------------------------------------------------------------------------- #
# Shape: {"entries": [ {...}, ... ], "last_run": <epoch>|None}

def _empty_log() -> dict:
    return {"entries": [], "last_run": None}


def get_log() -> dict:
    try:
        from core.models import CoreSettings
        row = CoreSettings.objects.filter(key=LOG_CORE_KEY).values("value").first()
    except Exception:
        return _empty_log()
    if not row:
        return _empty_log()
    val = row.get("value") or {}
    if not isinstance(val, dict):
        return _empty_log()
    entries = val.get("entries")
    if not isinstance(entries, list):
        entries = []
    return {"entries": entries, "last_run": val.get("last_run")}


def _append_log(new_entries) -> None:
    """Append audit entries, newest last, capped. One write per batch."""
    if not new_entries:
        return
    from django.db import transaction
    from core.models import CoreSettings

    try:
        with transaction.atomic():
            row = (
                CoreSettings.objects.select_for_update()
                .filter(key=LOG_CORE_KEY).first()
            )
            if row is None:
                data = _empty_log()
                data["entries"] = list(new_entries)[-MAX_LOG_ENTRIES:]
                data["last_run"] = time.time()
                CoreSettings.objects.create(
                    key=LOG_CORE_KEY, name=LOG_CORE_NAME, value=data,
                )
                return
            data = row.value if isinstance(row.value, dict) else _empty_log()
            entries = data.get("entries")
            if not isinstance(entries, list):
                entries = []
            entries.extend(new_entries)
            data["entries"] = entries[-MAX_LOG_ENTRIES:]
            data["last_run"] = time.time()
            row.value = data
            row.save(update_fields=["value"])
    except Exception:
        # The audit trail is valuable but never worth failing an ingest over.
        logger.exception("[VOD-MERGE] could not persist injection log")


def clear_log() -> int:
    data = get_log()
    count = len(data.get("entries") or [])
    try:
        from core.models import CoreSettings
        CoreSettings.objects.filter(key=LOG_CORE_KEY).delete()
    except Exception:
        logger.exception("[VOD-MERGE] could not clear injection log")
        return 0
    return count


# --------------------------------------------------------------------------- #
# Injection
# --------------------------------------------------------------------------- #

def inject_batch(account, batch, categories=None, relations=None) -> dict:
    """Mutate `batch` entries in place, adding a `tmdb` where a signal matches.

    Returns a small tally for logging. Never raises to the caller.
    """
    tally = {}
    if not batch:
        return tally

    cfg = _load_config()
    account_name = getattr(account, "name", "?")

    if not cfg["merge_series"]:
        return tally

    if cfg["accounts"] and account_name not in cfg["accounts"]:
        return tally

    # Series listings only ever come from XC accounts; skip anything else rather
    # than guessing at another provider type's payload shape.
    acct_type = getattr(account, "account_type", None)
    if acct_type is not None and acct_type != "XC":
        return tally

    idx = _get_indexes()
    if not idx["poster"] and not idx["plot"]:
        return tally

    from apps.vod.models import M3USeriesRelation, Series
    tagged = _tagged_relation_ids(
        M3USeriesRelation, Series, "series", account, "external_series_id",
        [e.get("series_id") or e.get("external_series_id")
         for e in batch if isinstance(e, dict)
         and (e.get("series_id") or e.get("external_series_id")) is not None])

    decisions = []
    for entry in batch:
        if not isinstance(entry, dict):
            continue
        if not category_enabled(entry, categories, relations):
            tally["disabled_category"] = tally.get("disabled_category", 0) + 1
            continue
        external_id = entry.get("series_id") or entry.get("external_series_id")
        if language_blocks(category_language_of(entry, categories, relations),
                           str(external_id) in tagged):
            tally[TAGGED_LANGUAGE] = tally.get(TAGGED_LANGUAGE, 0) + 1
            continue
        action, tmdb_id, tier, key = decide(entry, account_name, external_id, idx, cfg)
        tally[action] = tally.get(action, 0) + 1

        if action == INJECT:
            entry["tmdb"] = tmdb_id
        elif action not in (DRY_RUN, VARIANT, DENIED):
            # has_id / no_signal / no_match / ambiguous are the uninteresting
            # majority -- counted, not logged per item.
            continue
        decisions.append(Decision(entry, external_id, action, tmdb_id, tier, key))

    if not decisions:
        return tally

    canon = _canonical_series_map({d.tmdb_id for d in decisions if d.tmdb_id})
    current = _series_relation_map(account, [d.external_id for d in decisions])

    audit = []
    for entry, external_id, action, tmdb_id, tier, key in decisions:  # namedtuple unpacks
        now_on = current.get(str(external_id))
        if not is_new_merge(action, tmdb_id, canon, now_on):
            tally["unchanged"] = tally.get("unchanged", 0) + 1
            continue
        target = canon.get(tmdb_id) or {}
        audit.append({
            "ts": time.time(),
            "action": action,
            "tier": tier,
            "kind": "series",
            "account": account_name,
            "external_series_id": str(external_id) if external_id is not None else None,
            "name": entry.get("name"),
            "tmdb_id": tmdb_id,
            "key": key,
            "previous_series_id": now_on,
            "canonical_id": target.get("id"),
            "canonical_uuid": str(target["uuid"]) if target.get("uuid") else None,
        })
        logger.info(
            "[VOD-MERGE] %s (%s): %r (%s:%s) -> tmdb=%s via %s",
            action, tier, entry.get("name"), account_name, external_id, tmdb_id, key,
        )

    _append_log(audit)
    return tally


def patched_process_series_batch(account, batch, categories, relations,
                                 scan_start_time=None, *args, **kwargs):
    """Wrapper: inject before the original computes the merge key.

    The original is called unconditionally, and injection is fully guarded -- a
    fault in this plugin must degrade to "no merging", never to a failed scan.

    Signature-agnostic: anything core grows is accepted and forwarded rather
    than raising during argument binding. Core still runs, so a new parameter is
    honored by core itself; the only risk is one that changes how core
    INTERPRETS the batch we just mutated, which `_note_unexpected_args` surfaces.
    """
    _log_pid_once("series-batch wrapper active")
    _note_unexpected_args("process_series_batch", args, kwargs)
    try:
        if is_enabled():
            tally = inject_batch(account, batch, categories, relations)
            if tally.get(INJECT) or tally.get(DRY_RUN):
                logger.info(
                    "[VOD-MERGE] batch for %r: %s",
                    getattr(account, "name", "?"),
                    ", ".join(f"{k}={v}" for k, v in sorted(tally.items())),
                )
    except Exception:
        logger.exception("[VOD-MERGE] injection failed; continuing unpatched")

    return _orig_process_series_batch(
        account, batch, categories, relations, scan_start_time, *args, **kwargs
    )


# --------------------------------------------------------------------------- #
# Preview (on-demand, no scan required)
# --------------------------------------------------------------------------- #

def preview_impl(limit: int = 0) -> dict:
    """Report what WOULD be injected, using each id-less series relation's stored
    `basic_data` -- the same decision path the wrapper uses, so preview matches
    reality. Read-only; makes no provider calls.

    `limit` 0 means no cap, which is what the caller wants: the report is written
    to a file the UI message points at, so truncating here would quietly make
    "full list" a lie. The API response is bounded separately by `trim_matches`.
    """
    from apps.vod.models import Series

    cfg = _load_config(force=True)
    idx = _get_indexes(force=True)

    tally = {}
    tiers = {}
    matches = []
    qs = (
        Series.objects.filter(tmdb_id__isnull=True, imdb_id__isnull=True,
                              **untagged(Series))
        .prefetch_related("m3u_relations__m3u_account")
    )
    # chunk_size is REQUIRED (Django >=4.1) when iterator() follows
    # prefetch_related(); without it Django raises rather than silently dropping
    # the prefetch. Chunking keeps memory flat on a large id-less population.
    for series in qs.iterator(chunk_size=1000):
        for rel in series.m3u_relations.all():
            account_name = getattr(rel.m3u_account, "name", "?")
            if cfg["accounts"] and account_name not in cfg["accounts"]:
                continue
            basic = ((rel.custom_properties or {}).get("basic_data") or {})
            # The stored listing may predate a description written by a detail
            # fetch; fall back to the Series row so preview sees what the live
            # payload would carry.
            if not entry_plot_hash(basic) and series.description:
                basic = dict(basic, plot=series.description)
            action, tmdb_id, tier, key = decide(
                basic, account_name, rel.external_series_id, idx, cfg
            )
            tally[action] = tally.get(action, 0) + 1
            if tier:
                tiers[tier] = tiers.get(tier, 0) + 1
            if action in (INJECT, DRY_RUN, VARIANT, DENIED) and (
                    not limit or len(matches) < limit):
                matches.append({
                    "series_id": series.id,
                    "series_name": series.name,
                    "account": account_name,
                    "external_series_id": rel.external_series_id,
                    "action": action,
                    "tier": tier,
                    "tmdb_id": tmdb_id,
                    "key": key,
                })

    return {
        "poster_index": len(idx["poster"]),
        "poster_ambiguous": len(idx["poster_amb"]),
        "plot_index": len(idx["plot"]),
        "plot_ambiguous": len(idx["plot_amb"]),
        "tally": tally,
        "tiers": tiers,
        "matches": matches,
        "dry_run": cfg["dry_run"],
        "accounts": sorted(cfg["accounts"]) or ["<all>"],
        "approvals": len(cfg["approvals"]),
    }


# --------------------------------------------------------------------------- #
# Movie detail sweep
# --------------------------------------------------------------------------- #
# Movies need a DIFFERENT signal than series, and the reason is structural:
#
#   * A series LISTING carries `cover` and `plot`, so both matching signals are
#     available for free at scan time.
#   * A movie LISTING carries neither usefully. Measured on a real library:
#     of 3,009 id-less movie relations only 8% had TMDB artwork and 0% had a
#     usable plot, and the whole tagged-movie plot index held 5 keys -- roughly
#     the number of relations that had ever been advance-refreshed. Movie
#     descriptions only ever arrive via `get_vod_info`.
#
# But movies have something series lack: their DETAIL payload carries
# `info.tmdb_id` outright, so no matching is needed once the detail exists. This
# sweep is the bootstrap that fetches it, one call per relation, storing the
# result on the relation where a later scan can read it.
#
# IT DELIBERATELY DOES NOT CALL `refresh_movie_advanced_data`. That core task
# routes through `handle_movie_id_conflicts`, whose "preserve the user's
# selection" policy DELETES the canonical Movie row and keeps the id-less orphan
# -- and it fires precisely when the detail's tmdb is held by another row, which
# is every candidate here. Running it across a few thousand relations would
# rewrite the library. This writes `detailed_info` itself instead.

# --------------------------------------------------------------------------- #
# Our own corner of `custom_properties`
# --------------------------------------------------------------------------- #
# Until 1.2.0 the sweep stamped core's `detailed_fetched` + `last_advanced_refresh`
# to record that it had fetched a relation. That was a mistake, and not merely an
# untidy one.
#
# Those two fields are the ONLY record of "a client asked Dispatcharr for this
# movie's detail". Nothing else in core carries that signal, and it is the signal
# a future enrichment pass needs in order to know which titles anyone actually
# wants. Writing them ourselves poisons it at the source: every relation we swept
# looks like a relation someone requested.
#
# It also suppressed real work. `refresh_movie_advanced_data` skips when
# `detailed_fetched` is set and `last_advanced_refresh` is inside 24h, and the
# sweep set both WITHOUT calling that function -- so a client asking an hour
# after a sweep got core's early return instead of a fetch. Harmless only while
# our sweep happens to fetch the same endpoint and store the same payload; it
# stops being harmless the moment either side changes.
#
# The general rule, which is why this is a named section rather than a one-line
# fix: A SWEEP MUST NOT WRITE THE FIELD IT READS. Our movie sweep can obey it
# because its mechanism (a detail fetch we perform, and later an ffprobe) is
# distinct from the mechanism that records the signal (core's own refresh). The
# series case cannot -- there the sweep's action IS the function that writes the
# field -- which is exactly why the episode sweep needed an explicit watchlist
# and a hand-rolled TTL. Here the timestamp is inherently a TTL, for free, and
# only for as long as we keep our hands off it.
#
# So: we write ONE key, namespaced, and never touch core's. `process_movie_batch`
# merges relation `custom_properties` rather than replacing it
# (`{**existing_rel_cp, 'basic_data': ...}`, verified in v0.30.0), so this
# survives every scan by the same mechanism that keeps `detailed_info` alive.

OWN_PROPS_KEY = "vod_merge"


def _stamp_own(props, **fields):
    """Record our own bookkeeping under `OWN_PROPS_KEY`, merging with whatever
    is already there so separate passes (detail now, ffprobe later) accumulate
    rather than overwrite. Mutates and returns `props`."""
    existing = props.get(OWN_PROPS_KEY)
    own = dict(existing) if isinstance(existing, dict) else {}
    own.update(fields)
    props[OWN_PROPS_KEY] = own
    return props


def _clean_props(value):
    """Use core's cleaner when available so the stored shape matches what core
    would have written; fall back to storing the payload as-is."""
    if not value:
        return None
    try:
        from apps.vod.tasks import clean_custom_properties
        return clean_custom_properties(value)
    except Exception:
        return value


def detail_tmdb(relation_props):
    """The tmdb id stored on a movie relation by a previous detail fetch."""
    detail = ((relation_props or {}).get("detailed_info") or {})
    if not isinstance(detail, dict):
        return None
    raw = detail.get("tmdb_id")
    if raw is None or str(raw).strip().lower() in _BLANK_IDS:
        return None
    return str(raw).strip()


def free_signal_match(basic, idx):
    """The tmdb a no-cost tier would reach for this listing, or None.

    Used to keep the sweep off relations that need no provider call at all.
    Ambiguous keys count as no match, exactly as in `decide_movie`.
    """
    key = entry_poster_key(basic, MOVIE_POSTER_FIELDS)
    if key and key not in (idx.get("poster_amb") or ()):
        got = (idx.get("poster") or {}).get(key)
        if got:
            return got
    plot = entry_plot_hash(basic, MOVIE_PLOT_FIELDS)
    if plot and plot not in (idx.get("plot_amb") or ()):
        got = (idx.get("plot") or {}).get(plot)
        if got:
            return got
    return None


def movie_sweep_candidates(cfg=None):
    """Id-less movie relations that have no stored detail yet."""
    from apps.vod.models import M3UMovieRelation, Movie

    cfg = cfg or _load_config()
    qs = (
        M3UMovieRelation.objects
        .filter(movie__tmdb_id=None, movie__imdb_id=None,
                **untagged(Movie, "movie__"))
        .select_related("m3u_account", "movie")
    )
    if cfg["movie_accounts"]:
        qs = qs.filter(m3u_account__name__in=cfg["movie_accounts"])
    return qs


def movie_sweep_status() -> dict:
    """Sweep progress AND what the wrapper would actually do right now.

    Reporting only the detail tier would be actively misleading: a provider like
    a provider can carry no ids at all but TMDB artwork on nearly every entry, so the
    poster tier can have hundreds of merges queued up while the detail tier
    shows zero.
    """
    from apps.vod.models import M3UMovieRelation

    cfg = _load_config(force=True)
    idx = _get_movie_indexes(force=True)

    # The account name is carried through so the projection can see manual
    # approvals, which are keyed on (account, stream_id).
    rows = list(
        movie_sweep_candidates(cfg)
        .values_list("custom_properties", "stream_id", "movie__name",
                     "m3u_account__name")
    )

    pending = with_detail = 0
    found = []
    for props, _sid, _name, _acct in rows:
        props = props or {}
        if props.get("detailed_info"):
            with_detail += 1
            got = detail_tmdb(props)
            if got:
                found.append(got)
        else:
            pending += 1

    # One canonical lookup for every id any tier might land on.
    wanted = set(found) | set((idx.get("poster") or {}).values())         | set((idx.get("plot") or {}).values())
    canon = _canonical_map(wanted)

    # `matches` mirrors what preview_impl reports for series: the actionable
    # entries, so the UI can show a summary and the caller can dump the rest to
    # a file rather than burying the counts under hundreds of lines.
    tally, tiers, matches = {}, {}, []
    for props, sid, name, acct in rows:
        props = props or {}
        basic = dict((props.get("basic_data") or {}))
        basic.setdefault("name", name)
        got = detail_tmdb(props)
        detail_map = {str(sid): (got, None)} if got else {}
        action, tmdb_id, tier, _ = decide_movie(
            basic, acct, sid, detail_map, canon, idx, cfg
        )
        tally[action] = tally.get(action, 0) + 1
        if tier and action in (INJECT, DRY_RUN):
            tiers[tier] = tiers.get(tier, 0) + 1
        if action in (INJECT, DRY_RUN, VARIANT, DENIED):
            target = canon.get(tmdb_id) or {}
            matches.append({
                "movie_name": basic.get("name") or name,
                "account": acct,
                "stream_id": str(sid) if sid is not None else None,
                "action": action,
                "tier": tier,
                "tmdb_id": tmdb_id,
                "canonical_id": target.get("id"),
                # No row holds this id yet, so injecting mints a newly tagged
                # movie instead of folding into one. Worth surfacing.
                "creates_new_row": not bool(target),
            })

    merges = sum(1 for t in found if t in canon)
    return {
        "matches": matches,
        "pending": pending,
        "with_detail": with_detail,
        "with_detail_tmdb": len(found),
        "would_merge": merges,
        "would_create": len(found) - merges,
        "projected": tally,
        "projected_by_tier": tiers,
        "merge_movies": cfg["merge_movies"],
        "dry_run": cfg["dry_run"],
        "accounts": sorted(cfg["movie_accounts"]) or ["<all>"],
    }


# --------------------------------------------------------------------------- #
# "What if": merging an account that is not in scope yet
# --------------------------------------------------------------------------- #
# Adding an account to `movie_accounts` merges for real at its next scan, and
# there is no way to rehearse it: dry run is not a preview, because turning it
# on UNWINDS every existing merge at the next scan (merges persist only while
# the wrapper keeps re-injecting them). So this projects it instead, read-only,
# with the same decision function, index and approvals a real scan would use.
#
# The number that matters is not how many copies would merge but what happens
# to the TITLE they leave. An id-less title whose every copy moves is left
# empty and pruned, so its Dispatcharr id dies -- and a synced .strm points at
# that id. A title that keeps other copies keeps its id. Both are counted, and
# against the wanted set when there is one, because "synced titles that would
# get a new id" is the risk worth knowing before saying yes.


def whatif_summary(decisions, relation_counts, wanted_ids=None):
    """Pure. Summarize projected decisions for one account.

    `decisions`: dicts with movie_id, name, action, tier, canonical_id and
    creates_new_row, one per id-less copy. `relation_counts`: {movie_id: copies
    in total, across every account}. `wanted_ids`: set of wanted Movie ids, or
    None when there is no usable wanted set (the wanted counts are then None).
    """
    out = {"copies": len(decisions), "projected": {}, "by_tier": {},
           "merge": 0, "create": 0, "titles_emptied": 0, "titles_keep_id": 0,
           "wanted_renumbered": None, "wanted_into_wanted": None,
           "wanted_lose_copy": None, "wanted_examples": []}
    moves = {}
    for d in decisions:
        action = d.get("action")
        out["projected"][action] = out["projected"].get(action, 0) + 1
        if action != INJECT:
            continue
        tier = d.get("tier")
        out["by_tier"][tier] = out["by_tier"].get(tier, 0) + 1
        if d.get("creates_new_row"):
            out["create"] += 1
        else:
            out["merge"] += 1
        moves.setdefault(d.get("movie_id"), []).append(d)

    if wanted_ids is not None:
        out["wanted_renumbered"] = out["wanted_into_wanted"] = 0
        out["wanted_lose_copy"] = 0
    for mid, moved in moves.items():
        # Every copy leaving means nothing holds the row up any more.
        emptied = len(moved) >= relation_counts.get(mid, len(moved))
        out["titles_emptied" if emptied else "titles_keep_id"] += 1
        if wanted_ids is None or mid not in wanted_ids:
            continue
        if not emptied:
            out["wanted_lose_copy"] += 1
            continue
        out["wanted_renumbered"] += 1
        targets = {d.get("canonical_id") for d in moved} - {None}
        into_wanted = bool(targets & wanted_ids)
        if into_wanted:
            # Already synced twice -- one of them under the id-less row. The
            # merge collapses a duplicate in the library, and leaves the
            # id-less one's file pointing at a dead id until the next sync.
            out["wanted_into_wanted"] += 1
        out["wanted_examples"].append({
            "movie_id": mid, "name": moved[0].get("name"),
            "into": sorted(targets), "into_synced_title": into_wanted})
    return out


def merge_whatif(cfg=None) -> dict:
    """Read-only projection of adding each out-of-scope XC account to
    `movie_accounts`. Writes nothing to the database."""
    from django.db.models import Count
    from django.utils import timezone
    from apps.m3u.models import M3UAccount
    from apps.vod.models import M3UMovieRelation, Movie

    cfg = cfg or _load_config(force=True)
    scoped = cfg["movie_accounts"]
    if not scoped:
        return {"accounts": {}, "note": (
            "Every account is already in scope: 'Limit movie merging to "
            "accounts' is empty, which means all of them.")}

    # Classify as a real scan would with merging on. Dry run only changes the
    # verdict's NAME, but folding it in keeps the counting in one place.
    sim = dict(cfg, dry_run=False)
    idx = _get_movie_indexes(force=True)

    wanted_ids, wanted_state = None, "no wanted set configured"
    if cfg["wanted_set_path"]:
        doc, status, detail = read_wanted_set(cfg["wanted_set_path"],
                                              now=timezone.now())
        if doc is None:
            wanted_state = "wanted set %s (%s)" % (status, detail)
        else:
            ids, _ = wanted_movie_ids(doc)
            wanted_ids, wanted_state = set(ids), "ok"

    accounts = [a for a in M3UAccount.objects.filter(is_active=True)
                .exclude(name__in=scoped)
                if getattr(a, "account_type", None) == "XC"]

    rows_by = {}
    found = set()
    for acct in accounts:
        rows = list(
            M3UMovieRelation.objects
            .filter(m3u_account=acct, movie__tmdb_id=None, movie__imdb_id=None,
                    **untagged(Movie, "movie__"))
            .values_list("movie_id", "stream_id", "custom_properties", "movie__name"))
        rows_by[acct.name] = rows
        for _mid, _sid, props, _name in rows:
            got = detail_tmdb(props or {})
            if got:
                found.add(got)
    # One canonical lookup for every id any tier might land on, as in status.
    canon = _canonical_map(found | set((idx.get("poster") or {}).values())
                           | set((idx.get("plot") or {}).values()))

    report = {}
    for name, rows in sorted(rows_by.items()):
        decisions, not_looked_up = [], 0
        for mid, sid, props, title in rows:
            props = props or {}
            basic = dict(props.get("basic_data") or {})
            basic.setdefault("name", title)
            got = detail_tmdb(props)
            detail_map = {str(sid): (got, None)} if got else {}
            action, tmdb_id, tier, _ = decide_movie(
                basic, name, sid, detail_map, canon, idx, sim)
            target = canon.get(tmdb_id) or {}
            decisions.append({
                "movie_id": mid, "name": title, "action": action, "tier": tier,
                "canonical_id": target.get("id"),
                "creates_new_row": action == INJECT and not target})
            # Once in scope, the nightly detail sweep would look these up and
            # may find more merges. Unknown until then, so counted, not guessed.
            if action != INJECT and not props.get("detailed_info"):
                not_looked_up += 1
        moving = {d["movie_id"] for d in decisions if d["action"] == INJECT}
        counts = {r["movie_id"]: r["n"] for r in
                  M3UMovieRelation.objects.filter(movie_id__in=moving)
                  .values("movie_id").annotate(n=Count("id"))}
        summary = whatif_summary(decisions, counts, wanted_ids)
        summary["not_looked_up"] = not_looked_up
        report[name] = summary
    return {"accounts": report, "scoped": sorted(scoped), "wanted": wanted_state}


def write_whatif_file(payload) -> str:
    return _write_json_file("merge_whatif.json", payload)


def sweep_movies_impl(limit=None, delay=None, refetch=False) -> dict:
    """Fetch `get_vod_info` for id-less movie relations and store the detail.

    Read-only against Dispatcharr's merge logic: it writes `detailed_info` /
    `movie_data` and our OWN namespaced key onto the relation and nothing else.
    No Movie row is created, deleted, renamed or repointed here, and since
    1.2.0 no field of core's is written either -- see `OWN_PROPS_KEY`.

    Resumable -- it always picks up relations that still have no detail, so
    running it repeatedly walks the backlog. Resumability keys on
    `detailed_info`, never on `detailed_fetched`, which is why dropping the
    latter costs nothing here. Returns a summary.
    """
    from django.utils import timezone
    from core.xtream_codes import Client as XtreamCodesClient

    cfg = _load_config(force=True)
    limit = cfg["sweep_limit"] if limit is None else limit
    delay = (cfg["sweep_delay_ms"] if delay is None else delay) / 1000.0

    # NEWEST FIRST, and this matters a lot. Measured on a real library: the
    # newest id-less relations returned a tmdb nearly every time, while the
    # oldest almost never did -- the old bulk import is untagged long-tail content
    # (foreign-language titles, public-domain shorts) that no one has ever
    # tagged, whereas recent arrivals are well-described AND are the ones
    # duplicating titles already in the library. Sweeping oldest-first spends
    # thousands of provider calls on the least useful end of the list.
    # Skip anything a free signal already reaches. The poster tier costs nothing
    # and handles the large majority on some providers (measured live on a
    # poster-rich provider), so fetching those would be pure waste. Ordering usually
    # saves us -- the scan merges them before a nightly sweep sees them -- but
    # relying on the clock is fragile, so check it here instead.
    idx = _get_movie_indexes()

    qs = movie_sweep_candidates(cfg).order_by("-id")
    stats = {"fetched": 0, "with_tmdb": 0, "no_tmdb": 0, "empty": 0, "errors": 0,
             "skipped_free_match": 0}
    per_account = {}

    # Group by account so one HTTP client is reused per provider.
    by_account = {}
    for rel in qs.iterator(chunk_size=500):
        props = rel.custom_properties or {}
        if not refetch and props.get("detailed_info"):
            continue
        if free_signal_match(props.get("basic_data") or {}, idx):
            stats["skipped_free_match"] += 1
            continue
        by_account.setdefault(rel.m3u_account_id, []).append(rel)
        if limit and sum(len(v) for v in by_account.values()) >= limit:
            break

    for rels in by_account.values():
        account = rels[0].m3u_account
        name = account.name
        per_account.setdefault(name, {"fetched": 0, "with_tmdb": 0, "errors": 0})
        try:
            client = XtreamCodesClient(
                server_url=account.server_url,
                username=account.username,
                password=account.password,
                user_agent=account.get_user_agent_string(),
            )
        except Exception:
            logger.exception("[VOD-MERGE] could not build client for %r", name)
            stats["errors"] += len(rels)
            per_account[name]["errors"] += len(rels)
            continue

        with client:
            for rel in rels:
                try:
                    payload = client.get_vod_info(rel.stream_id)
                except Exception as exc:
                    stats["errors"] += 1
                    per_account[name]["errors"] += 1
                    logger.warning(
                        "[VOD-MERGE] detail fetch failed for %r rel=%s: %s",
                        name, rel.id, exc,
                    )
                    continue

                info = (payload or {}).get("info")
                if isinstance(info, list):
                    info = info[0] if info and isinstance(info[0], dict) else {}
                if not isinstance(info, dict) or not info:
                    stats["empty"] += 1
                    if delay:
                        time.sleep(delay)
                    continue

                movie_data = (payload or {}).get("movie_data")
                if isinstance(movie_data, list):
                    movie_data = movie_data[0] if movie_data and isinstance(movie_data[0], dict) else {}

                props = rel.custom_properties or {}
                cleaned = _clean_props(info)
                if cleaned:
                    props["detailed_info"] = cleaned
                cleaned_movie = _clean_props(movie_data) if isinstance(movie_data, dict) else None
                if cleaned_movie:
                    props["movie_data"] = cleaned_movie
                _stamp_own(props, detail_at=timezone.now().isoformat())
                rel.custom_properties = props
                try:
                    rel.save(update_fields=["custom_properties"])
                except Exception:
                    stats["errors"] += 1
                    per_account[name]["errors"] += 1
                    logger.exception("[VOD-MERGE] could not store detail for rel=%s", rel.id)
                    continue

                stats["fetched"] += 1
                per_account[name]["fetched"] += 1
                if detail_tmdb(props):
                    stats["with_tmdb"] += 1
                    per_account[name]["with_tmdb"] += 1
                else:
                    stats["no_tmdb"] += 1
                if delay:
                    time.sleep(delay)

    remaining = sum(
        1 for props in movie_sweep_candidates(cfg)
        .values_list("custom_properties", flat=True).iterator(chunk_size=2000)
        if not (props or {}).get("detailed_info")
    )
    stats["remaining"] = remaining
    stats["per_account"] = per_account
    logger.info("[VOD-MERGE] movie detail sweep: %s", stats)
    return stats


# --------------------------------------------------------------------------- #
# Movie injection
# --------------------------------------------------------------------------- #
# No matching and no index: the sweep above already stored the tmdb the provider
# put in its own detail payload, so this is a lookup. One query per batch maps
# stream_id -> (detail tmdb, current movie id); anything with a stored id and no
# listing id gets that id injected before the key is computed.
#
# Note the movie key reads `tmdb_id` BEFORE `tmdb` (tasks.py, process_movie_batch)
# -- the reverse of the series path -- so the injected key differs.

def decide_movie(entry, account_name, stream_id, detail_map, canonical, idx, cfg):
    """Classify one movie listing entry. Returns (action, tmdb, tier, key).

    Tiers in order of strength:

    0. MANUAL  -- an explicit human decision, keyed on (account, stream_id). It
       outranks everything derived, for the same reason it does for series: a
       person who typed a tmdb id has more context than any signal here. This is
       the only way to reach an entry a provider shipped with no metadata at all
       -- no artwork, no plot, and no id in its detail -- which is otherwise
       permanently unmergeable.
    1. DETAIL  -- the tmdb the provider put in its own `get_vod_info`. Its own
       assertion, so no inference at all, but it only exists once the sweep has
       fetched it and some providers omit it entirely.
    2. POSTER  -- shared TMDB artwork basename.
    3. PLOT    -- shared TMDB overview text. Near-inert for movies in practice
       (listings rarely carry a description at all), but free to keep and it
       costs nothing when a provider does supply one.

    Tiers 2 and 3 resolve against the tagged-movie index, so by construction
    they can only ever land on a row that already exists: they merge, and can
    never mint a new one. Only the detail tier can do that, which is why it is
    the only one gated by `tag_unique_movies`.

    A detail id with no canonical FALLS THROUGH to the weaker tiers rather than
    giving up -- otherwise a provider id we cannot use would mask a good poster
    match. Pure: everything it reads is pre-fetched.
    """
    if existing_id(entry):
        return HAS_ID, None, None, None

    canonical = canonical or {}
    tmdb_id = tier = key = None
    saw_ambiguous = False

    found = (detail_map or {}).get(str(stream_id))

    # Approvals are NOT gated by `tag_unique_movies`. That gate exists to stop
    # the detail tier re-tagging thousands of rows unattended; an approval is
    # one entry a person typed out, so the intent is explicit either way.
    approved = (cfg.get("approvals") or {}).get((account_name, str(stream_id)))
    if approved:
        tmdb_id, tier = approved, TIER_MANUAL

    if tmdb_id is None and found:
        candidate = found[0]
        if candidate in canonical or cfg.get("tag_unique_movies"):
            tmdb_id, tier = candidate, TIER_DETAIL

    if tmdb_id is None:
        poster_key = entry_poster_key(entry, MOVIE_POSTER_FIELDS)
        if poster_key:
            if poster_key in (idx.get("poster_amb") or ()):
                saw_ambiguous = True
            elif (idx.get("poster") or {}).get(poster_key):
                tmdb_id, tier, key = idx["poster"][poster_key], TIER_POSTER, poster_key

    if tmdb_id is None:
        plot_hash = entry_plot_hash(entry, MOVIE_PLOT_FIELDS)
        if plot_hash:
            if plot_hash in (idx.get("plot_amb") or ()):
                saw_ambiguous = True
            elif (idx.get("plot") or {}).get(plot_hash):
                tmdb_id, tier = idx["plot"][plot_hash], TIER_PLOT
                key = _plot_digest(plot_hash)

    if tmdb_id is None:
        if found:
            # We had the provider's own id but no row holds it, and no weaker
            # signal matched either. Reported so status can count it.
            return NO_CANONICAL, found[0], TIER_DETAIL, None
        if not entry_poster_key(entry, MOVIE_POSTER_FIELDS) and                 not entry_plot_hash(entry, MOVIE_PLOT_FIELDS):
            return NO_SIGNAL, None, None, None
        return (AMBIGUOUS if saw_ambiguous else NO_MATCH), None, None, None

    if is_denied(cfg.get("denylist"), account_name, stream_id, tmdb_id):
        return DENIED, tmdb_id, tier, key

    if tier != TIER_MANUAL:
        variant_re = cfg.get("variant_re")
        if variant_re is not None and variant_re.search(str(entry.get("name") or "")):
            return VARIANT, tmdb_id, tier, key

    return (DRY_RUN if cfg.get("dry_run") else INJECT), tmdb_id, tier, key


def _movie_detail_map(account, batch):
    """{stream_id: (detail tmdb, current movie id)} for the entries in a batch."""
    from apps.vod.models import M3UMovieRelation

    ids = [
        str(e.get("stream_id")) for e in batch
        if isinstance(e, dict) and e.get("stream_id") is not None
    ]
    if not ids:
        return {}
    out = {}
    for sid, props, movie_id in (
        M3UMovieRelation.objects
        .filter(m3u_account=account, stream_id__in=ids)
        .values_list("stream_id", "custom_properties", "movie_id")
    ):
        found = detail_tmdb(props)
        if found:
            out[str(sid)] = (found, movie_id)
    return out


def is_new_merge(action, tmdb_id, canonical, current_id):
    """Whether this injection actually MOVES the relation.

    Injection re-runs on every scan by design -- that is what makes the merge
    durable -- so logging every injection turns the audit trail into thousands
    of identical entries per refresh and evicts the history that matters. A
    relation already sitting on the target is a re-derivation, not a change.

    Variants and denials are always recorded: they are decisions, not moves.
    """
    if action not in (INJECT, DRY_RUN):
        return True
    target = ((canonical or {}).get(tmdb_id) or {}).get("id")
    if target is None or current_id is None:
        return True
    return target != current_id


def _canonical_series_map(tmdb_ids):
    """{tmdb: {id, uuid, name}} for series, so a merge can be named."""
    if not tmdb_ids:
        return {}
    from apps.vod.models import Series
    return {
        row["tmdb_id"]: row
        for row in Series.objects.filter(tmdb_id__in=list(tmdb_ids),
                                         **untagged(Series))
        .values("id", "uuid", "tmdb_id", "name")
    }


def _series_relation_map(account, external_ids):
    """{external_series_id: current series id} for the entries in a batch."""
    if not external_ids:
        return {}
    from apps.vod.models import M3USeriesRelation
    return {
        str(ext): sid
        for ext, sid in M3USeriesRelation.objects
        .filter(m3u_account=account, external_series_id__in=[str(e) for e in external_ids])
        .values_list("external_series_id", "series_id")
    }


def _movie_relation_current(account, stream_ids):
    """{stream_id: current movie id} for the entries in a batch."""
    if not stream_ids:
        return {}
    from apps.vod.models import M3UMovieRelation
    return {
        str(sid): mid
        for sid, mid in M3UMovieRelation.objects
        .filter(m3u_account=account, stream_id__in=[str(s) for s in stream_ids])
        .values_list("stream_id", "movie_id")
    }


def _canonical_map(tmdb_ids):
    """{tmdb: {id, uuid, name}} of UNTAGGED rows: where an injected id lands,
    so the audit trail can name it and the detail tier can tell a merge from a
    new row. A tagged row with the same tmdb is another language's title."""
    if not tmdb_ids:
        return {}
    from apps.vod.models import Movie
    return {
        row["tmdb_id"]: row
        for row in Movie.objects.filter(tmdb_id__in=list(tmdb_ids),
                                        **untagged(Movie))
        .values("id", "uuid", "tmdb_id", "name")
    }


def inject_movie_batch(account, batch, categories=None, relations=None) -> dict:
    """Mutate `batch` entries in place, adding `tmdb_id` from stored detail."""
    tally = {}
    if not batch:
        return tally

    cfg = _load_config()
    if not cfg["merge_movies"]:
        return tally

    account_name = getattr(account, "name", "?")
    if cfg["movie_accounts"] and account_name not in cfg["movie_accounts"]:
        return tally
    acct_type = getattr(account, "account_type", None)
    if acct_type is not None and acct_type != "XC":
        return tally

    # Not a gate any more: the poster and plot tiers need no stored detail, so
    # an empty map still leaves plenty to match on.
    detail_map = _movie_detail_map(account, batch)

    idx = _get_movie_indexes()
    canon = _canonical_map({t for t, _ in detail_map.values()})

    from apps.vod.models import M3UMovieRelation, Movie
    tagged = _tagged_relation_ids(
        M3UMovieRelation, Movie, "movie", account, "stream_id",
        [e.get("stream_id") for e in batch
         if isinstance(e, dict) and e.get("stream_id") is not None])

    decisions = []
    for entry in batch:
        if not isinstance(entry, dict):
            continue
        if not category_enabled(entry, categories, relations):
            tally["disabled_category"] = tally.get("disabled_category", 0) + 1
            continue
        stream_id = entry.get("stream_id")
        if language_blocks(category_language_of(entry, categories, relations),
                           str(stream_id) in tagged):
            tally[TAGGED_LANGUAGE] = tally.get(TAGGED_LANGUAGE, 0) + 1
            continue
        action, tmdb_id, tier, _ = decide_movie(
            entry, account_name, stream_id, detail_map, canon, idx, cfg
        )
        tally[action] = tally.get(action, 0) + 1
        if action == INJECT:
            # Movies read `tmdb_id` first; see the note above.
            entry["tmdb_id"] = tmdb_id
        if action in (INJECT, DRY_RUN, VARIANT, DENIED):
            decisions.append(Decision(entry, stream_id, action, tmdb_id, tier, None))

    # Poster/plot matches resolve against the tagged index, so their canonical
    # is not in the detail-derived map; fetch anything still missing.
    extra = {d.tmdb_id for d in decisions if d.tmdb_id and d.tmdb_id not in canon}
    if extra:
        canon.update(_canonical_map(extra))

    # Current movie for every decided relation, not just the ones with stored
    # detail -- poster/plot matches need it too, to tell a move from a re-derive.
    current = _movie_relation_current(account, [d.external_id for d in decisions])

    audit = []
    for entry, stream_id, action, tmdb_id, tier, _key in decisions:
        previous = current.get(str(stream_id))
        if not is_new_merge(action, tmdb_id, canon, previous):
            tally["unchanged"] = tally.get("unchanged", 0) + 1
            continue
        target = canon.get(tmdb_id) or {}
        audit.append({
            "ts": time.time(),
            "action": action,
            "tier": tier,
            "kind": "movie",
            "account": account_name,
            "stream_id": str(stream_id) if stream_id is not None else None,
            "name": entry.get("name"),
            "tmdb_id": tmdb_id,
            "previous_movie_id": previous,
            "canonical_id": target.get("id"),
            "canonical_uuid": str(target["uuid"]) if target.get("uuid") else None,
            # No existing row with this tmdb: the scan will create a newly
            # tagged Movie rather than folding into one. A new Dispatcharr id
            # for that title, which downstream tools will see as a new item.
            "creates_new_row": not bool(target),
        })
        logger.info(
            "[VOD-MERGE] movie %s (%s): %r (%s:%s) -> tmdb=%s %s",
            action, tier, entry.get("name"), account_name, stream_id, tmdb_id,
            ("merge into movie %s" % target.get("id")) if target else "NEW tagged row",
        )

    _append_log(audit)
    return tally


def patched_process_movie_batch(account, batch, categories, relations,
                                scan_start_time=None, *args, **kwargs):
    """Wrapper: inject before the original computes the merge key.

    Signature-agnostic for the same reasons as the series wrapper above.
    """
    _log_pid_once("movie-batch wrapper active")
    _note_unexpected_args("process_movie_batch", args, kwargs)
    try:
        if is_enabled():
            tally = inject_movie_batch(account, batch, categories, relations)
            if tally.get(INJECT) or tally.get(DRY_RUN):
                logger.info(
                    "[VOD-MERGE] movie batch for %r: %s",
                    getattr(account, "name", "?"),
                    ", ".join(f"{k}={v}" for k, v in sorted(tally.items())),
                )
    except Exception:
        logger.exception("[VOD-MERGE] movie injection failed; continuing unpatched")

    return _orig_process_movie_batch(
        account, batch, categories, relations, scan_start_time, *args, **kwargs
    )


# --------------------------------------------------------------------------- #
# Enrichment, step 1: the wanted set
# --------------------------------------------------------------------------- #
# vod_preferences ranks a movie's candidate relations against each other, so it
# needs measured video and audio for EVERY relation of a title, not one. Nothing
# in Dispatcharr produces that: the XC detail endpoint refreshes a single
# relation per movie (the highest-priority account's), which is a structural cap
# rather than a configuration one.
#
# Enriching every movie in the catalog is not the goal and never was -- the useful set is
# the few thousand titles actually synced to a library, and only the generator
# knows which those are. It publishes them as a file; we read it. Demand is the
# one thing it holds that we cannot query.
#
# FAIL OPEN ON ENRICHMENT, FAIL CLOSED ON SCOPE. A fault in the enrichment costs
# some missing metadata. A fault in the thing that decides HOW MUCH WORK TO DO
# costs thousands of provider calls on a set nobody asked for. So every way the
# file can be untrustworthy -- absent, unreadable, malformed, unknown schema,
# count disagreeing with the array, or simply too old to believe -- collapses to
# doing nothing. It must never widen to "enrich everything".

DEFAULT_WANTED_SET_PATH = ""        # blank = feature off, no default path
DEFAULT_ENRICH_MOVIES = False       # opt-in, like merge_movies
DEFAULT_ENRICH_LIMIT = 25
DEFAULT_ENRICH_DELAY_MS = 500

WANTED_SCHEMA = 1
# Generous on purpose. Too low blocks a weekly sync; too high defeats the check.
# A value that only matters in a failure case is not worth a settings row.
WANTED_MAX_AGE_DAYS = 14
# Only an ERROR is worth retrying -- a provider that answered and had nothing is
# a fact about that stream, not a transient.
ENRICH_ERROR_RETRY_DAYS = 7

ENRICHED = "enriched"


def _parse_iso_z(text):
    """ISO 8601 with a trailing Z, which fromisoformat rejects before 3.11."""
    from datetime import datetime

    s = str(text or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return None


def validate_wanted_set(doc, now=None, max_age_days=WANTED_MAX_AGE_DAYS):
    """Pure. -> (ok, reason). Every failure means DO NOTHING, never 'do all'."""
    from datetime import timedelta

    if not isinstance(doc, dict):
        return False, "not a JSON object"
    if doc.get("schema") != WANTED_SCHEMA:
        return False, "unsupported schema %r (expected %r)" % (
            doc.get("schema"), WANTED_SCHEMA)
    ids = doc.get("tmdb_ids")
    if not isinstance(ids, list):
        return False, "tmdb_ids missing or not a list"
    unid = doc.get("unidentified") or []
    if not isinstance(unid, list):
        return False, "unidentified present but not a list"
    count = doc.get("count")
    # Their writer runs at the end of a sync that can abort part-way, so a count
    # disagreeing with the array is the cheapest possible corruption signal.
    if count != len(ids):
        return False, "count=%r disagrees with len(tmdb_ids)=%d" % (count, len(ids))
    stamped = _parse_iso_z(doc.get("generated_at"))
    if stamped is None:
        return False, "generated_at missing or unparseable"
    if now is not None and max_age_days:
        age = now - stamped
        if age > timedelta(days=max_age_days):
            # NB a stale file can mean "their provider was flaky", not only
            # "the generator stopped" -- they publish nothing on a partial
            # fetch rather than publishing a subset. Either way we decline.
            return False, "generated_at is %d days old (limit %d)" % (
                age.days, max_age_days)
    if not ids and not unid:
        return False, "wanted set is empty"
    return True, None


def read_wanted_set(path, now=None):
    """-> (doc|None, status, detail). Status separates the two cases that must
    NOT look alike: absent is NORMAL (pre-first-sync, or a wiped mount) and logs
    INFO; unreadable is a MISCONFIGURATION and logs WARNING. Collapsing them
    would let a permissions mistake silently disable the whole feature."""
    import json

    if not path:
        return None, "disabled", "no wanted-set path configured"
    if not os.path.exists(path):
        return None, "absent", path
    try:
        with open(path, encoding="utf-8") as fh:
            raw = fh.read()
    except Exception as exc:
        return None, "unreadable", "%s: %s" % (type(exc).__name__, exc)
    try:
        doc = json.loads(raw)
    except Exception as exc:
        return None, "malformed", str(exc)
    ok, reason = validate_wanted_set(doc, now=now)
    if not ok:
        return None, "invalid", reason
    return doc, "ok", None


def resolve_unidentified(entry, lookup_by_id, lookup_by_name):
    """Pure given the two lookups. -> (movie_id|None, how, skip_reason).

    Strict order, because these are not interchangeable:
      1. stream_id -- authoritative while the row exists
      2. name      -- ONLY on a unique match; ambiguity is skipped, never guessed
      3. resolved_tmdb_id -- never alone. It comes from an unverified
         first-result lookup, so it may only CORROBORATE a match something else
         already made. Disagreement means trust neither.
    """
    sid = entry.get("stream_id")
    name = entry.get("name")
    rid = entry.get("resolved_tmdb_id")

    if sid is not None:
        row = lookup_by_id(sid)
        if row is not None:
            return row[0], "stream_id", None

    if name:
        hits = lookup_by_name(name)
        if len(hits) == 1:
            mid, tmdb = hits[0]
            if rid and tmdb and str(tmdb) != str(rid):
                return None, None, "name and resolved_tmdb_id disagree"
            return mid, "name", None
        if len(hits) > 1:
            return None, None, "name matches %d rows (ambiguous)" % len(hits)

    return None, None, "stream_id dead and no unique name match"


def wanted_movie_ids(doc):
    """-> (set of Movie.id, stats dict). DB-backed wrapper around the above."""
    from apps.vod.models import Movie

    ids = [str(t) for t in (doc.get("tmdb_ids") or [])]
    unid = doc.get("unidentified") or []

    found = {}
    # Every row per tmdb, not one: from 0.33.0 a title can have a row per
    # language, and each holds its own copies, all of which need measuring.
    by_tmdb = {}
    for tmdb, mid in Movie.objects.filter(tmdb_id__in=ids).values_list("tmdb_id", "id"):
        by_tmdb.setdefault(str(tmdb), []).append(mid)
    for t in ids:
        for mid in by_tmdb.get(t, ()):
            found[mid] = "tmdb_id"

    def lookup_by_id(sid):
        row = Movie.objects.filter(id=sid).values_list("id", "tmdb_id").first()
        return row

    def lookup_by_name(name):
        return list(
            Movie.objects.filter(name=name).values_list("id", "tmdb_id")[:3])

    stats = {"tmdb_total": len(ids), "tmdb_resolved": len(by_tmdb),
             "unid_total": len(unid), "unid_resolved": 0, "skipped": []}
    for e in unid:
        mid, how, why = resolve_unidentified(e, lookup_by_id, lookup_by_name)
        if mid is None:
            stats["skipped"].append("%s: %s" % (e.get("stream_id"), why))
            continue
        found.setdefault(mid, how)
        stats["unid_resolved"] += 1
    return set(found), stats


# --------------------------------------------------------------------------- #
# Enrichment, step 2: harvest what the providers already know
# --------------------------------------------------------------------------- #
# Our sweep calls `get_vod_info` PER RELATION, straight at the provider, so it
# is not subject to the one-relation-per-movie cap the XC endpoint imposes. That
# asymmetry is the whole reason this belongs here rather than in the generator.
#
# Cheap -- a light API call, typically well under a second -- and its real job is
# to SHRINK the expensive ffprobe pass precisely rather than leaving it guessed.
#
# We stamp an ATTEMPT, not a success. Skipping on "has usable data" would
# re-ask, every single run, for exactly the relations whose providers never
# answer -- and those are the ones a later probe pass pays the most for.

def relation_has_essentials(props):
    """Measured video dimensions AND an audio block. "Essential" here means
    resolution plus audio codec; a Dolby Vision record is explicitly not
    required, since no provider payload has ever carried one."""
    d = (props or {}).get("detailed_info") or {}
    if not isinstance(d, dict):
        return False
    v = d.get("video")
    return bool(isinstance(v, dict) and v.get("width") and d.get("audio"))


# A failure a tripped breaker discarded is not recorded as an error -- the
# provider, not the stream, was the likely problem -- but it cannot be left
# unmarked either. Candidates are walked in a fixed order, so an unmarked copy
# is first again next run; if it fails again (a stream that hangs, say), the
# breaker trips again at the same place and that provider's backlog never
# moves. Learned the hard way: a few copies that timed out at the front of one
# provider's queue stopped its measuring on every run.
#
# So it is marked HELD: still due, but tried after everything else. An outage
# still costs nothing -- a held copy is retried next run -- and a few bad
# streams can no longer block the copies behind them. A copy held HOLD_LIMIT
# runs in a row is a stream problem after all and gets an ordinary error mark,
# with the normal retry window. Shared by lookups and measuring.
HELD = "held"
HOLD_LIMIT = 3


def is_held(mark):
    """Pure. Is this lookup/probe mark a held failure?"""
    return isinstance(mark, dict) and mark.get("got") == HELD


def held_mark(previous, now_iso, why=None, strike=False):
    """Pure. The mark for a failure a tripped breaker discarded, given the
    copy's previous mark of the same kind.

    `strike` (measuring only): a copy held HOLD_LIMIT runs in a row kept
    failing while it sat at the front of the queue, run after run -- in
    practice a stream that hangs while its provider serves everything else.
    So the error it ends with is also a first strike against the stream: its
    next failure of any kind makes it dead (see `blames_stream`). An outage
    rarely gets one copy that far, since the front of the queue changes every
    run, and a copy that works on its retry is simply measured.
    """
    holds = 1
    if is_held(previous):
        try:
            holds = int(previous.get("holds") or 0) + 1
        except (TypeError, ValueError):
            holds = 1
    mark = {"at": now_iso, "got": "error" if holds >= HOLD_LIMIT else HELD,
            "holds": holds}
    if why:
        mark["why"] = why
    if strike and holds >= HOLD_LIMIT:
        mark.update(bad_stream=True, strikes=1)
    return mark


def own_mark(rel, kind):
    """A relation's own `kind` mark ("enrich" or "probe"), or None."""
    own = (getattr(rel, "custom_properties", None) or {}).get(OWN_PROPS_KEY)
    return own.get(kind) if isinstance(own, dict) else None


def held_last(groups, held):
    """Pure. `(movie_id, [relations])` groups with every held relation moved
    behind all the others; order is kept within each part. `held(rel)` -> bool.
    """
    first, last = [], []
    for mid, rels in groups:
        fresh = [r for r in rels if not held(r)]
        stuck = [r for r in rels if held(r)]
        if fresh:
            first.append((mid, fresh))
        if stuck:
            last.append((mid, stuck))
    return first + last


def decide_enrich(props, now_iso, retry_days=ENRICH_ERROR_RETRY_DAYS):
    """Pure. -> (should_fetch, reason)."""
    if relation_has_essentials(props):
        return False, "has essentials"
    own = ((props or {}).get(OWN_PROPS_KEY) or {})
    mark = own.get("enrich") if isinstance(own, dict) else None
    if not isinstance(mark, dict):
        return True, "never attempted"
    if is_held(mark):
        return True, "held after a breaker trip -- tried after the rest"
    got = mark.get("got")
    if got != "error":
        # The provider answered and this is what it has. Asking again is how a
        # permanent gap turns into a nightly cost.
        return False, "attempted, provider had nothing more (%s)" % got
    when = _parse_iso_z(mark.get("at"))
    if when is None:
        return True, "previous error, unreadable timestamp"
    from datetime import timedelta
    now = _parse_iso_z(now_iso)
    if now is not None and (now - when) < timedelta(days=retry_days):
        return False, "previous error, still inside retry window"
    return True, "previous error, retry window elapsed"


def enrich_candidates(movie_ids):
    """Relations of wanted movies, GROUPED BY MOVIE. Not account-scoped: the
    point is every candidate of a wanted title, whoever carries it.

    Deliberately not newest-relation-first, unlike the detail sweep. Providers
    cluster in id ranges -- overwhelmingly so for one that has been wholesale
    recreated -- so `-id` walks a single provider's copies across every movie
    before reaching the next provider's. Measured on a real wanted set: the
    first several batches all went to one provider.

    That ordering leaves EVERY movie partially covered for as long as the
    backlog lasts, which is the worst possible state for ranking. A candidate
    with no audio data scores zero, so a half-enriched comparison set can rank
    an enriched stereo track above an unmeasured surround one. Completing
    movies one at a time keeps coverage uniform across whatever has been done.
    """
    from apps.vod.models import M3UMovieRelation

    return (M3UMovieRelation.objects
            .filter(movie_id__in=list(movie_ids))
            .select_related("m3u_account", "movie")
            .order_by("movie_id", "id"))


def take_whole_movies(groups, limit, allow_oversized=True):
    """Pick whole movies up to `limit` relations. Pure.

    `groups` is an ordered sequence of `(movie_id, [items])`. A movie is not
    split across runs, for the coverage reason above.

    `allow_oversized` decides what happens when a SINGLE movie exceeds the
    limit on its own, and the right answer differs by how expensive the work
    is:

    * True (detail lookups) -- take it whole. The calls are light, and the
      alternative is that a title with more copies than the batch size never
      gets enriched at all, which are exactly the titles ranking matters most
      for.

    * False (stream measurement) -- truncate it to the limit and resume next
      run. Here the limit is a SAFETY ceiling, not a target: every item costs a
      provider connection slot for seconds, so honoring the coverage
      preference would mean a setting that says three quietly doing several
      times that. In practice that was over a minute of continuous
      connections on a provider that allows one, and it timed out the
      request that started it.

      Only the FIRST movie of a run can ever be split, and ordering is stable,
      so at most ONE title is partially covered at any moment and it is the
      first thing resumed. That is a far smaller version of the problem than
      the one whole-movie batching exists to prevent.
    """
    chosen = []
    for _mid, items in groups:
        if limit and not allow_oversized:
            # Hard ceiling: fill the budget exactly, splitting whichever title
            # straddles the boundary. Stopping short to avoid a split would
            # waste the run for nothing -- exactly one title ends up partial
            # either way, and it is the first thing the next run resumes.
            room = limit - len(chosen)
            if room <= 0:
                break
            chosen.extend(items[:room])
            continue
        if limit and chosen and len(chosen) + len(items) > limit:
            break
        chosen.extend(items)
        if limit and len(chosen) >= limit:
            break
    return chosen


def enrich_status(cfg=None):
    """Read-only preview. Makes NO provider calls -- safe to run any time, and
    the thing to look at before pointing this at a real wanted set."""
    from django.utils import timezone

    cfg = cfg or _load_config(force=True)
    out = {"enrich_movies": cfg["enrich_movies"],
           "path": cfg["wanted_set_path"] or "<unset>",
           # Measuring runs in the background, so this is where its result shows.
           "last_enrich_run": read_run_status()}
    doc, status, detail = read_wanted_set(cfg["wanted_set_path"],
                                          now=timezone.now())
    out["file_status"] = status
    out["file_detail"] = detail
    if doc is None:
        return out

    out["generated_at"] = doc.get("generated_at")
    ids, stats = wanted_movie_ids(doc)
    out.update(stats)
    out["movies"] = len(ids)

    now_iso = timezone.now().isoformat()
    have = attempted = 0
    per_account = {}
    yields = {}
    ids_by_name = {}
    for rel in enrich_candidates(ids).iterator(chunk_size=500):
        props = rel.custom_properties or {}
        name = rel.m3u_account.name
        ids_by_name[name] = rel.m3u_account_id
        tally_lookup_yield(yields, rel.m3u_account_id, props)
        slot = per_account.setdefault(name, {"relations": 0, "need": 0,
                                             "measure": 0, "dv": 0})
        slot["relations"] += 1
        if relation_has_essentials(props):
            have += 1
            if (cfg["probe_movies"] and cfg["probe_4k_dv"]
                    and decide_dv_check(props, now_iso)[0]):
                slot["dv"] += 1
            continue
        # The same decisions a run makes, so this is its backlog exactly
        # rather than an estimate of it.
        if decide_probe(props, now_iso)[0]:
            slot["measure"] += 1
        elif is_dead(own_mark(rel, "probe")):
            # Listed by the provider, but it cannot serve it: not backlog.
            slot["dead"] = slot.get("dead", 0) + 1
        should, _ = decide_enrich(props, now_iso)
        if should:
            slot["need"] += 1
        else:
            attempted += 1

    # The next run will mark lookups as done for accounts that never describe
    # their copies, sending them straight to measuring -- so say so now rather
    # than report a lookup backlog that is not going to happen.
    silent = non_describing(yields)
    for name, slot in per_account.items():
        answered, full = yields.get(ids_by_name.get(name), (0, 0))
        slot["answered"], slot["full"] = answered, full
        if ids_by_name.get(name) in silent:
            slot["measure"] += slot["need"]
            slot["need"] = 0
            slot["not_describing"] = True
    todo = sum(v["need"] for v in per_account.values())
    measure = sum(v["measure"] for v in per_account.values())
    dv_checks = sum(v["dv"] for v in per_account.values())
    out.update({"relations": sum(v["relations"] for v in per_account.values()),
                "have_essentials": have,
                "need_fetch": todo, "already_attempted": attempted,
                "need_measure": measure,
                "per_account": per_account,
                "not_describing": sorted(n for n, v in per_account.items()
                                         if v.get("not_describing")),
                "runs_at_current_limit": (
                    0 if not cfg["enrich_limit"]
                    else -(-todo // cfg["enrich_limit"])),
                "need_dv_check": dv_checks,
                "measure_runs_at_current_limit": (
                    0 if not cfg["probe_limit"]
                    else -(-(measure + dv_checks) // cfg["probe_limit"])),
                # Disclosure, not a guard: a big wanted set is legitimate, but
                # how many nights it takes should never be a surprise.
                "nights": estimate_nights(per_account, cfg,
                                          ahead=_episode_load(cfg))})
    return out


# A provider that is not answering at all is one fact about the PROVIDER, not
# N facts about N copies. Asking anyway costs a doomed request per copy, and --
# the part that matters -- each failure is recorded against its copy with a
# week-long retry, so one outage night would park a whole provider's backlog
# for a week. Two defenses, as on the measuring side: a pre-flight that skips a
# provider whose panel does not answer, and a breaker for one that stops
# answering part-way, whose held failures are then discarded.
LOOKUP_BREAKER = 3
PREFLIGHT_ATTEMPTS = 2


def panel_answers(client, attempts=PREFLIGHT_ATTEMPTS):
    """-> (answered, last_error). Pure apart from the client: one cheap
    authentication call, retried, so a single dropped packet is not an outage."""
    last = None
    for _ in range(max(1, int(attempts))):
        try:
            client.authenticate()
            return True, None
        except Exception as exc:
            last = exc
    return False, last


def _account_panel_answers(account):
    """Pre-flight for a provider the caller has no client for yet.

    FAILS OPEN on anything that is not a clear answer from the provider --
    unable to load the client, unable to build one. Wrongly skipping a healthy
    provider costs it a night; the per-request handling copes with the rest.
    """
    try:
        from core.xtream_codes import Client as XtreamCodesClient
        client = XtreamCodesClient(
            server_url=account.server_url, username=account.username,
            password=account.password,
            user_agent=account.get_user_agent_string())
    except Exception:
        return True
    try:
        with client:
            ok, why = panel_answers(client)
    except Exception:
        return True
    if not ok:
        logger.warning("[VOD-MERGE] %r is not answering (%s) -- skipping it "
                       "for this batch", getattr(account, "name", account), why)
    return ok


# Lookups to see from an account before concluding it never describes its
# copies. Big enough that an account describing even a few percent will have
# shown it; small next to a real wanted set, so the saving arrives early.
LEARN_AFTER = 50


def tally_lookup_yield(yields, account_id, props):
    """Pure. Count one copy's answered lookup into {account: [answered, full]}.
    Only real answers count; an error or a skip says nothing about the account."""
    own = (props or {}).get(OWN_PROPS_KEY)
    mark = own.get("enrich") if isinstance(own, dict) else None
    got = mark.get("got") if isinstance(mark, dict) else None
    if got not in ("full", "partial", "none"):
        return yields
    slot = yields.setdefault(account_id, [0, 0])
    slot[0] += 1
    if got == "full":
        slot[1] += 1
    return yields


def non_describing(yields, threshold=LEARN_AFTER):
    """Pure. Accounts with at least `threshold` answered lookups, none of which
    returned video and audio."""
    return {aid for aid, (answered, full) in yields.items()
            if answered >= threshold and full == 0}


def mark_lookup_skipped(rels, now_iso):
    """Record a lookup as done -- 'skipped' -- without making it. -> count.

    Same key and shape as a real attempt, so every rule downstream treats the
    copy exactly as if its provider had answered with nothing: never looked up
    again, and eligible for measuring.
    """
    for rel in rels:
        props = rel.custom_properties or {}
        _stamp_own(props, enrich={"at": now_iso, "got": "skipped"})
        rel.custom_properties = props
    if rels:
        from apps.vod.models import M3UMovieRelation
        M3UMovieRelation.objects.bulk_update(rels, ["custom_properties"],
                                             batch_size=500)
    return len(rels)


def down_account_ids(groups):
    """Ids of the accounts in `groups` whose panel does not answer. Each
    account is asked once."""
    return busy_account_ids(
        groups, lambda acc: acc if _account_panel_answers(acc) else None)


def account_names(groups, account_ids):
    """Pure. Sorted names of the given accounts, as they appear in `groups`."""
    return sorted({r.m3u_account.name for _m, rels in groups for r in rels
                   if r.m3u_account_id in account_ids})


def enrich_movies_impl(limit=None, delay=None, heartbeat=None, skip_accounts=None):
    """Fetch provider detail for every relation of every wanted movie.

    `heartbeat` works as in `probe_movies_impl`: checked before every lookup,
    and the run stops if it returns False.

    Writes `detailed_info` -- the same key core writes and vod_preferences
    reads -- but never core's `detailed_fetched` or `last_advanced_refresh`.
    Those two remain the only record that a CLIENT asked for a movie, and a
    sweep must not write the field it reads.
    """
    from django.utils import timezone
    from core.xtream_codes import Client as XtreamCodesClient

    cfg = _load_config(force=True)
    limit = cfg["enrich_limit"] if limit is None else limit
    delay = (cfg["enrich_delay_ms"] if delay is None else delay) / 1000.0

    stats = {"fetched": 0, "got_essentials": 0, "empty": 0, "errors": 0,
             "skipped": 0, "remaining": 0, "down": [], "broken": []}
    if not cfg["enrich_movies"]:
        stats["aborted"] = "enrichment is off"
        return stats

    doc, status, detail = read_wanted_set(cfg["wanted_set_path"],
                                          now=timezone.now())
    if doc is None:
        # Fail CLOSED on scope. Never widen to "everything".
        stats["aborted"] = "wanted set %s (%s)" % (status, detail)
        if status in ("unreadable", "malformed", "invalid"):
            logger.warning("[VOD-MERGE] enrichment declined -- wanted set %s: %s",
                           status, detail)
        else:
            logger.info("[VOD-MERGE] enrichment skipped -- wanted set %s: %s",
                        status, detail)
        return stats

    movie_ids, resolve_stats = wanted_movie_ids(doc)
    stats["wanted_movies"] = len(movie_ids)
    stats.update({k: v for k, v in resolve_stats.items() if k != "skipped"})

    now_iso = timezone.now().isoformat()
    # Collect first, then take WHOLE movies, so a bounded run never leaves a
    # title half-measured. The scan is cheap next to the provider calls.
    per_movie = []
    yields = {}
    for rel in enrich_candidates(movie_ids).iterator(chunk_size=500):
        props = rel.custom_properties or {}
        tally_lookup_yield(yields, rel.m3u_account_id, props)
        should, _why = decide_enrich(props, now_iso)
        if not should:
            stats["skipped"] += 1
            continue
        if per_movie and per_movie[-1][0] == rel.movie_id:
            per_movie[-1][1].append(rel)
        else:
            per_movie.append((rel.movie_id, [rel]))

    # An account whose lookups have NEVER returned video and audio, over a
    # meaningful sample, is not asked again: its remaining copies are marked
    # as looked up -- without a request -- and go straight to measuring. A
    # rule learned from what each account actually returns, so it names no
    # provider and adapts to anyone's mix; an account that describes even some
    # copies never qualifies.
    silent = non_describing(yields)
    if silent:
        marked = [r for _m, rels in per_movie for r in rels
                  if r.m3u_account_id in silent]
        stats["lookup_skipped"] = mark_lookup_skipped(marked, now_iso)
        stats["not_describing"] = account_names(per_movie, silent)
        per_movie = without_accounts(per_movie, silent)

    # Copies a tripped breaker held go last, so they cannot block the rest.
    per_movie = held_last(per_movie, lambda r: is_held(own_mark(r, "enrich")))
    # Providers that stopped answering earlier tonight are not asked again.
    per_movie = without_accounts(per_movie, set(skip_accounts or ()))
    # And one that is not answering NOW is left out BEFORE the batch is chosen
    # -- otherwise its copies can fill the batch and the healthy providers get
    # nothing. Nothing is recorded against its copies; they were not tried,
    # and the next batch checks again.
    down_ids = down_account_ids(per_movie)
    if down_ids:
        stats["down"] = account_names(per_movie, down_ids)
    per_movie = without_accounts(per_movie, down_ids)
    by_account = {}
    chosen = take_whole_movies(per_movie, limit)
    stats["movies_this_run"] = len({r.movie_id for r in chosen})
    for rel in chosen:
        by_account.setdefault(rel.m3u_account_id, []).append(rel)

    per_account = {}
    consecutive = {}
    deferred_errors = {}
    for rels in by_account.values():
        if stats.get("stopped"):
            break
        account = rels[0].m3u_account
        name = account.name
        slot = per_account.setdefault(
            name, {"fetched": 0, "essentials": 0, "empty": 0, "errors": 0})
        try:
            client = XtreamCodesClient(
                server_url=account.server_url,
                username=account.username,
                password=account.password,
                user_agent=account.get_user_agent_string(),
            )
        except Exception:
            logger.exception("[VOD-MERGE] could not build client for %r", name)
            stats["errors"] += len(rels)
            slot["errors"] += len(rels)
            continue

        with client:
            for rel in rels:
                if heartbeat is not None and not heartbeat():
                    stats["stopped"] = _stop_reason(heartbeat)
                    logger.info("[VOD-MERGE] enrichment stopped early -- %s",
                                stats["stopped"])
                    break
                props = rel.custom_properties or {}
                outcome = "none"
                try:
                    payload = client.get_vod_info(rel.stream_id)
                except Exception as exc:
                    stats["errors"] += 1
                    slot["errors"] += 1
                    outcome = "error"
                    logger.warning("[VOD-MERGE] enrich fetch failed %r rel=%s: %s",
                                   name, rel.id, exc)
                    payload = None
                    consecutive[name] = consecutive.get(name, 0) + 1
                    # Held, not stamped: only once the run is over do we know
                    # whether this was the stream or the whole provider.
                    deferred_errors.setdefault(name, []).append(rel)
                    if consecutive[name] >= LOOKUP_BREAKER:
                        stats["broken"].append(name)
                        stats.setdefault("broken_ids", []).append(rel.m3u_account_id)
                        logger.warning(
                            "[VOD-MERGE] lookup breaker tripped for %r after %d "
                            "consecutive failures -- stopping it and holding its "
                            "failed copies for the back of the queue",
                            name, consecutive[name])
                        break
                    if delay:
                        time.sleep(delay)
                    continue
                consecutive[name] = 0

                if payload is not None:
                    info = (payload or {}).get("info")
                    if isinstance(info, list):
                        info = info[0] if info and isinstance(info[0], dict) else {}
                    if isinstance(info, dict) and info:
                        cleaned = _clean_props(info)
                        if cleaned:
                            # Our own write is a WHOLE REPLACE of detailed_info,
                            # exactly like core's -- so it can drop a tmdb_id the
                            # detail sweep captured, which is the merge plugin's
                            # strongest movie signal. `preserve_detail` guards
                            # core's refresh and does not reach this path, so the
                            # same rule is applied here directly: a value the
                            # provider actually sent always wins, and this only
                            # ever refills a hole the new payload left.
                            previous = props.get("detailed_info")
                            if isinstance(previous, dict) and previous:
                                cleaned, refilled = restore_essential(previous, cleaned)
                                if refilled:
                                    logger.info(
                                        "[VOD-MERGE] enrichment preserved %s on "
                                        "rel=%s", refilled, rel.id)
                            props["detailed_info"] = cleaned
                        stats["fetched"] += 1
                        slot["fetched"] += 1
                        if relation_has_essentials(props):
                            stats["got_essentials"] += 1
                            slot["essentials"] += 1
                            outcome = "full"
                        else:
                            outcome = "partial"
                    else:
                        stats["empty"] += 1
                        slot["empty"] += 1
                        outcome = "none"

                _stamp_own(props, enrich={"at": now_iso, "got": outcome})
                rel.custom_properties = props
                try:
                    rel.save(update_fields=["custom_properties"])
                except Exception:
                    logger.exception(
                        "[VOD-MERGE] could not store enrichment for rel=%s", rel.id)
                if delay:
                    time.sleep(delay)

    for rel in errors_to_stamp(deferred_errors, stats["broken"]):
        props = rel.custom_properties or {}
        _stamp_own(props, enrich={"at": now_iso, "got": "error"})
        rel.custom_properties = props
        try:
            rel.save(update_fields=["custom_properties"])
        except Exception:
            logger.exception(
                "[VOD-MERGE] could not store enrichment error for rel=%s", rel.id)
    for rel in held_after_trip(deferred_errors, stats["broken"]):
        props = rel.custom_properties or {}
        _stamp_own(props, enrich=held_mark(own_mark(rel, "enrich"), now_iso))
        rel.custom_properties = props
        stats["held"] = stats.get("held", 0) + 1
        try:
            rel.save(update_fields=["custom_properties"])
        except Exception:
            logger.exception(
                "[VOD-MERGE] could not store held lookup for rel=%s", rel.id)

    remaining = 0
    for rel in enrich_candidates(movie_ids).iterator(chunk_size=500):
        should, _why = decide_enrich(rel.custom_properties or {}, now_iso)
        if should:
            remaining += 1
    stats["remaining"] = remaining
    stats["per_account"] = per_account
    logger.info("[VOD-MERGE] movie enrichment: %s", stats)
    return stats


# --------------------------------------------------------------------------- #
# Enrichment, step 3: measure what no provider will tell us
# --------------------------------------------------------------------------- #
# Step 2 harvests what providers already know. On a real library that is a
# minority of copies, because many providers return a detail payload with no
# video or audio block at all, consistently, with no errors. The gap is
# structural, not operational, so no amount of re-asking closes it.
#
# The only remaining source is the stream itself. A live spike confirmed this
# works and, more importantly, yields something the API never does: the DOVI
# configuration record that identifies Dolby Vision without a fallback layer.
# That field has not been seen in a single provider payload, and appeared in
# the very first probe. Avoid-DV goes from unreachable to measurable.
#
# THE COST IS A DIFFERENT CLASS AND THE DESIGN IS SHAPED AROUND IT. A detail
# call is one request, kilobytes, milliseconds. A probe opens the actual media
# and holds a provider CONNECTION SLOT for seconds -- the same scarce resource
# playback competes for. So: bounded reads, a delay between probes, a hard
# per-run cap, and a circuit breaker that treats repeated failure as a fact
# about the provider rather than about each stream.

DEFAULT_PROBE_MOVIES = False
DEFAULT_PROBE_LIMIT = 3             # deliberately tiny; this is not a sweep yet
DEFAULT_PROBE_DELAY_MS = 2000
# On by default because it only ever applies once measuring itself is on,
# and it is the only way to learn DV status for a copy a provider described.
DEFAULT_PROBE_4K_DV = True

PROBE_KEY = "ffprobe_info"
PROBE_TIMEOUT_S = 30
# Consecutive failures against ONE account before we stop blaming the streams.
PROBE_BREAKER = 3
PROBE_ERROR_RETRY_DAYS = 7
PROBED = "probed"
TIER_PROBE = "probe"


def parse_ffprobe(payload):
    """Pure. ffprobe JSON -> the shape providers use, so existing readers work.

    Takes the first video and first audio stream verbatim rather than picking
    fields out: a provider's `detailed_info.video` IS an ffprobe stream object,
    so copying the shape means `side_data_list` and anything else useful comes
    along without being enumerated here.
    """
    if not isinstance(payload, dict):
        return {}
    out = {}
    for stream in payload.get("streams") or []:
        if not isinstance(stream, dict):
            continue
        kind = stream.get("codec_type")
        if kind == "video" and "video" not in out:
            out["video"] = stream
        elif kind == "audio" and "audio" not in out:
            out["audio"] = stream
    fmt = payload.get("format")
    if isinstance(fmt, dict):
        if fmt.get("duration"):
            out["duration_secs"] = fmt.get("duration")
        if fmt.get("bit_rate"):
            out["bitrate"] = fmt.get("bit_rate")
    return out


def classify_probe(returncode, parsed):
    """Pure. -> 'full' | 'none' | 'error'.

    The distinction that matters: 'none' means ffprobe RAN and the stream has
    nothing useful, which is permanent for that stream. 'error' means we never
    got an answer, which may be transient and is the only outcome worth
    retrying.
    """
    if returncode != 0 or not parsed:
        return "error"
    video = parsed.get("video") or {}
    if video.get("width") and parsed.get("audio"):
        return "full"
    # A video stream with no dimensions is not a property of the media -- every
    # real one has them. It is the signature of a read that was cut short, and
    # on a provider capped at one connection that happens whenever a probe
    # collides with playback. Calling it "none" would record a transient
    # collision as a permanent fact and never look again, so it is retryable.
    # Presence of the key, not truthiness of its contents: an empty block is
    # just as suspicious, and keying on contents would make this depend on how
    # `parse_ffprobe` happens to represent a stream it could not read.
    if "video" in parsed and not video.get("width"):
        return "error"
    return "none"


def decide_probe(props, now_iso, retry_days=PROBE_ERROR_RETRY_DAYS):
    """Pure. -> (should_probe, reason). Same attempt-not-success rule as step 2,
    and it matters more here: a probe costs a connection slot, so re-asking for
    the streams that never answer is the most expensive possible mistake."""
    if relation_has_essentials(props):
        return False, "already has video and audio"
    own = ((props or {}).get(OWN_PROPS_KEY) or {})
    if not isinstance(own, dict):
        own = {}
    # Measure only what the provider lookup could not fill. The lookup is a
    # light request; a measurement holds the connection for seconds. Spending
    # one on a copy whose provider would have described it for free is the
    # waste this whole ordering exists to avoid. Any attempt counts, including
    # an error -- the lookup has its own retry, and a provider whose detail
    # endpoint always fails must still be measurable.
    if not isinstance(own.get("enrich"), dict):
        return False, "provider lookup not tried yet"
    return _probe_mark_decision(own.get("probe"), now_iso, retry_days)


def _probe_mark_decision(mark, now_iso, retry_days):
    """Pure. The retry rule every kind of probe shares: never probed -> yes;
    probed and answered -> never again; errored -> after the retry window."""
    if not isinstance(mark, dict):
        return True, "never probed"
    if is_held(mark):
        return True, "held after a breaker trip -- tried after the rest"
    got = mark.get("got")
    if got != "error":
        return False, "probed, stream had nothing more (%s)" % got
    when = _parse_iso_z(mark.get("at"))
    if when is None:
        return True, "previous error, unreadable timestamp"
    from datetime import timedelta
    if is_dead(mark):
        retry_days = max(retry_days, DEAD_RETRY_DAYS)
    now = _parse_iso_z(now_iso)
    if now is not None and (now - when) < timedelta(days=retry_days):
        return False, "previous error, still inside retry window"
    return True, "previous error, retry window elapsed"


# A copy can have everything ranking needs from its provider and still hide the
# one thing no provider payload carries: the Dolby Vision record. That decides
# whether a DV stream without a fallback layer renders correctly on non-DV
# hardware, and DV lives almost entirely on 4K copies -- so those, and only
# those, are worth a probe even when the provider described them.
#
# The 4K rule mirrors vod_preferences' tiering exactly (the larger dimension
# within 5% of 3840, or a height of at least 2160), so the copies checked here
# are the copies that plugin ranks as 4K. It is a copy, not an import: the two
# plugins never depend on each other.
DV_WIDTH = 3840
DV_HEIGHT = 2160
DIM_TOLERANCE = 0.05


def _is_cover_image(video):
    """An embedded poster rides in the video list too; never treat it as the
    picture. A tall poster can be as large as a 4K frame."""
    disp = video.get("disposition")
    if isinstance(disp, dict) and disp.get("attached_pic"):
        return True
    return str(video.get("codec_name") or "").lower() in ("mjpeg", "png", "bmp")


def is_4k_video(video):
    """Pure. Same threshold vod_preferences uses for its 4K tier."""
    if not isinstance(video, dict) or _is_cover_image(video):
        return False
    try:
        w = int(video.get("width") or 0)
        h = int(video.get("height") or 0)
    except (TypeError, ValueError):
        return False
    return max(w, h) >= DV_WIDTH * (1 - DIM_TOLERANCE) or h >= DV_HEIGHT


def has_dovi(video):
    """Pure. Does a video block carry a Dolby Vision configuration record?"""
    if not isinstance(video, dict):
        return False
    return any(isinstance(sd, dict) and "DOVI" in str(sd.get("side_data_type") or "")
               for sd in (video.get("side_data_list") or []))


def is_dv_no_fallback(video):
    """Pure. Dolby Vision with NO fallback layer (Profile 5): renders with the
    wrong colors on non-DV hardware. Same rule vod_preferences avoids by --
    a base-layer compatibility id of 0, or Profile 5 with the id missing."""
    if not isinstance(video, dict):
        return False
    for sd in video.get("side_data_list") or []:
        if not isinstance(sd, dict) or "DOVI" not in str(sd.get("side_data_type") or ""):
            continue
        compat = sd.get("dv_bl_signal_compatibility_id")
        if compat == 0 or (compat is None and sd.get("dv_profile") == 5):
            return True
    return False


def note_dv(stats, parsed, was_dv_check):
    """Pure. Tally what one answered measurement says about Dolby Vision.

    DV found is counted for EVERY measurement, not just the 4K checks: a copy
    no provider described is measured for its gaps and reveals DV the same way,
    and a count that ignored those would under-report exactly the copies most
    likely to be the problem.
    """
    if was_dv_check:
        stats["dv_checked"] = stats.get("dv_checked", 0) + 1
    video = (parsed or {}).get("video")
    if has_dovi(video):
        stats["dv_found"] = stats.get("dv_found", 0) + 1
        if is_dv_no_fallback(video):
            stats["dv_no_fallback"] = stats.get("dv_no_fallback", 0) + 1
    return stats


def decide_dv_check(props, now_iso, retry_days=PROBE_ERROR_RETRY_DAYS):
    """Pure. -> (should_probe, reason) for a copy the provider DID describe.

    Only 4K copies, only where no side data is known yet, and under the same
    retry rule as every other probe -- a check that answered is never repeated,
    whatever it found.
    """
    if not relation_has_essentials(props):
        return False, "not described by the provider (gap-filling handles it)"
    video = (props.get("detailed_info") or {}).get("video")
    if not is_4k_video(video):
        return False, "not 4K"
    if video.get("side_data_list"):
        return False, "side data already known"
    own = props.get(OWN_PROPS_KEY)
    mark = own.get("probe") if isinstance(own, dict) else None
    return _probe_mark_decision(mark, now_iso, retry_days)


# What a failed measurement is recorded as. ffprobe's own message is never kept
# or logged: it starts with the stream URL, and an XC stream URL carries the
# account's username and password. It is reduced to one of these fixed codes
# (plus an HTTP status number), so nothing secret can leave this function.
_FFPROBE_REASONS = (
    ("connection refused", "connection refused"),
    ("connection reset", "connection reset"),
    ("timed out", "connection timed out"),
    ("failed to resolve", "dns failure"),
    ("name or service not known", "dns failure"),
    ("temporary failure in name resolution", "dns failure"),
    ("invalid data found", "invalid data"),
    ("stream ends prematurely", "ended early"),
    ("end of file", "ended early"),
    ("input/output error", "i/o error"),
)
_HTTP_STATUS_RE = re.compile(r"(?:server returned|http error)\s+([1-5]\d\d|[45]xx)", re.I)


# Failures that are an ANSWER about one stream, from a provider that is plainly
# up and talking: it understood the request and said this stream is no good.
# They must not count toward the provider breaker. Learned the hard way: three
# such streams sitting next to each other in the queue tripped the breaker, the
# breaker (rightly, for an outage) recorded nothing against them, so they stayed
# at the front of the queue -- and every later run hit them first and stopped,
# measuring nothing on that provider ever again.
# 401/403 are deliberately NOT here: they usually mean the account, not the
# stream. Everything unlisted -- refused, reset, timeouts, 5xx, cut-short reads --
# still counts toward the breaker, because it can be the provider.
STREAM_LEVEL_REASONS = frozenset(("http 400", "http 404", "http 410"))


def is_stream_level(why):
    """Pure. Does this failure describe the stream rather than the provider?"""
    return why in STREAM_LEVEL_REASONS


# Once a bad stream, treated as a bad stream. A copy the provider already said
# was bad (400/404/410) that fails AGAIN -- with any error -- is not evidence of
# an outage: the likeliest story by far is the same dead file, now answered
# with a 5xx or a hang instead. Learned the hard way: many copies that
# one provider still listed but could not serve answered 400, then 5xx on their
# weekly retry, and those 5xx counted toward the breaker -- so every run
# stopped that provider after a handful of them, and new copies queued behind
# waited for weeks. A copy with no such history, or that worked last time, is
# judged exactly as before, so a real outage still trips the breaker.
#
# The one exception is a refusal of the ACCOUNT: 401/403. A provider that
# blocks a login, or rate-limits an address, answers every stream that way,
# dead or alive, so it says nothing about the file and must not add a strike.
# It counts toward the breaker instead, as any 401/403 does.
#
# Each repeat is a strike; from DEAD_STRIKES on, the copy is "dead" and waits
# DEAD_RETRY_DAYS rather than the usual week. Never given up on for good --
# providers do occasionally fix a stream -- but a dead copy costs one probe a
# month, not one a week.
DEAD_STRIKES = 2
DEAD_RETRY_DAYS = 30
ACCOUNT_LEVEL_REASONS = frozenset(("http 401", "http 403"))


def was_bad_stream(mark):
    """Pure. Did this copy's last probe end with the provider saying the stream
    itself is bad? Marks before 1.5.11 carry only the reason."""
    return (isinstance(mark, dict) and mark.get("got") == "error"
            and bool(mark.get("bad_stream") or is_stream_level(mark.get("why"))))


def blames_stream(why, previous):
    """Pure. Is this failure the stream's fault: the provider says so now, or
    said so last time and the copy has failed again (other than by refusing
    the account)?"""
    if why in ACCOUNT_LEVEL_REASONS:
        return False
    return is_stream_level(why) or was_bad_stream(previous)


def bad_stream_mark(previous, now_iso, why):
    """Pure. The probe mark for a failure blamed on the stream."""
    strikes = 1
    if was_bad_stream(previous):
        try:
            strikes = int(previous.get("strikes") or 1) + 1
        except (TypeError, ValueError):
            strikes = 2
    return {"at": now_iso, "got": "error", "why": why, "bad_stream": True,
            "strikes": strikes}


def is_dead(mark):
    """Pure. A copy that kept failing after its provider said it was bad."""
    if not isinstance(mark, dict) or mark.get("got") != "error":
        return False
    try:
        return int(mark.get("strikes") or 0) >= DEAD_STRIKES
    except (TypeError, ValueError):
        return False


def ffprobe_failure_reason(stderr_text, returncode, timed_out=False):
    """Pure. A short, credential-free reason for a failed probe."""
    if timed_out:
        return "timeout"
    text = (stderr_text or "").lower()
    m = _HTTP_STATUS_RE.search(text)
    if m:
        return "http " + m.group(1).lower()
    for needle, code in _FFPROBE_REASONS:
        if needle in text:
            return code
    if not text.strip():
        return "exit %s" % (returncode,)
    return "other error"


def run_ffprobe(url, user_agent=None, timeout=PROBE_TIMEOUT_S):
    """Probe one stream. -> (returncode, parsed_or_None, reason_or_None).

    `reason` is a short fixed code (see `ffprobe_failure_reason`) when the
    probe failed, so a breaker trip or a pile of errors can be explained
    without ever logging the URL.

    Reads are bounded on purpose. Without `-probesize`/`-analyzeduration`
    ffprobe will happily pull far more of the file than it needs to describe
    it, and every byte is provider bandwidth on a slot something else wants.
    `-rw_timeout` is in microseconds and stops a stalled connection holding the
    slot until the outer timeout fires.
    """
    import subprocess

    cmd = ["ffprobe", "-v", "error", "-print_format", "json",
           "-show_streams", "-show_format",
           "-probesize", "5M", "-analyzeduration", "5M",
           "-rw_timeout", "15000000"]
    if user_agent:
        cmd += ["-user_agent", user_agent]
    cmd.append(url)
    try:
        done = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        # The exception's text embeds the whole command, URL included.
        logger.warning("[VOD-MERGE] ffprobe could not run: timed out after %ss",
                       timeout)
        return 1, None, "timeout"
    except Exception as exc:
        logger.warning("[VOD-MERGE] ffprobe could not run: %s",
                       type(exc).__name__)
        return 1, None, "could not run"
    if done.returncode != 0:
        return done.returncode, None, ffprobe_failure_reason(
            done.stderr.decode("utf-8", "replace"), done.returncode)
    try:
        import json as _json
        return 0, parse_ffprobe(_json.loads(done.stdout.decode("utf-8", "replace"))), None
    except Exception as exc:
        logger.warning("[VOD-MERGE] ffprobe output unparseable: %s", type(exc).__name__)
        return 1, None, "unparseable output"


def store_probe(props, parsed):
    """Pure-ish: put the measurement where it is durable AND where today's
    readers already look. Returns the mutated props.

    Two places on purpose. `ffprobe_info` is ours, carries provenance, and
    nothing else writes it -- so a provider refresh can never destroy a DOVI
    record, which is the one thing only a probe produces. The mirror into
    `detailed_info` is what makes the data usable with no change to the plugin
    that consumes it, and it only ever FILLS A HOLE: a value a provider
    actually sent always wins, exactly as everywhere else here.
    """
    props[PROBE_KEY] = parsed
    detail = props.get("detailed_info")
    if not isinstance(detail, dict):
        detail = {}
    for key in ("video", "audio"):
        # `{}` is falsy, which is what we want -- an empty block reaches
        # storage looking like data and must be treated as absent.
        if parsed.get(key) and not detail.get(key):
            detail[key] = parsed[key]
    # The same fill-a-hole rule one level down, for the one key a provider
    # never sends. A 4K copy the provider described already HAS a video block,
    # so the rule above leaves it alone -- and the DV record would then live
    # only in our own key, where the plugin that acts on it never looks.
    # Every value the provider sent is kept; only the missing key is added.
    measured = parsed.get("video")
    existing = detail.get("video")
    if (isinstance(measured, dict) and measured.get("side_data_list")
            and isinstance(existing, dict) and not existing.get("side_data_list")):
        existing["side_data_list"] = measured["side_data_list"]
    props["detailed_info"] = detail
    return props


def errors_to_stamp(deferred, broken):
    """Pure. Which failed probes are a fact about the STREAM, not the provider.

    A failure against an account that then tripped the breaker says nothing
    about the individual stream -- the provider was not answering. Stamping it
    anyway would put every copy that happened to be queued during a bad hour
    into a week-long retry window, which is the quiet way an outage turns into
    permanently missing data.
    """
    out = []
    for name in sorted(deferred):
        if name in broken:
            continue
        out.extend(deferred[name])
    return out


def held_after_trip(deferred, broken):
    """Pure. The other half of `errors_to_stamp`: failures a tripped breaker
    discarded. Not errors, but marked held so they go to the back of the queue
    (see `held_mark`)."""
    out = []
    for name in sorted(deferred):
        if name in broken:
            out.extend(deferred[name])
    return out


# --------------------------------------------------------------------------- #
# Do not probe a provider that is busy with real playback
# --------------------------------------------------------------------------- #
# Many accounts allow ONE connection, so a probe during playback is not a risk
# but a certainty: one of the two gets dropped, and it may be the viewer's.
#
# Dispatcharr counts every real stream -- live and VOD alike -- in a per-profile
# Redis counter, and exposes a non-mutating check of it. We ask that check
# before every probe, exactly as the VOD proxy asks it before admitting a
# viewer, and only probe through a profile that has room. On a one-connection
# account that means "only when nothing is playing".
#
# We deliberately do NOT reserve a slot. Core has no cleanup for a leaked
# counter, so a worker killed mid-probe would leave a one-connection account
# looking full -- refusing all playback -- until Redis restarts. And while a
# probe held the slot, a viewer arriving would be refused outright rather than
# merely risking a collision. Checking without reserving leaves one narrow
# window: playback that starts DURING a probe of up to PROBE_TIMEOUT_S. A
# measurement cut short there is recorded as a retryable error, not as a fact
# about the stream.


def pick_probe_profile(profiles, has_capacity):
    """Pure. First profile with room, in the order the VOD proxy tries them:
    the default first, then the rest. -> profile or None (all busy)."""
    profiles = list(profiles)
    ordered = ([p for p in profiles if getattr(p, "is_default", False)]
               + [p for p in profiles if not getattr(p, "is_default", False)])
    for profile in ordered:
        if has_capacity(profile):
            return profile
    return None


def busy_account_ids(groups, profile_for):
    """Pure. Ids of the accounts in `groups` that have no free profile.

    `profile_for(account)` returns the profile a probe would use, or None when
    the account is busy (or cannot be checked). Each account is asked once.
    """
    seen, busy = set(), set()
    for _mid, rels in groups:
        for r in rels:
            if r.m3u_account_id in seen:
                continue
            seen.add(r.m3u_account_id)
            if profile_for(r.m3u_account) is None:
                busy.add(r.m3u_account_id)
    return busy


def without_accounts(groups, account_ids):
    """Pure. `(movie_id, [relations])` groups minus relations on the given
    accounts; groups left empty are dropped."""
    if not account_ids:
        return list(groups)
    out = []
    for mid, rels in groups:
        kept = [r for r in rels if r.m3u_account_id not in account_ids]
        if kept:
            out.append((mid, kept))
    return out


def _capacity_checker(client):
    """-> callable(profile) -> bool, using Dispatcharr's own capacity rule.

    Raises if that rule cannot be loaded. The caller turns that into "measure
    nothing": a future Dispatcharr that moves the function must stop probing
    loudly, not start probing blind.
    """
    from apps.m3u.connection_pool import pool_has_capacity_for_profile
    return lambda profile: pool_has_capacity_for_profile(profile, client)


def _probe_profile(account, has_capacity):
    """The account profile to probe through, or None if it has no free slot.

    Any failure to tell is treated as busy. Not knowing whether someone is
    watching is not permission to interrupt them.
    """
    try:
        from apps.m3u.models import M3UAccountProfile
        profiles = M3UAccountProfile.objects.filter(m3u_account=account,
                                                    is_active=True)
        return pick_probe_profile(profiles, has_capacity)
    except Exception as exc:
        logger.warning("[VOD-MERGE] could not check whether %r is busy, so not "
                       "probing it: %s", getattr(account, "name", account), exc)
        return None


def provider_login(account):
    """Pure. What a provider's connection limit is attached to: the login, not
    the Dispatcharr account. Two accounts on one login share one limit."""
    from urllib.parse import urlparse
    try:
        host = (urlparse(str(getattr(account, "server_url", "") or "")).hostname or "")
    except Exception:
        host = ""
    user = str(getattr(account, "username", "") or "").strip().lower()
    if host and user:
        return (host.lower(), user)
    # Cannot tell the login apart -- keep the account on a lane of its own,
    # which is exactly what the old one-at-a-time behavior gave it.
    return ("account", getattr(account, "id", id(account)))


def group_by_login(rels):
    """Pure. {login: [relations in their original order]}."""
    lanes = {}
    for rel in rels:
        lanes.setdefault(provider_login(rel.m3u_account), []).append(rel)
    return lanes


def run_lanes(lanes, work, close_db=True):
    """Run `work(key, items)` for every lane at once and wait for all of them.

    A lane that raises is logged and does not take the others down. Each
    thread closes its own database connection on the way out -- Django opens
    one per thread, and a probe run must not leak them.
    """
    def runner(key, items):
        try:
            work(key, items)
        except Exception:
            logger.exception("[VOD-MERGE] probe lane %r failed", key)
        finally:
            if close_db:
                try:
                    from django.db import connection
                    connection.close()
                except Exception:
                    pass

    threads = [threading.Thread(target=runner, args=(k, v), daemon=True,
                                name="vod-merge-probe-%d" % i)
               for i, (k, v) in enumerate(lanes.items())]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def probe_movies_impl(limit=None, delay=None, heartbeat=None, skip_accounts=None):
    """Measure the wanted copies no provider would describe.

    `skip_accounts`: account ids to leave out entirely -- a nightly run passes
    the ones whose breaker tripped in an earlier batch. Without this every later
    batch would go back to a provider that has already shown it is not
    answering tonight.

    Scope comes from the same wanted-set file as step 2 and fails closed the
    same way. Candidates are what step 2 could not fill.

    `heartbeat`, if given, is called before every probe and must return True
    to continue. The background task uses it to keep its run lock alive, and
    to stop if the lock was lost -- at that point another run may hold it, and
    two runs probing at once is exactly the collision the lock exists to stop.
    """
    from django.utils import timezone

    cfg = _load_config(force=True)
    limit = cfg["probe_limit"] if limit is None else limit
    delay = (cfg["probe_delay_ms"] if delay is None else delay) / 1000.0

    stats = {"probed": 0, "gained": 0, "nothing": 0, "errors": 0,
             "skipped": 0, "no_url": 0, "broken": [], "busy": [],
             "dv_checked": 0, "dv_found": 0, "dv_no_fallback": 0}
    if not cfg["probe_movies"]:
        stats["aborted"] = "stream probing is off"
        return stats

    try:
        has_capacity = _capacity_checker(_redis_client())
    except Exception as exc:
        stats["aborted"] = "cannot check whether providers are busy (%s)" % (exc,)
        logger.warning("[VOD-MERGE] probing declined -- %s", stats["aborted"])
        return stats

    doc, status, detail = read_wanted_set(cfg["wanted_set_path"],
                                          now=timezone.now())
    if doc is None:
        stats["aborted"] = "wanted set %s (%s)" % (status, detail)
        logger.info("[VOD-MERGE] probing skipped -- wanted set %s: %s",
                    status, detail)
        return stats

    movie_ids, _res = wanted_movie_ids(doc)
    now_iso = timezone.now().isoformat()

    fill, dv = [], []
    dv_ids = set()
    for rel in enrich_candidates(movie_ids).iterator(chunk_size=500):
        props = rel.custom_properties or {}
        if decide_probe(props, now_iso)[0]:
            target = fill
        elif cfg["probe_4k_dv"] and decide_dv_check(props, now_iso)[0]:
            target = dv
            dv_ids.add(rel.id)
        else:
            stats["skipped"] += 1
            continue
        if target and target[-1][0] == rel.movie_id:
            target[-1][1].append(rel)
        else:
            target.append((rel.movie_id, [rel]))
    # Gaps first, DV checks with whatever budget is left: a copy with no
    # resolution or audio at all costs ranking more than an unknown DV status.
    # Copies a tripped breaker held go after both, so they cannot block the rest.
    per_movie = held_last(fill + dv, lambda r: is_held(own_mark(r, "probe")))

    # Leave accounts that are busy RIGHT NOW out of the batch before choosing
    # it. Otherwise the budget can land entirely on a busy provider -- the next
    # title's copies may all be there -- and the run measures nothing while
    # other providers sit idle with copies waiting. The check before each probe
    # still stands, for playback that starts mid-run.
    busy_ids = busy_account_ids(
        per_movie, lambda acc: _probe_profile(acc, has_capacity))
    if busy_ids:
        stats["busy"] = sorted({r.m3u_account.name for _m, rels in per_movie
                                for r in rels if r.m3u_account_id in busy_ids})
        logger.info("[VOD-MERGE] busy with playback, not probing this run: %s",
                    ", ".join(stats["busy"]))
    per_movie = without_accounts(per_movie, busy_ids)
    down_ids = down_account_ids(per_movie)
    if down_ids:
        stats["down"] = account_names(per_movie, down_ids)
    per_movie = without_accounts(per_movie, down_ids)
    per_movie = without_accounts(per_movie, set(skip_accounts or ()))

    # allow_oversized=False: here the limit is a SAFETY ceiling, not a target.
    chosen = take_whole_movies(per_movie, limit, allow_oversized=False)
    _measure_chosen(chosen, dv_ids, stats, store_probe, now_iso, has_capacity,
                    heartbeat=heartbeat, delay=delay)
    logger.info("[VOD-MERGE] stream probe: %s", stats)
    return stats


def _measure_chosen(chosen, dv_ids, stats, store, now_iso, has_capacity,
                    heartbeat=None, delay=0):
    """Measure the chosen copies, one lane per provider login.

    Shared by movies and episodes. Only two things differ between them: which
    copies are chosen, and where a measurement is stored (`store`). The
    breaker, the busy check before every probe, bad-stream strikes and holds
    are the same for both, and so is every counter in `stats`.
    """
    lock = threading.Lock()
    per_account = {}
    consecutive = {}
    deferred_errors = {}
    held_why = {}

    def probe_lane(_login, rels):
        """Probe one provider LOGIN's copies, one at a time. Lanes run side by
        side; every shared counter below is touched only under `lock`."""
        for rel in rels:
            account = rel.m3u_account
            name = account.name
            with lock:
                if stats.get("stopped"):
                    return
                if name in stats["broken"] or name in stats["busy"]:
                    continue
            if heartbeat is not None and not heartbeat():
                with lock:
                    stats.setdefault("stopped", _stop_reason(heartbeat))
                logger.info("[VOD-MERGE] stream probe stopped early -- %s",
                            stats["stopped"])
                return
            # Checked before EVERY probe, not once per run: playback can start
            # at any point. A busy account is left alone for the rest of the run
            # and nothing is recorded against its copies -- they were not tried.
            profile = _probe_profile(account, has_capacity)
            if profile is None:
                with lock:
                    stats["busy"].append(name)
                logger.info("[VOD-MERGE] %r is busy with playback -- not probing "
                            "it this run", name)
                continue

            try:
                # Through the profile that was checked, so the connection we
                # open is the one whose slot was free.
                url = rel.get_stream_url(profile)
            except Exception:
                logger.exception("[VOD-MERGE] could not build stream URL rel=%s", rel.id)
                url = None
            if not url:
                with lock:
                    stats["no_url"] += 1
                continue

            try:
                ua = account.get_user_agent_string()
            except Exception:
                ua = None

            prior = own_mark(rel, "probe")
            rc, parsed, why = run_ffprobe(url, ua)
            outcome = classify_probe(rc, parsed)
            if outcome == "error" and not why:
                # ffprobe exited cleanly but saw a video stream with no size:
                # a read cut short (see classify_probe).
                why = "truncated read"
            # The stream's fault, not the provider's: said so now, or said so
            # last time and failing again (see `blames_stream`).
            bad_mark = (bad_stream_mark(prior, now_iso, why)
                        if outcome == "error" and blames_stream(why, prior) else None)

            with lock:
                slot = per_account.setdefault(
                    name, {"probed": 0, "gained": 0, "nothing": 0, "errors": 0})
                if outcome == "error":
                    stats["errors"] += 1
                    slot["errors"] += 1
                    slot.setdefault("why", {})
                    slot["why"][why] = slot["why"].get(why, 0) + 1
                    stats.setdefault("why", {})
                    stats["why"][why] = stats["why"].get(why, 0) + 1
                if bad_mark is not None:
                    # The provider answered: this stream is bad. Recorded
                    # against the copy right away (below), and it says nothing
                    # about the provider, so the breaker's count is untouched.
                    stats["bad_streams"] = stats.get("bad_streams", 0) + 1
                    if is_dead(bad_mark):
                        stats["dead"] = stats.get("dead", 0) + 1
                        slot["dead"] = slot.get("dead", 0) + 1
                elif outcome == "error":
                    consecutive[name] = consecutive.get(name, 0) + 1
                    # Hold the stamp. Repeated failure against one account is a
                    # fact about the PROVIDER, not about each stream, and
                    # recording it per stream would put every queued copy into
                    # a week-long retry window because the provider had a bad
                    # hour.
                    deferred_errors.setdefault(name, []).append(rel)
                    held_why[rel.id] = why
                    if consecutive[name] >= PROBE_BREAKER:
                        stats["broken"].append(name)
                        stats.setdefault("broken_ids", []).append(rel.m3u_account_id)
                        stats.setdefault("broken_why", {})[name] = why
                        logger.warning(
                            "[VOD-MERGE] probe circuit breaker tripped for %r after "
                            "%d consecutive failures (last: %s) -- abandoning it for "
                            "this run and holding its failed copies for the back "
                            "of the queue",
                            name, consecutive[name], why)
                else:
                    consecutive[name] = 0
                    note_dv(stats, parsed, rel.id in dv_ids)
                    if outcome == "full":
                        stats["gained"] += 1
                        slot["gained"] += 1
                    else:
                        stats["nothing"] += 1
                        slot["nothing"] += 1
                    stats["probed"] += 1
                    slot["probed"] += 1

            if outcome == "error":
                logger.info("[VOD-MERGE] probe failed on %r rel=%s: %s",
                            name, rel.id, why)

            if bad_mark is not None:
                props = rel.custom_properties or {}
                _stamp_own(props, probe=bad_mark)
                rel.custom_properties = props
                try:
                    rel.save(update_fields=["custom_properties"])
                except Exception:
                    logger.exception("[VOD-MERGE] could not store probe error for rel=%s", rel.id)
            if outcome != "error":
                props = rel.custom_properties or {}
                if outcome == "full":
                    props = store(props, parsed)
                _stamp_own(props, probe={"at": now_iso, "got": outcome})
                rel.custom_properties = props
                try:
                    rel.save(update_fields=["custom_properties"])
                except Exception:
                    logger.exception("[VOD-MERGE] could not store probe for rel=%s", rel.id)
            if delay:
                time.sleep(delay)

    # One lane per provider LOGIN, run side by side. Each provider has its own
    # connection limit, so probing different providers at once costs each of
    # them nothing more than probing them in turn -- and measuring, which is
    # most of a night, goes several times faster. Accounts sharing one login
    # share its limit too, so they share a lane and never overlap.
    run_lanes(group_by_login(chosen), probe_lane)

    # Only now do we know whether each account's failures were about the
    # streams or about the provider.
    for rel in errors_to_stamp(deferred_errors, stats["broken"]):
        props = rel.custom_properties or {}
        # The reason travels with the record, so a later retry policy can tell
        # a stream that is gone from a provider that said no.
        _stamp_own(props, probe={"at": now_iso, "got": "error",
                                 "why": held_why.get(rel.id)})
        rel.custom_properties = props
        try:
            rel.save(update_fields=["custom_properties"])
        except Exception:
            logger.exception(
                "[VOD-MERGE] could not store probe error for rel=%s", rel.id)
    for rel in held_after_trip(deferred_errors, stats["broken"]):
        props = rel.custom_properties or {}
        _stamp_own(props, probe=held_mark(own_mark(rel, "probe"), now_iso,
                                          held_why.get(rel.id), strike=True))
        rel.custom_properties = props
        stats["held"] = stats.get("held", 0) + 1
        try:
            rel.save(update_fields=["custom_properties"])
        except Exception:
            logger.exception(
                "[VOD-MERGE] could not store held probe for rel=%s", rel.id)

    stats["per_account"] = per_account


# --------------------------------------------------------------------------- #
# Episode enrichment (1.6.0)
# --------------------------------------------------------------------------- #
# The same measuring as movies, pointed at TV episodes. Most providers describe
# their episodes; one that does not leaves VOD Preferences comparing a known
# copy against an unknown one, and an unknown copy can be anything -- including
# a 4K Dolby Vision copy nobody can see until something measures it.
#
# WHICH EPISODES. Every episode of every watched show is far too many to
# measure, so the default ("tailored") scope is what is about to be watched:
#
#   * shows played recently: the next few episodes after the furthest one
#     reached, read from VOD Preferences' public played-shows record;
#   * shows airing now: their latest season, read from VOD Episode Sweep's
#     public `airing` field. After a one-time catch-up that is just each
#     week's new episodes.
#
# Each source is optional and read-only. Without one, that part of the scope
# is empty; without both, nothing runs. The "whole watchlist" scope covers
# every episode of every show episode_sweep watches, in step across shows from
# season 1, with recently played shows still first -- a long queue the user
# chooses knowingly. Like the wanted set for movies, scope FAILS CLOSED: a
# missing or unreadable signal never widens to "everything".
#
# WHERE THE RESULT GOES. Into the standard fields core itself serves for an
# episode -- `info.info.video` / `.audio` on the copy, which is what
# `get_series_info` hands to clients and what any ranking plugin reads -- only
# filling what the provider left out. No reader needs to know this plugin
# exists. Our own `ffprobe_info` and `vod_merge` keys are bookkeeping.
#
# THE CATCH. An episode refresh REPLACES a copy's `custom_properties` wholesale
# (`batch_process_episodes`, unlike the movie path, which merges), and the
# Episode row's as well. Refreshes happen daily for watched shows and whenever
# a show is opened. So anything written there is gone by the next refresh --
# unless it is carried across it. `patched_batch_process_episodes` does that:
# it notes which of the show's copies hold our data before core runs and puts
# it back afterward, through the same fill-a-gap rule, so a provider that
# starts describing a copy wins automatically. If the data is lost some other
# way, the copy just looks unmeasured again and is measured again: the cost of
# a loss is one probe, never a wrong ranking.

EPISODE_MODE_OFF = "off"
EPISODE_MODE_TAILORED = "tailored"
EPISODE_MODE_WATCHLIST = "watchlist"
EPISODE_MODES = (EPISODE_MODE_OFF, EPISODE_MODE_TAILORED, EPISODE_MODE_WATCHLIST)
# The switch is its own setting ("Enrich wanted episodes", off: opt-in like
# everything else here); the "episode_mode" setting only picks the scope.
DEFAULT_ENRICH_EPISODES = False
EPISODE_SCOPES = (EPISODE_MODE_TAILORED, EPISODE_MODE_WATCHLIST)
DEFAULT_EPISODE_SCOPE = EPISODE_MODE_TAILORED
DEFAULT_EPISODE_PLAYED_DAYS = 14
DEFAULT_EPISODE_AHEAD = 5
MAX_EPISODE_AHEAD = 50
MAX_EPISODE_PLAYED_DAYS = 60                # the played record keeps 60 days

# Other plugins' PUBLIC, read-only rows (documented in their READMEs).
PLAYED_CORE_KEY = "dispatcharr_vod_preferences_played"
SWEEP_WATCHLIST_CORE_KEY = "dispatcharr_vod_episode_sweep_watchlist"
# The airing field is rewritten by every daily sweep; older than this, sweeps
# have stopped and it no longer describes what is airing. A day plus slack.
AIRING_MAX_AGE_S = 60 * 3600

# Signal states, as status reports them.
SIG_OK = "ok"
SIG_MISSING = "missing"
SIG_STALE = "stale"
SIG_UNKNOWN = "unknown version"
SIG_UNUSED = "not used"

# Copies loaded per query when scanning the scope. The scan reads three small
# JSON paths per copy, not the whole stored payload.
EPISODE_SCAN_CHUNK = 2000


def _episode_mode(enabled, scope):
    """The effective mode: off unless the switch is on, else the chosen scope
    (anything unrecognized, including a stale "off", reads as the default)."""
    if not enabled:
        return EPISODE_MODE_OFF
    v = str(scope or "").strip().lower()
    return v if v in EPISODE_SCOPES else DEFAULT_EPISODE_SCOPE


def _clamp_int(value, default, lo, hi):
    return max(lo, min(hi, _as_int(value, default)))


def parse_played(value, now_epoch, days):
    """Pure. VOD Preferences' played-shows row -> ({series_id: (max_season,
    max_episode, ts)} for shows played within `days`, state).

    "Next N" counts from the FURTHEST episode reached, so a rewatch of an
    earlier one does not send the window backward.
    """
    if not isinstance(value, dict):
        return None, SIG_MISSING
    if value.get("version") != 1:
        return None, SIG_UNKNOWN
    series = value.get("series")
    if not isinstance(series, dict):
        return None, SIG_MISSING
    cutoff = now_epoch - max(1, days) * 86400
    out = {}
    for sid, entry in series.items():
        if not isinstance(entry, dict):
            continue
        try:
            sid_i = int(sid)
            ts = float(entry.get("ts"))
        except (TypeError, ValueError):
            continue
        if ts < cutoff:
            continue
        season, episode = entry.get("max_season"), entry.get("max_episode")
        if season is None or episode is None:
            season, episode = entry.get("season"), entry.get("episode")
        try:
            out[sid_i] = (int(season), int(episode), ts)
        except (TypeError, ValueError):
            continue
    return out, SIG_OK


def parse_airing(value, now_epoch, include_soon, max_age=AIRING_MAX_AGE_S):
    """Pure. VOD Episode Sweep's watchlist row -> (set of airing series ids,
    state). "soon" counts only with `include_soon`."""
    if not isinstance(value, dict):
        return None, SIG_MISSING
    airing = value.get("airing")
    if not isinstance(airing, dict):
        return None, SIG_MISSING
    if airing.get("v") != 1:
        return None, SIG_UNKNOWN
    try:
        at = float(airing.get("at"))
    except (TypeError, ValueError):
        return None, SIG_MISSING
    if now_epoch - at > max_age:
        return None, SIG_STALE
    series = airing.get("series")
    if not isinstance(series, dict):
        return None, SIG_MISSING
    wanted = {"airing", "soon"} if include_soon else {"airing"}
    out = set()
    for sid, state in series.items():
        if state in wanted:
            try:
                out.add(int(sid))
            except (TypeError, ValueError):
                continue
    return out, SIG_OK


def parse_watchlist(value):
    """Pure. VOD Episode Sweep's watchlist row -> (set of watched series ids,
    state). Its `series` map is the durable watchlist its README documents."""
    if not isinstance(value, dict):
        return None, SIG_MISSING
    series = value.get("series")
    if not isinstance(series, dict):
        return None, SIG_MISSING
    out = set()
    for sid in series:
        try:
            out.add(int(sid))
        except (TypeError, ValueError):
            continue
    return out, SIG_OK


def _numbered(episodes):
    """Pure. (season, episode, key) tuples with real numbers, specials
    (season 0) left out, in viewing order."""
    out = []
    for season, episode, key in episodes or ():
        if isinstance(season, int) and isinstance(episode, int) and season > 0:
            out.append((season, episode, key))
    out.sort(key=lambda e: (e[0], e[1]))
    return out


def next_episodes(episodes, max_season, max_episode, n):
    """Pure. Keys of the `n` episodes after (max_season, max_episode), across
    season boundaries. Episodes the provider has not listed yet are simply
    not there; they enter the window on a later night once listed."""
    later = [e for e in _numbered(episodes) if (e[0], e[1]) > (max_season, max_episode)]
    return [key for _s, _e, key in later[:max(0, n)]]


def latest_season(episodes):
    """Pure. Keys of the highest-numbered season's episodes, in order."""
    numbered = _numbered(episodes)
    if not numbered:
        return []
    top = numbered[-1][0]
    return [key for s, _e, key in numbered if s == top]


def every_episode(episodes):
    """Pure. Keys of every numbered episode, from season 1 on."""
    return [key for _s, _e, key in _numbered(episodes)]


def walk_in_step(lists):
    """Pure. Interleave per-show lists: everyone's first episode, then
    everyone's second, and so on -- so a long show cannot hold up the rest."""
    out = []
    lists = [list(x) for x in lists if x]
    i = 0
    while lists:
        nxt = []
        for items in lists:
            if i < len(items):
                out.append(items[i])
                nxt.append(items)
        lists = [x for x in nxt if len(x) > i + 1]
        i += 1
    return out


def plan_episode_order(played_lists, airing_lists=(), backlog_lists=()):
    """Pure. One ordered, de-duplicated list of episode keys: played shows'
    next episodes first (most recently played show first), then airing
    shows' latest seasons, then the whole-watchlist backlog -- the last two
    walked in step across shows."""
    seen, out = set(), []
    for key in ([k for lst in played_lists for k in lst]
                + walk_in_step(airing_lists) + walk_in_step(backlog_lists)):
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


def _blank_block(value):
    """An absent, empty or placeholder audio/video block reads as missing."""
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() in ("", "{}", "[]", "null")
    return not value


def episode_info_block(props):
    """The per-copy detail core keeps for an episode: `info.info`."""
    info = (props or {}).get("info")
    inner = info.get("info") if isinstance(info, dict) else None
    return inner if isinstance(inner, dict) else None


def decide_episode_light(video, audio, mark, now_iso, check_dv,
                         retry_days=PROBE_ERROR_RETRY_DAYS):
    """Pure. -> "fill" | "dv" | None for one episode copy, from just the bits
    the scan reads: its standard video block, whether it has audio, and our
    probe mark. Same rules as movies: copies missing size or audio first;
    4K copies with no Dolby Vision record checked after, when enabled; a probe
    that answered is never repeated; an error waits out its retry window."""
    described = (isinstance(video, dict) and video.get("width")
                 and not _blank_block(audio))
    if not described:
        return "fill" if _probe_mark_decision(mark, now_iso, retry_days)[0] else None
    if not check_dv or not is_4k_video(video) or video.get("side_data_list"):
        return None
    return "dv" if _probe_mark_decision(mark, now_iso, retry_days)[0] else None


def decide_episode_probe(props, now_iso, check_dv=True):
    """Pure. The full-payload form of `decide_episode_light`."""
    inner = episode_info_block(props) or {}
    own = (props or {}).get(OWN_PROPS_KEY)
    mark = own.get("probe") if isinstance(own, dict) else None
    return decide_episode_light(inner.get("video"), inner.get("audio"), mark,
                                now_iso, check_dv)


def store_episode_probe(props, parsed):
    """Pure-ish: the episode twin of `store_probe`. Returns the mutated props.

    The measurement is kept whole under our own `ffprobe_info`, and its video
    and audio fill the standard `info.info` blocks only where the provider
    left them out; a Dolby Vision record is added to a provider's own video
    block when that block has none. Nothing a provider sent is changed. A
    payload of a shape we do not recognize is left alone.
    """
    props[PROBE_KEY] = parsed
    info = props.get("info")
    if info is None:
        info = {}
    if not isinstance(info, dict):
        return props
    inner = info.get("info")
    if inner is None or (not isinstance(inner, dict) and not inner):
        inner = {}
    if not isinstance(inner, dict):
        return props
    for key in ("video", "audio"):
        if parsed.get(key) and _blank_block(inner.get(key)):
            inner[key] = parsed[key]
    measured = parsed.get("video")
    existing = inner.get("video")
    if (isinstance(measured, dict) and measured.get("side_data_list")
            and isinstance(existing, dict) and not existing.get("side_data_list")):
        existing["side_data_list"] = measured["side_data_list"]
    info["info"] = inner
    props["info"] = info
    return props


CARRIED_KEYS = (PROBE_KEY, OWN_PROPS_KEY)


def carry_snapshot(rows):
    """Pure. (stream_id, custom_properties) rows -> {stream_id: {our keys}}
    for the copies that hold any of our data."""
    out = {}
    for stream_id, props in rows or ():
        if not isinstance(props, dict):
            continue
        kept = {k: props[k] for k in CARRIED_KEYS if props.get(k)}
        if kept:
            out[str(stream_id)] = kept
    return out


def reapply_carried(props, saved):
    """Pure-ish. Put our data back on a copy core just rewrote. -> (props,
    changed). Whatever is on the copy now wins: a value core wrote, or our own
    key if something wrote it in between. The measurement goes back through
    `store_episode_probe`, so it only fills what the new payload left out."""
    before = json.dumps(props, sort_keys=True, default=str)
    props = dict(props) if isinstance(props, dict) else {}
    own = saved.get(OWN_PROPS_KEY)
    if isinstance(own, dict) and not isinstance(props.get(OWN_PROPS_KEY), dict):
        props[OWN_PROPS_KEY] = own
    parsed = props.get(PROBE_KEY) or saved.get(PROBE_KEY)
    if isinstance(parsed, dict):
        props = store_episode_probe(props, parsed)
    return props, json.dumps(props, sort_keys=True, default=str) != before


def _read_core_value(key):
    """The value of a CoreSettings row, or None."""
    try:
        from core.models import CoreSettings
        row = CoreSettings.objects.filter(key=key).values("value").first()
    except Exception:
        return None
    if not row:
        return None
    value = row.get("value")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value


def episode_scope(cfg=None, now_epoch=None):
    """-> {"mode", "played", "airing", "watchlist" (signal states),
    "played_shows", "airing_shows", "watchlist_shows", "episodes" (ordered
    Episode ids)}. Read-only."""
    cfg = cfg or _load_config()
    now = time.time() if now_epoch is None else now_epoch
    mode = cfg["episode_mode"]
    out = {"mode": mode, "played": SIG_UNUSED, "airing": SIG_UNUSED,
           "watchlist": SIG_UNUSED, "played_shows": 0, "airing_shows": 0,
           "watchlist_shows": 0, "episodes": []}
    if mode == EPISODE_MODE_OFF:
        return out

    played, out["played"] = parse_played(
        _read_core_value(PLAYED_CORE_KEY), now, cfg["episode_played_days"])
    sweep_row = _read_core_value(SWEEP_WATCHLIST_CORE_KEY)
    airing = backlog = None
    if mode == EPISODE_MODE_TAILORED:
        # Airing now only: a show due soon is still on the season before.
        airing, out["airing"] = parse_airing(sweep_row, now, False)
    else:
        backlog, out["watchlist"] = parse_watchlist(sweep_row)
    played = played or {}
    airing = airing or set()
    backlog = backlog or set()
    out["played_shows"] = len(played)
    out["airing_shows"] = len(airing)
    out["watchlist_shows"] = len(backlog)
    wanted = set(played) | airing | backlog
    if not wanted:
        return out

    from apps.vod.models import Episode
    by_series = {}
    for eid, sid, season, number in (
            Episode.objects.filter(series_id__in=list(wanted))
            .values_list("id", "series_id", "season_number", "episode_number")
            .iterator(chunk_size=5000)):
        by_series.setdefault(sid, []).append((season, number, eid))

    ahead = cfg["episode_ahead"]
    played_lists = [
        next_episodes(by_series.get(sid), season, number, ahead)
        for sid, (season, number, _ts) in sorted(
            played.items(), key=lambda kv: -kv[1][2])]
    airing_lists = [latest_season(by_series.get(sid)) for sid in sorted(airing)]
    backlog_lists = [every_episode(by_series.get(sid)) for sid in sorted(backlog)]
    out["episodes"] = plan_episode_order(played_lists, airing_lists, backlog_lists)
    return out


def _scan_episode_copies(order, now_iso, check_dv):
    """Yield (relation id, episode id, account id, kind, mark) for every copy
    of the episodes in `order` that is due a probe, in `order`. Reads only the
    standard video block, whether audio is present, and our probe mark."""
    from django.db.models.fields.json import KeyTextTransform, KeyTransform
    from apps.vod.models import M3UEpisodeRelation

    inner = KeyTransform("info", KeyTransform("info", "custom_properties"))
    for start in range(0, len(order), EPISODE_SCAN_CHUNK):
        chunk = order[start:start + EPISODE_SCAN_CHUNK]
        rank = {eid: i for i, eid in enumerate(chunk)}
        rows = list(
            M3UEpisodeRelation.objects.filter(episode_id__in=chunk)
            .annotate(_v=KeyTransform("video", inner),
                      _a=KeyTextTransform("audio", inner),
                      _m=KeyTransform("probe", KeyTransform(OWN_PROPS_KEY,
                                                            "custom_properties")))
            .values_list("id", "episode_id", "m3u_account_id", "_v", "_a", "_m"))
        rows.sort(key=lambda r: (rank.get(r[1], 0), r[0]))
        for rid, eid, aid, video, audio, mark in rows:
            if isinstance(video, str):
                try:
                    video = json.loads(video)
                except ValueError:
                    video = None
            if isinstance(mark, str):
                try:
                    mark = json.loads(mark)
                except ValueError:
                    mark = None
            kind = decide_episode_light(video, audio, mark, now_iso, check_dv)
            if kind:
                yield rid, eid, aid, kind, mark


class _CopyRef:
    """What the batching helpers need of a copy before it is loaded whole."""
    __slots__ = ("id", "m3u_account_id", "m3u_account", "held")

    def __init__(self, rid, account, held):
        self.id, self.m3u_account, self.held = rid, account, held
        self.m3u_account_id = getattr(account, "id", None)


def _group_by_episode(items):
    """Pure. (episode_id, item) pairs in order -> [(episode_id, [items])]."""
    groups = []
    for eid, item in items:
        if groups and groups[-1][0] == eid:
            groups[-1][1].append(item)
        else:
            groups.append((eid, [item]))
    return groups


def probe_episodes_impl(limit=None, delay=None, heartbeat=None, skip_accounts=None):
    """Measure the due copies of the episodes in scope. Same budget, breaker,
    busy and down checks, strikes and holds as `probe_movies_impl`; only the
    choice of copies and where a result is stored differ."""
    from django.utils import timezone

    cfg = _load_config(force=True)
    limit = cfg["probe_limit"] if limit is None else limit
    delay = (cfg["probe_delay_ms"] if delay is None else delay) / 1000.0

    stats = {"probed": 0, "gained": 0, "nothing": 0, "errors": 0,
             "skipped": 0, "no_url": 0, "broken": [], "busy": [],
             "dv_checked": 0, "dv_found": 0, "dv_no_fallback": 0}
    if cfg["episode_mode"] == EPISODE_MODE_OFF:
        stats["aborted"] = "episode enrichment is off"
        return stats
    if not cfg["probe_movies"]:
        stats["aborted"] = "stream probing is off"
        return stats

    try:
        has_capacity = _capacity_checker(_redis_client())
    except Exception as exc:
        stats["aborted"] = "cannot check whether providers are busy (%s)" % (exc,)
        logger.warning("[VOD-MERGE] episode probing declined -- %s", stats["aborted"])
        return stats

    scope = episode_scope(cfg)
    stats["scope"] = {k: scope[k] for k in (
        "mode", "played", "airing", "watchlist",
        "played_shows", "airing_shows", "watchlist_shows")}
    stats["scope"]["episodes"] = len(scope["episodes"])
    if not scope["episodes"]:
        return stats

    from apps.m3u.models import M3UAccount
    from apps.vod.models import M3UEpisodeRelation

    now_iso = timezone.now().isoformat()
    skip = set(skip_accounts or ())
    accounts = {}
    fill, dv, dv_ids = [], [], set()
    for rid, eid, aid, kind, mark in _scan_episode_copies(
            scope["episodes"], now_iso, cfg["probe_4k_dv"]):
        if aid in skip:
            continue
        if aid not in accounts:
            accounts[aid] = M3UAccount.objects.filter(id=aid).first()
        if accounts[aid] is None:
            continue
        ref = _CopyRef(rid, accounts[aid], is_held(mark))
        if kind == "dv":
            dv.append((eid, ref))
            dv_ids.add(rid)
        else:
            fill.append((eid, ref))
    # Same order as movies: gaps, then DV checks, then whatever a tripped
    # breaker held, so a few streams that hang cannot block the rest.
    per_episode = held_last(_group_by_episode(fill) + _group_by_episode(dv),
                            lambda r: r.held)

    busy_ids = busy_account_ids(
        per_episode, lambda acc: _probe_profile(acc, has_capacity))
    if busy_ids:
        stats["busy"] = account_names(per_episode, busy_ids)
        logger.info("[VOD-MERGE] busy with playback, not probing episodes "
                    "this run: %s", ", ".join(stats["busy"]))
    per_episode = without_accounts(per_episode, busy_ids)
    down_ids = down_account_ids(per_episode)
    if down_ids:
        stats["down"] = account_names(per_episode, down_ids)
    per_episode = without_accounts(per_episode, down_ids)

    refs = take_whole_movies(per_episode, limit, allow_oversized=False)
    loaded = M3UEpisodeRelation.objects.select_related("m3u_account").in_bulk(
        [r.id for r in refs])
    chosen = [loaded[r.id] for r in refs if r.id in loaded]

    _measure_chosen(chosen, dv_ids, stats, store_episode_probe, now_iso,
                    has_capacity, heartbeat=heartbeat, delay=delay)
    logger.info("[VOD-MERGE] episode probe: %s", stats)
    return stats


def episode_enrich_status(cfg=None):
    """Read-only. What episode enrichment would work on now, per provider."""
    from django.utils import timezone

    cfg = cfg or _load_config(force=True)
    scope, per_account = episode_backlog(cfg)
    out = {k: scope[k] for k in ("mode", "played", "airing", "watchlist",
                                 "played_shows", "airing_shows",
                                 "watchlist_shows")}
    out["episodes"] = len(scope["episodes"])
    out["probe_movies"] = cfg["probe_movies"]
    out["per_account"] = per_account
    out["last_run"] = read_run_status()
    out["nights"] = estimate_episode_nights(per_account, cfg)
    return out


def episode_backlog(cfg):
    """Read-only. (scope, {account: {measure, dv, held}}) for the episodes in
    scope right now."""
    from django.utils import timezone

    scope = episode_scope(cfg)
    per_account = {}
    if not scope["episodes"]:
        return scope, per_account
    from apps.m3u.models import M3UAccount
    names = dict(M3UAccount.objects.values_list("id", "name"))
    now_iso = timezone.now().isoformat()
    for _rid, _eid, aid, kind, mark in _scan_episode_copies(
            scope["episodes"], now_iso, cfg["probe_4k_dv"]):
        slot = per_account.setdefault(
            names.get(aid, str(aid)), {"measure": 0, "dv": 0, "held": 0})
        slot["dv" if kind == "dv" else "measure"] += 1
        if is_held(mark):
            slot["held"] += 1
    return scope, per_account


def _episode_load(cfg):
    """{account: episode copies waiting} for the movie estimate, {} when
    episodes are off. Never lets the movie status fail over it."""
    if not episodes_wanted(cfg):
        return {}
    try:
        _scope, per = episode_backlog(cfg)
    except Exception:
        logger.debug("[VOD-MERGE] episode backlog for the estimate failed",
                     exc_info=True)
        return {}
    return {n: v["measure"] + v["dv"] for n, v in per.items()}


def episode_carry_installed():
    """Is our episode carry-forward live in THIS process's call chain?"""
    try:
        from apps.vod import tasks as vod_tasks
    except Exception:
        return False
    w = patched_batch_process_episodes
    return (bool(getattr(w, "_vodmerge_active", False))
            and _reaches(getattr(vod_tasks, "batch_process_episodes", None), w))


# The one core function episode enrichment hooks. It is the single place every
# episode refresh goes through -- the UI, the XC endpoint and episode_sweep's
# batch task all call `refresh_series_episodes`, which calls this as a module
# global -- so one wrapper covers them all.
#
# Installed with the SHARED WRAPPING PROTOCOL agreed across these plugins, not
# `_wrap`: correct in any load order, alongside any other plugin that may wrap
# the same function, and through single-plugin reloads. The next function is
# read from `__wrapped__` at call time; uninstall unlinks rather than
# restores; a re-entry guard falls back to the stashed stock function if a
# chain ever loops.

WRAP_TAG = PLUGIN_KEY
_WRAP_MAX_LINKS = 16
_carry_local = threading.local()
_carry_cycle_logged = False


def _is_protocol_link(fn):
    return (getattr(fn, "_plugin_wrap_tag", None) is not None
            and getattr(fn, "_plugin_wrap_self", None) is fn)


def _protocol_chain(fn):
    """Links from `fn` down, following `__wrapped__` only through protocol
    links (a plain wrapper calls its own closure, whatever it points at)."""
    seen, out = set(), []
    while fn is not None and id(fn) not in seen and len(out) < _WRAP_MAX_LINKS:
        seen.add(id(fn))
        out.append(fn)
        if not _is_protocol_link(fn):
            break
        fn = getattr(fn, "__wrapped__", None)
    return out


def _reaches(fn, target, limit=_WRAP_MAX_LINKS):
    """Is `target` anywhere below `fn`? Follows `__wrapped__` AND the
    functions a plain wrapper holds in its closure -- which is where an
    older-style wrapper keeps the function it replaced. Bounded and
    cycle-safe."""
    import types
    seen, todo = set(), [fn]
    while todo and len(seen) < limit * 4:
        cur = todo.pop()
        if cur is target:
            return True
        if cur is None or id(cur) in seen:
            continue
        seen.add(id(cur))
        nxt = getattr(cur, "__wrapped__", None)
        if nxt is not None:
            todo.append(nxt)
        for cell in (getattr(cur, "__closure__", None) or ()):
            try:
                val = cell.cell_contents
            except ValueError:
                continue
            if isinstance(val, types.FunctionType):
                todo.append(val)
    return False


def protocol_install(owner, name, wrapper, owner_module):
    """Put `wrapper` on top of `owner.name`, idempotently over the whole
    chain. Returns True when our wrapper is in the chain afterward."""
    current = getattr(owner, name)
    for link in _protocol_chain(current):
        if _is_protocol_link(link) and link._plugin_wrap_tag == WRAP_TAG:
            link._vodmerge_active = True
            return True
    # Still in the chain, but under a wrapper that does not follow the
    # protocol (it hides us from the walk above). Wrapping again would put us
    # on both sides of it -- a loop. Reactivate where we are instead.
    if (getattr(wrapper, "__wrapped__", None) is not None
            and getattr(wrapper, "_plugin_wrap_owner", None) is owner
            and _reaches(current, wrapper)):
        wrapper._vodmerge_active = True
        return True
    stash = "_plugin_stock_%s" % name
    if (not hasattr(owner, stash) and not hasattr(current, "__wrapped__")
            and not hasattr(current, "_plugin_wrap_tag")
            and getattr(current, "__module__", None) == owner_module):
        setattr(owner, stash, current)
    wrapper._plugin_wrap_tag = WRAP_TAG
    wrapper._plugin_wrap_self = wrapper
    wrapper._plugin_wrap_owner = owner
    wrapper._plugin_wrap_name = name
    wrapper.__wrapped__ = current
    wrapper._vodmerge_active = True
    setattr(owner, name, wrapper)
    return True


def protocol_uninstall(owner, name, wrapper):
    """Take `wrapper` out of the chain without disturbing anyone else's link.
    -> "top" | "unlinked" | "deactivated"."""
    top = getattr(owner, name, None)
    if top is wrapper:
        setattr(owner, name, wrapper.__wrapped__)
        wrapper._vodmerge_active = False
        return "top"
    for parent in _protocol_chain(top):
        if (_is_protocol_link(parent)
                and getattr(parent, "__wrapped__", None) is wrapper):
            parent.__wrapped__ = wrapper.__wrapped__
            wrapper._vodmerge_active = False
            return "unlinked"
    wrapper._vodmerge_active = False
    return "deactivated"


def _carry_args(args, kwargs):
    account = kwargs.get("account", args[0] if len(args) > 0 else None)
    series = kwargs.get("series", args[1] if len(args) > 1 else None)
    return account, series


def _carry_before(account, series):
    """Our data on this show's copies on this account, before core rewrites
    them. One small query; nothing is read for a show we never touched."""
    from django.db.models import Q
    from apps.vod.models import M3UEpisodeRelation
    rows = (M3UEpisodeRelation.objects
            .filter(m3u_account=account, episode__series=series)
            .filter(Q(custom_properties__has_key=PROBE_KEY)
                    | Q(custom_properties__has_key=OWN_PROPS_KEY))
            .values_list("stream_id", "custom_properties"))
    return carry_snapshot(rows)


def _carry_after(account, saved):
    """Put it back on the same copies, where they still exist."""
    from apps.vod.models import M3UEpisodeRelation
    changed = []
    for rel in M3UEpisodeRelation.objects.filter(
            m3u_account=account, stream_id__in=list(saved)):
        props, did = reapply_carried(rel.custom_properties, saved[str(rel.stream_id)])
        if did:
            rel.custom_properties = props
            changed.append(rel)
    if changed:
        M3UEpisodeRelation.objects.bulk_update(changed, ["custom_properties"])
    return len(changed)


def patched_batch_process_episodes(*args, **kwargs):
    """Carry our episode measurements across core's episode refresh.

    Signature-agnostic and fail-open: core always runs with exactly what it
    was given, and any fault here costs at most a re-measurement, never a
    refresh.
    """
    global _carry_cycle_logged
    me = patched_batch_process_episodes
    depth = getattr(_carry_local, "depth", 0)
    if depth:
        # Only a chain that loops back here can re-enter: core never calls
        # this function recursively.
        if not _carry_cycle_logged:
            _carry_cycle_logged = True
            logger.error("[VOD-MERGE] wrapper chain on batch_process_episodes "
                         "loops back on itself -- calling the stock function")
        owner = getattr(me, "_plugin_wrap_owner", None)
        stock = getattr(owner, "_plugin_stock_batch_process_episodes", None)
        if stock is None:
            raise RuntimeError("batch_process_episodes wrapper chain loops, and "
                               "no stock function was saved")
        return stock(*args, **kwargs)
    _carry_local.depth = depth + 1
    try:
        nxt = me.__wrapped__
        if not (getattr(me, "_vodmerge_active", False) and _ACTIVE):
            return nxt(*args, **kwargs)
        _note_unexpected_args("batch_process_episodes", args[5:],
                              {k: v for k, v in kwargs.items() if k not in (
                                  "account", "series", "episodes_data",
                                  "scan_start_time", "series_relation")})
        account, series = _carry_args(args, kwargs)
        saved = None
        try:
            if account is not None and series is not None and is_enabled():
                saved = _carry_before(account, series)
        except Exception:
            logger.exception("[VOD-MERGE] could not read episode measurements "
                             "before a refresh; they will be re-measured")
        result = nxt(*args, **kwargs)
        if saved:
            try:
                n = _carry_after(account, saved)
                if n:
                    logger.debug("[VOD-MERGE] carried measurements for %d episode "
                                 "copies across a refresh", n)
            except Exception:
                logger.exception("[VOD-MERGE] could not restore episode "
                                 "measurements after a refresh; they will be "
                                 "re-measured")
        return result
    finally:
        _carry_local.depth = depth


patched_batch_process_episodes._plugin_wrap_tag = WRAP_TAG
patched_batch_process_episodes._plugin_wrap_self = patched_batch_process_episodes


# --------------------------------------------------------------------------- #
# Scheduling
# --------------------------------------------------------------------------- #
# The sweep is the only step that cannot happen inside a scan: the poster and
# plot tiers work off data the listing already carries, but the detail tier
# needs an HTTP call per relation, and doing hundreds of those mid-ingest would
# stall it. So it runs on its own nightly timer instead.
#
# Newest-first ordering means a bounded run always looks at new arrivals before
# anything else, which is what makes a provider that tags late (ids present in
# the detail immediately, in the listing about a week later) merge in a day or
# two rather than whenever the provider gets round to it. Any older backlog gets
# swept as a side effect and then stops being a candidate forever, so the cost
# is one-time rather than nightly.
#
# ROUTING: a plugin @shared_task sent to the default prefork queue is REJECTED
# -- that worker's consumer runs in the main process, which never imports
# plugins, so it sees an unregistered task name. The threads-pool 'dvr' worker
# does register them. Hence the queue override.

SWEEP_PERIODIC_NAME = "dispatcharr_vod_merge_movie_sweep"
SWEEP_TASK_PATH = "dispatcharr_vod_merge.run_movie_sweep"
DEFAULT_SCHEDULE_QUEUE = "dvr"
DEFAULT_SWEEP_HOUR = 4
DEFAULT_SCHEDULED_SWEEP = False   # opt-in, like everything else here

# Nightly enrichment: its own timer, separate from the merge sweep, because it
# is a separate feature with a separate cost and someone may want either alone.
ENRICH_PERIODIC_NAME = "dispatcharr_vod_merge_enrichment"
ENRICH_NIGHTLY_TASK_PATH = "dispatcharr_vod_merge.run_nightly_enrichment"
DEFAULT_ENRICH_NIGHTLY = False
DEFAULT_ENRICH_HOUR = 1
DEFAULT_ENRICH_MINUTES = 90
MAX_ENRICH_MINUTES = 720
# Safety cap on batches in one night, far above anything a time limit allows,
# so a bug that stops a batch from making progress cannot spin for ever.
MAX_NIGHTLY_BATCHES = 5000


@shared_task(name=SWEEP_TASK_PATH)
def run_movie_sweep():
    """Beat entry point. Runs UNBOUNDED, unlike the manual action.

    `sweep_limit` exists because the button runs inside a web request and a long
    run would time it out. Nothing constrains a nightly task that way, and
    bounding it would mean a large new category took a week to drain at 50 a
    night. The candidate set is already narrow -- id-less relations, no stored
    detail, and nothing a free signal reaches -- and it shrinks permanently as
    it is swept, so an unbounded run is self-limiting rather than open-ended.
    """
    try:
        return sweep_movies_impl(limit=0)
    except Exception as exc:
        logger.exception("[VOD-MERGE] scheduled movie sweep failed")
        return "Error: %s" % (exc,)


def ensure_schedule() -> bool:
    """Create/update the nightly beat task, or remove it when disabled.

    Idempotent and fail-open: a scheduling problem must never stop the plugin
    from doing the work it can do inline.
    """
    try:
        cfg = _load_config(force=True)
    except Exception as exc:
        logger.warning("[VOD-MERGE] could not read settings for the schedule: %s", exc)
        return False
    queue = cfg["schedule_queue"]
    sweep = _sync_periodic(SWEEP_PERIODIC_NAME, SWEEP_TASK_PATH,
                           cfg["scheduled_sweep"], cfg["sweep_hour"], queue,
                           "nightly movie detail sweep")
    enrich = _sync_periodic(ENRICH_PERIODIC_NAME, ENRICH_NIGHTLY_TASK_PATH,
                            cfg["enrich_nightly"] and enrichment_wanted(cfg),
                            cfg["enrich_hour"], queue, "nightly enrichment")
    return sweep or enrich


def _sync_periodic(name, path, enabled, hour, queue, what) -> bool:
    """Create/update one beat task, or delete it when off. Each timer is
    handled on its own, so a problem with one never blocks the other."""
    try:
        if not enabled:
            _delete_periodic(name)
            return False

        from core.scheduling import create_or_update_periodic_task
        task = create_or_update_periodic_task(
            task_name=name,
            celery_task_path=path,
            cron_expression=f"0 {hour} * * *",
            enabled=True,
        )
        try:
            if task is not None and getattr(task, "queue", None) != queue:
                task.queue = queue
                task.save(update_fields=["queue"])
        except Exception as exc:
            logger.warning(
                "[VOD-MERGE] could not route %s to queue %r: %s", what, queue, exc)
        logger.info("[VOD-MERGE] scheduled %s at %02d:00 (system TZ) on queue %r",
                    what, hour, queue)
        return True
    except Exception as exc:
        logger.warning("[VOD-MERGE] could not schedule %s: %s", what, exc)
        return False


def _delete_periodic(name) -> bool:
    try:
        from core.scheduling import delete_periodic_task
        delete_periodic_task(name)
        return True
    except Exception as exc:
        logger.debug("[VOD-MERGE] could not remove beat task %s: %s", name, exc)
        return False


def remove_schedule() -> bool:
    """Remove BOTH timers (on disable)."""
    a = _delete_periodic(SWEEP_PERIODIC_NAME)
    b = _delete_periodic(ENRICH_PERIODIC_NAME)
    return a and b


# --------------------------------------------------------------------------- #
# Enrichment runs in the background, both steps in one run
# --------------------------------------------------------------------------- #
# One run does everything that can be done for the next batch: look up
# provider detail, then -- if measuring is on -- measure the copies the lookup
# could not describe. Lookup always goes first, because it is a light request
# and a measurement holds the provider connection for seconds.
#
# Neither step belongs inside a web request: a probe can hold a connection for
# up to PROBE_TIMEOUT_S, and a batch of lookups at about a second each gets
# close to a request timeout on its own. The button therefore only ENQUEUES;
# the work runs on the same queue as the nightly sweep, for the same routing
# reason.
#
# Exactly one run at a time, enforced by a Redis lock taken INSIDE the task
# rather than at the button: a check at enqueue time cannot stop two clicks
# from queuing two runs. On a provider that allows one connection, two runs
# at once collide with each other just as surely as with playback.
#
# The lock is short-lived and refreshed before every lookup and every probe,
# so a worker killed mid-run frees it within minutes instead of blocking
# enrichment for hours. Anything that stops us confirming we hold it -- Redis
# down, lock taken over -- stops the run: a missed run costs a night of
# enrichment, a collision can cost someone their stream.

ENRICH_TASK_PATH = "dispatcharr_vod_merge.run_enrichment"
RUN_LOCK_KEY = "dispatcharr_vod_merge:enrich_lock"


def run_lock_ttl(delay_ms) -> int:
    """Pure. Seconds the run lock lives between heartbeats.

    A heartbeat comes before every lookup and every probe, so the longest gap
    between two is one probe (the slower step) plus the spacing after it --
    pass the larger of the two delays. Double the probe timeout and add a
    minute of slack for the URL lookup and the save, so a slow-but-healthy run
    never lets its lock lapse.
    """
    try:
        delay_s = max(0, int(delay_ms)) / 1000.0
    except (TypeError, ValueError):
        delay_s = 0
    return int(PROBE_TIMEOUT_S * 2 + delay_s + 60)


def _as_text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value


def acquire_run_lock(client, token, ttl) -> bool:
    return bool(client.set(RUN_LOCK_KEY, token, nx=True, ex=ttl))


def refresh_run_lock(client, token, ttl) -> bool:
    """Extend our lock. -> False if we cannot confirm we still hold it.

    A lock that lapsed while nobody else took it is re-taken, since nothing ran
    in between. One held by a different token means another run is active,
    and this one must stop.
    """
    try:
        held = _as_text(client.get(RUN_LOCK_KEY))
        if held is None:
            return acquire_run_lock(client, token, ttl)
        if held != token:
            return False
        client.expire(RUN_LOCK_KEY, ttl)
        return True
    except Exception as exc:
        logger.warning("[VOD-MERGE] could not refresh the enrichment run lock: %s", exc)
        return False


def release_run_lock(client, token) -> None:
    """Delete the lock only if it is still ours.

    Read-then-delete is not atomic, but the gap only matters if our lock lapsed
    and another run took it within that instant, which needs a heartbeat to
    have been missed by minutes first.
    """
    try:
        if _as_text(client.get(RUN_LOCK_KEY)) == token:
            client.delete(RUN_LOCK_KEY)
    except Exception as exc:
        logger.warning("[VOD-MERGE] could not release the enrichment run lock: %s", exc)


def run_locked(client, token, ttl, work):
    """-> (ran, result). Runs `work(heartbeat)` only while holding the lock.

    Pure apart from the client, so the lock discipline is testable with a fake:
    no lock, no work; the lock is released however `work` ends.
    """
    if not acquire_run_lock(client, token, ttl):
        return False, None
    try:
        return True, work(lambda: refresh_run_lock(client, token, ttl))
    finally:
        release_run_lock(client, token)


def _redis_client():
    from core.utils import RedisClient
    client = RedisClient.get_client()
    if client is None:
        raise RuntimeError("Redis is unavailable")
    return client


def enrich_run_impl(probe_enabled, lookup, measure, heartbeat=None,
                    skip_accounts=None):
    """-> {"lookup": stats, "measure": stats?}. Lookup first, then measuring.

    The steps are passed in so the ordering and the stop conditions are
    testable without Django. Measuring is skipped when it is off, when the
    lookup declined to run at all (an untrustworthy wanted set must stop BOTH
    steps -- fail closed on scope), and when the lookup was stopped early.
    """
    out = {"lookup": lookup(heartbeat=heartbeat, skip_accounts=skip_accounts)}
    if not probe_enabled:
        return out
    if out["lookup"].get("aborted") or out["lookup"].get("stopped"):
        return out
    out["measure"] = measure(heartbeat=heartbeat, skip_accounts=skip_accounts)
    return out


def batch_with_episodes(episodes_on, movies_on, episodes, movies, skip_accounts=None):
    """-> one batch's result: {"episodes": stats?, "lookup": ..., "measure": ...}.

    Episodes go first: they are what someone is about to watch, and there are
    few of them a night. A provider whose breaker trips on episodes is skipped
    for the movies in the same batch too -- it is the same provider. A run
    stopped during episodes (time or lock) does not go on to movies.
    """
    skip = set(skip_accounts or ())
    out = {}
    if episodes_on:
        ep = episodes(set(skip))
        out["episodes"] = ep
        if ep.get("stopped"):
            out["lookup"] = {}
            return out
        skip.update(ep.get("broken_ids") or ())
    if movies_on:
        out.update(movies(skip))
    else:
        out["lookup"] = {}
    return out


class RunGuard:
    """Called before every lookup and every probe; True means carry on.

    Keeps the run lock alive and, for a nightly run, enforces the time limit.
    Remembers WHY it said stop, so the record can tell "time limit reached"
    (expected, every night with a backlog) from "lost the run lock" (not).
    """

    def __init__(self, refresh, deadline=None, clock=time.time):
        self.refresh, self.deadline, self.clock = refresh, deadline, clock
        self.reason = None

    def time_left(self):
        return self.deadline is None or self.clock() < self.deadline

    def __call__(self):
        if not self.time_left():
            self.reason = "time limit reached"
            return False
        if not self.refresh():
            self.reason = "lost the run lock"
            logger.warning("[VOD-MERGE] enrichment lost its run lock -- another "
                           "run may be active, so this one is stopping")
            return False
        return True


def _stop_reason(heartbeat):
    return getattr(heartbeat, "reason", None) or "lost the run lock"


_LOOKUP_SUMS = ("fetched", "got_essentials", "empty", "errors", "lookup_skipped",
                "held")
_MEASURE_SUMS = ("probed", "gained", "nothing", "errors", "no_url",
                 "dv_checked", "dv_found", "dv_no_fallback", "bad_streams",
                 "held", "dead")


def _attempted(result):
    """Copies a batch actually tried. Not `no_url`: those are never stamped,
    so counting them as progress would let a run re-pick them for ever."""
    look = result.get("lookup") or {}
    meas = result.get("measure") or {}
    ep = result.get("episodes") or {}
    return (sum(look.get(k, 0) for k in ("fetched", "empty", "errors"))
            + meas.get("probed", 0) + meas.get("errors", 0)
            + ep.get("probed", 0) + ep.get("errors", 0))


def run_batches(batch, time_left, max_batches=MAX_NIGHTLY_BATCHES):
    """Repeat `batch(skip_accounts)` for a nightly run. -> totals with `ended`.

    Pure apart from `batch`. Stops when the time is up, when a batch made no
    progress (backlog done, or all that is left is on busy providers -- the
    status says which), when anything stopped a batch early, or when the
    wanted set was refused. Providers whose breaker tripped stay skipped for
    the rest of the night.
    """
    totals = {"lookup": {k: 0 for k in _LOOKUP_SUMS},
              "measure": {k: 0 for k in _MEASURE_SUMS},
              "batches": 0}
    busy, broken, skip = set(), set(), set()
    down, look_broken, silent = set(), set(), set()
    why, broken_why = {}, {}
    measured = False
    ep_tot = None
    ended = "safety limit on batches reached"
    for _ in range(max_batches):
        if not time_left():
            ended = "time limit reached"
            break
        res = batch(set(skip))
        totals["batches"] += 1
        look = res.get("lookup") or {}
        meas = res.get("measure")
        for k in _LOOKUP_SUMS:
            totals["lookup"][k] += look.get(k, 0)
        down.update(look.get("down") or ())
        look_broken.update(look.get("broken") or ())
        silent.update(look.get("not_describing") or ())
        skip.update(look.get("broken_ids") or ())
        if meas is not None:
            measured = True
            for k in _MEASURE_SUMS:
                totals["measure"][k] += meas.get(k, 0)
            busy.update(meas.get("busy") or ())
            for k, v in (meas.get("why") or {}).items():
                why[k] = why.get(k, 0) + v
            broken_why.update(meas.get("broken_why") or {})
            down.update(meas.get("down") or ())
            broken.update(meas.get("broken") or ())
            skip.update(meas.get("broken_ids") or ())
        ep = res.get("episodes")
        if ep is not None:
            if ep_tot is None:
                ep_tot = {k: 0 for k in _MEASURE_SUMS}
                ep_tot.update({"why": {}, "busy": set(), "broken": set(),
                               "broken_why": {}, "down": set()})
            for k in _MEASURE_SUMS:
                ep_tot[k] += ep.get(k, 0)
            for k, v in (ep.get("why") or {}).items():
                ep_tot["why"][k] = ep_tot["why"].get(k, 0) + v
            ep_tot["busy"].update(ep.get("busy") or ())
            ep_tot["broken"].update(ep.get("broken") or ())
            ep_tot["broken_why"].update(ep.get("broken_why") or {})
            ep_tot["down"].update(ep.get("down") or ())
            skip.update(ep.get("broken_ids") or ())
            for k in ("aborted", "scope"):
                if ep.get(k):
                    ep_tot[k] = ep[k]
        if look.get("aborted"):
            totals["lookup"]["aborted"] = look["aborted"]
            # With episodes still making progress, a refused wanted set only
            # stops the movie part; the episodes carry on.
            if not (ep and (ep.get("probed", 0) + ep.get("errors", 0))):
                ended = "nothing done -- %s" % look["aborted"]
                break
        stopped = (look.get("stopped") or (meas or {}).get("stopped")
                   or (ep or {}).get("stopped"))
        if stopped:
            ended = stopped
            break
        if not _attempted(res):
            # Judged on THIS batch: a provider busy at 01:00 and free by 02:00
            # must not make a finished backlog read as blocked.
            blocked = ((meas or {}).get("busy") or (meas or {}).get("down")
                       or look.get("down") or (ep or {}).get("busy")
                       or (ep or {}).get("down") or skip)
            ended = ("the rest is on providers that are busy or not answering"
                     if blocked else "nothing left to try")
            break
    totals["lookup"]["down"] = sorted(down)
    totals["lookup"]["broken"] = sorted(look_broken)
    totals["lookup"]["not_describing"] = sorted(silent)
    if not measured:
        totals.pop("measure")
    else:
        totals["measure"]["busy"] = sorted(busy)
        totals["measure"]["why"] = why
        totals["measure"]["broken_why"] = broken_why
        totals["measure"]["broken"] = sorted(broken)
    if ep_tot is not None:
        for k in ("busy", "broken", "down"):
            ep_tot[k] = sorted(ep_tot[k])
        totals["episodes"] = ep_tot
    totals["ended"] = ended
    return totals


# Rough per-copy costs for the nights estimate: a lookup is one light request
# (about a second with the default spacing), a measurement a few seconds of
# reading. Spacing settings are added on top. An estimate to disclose the size
# of a backlog, not a promise.
LOOKUP_EST_S = 1.0
PROBE_EST_S = 6.0


# Fewest answered lookups before an account's own yield is trusted for the
# projection. Below it, assume every lookup leads to a measurement -- the
# pessimistic answer, which is the safe one for a disclosure.
YIELD_SAMPLE = 20


def projected_measures(slot):
    """Pure. Measurements one account still needs: what is waiting now, the
    4K checks, and what its pending lookups will leave unfilled at the rate
    its lookups have actually filled copies so far."""
    answered, full = slot.get("answered", 0), slot.get("full", 0)
    fill = (full / float(answered)) if answered >= YIELD_SAMPLE else 0.0
    future = slot.get("need", 0) * (1.0 - fill)
    return slot.get("measure", 0) + slot.get("dv", 0) + future


def estimate_nights(per_account, cfg, ahead=None):
    """Pure. Nights the backlog needs at the current settings, or None when
    nightly enrichment is off. Rounded up; 0 when nothing is left.

    `ahead` is {account: episode copies waiting to be measured}. Episodes go
    first in every batch, on the same provider lanes, so the movies finish
    only after them.

    Lookups run one after another, so their time adds up. Measuring runs one
    lane per provider side by side, so its time is the BUSIEST provider's, not
    the sum. Future measuring is projected from each account's own lookups --
    the old estimate counted only what was visible, and on a fresh wanted set
    nothing is measurable until its lookups have run.
    """
    if not cfg.get("enrich_nightly"):
        return None
    per_lookup = LOOKUP_EST_S + cfg.get("enrich_delay_ms", 0) / 1000.0
    per_probe = PROBE_EST_S + cfg.get("probe_delay_ms", 0) / 1000.0
    lookups = sum(v.get("need", 0) for v in per_account.values()) * per_lookup
    probes = 0.0
    if cfg.get("probe_movies"):
        ahead = ahead or {}
        probes = max([(projected_measures(per_account[n]) if n in per_account
                       else 0) + ahead.get(n, 0)
                      for n in set(per_account) | set(ahead)] or [0])
    secs = lookups + probes * per_probe
    window = max(1, cfg.get("enrich_minutes") or DEFAULT_ENRICH_MINUTES) * 60
    return int(-(-secs // window))


def estimate_episode_nights(per_account, cfg):
    """Pure. Nights the episode backlog alone needs, or None when nightly
    enrichment or ffprobe is off. Episodes go first, so this stands on its
    own. Lanes run side by side: the busiest provider sets the pace."""
    if not (cfg.get("enrich_nightly") and cfg.get("probe_movies")):
        return None
    per_probe = PROBE_EST_S + cfg.get("probe_delay_ms", 0) / 1000.0
    load = max([v.get("measure", 0) + v.get("dv", 0)
                for v in per_account.values()] or [0])
    window = max(1, cfg.get("enrich_minutes") or DEFAULT_ENRICH_MINUTES) * 60
    return int(-(-(load * per_probe) // window))


def _run_enrichment(nightly=False):
    """Shared body of the manual and nightly runs: one lock, one record."""
    import uuid
    from django.utils import timezone

    started = timezone.now().isoformat()
    try:
        client = _redis_client()
        cfg = _load_config(force=True)
        ttl = run_lock_ttl(max(cfg["probe_delay_ms"], cfg["enrich_delay_ms"]))
        deadline = (time.time() + cfg["enrich_minutes"] * 60) if nightly else None

        def work(refresh):
            guard = RunGuard(refresh, deadline=deadline)
            write_run_status({"state": "running", "started_at": started,
                              "nightly": nightly})

            def one_batch(skip_accounts=None):
                return batch_with_episodes(
                    episodes_wanted(cfg), cfg["enrich_movies"],
                    lambda skip: probe_episodes_impl(heartbeat=guard,
                                                     skip_accounts=skip),
                    lambda skip: enrich_run_impl(
                        cfg["probe_movies"], enrich_movies_impl,
                        probe_movies_impl, heartbeat=guard,
                        skip_accounts=skip),
                    skip_accounts)

            if not nightly:
                return one_batch()
            return run_batches(one_batch, guard.time_left)

        ran, stats = run_locked(client, uuid.uuid4().hex, ttl, work)
    except Exception as exc:
        logger.exception("[VOD-MERGE] enrichment run failed")
        write_run_status({"state": "failed", "started_at": started,
                          "finished_at": timezone.now().isoformat(),
                          "nightly": nightly, "error": str(exc)})
        return "Error: %s" % (exc,)
    if not ran:
        # Deliberately leaves the status record alone: it describes the run
        # that IS in progress, and overwriting it would hide that run.
        logger.info("[VOD-MERGE] enrichment not started -- another run is "
                    "in progress")
        return {"skipped": "another enrichment run is in progress"}
    logger.info("[VOD-MERGE] enrichment run%s: %s",
                " (nightly)" if nightly else "", stats)
    write_run_status({"state": "finished", "started_at": started,
                      "finished_at": timezone.now().isoformat(),
                      "nightly": nightly, "result": stats})
    return stats


@shared_task(name=ENRICH_TASK_PATH)
def run_enrichment():
    """Background entry point for 'Enrich now': one batch, each step bounded
    by its per-run limit."""
    return _run_enrichment(nightly=False)


@shared_task(name=ENRICH_NIGHTLY_TASK_PATH)
def run_nightly_enrichment():
    """Beat entry point: batches until the backlog is done or the time limit.

    Re-reads the switch when it fires. The timer itself is only rewritten on
    Enable or a restart, so without this check turning the feature off would
    not take effect until then.
    """
    cfg = _load_config(force=True)
    if not (cfg["enrich_nightly"] and enrichment_wanted(cfg)):
        logger.info("[VOD-MERGE] nightly enrichment fired but is switched off "
                    "-- doing nothing")
        return {"skipped": "nightly enrichment is off"}
    return _run_enrichment(nightly=True)


def episodes_wanted(cfg):
    """Pure. Is episode enrichment on? It is measuring only, so it also needs
    the stream-probing switch."""
    return (cfg.get("episode_mode", EPISODE_MODE_OFF) != EPISODE_MODE_OFF
            and bool(cfg.get("probe_movies")))


def enrichment_wanted(cfg):
    """Pure. Is there any enrichment to run: movies, episodes, or both?"""
    return bool(cfg.get("enrich_movies")) or episodes_wanted(cfg)


def enqueue_enrichment(cfg=None):
    """-> (started, message). Queues an enrichment run; NEVER works inline.

    The busy check here only produces a better message. The task re-checks
    under its own lock, which is what actually prevents overlap.
    """
    cfg = cfg or _load_config(force=True)
    if not enrichment_wanted(cfg):
        return False, "enrichment is off"
    try:
        if _redis_client().exists(RUN_LOCK_KEY):
            return False, "an enrichment run is already in progress"
    except Exception:
        pass
    queue = cfg["schedule_queue"]
    run_enrichment.apply_async(queue=queue)
    return True, "started on queue %r" % (queue,)


# A first run against a large untagged provider can produce thousands of
# actionable entries. All of them belong in the JSON file -- that is what the UI
# message points at -- but shipping the whole list back inside the action's API
# response bloats it for no benefit, since the popup only ever shows a sample.
# So: write the file first, then trim the copy that goes back to the caller.
RESPONSE_MATCH_CAP = 200


def trim_matches(report, cap: int = RESPONSE_MATCH_CAP):
    """Shallow copy of `report` with `matches` truncated for the API response.

    Pure, and deliberately non-mutating: the caller has already written the full
    report to disk by this point, and reusing the same dict would truncate the
    thing it just wrote if that ever changed order.
    """
    matches = (report or {}).get("matches")
    if not isinstance(matches, list) or cap <= 0 or len(matches) <= cap:
        return report
    trimmed = dict(report)
    trimmed["matches"] = matches[:cap]
    trimmed["matches_total"] = len(matches)
    trimmed["matches_truncated"] = True
    return trimmed


# --------------------------------------------------------------------------- #
# Protection: core's destructive movie merge
# --------------------------------------------------------------------------- #
# `handle_movie_id_conflicts` (apps/vod/tasks.py) runs when an on-demand
# `refresh_movie_advanced_data` finds a tmdb in the provider's detail that
# already belongs to a DIFFERENT Movie row. Its policy is to keep the movie being
# refreshed and DELETE the pre-existing one, which is backwards on this path: the
# movie being refreshed is the freshly-minted orphan (the listing had no id, so
# it keyed by name+year and `lookup_by_name_year` cannot see the tmdb-bearing
# canonical), while the row it deletes is the canonical holding most of the
# relations, the better name, and the uuid downstream tools have indexed.
#
# It can also abort part-way. To dodge the partial unique index it first nulls
# the canonical's tmdb in a standalone write with no surrounding transaction; if
# any id-less row already occupies that (name, year) -- which is exactly the
# duplicate being healed whenever the names match -- Postgres rejects it, the
# error is swallowed into a return string, and `detailed_fetched` never flips, so
# the relation re-fetches and re-fails forever.
#
# We replace it with the direction the CALLER already implements: repoint the
# relation onto the existing row and return True. `refresh_movie_advanced_data`
# has an `if relation_updated:` branch for exactly this, unreachable today only
# because the function returns False on every path.
#
# DELIBERATELY MINIMAL -- we do NOT call core's `merge_movie_data`. Three
# reasons. The canonical is by construction the better-populated row, so there is
# little to copy up. The orphan's listing-derived content is already stored on
# the relation itself. And `merge_movie_data` writes ids: `tmdb_id`/`imdb_id` are
# BOTH unique (per language from 0.33.0), and its
# `elif source_movie.imdb_id: target_movie.imdb_id = source_movie.imdb_id`
# branch saves the target while the source still holds that same unique imdb --
# a collision of its own, separate from the two defects above. A single FK update
# writes no ids at all, so no uniqueness constraint is reachable and the whole
# IntegrityError class disappears rather than being handled.
#
# Note `relation` is an UNUSED parameter in core's version; ours needs it, so a
# missing one degrades to "do nothing" rather than to core's deletion.

PROTECT_NOOP = "noop"          # nothing conflicts -- let core proceed untouched
PROTECT_SAME = "same"          # the holder IS the current row; core no-ops too
PROTECT_REPOINT = "repoint"    # another row holds it -- repoint, do not delete

DEFAULT_PROTECT_MERGES = True  # a data-loss bug; on unless deliberately disabled


def decide_conflict(current_id, tmdb_holder_id, imdb_holder_id, has_relation):
    """Pure: what to do about an id conflict. Returns (action, target_id).

    Mirrors core's preference for the TMDB match over the IMDB one. Pure so the
    decision is testable without a database; the caller does the queries.
    """
    holder = tmdb_holder_id if tmdb_holder_id is not None else imdb_holder_id
    if holder is None:
        return PROTECT_NOOP, None
    if holder == current_id:
        return PROTECT_SAME, None
    if not has_relation:
        # No relation to repoint. Core would delete the canonical here; doing
        # nothing is strictly safer, and the next refresh retries.
        return PROTECT_NOOP, None
    return PROTECT_REPOINT, holder


def patched_handle_movie_id_conflicts(current_movie, relation,
                                      tmdb_id_to_set, imdb_id_to_set,
                                      *args, **kwargs):
    """Non-destructive replacement for core's `handle_movie_id_conflicts`.

    This is the one wrapper here that REPLACES core rather than wrapping it:
    when protection is on, the original never runs. So it carries the most
    signature risk of the four -- any parameter core grows is one that NOTHING
    honors unless this function is taught to.

    ⚠ The instinct for a replace-shaped wrapper is "when in doubt, defer to
    core". That is WRONG here, because core's behavior on this path is the bug
    we exist to prevent: deferring on an argument we do not recognize would
    reinstate the destructive merge. So we keep protecting and log loudly
    instead -- see `_note_unexpected_args`. The extras are still forwarded on
    the one path that does delegate, below.
    """
    _note_unexpected_args("handle_movie_id_conflicts", args, kwargs)

    try:
        cfg = _load_config()
        if not cfg["protect_merges"]:
            if _orig_handle_movie_id_conflicts is not None:
                return _orig_handle_movie_id_conflicts(
                    current_movie, relation, tmdb_id_to_set, imdb_id_to_set,
                    *args, **kwargs)
            return current_movie, False

        # Imported here rather than at the top of the function for two reasons:
        # the delegate path above needs neither, and keeping them INSIDE the
        # try means the fail-closed promise below actually covers them. An
        # ImportError used to escape the very handler that exists to guarantee
        # we never fall through to core's destructive version.
        from django.db import transaction
        from apps.vod.models import Movie

        # From 0.33.0 a tmdb can be held once per language; core scopes its
        # own lookup to the refreshed row's language, and so do we, or a
        # relation could be repointed onto another language's row.
        language = getattr(current_movie, "language", None)
        scope = ({"language": language}
                 if isinstance(language, str) and has_language(Movie) else {})

        def holder(field, value):
            if not value:
                return None
            row = (Movie.objects.filter(**{field: value}, **scope)
                   .values("id").first())
            return row["id"] if row else None

        action, target_id = decide_conflict(
            getattr(current_movie, "id", None),
            holder("tmdb_id", tmdb_id_to_set),
            holder("imdb_id", imdb_id_to_set),
            getattr(relation, "id", None) is not None,
        )

        if action != PROTECT_REPOINT:
            return current_movie, False

        target = Movie.objects.filter(id=target_id).first()
        if target is None:                       # raced away; let core's caller
            return current_movie, False          # try again next refresh

        with transaction.atomic():
            relation.movie = target
            relation.save(update_fields=["movie"])

        logger.info(
            "[VOD-MERGE] prevented destructive merge: kept canonical movie %s "
            "%r, repointed relation %s off orphan movie %s %r",
            target.id, target.name, relation.id,
            getattr(current_movie, "id", None),
            getattr(current_movie, "name", None),
        )
        try:
            _append_log([{
                "ts": time.time(),
                "action": PROTECTED,
                "tier": TIER_PROTECT,
                "kind": "movie",
                "account": getattr(
                    getattr(relation, "m3u_account", None), "name", None),
                "stream_id": str(getattr(relation, "stream_id", "") or "") or None,
                "name": getattr(current_movie, "name", None),
                "tmdb_id": tmdb_id_to_set or imdb_id_to_set,
                "previous_movie_id": getattr(current_movie, "id", None),
                "canonical_id": target.id,
                "canonical_uuid": str(target.uuid) if getattr(target, "uuid", None) else None,
                "creates_new_row": False,
            }])
        except Exception:
            logger.exception("[VOD-MERGE] could not log a prevented merge")

        return target, True

    except Exception:
        # Fail CLOSED on this one, unlike the injection path: returning
        # (current, False) makes core set the id itself, which is the benign
        # branch. Never fall through to core's destructive version on error.
        logger.exception(
            "[VOD-MERGE] merge protection failed; taking no action")
        return current_movie, False


# --------------------------------------------------------------------------- #
# Protection: essential detail dropped by a core refresh
# --------------------------------------------------------------------------- #
# `refresh_movie_advanced_data` stores the provider's detail payload with
# `relation_custom_props['detailed_info'] = cleaned_info` -- a WHOLE-DICT
# replacement of that sub-payload (v0.30.0 apps/vod/tasks.py:2361). Other
# top-level keys survive, ours included, because it mutates the surrounding
# dict; but everything previously inside `detailed_info` is gone unless the new
# payload repeats it.
#
# Providers are not consistent between calls. One that returned a full ffprobe
# block on Monday can return plot and genre only on Tuesday, and the second
# response silently erases the first. Three keys are worth more than the
# payload they arrive in:
#
#   tmdb_id  -- the detail tier's entire signal. Lose it and a movie this
#               plugin could have merged goes back to unmergeable, with no
#               error anywhere.
#   video    -- resolution and codec, the ground truth for quality ranking.
#   audio    -- codec and channel count, which has no fallback at all
#               downstream: absent means "no opinion", so a dropped audio
#               block does not degrade a comparison, it silently removes one.
#
# We therefore let core write whatever it likes and then put back only the
# essential keys its write DROPPED. The provider still wins wherever it
# supplied a value -- this never overwrites real data with older data, it only
# refills a hole.
#
# Note this is the mirror image of the reason we stopped writing core's fields
# above. There, core's field is the signal and we must not touch it. Here,
# core's write is the hazard and we repair after it. Both follow from the same
# rule about not confusing the two writers.
#
# Cost is near zero in the case that motivated it: a relation with no stored
# detail has nothing to lose, so a bulk pass over fresh relations pays one
# extra SELECT each and never writes.

ESSENTIAL_DETAIL_KEYS = ("tmdb_id", "video", "audio")

DEFAULT_PRESERVE_DETAIL = True


def _is_blank_detail_value(value) -> bool:
    """Blank in the sense core's own cleaner uses -- plus the empty dict.

    `clean_custom_properties` drops None, '' and [], so those never reach
    storage. It does NOT drop `{}`, so an empty `video` block survives the
    clean and lands looking like data. Treat it as absent too, or the guard
    would consider a hole already filled.
    """
    if value is None or value == "" or value == [] or value == {}:
        return True
    if isinstance(value, list) and all(v is None or v == "" for v in value):
        return True
    return False


def _is_blank_essential(key, value) -> bool:
    if _is_blank_detail_value(value):
        return True
    # Providers spell "no id" several ways; the detail tier already knows them.
    return key == "tmdb_id" and str(value).strip().lower() in _BLANK_IDS


def restore_essential(old_detail, new_detail):
    """Carry essential keys a fresh detail payload dropped back over it.

    Returns `(detail, restored_keys)`. Pure, so the policy is testable with no
    database: the caller does the reads and the write.
    """
    old = old_detail if isinstance(old_detail, dict) else {}
    new = new_detail if isinstance(new_detail, dict) else {}
    if not old:
        return new, []

    merged = dict(new)
    restored = []
    for key in ESSENTIAL_DETAIL_KEYS:
        was = old.get(key)
        if _is_blank_essential(key, was):
            continue                      # nothing worth keeping to begin with
        if not _is_blank_essential(key, merged.get(key)):
            continue                      # the provider supplied one; it wins
        merged[key] = was
        restored.append(key)
    return merged, restored


def _read_stored_detail(relation_id):
    """The relation's current `detailed_info`, or None.

    A separate query, so the dict returned here is a separate object from the
    one core loads and mutates -- no aliasing, no copy needed.
    """
    from apps.vod.models import M3UMovieRelation

    props = (
        M3UMovieRelation.objects.filter(id=relation_id)
        .values_list("custom_properties", flat=True).first()
    )
    detail = (props or {}).get("detailed_info")
    return detail if isinstance(detail, dict) else None


def _restore_dropped_detail(relation_id, before) -> list:
    """Put back any essential key core's write dropped. Returns what it put."""
    from apps.vod.models import M3UMovieRelation

    if not before:
        return []

    rel = (
        M3UMovieRelation.objects.filter(id=relation_id)
        .select_related("m3u_account", "movie").first()
    )
    if rel is None:
        return []

    props = rel.custom_properties or {}
    after = props.get("detailed_info")
    if not isinstance(after, dict):
        # Core skipped, or its payload was empty and it left ours in place.
        return []

    merged, restored = restore_essential(before, after)
    if not restored:
        return []

    props["detailed_info"] = merged
    rel.custom_properties = props
    rel.save(update_fields=["custom_properties"])

    logger.info(
        "[VOD-MERGE] restored detail dropped by a core refresh: rel=%s keys=%s",
        relation_id, restored,
    )
    try:
        _append_log([{
            "ts": time.time(),
            "action": PRESERVED,
            "tier": TIER_PRESERVE,
            "kind": "movie",
            "account": getattr(
                getattr(rel, "m3u_account", None), "name", None),
            "stream_id": str(getattr(rel, "stream_id", "") or "") or None,
            "name": getattr(getattr(rel, "movie", None), "name", None),
            "tmdb_id": merged.get("tmdb_id"),
            "restored": restored,
            "creates_new_row": False,
        }])
    except Exception:
        logger.exception("[VOD-MERGE] could not log a restored detail payload")
    return restored


def patched_refresh_movie_advanced_data(m3u_movie_relation_id,
                                        force_refresh=False, *args, **kwargs):
    """Run core's refresh, then repair the essential keys its write dropped.

    Fails OPEN, and deliberately not like `patched_handle_movie_id_conflicts`.
    That one fails closed because the thing it replaces is destructive, so
    falling through would do the damage. Here there is nothing destructive to
    fall through to: core's refresh is a feature a user is waiting on, and a
    fault in our guard must not cost them the fetch. The original is called
    exactly once whatever happens, and its return value is passed back
    untouched.

    Signature risk sits in the middle of the four. Core still runs, so a new
    parameter is honored by core -- but this wrapper REPAIRS core's write
    afterwards, and a parameter that made core deliberately write LESS (a
    partial or lightweight refresh, say) would have us refilling keys core
    meant to omit, fighting its intent rather than repairing an accident. We
    cannot currently tell "the provider dropped this" from "core chose not to
    write it", so `_note_unexpected_args` flags the case for a human.
    """
    original = _orig_refresh_movie_advanced_data
    if original is None:                 # not installed; nothing to delegate to
        return None

    _note_unexpected_args("refresh_movie_advanced_data", args, kwargs)

    before = None
    guard = False
    try:
        guard = _load_config()["preserve_detail"]
        if guard:
            before = _read_stored_detail(m3u_movie_relation_id)
    except Exception:
        logger.exception(
            "[VOD-MERGE] could not snapshot detail for rel=%s; the refresh "
            "proceeds unguarded", m3u_movie_relation_id)
        guard = False

    # force_refresh passed POSITIONALLY on purpose: if core grows a third
    # parameter, `*args` then lands in the right slot. Passing it by keyword
    # ahead of `*args` would collide the moment a positional extra appeared.
    result = original(m3u_movie_relation_id, force_refresh, *args, **kwargs)

    if guard and before:
        try:
            _restore_dropped_detail(m3u_movie_relation_id, before)
        except Exception:
            logger.exception(
                "[VOD-MERGE] could not restore dropped detail for rel=%s",
                m3u_movie_relation_id)
    return result


# --------------------------------------------------------------------------- #
# Protection: a catalog-wide delete triggered by an empty listing
# --------------------------------------------------------------------------- #
# `refresh_vod_content` ends every scan with
# `cleanup_orphaned_vod_content(account_id=..., scan_start_time=...)`, and that
# runs with `stale_days=0`, so the cutoff is the scan's own start: any relation
# not re-stamped DURING the scan is stale and is deleted. Then a second,
# DELIBERATELY UNSCOPED pass deletes every Movie left with no relations from any
# account.
#
# That is correct only while "the scan did not see it" implies "the provider no
# longer has it". When a provider's movie endpoint returns an EMPTY list, the
# scan sees nothing, so every relation on the account is stale and the whole
# catalog goes -- along with every title that account was the sole source for.
# The rows come back on the next good scan with NEW primary keys, which is an id
# churn for every downstream consumer.
#
# Core guards the equivalent case one layer up: `refresh_categories` returning
# nothing aborts the refresh "to preserve existing category selections". The
# same reasoning was never applied to the movie and series lists.
#
# Observed live: an empty movie listing deleted an entire account's movie
# relations and thousands of Movie rows in one scheduled refresh, while series
# in the same run processed normally.
#
# We do NOT try to repair or second-guess the cleanup -- we refuse it outright
# for that scan and let the next one do it. A deferred cleanup costs some stale
# rows for a day; the alternative costs the catalog.

DEFAULT_PROTECT_PRUNE = True


def decide_prune(counts):
    """Pure: should core's cleanup be allowed to run? -> (allow, reason).

    `counts` maps a content type to `(total, seen)` for one account, where
    `seen` is the number of that account's relations that would SURVIVE core's
    staleness filter. Refuse when a content type has relations and the scan
    re-stamped none of them, because that is the empty-listing signature and
    nothing else produces it.

    Deliberately ZERO-seen only, not a ratio. A ratio threshold would also catch
    a listing that came back 90% short, but a genuinely shrinking catalog
    would then be refused for ever -- the stale rows keep the total high, so the
    ratio never recovers and the cleanup deadlocks. Zero-seen has no such state:
    one good scan clears it. The short-listing case is left to upstream.
    """
    for kind in sorted(counts):
        total, seen = counts[kind]
        if total and not seen:
            return False, "%s: %d relations exist, none seen in this scan" % (
                kind, total)
    return True, None


def _prune_counts(account_id, cutoff):
    """(total, surviving) relation counts per content type for one account."""
    from apps.vod.models import M3UMovieRelation, M3USeriesRelation

    counts = {}
    for kind, model in (("movie", M3UMovieRelation), ("series", M3USeriesRelation)):
        qs = model.objects.filter(m3u_account_id=account_id)
        total = qs.count()
        counts[kind] = (total, qs.filter(last_seen__gte=cutoff).count() if total else 0)
    return counts


def patched_cleanup_orphaned_vod_content(stale_days=0, scan_start_time=None,
                                         account_id=None, *args, **kwargs):
    """Refuse core's cleanup when the scan that preceded it saw nothing.

    Only the per-account, per-scan call is assessed -- the path the failure
    occurs on. An unscoped or timestamp-less call cannot be evaluated against a
    scan at all, so it is delegated untouched.

    Fails OPEN, unlike `patched_handle_movie_id_conflicts`. That one replaces
    core because core's behavior there IS the bug; here core's cleanup is
    normally correct and only catastrophic under one condition, so an error in
    our own check is not evidence that condition holds. Permanently disabling a
    correct cleanup on a bug of ours would be its own slow data problem, and the
    counts we need are two trivial queries -- if those fail, core's much larger
    ones were not going to succeed either.
    """
    _note_unexpected_args("cleanup_orphaned_vod_content", args, kwargs)

    original = _orig_cleanup_orphaned_vod_content
    if original is None:
        return None

    def _delegate():
        return original(stale_days, scan_start_time, account_id, *args, **kwargs)

    try:
        if not _load_config()["protect_prune"]:
            return _delegate()
        if account_id is None or scan_start_time is None:
            return _delegate()

        from datetime import timedelta

        # Mirror core's own cutoff exactly, so "seen" means precisely "would
        # survive core's filter" rather than an approximation of it.
        cutoff = scan_start_time - timedelta(days=stale_days or 0)
        counts = _prune_counts(account_id, cutoff)
        allow, reason = decide_prune(counts)
        if allow:
            return _delegate()
    except Exception:
        logger.exception(
            "[VOD-MERGE] prune guard could not evaluate account %s; allowing "
            "core cleanup to proceed", account_id)
        return _delegate()

    logger.warning(
        "[VOD-MERGE] REFUSED core VOD cleanup for account %s -- %s. An empty "
        "provider listing would have deleted the account's relations and every "
        "title it solely supplies. Cleanup will run on the next scan that sees "
        "content.", account_id, reason,
    )
    try:
        _append_log([{
            "ts": time.time(),
            "action": PRUNE_BLOCKED,
            "tier": TIER_PRUNE,
            "kind": "movie",
            "account": str(account_id),
            "stream_id": None,
            "name": None,
            "tmdb_id": None,
            "reason": reason,
            "counts": {k: list(v) for k, v in sorted(counts.items())},
            "creates_new_row": False,
        }])
    except Exception:
        logger.exception("[VOD-MERGE] could not log a refused cleanup")

    # Returned as core's own result string, so the refusal appears in core's
    # `VOD cleanup completed: ...` line even where our logger is silenced.
    return ("Skipped by dispatcharr_vod_merge: %s -- refusing to delete an "
            "entire catalog after a scan that saw nothing" % reason)


def _refresh_binding_sites():
    """Every module namespace holding its own reference to core's refresh.

    Module-attribute patching only reaches a caller that looks the name up at
    CALL time. `apps/output/views.py` imports it inside the function, so it
    does. `apps/vod/api_views.py` imports it at module level, binding whatever
    the attribute pointed at when api_views was first imported -- so patching
    `apps.vod.tasks` alone reaches that caller only when api_views is imported
    after us. At boot it is, because the URLconf loads lazily; on an
    enable-without-restart it is not, and the UI movie-open path would keep
    calling the unguarded original.

    So patch both. api_views is only touched when already imported: importing
    it ourselves during startup would drag the whole API layer in early, for a
    module that is about to be imported anyway.
    """
    import sys
    from apps.vod import tasks as vod_tasks

    sites = [vod_tasks]
    api_views = sys.modules.get("apps.vod.api_views")
    if api_views is not None and hasattr(api_views,
                                         "refresh_movie_advanced_data"):
        sites.append(api_views)
    return sites


def _plugin_file(name: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), name)


def _write_json_file(name: str, payload) -> str:
    """Dump a report beside the plugin. The UI truncates long action output, so
    anything worth reading in full gets a file too."""
    path = _plugin_file(name)
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True, default=str)
    except Exception:
        logger.exception("[VOD-MERGE] could not write %s", name)
    return path


def _debug_file_path() -> str:
    return _plugin_file("series_status.json")


def write_series_status_file(payload) -> str:
    return _write_json_file("series_status.json", payload)


def write_log_file(payload) -> str:
    return _write_json_file("injection_log.json", payload)


def write_movie_status_file(payload) -> str:
    return _write_json_file("movie_status.json", payload)


# The last enrichment run lives in its own CoreSettings row, NOT in a file beside
# the plugin: uploading a new zip replaces the plugin folder's contents, so a
# file there is erased by every upgrade -- which is how the first version of
# this lost its record.
RUN_STATUS_KEY = "dispatcharr_vod_merge_enrich_run"
RUN_STATUS_NAME = "Dispatcharr VOD Merge - last enrichment run"


def write_run_status(payload) -> None:
    try:
        from core.models import CoreSettings
        CoreSettings.objects.update_or_create(
            key=RUN_STATUS_KEY,
            defaults={"name": RUN_STATUS_NAME,
                      "value": json.loads(json.dumps(payload, default=str))})
    except Exception:
        # A missing report is not worth failing a run over.
        logger.exception("[VOD-MERGE] could not record the enrichment run")


def read_run_status():
    """The last background enrichment run, or None if there has not been one."""
    try:
        from core.models import CoreSettings
        row = (CoreSettings.objects.filter(key=RUN_STATUS_KEY)
               .values("value").first())
    except Exception:
        return None
    val = (row or {}).get("value")
    return val if isinstance(val, dict) else None


# --------------------------------------------------------------------------- #
# Install / uninstall
# --------------------------------------------------------------------------- #

def _wrap(module, attr_name, replacement):
    """Swap `module.attr_name` for `replacement`, returning the original.

    Idempotent: re-installing over an already-installed wrapper keeps the FIRST
    original, so a reload cannot end up wrapping a wrapper.
    """
    current = getattr(module, attr_name)
    original = None if getattr(current, _PATCH_TAG, False) else current
    # Nothing in core dispatches these via Celery today, but keep `.delay` /
    # `.apply_async` reachable through the wrapper in case that ever changes.
    for extra in ("delay", "apply_async", "name"):
        if hasattr(current, extra) and not hasattr(replacement, extra):
            try:
                setattr(replacement, extra, getattr(current, extra))
            except Exception:
                pass
    setattr(replacement, _PATCH_TAG, True)
    setattr(module, attr_name, replacement)
    return original


def install(manage_schedule=None) -> bool:
    """Wrap the series and movie batch processors. Idempotent and reload-safe.

    manage_schedule: True -> also create/refresh the beat schedule (on enable);
    None -> only touch it in the master process at import, so a restart
    re-establishes it without every worker racing on the same row.
    """
    global _orig_process_series_batch, _orig_process_movie_batch
    global _orig_handle_movie_id_conflicts, _orig_refresh_movie_advanced_data
    global _orig_cleanup_orphaned_vod_content
    global _ACTIVE

    try:
        from apps.vod import tasks as vod_tasks
    except Exception as exc:
        logger.error("[VOD-MERGE] could not import apps.vod.tasks: %s", exc)
        return False

    for fn in ("process_series_batch", "process_movie_batch"):
        if not hasattr(vod_tasks, fn):
            logger.error("[VOD-MERGE] tasks.%s missing -- not patching.", fn)
            return False

    try:
        original = _wrap(vod_tasks, "process_series_batch", patched_process_series_batch)
        if original is not None:
            _orig_process_series_batch = original
        original = _wrap(vod_tasks, "process_movie_batch", patched_process_movie_batch)
        if original is not None:
            _orig_process_movie_batch = original

        # Separate from the batch wrappers, and separately reported: this one
        # matters in the uWSGI REQUEST workers (both callers of
        # refresh_movie_advanced_data are inline), whereas the batch wrappers
        # matter in the Celery children that run the scan. Absent = no
        # protection rather than broken merging, so it must not fail install.
        protect = False
        if hasattr(vod_tasks, "handle_movie_id_conflicts"):
            original = _wrap(vod_tasks, "handle_movie_id_conflicts",
                             patched_handle_movie_id_conflicts)
            if original is not None:
                _orig_handle_movie_id_conflicts = original
            protect = True
        else:
            logger.warning(
                "[VOD-MERGE] tasks.handle_movie_id_conflicts missing -- merge "
                "protection NOT installed (upstream may have changed it)")

        # Same treatment, and the same reason it must not fail the install:
        # absent = detail is unguarded, not = merging is broken. Patched in
        # every namespace that binds it, which is more than one.
        preserve = 0
        if hasattr(vod_tasks, "refresh_movie_advanced_data"):
            for site in _refresh_binding_sites():
                original = _wrap(site, "refresh_movie_advanced_data",
                                 patched_refresh_movie_advanced_data)
                if original is not None:
                    _orig_refresh_movie_advanced_data = original
                preserve += 1
        else:
            logger.warning(
                "[VOD-MERGE] tasks.refresh_movie_advanced_data missing -- "
                "detail preservation NOT installed (upstream may have "
                "changed it)")

        # Third protective patch, same treatment: absent means the catalog is
        # unguarded against an empty listing, not that merging is broken.
        # Single call site, in this module, resolved as a global at call time --
        # so unlike `refresh_movie_advanced_data` this needs no binding-site
        # sweep.
        prune = False
        if hasattr(vod_tasks, "cleanup_orphaned_vod_content"):
            original = _wrap(vod_tasks, "cleanup_orphaned_vod_content",
                             patched_cleanup_orphaned_vod_content)
            if original is not None:
                _orig_cleanup_orphaned_vod_content = original
            prune = True
        else:
            logger.warning(
                "[VOD-MERGE] tasks.cleanup_orphaned_vod_content missing -- "
                "empty-listing protection NOT installed (upstream may have "
                "changed it)")

        # Fourth, for episode enrichment: absent means episode measurements
        # do not survive a refresh (they are re-measured), not that anything
        # else is broken. Uses the shared wrapping protocol (see above).
        carry = False
        if hasattr(vod_tasks, "batch_process_episodes"):
            carry = protocol_install(vod_tasks, "batch_process_episodes",
                                     patched_batch_process_episodes,
                                     "apps.vod.tasks")
        else:
            logger.warning(
                "[VOD-MERGE] tasks.batch_process_episodes missing -- episode "
                "measurements will not survive a refresh (upstream may have "
                "changed it)")

        _ACTIVE = True
        logger.info(
            "[VOD-MERGE] installed series + movie batch wrappers%s%s%s%s in pid=%s",
            " + destructive-merge protection" if protect else "",
            " + detail preservation (%d binding site%s)" % (
                preserve, "" if preserve == 1 else "s") if preserve else "",
            " + empty-listing protection" if prune else "",
            " + episode carry-forward" if carry else "",
            os.getpid(),
        )
    except Exception as exc:
        logger.exception("[VOD-MERGE] install failed: %s", exc)
        uninstall()
        return False

    try:
        want = manage_schedule
        if want is None:
            try:
                from dispatcharr.app_initialization import should_skip_initialization
                want = not should_skip_initialization()
            except Exception:
                want = False
        if want:
            ensure_schedule()
    except Exception:
        logger.debug("[VOD-MERGE] schedule setup skipped", exc_info=True)

    return True


def uninstall() -> bool:
    global _ACTIVE
    _ACTIVE = False
    try:
        from apps.vod import tasks as vod_tasks
        for attr, original in (
            ("handle_movie_id_conflicts", _orig_handle_movie_id_conflicts),
            ("cleanup_orphaned_vod_content", _orig_cleanup_orphaned_vod_content),
            ("process_series_batch", _orig_process_series_batch),
            ("process_movie_batch", _orig_process_movie_batch),
        ):
            if original is not None and getattr(
                getattr(vod_tasks, attr, None), _PATCH_TAG, False
            ):
                setattr(vod_tasks, attr, original)

        # Protocol hook: unlinked, never "restored", so another plugin's
        # wrapper on the same function survives.
        if hasattr(vod_tasks, "batch_process_episodes"):
            protocol_uninstall(vod_tasks, "batch_process_episodes",
                               patched_batch_process_episodes)

        # This one can be bound in more than one namespace, so it is restored
        # per site rather than on `vod_tasks` alone -- otherwise the UI
        # movie-open path would keep calling our wrapper after a disable.
        if _orig_refresh_movie_advanced_data is not None:
            for site in _refresh_binding_sites():
                if getattr(getattr(site, "refresh_movie_advanced_data", None),
                           _PATCH_TAG, False):
                    setattr(site, "refresh_movie_advanced_data",
                            _orig_refresh_movie_advanced_data)
    except Exception as exc:
        logger.debug("[VOD-MERGE] uninstall patch error: %s", exc)
    invalidate_index_cache()
    logger.info("[VOD-MERGE] uninstalled patches in pid=%s", os.getpid())
    return True
