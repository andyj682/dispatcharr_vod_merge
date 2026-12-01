"""
Dispatcharr VOD Merge & Enrich
==============================

Merges duplicate VOD *series and movies* created by providers that omit the TMDB
id from their listing. Such an entry keys by name+year and lands on its own row
-- a duplicate of a title you already have, which Dispatcharr cannot heal for
series (they only merge at scan time, and the id-conflict merger for series has
no callers) and heals destructively for movies.

This plugin matches the duplicate to the canonical title, then injects the
resulting tmdb id into the raw listing entry *before* the merge key is computed.
The merge then happens natively, and because the scan re-derives it from the
payload every run, it stays merged.

Signals, strongest first. Series use poster then plot; movies try their own
detail id first, then fall back to the same two. A manual approval outranks all
of them.

* **Detail id** (movies) -- the tmdb the provider puts in its own `get_vod_info`
  payload. Its own assertion, so no inference at all.
* **TMDB poster artwork** -- the asset basename is identical across providers,
  only the size segment differs.
* **Plot text** -- usually TMDB's overview verbatim, so it matches byte for byte.
  A backup signal: it reaches duplicates no name scheme can, but movie listings
  rarely carry a plot at all.

A derived key is only used when it maps to exactly one tmdb id across your tagged
library, so placeholder artwork and boilerplate blurbs reject themselves.

XC accounts only -- both wrappers skip any other account type.

Defaults to DRY RUN: it reports what it would merge and changes nothing until you
turn that off. Every injection is recorded in a durable log you can review.

See DESIGN.md for the rationale and patch.py for the implementation. This module
is the plugin entry point: it applies the wrappers at import time (every worker,
including the Celery children that actually run the scan).

Author: andyj682
License: MIT
"""

import logging

logger = logging.getLogger("plugins.dispatcharr_vod_merge")

try:
    from . import patch as _patch
except Exception:  # pragma: no cover - fall back to flat import layout
    import patch as _patch

try:
    # Import-time: wrap process_series_batch in every worker. The VOD scan runs
    # in a Celery prefork child, which loads plugins via worker_process_init --
    # so confirm the "[VOD-MERGE] installed ..." line appears for a Celery pid,
    # not just the uWSGI ones.
    _patch.install()
except Exception:  # never break app startup because of the plugin
    logger.exception("[VOD-MERGE] auto-install on import failed")


# The UI renders action output in a popup that does NOT scroll and does not let
# you select text, so anything past the first few lines is unreachable. That
# makes per-entry listings and absolute file paths worse than useless here --
# they push the counts, the only thing actually readable, out of view. So the
# message is counts ONLY. The filename lives in each action's description, which
# renders as static text outside the popup, and the file itself holds the detail.


def _format_status(d):
    """Show status in five short lines; the popup keeps only a few hundred
    characters. Index sizes are under 'Series merge status'."""
    def scope(on, accounts):
        if not on:
            return "off"
        return "on, " + (", ".join(accounts) if accounts else "all accounts")

    def guard(name, on, installed):
        if not on:
            return f"{name} OFF"
        return name if installed else f"{name} NOT INSTALLED"

    lines = [
        ("DRY RUN -- " if d["dry_run"] else "")
        + ("active" if d["active"] else "NOT ACTIVE")
        + f" in pid {d['pid']} (one worker; the scan runs in a Celery child)",
        f"series: {scope(d['merge_series'], d['series_accounts'])} | "
        f"movies: {scope(d['merge_movies'], d['movie_accounts'])}",
        "guards: " + ", ".join(guard(*g) for g in d["guards"]),
        f"approvals {d['approvals']}, never merge {d['denylist']}, "
        f"log {d['logged']}",
    ]
    nightly = "nightly: details " + (
        f"{d['details_hour']:02d}:00" if d["details_hour"] is not None else "off")
    nightly += ", enrichment " + (
        f"{d['enrich_hour']:02d}:00 ({' + '.join(d['enrich_kinds'])})"
        if d["enrich_hour"] is not None else "off")
    if d.get("queue"):
        nightly += f", queue '{d['queue']}'"
    lines.append(nightly)
    return "\n".join(lines)


def _format_preview(report):
    tally = report.get("tally") or {}
    tiers = report.get("tiers") or {}
    return (
        f"poster index={report.get('poster_index')} keys "
        f"({report.get('poster_ambiguous')} ambiguous, ignored)\n"
        f"plot index={report.get('plot_index')} keys "
        f"({report.get('plot_ambiguous')} ambiguous, ignored)\n"
        f"accounts={', '.join(report.get('accounts') or [])}  "
        f"dry_run={report.get('dry_run')}  "
        f"manual approvals={report.get('approvals')}\n"
        f"actionable={len(report.get('matches') or [])}\n"
        + (", ".join(f"{k}={v}" for k, v in sorted(tally.items())) or "nothing")
        + ("\nby tier: " + ", ".join(f"{k}={v}" for k, v in sorted(tiers.items()))
           if tiers else "")
    )


def _short_time(iso):
    """'2030-01-02T03:04:05.123456+00:00' -> '2030-01-02 03:04 UTC'.

    Timestamps come from the container, whose clock is UTC, so say so rather
    than let it be read as local time.
    """
    if not isinstance(iso, str) or len(iso) < 16:
        return str(iso)
    suffix = " UTC" if iso.endswith(("+00:00", "Z")) else ""
    return iso[:16].replace("T", " ") + suffix


def _short_day(iso):
    """'2030-01-02T03:04:05+00:00' -> '01-02 03:04 UTC' -- the year adds nothing
    to a line about last night, and the popup counts every character."""
    full = _short_time(iso)
    return full[5:] if len(full) > 5 and full[4] == "-" else full


def _format_enrich_status(st):
    """Enrichment status in four short lines, most important first.

    The popup shows a fixed number of characters and cuts the rest -- from the
    start AND the end -- so length is the constraint, not line count. Totals
    first, then what is left, the last run, and per-provider detail last
    because it grows with the number of accounts. The full breakdown is in the
    run record and the log.
    """
    accounts = sorted(st.get("per_account", {}).items())
    # A third number only once something is dead: copies a provider lists but
    # cannot serve, waiting out a 30-day retry. Not backlog, so kept apart.
    dead = any(v.get("dead") for _a, v in accounts)
    per = " | ".join(
        f"{a}{'*' if v.get('not_describing') else ''} {v['need']}/{v['measure']}"
        + (f"/{v.get('dead', 0)}" if dead else "")
        for a, v in accounts)
    unresolved = ((st.get("tmdb_total", 0) - st.get("tmdb_resolved", 0))
                  + (st.get("unid_total", 0) - st.get("unid_resolved", 0)))
    nights = st.get("nights")
    return (
        ("" if st.get("enrich_movies") else "ENRICHMENT IS OFF\n")
        + f"{st['movies']} movies, {st['relations']} copies"
        + (f", {unresolved} unresolved" if unresolved else "")
        + f" (set {_short_time(st.get('generated_at'))})\n"
        + f"done {st['have_essentials']} | lookup {st['need_fetch']} | "
        f"measure {st['need_measure']}"
        + (f" + {st['need_dv_check']} DV checks" if st.get("need_dv_check") else "")
        + (f" | ~{nights} night{'' if nights == 1 else 's'}" if nights else "")
        + "\n"
        + _format_last_run(st.get("last_enrich_run"))
        + (f"\nleft lookup/measure{'/dead' if dead else ''}: {per}" if per else "")
    )


def _format_last_run(lp):
    """One line on the last enrichment run; anything unusual is appended to it
    rather than given a line of its own."""
    if not lp:
        return "last run: none yet"
    state = lp.get("state")
    kind = "nightly" if lp.get("nightly") else "run"
    if state == "running":
        return f"{kind} IN PROGRESS since {_short_day(lp.get('started_at'))}"
    when = _short_day(lp.get("finished_at") or lp.get("started_at"))
    if state != "finished":
        return f"last {kind} {state} {when}" + (
            f": {lp['error']}" if lp.get("error") else "")
    res = lp.get("result") or {}
    look = res.get("lookup") or {}
    if look.get("aborted") and not res.get("episodes"):
        return f"last {kind} {when}: nothing done -- {look['aborted']}"
    # A nightly run says how far it got and why it ended -- "time limit" is
    # the normal end of a night with a backlog.
    how = (f", {res.get('batches', 0)} batches, {res['ended']}"
           if res.get("ended") else "")
    parts = [f"+{look.get('got_essentials', 0)} lookup"]
    meas = res.get("measure")
    if meas is None:
        parts.append("measuring off")
    elif meas.get("aborted"):
        parts.append(f"measuring skipped: {meas['aborted']}")
    else:
        parts.append(f"+{meas.get('gained', 0)} measured")
        if meas.get("dv_found"):
            parts.append(f"DV {meas['dv_found']} "
                         f"({meas.get('dv_no_fallback', 0)} no-fallback)")
    errors = look.get("errors", 0) + ((meas or {}).get("errors", 0))
    reasons = (meas or {}).get("why") or {}
    top = max(reasons.items(), key=lambda kv: (kv[1], kv[0]))[0] if reasons else None
    parts.append(f"{errors} errors" + (f", mostly {top}" if errors and top else ""))
    down = sorted(set(look.get("down") or ()) | set((meas or {}).get("down") or ()))
    if down:
        parts.append("not answering: " + ", ".join(down))
    if look.get("broken"):
        parts.append("stopped looking up: " + ", ".join(look["broken"]))
    if look.get("lookup_skipped"):
        parts.append("lookups now skipped: "
                     + ", ".join(look.get("not_describing") or ["?"]))
    if (meas or {}).get("busy"):
        parts.append("busy: " + ", ".join(meas["busy"]))
    if (meas or {}).get("broken"):
        why = meas.get("broken_why") or {}
        parts.append("stopped measuring: " + ", ".join(
            f"{n} ({why[n]})" if why.get(n) else n for n in meas["broken"]))
    held = look.get("held", 0) + (meas or {}).get("held", 0)
    if held:
        parts.append(f"{held} held for later")
    stopped = look.get("stopped") or (meas or {}).get("stopped")
    if stopped and stopped != res.get("ended"):
        parts.append(f"stopped: {stopped}")
    ep = res.get("episodes")
    if ep and not ep.get("aborted"):
        # Details are under 'Episode enrichment status'; the popup here is nearly full.
        parts.append(f"episodes +{ep.get('gained', 0)}")
    return f"last {kind} {when}{how}: " + ", ".join(parts)


_EPISODE_MODE_TEXT = {
    "off": "off",
    "tailored": "upcoming episodes",
    "watchlist": "whole watchlist",
}

_SIGNAL_TEXT = {
    "played": {
        "missing": "no play record (needs VOD Preferences 1.5+, or nothing "
                   "played yet)",
        "unknown version": "play record in a format this version can't read",
    },
    "airing": {
        "missing": "no airing data (needs VOD Episode Sweep 1.3+ with airing "
                   "priority on, after its first sweep)",
        "stale": "airing data is stale (no sweep in over two days)",
        "unknown version": "airing data in a format this version can't read",
    },
    "watchlist": {
        "missing": "no watchlist (needs VOD Episode Sweep)",
    },
}


def _signal_line(name, label, state, count):
    if state == "ok":
        return f"{label}: {count}"
    return f"{label}: " + _SIGNAL_TEXT.get(name, {}).get(state, state)


def _format_episode_run(lp):
    """One line on the episode part of the last enrichment run, or ''."""
    if not lp or lp.get("state") != "finished":
        return ""
    ep = (lp.get("result") or {}).get("episodes")
    if not ep:
        return ""
    kind = "nightly" if lp.get("nightly") else "run"
    when = _short_day(lp.get("finished_at") or lp.get("started_at"))
    if ep.get("aborted"):
        return f"last {kind} {when}: episodes skipped -- {ep['aborted']}"
    parts = [f"+{ep.get('gained', 0)} measured"]
    if ep.get("dv_found"):
        parts.append(f"DV {ep['dv_found']} ({ep.get('dv_no_fallback', 0)} no-fallback)")
    reasons = ep.get("why") or {}
    errors = ep.get("errors", 0)
    top = max(reasons.items(), key=lambda kv: (kv[1], kv[0]))[0] if reasons else None
    parts.append(f"{errors} errors" + (f", mostly {top}" if errors and top else ""))
    if ep.get("broken"):
        why = ep.get("broken_why") or {}
        parts.append("stopped measuring: " + ", ".join(
            f"{n} ({why[n]})" if why.get(n) else n for n in ep["broken"]))
    if ep.get("busy"):
        parts.append("busy: " + ", ".join(ep["busy"]))
    if ep.get("held"):
        parts.append(f"{ep['held']} held for later")
    return f"last {kind} {when}: episodes " + ", ".join(parts)


def _format_episode_status(st):
    mode = st.get("mode") or "off"
    if mode == "off":
        return ("Episode enrichment is off. Turn it on with the 'Enrich "
                "wanted episodes' setting.")
    lines = [f"episode enrichment: {_EPISODE_MODE_TEXT.get(mode, mode)}"]
    if not st.get("probe_movies"):
        lines.append("ffprobe is off, so nothing is measured -- turn on "
                     "'Use ffprobe to analyze streams with no provider details'.")
    lines.append(_signal_line("played", "recently played shows",
                              st.get("played"), st.get("played_shows", 0)))
    if mode == "tailored":
        lines.append(_signal_line("airing", "airing shows",
                                  st.get("airing"), st.get("airing_shows", 0)))
    else:
        lines.append(_signal_line("watchlist", "watched shows",
                                  st.get("watchlist"), st.get("watchlist_shows", 0)))
    nights = st.get("nights")
    lines.append(f"episodes in scope: {st.get('episodes', 0)}"
                 + (f" | ~{nights} night{'' if nights == 1 else 's'}"
                    if nights else ""))
    per = st.get("per_account") or {}
    if per:
        cells = []
        for name in sorted(per):
            slot = per[name]
            cell = f"{name} {slot.get('measure', 0)}/{slot.get('dv', 0)}"
            if slot.get("held"):
                cell += f" ({slot['held']} held)"
            cells.append(cell)
        lines.append("left measure/DV check: " + " | ".join(cells))
    elif st.get("episodes"):
        lines.append("nothing left to measure")
    run = _format_episode_run(st.get("last_run"))
    if run:
        lines.append(run)
    return "\n".join(lines)


def _format_whatif(rep):
    """One line per out-of-scope account; the titles go to the file."""
    if rep.get("note"):
        return rep["note"]
    accounts = rep.get("accounts") or {}
    if not accounts:
        return "No other active XC accounts to preview."
    lines = ["Read-only preview -- nothing was changed."]
    for name, s in sorted(accounts.items()):
        tiers = ", ".join(f"{k} {v}" for k, v in sorted(s["by_tier"].items()))
        line = (f"{name}: {s['copies']} id-less copies, {s['merge']} would merge"
                + (f" ({tiers})" if tiers else "")
                + (f", {s['create']} would become newly tagged titles"
                   if s["create"] else "")
                + f"; {s['titles_emptied']} titles would get a new id")
        if s.get("wanted_renumbered") is not None:
            line += (f", {s['wanted_renumbered']} of them synced"
                     f" ({s['wanted_into_wanted']} into another synced title)")
        if s.get("not_looked_up"):
            line += f"; {s['not_looked_up']} not yet looked up"
        lines.append(line)
    if rep.get("wanted") != "ok":
        lines.append(f"synced-title counts unavailable: {rep.get('wanted')}")
    return "\n".join(lines)


def _format_log(data, limit=60):
    entries = (data or {}).get("entries") or []
    if not entries:
        return "Injection log is empty."
    import time
    shown = entries[-limit:]
    lines = []
    for e in reversed(shown):
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(e.get("ts") or 0)))
        lines.append(
            f"  {when}  [{e.get('action')}/{e.get('tier')}]  {e.get('name')!r} "
            f"({e.get('account')}:{e.get('external_series_id')}) "
            f"-> tmdb={e.get('tmdb_id')}"
        )
    header = f"{len(entries)} logged entries"
    if len(shown) < len(entries):
        header += f" (newest {len(shown)})"
    return header + ":\n" + "\n".join(lines)


class Plugin:
    # UI title only; "Dispatcharr" is redundant inside the Dispatcharr UI.
    name = "VOD Merge & Enrich"
    version = "1.6.0"
    description = (
        "Merges duplicate VOD titles from providers that omit TMDB ids, by "
        "matching other details to an existing title. Adds video and audio specs "
        "for a given list of movies and for upcoming TV episodes. Works only with XC accounts."
    )
    author = "andyj682"
    help_url = "https://github.com/andyj682/dispatcharr_vod_merge"
    # Order here is the order the UI renders. Grouped as: what to merge, where
    # to merge it from, then the movie-only extras, then the manual overrides,
    # then tuning nobody should need to touch.
    fields = [
        {
            "id": "dry_run",
            "label": "Dry run (report only)",
            "type": "boolean",
            "default": True,
            "help_text": (
                "Report what would merge, but inject nothing. Best used on "
                "first setup: check 'Series merge status' and 'Movie merge "
                "status', then turn this off. NOT a pause switch once you have "
                "merged -- merges are re-derived on every VOD scan, so turning "
                "this back on and running a scan lets already-merged titles "
                "split apart again."
            ),
        },
        {
            "id": "merge_series",
            "label": "Merge series",
            "type": "boolean",
            "default": True,
            "help_text": "",
        },
        {
            "id": "merge_movies",
            "label": "Merge movies",
            "type": "boolean",
            "default": False,
            "help_text": "",
        },
        {
            "id": "protect_merges",
            "label": "Prevent destructive movie merges",
            "type": "boolean",
            "default": True,
            "help_text": (
                "Ensures duplicate movies are merged into established entries "
                "instead of the other way around, fixing an existing "
                "Dispatcharr bug. Applies even in \"dry run\" mode."
            ),
        },
        {
            "id": "preserve_detail",
            "label": "Preserve essential movie detail",
            "type": "boolean",
            "default": True,
            "help_text": (
                "Preserves TMDB id and video and audio details for a library "
                "item even if a provider returns less detail on one call than "
                "it did on the last. Dispatcharr's default allows empty data "
                "to overwrite existing data. A value the provider actually "
                "sent always wins -- this only refills what went missing. "
                "Applies even in \"dry run\" mode."
            ),
        },
        {
            "id": "protect_prune",
            "label": "Prevent catalog deletion after an empty listing",
            "type": "boolean",
            "default": True,
            "help_text": (
                "Blocks Dispatcharr's post-scan cleanup when a provider returns "
                "an empty listing, which otherwise deletes that account's "
                "entire catalog and every title only it supplies. Cleanup "
                "resumes on the next scan that sees content. Applies even in "
                "\"dry run\" mode."
            ),
        },
        {
            "id": "allowed_accounts",
            "label": "Limit series merging to accounts",
            "type": "string",
            "default": "",
            "help_text": (
                "Comma-separated M3U account names FROM which to merge series. "
                "Empty means every account."
            ),
        },
        {
            "id": "movie_accounts",
            "label": "Limit movie merging to accounts",
            "type": "string",
            "default": "",
            "help_text": (
                "Comma-separated M3U account names FROM which to merge movies, "
                "exactly parallel to the series setting above. Empty means "
                "every account."
            ),
        },
        {
            "id": "tag_unique_movies",
            "label": "Tag movies no other providers have",
            "type": "boolean",
            "default": False,
            "help_text": (
                "Inject a TMDB tag even for movies no other provider has, to "
                "reduce future churn and let later copies merge properly. "
                "Changes those movies' Dispatcharr ids now, and they revert if "
                "this is turned off."
            ),
        },
        {
            "id": "scheduled_sweep",
            "label": "Fetch movie details nightly",
            "type": "boolean",
            "default": False,
            "help_text": (
                "Run a nightly timer to sweep details for all movies without an "
                "existing merge signal. Use 'Movie merge status' to see the "
                "backlog size. To fetch details in smaller batches, use the "
                "manual sweep action and the 'Movie details per manual run' "
                "setting below."
            ),
        },
        {
            "id": "sweep_hour",
            "label": "Nightly sweep hour (0-23)",
            "type": "number",
            "default": 4,
            "help_text": (
                "Hour the nightly sweep runs, in Dispatcharr's configured "
                "system timezone. Put it before your VOD refresh so newly "
                "fetched detail is used by the next scan."
            ),
        },
        {
            "id": "approved_matches",
            "label": "Approve manually",
            "type": "string",
            "default": "",
            "help_text": (
                "Manually specify a TMDB ID for movies or series with no signal "
                "so that they can merge as necessary. Comma-separated list. "
                "Format is '<account>:<id>=<tmdb_id>' -- the id is the external "
                "series id for series, the stream id for movies. Overrides any "
                "derived matches, but never overrides 'Never merge'. See the "
                "README for how to find the ids."
            ),
        },
        {
            "id": "denylist",
            "label": "Never merge",
            "type": "string",
            "default": "",
            "help_text": (
                "Comma-separated escape hatch for a bad match. Either "
                "'tmdb:<id>' (never merge anything INTO that title) or "
                "'<account>:<id>' (never merge that one provider entry) -- the "
                "id is the external series id for series, the stream id for "
                "movies. Overrides everything, including manual approvals. "
                "Read the ids off a preview or the log."
            ),
        },
        {
            "id": "variant_pattern",
            "label": "Variant edition pattern (regex)",
            "type": "string",
            "default": (
                r"\[[^\]]*(?:b\s*&\s*w|black\s*/?\s*white|colou?ri[sz]ed)[^\]]*\]"
            ),
            "help_text": (
                "Entries whose name matches are never merged, so an alternate "
                "edition stays its own library entry even when metadata signals "
                "match another title. Empty disables the check."
            ),
        },
        {
            "id": "enrich_movies",
            "label": "Enrich wanted movies",
            "type": "boolean",
            "default": False,
            "help_text": (
                "Fetch available audio/video details for every candidate copy "
                "of the movies in the wanted set file below (first by fetching "
                "provider details, and if necessary/enabled below, analyzing "
                "streams with ffprobe). Use \"Movie enrichment status\" first to see "
                "the size."
            ),
        },
        {
            "id": "wanted_set_path",
            "label": "Movie wanted set file",
            "type": "string",
            "default": "",
            "help_text": (
                "Path, inside the container, to the list of wanted movies. See "
                "README for details on the format. Blank disables movie enrichment. "
                "If the file is missing, stale or malformed, nothing happens."
            ),
        },
        {
            "id": "enrich_episodes",
            "label": "Enrich wanted episodes",
            "type": "boolean",
            "default": False,
            "help_text": (
                "Use ffprobe on TV episode copies whose provider gives no video "
                "or audio details, tailored to the scope in \"Episode "
                "enrichment scope\" below. Needs the \"Use ffprobe\" option on."
            ),
        },
        {
            "id": "episode_mode",
            "label": "Episode enrichment scope",
            "type": "select",
            "default": "tailored",
            "help_text": (
                "If you have VOD Episode Sweep 1.3+, you can limit enrichment "
                "to shows on your watchlist or shows on your watchlist with "
                "upcoming episodes. With VOD Preferences 1.5+, you can also "
                "include episodes of shows you've recently watched."
            ),
            "options": [
                {"value": "tailored",
                 "label": "Upcoming episodes (recently played + airing shows)"},
                {"value": "watchlist", "label": "Whole watchlist (every episode)"},
            ],
        },
        {
            "id": "episode_ahead",
            "label": "Episodes ahead of the last one played",
            "type": "number",
            "default": 5,
            "help_text": (
                "How many episodes after the furthest one reached to measure "
                "for a recently played show, continuing into the next season."
            ),
        },
        {
            "id": "episode_played_days",
            "label": "Recently played (days)",
            "type": "number",
            "default": 14,
            "help_text": (
                "A show counts as recently played if one of its episodes was "
                "played within this many days (up to 60)."
            ),
        },
        {
            "id": "enrich_nightly",
            "label": "Enrich wanted movies and episodes nightly",
            "type": "boolean",
            "default": False,
            "help_text": (
                "Run \"Enrich now\" automatically each night, repeating batches "
                "until nothing is left or the time limit is reached. A new start "
                "hour takes effect after Enable or a restart."
            ),
        },
        {
            "id": "enrich_hour",
            "label": "Nightly enrichment start hour (0-23)",
            "type": "number",
            "default": 1,
            "help_text": (
                "System timezone. Pick an hour clear of backups, provider "
                "refreshes and recordings."
            ),
        },
        {
            "id": "enrich_minutes",
            "label": "Nightly enrichment time limit (minutes)",
            "type": "number",
            "default": 90,
            "help_text": (
                "No new lookup or measurement starts after this; the rest "
                "continues the next night. 1 to 720."
            ),
        },
        {
            "id": "enrich_limit",
            "label": "Enrichment lookups per run",
            "type": "number",
            "default": 25,
            "help_text": (
                "Maximum number of individual movie copies one \"Enrich now\" "
                "run looks up. 0 means no limit."
            ),
        },
        {
            "id": "enrich_delay_ms",
            "label": "Delay between enrichment calls (ms)",
            "type": "number",
            "default": 500,
            "help_text": "Spacing between provider calls during enrichment.",
        },
        {
            "id": "probe_movies",
            "label": "Use ffprobe to analyze streams with no provider details",
            "type": "boolean",
            "default": False,
            "help_text": (
                "Measure audio/video details directly for any streams for "
                "which provider details don't include video/audio information. "
                "Also the only way to get information about Dolby Vision. Each "
                "probe uses a provider slot."
            ),
        },
        {
            "id": "probe_4k_dv",
            "label": "Also ffprobe 4K copies for Dolby Vision",
            "type": "boolean",
            "default": True,
            "help_text": (
                "When a provider's details say a copy is 4K, ffprobe it anyway "
                "to look for Dolby Vision, which providers never report. Only "
                "applies with ffprobe on; copies missing details go first."
            ),
        },
        {
            "id": "probe_limit",
            "label": "Ffprobe lookups per run",
            "type": "number",
            "default": 3,
            "help_text": (
                "Maximum number of streams ffprobe analyzes during one "
                "\"Enrich now\" run. 0 means no limit."
            ),
        },
        {
            "id": "probe_delay_ms",
            "label": "Delay between ffprobe calls (ms)",
            "type": "number",
            "default": 2000,
            "help_text": "Spacing between stream measurements.",
        },
        {
            "id": "sweep_limit",
            "label": "Movie details per manual run",
            "type": "number",
            "default": 50,
            "help_text": (
                "How many movie detail lookups 'Fetch movie details' does in one "
                "go. Only movies without any existing merge signal are swept. "
                "0 means no limit. Does not apply to the nightly auto-run."
            ),
        },
        {
            "id": "sweep_delay_ms",
            "label": "Delay between detail calls (ms)",
            "type": "number",
            "default": 200,
            "help_text": (
                "Spacing between provider calls during the movie detail sweep, "
                "to stay friendly with provider rate limits. Worth raising "
                "before you enable a large new category, not after a rate-limit."
            ),
        },
        {
            "id": "schedule_queue",
            "label": "Schedule queue (advanced)",
            "type": "string",
            "default": "dvr",
            "help_text": (
                "Advanced: the Celery queue the nightly sweep is dispatched to. "
                "It must be served by a worker that loads plugins -- on a stock "
                "Dispatcharr that is the threads-pool 'dvr' worker, because the "
                "default prefork worker's consumer never imports plugins and "
                "rejects the task as unregistered. Change only if your worker "
                "layout differs."
            ),
        },
        {
            "id": "index_ttl_seconds",
            "label": "Index cache (seconds)",
            "type": "number",
            "default": 600,
            "help_text": (
                "How long the poster and plot indexes are reused within a "
                "worker before being rebuilt from the database. One VOD scan's "
                "batches all fall inside the default. Lower it only if you are "
                "debugging."
            ),
        },
    ]
    actions = [
        {
            "id": "status",
            "label": "Show status",
            "description": "Report whether the wrapper is active in this worker, "
                           "the settings in force, and both index sizes.",
            "button_label": "Check status",
            "button_variant": "outline",
        },
        {
            "id": "movie_status",
            "label": "Movie merge status",
            "description": "What would be merged for MOVIES on the next scan, "
                           "plus how much of the detail backlog is left to "
                           "sweep. Read-only, no provider calls. The full list "
                           "is written to movie_status.json in the plugin's "
                           "config folder.",
            "button_label": "Movie status",
            "button_variant": "outline",
        },
        {
            "id": "preview",
            "label": "Series merge status",
            "description": "What would be merged for SERIES on the next scan, "
                           "and by which signal. Read-only, no provider calls. "
                           "The full list is written to series_status.json in "
                           "the plugin's config folder.",
            "button_label": "Series status",
            "button_variant": "outline",
        },
        {
            "id": "merge_whatif",
            "label": "Preview adding accounts to movie merging",
            "description": "For each account not in 'Limit movie merging to "
                           "accounts', what adding it would merge, and how many "
                           "synced movies would get a new Dispatcharr id. "
                           "Read-only, no provider calls. The affected titles "
                           "are written to merge_whatif.json.",
            "button_label": "Movie merge preview",
            "button_variant": "outline",
        },
        {
            "id": "sweep_movies",
            "label": "Fetch movie details",
            "description": "Look up provider detail for id-less movies and store "
                           "it. Collects data only; merges nothing. Use 'Movie "
                           "details per manual run' to adjust the number fetched "
                           "each run. Resumable, so run it again to continue.",
            "button_label": "Fetch details",
            "button_variant": "filled",
        },
        {
            "id": "enrich_status",
            "label": "Movie enrichment status",
            "description": "Read the wanted-set file and report how many of its "
                           "movies resolve, how many candidate copies they have, "
                           "and how many still need a provider lookup. Makes no "
                           "provider calls -- safe to run any time.",
            "button_label": "Movie enrichment status",
            "button_variant": "outline",
        },
        {
            "id": "episode_status",
            "label": "Episode enrichment status",
            "description": "Which shows and episodes episode enrichment covers "
                           "right now, where that comes from, and how many "
                           "copies are left to measure per provider. Makes no "
                           "provider calls -- safe to run any time.",
            "button_label": "Episode enrichment status",
            "button_variant": "outline",
        },
        {
            "id": "enrich_now",
            "label": "Enrich movies and episodes",
            "description": "Fill in video and audio for the next batch: "
                           "episodes in scope first (if enabled), then wanted "
                           "movie copies, provider detail first, then analyze "
                           "any streams still without information (if "
                           "enabled). Runs in the background; 'Movie "
                           "enrichment status' and 'Episode enrichment "
                           "status' show the result. Resumable, so run it "
                           "again to continue.",
            "button_label": "Enrich now",
            "button_variant": "filled",
        },
        {
            "id": "list_log",
            "label": "Show injection log",
            "description": "List recorded merges and skipped variants. Also "
                           "writes to injection_log.json in the plugin's config "
                           "folder.",
            "button_label": "Show log",
            "button_variant": "outline",
        },
        {
            "id": "clear_log",
            "label": "Clear injection log",
            "description": "Forget the recorded merge history. Does not undo any "
                           "merge; entries reappear as the next scan re-derives "
                           "them.",
            "button_label": "Clear log",
            "button_variant": "light",
            "button_color": "red",
            "confirm": {
                "title": "Clear the injection log?",
                "message": "This only clears the audit trail. Merges already "
                           "made are unaffected and will be re-derived on the "
                           "next scan.",
            },
        },
    ]

    def run(self, action=None, params=None, context=None):
        context = context or {}

        if action == "enable":
            _patch.invalidate_config_cache()
            ok = _patch.install(manage_schedule=True)
            return {
                "status": "ok" if ok else "error",
                "message": (
                    "VOD Merge & Enrich enabled. Still "
                    "DRY RUN unless you turned that off."
                ) if ok else "Failed to enable (see logs)",
            }

        if action == "disable":
            _patch.uninstall()
            _patch.remove_schedule()
            return {"status": "ok",
                    "message": "VOD Merge & Enrich disabled (patches reverted, schedule removed)"}

        if action == "status":
            import os
            cfg = _patch._load_config(force=True)
            log = _patch.get_log()
            return {"status": "ok", "message": _format_status({
                "active": _patch._ACTIVE,
                "pid": os.getpid(),
                "dry_run": cfg["dry_run"],
                "merge_series": cfg["merge_series"],
                "series_accounts": sorted(cfg["accounts"]),
                "merge_movies": cfg["merge_movies"],
                "movie_accounts": sorted(cfg["movie_accounts"]),
                # Each guard is invisible when working -- nothing bad
                # happening looks exactly like never firing -- so say whether
                # it is in this worker's call chain.
                "guards": [
                    ("merges", cfg["protect_merges"],
                     bool(_patch._orig_handle_movie_id_conflicts)),
                    ("detail", cfg["preserve_detail"],
                     bool(_patch._orig_refresh_movie_advanced_data)),
                    ("prune", cfg["protect_prune"],
                     bool(_patch._orig_cleanup_orphaned_vod_content)),
                    ("episode carry", True, _patch.episode_carry_installed()),
                ],
                "approvals": len(cfg["approvals"]),
                "denylist": len(cfg["denylist"]),
                "logged": len(log.get("entries") or []),
                "details_hour": (cfg["sweep_hour"] if cfg["scheduled_sweep"]
                                 else None),
                "enrich_hour": (cfg["enrich_hour"]
                                if cfg["enrich_nightly"]
                                and _patch.enrichment_wanted(cfg) else None),
                "enrich_kinds": [k for k, on in (
                    ("movies", cfg["enrich_movies"]),
                    ("episodes", _patch.episodes_wanted(cfg))) if on],
                "queue": (cfg["schedule_queue"]
                          if cfg["schedule_queue"] != _patch.DEFAULT_SCHEDULE_QUEUE
                          else None),
            })}

        if action == "preview":
            try:
                report = _patch.preview_impl()
                # File first (complete), then trim the API response.
                _patch.write_series_status_file(report)
                message = _format_preview(report)
                return {
                    "status": "ok",
                    "message": message,
                    "report": _patch.trim_matches(report),
                }
            except Exception as exc:
                logger.exception("[VOD-MERGE] preview failed")
                return {"status": "error", "message": f"Preview failed: {exc}"}

        if action == "merge_whatif":
            try:
                rep = _patch.merge_whatif()
                _patch.write_whatif_file(rep)
                return {"status": "ok", "message": _format_whatif(rep)}
            except Exception as exc:
                logger.exception("[VOD-MERGE] merge_whatif failed")
                return {"status": "error", "message": f"Preview failed: {exc}"}

        if action == "movie_status":
            try:
                st = _patch.movie_sweep_status()
                _patch.write_movie_status_file(st)
                message = (
                    f"accounts={', '.join(st['accounts'])}  "
                    f"merge_movies={st['merge_movies']}  dry_run={st['dry_run']}\n"
                    f"id-less movies still needing a detail lookup: {st['pending']}\n"
                    f"already fetched: {st['with_detail']}, "
                    f"of which carry a TMDB id: {st['with_detail_tmdb']}\n"
                    f"of those, would merge into an existing movie: {st['would_merge']}, "
                    f"would become a newly tagged movie: {st['would_create']}\n"
                    f"actionable={len(st.get('matches') or [])}\n"
                    f"PROJECTED next scan (all tiers): "
                    + (", ".join(f"{k}={v}" for k, v in sorted(st['projected'].items()))
                       or "nothing")
                    + ("\n  by tier: "
                       + ", ".join(f"{k}={v}"
                                   for k, v in sorted(st['projected_by_tier'].items()))
                       if st['projected_by_tier'] else "")
                )
                return {
                    "status": "ok",
                    "message": message,
                    "report": _patch.trim_matches(st),
                }
            except Exception as exc:
                logger.exception("[VOD-MERGE] movie_status failed")
                return {"status": "error", "message": f"Movie status failed: {exc}"}

        if action == "sweep_movies":
            try:
                st = _patch.sweep_movies_impl()
                per = "\n".join(
                    f"   {a}: fetched={v['fetched']}, with_tmdb={v['with_tmdb']}, errors={v['errors']}"
                    for a, v in sorted(st.get("per_account", {}).items())
                )
                return {
                    "status": "ok",
                    "message": (
                        f"fetched={st['fetched']} (with_tmdb={st['with_tmdb']}, "
                        f"no_tmdb={st['no_tmdb']}), empty={st['empty']}, "
                        f"errors={st['errors']}\n"
                        f"remaining: {st['remaining']}"
                        + ("\n" + per if per else "")
                    ),
                    "report": st,
                }
            except Exception as exc:
                logger.exception("[VOD-MERGE] sweep_movies failed")
                return {"status": "error", "message": f"Detail sweep failed: {exc}"}

        if action == "enrich_status":
            try:
                st = _patch.enrich_status()
                if st.get("file_status") != "ok":
                    # Absent is normal before the first sync; the others are
                    # misconfiguration. Either way nothing would run -- say which.
                    return {
                        "status": "ok",
                        "message": (
                            f"enrich_movies={st['enrich_movies']}\n"
                            f"wanted-set file: {st['file_status']}"
                            f" ({st.get('file_detail')})\n"
                            f"path: {st['path']}\n"
                            "Nothing would be enriched. This never falls back "
                            "to enriching the whole library.\n"
                            + _format_last_run(st.get("last_enrich_run"))
                        ),
                        "report": st,
                    }
                return {"status": "ok", "message": _format_enrich_status(st),
                        "report": st}
            except Exception as exc:
                logger.exception("[VOD-MERGE] enrich_status failed")
                return {"status": "error", "message": f"Movie enrichment status failed: {exc}"}

        if action == "episode_status":
            try:
                st = _patch.episode_enrich_status()
                return {"status": "ok", "message": _format_episode_status(st),
                        "report": st}
            except Exception as exc:
                logger.exception("[VOD-MERGE] episode_status failed")
                return {"status": "error",
                        "message": f"Episode enrichment status failed: {exc}"}

        if action == "enrich_now":
            # Enqueue only. Lookups run about a second each and a measurement
            # can hold a provider connection for 30s, so a batch outlives a
            # web request.
            try:
                started, why = _patch.enqueue_enrichment()
                if not started:
                    return {"status": "ok", "message": f"Not started: {why}"}
                return {
                    "status": "ok",
                    "message": (
                        f"Enrichment {why}. Results appear under 'Enrichment "
                        f"status' when it finishes."
                    ),
                }
            except Exception as exc:
                logger.exception("[VOD-MERGE] enrich_now failed")
                return {"status": "error",
                        "message": f"Could not start enrichment: {exc}"}

        if action == "list_log":
            data = _patch.get_log()
            path = _patch.write_log_file(data)
            return {
                "status": "ok",
                "message": _format_log(data) + f"\n\nFull log: {path}",
                "entries": data.get("entries") or [],
            }

        if action == "clear_log":
            try:
                removed = _patch.clear_log()
                return {"status": "ok", "message": f"Cleared {removed} log entries."}
            except Exception as exc:
                logger.exception("[VOD-MERGE] clear_log failed")
                return {"status": "error", "message": f"Failed to clear: {exc}"}

        return {"status": "error", "message": f"Unknown action: {action}"}

    def stop(self, context=None):
        """Called by Dispatcharr on disable / delete / reload."""
        _patch.uninstall()
        return {"status": "ok", "message": "VOD Merge & Enrich reverted"}
