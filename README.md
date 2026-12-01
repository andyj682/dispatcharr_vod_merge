# Dispatcharr VOD Merge & Enrich

Merges duplicate VOD series and movies created by providers that omit the
TMDB id from their listing, by matching each duplicate to the title you already
have via **TMDB poster artwork**, **plot text**, or — for movies — the
provider's own id in its **detail** payload. Merges are durable across subsequent VOD library refreshes.

It also **enriches the movies you sync** with real video and audio details — from
the provider's detail where it has them, and by analyzing the stream with
ffprobe where it does not — so quality ranking can tell a movie's copies apart
and pick the best one, including avoiding Dolby Vision copies a device cannot
show. See [Enriching the movies you sync](#enriching-the-movies-you-sync).

The plugin's folder and internal key stay `dispatcharr_vod_merge` from its
merge-only beginnings; renaming them would make Dispatcharr treat it as a new
plugin and lose its settings and records.

**Works only with Xtream-Codes (XC) accounts.** Both wrappers skip any account
whose type is not XC, because the signals are read from the XC listing payload
and no other provider type exposes an equivalent. On an install with no XC
accounts the plugin loads, reports cleanly, and does nothing.

Validated against Dispatcharr 0.31.0, 0.32.0 and 0.33.0 (merging also against
0.30.0).

> **Dispatcharr 0.33.0 category languages:** merging covers untagged
> categories only. Anything in a category you tag with a language is left to
> Dispatcharr, and is still enriched. With no category tagged (the default),
> everything works exactly as described. See
> [Language-tagged categories](#language-tagged-categories).

## The problem

Dispatcharr merges VOD entries across providers **only at listing-scan time**,
using a key derived from the raw provider payload with strict priority:

```
tmdb_<id>  >  imdb_<id>  >  name_<name>_<year>
```

A provider that omits the TMDB id therefore keys by its own name and creates a
separate `Series` or `Movie` row — a duplicate of a title you already have. It
cannot recover on its own:

- `lookup_by_name_year` only matches rows whose tmdb **and** imdb are both null,
  so the duplicate can never fall back onto the tmdb-bearing canonical.
- Series have no self-heal path at all. `handle_series_id_conflicts` exists in
  `apps/vod/tasks.py` but has **zero callers**, and `refresh_series_episodes`
  reads the detailed `get_series_info` payload while ignoring any id in it.
- Movies *do* have a self-heal path, and it is worse than none — see
  [Why this doesn't call the core movie refresh](#why-this-doesnt-call-the-core-movie-refresh).

Merging the rows after the fact does not work either: the scan **re-derives**
`relation -> series` / `relation -> movie` from the provider payload on every
run (its `bulk_update` includes those fields), so an after-the-fact merge is
undone by the next VOD refresh, which re-keys the entry by name+year and mints a
fresh orphan.

Durability requires injecting an id **before the merge key is computed**. That is
the whole design.

## The signals

In strength order — series use poster then plot; movies use detail, then poster,
then plot. A [manual approval](#manual-approvals) outranks all of them.

None of these is fuzzy similarity. Poster and plot are artifacts the providers
copied from the same upstream source, so a match is an equality test rather than
a judgement, which is why no human review is needed for them.

### 1. Detail id (movies only)

A movie's `get_vod_info` response carries `info.tmdb_id` outright — the
provider's own id, no matching required. Movie *listings* rarely carry it, but
movie *details* usually do. Fetching it costs one HTTP call per relation, which
is why it runs as a [nightly sweep](#the-nightly-detail-sweep) rather than inline
during a scan.

An unusable or blank detail id **falls through** to the poster and plot tiers
rather than failing the entry.

### 2. TMDB poster artwork

Providers that omit the tmdb id very often still serve TMDB-hosted artwork, and a
TMDB asset path is unique to a title. Only the size segment differs:

```
Provider 1  .../t/p/w600_and_h900_bestv2/acYXu4KaDj1NIkMgObnhe4C4a0T.jpg
Provider 2   .../t/p/w154/acYXu4KaDj1NIkMgObnhe4C4a0T.jpg
Provider 3    .../t/p/w500/acYXu4KaDj1NIkMgObnhe4C4a0T.jpg
```

The basename is a size-invariant join key. Across a full library's worth of
tagged artwork this proved near-perfectly unique in live testing — collisions
were rare enough to count on one hand, and one of them was a URL that ended at
the size segment with no filename at all, which is why an image extension is
required.

### 3. Plot text

The listing's `plot` — exactly what core stores as the description — is usually
TMDB's overview verbatim, so it matches byte for byte across providers. A 40-character
minimum keeps short blurbs out.

This tier reaches duplicates no name scheme can. It is a backup signal by design: it catches what the tiers above miss. That makes
it considerably more productive for series than for movies — see
[Known limits](#known-limits).

**Guard (poster and plot):** a key is only usable if it maps to **exactly one**
tmdb id across the tagged library. That single rule makes placeholder artwork and
boilerplate blurbs — which would otherwise merge hundreds of unrelated titles in
one pass — reject themselves automatically.

**Direction guard.** Poster and plot resolve only against the *tagged* index, so
they can **merge into an existing title but never mint a new one**. Only the
detail tier can create a newly tagged row, and only when
**Tag movies no other providers have** is enabled.

**What this trusts:** not the provider's id (they supply none) but their metadata
being *internally consistent* — that the plot and poster they attached belong to
the title they attached. A provider that bolts the wrong synopsis onto a show
would have that error inherited. The matching signal is recorded on every log
entry so plot-tier merges, the only ones meaningfully exposed to that, can be
reviewed as a class. A shared image asset is much harder to get wrong.

## How it works

`process_series_batch` and `process_movie_batch` are called **inline** from
`refresh_series` / `refresh_movies` (not via `.delay()`), and their `batch`
argument is a list of raw provider dicts whose `tmdb` key becomes the merge key.
This plugin **wraps** both functions and mutates entries in place before
delegating — it never forks the function body, so the compat surface is just the
two signatures plus the dict keys read and written.

Once injected, every subsequent scan re-derives the same `tmdb_<id>` key, finds
the canonical, and repoints the existing relation onto it. **The duplicate cannot
come back.** New arrivals from an untagged provider are merged on first sight, so
no orphan is created for them at all.

Injection is fully guarded: a fault in this plugin degrades to "no merging",
never to a broken VOD ingest.

### Category scope

The scan fetches the provider's **whole listing**, not just your enabled
categories — core discards the disabled ones *after* the batch processor sees
them. The plugin mirrors core's `category_enabled()` check, so it only acts on
entries that will actually be kept. Without that mirror the audit log fills with
phantom merges for content you never sync.

### Language-tagged categories

Dispatcharr 0.33.0 lets you tag a VOD category with a language. From then on,
the same film or show in two languages is two separate entries, one per
language. Untagged is the default, and nothing sets a language for you.

This plugin's matching does not know about languages, so it stays out of tagged
content altogether:

- **No merging into tagged content.** An entry in a tagged category, or one
  already sitting on a tagged entry, is passed to Dispatcharr untouched.
- **Merges land only on untagged entries.** Artwork, plot and detail matches are
  checked against untagged entries only, so a match can never fold a copy into
  another language's entry or create a new entry for one.
- **Merge protection stays within a language.** It only moves a copy onto an
  entry of the same language, as Dispatcharr itself does.
- **Enrichment covers every language.** A wanted title is measured on all of
  its entries, tagged or not.

With no category tagged, every one of these is a no-op.

Tagging a category makes Dispatcharr reorganize the affected titles on the next
scan, which gives them new ids. Copies the plugin had merged out of a tagged
category go back to Dispatcharr's own handling at the same time. If you tag,
tag each provider's categories consistently (all of one provider's English
categories, say) and all at once.

## Install

1. **Upload `dispatcharr_vod_merge.zip`** on Dispatcharr's Plugins page. (If you
   have filesystem access you can instead drop the folder at
   `data/plugins/dispatcharr_vod_merge` — the zip is just the supported route.)
2. Enable it there.
3. **Restart the container** so the wrappers reach every worker. Enabling without
   a restart relies on a file-mtime reload token and is not guaranteed to reach
   an idle worker promptly.

Note that **uploading a zip replaces the contents of the plugin's folder.**
Anything the plugin has written there — see [Audit trail](#audit-trail) — should
be copied elsewhere first if you want to keep it.

Verify it landed where it matters — the VOD scan runs in a **Celery prefork
child**, not the web worker:

```bash
docker logs dispatcharr 2>&1 | grep VOD-MERGE
# Dispatcharr 0.31.0+ also files the container's output here, and rotates it:
docker exec dispatcharr grep VOD-MERGE /data/logs/dispatcharr.log /data/logs/dispatcharr.log.1
```

You want `installed series + movie batch wrappers ... in pid=N` for a Celery
pid, and a `wrapper active in pid=N` line appears the first time a scan reaches
it.

**This check only works from 1.2.1 onwards.** Before that, plugin log records
were discarded in Celery prefork children — the process the scan runs in — so
those two lines could never appear there no matter how well the plugin was
working. If you are reading an older log, their absence tells you nothing. See
the 1.2.1 entry in [CHANGELOG.md](CHANGELOG.md).

Timestamps are worth a caution when correlating: a line emitted inside a request
or a Celery task carries your local zone with an offset, while one from a bare
`manage.py shell` falls back to UTC without one.

The same log line reports `+ destructive-merge protection` when that patch
installed. **Look for that one in a web-worker pid too**, not just a Celery
child: the merge protection matters in the uWSGI request workers, because both
callers of the affected function are inline calls rather than queued tasks.

**Also grep for failures explicitly**, e.g. `movie injection failed`. The
wrapper's outermost handler is deliberately broad so a fault can never break
ingest, which means a silently disabled feature and a working one look identical
from the outside. The log is the only place the difference shows.

## Settings

Series and movies are controlled symmetrically: each has its own on/off switch
and its own account allowlist, so either kind can be rolled out without touching
the other. Listed in the order the UI shows them.

| Setting | Default | Notes |
| --- | --- | --- |
| **Dry run (report only)** | on | Reports what would merge, injects nothing. Meant for first setup — **not a pause switch**, see below. |
| **Merge series** | on | Merge duplicate series. |
| **Merge movies** | off | Merge duplicate movies. Off by default so an upgrade never starts merging movies on its own. |
| **Prevent destructive movie merges** | on | Fixes an upstream Dispatcharr bug; independent of this plugin's own merging. See [Protecting against a destructive core merge](#protecting-against-a-destructive-core-merge). Not affected by dry run. |
| **Preserve essential movie detail** | on | Puts back the TMDB id, video and audio details when a Dispatcharr detail fetch drops them. Also an upstream fix rather than a merging change. See [Preserving detail a refresh drops](#preserving-detail-a-refresh-drops). Not affected by dry run. |
| **Prevent catalog deletion after an empty listing** | on | Blocks Dispatcharr's post-scan cleanup when a provider returns nothing, which otherwise deletes that account's whole catalog. A third upstream fix, unrelated to merging. See [Surviving an empty provider listing](#surviving-an-empty-provider-listing). Not affected by dry run. |
| **Limit series merging to accounts** | *(empty = all)* | Account names to merge series **from**. The canonical can live on any account. |
| **Limit movie merging to accounts** | *(empty = all)* | The movie equivalent, **independent of the series list**. Also bounds which accounts the detail sweep looks up, so scope and sweep stay in step. |
| **Tag movies no other providers have** | off | Lets the detail tier *create* a newly tagged movie rather than only merging into an existing one. Changes those movies' Dispatcharr ids now, and they revert if it is turned off. |
| **Fetch movie details nightly** | off | Creates the beat schedule. |
| **Nightly sweep hour (0-23)** | 4 | System timezone. |
| **Approve manually** | *(empty)* | `<account>:<id>=<tmdb_id>`, for duplicates no signal reaches. Series and movies — see [Manual approvals](#manual-approvals). |
| **Never merge** | *(empty)* | `tmdb:<id>` or `<account>:<id>`. Overrides everything, including approvals. |
| **Variant edition pattern (regex)** | `[B&W]`, `[Black/White]`, `[Colorized]` | Matching entries are never merged (see below). |
| **Enrich wanted movies** | off | Fetch audio/video details for every candidate copy of the movies in the wanted set file: provider details first, then — if enabled — ffprobe for what providers did not describe. |
| **Movie wanted set file** | *(empty = off)* | Path, inside the container, to the file your `.strm` generator publishes listing the movies it syncs. See [Enriching the movies you sync](#enriching-the-movies-you-sync). |
| **Enrich wanted episodes** | off | Measure TV episode copies whose provider gives no video or audio details, within the scope below. Needs ffprobe on. See [Enriching upcoming episodes](#enriching-upcoming-episodes). |
| **Episode enrichment scope** | Upcoming episodes | **Upcoming episodes** (recently played shows and shows airing now) or **Whole watchlist** (every episode of every show VOD Episode Sweep watches). |
| **Episodes ahead of the last one played** | 5 | For a recently played show, how many episodes after the furthest one reached, continuing into the next season. |
| **Recently played (days)** | 14 | A show counts as recently played if an episode was played within this many days (1 to 60). |
| **Enrich wanted movies and episodes nightly** | off | Runs **Enrich movies** automatically each night, repeating batches until nothing is left or the time limit is reached. See [Running it nightly](#running-it-nightly). |
| **Nightly enrichment start hour (0-23)** | 1 | System timezone. A new hour takes effect after **Enable** or a restart. |
| **Nightly enrichment time limit (minutes)** | 90 | No new lookup or measurement starts after this; the rest continues the next night. 1 to 720 — deliberately never unlimited. |
| **Enrichment lookups per run** | 25 | Maximum number of movie copies one **Enrich movies** run looks up. 0 means no limit. |
| **Delay between enrichment calls (ms)** | 500 | Spacing between provider calls during enrichment. |
| **Use ffprobe to analyze streams with no provider details** | off | Adds a second step to **Enrich movies**: open each copy the lookup could not describe and measure it. The only source of Dolby Vision information. Costs a provider connection slot per copy. |
| **Ffprobe lookups per run** | 3 | Maximum number of streams one **Enrich movies** run analyzes. Deliberately small. |
| **Also ffprobe 4K copies for Dolby Vision** | on | When a provider's details say a copy is 4K, ffprobe it anyway to look for Dolby Vision, which providers never report. Only applies with ffprobe on; copies missing details are measured first. |
| **Delay between ffprobe calls (ms)** | 2000 | Spacing between ffprobe calls. |
| **Movie details per manual run** | 50 | Bounds the **manual** sweep only — it runs inside a web request and would otherwise time out. The nightly sweep is unbounded by design. |
| **Delay between detail calls (ms)** | 200 | Provider rate-limit throttle. Raise before adding several large categories at once. |
| **Schedule queue (advanced)** | `dvr` | See [Why the sweep runs on the `dvr` queue](#why-the-sweep-runs-on-the-dvr-queue). Change only if you know why. |
| **Index cache (seconds)** | 600 | One scan's batches all fall inside this. |

The two switches default differently on purpose, and the reason is upgrades
rather than risk. Series merging predates movie support and has always been on,
so defaulting it off would silently stop it for an existing install; movies
stayed opt-in because turning them on by default would start merging for someone
who had deliberately left them alone. **Dry run** is what makes a fresh install
safe regardless — both switches sit behind it.

An empty account list means **every account**, not none. To merge nothing for a
kind, turn its switch off.

### Turning merging off is not a pause

Merges persist only because the plugin **re-derives them on every scan** — the
scan re-keys `relation → series/movie` from the provider listing each run, and
the wrapper re-injects the id before that happens. Nothing is written once and
left alone.

So switching a kind off — **or turning Dry run back on** — and then running a VOD
refresh lets the affected titles split apart again: the listing has no id, the
entry re-keys by name+year, and the relation lands on a freshly minted duplicate.
Turning it back on and running another scan re-derives the merges identically, so
this is normally self-correcting.

The exception is worth knowing before you toggle anything. A canonical row that
exists *only* because of this plugin — one created by **Tag movies no other
providers have**, whose relations all come from a scoped account — loses every
relation when merging is off, and Dispatcharr's scan prunes relation-less rows.
The tagged row is then gone, and the poster and plot tiers have nothing to
resolve against, so that title stays split until the detail tier or an approval
re-tags it. Titles where some other provider supplies the tmdb natively are
unaffected.

Precedence for **series** is **manual approval > poster > plot**; for **movies**,
**manual approval > detail > poster > plot**. The denylist overrides all of them
in both cases. An approval bypasses the variant guard — approving a variant by
name *is* the override.

Quality tags (`4K`, `1080p`, `UHD`) are **not** variants — a 4K copy is the same
edition and should merge.

## Manual approvals

Some entries are unreachable by any signal. A provider can ship a title as a bare
name — empty `stream_icon`, no plot, and no id in its detail payload — and that
includes mainstream films, not just obscure ones. Nothing can be derived from an
entry carrying no metadata. An approval is the way to merge it anyway: you supply
the TMDB id yourself.

### Format

```
<account>:<id>=<tmdb_id>
```

- **`<account>`** — the M3U account name exactly as it appears in Dispatcharr,
  case-sensitive. An approval only applies to the account it names.
- **`<id>`** — the **external series id** for a series, the **stream id** for a
  movie. Both are the provider's id, not Dispatcharr's.
- **`<tmdb_id>`** — the numeric TMDB id of the title to merge into.

Multiple approvals go in one **comma-separated** list:

```
Provider1:12345=67890, Provider2:24680=13579, Provider3:11223=44556
```

Whitespace around each entry is ignored. The parser also accepts newlines, but
the settings field is single-line, so commas are what you can actually type.

One consequence: an account name containing a comma cannot be expressed here.
Rename the account if you hit that.

### Finding the TMDB id

From the title's TMDB page URL — `themoviedb.org/movie/<id>-<slug>`, where the
leading number is the id. For a series it's the `/tv/<id>-<slug>` number. Use the id of the
**canonical** entry, the one you want the duplicate folded into; if that entry is
already tagged in Dispatcharr, its existing `tmdb_id` is the value you want.

### Finding the provider id

The repo ships a helper for exactly this — `tools/explain_merge.sh`. Set `TITLE`
to a fragment of the name, run it on the Dispatcharr host, and it prints the
tagged rows, the id-less ones, **why** each id-less row is unreachable, and a
ready-to-paste approval line. It is not part of the plugin zip; it runs against
the container from outside.

Use a distinctive *fragment* rather than the full title — it sidesteps shell
quoting around apostrophes and matches providers' varied punctuation.

If you would rather not use the script, the same lookup by hand:

```bash
docker exec dispatcharr python manage.py shell -c '
from apps.vod.models import M3UMovieRelation, M3USeriesRelation
print("MOVIES")
for r in M3UMovieRelation.objects.filter(movie__name__icontains="[TITLE]").select_related("movie","m3u_account"):
    print("  ", r.m3u_account.name + ":" + str(r.stream_id), "| tmdb", r.movie.tmdb_id, "|", r.movie.name)
print("SERIES")
for r in M3USeriesRelation.objects.filter(series__name__icontains="[TITLE]").select_related("series","m3u_account"):
    print("  ", r.m3u_account.name + ":" + str(r.external_series_id), "| tmdb", r.series.tmdb_id, "|", r.series.name)
'
```

Replace `[TITLE]` with part of the title. The left-hand column is already in
`<account>:<id>` form — append `=<tmdb_id>` and paste it into the setting. The row
with a `tmdb` value is the canonical (that number is your `<tmdb_id>`); the row
showing `None` is the duplicate you need to approve.


### Verifying

Check the approval is recognized **before** running a refresh. Everything below
is read-only and makes no provider calls, so none of it needs dry run turned on.

**Movies — Movie merge status.** Its output leads with a short summary rather than a
list, so the UI shows it in full. `projected_by_tier` should now count a
`manual`; if you added one approval, that count rising by one is the
confirmation. Note **Series merge status covers series only** and will never
show a movie approval.

**Series — read the file, not the popup.** **Series merge status** can report
hundreds of entries and the UI truncates long action output, so run the action
(which writes the file) and then read it:

```bash
docker exec dispatcharr python -c "
import json
d = json.load(open('/data/plugins/dispatcharr_vod_merge/series_status.json'))
print('tiers:', d.get('tiers'), '| approvals loaded:', d.get('approvals'))
for m in d.get('matches', []):
    if m.get('tier') == 'manual':
        print(m)
"
```

`approvals loaded` is worth checking on its own: it is the count the plugin
actually parsed, so a value of `0` means the setting did not parse rather than
that the entry did not match.

**After the refresh**, confirm the merge landed. The audit log lives in the
database, so this works without clicking anything:

```bash
docker exec dispatcharr python -c "
import json
from core.models import CoreSettings
v = CoreSettings.objects.get(key='dispatcharr_vod_merge_log').value
d = v if isinstance(v, dict) else json.loads(v)
for e in d.get('entries', []):
    if e.get('tier') == 'manual':
        print(e.get('kind'), e.get('action'), e.get('account'), e.get('stream_id'),
              '->', e.get('tmdb_id'), '| canonical', e.get('canonical_id'),
              '| creates_new_row', e.get('creates_new_row'), '|', e.get('name'))
"
```

`creates_new_row: True` is the one result to look at twice — it means no existing
row held that tmdb id, so the approval will mint a newly tagged entry instead of
folding into an existing one. That is usually a sign of a wrong id.

Once the merge lands the entry is no longer id-less, so it drops out of **Movie
detail status** entirely. After the fact the audit log is the record, not the
status action.

### Cautions

Use them sparingly. A name that looks unique in your library may not be unique in
the world. In live testing only a couple of series duplicates ever needed a human
decision, and they split both ways: one was a distinctive title with an agreeing
year and was safe to approve; the other was a short, common word that names
several unrelated shows, and approving it would have merged the wrong one. That
asymmetry is the whole reason there is no automatic name-matching tier.

An approval is trusted completely: it outranks every derived signal, bypasses the
variant guard, and ignores **Tag movies no other providers have**. A wrong tmdb id
merges the entry into the wrong title, and the scan will keep re-deriving that
merge on every run until you remove the line. The only thing it does not override
is **Never merge**.

Approvals are keyed on the provider's id, and providers do sometimes renumber. An
approval whose id no longer exists simply stops applying — it does not error, so
it can go stale quietly.

## Actions

| Action | Does |
| --- | --- |
| **Show status** | Five short lines: whether the plugin is active in this worker, what merges where, whether each guard is installed, and the nightly schedule. Index sizes are under **Series merge status**. |
| **Movie merge status** | Read-only, no provider calls. What would be merged for movies and how much detail backlog is left. Full list written to `movie_status.json`. |
| **Series merge status** | Read-only, no provider calls. What would be merged for series, by which signal. Full list written to `series_status.json`. |
| **Preview adding accounts to movie merging** | Read-only, no provider calls. For each account not yet in *Limit movie merging to accounts*, what adding it would merge and how many synced movies would get a new Dispatcharr id. Affected titles written to `merge_whatif.json`. See [Adding another account](#adding-another-account). |
| **Fetch movie details** | Runs the sweep manually, bounded by *Movie details per manual run*. |
| **Movie enrichment status** | Read-only, no provider calls. How much of the wanted set resolves, how many copies still need a lookup or a measurement, and whether the last enrichment run is still going or how it ended. |
| **Episode enrichment status** | Read-only, no provider calls. Which shows and episodes episode enrichment covers, where that comes from, how many copies are left per provider, roughly how many nights they need, and how the last run went for episodes. |
| **Enrich movies and episodes** | Starts a background run: episodes in scope first (if enabled), then provider detail for the next batch of wanted movie copies, then analyzes any movie streams still without information with ffprobe (if enabled). Returns at once; the result appears under **Movie enrichment status**. |
| **Show injection log** | The audit trail. |
| **Clear injection log** | Resets it. |

## Rollout

1. **Preview.** Read-only, no provider calls. Uses the same decision function the
   wrapper uses, so it cannot disagree with what a real run would do.
2. **Set the account allowlists** to the untagged provider.
3. **Turn dry run off**, run a VOD refresh, confirm the duplicates collapse.
4. **Run a second refresh.** This is the point of the whole design — confirm the
   merges persist.
5. For movies, **enable the nightly sweep** and check *Movie merge status* the
   next day.

### Adding another account

Adding an account to **Limit movie merging to accounts** merges its duplicates
for real at that account's next refresh, and there is no rehearsal for it:
turning **Dry run** on is *not* a preview, because it undoes every existing merge
at the next scan (merges last only while the plugin keeps re-applying them).
Taking the account back out again undoes its merges the same way.

So before adding one, run **Preview adding accounts to movie merging**. For
every active XC account not yet in scope it runs the same decision a real scan
would, against the same index and manual approvals, and changes nothing. It
reports, per account:

- how many of its id-less copies would merge, and by which signal, and how many
  would become newly tagged titles;
- **how many titles would get a new Dispatcharr id.** When every copy of an
  id-less title moves into another title, nothing holds the old one up any
  more, so it is removed — and anything that pointed at its id, such as a synced
  `.strm` file, points at nothing until it is re-pointed. A title that keeps
  other copies keeps its id;
- with a wanted set configured, **how many of those are titles you sync**, and
  how many of them fold into a title you *also* sync — a duplicate in your
  library that the merge would collapse;
- how many copies have not been looked up yet. Once the account is in scope the
  nightly sweep fetches their detail, which can find more merges than the
  preview can see today.

The titles behind the synced counts are written to `merge_whatif.json`, so you
can check them, or decide the ones to keep apart with **Never merge**, before
switching anything on.

## Movies: what to expect

Movie listings are much thinner than series listings, and *how* thin is
**provider-dependent** — this is the single biggest variable in what the plugin
can do for you.

Live testing found both extremes on the same library. For some providers, id-less
movie entries carried almost no TMDB artwork and no usable plot at all — the free
tiers are effectively dead there and the detail sweep does nearly all the work.
Another provider attached TMDB artwork to virtually everything while supplying no
ids whatsoever, and for that one the poster tier alone handled the large majority
of a category on its own, with the sweep mopping up the remainder.

Do not plan around either shape. **Measure yours** with **Series merge status**
and **Movie merge status** before enabling anything — between them they report what
each tier would do against your actual data, without making a single provider
call.

### The nightly detail sweep

**Fetch movie details** looks up `get_vod_info` for id-less movie relations and
stores the result on the relation. It **collects data only and merges nothing** —
no `Movie` row is created, deleted, renamed or repointed by the sweep itself. The
next scan does the merging, from stored data, with no HTTP at all.

Three properties worth knowing:

- **It skips anything a free tier already reaches.** No point spending an HTTP
  call on a relation the poster index will merge for nothing.
- **It goes newest-first**, and in live testing the difference was stark: the
  newest id-less relations returned a tmdb almost every time, while the oldest
  returned one almost never. Old bulk imports are untagged long-tail content;
  recent arrivals are both well-described and the ones actually duplicating your
  library. Oldest-first would spend most of its calls on the least useful end.
- **The candidate set shrinks permanently.** A relation whose detail is stored is
  never fetched again, whether or not it yielded an id. Cost is one-time per
  relation, not nightly.

Because the nightly sweep is deliberately **unbounded** — a bounded one would
take a week to drain a large new category at 50 a night — adding several large
categories at once produces a correspondingly large burst of sequential provider
calls. Raise **Delay between detail calls** *before* the add, not after a
rate-limit.

### Why the sweep runs on the `dvr` queue

A plugin's `@shared_task` sent to the default prefork queue is **rejected**: that
worker's consumer runs in the main process, which never imports plugins, so it
sees an unregistered task name. The threads-pool `dvr` worker does register them.
That is the only reason for the queue override, and why changing it is marked
advanced.

### Why this doesn't call the core movie refresh

The sweep deliberately does **not** call `refresh_movie_advanced_data`. That core
task routes through `handle_movie_id_conflicts`, whose "preserve the user's
selection" policy **deletes the canonical `Movie` row and keeps the id-less
orphan** — inheriting the orphan's raw provider name and a new UUID. It fires
precisely when the detail's tmdb belongs to another row, which is every candidate
here, so running it across thousands of relations would rewrite the library.

It can also abort part-way. To dodge a partial unique index it first nulls the
canonical's `tmdb_id` in a standalone write, with no surrounding transaction; if
any id-less row already holds that `(name, year)`, Postgres rejects it, the error
is swallowed into a return string, and the relation is left permanently
re-fetching.

Fetching the payload ourselves and letting the *scan* do the merging avoids both
problems entirely. Once a movie has been merged the core task becomes safe again,
because the id it would set is already set.

## Protecting against a destructive core merge

This is a **bug fix, not a feature**, and it applies whether or not you use any
of the merging above. It is on by default.

When an on-demand movie refresh finds a TMDB id in the provider's detail that
already belongs to a different `Movie` row, Dispatcharr's
`handle_movie_id_conflicts` keeps the movie being refreshed and **deletes** the
pre-existing one, describing this as preserving "the user's selection".

On that path it is backwards. The movie being refreshed is the freshly-minted
duplicate — the listing carried no id, so it keyed by `name+year`, and
`lookup_by_name_year` only matches rows with *both* ids null, so it cannot see
the id-bearing canonical. The row deleted is therefore the established one,
holding most of the relations, the better name, and the UUID your other tools
have already indexed. The survivor inherits the provider's raw listing name and a
new id.

It fires on any UI movie open, or any XC `get_vod_info`, for an affected title —
so a client that fetches movie detail in bulk can trigger it at scale,
unattended. It can also abort part-way, leaving a relation that re-fetches and
re-fails indefinitely.

**With this setting on**, the duplicate's relation is repointed onto the
canonical and nothing is deleted. That is the direction Dispatcharr's own caller
already implements — it has a branch for exactly this case which is unreachable
only because the function never signals it.

The trade, stated plainly: the row you were viewing becomes relation-less and is
pruned by a later scan, so that one page may look slightly stale until you
reload. A transiently stale page is clearly preferable to permanently losing the
canonical, but it is a real difference rather than a free win.

Prevented merges appear in the injection log with their own action, so you can
review them as a group. **Show status** reports whether the protection is active
in that worker, which matters because a working protection is invisible — nothing
bad happening looks exactly like it never firing.

Turn it off only if your Dispatcharr version has fixed this upstream.

## Preserving detail a refresh drops

A second upstream fix, unrelated to merging, controlled by **Preserve essential
movie detail** (on by default).

Every time Dispatcharr fetches a movie's detail it **replaces** what it stored
last time rather than merging into it. Providers are not consistent between
calls: one that returned a full stream description on Monday can return a plot
summary and nothing else on Tuesday, and the second response silently erases the
first. Nothing reports it, and the loss only shows up later as a title that
stopped ranking correctly or stopped merging.

Three keys are worth more than the payload they arrive in, so they are put back
if a fetch drops them:

- **`tmdb_id`** — the provider's own id, this plugin's strongest movie signal. If
  it disappears, a duplicate this plugin could have merged becomes unmergeable
  again, silently.
- **`video`** — measured resolution and codec, as opposed to whatever the stream
  name claims.
- **`audio`** — codec and channel count. This one has no fallback anywhere
  downstream: absent means "no opinion", so losing it does not weaken a quality
  comparison, it removes one side of it entirely.

**A value the provider actually sent always wins.** This only refills a hole; it
never puts stale data back over a real answer. Restored keys go to the injection
log with their own action, and **Show status** reports whether the guard is live
in that worker.

### What the sweep records, and what it leaves alone

Dispatcharr marks a relation whose detail it has fetched with two fields,
`detailed_fetched` and `last_advanced_refresh`. Between them they are the only
record anywhere that a **client** asked for that movie. Versions before 1.2.0
set both from the detail sweep, which destroyed the distinction: every relation
the sweep touched looked like one somebody had requested.

Since 1.2.0 the sweep records its own timestamp under its own key in the
relation's `custom_properties` and leaves Dispatcharr's fields alone. The rule
behind it is that **a sweep must not write the field it reads**.

If you ran the sweep on an earlier version, its marks are still there and are
**harmless**. Dispatcharr's 24-hour skip only considers them fresh for a day,
so they suppress nothing after that, and anything reading the record sensibly
reads it as "asked for recently" — a window those old timestamps have already
fallen out of. There is no cleanup step to run.

## Enriching the movies you sync

Unrelated to merging. Off by default, and it does nothing at all until you give
it a file to read.

Dispatcharr can rank a movie's candidate copies by measured resolution and audio
rather than by whatever the stream name claims — but only where that data has
been fetched. Two things get in the way.

**The detail endpoint only ever refreshes one copy per movie.** It picks the
highest-priority account's and stops. That is a structural limit, not a setting,
and ranking compares copies against each other, so data for one of six settles
nothing. Worse, partial coverage is actively harmful: a copy with no audio data
scores zero, so an enriched stereo track can beat an unenriched surround one.

**Fetching detail for your whole library is the wrong answer.** Most of a large
catalog is content you will never watch. The useful set is the few thousand
titles you actually sync — and only your `.strm` generator knows which those
are.

So it publishes them, and this reads them. Point **Movie wanted set
file** at the file, turn on **Enrich wanted movies**, and run **Enrich
movies**. It fetches provider detail for every candidate copy of every wanted
title, directly per copy, and measures what that could not fill if you have
turned measuring on (below). Each run takes the next batch, in the background;
run it again to continue.

**Run Movie enrichment status first.** It makes no provider calls and tells you how
many titles resolve, how many copies they have between them, and how many still
need a lookup — so you know the size of the job before starting one.

### Wanted set file format

A small JSON file, written by whatever syncs your library and readable by
Dispatcharr at the path you give in **Movie wanted set file**. Rewrite it after
every sync.

```json
{
  "schema": 1,
  "generated_at": "2030-01-01T06:00:00Z",
  "generator": "my-sync-tool",
  "count": 2,
  "tmdb_ids": [12345, 67890],
  "unidentified": [
    {"stream_id": 111, "name": "Example Film (2020)", "resolved_tmdb_id": 24680}
  ]
}
```

| Field | Required | Meaning |
|---|---|---|
| `schema` | yes | Must be `1`. |
| `generated_at` | yes | When the file was written, ISO 8601 in UTC. |
| `generator` | no | Free text naming the tool. Informational only. |
| `count` | yes | Must equal the number of entries in `tmdb_ids`. A cheap check against a file written by a sync that stopped part-way. |
| `tmdb_ids` | yes | TMDB ids of the movies you sync. Each is matched to the Dispatcharr movie carrying that id. May be empty if `unidentified` is not. |
| `unidentified` | no | Movies you sync that have no TMDB id in Dispatcharr — often the ones most in need of enrichment, since a provider that ships no id usually ships no details either. |

Each `unidentified` entry has:

- `stream_id` (required) — the movie's Dispatcharr id, which is the stream id
  Dispatcharr's Xtream Codes output gives for it.
- `name` (optional) — the movie's name exactly as Dispatcharr shows it.
- `resolved_tmdb_id` (optional) — a TMDB id your tool found by its own lookup.

Leave an optional key out rather than sending it as `null`.

**Why ids alone are not enough.** Dispatcharr's movie ids change whenever a
provider re-creates its catalog, so a `stream_id` from your last sync may
already be gone. An entry is matched by `stream_id` while that movie exists;
failing that, by `name`, but only when exactly one movie has that name. A
`resolved_tmdb_id` is never used on its own — it came from a lookup nobody
verified — so it can only confirm a match the other two made, and if it
disagrees, the entry is skipped. Entries that cannot be matched are skipped and
counted in **Movie enrichment status**; they are expected after a catalog change and
come back with your tool's next sync.

### What it refuses to do

If the file is missing, unreadable, malformed, of an unknown schema, internally
inconsistent, or older than two weeks, **nothing happens**. It never falls back
to enriching everything. A mistake in the enrichment costs you some missing
metadata; a mistake in the thing deciding how much work to do would cost
thousands of provider calls on a set nobody asked for.

Missing and unreadable are reported separately on purpose. A permissions
mistake would otherwise look identical to "no file yet", and quietly disable
the feature with nothing to find.

### Why repeated runs are cheap

Each copy records that it was *attempted*, not merely whether it succeeded. A
provider that answered and had nothing more to give is not asked again —
otherwise every run would re-ask for exactly the copies that never answer.
Genuine errors retry after a week.

So the first run does the work, and later runs cost almost nothing until you add
titles.

### Measuring the rest

Harvesting only reaches what providers are willing to say, which on a real
library is a minority of copies. **Use ffprobe to analyze streams with no
provider details** handles the remainder by opening each one briefly and reading it. It
is a second step of **Enrich movies**, not an action of its own, and it only
ever takes copies whose provider lookup has already been tried and come back
without video and audio — the free step always goes first.

This is also the only way to learn whether a copy is Dolby Vision without a
fallback layer — information no provider payload has ever contained, and which
decides whether a stream renders correctly on non-DV hardware.

**Treat it as a different kind of operation from everything else here.** A
detail lookup is one request and milliseconds. A measurement opens the actual
media and holds a provider connection slot for several seconds, competing with
playback for it. The batch size defaults to three for that reason.

Enrichment **runs in the background**: the button returns immediately, and the
result of both steps appears under **Movie enrichment status** (and in the log as
`[VOD-MERGE] stream probe:` for the measuring step). The record of the last run
is kept in Dispatcharr's database, so it survives a plugin upgrade. Only one
enrichment run is ever active — starting another while one is going reports that
and does nothing, since two runs on a one-connection account would collide with
each other.

**A provider that is busy with playback is not measured.** Many IPTV accounts
permit only one simultaneous connection, and on such an account a measurement
and a playing stream cannot coexist — you may lose the measurement, the
playback, or both. So before every measurement the plugin asks Dispatcharr the
same question it asks before admitting a viewer: does this account have a free
slot? If not, that account is skipped for the rest of the run, nothing is
recorded against its copies, and **Movie enrichment status** names it. Its copies do
not count toward the run's batch, so the measurements go to providers that are
free. On a
one-connection account that means it is only ever measured while nothing is
playing from it. Live TV and VOD playback both count.

> **One narrow window remains:** playback that *starts during* a measurement.
> Dispatcharr does not see the measurement's connection, so it may admit the
> viewer, and on a one-connection account the two then collide for the few
> seconds the measurement has left (at most thirty). Reserving a slot would
> close that window, and is deliberately not done: Dispatcharr has no cleanup
> for a reserved slot that is never released, so one interrupted run could
> leave a one-connection account refusing all playback until the next restart.

A measurement that gets cut off part-way is recorded as a retryable error
rather than as "this stream has nothing", so a collision costs you a retry and
not a permanently unmeasurable copy.

A failed measurement is recorded with a short reason — for example `http 404`,
`connection refused` or `timeout` — and **Movie enrichment status** shows the most
common one. The provider's own error text is never kept, because it includes
the stream URL, and with it the account's credentials.

A provider that answers `http 400`, `404` or `410` for a stream has said that
stream is no good; that failure is recorded against the copy and says nothing
about the provider. Other failures — refused or reset connections, timeouts,
`401`/`403`, server errors — can mean the provider itself, and those are what
the breaker counts.

Once a provider has said a stream is no good, that copy stays a suspect: if it
fails again on its retry, with any error, the failure is blamed on the stream
too, not counted against the provider. Providers often keep listing files they
can no longer serve, and the same dead file may answer `400` one week and a
server error the next. A copy that fails like this twice in a row is **dead**:
it is retried every 30 days instead of every week, in case the provider fixes
it. A stream that never answers at all gets there too: once it has been held
three runs in a row (above), its next failure makes it dead. **Movie enrichment status** shows dead copies per provider as a third number,
`left lookup/measure/dead`, once there are any.

If several measurements against one provider fail in a row, the rest are
abandoned for that run, and those failures are not recorded as errors —
repeated failure says the provider is not answering, not that each individual
stream is bad. The copies involved are **held**: moved to the back of the queue,
so a few streams that keep failing cannot block everything behind them. A copy
held three runs in a row is treated as a bad stream after all and waits the
normal week. **Movie enrichment status** reports how many copies the last run held.

### Faster on a large wanted set

Two things keep a big backlog from taking weeks.

**Providers are measured side by side.** Each provider has its own connection
limit, so measuring copies from different providers at the same time costs
none of them anything more than measuring them in turn — and measuring is most
of a night's work. Each provider login gets its own lane, measured one copy at
a time with its own spacing; accounts that share one login share a lane, so
they never overlap. The busy, not-answering and breaker checks all still apply
per provider. **Ffprobe lookups per run** is the total for a run across all
lanes, so with several providers it is worth raising it — each lane then gets
a larger share of every batch.

**Lookups stop for an account that never answers them.** Some providers return
no video or audio details at all. Once an account has answered 50 lookups
without a single one carrying video and audio, its remaining copies are marked
as looked up — no request is made — and go straight to measuring, which is
where they were always going to end up. The rule learns from what each account
actually returns, so an account that describes even a few of its copies keeps
being looked up. **Movie enrichment status** marks such accounts with `*`.

**Movie enrichment status** estimates the nights a backlog needs from each account's
own results so far: how often its lookups fill a copy, and therefore how many
measurements are still to come, with measuring time set by the busiest
provider rather than the total.

### When a provider is down

A provider that is not answering at all is skipped, not hammered. Before each
batch every provider with work waiting gets one quick sign-in check, tried
twice; one that fails both is left out of that batch — before the batch is
chosen, so the healthy providers still get a full batch — and nothing is
recorded against its copies. The next batch checks again, so a provider that
comes back during the night is picked up.

A provider that stops answering *part-way* through is caught by a breaker:
after several failed lookups in a row it is left alone for the rest of the
night, and those failures are not recorded as errors either; the copies are
held for the back of the queue, as on the measuring side. Recording them would
put every copy that happened to be queued during the outage into a week-long
retry wait. An isolated failure on a provider that is otherwise answering is still
recorded and retried after a week, as before. **Movie enrichment status** names any
provider skipped or stopped this way.

### Checking 4K copies for Dolby Vision

A copy whose provider supplied resolution and audio is normally never measured
— there is nothing to fill. But no provider payload carries the Dolby Vision
record, and that record is what tells a DV stream *without* a fallback layer
(which renders with the wrong colors on non-DV hardware) apart from one that is
safe anywhere. DV lives almost entirely on 4K copies, so with **Also ffprobe 4K
copies for Dolby Vision** on, a copy the provider described as 4K gets one
measurement anyway.

"4K" uses the same rule the quality-ranking plugin uses, so the copies checked
are exactly the ones it ranks as 4K: the larger dimension within 5% of 3840
(cropped widescreen masters are often a little narrower), or a height of 2160.

Each copy is checked once, under the same retry rule as every other
measurement, and only with whatever is left of the run's ffprobe budget after
copies with no details at all. If the measurement finds a DV record, it is
added to the provider's existing video details — every value the provider sent
is kept — because that is where the ranking plugin looks for it. **Enrichment
status** shows how many 4K checks are waiting, and the last run reports how
many were checked, and — across every measurement, not just these — how many
copies were DV and how many of those have no fallback layer.

### Running it nightly

Turn on **Enrich wanted movies and episodes nightly** and enrichment runs by itself at
**Nightly enrichment start hour**. Each night it repeats the same batches **Enrich
movies** runs — lookups first, then measurements — until one of these happens,
and **Movie enrichment status** says which:

- **the time limit is reached** — the normal end of a night while there is a
  backlog; the rest continues the next night;
- **nothing is left to try** — the backlog is done;
- **the rest is on providers that are busy or not answering** — what remains
  needs a provider that is in use, or that stopped responding earlier in the
  night (it is not asked again until the next night);
- the wanted set was refused, or the run lost its lock — as for a manual run.

It is the same run as the button, under the same rules: one run at a time, no
measuring of a busy provider, and the same lock. If a manual run is going when
the timer fires, the nightly run does nothing that night rather than queuing
behind it.

**Movie enrichment status** shows roughly how many nights the current backlog needs at
the current settings — an estimate, not a promise, but enough that a large
wanted set never turns into weeks of nightly provider traffic by surprise.
Episodes are measured first each night, so that estimate includes the episode
copies waiting ahead of the movies; **Episode enrichment status** shows the
nights for the episodes alone.

Pick an hour clear of anything else that uses your providers: backups, the
nightly merge sweep, provider refreshes, and recordings. The start hour is
written into Dispatcharr's scheduler only on **Enable** or a restart; turning the
feature off takes effect at once, because the run checks the switch when it
fires.

## Enriching upcoming episodes

The same measuring, for TV. Most providers describe their episodes. One that
does not leaves VOD Preferences comparing a known copy with an unknown one, and
an unknown copy can be anything, including a 4K Dolby Vision copy nobody can see
until something measures it.

Turn on **Enrich wanted episodes** (and ffprobe), and each enrichment run measures
episode copies with no video size or no audio, **before** movies. Copies the
provider describes as 4K get a Dolby Vision check too, under **Also ffprobe 4K
copies for Dolby Vision**. The same budget, busy-provider check, breaker,
dead-stream rules and held copies apply as for movies.

### Which episodes

Under **Episode enrichment scope**, **Upcoming episodes** (the default) covers what is about to be watched:

- **Shows you played recently:** the next few episodes after the furthest one
  you reached (**Episodes ahead of the last one played**), continuing into the
  next season. If you last watched S1E10 of a 12-episode season and look 5
  ahead, that is S1E11, S1E12 and S2E1 to S2E3. Comes from
  [VOD Preferences](https://github.com/andyj682/dispatcharr_vod_preferences)
  1.5 or later, which records what you play.
- **Shows airing now:** their latest season. After a one-time catch-up, that is
  just each week's new episodes. Comes from
  [VOD Episode Sweep](https://github.com/andyj682/dispatcharr_vod_episode_sweep)
  1.3 or later, which tracks airing schedules. A show whose next episode is
  only due soon is left out until it airs.

Each source is optional. Without VOD Preferences there are no played shows;
without VOD Episode Sweep (or with its airing priority off) there are no airing
shows; without either, nothing runs. **Episode enrichment status** says which
sources are in use. An airing list more than about two days old (sweeps
stopped) is treated as missing, not trusted.

**Whole watchlist** covers every episode of every show VOD Episode Sweep
watches, starting from season 1 and working through all shows in step (each
show's next few episodes before any show goes deeper), with recently played
shows still first. On a library where one provider describes nothing this is a
long queue: weeks of nightly runs to clear, then only new episodes. That is the
point of the setting, so it is never the default.

Specials (season 0) are not included. An episode the provider has not listed
yet simply enters the window on a later night, once a refresh lists it.

### Where the measurements go

Into the fields Dispatcharr itself keeps for an episode copy and hands to
clients: the video and audio blocks of the copy's episode info (`info.info`).
Only what the provider left out is filled in, and anything the provider sent
always wins. So VOD Preferences, your client, and any other plugin see the
measurements without knowing this plugin exists.

There is one catch: **Dispatcharr rewrites an episode copy's stored details
every time the show is refreshed**, which happens daily for watched shows and
whenever a show is opened. This plugin therefore carries its measurements
across each refresh: just before Dispatcharr rewrites a show's copies, it notes
which ones it measured, and puts the measurements back right after, by the same
fill-in rule. If a provider starts describing a copy itself, its values win
from then on. If the plugin is turned off, the measurements disappear at each
show's next refresh, and a copy that loses them some other way is simply
measured again on a later night.

### Timing

Episodes run first in each enrichment run, with the same time limit. New
episodes appear in Dispatcharr when a show is refreshed, which for watched shows
is VOD Episode Sweep's daily sweep. **Schedule nightly enrichment after that
sweep has finished**, so a new episode is measured the same day it is listed.
An enrichment run before the sweep still works; new episodes are just measured
a night later.

### For other plugins

Measurements are written to the standard fields, so a reader needs nothing from
this plugin:

| Where | What | When |
| --- | --- | --- |
| Episode copy: `custom_properties.info.info.video` / `.audio` | ffprobe-style blocks; the video block carries the Dolby Vision record (`side_data_list`) when there is one | Only filled where the provider left them out. A Dolby Vision record is added to a provider's own video block that has none |
| Movie copy: `custom_properties.detailed_info.video` / `.audio` | The same | The same rule |

`custom_properties.ffprobe_info` (the whole measurement) and
`custom_properties.vod_merge` (when it was measured and how that went) are this
plugin's own bookkeeping, not a contract. A missing Dolby Vision record means
**unknown**, not "no Dolby Vision": the copy may never have been measured. And
without this plugin, an episode copy's fields hold only what its provider sent.

## Surviving an empty provider listing

A third upstream fix, unrelated to merging, controlled by **Prevent catalog
deletion after an empty listing** (on by default).

Every VOD scan ends with a cleanup pass. It deletes any relation the scan did
not see, and then deletes every library item left with no relations from any
account. That is right while "the scan did not see it" means "the provider no
longer has it".

It is wrong when a provider's movie endpoint returns an **empty list**. The scan
sees nothing, so every relation on that account is stale, so all of them go —
along with every title that account was the only source for. The titles return
on the next good scan, but as **new rows with new ids**. Saved links break, and
anything that remembered the old ids silently points at nothing.

This is observed behavior, not a worry. On one library an empty movie listing
removed an account's entire set of movie relations and thousands of library
items in a single scheduled refresh — while that same account's series, fetched
seconds earlier over the same connection, came back complete. It is the kind of
failure that leaves almost no trace: the cleanup reports itself as routine, and
the count it logs is the smaller of the two numbers involved.

Dispatcharr already guards the equivalent case one level up — a provider that
returns no *categories* aborts the refresh instead of acting on the gap. The
reasoning simply was not carried down to the movie and series lists.

With this on, the plugin checks whether the scan that just finished saw **any**
of that account's existing content. If it saw none, the cleanup is skipped for
that scan and runs normally on the next one that returns something. The refusal
is recorded in the log with its own action and appears in Dispatcharr's own
cleanup line, so you do not have to go looking for it.

**Only a completely empty result is refused.** A listing that merely comes back
short is left alone. That is deliberate: a threshold would also block a catalog
that has genuinely shrunk, and because the unpruned rows keep the total high it
would keep blocking it for ever. A partially short listing does proportional
damage and is a real gap — it belongs upstream, and has been reported there.

Turn it off only if your Dispatcharr version has fixed this upstream.

## Known limits

**The plot tier does much less for movies than for series.** It is a backup
signal by design, and for movies the tiers above it do most of the work. It also
has less to work with: series listings routinely carry a `plot`, while in live
testing movie listings almost never did — the movie plot index came out orders of
magnitude smaller than the poster index. It costs nothing to keep, catches real
duplicates when a provider does supply descriptions, and the detail tier covers
the same ground for movies. Just don't size your expectations on the series
behavior.

**Poster matching requires TMDB-hosted URLs.** Some providers mirror TMDB artwork
onto their own CDN, preserving the asset basename but not the hostname, and those
are not matched. In live testing this was rare enough not to be worth relaxing
the check for — but it is provider-specific, so a library whose providers all
mirror would see less from the poster tier.

**Entries with no metadata at all cannot be merged automatically.** Some
providers ship even mainstream titles as a bare name with an empty `stream_icon`,
no plot, and no id in the detail payload. No signal can reach those; their number
is a property of the provider, not of this plugin.
[Manual approvals](#manual-approvals) are the escape hatch.

## Variant editions are deliberately not merged

A separate row is the only way Dispatcharr can represent "same title, different
edition" — relations carry no edition label, so merging a black-and-white cut
into the canonical would make its streams silently selectable for the normal
version. Leaving it unmerged keeps it as its own library entry, which is the
faithful representation until upstream has a notion of editions.

Declined variants are logged on **every** scan by design. That is a standing
decision being restated, not a state change.

## After the first merge

Observed on a real merge:

**Orphan rows clean themselves up.** The scan prunes a row left with no
relations, so duplicates disappear in the same refresh that merges them.

**Relation rows survive and keep their ids.** They are repointed via
`bulk_update`, which does not fire `auto_now`, so even `updated_at` is unchanged.
Merging does not churn relation identity.

**A merged series' episodes need one refresh.** Deleting the orphan `Series`
cascades away its `Episode` rows and their `M3UEpisodeRelation` rows, so the
merged relation starts with no episode streams. Most relations come back with
`episodes_fetched=False` and refresh on demand, but any relation that *had* been
episode-refreshed before the merge is left claiming `episodes_fetched=True` while
holding none — and the gated callers (UI browse, XC `get_series_info`) skip it on
that basis.

Note also that after the merge nothing advertises the merged provider's relation
over XC — `get_series` publishes only the highest-priority relation per series —
so the gated paths will not target it again either way. Two things do:

- `batch_refresh_series_episodes(account_id, series_ids=[...])`, a core task,
  which bypasses the 24h gate when given explicit ids.
- A sweep that refreshes *every* relation of a series (e.g.
  `dispatcharr_vod_episode_sweep`), which uses that same call and therefore
  repairs blocked and unblocked relations alike.

If the merged provider is low priority it never wins stream selection anyway, so
this only affects failover depth — worth fixing, rarely urgent.

## Audit trail

Every injection — and every declined variant or denylisted entry — is recorded in
a durable `CoreSettings` row (`dispatcharr_vod_merge_log`, newest 5,000),
viewable via **Show injection log**. A merged title should surface for review
rather than changing state quietly, particularly if you drive a `.strm` generator
that keys on Dispatcharr ids.

Each entry records the **signal that matched** (`detail`, `poster`, `plot` or
`manual`), so the tiers can be reviewed as separate classes.

The plugin writes three JSON files into its own config folder, because the UI
truncates long action output:

| File | Written by | Contents |
| --- | --- | --- |
| `series_status.json` | **Series merge status** | Every series that would merge, and by which signal |
| `movie_status.json` | **Movie merge status** | Every movie that would merge, plus the sweep backlog counts |
| `injection_log.json` | **Show injection log** | The full audit trail, not just the newest entries shown in the UI |

**The files are complete; the UI shows counts only.** Dispatcharr renders action
output in a popup that does not scroll and does not allow text selection, so a
per-entry listing there is unreadable no matter how short it is. Both status
actions therefore print a fixed handful of summary lines — index sizes, counts,
the projection by tier — and nothing else. The per-entry detail is in the file,
which is never truncated; on a first run against a large untagged provider that
can be thousands of entries.

One place a cap does apply: the JSON payload the action hands back to the web UI
is limited to 200 matches, since sending thousands would bloat the response for
no benefit when the popup shows 10. When that happens the payload carries
`matches_truncated: true` and `matches_total`. **The file on disk is unaffected**
— if you are reading `series_status.json` or `movie_status.json`, you are seeing
everything.

All three are regenerated on each run, so copy `series_status.json` aside before a
first merge if you want it as a record — once a duplicate is merged it no longer
appears in the preview.

**Copy it somewhere outside the plugin folder.** Uploading a plugin zip replaces
that folder's contents, so a snapshot kept beside the plugin does not survive the
next version bump.

## Testing

```bash
py -3 test_logic.py
```

164 tests, no Django, no database, no Docker — the decision logic is pure.
Covers both real-world failure modes that cost debugging time: the size-segment
URL with no filename, and a placeholder asset shared across many titles.

## License

MIT
