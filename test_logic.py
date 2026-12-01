"""
Offline logic tests for VOD Merge.

`patch.py` imports only the standard library at module scope (every Django import
is inside a function), so the decision logic is testable on a laptop with no
Dispatcharr, no database and no Docker:

    py -3 test_logic.py

Cases are drawn from real payloads observed on a live library: the three-provider
poster match for a single show, the `w600_and_h900_bestv2` URL that has no
filename and would otherwise poison the index with a size segment as its key, and
the plot-tier matches that no name scheme could reach (a French-titled canonical,
one truncated with an ellipsis).
"""

import logging
import re
import unittest
import ast
import json
import os
import tempfile
import threading
from datetime import datetime, timedelta, timezone as _tz

import patch


def _cfg(dry_run=False, denylist=None, approvals=None,
         variant=patch.DEFAULT_VARIANT_PATTERN, merge_movies=True,
         tag_unique_movies=False, merge_series=True):
    return {
        "dry_run": dry_run,
        "merge_series": merge_series,
        "merge_movies": merge_movies,
        "tag_unique_movies": tag_unique_movies,
        "movie_accounts": set(),
        "accounts": set(),
        "variant_re": re.compile(variant, re.I) if variant else None,
        "denylist": set(denylist or ()),
        "approvals": approvals or {},
        "index_ttl": 600,
    }


LONG_PLOT = (
    "Patrick Jane, a former celebrity psychic medium, uses his razor sharp "
    "skills of observation and expertise at reading people to solve crimes."
)
OTHER_PLOT = (
    "Sophie Birenbaum is ready for the spotlight as the lead in her high school "
    "musical until she is suddenly facing more drama at home than on the stage."
)


class PosterKeyTests(unittest.TestCase):
    def test_size_segment_is_stripped(self):
        # The real match that motivated the whole approach: same asset, three
        # providers, three different size segments.
        urls = (
            "https://image.tmdb.org/t/p/w600_and_h900_bestv2/acYXu4KaDj1NIkMgObnhe4C4a0T.jpg",
            "https://image.tmdb.org/t/p/w154/acYXu4KaDj1NIkMgObnhe4C4a0T.jpg",
            "https://image.tmdb.org/t/p/w500/acYXu4KaDj1NIkMgObnhe4C4a0T.jpg",
        )
        self.assertEqual({patch._poster_key(u) for u in urls},
                         {"acyxu4kadj1nikmgobnhe4c4a0t.jpg"})

    def test_url_ending_at_size_segment_is_rejected(self):
        # Would otherwise return "w600_and_h900_bestv2" and collide across every
        # title using that size.
        self.assertIsNone(
            patch._poster_key("https://image.tmdb.org/t/p/w600_and_h900_bestv2")
        )

    def test_query_string_and_trailing_slash(self):
        self.assertEqual(
            patch._poster_key("https://image.tmdb.org/t/p/w500/abc123.jpg?width=9"),
            "abc123.jpg")
        self.assertEqual(
            patch._poster_key("https://image.tmdb.org/t/p/w500/abc123.jpg/"),
            "abc123.jpg")

    def test_non_tmdb_and_blank_rejected(self):
        self.assertIsNone(patch._poster_key("https://cdn.example.com/w500/abc.jpg"))
        self.assertIsNone(patch._poster_key(""))
        self.assertIsNone(patch._poster_key(None))
        self.assertIsNone(patch._poster_key(12345))

    def test_non_image_extension_rejected(self):
        self.assertIsNone(patch._poster_key("https://image.tmdb.org/t/p/w500/abc.svg"))

    def test_entry_prefers_cover_then_cover_big(self):
        entry = {"cover_big": "https://image.tmdb.org/t/p/w500/big.jpg"}
        self.assertEqual(patch.entry_poster_key(entry), "big.jpg")
        entry["cover"] = "https://image.tmdb.org/t/p/w154/small.jpg"
        self.assertEqual(patch.entry_poster_key(entry), "small.jpg")
        self.assertIsNone(patch.entry_poster_key({}))


class PlotHashTests(unittest.TestCase):
    def test_punctuation_and_case_are_normalized(self):
        a = patch._plot_hash(LONG_PLOT)
        b = patch._plot_hash(LONG_PLOT.upper().replace(",", " --"))
        self.assertIsNotNone(a)
        self.assertEqual(a, b)

    def test_short_blurbs_rejected(self):
        self.assertIsNone(patch._plot_hash("Season 2."))
        self.assertIsNone(patch._plot_hash("Comedy"))
        self.assertIsNone(patch._plot_hash(""))
        self.assertIsNone(patch._plot_hash(None))
        self.assertIsNone(patch._plot_hash("x" * (patch.MIN_PLOT_CHARS - 1)))

    def test_threshold_boundary(self):
        self.assertIsNotNone(patch._plot_hash("y" * patch.MIN_PLOT_CHARS))

    def test_a_real_one_line_synopsis_is_usable(self):
        # Regression: an 80-char floor excluded this, which is why two Provider1
        # copies of a show failed to merge despite byte-identical plots.
        text = ("The most miserable person on Earth must save the world "
                "from happiness.")
        self.assertIsNotNone(patch._plot_hash(text))

    def test_digest_is_short_and_stable(self):
        h = patch._plot_hash(LONG_PLOT)
        d1, d2 = patch._plot_digest(h), patch._plot_digest(h)
        self.assertEqual(d1, d2)
        self.assertTrue(d1.startswith("plot:"))
        self.assertLess(len(d1), 20)
        self.assertIsNone(patch._plot_digest(None))

    def test_entry_prefers_plot_then_description(self):
        self.assertIsNotNone(patch.entry_plot_hash({"description": LONG_PLOT}))
        entry = {"plot": LONG_PLOT, "description": OTHER_PLOT}
        self.assertEqual(patch.entry_plot_hash(entry), patch._plot_hash(LONG_PLOT))
        self.assertIsNone(patch.entry_plot_hash({}))


def _row(cover=None, plot=None, tmdb="5920", desc=None):
    cp = {"basic_data": {}}
    if cover:
        cp["basic_data"]["cover"] = cover
    if plot:
        cp["basic_data"]["plot"] = plot
    return (cp, tmdb, desc)


class IndexTests(unittest.TestCase):
    def test_unique_keys_are_usable(self):
        idx = patch.build_indexes_from_rows([
            _row(cover="https://image.tmdb.org/t/p/w500/m.jpg", plot=LONG_PLOT),
            _row(cover="https://image.tmdb.org/t/p/w154/m.jpg"),
        ])
        self.assertEqual(idx["poster"], {"m.jpg": "5920"})
        self.assertEqual(idx["plot"], {patch._plot_hash(LONG_PLOT): "5920"})
        self.assertEqual(idx["poster_amb"], set())
        self.assertEqual(idx["plot_amb"], set())

    def test_series_description_also_feeds_the_plot_index(self):
        # A canonical's description may have been written by a different provider
        # than the listing we are matching, so both sources are indexed.
        idx = patch.build_indexes_from_rows([_row(desc=LONG_PLOT)])
        self.assertEqual(idx["plot"], {patch._plot_hash(LONG_PLOT): "5920"})

    def test_placeholder_poster_rejects_itself(self):
        url = "https://image.tmdb.org/t/p/w500/ph.jpg"
        idx = patch.build_indexes_from_rows([
            _row(cover=url, tmdb="1"), _row(cover=url, tmdb="2"), _row(cover=url, tmdb="3"),
        ])
        self.assertEqual(idx["poster"], {})
        self.assertEqual(idx["poster_amb"], {"ph.jpg"})

    def test_boilerplate_plot_rejects_itself(self):
        idx = patch.build_indexes_from_rows([
            _row(plot=LONG_PLOT, tmdb="1"), _row(plot=LONG_PLOT, tmdb="2"),
        ])
        self.assertEqual(idx["plot"], {})
        self.assertEqual(idx["plot_amb"], {patch._plot_hash(LONG_PLOT)})

    def test_ambiguity_is_sticky_regardless_of_order(self):
        url = "https://image.tmdb.org/t/p/w500/ph.jpg"
        idx = patch.build_indexes_from_rows([
            _row(cover=url, tmdb="1"), _row(cover=url, tmdb="2"), _row(cover=url, tmdb="1"),
        ])
        self.assertNotIn("ph.jpg", idx["poster"])
        self.assertIn("ph.jpg", idx["poster_amb"])

    def test_malformed_rows_are_skipped(self):
        idx = patch.build_indexes_from_rows([
            (None, "10", None),
            ({}, "11", None),
            ({"basic_data": None}, "12", None),
            ({"basic_data": "not-a-dict"}, "13", None),
            (_row(cover="https://image.tmdb.org/t/p/w500/ok.jpg")[0], None, None),
            (_row(cover="https://image.tmdb.org/t/p/w500/ok.jpg")[0], "", None),
        ])
        self.assertEqual(idx["poster"], {})
        self.assertEqual(idx["plot"], {})

    def test_int_tmdb_is_normalized_to_str(self):
        idx = patch.build_indexes_from_rows([
            _row(cover="https://image.tmdb.org/t/p/w500/a.jpg", tmdb=5920)])
        self.assertEqual(idx["poster"], {"a.jpg": "5920"})


class ExistingIdTests(unittest.TestCase):
    def test_blank_forms_count_as_absent(self):
        for blank in ("", "0", 0, None, "None", "null"):
            self.assertIsNone(patch.existing_id({"tmdb": blank}), repr(blank))

    def test_real_ids_are_detected(self):
        self.assertEqual(patch.existing_id({"tmdb": "5920"}), "5920")
        self.assertEqual(patch.existing_id({"tmdb_id": 5920}), "5920")
        self.assertEqual(patch.existing_id({"imdb": "tt0903747"}), "tt0903747")
        self.assertIsNone(patch.existing_id({}))


class DenylistTests(unittest.TestCase):
    def test_by_tmdb(self):
        self.assertTrue(patch.is_denied({"tmdb:5920"}, "Provider1", "13309", "5920"))
        self.assertFalse(patch.is_denied({"tmdb:5920"}, "Provider1", "13309", "62852"))

    def test_by_account_and_external_id(self):
        self.assertTrue(patch.is_denied({"Provider1:13309"}, "Provider1", "13309", "5920"))
        self.assertFalse(patch.is_denied({"Provider1:13309"}, "Provider1", "99999", "5920"))
        self.assertFalse(patch.is_denied({"Provider1:13309"}, "Provider2", "13309", "5920"))

    def test_empty_denylist(self):
        self.assertFalse(patch.is_denied(set(), "Provider1", "13309", "5920"))


class ApprovalParsingTests(unittest.TestCase):
    def test_lines_and_commas(self):
        got = patch.parse_approvals("Provider1:1234=108978\nProvider1:99=5920, Provider2:7=42")
        self.assertEqual(got, {("Provider1", "1234"): "108978",
                               ("Provider1", "99"): "5920",
                               ("Provider2", "7"): "42"})

    def test_whitespace_and_junk_ignored(self):
        got = patch.parse_approvals("  Provider1:1234 = 108978  \n\nnonsense\nno_colon=5\n")
        self.assertEqual(got, {("Provider1", "1234"): "108978"})

    def test_empty(self):
        self.assertEqual(patch.parse_approvals(""), {})
        self.assertEqual(patch.parse_approvals(None), {})


class DecideTests(unittest.TestCase):
    def setUp(self):
        self.idx = {
            "poster": {"m.jpg": "5920"},
            "poster_amb": {"ph.jpg"},
            "plot": {patch._plot_hash(LONG_PLOT): "5920"},
            "plot_amb": {patch._plot_hash(OTHER_PLOT)},
        }
        self.entry = {
            "name": "EN| Example Show",
            "series_id": 13309,
            "cover": "https://image.tmdb.org/t/p/w500/m.jpg",
        }

    def _decide(self, entry=None, cfg=None, account="Provider1", ext=13309):
        return patch.decide(entry if entry is not None else self.entry,
                            account, ext, self.idx, cfg or _cfg())

    def test_poster_tier_wins(self):
        action, tmdb, tier, key = self._decide()
        self.assertEqual((action, tmdb, tier, key),
                         (patch.INJECT, "5920", patch.TIER_POSTER, "m.jpg"))

    def test_plot_tier_used_when_poster_absent(self):
        entry = {"name": "Le Chemin etroit", "series_id": 1, "plot": LONG_PLOT}
        action, tmdb, tier, key = self._decide(entry)
        self.assertEqual((action, tmdb, tier), (patch.INJECT, "5920", patch.TIER_PLOT))
        self.assertTrue(key.startswith("plot:"))

    def test_poster_takes_precedence_over_plot(self):
        entry = dict(self.entry, plot=LONG_PLOT)
        self.assertEqual(self._decide(entry)[2], patch.TIER_POSTER)

    def test_dry_run_reports_without_injecting(self):
        action, tmdb, _, _ = self._decide(cfg=_cfg(dry_run=True))
        self.assertEqual(action, patch.DRY_RUN)
        self.assertEqual(tmdb, "5920")

    def test_already_tagged_entry_is_left_alone(self):
        self.assertEqual(self._decide(dict(self.entry, tmdb="5920"))[0], patch.HAS_ID)

    def test_no_signal_at_all(self):
        self.assertEqual(self._decide({"name": "x", "series_id": 1})[0], patch.NO_SIGNAL)

    def test_signal_present_but_unknown(self):
        entry = {"name": "x", "series_id": 1,
                 "cover": "https://image.tmdb.org/t/p/w500/zz.jpg"}
        self.assertEqual(self._decide(entry)[0], patch.NO_MATCH)

    def test_ambiguous_poster(self):
        entry = dict(self.entry, cover="https://image.tmdb.org/t/p/w500/ph.jpg")
        self.assertEqual(self._decide(entry)[0], patch.AMBIGUOUS)

    def test_ambiguous_plot(self):
        entry = {"name": "x", "series_id": 1, "plot": OTHER_PLOT}
        self.assertEqual(self._decide(entry)[0], patch.AMBIGUOUS)

    def test_variant_not_merged_on_poster_tier(self):
        entry = dict(self.entry, name="EN| Spider-Noir [Black/White]")
        action, tmdb, tier, _ = self._decide(entry)
        self.assertEqual(action, patch.VARIANT)
        self.assertEqual(tmdb, "5920")          # target still reported, for the log
        self.assertEqual(tier, patch.TIER_POSTER)

    def test_variant_not_merged_on_plot_tier(self):
        # An alternate cut shares the canonical's plot as well as its poster, so
        # the guard has to hold for both tiers.
        entry = {"name": "EN| Spider-Noir [Black/White]", "series_id": 1, "plot": LONG_PLOT}
        self.assertEqual(self._decide(entry)[0], patch.VARIANT)

    def test_plain_edition_still_merges(self):
        self.assertEqual(self._decide(dict(self.entry, name="EN| Spider-Noir"))[0],
                         patch.INJECT)

    def test_quality_tag_is_not_a_variant(self):
        # A 4K copy SHOULD merge -- same edition, better quality.
        for name in ("EN| The Wheel of Time 4K", "EN| Show [1080p]", "EN| Show (UHD)"):
            self.assertEqual(self._decide(dict(self.entry, name=name))[0],
                             patch.INJECT, name)

    def test_manual_approval_matches_without_any_signal(self):
        entry = {"name": "EN| Example Show", "series_id": 555}
        cfg = _cfg(approvals={("Provider1", "555"): "108978"})
        action, tmdb, tier, _ = self._decide(entry, cfg=cfg, ext=555)
        self.assertEqual((action, tmdb, tier), (patch.INJECT, "108978", patch.TIER_MANUAL))

    def test_manual_approval_overrides_a_derived_match(self):
        cfg = _cfg(approvals={("Provider1", "13309"): "999"})
        action, tmdb, tier, _ = self._decide(cfg=cfg)
        self.assertEqual((tmdb, tier), ("999", patch.TIER_MANUAL))

    def test_manual_approval_bypasses_variant_guard(self):
        # Approving a variant entry by name IS the override.
        entry = {"name": "EN| Spider-Noir [Black/White]", "series_id": 58818}
        cfg = _cfg(approvals={("Provider1", "58818"): "220102"})
        self.assertEqual(self._decide(entry, cfg=cfg, ext=58818)[0], patch.INJECT)

    def test_denylist_beats_everything_including_manual(self):
        entry = {"name": "EN| Example Show", "series_id": 555}
        cfg = _cfg(approvals={("Provider1", "555"): "108978"}, denylist={"Provider1:555"})
        self.assertEqual(self._decide(entry, cfg=cfg, ext=555)[0], patch.DENIED)

    def test_denylist_by_tmdb_blocks_derived_match(self):
        self.assertEqual(self._decide(cfg=_cfg(denylist={"tmdb:5920"}))[0], patch.DENIED)

    def test_empty_variant_pattern_disables_check(self):
        entry = dict(self.entry, name="EN| Spider-Noir [Black/White]")
        self.assertEqual(self._decide(entry, cfg=_cfg(variant=None))[0], patch.INJECT)

    def test_decide_never_mutates_the_entry(self):
        before = dict(self.entry)
        self._decide()
        self.assertEqual(self.entry, before)

    def test_missing_index_keys_do_not_raise(self):
        # Defensive: a partially-built bundle must not explode mid-scan.
        action, _, _, _ = patch.decide(self.entry, "Provider1", 1, {}, _cfg())
        self.assertEqual(action, patch.NO_MATCH)


class VariantPatternTests(unittest.TestCase):
    def setUp(self):
        self.rx = re.compile(patch.DEFAULT_VARIANT_PATTERN, re.I)

    def test_matches(self):
        for name in ("Spider-Noir [Black/White]", "Spider-Noir [black white]",
                     "Some Show [B&W]", "Some Show [Colorized]", "Some Show [Colorised]"):
            self.assertTrue(self.rx.search(name), name)

    def test_does_not_match(self):
        for name in ("Spider-Noir", "The White Lotus", "Black Mirror",
                     "EN - Orange Is the New Black (2013)", "The Wheel of Time 4K"):
            self.assertFalse(self.rx.search(name), name)


class DetailTmdbTests(unittest.TestCase):
    """Movies carry their tmdb in the DETAIL payload, which the sweep stores on
    the relation. This reader is what the movie wrapper will inject from."""

    def test_reads_stored_detail(self):
        props = {"detailed_info": {"tmdb_id": "1504358"}}
        self.assertEqual(patch.detail_tmdb(props), "1504358")

    def test_int_is_normalized(self):
        self.assertEqual(patch.detail_tmdb({"detailed_info": {"tmdb_id": 1504358}}),
                         "1504358")

    def test_blank_forms_are_absent(self):
        for blank in ("", "0", 0, None, "None", "null", "  "):
            self.assertIsNone(
                patch.detail_tmdb({"detailed_info": {"tmdb_id": blank}}), repr(blank))

    def test_missing_or_malformed(self):
        self.assertIsNone(patch.detail_tmdb(None))
        self.assertIsNone(patch.detail_tmdb({}))
        self.assertIsNone(patch.detail_tmdb({"detailed_info": None}))
        self.assertIsNone(patch.detail_tmdb({"detailed_info": "not-a-dict"}))
        self.assertIsNone(patch.detail_tmdb({"detailed_info": {}}))

    def test_ignores_basic_data(self):
        # Only the detail counts; a listing tmdb would already have been used by
        # core's own keying.
        props = {"basic_data": {"tmdb": "999"}, "detailed_info": {}}
        self.assertIsNone(patch.detail_tmdb(props))


class DecideMovieTests(unittest.TestCase):
    """Movies need no matching -- the sweep already stored the provider's own id,
    so this is a lookup plus the same guards the series path uses."""

    def setUp(self):
        self.map = {"2082802": ("1504358", 378574),
                    "9999": ("7654321", 400001)}
        # Only 1504358 exists already; 7654321 has no row, so injecting it would
        # mint a newly tagged movie rather than merge.
        self.canon = {"1504358": {"id": 361459, "uuid": "abc", "name": "canonical"},
                      "937287": {"id": 5001, "uuid": "def", "name": "Sample Movie"}}
        # Movie index: poster/plot tiers resolve against tagged movies only.
        self.idx = {"poster": {"chall.jpg": "937287"}, "poster_amb": {"ph.jpg"},
                    "plot": {patch._plot_hash(LONG_PLOT): "937287"},
                    "plot_amb": set()}
        self.entry = {"name": "EN - Example Film - 2026 4K", "stream_id": 2082802}

    def _decide(self, entry=None, cfg=None, sid=2082802):
        return patch.decide_movie(entry if entry is not None else self.entry,
                                  "Provider2", sid, self.map, self.canon, self.idx,
                                  cfg or _cfg())

    def test_injects_from_stored_detail(self):
        action, tmdb, tier, _ = self._decide()
        self.assertEqual((action, tmdb, tier), (patch.INJECT, "1504358", patch.TIER_DETAIL))

    def test_int_and_str_stream_ids_both_match(self):
        self.assertEqual(self._decide(sid="2082802")[0], patch.INJECT)

    def test_no_stored_detail_and_no_other_signal(self):
        self.assertEqual(self._decide(sid=999)[0], patch.NO_SIGNAL)

    def test_poster_tier_when_no_stored_detail(self):
        # The Provider1 case: 99% carry TMDB artwork, none carry a listing id.
        entry = {"name": "EN| Sample Movie - 2024 [4K]", "stream_id": 555,
                 "stream_icon": "https://image.tmdb.org/t/p/w500/chall.jpg"}
        action, tmdb, tier, key = self._decide(entry, sid=555)
        self.assertEqual((action, tmdb, tier), (patch.INJECT, "937287", patch.TIER_POSTER))

    def test_plot_tier_when_no_detail_or_poster(self):
        entry = {"name": "EN| Sample Movie - 2024 [4K]", "stream_id": 555,
                 "description": LONG_PLOT}
        self.assertEqual(self._decide(entry, sid=555)[2], patch.TIER_PLOT)

    def test_detail_outranks_poster(self):
        entry = dict(self.entry,
                     stream_icon="https://image.tmdb.org/t/p/w500/chall.jpg")
        self.assertEqual(self._decide(entry)[2], patch.TIER_DETAIL)

    def test_unusable_detail_falls_through_to_poster(self):
        # Detail id nobody holds + tag_unique off: must NOT mask a good poster.
        entry = {"name": "EN| Sample Movie - 2024 [4K]", "stream_id": 9999,
                 "stream_icon": "https://image.tmdb.org/t/p/w500/chall.jpg"}
        action, tmdb, tier, _ = self._decide(entry, sid=9999)
        self.assertEqual((action, tmdb, tier), (patch.INJECT, "937287", patch.TIER_POSTER))

    def test_ambiguous_poster_is_reported(self):
        entry = {"name": "x", "stream_id": 555,
                 "stream_icon": "https://image.tmdb.org/t/p/w500/ph.jpg"}
        self.assertEqual(self._decide(entry, sid=555)[0], patch.AMBIGUOUS)

    def test_poster_match_is_never_a_new_row(self):
        # Poster/plot resolve against the tagged index, so the target always
        # exists -- tag_unique_movies is irrelevant to them.
        entry = {"name": "EN| Sample Movie - 2024 [4K]", "stream_id": 555,
                 "stream_icon": "https://image.tmdb.org/t/p/w500/chall.jpg"}
        for opt in (False, True):
            cfg = _cfg(); cfg["tag_unique_movies"] = opt
            self.assertEqual(self._decide(entry, cfg=cfg, sid=555)[0], patch.INJECT, opt)

    def test_entry_with_its_own_id_is_left_alone(self):
        self.assertEqual(self._decide(dict(self.entry, tmdb_id="1504358"))[0], patch.HAS_ID)

    def test_dry_run(self):
        self.assertEqual(self._decide(cfg=_cfg(dry_run=True))[0], patch.DRY_RUN)

    def test_denylist_by_stream_id(self):
        self.assertEqual(self._decide(cfg=_cfg(denylist={"Provider2:2082802"}))[0], patch.DENIED)

    def test_denylist_by_tmdb(self):
        self.assertEqual(self._decide(cfg=_cfg(denylist={"tmdb:1504358"}))[0], patch.DENIED)

    def test_variant_guard_applies_to_movies(self):
        entry = dict(self.entry, name="Some Film [Black/White]")
        self.assertEqual(self._decide(entry)[0], patch.VARIANT)

    def test_quality_tag_is_not_a_variant(self):
        self.assertEqual(self._decide(dict(self.entry, name="Some Film 4K"))[0],
                         patch.INJECT)

    def test_does_not_mutate_the_entry(self):
        before = dict(self.entry)
        self._decide()
        self.assertEqual(self.entry, before)

    def test_unique_title_is_skipped_by_default(self):
        # Nothing in the library holds 7654321, and no poster/plot to fall back
        # on, so injecting would re-tag a title that already has its own entry.
        entry = {"name": "EN - Another Film - 2026", "stream_id": 9999}
        action, tmdb, tier, _ = self._decide(entry, sid=9999)
        self.assertEqual(action, patch.NO_CANONICAL)
        self.assertEqual(tmdb, "7654321")   # reported, so status can count it
        self.assertEqual(tier, patch.TIER_DETAIL)

    def test_unique_title_injects_when_opted_in(self):
        entry = {"name": "EN - Another Film - 2026", "stream_id": 9999}
        cfg = _cfg()
        cfg["tag_unique_movies"] = True
        self.assertEqual(self._decide(entry, cfg=cfg, sid=9999)[0], patch.INJECT)

    def test_real_merge_is_unaffected_by_that_setting(self):
        for opt in (False, True):
            cfg = _cfg()
            cfg["tag_unique_movies"] = opt
            self.assertEqual(self._decide(cfg=cfg)[0], patch.INJECT, opt)


class MovieApprovalTests(unittest.TestCase):
    """Manual approvals for movies.

    The motivating case is real: a provider shipped a mainstream film with an
    empty `stream_icon`, no plot, and no id in its detail payload, so all three
    derived tiers returned no_signal and no configuration could reach it.
    """

    # Bare entry: no poster, no plot, no detail id. The unreachable case.
    BARE = {"name": "EN| Example Film - 2020", "stream_id": 133452}

    def setUp(self):
        self.map = {"2082802": ("1504358", 378574)}
        self.canon = {"1504358": {"id": 361459, "uuid": "abc", "name": "canonical"},
                      "937287": {"id": 5001, "uuid": "def", "name": "Sample Movie"}}
        self.idx = {"poster": {"chall.jpg": "937287"}, "poster_amb": set(),
                    "plot": {}, "plot_amb": set()}
        self.entry = {"name": "EN - Example Film - 2026 4K",
                      "stream_id": 2082802}

    def _decide(self, entry=None, cfg=None, sid=2082802):
        return patch.decide_movie(entry if entry is not None else self.entry,
                                  "Provider2", sid, self.map, self.canon, self.idx,
                                  cfg or _cfg())

    def test_bare_entry_is_unreachable_without_an_approval(self):
        self.assertEqual(self._decide(self.BARE, sid=133452)[0], patch.NO_SIGNAL)

    def test_approval_reaches_an_otherwise_unreachable_entry(self):
        cfg = _cfg(approvals={("Provider2", "133452"): "508442"})
        action, tmdb, tier, _ = self._decide(self.BARE, cfg=cfg, sid=133452)
        self.assertEqual((action, tmdb, tier),
                         (patch.INJECT, "508442", patch.TIER_MANUAL))

    def test_approval_outranks_detail(self):
        cfg = _cfg(approvals={("Provider2", "2082802"): "999999"})
        action, tmdb, tier, _ = self._decide(cfg=cfg)
        self.assertEqual((action, tmdb, tier),
                         (patch.INJECT, "999999", patch.TIER_MANUAL))

    def test_approval_outranks_poster(self):
        entry = {"name": "EN| Sample Movie - 2024 [4K]", "stream_id": 555,
                 "stream_icon": "https://image.tmdb.org/t/p/w500/chall.jpg"}
        cfg = _cfg(approvals={("Provider2", "555"): "111111"})
        action, tmdb, tier, _ = self._decide(entry, cfg=cfg, sid=555)
        self.assertEqual((action, tmdb, tier),
                         (patch.INJECT, "111111", patch.TIER_MANUAL))

    def test_int_stream_id_matches_a_string_keyed_approval(self):
        # Approvals are parsed from text; stream ids arrive as ints.
        cfg = _cfg(approvals={("Provider2", "133452"): "508442"})
        self.assertEqual(self._decide(self.BARE, cfg=cfg, sid=133452)[0],
                         patch.INJECT)

    def test_approval_is_scoped_to_its_account(self):
        cfg = _cfg(approvals={("Provider1", "133452"): "508442"})
        # self._decide passes account "Provider2", so this must not apply.
        self.assertEqual(self._decide(self.BARE, cfg=cfg, sid=133452)[0],
                         patch.NO_SIGNAL)

    def test_approval_bypasses_the_variant_guard(self):
        # Approving a variant entry by name IS the override, as for series.
        entry = dict(self.BARE, name="Some Film [Black/White]")
        cfg = _cfg(approvals={("Provider2", "133452"): "508442"})
        self.assertEqual(self._decide(entry, cfg=cfg, sid=133452)[0],
                         patch.INJECT)

    def test_denylist_still_overrides_an_approval(self):
        cfg = _cfg(approvals={("Provider2", "133452"): "508442"},
                   denylist={"tmdb:508442"})
        self.assertEqual(self._decide(self.BARE, cfg=cfg, sid=133452)[0],
                         patch.DENIED)

    def test_approval_ignores_tag_unique_movies(self):
        # That gate bounds the detail tier's unattended re-tagging; an approval
        # is one line a person typed, so it applies either way.
        for opt in (False, True):
            cfg = _cfg(approvals={("Provider2", "133452"): "508442"},
                       tag_unique_movies=opt)
            self.assertEqual(self._decide(self.BARE, cfg=cfg, sid=133452)[0],
                             patch.INJECT, opt)

    def test_approval_respects_dry_run(self):
        cfg = _cfg(dry_run=True, approvals={("Provider2", "133452"): "508442"})
        self.assertEqual(self._decide(self.BARE, cfg=cfg, sid=133452)[0],
                         patch.DRY_RUN)

    def test_approval_does_not_override_an_entry_that_has_its_own_id(self):
        entry = dict(self.BARE, tmdb_id="1504358")
        cfg = _cfg(approvals={("Provider2", "133452"): "508442"})
        self.assertEqual(self._decide(entry, cfg=cfg, sid=133452)[0], patch.HAS_ID)

    def test_approval_does_not_mutate_the_entry(self):
        before = dict(self.BARE)
        self._decide(self.BARE, cfg=_cfg(approvals={("Provider2", "133452"): "508442"}),
                     sid=133452)
        self.assertEqual(self.BARE, before)


class IsNewMergeTests(unittest.TestCase):
    """Injection re-runs every scan by design, so the log must record moves, not
    re-derivations -- otherwise one Provider1 category buries the history under 671
    identical entries per refresh."""

    CANON = {"5920": {"id": 10757, "uuid": "u", "name": "canonical"}}

    def test_relation_already_on_target_is_not_logged(self):
        self.assertFalse(patch.is_new_merge(patch.INJECT, "5920", self.CANON, 10757))

    def test_relation_elsewhere_is_logged(self):
        self.assertTrue(patch.is_new_merge(patch.INJECT, "5920", self.CANON, 115897))

    def test_dry_run_follows_the_same_rule(self):
        self.assertFalse(patch.is_new_merge(patch.DRY_RUN, "5920", self.CANON, 10757))
        self.assertTrue(patch.is_new_merge(patch.DRY_RUN, "5920", self.CANON, 999))

    def test_variants_and_denials_always_logged(self):
        for action in (patch.VARIANT, patch.DENIED):
            self.assertTrue(patch.is_new_merge(action, "5920", self.CANON, 10757), action)

    def test_unknown_target_or_current_is_logged(self):
        # A new tagged row has no canonical yet; better to over-record than lose it.
        self.assertTrue(patch.is_new_merge(patch.INJECT, "999999", self.CANON, 10757))
        self.assertTrue(patch.is_new_merge(patch.INJECT, "5920", self.CANON, None))


class CategoryEnabledTests(unittest.TestCase):
    """A scan fetches the provider's whole listing and discards disabled
    categories itself, after the wrapper has seen them. Without this check the
    log filled with merges that never happened -- 5,000 entries against 438 real
    relations on one library."""

    class Cat:
        def __init__(self, cid): self.id = cid

    class Rel:
        def __init__(self, enabled): self.enabled = enabled

    def setUp(self):
        self.categories = {"7": self.Cat(70), "__uncategorized__": self.Cat(99)}
        self.relations = {70: self.Rel(False), 99: self.Rel(True)}

    def test_disabled_category_is_skipped(self):
        self.assertFalse(patch.category_enabled(
            {"category_id": "7"}, self.categories, self.relations))

    def test_enabled_category_passes(self):
        self.relations[70] = self.Rel(True)
        self.assertTrue(patch.category_enabled(
            {"category_id": 7}, self.categories, self.relations))

    def test_uncategorized_falls_back_to_that_relation(self):
        self.assertTrue(patch.category_enabled({}, self.categories, self.relations))
        self.relations[99] = self.Rel(False)
        self.assertFalse(patch.category_enabled({}, self.categories, self.relations))

    def test_unknown_category_passes(self):
        # No uncategorized entry to fall back on: better a wasted lookup than a
        # missed merge.
        self.assertTrue(patch.category_enabled({"category_id": "999"}, {"5": self.Cat(50)}, {}))

    def test_missing_context_fails_open(self):
        for cats, rels in ((None, None), ({}, {}), ({"7": self.Cat(70)}, None)):
            self.assertTrue(patch.category_enabled({"category_id": "7"}, cats, rels))

    def test_malformed_input_fails_open(self):
        self.assertTrue(patch.category_enabled(None, self.categories, self.relations))
        self.assertTrue(patch.category_enabled({"category_id": "7"}, "junk", "junk"))


class FreeSignalMatchTests(unittest.TestCase):
    """The sweep must not spend a provider call on something the poster or plot
    tier already reaches for free."""

    IDX = {"poster": {"chall.jpg": "937287"}, "poster_amb": {"ph.jpg"},
           "plot": {patch._plot_hash(LONG_PLOT): "5920"},
           "plot_amb": {patch._plot_hash(OTHER_PLOT)}}

    def test_poster_match_is_free(self):
        basic = {"stream_icon": "https://image.tmdb.org/t/p/w500/chall.jpg"}
        self.assertEqual(patch.free_signal_match(basic, self.IDX), "937287")

    def test_plot_match_is_free(self):
        self.assertEqual(patch.free_signal_match({"description": LONG_PLOT}, self.IDX),
                         "5920")

    def test_unknown_poster_still_needs_a_fetch(self):
        basic = {"stream_icon": "https://image.tmdb.org/t/p/w500/zz.jpg"}
        self.assertIsNone(patch.free_signal_match(basic, self.IDX))

    def test_ambiguous_keys_do_not_count_as_free(self):
        self.assertIsNone(patch.free_signal_match(
            {"stream_icon": "https://image.tmdb.org/t/p/w500/ph.jpg"}, self.IDX))
        self.assertIsNone(patch.free_signal_match({"description": OTHER_PLOT}, self.IDX))

    def test_no_signal_needs_a_fetch(self):
        self.assertIsNone(patch.free_signal_match({}, self.IDX))
        self.assertIsNone(patch.free_signal_match({"stream_icon": ""}, self.IDX))


class SweepHourTests(unittest.TestCase):
    def test_valid_hours(self):
        for h in (0, 4, 23, "7"):
            self.assertEqual(patch._sweep_hour(h), int(h))

    def test_out_of_range_and_junk_fall_back(self):
        for bad in (-1, 24, 99, None, "", "nope"):
            got = patch._sweep_hour(bad)
            self.assertEqual(got, patch.DEFAULT_SWEEP_HOUR, repr(bad))

    def test_float_truncates_to_a_valid_hour(self):
        # A number field can hand back a float; 3.9 meaning 03:00 is fine.
        self.assertEqual(patch._sweep_hour(3.9), 3)

    def test_schedule_names_are_namespaced(self):
        # A collision with another plugin's PeriodicTask row would have one
        # silently overwrite the other's schedule.
        self.assertIn("vod_merge", patch.SWEEP_PERIODIC_NAME)
        self.assertTrue(patch.SWEEP_TASK_PATH.startswith(patch.PLUGIN_KEY + "."))


class DecisionShapeTests(unittest.TestCase):
    """Regression: `tier` was added to the decision tuple but one comprehension
    kept unpacking four values, so every movie batch raised after the entries had
    already been mutated. Merges landed; the audit never ran; the wrapper's own
    except hid it. Named fields make positional drift impossible."""

    def test_fields_are_named(self):
        self.assertEqual(patch.Decision._fields,
                         ("entry", "external_id", "action", "tmdb_id", "tier", "key"))

    def test_construction_requires_every_field(self):
        with self.assertRaises(TypeError):
            patch.Decision({}, 1, patch.INJECT, "5920", patch.TIER_POSTER)

    def test_attribute_and_tuple_access_agree(self):
        d = patch.Decision({"name": "x"}, 42, patch.INJECT, "5920", patch.TIER_PLOT, "k")
        entry, ext, action, tmdb, tier, key = d
        self.assertEqual((ext, action, tmdb, tier, key),
                         (d.external_id, d.action, d.tmdb_id, d.tier, d.key))


class ModuleStateTests(unittest.TestCase):
    """Catch undefined module globals that py_compile cannot see.

    Both index caches are only touched by Django-backed code paths, so a missing
    global sits there compiling cleanly until it blows up in the container.
    `invalidate_index_cache` reaches every lock and cache variable and needs no
    database, which makes it a cheap canary.
    """

    def test_invalidate_touches_every_cache_global(self):
        patch.invalidate_index_cache()   # raises NameError if any global is missing
        patch.invalidate_config_cache()

    def test_expected_state_globals_exist(self):
        for name in ("_ix_lock", "_ix_cache", "_ix_cache_ts",
                     "_mix_lock", "_mix_cache", "_mix_cache_ts",
                     "_cfg_lock", "_cfg_cache", "_cfg_cache_ts",
                     "_orig_process_series_batch", "_orig_process_movie_batch"):
            self.assertTrue(hasattr(patch, name), name)


class DecideConflictTests(unittest.TestCase):
    """The protection against core's destructive movie merge.

    Core keeps the movie being refreshed and DELETES the pre-existing one. On
    this path the movie being refreshed is the freshly-minted orphan, so that
    destroys the canonical. We repoint the relation instead. The decision is
    pure; the caller does the queries.
    """

    def test_no_holder_is_a_noop(self):
        # Nothing else claims the id: core just sets it, which is benign, so we
        # must NOT interfere.
        self.assertEqual(patch.decide_conflict(5, None, None, True),
                         (patch.PROTECT_NOOP, None))

    def test_holder_is_the_current_row_is_a_noop(self):
        self.assertEqual(patch.decide_conflict(5, 5, None, True),
                         (patch.PROTECT_SAME, None))

    def test_another_row_holds_it_repoints(self):
        self.assertEqual(patch.decide_conflict(5, 9, None, True),
                         (patch.PROTECT_REPOINT, 9))

    def test_tmdb_holder_wins_over_imdb_holder(self):
        # Matches core's stated preference for the TMDB match.
        self.assertEqual(patch.decide_conflict(5, 9, 7, True),
                         (patch.PROTECT_REPOINT, 9))

    def test_imdb_holder_used_when_no_tmdb_holder(self):
        self.assertEqual(patch.decide_conflict(5, None, 7, True),
                         (patch.PROTECT_REPOINT, 7))

    def test_imdb_holder_that_is_current_row_is_same(self):
        self.assertEqual(patch.decide_conflict(5, None, 5, True),
                         (patch.PROTECT_SAME, None))

    def test_without_a_relation_we_do_nothing_rather_than_delete(self):
        # `relation` is an unused parameter in core's version, so it could be
        # absent. Core would delete the canonical here; doing nothing is safer.
        self.assertEqual(patch.decide_conflict(5, 9, None, False),
                         (patch.PROTECT_NOOP, None))

    def test_never_returns_a_delete_action(self):
        # There is deliberately no destructive outcome in the vocabulary.
        actions = {patch.PROTECT_NOOP, patch.PROTECT_SAME, patch.PROTECT_REPOINT}
        for args in ((5, None, None, True), (5, 5, None, True), (5, 9, None, True),
                     (5, 9, 7, True), (5, None, 7, True), (5, 9, None, False)):
            self.assertIn(patch.decide_conflict(*args)[0], actions)

    def test_repoint_target_is_never_the_current_row(self):
        for tmdb_holder, imdb_holder in ((5, None), (None, 5), (5, 5)):
            action, target = patch.decide_conflict(5, tmdb_holder, imdb_holder, True)
            self.assertNotEqual(target, 5)
            self.assertEqual(action, patch.PROTECT_SAME)

    def test_protection_defaults_on_and_is_not_tied_to_dry_run(self):
        self.assertIs(patch.DEFAULT_PROTECT_MERGES, True)
        # dry_run is about injection; it must not disable the protection.
        self.assertNotIn("protect", patch.DRY_RUN)


class TrimMatchesTests(unittest.TestCase):
    """The status actions write the FULL report to a file and send a trimmed copy
    back in the API response. Trimming the file too would make the message's
    'Full list' pointer a lie, so this must not mutate its input."""

    def _report(self, n):
        return {"tally": {"inject": n},
                "matches": [{"i": i} for i in range(n)]}

    def test_short_report_is_returned_unchanged(self):
        r = self._report(5)
        self.assertIs(patch.trim_matches(r, cap=200), r)

    def test_long_report_is_capped_and_flagged(self):
        got = patch.trim_matches(self._report(500), cap=200)
        self.assertEqual(len(got["matches"]), 200)
        self.assertEqual(got["matches_total"], 500)
        self.assertTrue(got["matches_truncated"])

    def test_input_is_not_mutated(self):
        r = self._report(500)
        patch.trim_matches(r, cap=200)
        self.assertEqual(len(r["matches"]), 500)
        self.assertNotIn("matches_truncated", r)

    def test_exactly_at_the_cap_is_not_flagged(self):
        got = patch.trim_matches(self._report(200), cap=200)
        self.assertNotIn("matches_truncated", got)

    def test_cap_of_zero_disables_trimming(self):
        r = self._report(500)
        self.assertIs(patch.trim_matches(r, cap=0), r)

    def test_survives_reports_with_no_matches_key(self):
        for r in ({}, {"tally": {}}, {"matches": None}, {"matches": "nope"}):
            self.assertIs(patch.trim_matches(r, cap=10), r)


class SignatureParityTests(unittest.TestCase):
    """Every wrapper must accept what core passes AND forward it.

    A signature mismatch raises during argument BINDING -- before the function
    body, so before any `_ACTIVE` check and before the wrapper's own
    `try/except`. Fail-open design does not cover it, and the plugin's own
    enable setting cannot either. It is the one upstream change that turns
    "quietly stopped helping" into a hard failure; a sibling plugin took a total
    VOD-playback outage that way when a hooked function gained a keyword.

    These tests deliberately encode NO parameter list, so they survive the next
    added argument as well as this one. Accepting without forwarding is the
    subtler bug -- it silently drops something core was relying on -- so each
    case asserts the extras arrived at the original.
    """

    def setUp(self):
        self.seen = []
        self._saved = {}
        for name in ("_orig_process_series_batch", "_orig_process_movie_batch",
                     "_orig_handle_movie_id_conflicts",
                     "_orig_refresh_movie_advanced_data",
                     "_orig_cleanup_orphaned_vod_content"):
            self._saved[name] = getattr(patch, name)
        self._saved["is_enabled"] = patch.is_enabled
        self._saved["_load_config"] = patch._load_config
        # Keep the wrappers on their delegate-only paths: this suite is about
        # argument plumbing, not injection or protection behavior.
        patch.is_enabled = lambda: False
        self.addCleanup(self._restore)

    def _restore(self):
        for name, value in self._saved.items():
            setattr(patch, name, value)

    def _spy(self, retval=None):
        def fake(*a, **kw):
            self.seen.append((a, kw))
            return retval
        return fake

    def test_cleanup_orphaned_vod_content_accepts_and_forwards(self):
        patch._orig_cleanup_orphaned_vod_content = self._spy("ok")
        # Delegate-only path, like the rest of this suite.
        patch._load_config = lambda force=False: {"protect_prune": False}
        result = patch.patched_cleanup_orphaned_vod_content(
            0, "scan_start", 7, "extra_positional", future_kwarg="x",
        )
        self.assertEqual(result, "ok")
        (args, kwargs), = self.seen
        self.assertIn("extra_positional", args)
        self.assertEqual(kwargs.get("future_kwarg"), "x")

    def test_series_batch_accepts_and_forwards(self):
        patch._orig_process_series_batch = self._spy("ok")
        result = patch.patched_process_series_batch(
            "acct", [], {}, {}, "scan_start", "extra_positional",
            future_kwarg="x",
        )
        self.assertEqual(result, "ok")
        (args, kwargs), = self.seen
        self.assertIn("extra_positional", args)
        self.assertEqual(kwargs.get("future_kwarg"), "x")

    def test_movie_batch_accepts_and_forwards(self):
        patch._orig_process_movie_batch = self._spy("ok")
        result = patch.patched_process_movie_batch(
            "acct", [], {}, {}, "scan_start", "extra_positional",
            future_kwarg="x",
        )
        self.assertEqual(result, "ok")
        (args, kwargs), = self.seen
        self.assertIn("extra_positional", args)
        self.assertEqual(kwargs.get("future_kwarg"), "x")

    def test_refresh_movie_advanced_data_accepts_and_forwards(self):
        patch._orig_refresh_movie_advanced_data = self._spy("done")
        patch._load_config = lambda force=False: {"preserve_detail": False}
        result = patch.patched_refresh_movie_advanced_data(
            123, True, "extra_positional", future_kwarg="x",
        )
        self.assertEqual(result, "done")
        (args, kwargs), = self.seen
        # force_refresh must stay positional so a new third parameter lands in
        # the right slot rather than colliding with it.
        self.assertEqual(args[0], 123)
        self.assertEqual(args[1], True)
        self.assertIn("extra_positional", args)
        self.assertEqual(kwargs.get("future_kwarg"), "x")

    def test_handle_movie_id_conflicts_forwards_when_delegating(self):
        # With protection off this wrapper delegates, and must pass extras on.
        patch._orig_handle_movie_id_conflicts = self._spy(("movie", True))
        patch._load_config = lambda force=False: {"protect_merges": False}
        result = patch.patched_handle_movie_id_conflicts(
            "cur", "rel", "tmdb", "imdb", "extra_positional", future_kwarg="x",
        )
        self.assertEqual(result, ("movie", True))
        (args, kwargs), = self.seen
        self.assertIn("extra_positional", args)
        self.assertEqual(kwargs.get("future_kwarg"), "x")

    def test_unexpected_args_are_reported_once_per_shape(self):
        # Forwarding stops the crash; it does not make us correct. An unhandled
        # new parameter must leave a trace rather than vanish.
        patch._extra_logged.clear()
        self.addCleanup(patch._extra_logged.clear)
        with self.assertLogs("plugins.dispatcharr_vod_merge", level="WARNING") as cm:
            patch._note_unexpected_args("some_hook", ("a",), {"b": 1})
        self.assertTrue(any("does not know" in m for m in cm.output))

        # Same shape again: silent, because these are hot paths.
        patch._note_unexpected_args("some_hook", ("a",), {"b": 1})
        self.assertEqual(len(patch._extra_logged), 1)

    def test_every_wrapper_accepts_extra_args(self):
        """Structural, so it covers wrappers that do not exist yet.

        The per-wrapper tests above each name a function; this one asserts the
        rule itself, so a NEW wrapper added without `*args, **kwargs` fails the
        suite even though nobody wrote a test for it.
        """
        import ast
        import inspect
        import os

        source = os.path.join(
            os.path.dirname(os.path.abspath(inspect.getfile(patch))), "patch.py"
        )
        with open(source, encoding="utf-8") as fh:
            tree = ast.parse(fh.read())

        wrappers = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef)
            and node.name.startswith("patched_")
        ]
        self.assertTrue(wrappers, "no wrappers found -- test is not testing anything")

        unhardened = [
            node.name for node in wrappers
            if node.args.vararg is None or node.args.kwarg is None
        ]
        self.assertEqual(
            unhardened, [],
            "these wrappers would raise TypeError at argument binding if "
            "Dispatcharr adds a parameter, which fails ahead of every guard "
            "they have: %s" % unhardened,
        )

    def test_no_report_when_core_passes_nothing_new(self):
        patch._extra_logged.clear()
        self.addCleanup(patch._extra_logged.clear)
        patch._note_unexpected_args("some_hook", (), {})
        self.assertEqual(patch._extra_logged, set())


class LogLevelAdoptionTests(unittest.TestCase):
    """The plugin's logger must carry its own level.

    Plugin loggers have no entry in Dispatcharr's logging config, so without
    this they inherit root -- and billiard leaves root at WARNING in Celery
    prefork children, which is exactly where the VOD scan runs. The result was
    that every scan-time line this plugin emits was discarded at the logger,
    making a working wrapper indistinguishable from an absent one. Pinned
    because the failure is invisible by construction.
    """

    def setUp(self):
        self.plugin_logger = logging.getLogger("plugins.dispatcharr_vod_merge")
        self.apps_logger = logging.getLogger("apps")
        self._plugin_level = self.plugin_logger.level
        self._apps_level = self.apps_logger.level
        self.addCleanup(self.plugin_logger.setLevel, self._plugin_level)
        self.addCleanup(self.apps_logger.setLevel, self._apps_level)

    def test_module_logger_does_not_inherit_root(self):
        # As imported, patch.py must already have given it a level.
        self.assertNotEqual(patch.logger.level, logging.NOTSET)

    def test_adopts_the_apps_logger_level(self):
        # Respects DISPATCHARR_LOG_LEVEL rather than forcing INFO: `apps` keeps
        # its configured level in prefork children, which is why its records
        # survive where ours did not.
        self.apps_logger.setLevel(logging.DEBUG)
        self.plugin_logger.setLevel(logging.NOTSET)
        patch._adopt_log_level()
        self.assertEqual(self.plugin_logger.level, logging.DEBUG)

    def test_does_not_override_a_level_already_set(self):
        # A caller or test that deliberately silences this logger keeps control.
        self.plugin_logger.setLevel(logging.CRITICAL)
        patch._adopt_log_level()
        self.assertEqual(self.plugin_logger.level, logging.CRITICAL)

    def test_info_survives_a_warning_root(self):
        # The exact production condition: root at WARNING, our logger with a
        # level of its own, handler on root. The record must still be emitted.
        root = logging.getLogger()
        prev_root_level = root.level
        self.addCleanup(root.setLevel, prev_root_level)
        root.setLevel(logging.WARNING)

        seen = []

        class Capture(logging.Handler):
            def emit(self, record):
                seen.append(record.getMessage())

        handler = Capture(level=0)
        root.addHandler(handler)
        self.addCleanup(root.removeHandler, handler)

        self.apps_logger.setLevel(logging.INFO)
        self.plugin_logger.setLevel(logging.NOTSET)
        patch._adopt_log_level()
        self.plugin_logger.info("scan-time line")

        self.assertIn("scan-time line", seen)

    def test_inheriting_root_would_have_dropped_it(self):
        # The negative control: without a level of its own the record is
        # discarded at the logger, which is the bug this guards.
        root = logging.getLogger()
        prev_root_level = root.level
        self.addCleanup(root.setLevel, prev_root_level)
        root.setLevel(logging.WARNING)

        self.plugin_logger.setLevel(logging.NOTSET)
        self.assertFalse(self.plugin_logger.isEnabledFor(logging.INFO))


class RestoreEssentialTests(unittest.TestCase):
    """A core detail refresh REPLACES `detailed_info` wholesale, so a payload
    that arrives thinner than the last one erases the difference. The guard
    refills only the essential keys, and only where the new payload left a
    hole."""

    VIDEO = {"width": 3840, "height": 2160, "codec_name": "hevc"}
    AUDIO = {"codec_name": "ac3", "channels": 6}

    def test_dropped_keys_are_restored(self):
        old = {"tmdb_id": "12345", "video": self.VIDEO, "audio": self.AUDIO}
        new = {"plot": "A blurb.", "genre": "Drama"}
        got, restored = patch.restore_essential(old, new)
        self.assertEqual(sorted(restored), ["audio", "tmdb_id", "video"])
        self.assertEqual(got["video"], self.VIDEO)
        self.assertEqual(got["audio"], self.AUDIO)
        self.assertEqual(got["tmdb_id"], "12345")
        # Everything the new payload DID carry survives untouched.
        self.assertEqual(got["plot"], "A blurb.")
        self.assertEqual(got["genre"], "Drama")

    def test_provider_value_wins_over_the_stored_one(self):
        # The point of the refresh is to take the provider's word for it. The
        # guard must never reinstate stale data over a real answer.
        old = {"tmdb_id": "111", "video": self.VIDEO}
        new = {"tmdb_id": "222", "video": {"width": 1920, "height": 1080}}
        got, restored = patch.restore_essential(old, new)
        self.assertEqual(restored, [])
        self.assertEqual(got["tmdb_id"], "222")
        self.assertEqual(got["video"]["width"], 1920)

    def test_partial_drop_restores_only_the_missing_key(self):
        old = {"tmdb_id": "12345", "video": self.VIDEO, "audio": self.AUDIO}
        new = {"tmdb_id": "12345", "video": self.VIDEO}
        got, restored = patch.restore_essential(old, new)
        self.assertEqual(restored, ["audio"])
        self.assertEqual(got["audio"], self.AUDIO)

    def test_empty_dict_counts_as_dropped(self):
        # clean_custom_properties strips None/''/[] but NOT {}, so an empty
        # video block reaches storage looking like real data. If it were
        # treated as present the hole would never be refilled.
        old = {"video": self.VIDEO, "audio": self.AUDIO}
        new = {"video": {}, "audio": None}
        got, restored = patch.restore_essential(old, new)
        self.assertEqual(sorted(restored), ["audio", "video"])
        self.assertEqual(got["video"], self.VIDEO)

    def test_placeholder_ids_count_as_dropped(self):
        for placeholder in ("", "0", "none", "null"):
            got, restored = patch.restore_essential(
                {"tmdb_id": "12345"}, {"tmdb_id": placeholder})
            self.assertEqual(restored, ["tmdb_id"], placeholder)
            self.assertEqual(got["tmdb_id"], "12345", placeholder)

    def test_a_placeholder_is_not_worth_restoring_either(self):
        # Symmetry: a stored "0" is not data, so its absence is not a loss.
        got, restored = patch.restore_essential({"tmdb_id": "0"}, {"plot": "x"})
        self.assertEqual(restored, [])
        self.assertNotIn("tmdb_id", got)

    def test_nothing_stored_means_nothing_to_do(self):
        # The bulk case: a relation fetched for the first time. No prior
        # payload, so the guard is a no-op and costs nothing.
        new = {"plot": "A blurb."}
        got, restored = patch.restore_essential(None, new)
        self.assertEqual(restored, [])
        self.assertEqual(got, new)
        self.assertEqual(patch.restore_essential({}, new), (new, []))

    def test_identical_payload_restores_nothing(self):
        # What core's 24h skip looks like from here: before == after.
        same = {"tmdb_id": "12345", "video": self.VIDEO, "audio": self.AUDIO}
        got, restored = patch.restore_essential(same, dict(same))
        self.assertEqual(restored, [])
        self.assertEqual(got, same)

    def test_non_essential_keys_are_never_restored(self):
        # Deliberately narrow: plot, genre and the rest are core's to manage,
        # and refilling them would fight the refresh rather than repair it.
        old = {"plot": "The old blurb.", "genre": "Drama", "rating": "7"}
        got, restored = patch.restore_essential(old, {"plot": ""})
        self.assertEqual(restored, [])
        self.assertNotIn("genre", got)

    def test_input_is_not_mutated(self):
        old = {"tmdb_id": "12345", "video": self.VIDEO}
        new = {"plot": "A blurb."}
        patch.restore_essential(old, new)
        self.assertEqual(new, {"plot": "A blurb."})
        self.assertEqual(sorted(old), ["tmdb_id", "video"])

    def test_junk_types_do_not_raise(self):
        # `detailed_info` is provider-shaped JSON; a list or a string there is
        # not impossible, and the guard runs on a user-facing request path.
        for junk in ([], "text", 7, None):
            got, restored = patch.restore_essential(junk, {"plot": "x"})
            self.assertEqual(restored, [])
            got, restored = patch.restore_essential({"video": self.VIDEO}, junk)
            self.assertEqual(restored, ["video"])


class SweepWritesOnlyItsOwnKeysTests(unittest.TestCase):
    """The sweep must not write core's `detailed_fetched` /
    `last_advanced_refresh`. Those two fields are the only record of a CLIENT
    asking for a movie's detail, and writing them makes every relation we
    swept look like one someone requested. Pinned here because the mistake is
    silent and easy to reintroduce while editing the sweep."""

    def test_sweep_does_not_write_cores_fields(self):
        import inspect
        src = inspect.getsource(patch.sweep_movies_impl)
        self.assertNotIn('"detailed_fetched"', src)
        self.assertNotIn("last_advanced_refresh = ", src)

    def test_sweep_stamps_our_namespaced_key_instead(self):
        import inspect
        src = inspect.getsource(patch.sweep_movies_impl)
        self.assertIn("_stamp_own", src)

    def test_stamp_merges_rather_than_overwrites(self):
        # A later pass (an ffprobe stamp) must not erase an earlier one.
        props = {"basic_data": {"name": "Example Film"},
                 patch.OWN_PROPS_KEY: {"detail_at": "2026-01-01T00:00:00"}}
        patch._stamp_own(props, probe_at="2026-02-02T00:00:00")
        self.assertEqual(props[patch.OWN_PROPS_KEY], {
            "detail_at": "2026-01-01T00:00:00",
            "probe_at": "2026-02-02T00:00:00",
        })
        self.assertIn("basic_data", props)

    def test_stamp_survives_a_missing_or_junk_key(self):
        for existing in ({}, {patch.OWN_PROPS_KEY: None},
                         {patch.OWN_PROPS_KEY: "junk"}):
            props = dict(existing)
            patch._stamp_own(props, detail_at="now")
            self.assertEqual(props[patch.OWN_PROPS_KEY], {"detail_at": "now"})

    def test_resumability_does_not_depend_on_the_dropped_flag(self):
        # The sweep skips on stored detail, never on detailed_fetched, which
        # is why dropping the flag costs nothing here.
        import inspect
        src = inspect.getsource(patch.sweep_movies_impl)
        self.assertIn('props.get("detailed_info")', src)


class DecidePruneTests(unittest.TestCase):
    """Refuse a cleanup that follows a scan which saw nothing of an account.

    The live failure this exists for: a provider's movie endpoint returned an
    empty list, so no relation was re-stamped, so core's `stale_days=0` filter
    matched every one of them and deleted the account's entire movie catalog
    plus every title it solely supplied -- while series in the same run
    processed normally.
    """

    def test_allows_when_everything_was_seen(self):
        allow, reason = patch.decide_prune(
            {"movie": (100, 100), "series": (50, 50)})
        self.assertTrue(allow)
        self.assertIsNone(reason)

    def test_allows_a_merely_short_scan(self):
        # DELIBERATE: a short listing is not refused. Only zero is unambiguous.
        # A ratio rule would deadlock on a genuinely shrinking catalog -- the
        # unpruned rows keep the total high, so the ratio could never recover.
        allow, reason = patch.decide_prune({"movie": (100, 3), "series": (50, 50)})
        self.assertTrue(allow)
        self.assertIsNone(reason)

    def test_refuses_when_movies_exist_but_none_were_seen(self):
        allow, reason = patch.decide_prune(
            {"movie": (12345, 0), "series": (6789, 6789)})
        self.assertFalse(allow)
        self.assertIn("movie", reason)
        self.assertIn("12345", reason)

    def test_refuses_when_series_exist_but_none_were_seen(self):
        allow, reason = patch.decide_prune({"movie": (10, 10), "series": (99, 0)})
        self.assertFalse(allow)
        self.assertIn("series", reason)

    def test_an_account_with_nothing_is_not_suspicious(self):
        # A provider that genuinely carries no movies must keep being able to
        # return an empty list, or the guard would latch on for ever.
        allow, reason = patch.decide_prune({"movie": (0, 0), "series": (0, 0)})
        self.assertTrue(allow)
        self.assertIsNone(reason)


class PruneGuardTests(unittest.TestCase):
    """The wrapper around core's cleanup: when it defers, and when it refuses."""

    def setUp(self):
        self._saved = {
            name: getattr(patch, name) for name in (
                "_orig_cleanup_orphaned_vod_content", "_load_config",
                "_prune_counts", "_append_log",
            )
        }
        self.calls = []
        patch._orig_cleanup_orphaned_vod_content = self._spy
        patch._load_config = lambda force=False: {"protect_prune": True}
        patch._append_log = lambda entries: None
        patch._prune_counts = lambda account_id, cutoff: {
            "movie": (100, 100), "series": (10, 10)}
        self.addCleanup(self._restore)

    def _restore(self):
        for name, value in self._saved.items():
            setattr(patch, name, value)

    def _spy(self, *a, **kw):
        self.calls.append((a, kw))
        return "core ran"

    def _call(self, **kw):
        params = {"stale_days": 0, "scan_start_time": datetime(2026, 1, 1),
                  "account_id": 7}
        params.update(kw)
        return patch.patched_cleanup_orphaned_vod_content(**params)

    def test_delegates_when_the_guard_is_off(self):
        patch._load_config = lambda force=False: {"protect_prune": False}
        patch._prune_counts = lambda account_id, cutoff: {"movie": (5, 0)}
        self.assertEqual(self._call(), "core ran")
        self.assertEqual(len(self.calls), 1)

    def test_delegates_when_there_is_no_scan_to_assess(self):
        # An unscoped or timestamp-less call cannot be judged against a scan, so
        # it is passed through rather than blocked on a guess.
        self.assertEqual(self._call(account_id=None), "core ran")
        self.assertEqual(self._call(scan_start_time=None), "core ran")
        self.assertEqual(len(self.calls), 2)

    def test_delegates_on_a_healthy_scan(self):
        self.assertEqual(self._call(), "core ran")
        self.assertEqual(len(self.calls), 1)

    def test_refuses_and_does_not_call_core(self):
        patch._prune_counts = lambda account_id, cutoff: {
            "movie": (12345, 0), "series": (6789, 6789)}
        result = self._call()
        self.assertEqual(self.calls, [])
        self.assertIn("dispatcharr_vod_merge", result)
        self.assertIn("movie", result)

    def test_refusal_is_logged_to_the_audit_trail(self):
        written = []
        patch._append_log = lambda entries: written.extend(entries)
        patch._prune_counts = lambda account_id, cutoff: {"movie": (12, 0)}
        self._call()
        self.assertEqual(len(written), 1)
        self.assertEqual(written[0]["action"], patch.PRUNE_BLOCKED)

    def test_a_broken_audit_write_still_refuses(self):
        def boom(entries):
            raise RuntimeError("log unavailable")
        patch._append_log = boom
        patch._prune_counts = lambda account_id, cutoff: {"movie": (12, 0)}
        result = self._call()
        self.assertEqual(self.calls, [])
        self.assertIn("dispatcharr_vod_merge", result)

    def test_fails_open_when_the_check_itself_breaks(self):
        # Opposite of the merge protection, on purpose: core's cleanup is
        # normally correct, so an error in OUR check is not evidence that the
        # dangerous condition holds, and permanently disabling a correct cleanup
        # would be its own slow data problem.
        def boom(account_id, cutoff):
            raise RuntimeError("db unavailable")
        patch._prune_counts = boom
        self.assertEqual(self._call(), "core ran")
        self.assertEqual(len(self.calls), 1)

    def test_cutoff_mirrors_cores_own_staleness_arithmetic(self):
        seen = {}

        def capture(account_id, cutoff):
            seen["cutoff"] = cutoff
            return {"movie": (5, 5)}

        patch._prune_counts = capture
        start = datetime(2026, 1, 10)
        self._call(stale_days=3, scan_start_time=start)
        # "Seen" must mean exactly "would survive core's filter", so the cutoff
        # has to be computed the same way core computes it.
        self.assertEqual(seen["cutoff"], start - timedelta(days=3))

    def test_missing_original_is_not_an_exception(self):
        patch._orig_cleanup_orphaned_vod_content = None
        self.assertIsNone(self._call())


NOW = datetime(2026, 10, 4, 12, 0, 0, tzinfo=_tz.utc)


def _doc(**over):
    base = {"schema": 1, "generated_at": "2026-10-04T08:00:00Z",
            "generator": "x", "count": 2, "tmdb_ids": [1, 2],
            "unidentified": []}
    base.update(over)
    return base


class ValidateWantedSetTests(unittest.TestCase):
    """FAIL CLOSED ON SCOPE. Every rejection here must mean "do nothing" --
    never "do everything", which is the expensive direction."""

    def test_a_good_document_passes(self):
        self.assertEqual(patch.validate_wanted_set(_doc(), now=NOW), (True, None))

    def test_unknown_schema_is_refused(self):
        ok, why = patch.validate_wanted_set(_doc(schema=2), now=NOW)
        self.assertFalse(ok)
        self.assertIn("schema", why)

    def test_count_disagreeing_with_the_array_is_refused(self):
        # Their writer runs at the end of a sync that can abort part-way, so
        # this is the cheapest corruption signal available to either side.
        ok, why = patch.validate_wanted_set(_doc(count=3), now=NOW)
        self.assertFalse(ok)
        self.assertIn("count", why)

    def test_missing_or_wrong_typed_arrays_are_refused(self):
        self.assertFalse(patch.validate_wanted_set(_doc(tmdb_ids=None), now=NOW)[0])
        self.assertFalse(patch.validate_wanted_set(
            _doc(unidentified="nope"), now=NOW)[0])
        self.assertFalse(patch.validate_wanted_set("not a dict", now=NOW)[0])

    def test_unparseable_timestamp_is_refused(self):
        ok, why = patch.validate_wanted_set(_doc(generated_at="last tuesday"),
                                            now=NOW)
        self.assertFalse(ok)
        self.assertIn("generated_at", why)

    def test_a_stale_set_is_refused(self):
        old = (NOW - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        ok, why = patch.validate_wanted_set(_doc(generated_at=old), now=NOW)
        self.assertFalse(ok)
        self.assertIn("old", why)

    def test_an_empty_set_is_refused(self):
        ok, _ = patch.validate_wanted_set(
            _doc(count=0, tmdb_ids=[], unidentified=[]), now=NOW)
        self.assertFalse(ok)

    def test_unidentified_only_is_legitimate(self):
        ok, why = patch.validate_wanted_set(
            _doc(count=0, tmdb_ids=[], unidentified=[{"stream_id": 1}]), now=NOW)
        self.assertTrue(ok)
        self.assertIsNone(why)


class ReadWantedSetTests(unittest.TestCase):
    """Absent and unreadable must NOT look alike. Absent is normal; unreadable
    is a misconfiguration, and collapsing them lets a permissions mistake
    silently disable the whole feature with no symptom."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def _write(self, text):
        p = os.path.join(self.dir, "wanted-set.json")
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(text)
        return p

    def test_no_path_configured(self):
        self.assertEqual(patch.read_wanted_set("", now=NOW)[1], "disabled")

    def test_absent_file(self):
        self.assertEqual(
            patch.read_wanted_set(os.path.join(self.dir, "nope.json"), now=NOW)[1],
            "absent")

    def test_unreadable_is_distinct_from_absent(self):
        # A directory stands in for any open() failure; the point is only that
        # it lands in a different bucket from "absent".
        doc, status, _ = patch.read_wanted_set(self.dir, now=NOW)
        self.assertIsNone(doc)
        self.assertEqual(status, "unreadable")

    def test_malformed_json(self):
        self.assertEqual(
            patch.read_wanted_set(self._write("{nope"), now=NOW)[1], "malformed")

    def test_invalid_contents(self):
        p = self._write(json.dumps(_doc(count=99)))
        doc, status, why = patch.read_wanted_set(p, now=NOW)
        self.assertIsNone(doc)
        self.assertEqual(status, "invalid")
        self.assertIn("count", why)

    def test_a_good_file_reads(self):
        p = self._write(json.dumps(_doc()))
        doc, status, _ = patch.read_wanted_set(p, now=NOW)
        self.assertEqual(status, "ok")
        self.assertEqual(doc["tmdb_ids"], [1, 2])


class ResolveUnidentifiedTests(unittest.TestCase):
    """Strict order: stream_id, then a UNIQUE name, and resolved_tmdb_id only
    ever as a corroborator -- it comes from an unverified first-result lookup,
    so on its own it could silently enrich the wrong movie."""

    def _lookups(self, by_id=None, by_name=None):
        return (lambda s: (by_id or {}).get(s),
                lambda n: (by_name or {}).get(n, []))

    def test_live_stream_id_wins(self):
        bid, bname = self._lookups(by_id={7: (7, None)})
        self.assertEqual(
            patch.resolve_unidentified({"stream_id": 7, "name": "x"}, bid, bname),
            (7, "stream_id", None))

    def test_dead_stream_id_falls_back_to_a_unique_name(self):
        bid, bname = self._lookups(by_name={"x": [(42, None)]})
        mid, how, why = patch.resolve_unidentified(
            {"stream_id": 7, "name": "x"}, bid, bname)
        self.assertEqual((mid, how, why), (42, "name", None))

    def test_ambiguous_name_is_skipped_not_guessed(self):
        bid, bname = self._lookups(by_name={"x": [(1, None), (2, None)]})
        mid, _, why = patch.resolve_unidentified(
            {"stream_id": 7, "name": "x"}, bid, bname)
        self.assertIsNone(mid)
        self.assertIn("ambiguous", why)

    def test_no_match_at_all_is_expected_churn(self):
        bid, bname = self._lookups()
        mid, _, why = patch.resolve_unidentified(
            {"stream_id": 7, "name": "x"}, bid, bname)
        self.assertIsNone(mid)
        self.assertIn("dead", why)

    def test_resolved_tmdb_id_may_corroborate(self):
        bid, bname = self._lookups(by_name={"x": [(42, "555")]})
        mid, how, _ = patch.resolve_unidentified(
            {"stream_id": 7, "name": "x", "resolved_tmdb_id": 555}, bid, bname)
        self.assertEqual((mid, how), (42, "name"))

    def test_resolved_tmdb_id_disagreeing_blocks_the_match(self):
        bid, bname = self._lookups(by_name={"x": [(42, "555")]})
        mid, _, why = patch.resolve_unidentified(
            {"stream_id": 7, "name": "x", "resolved_tmdb_id": 999}, bid, bname)
        self.assertIsNone(mid)
        self.assertIn("disagree", why)

    def test_resolved_tmdb_id_never_resolves_on_its_own(self):
        # No stream_id row and no name: a resolved id alone must not be enough.
        bid, bname = self._lookups()
        mid, _, _ = patch.resolve_unidentified(
            {"stream_id": 7, "resolved_tmdb_id": 555}, bid, bname)
        self.assertIsNone(mid)


class EssentialsAndEnrichDecisionTests(unittest.TestCase):

    def _props(self, video=None, audio=None, mark=None):
        d = {}
        if video is not None:
            d["video"] = video
        if audio is not None:
            d["audio"] = audio
        p = {"detailed_info": d}
        if mark is not None:
            p[patch.OWN_PROPS_KEY] = {"enrich": mark}
        return p

    def test_essentials_need_both_dims_and_audio(self):
        self.assertTrue(patch.relation_has_essentials(
            self._props(video={"width": 1920}, audio={"codec": "ac3"})))
        self.assertFalse(patch.relation_has_essentials(
            self._props(video={"width": 1920})))
        self.assertFalse(patch.relation_has_essentials(
            self._props(audio={"codec": "ac3"})))

    def test_an_empty_video_block_is_absent_not_data(self):
        # clean_custom_properties drops None/''/[] but NOT {}, so an empty block
        # reaches storage looking like data.
        self.assertFalse(patch.relation_has_essentials(
            self._props(video={}, audio={"codec": "ac3"})))

    def test_junk_detailed_info_does_not_raise(self):
        self.assertFalse(patch.relation_has_essentials({"detailed_info": "nope"}))
        self.assertFalse(patch.relation_has_essentials({}))
        self.assertFalse(patch.relation_has_essentials(None))

    def test_already_complete_is_not_refetched(self):
        should, _ = patch.decide_enrich(
            self._props(video={"width": 1920}, audio={"c": 1}), NOW.isoformat())
        self.assertFalse(should)

    def test_never_attempted_is_fetched(self):
        should, why = patch.decide_enrich(self._props(), NOW.isoformat())
        self.assertTrue(should)
        self.assertIn("never", why)

    def test_a_provider_that_had_nothing_is_not_asked_again(self):
        # THE point of stamping an attempt rather than a success: otherwise the
        # relations whose providers never answer are re-asked every single run,
        # and those are exactly the ones a later probe pass pays most for.
        # OLD timestamp on purpose -- with a recent one this passes even if the
        # "not an error" branch is deleted, because the retry window declines it
        # anyway, and the test would be asserting nothing.
        old = (NOW - timedelta(days=90)).isoformat()
        for got in ("none", "partial", "full"):
            should, _ = patch.decide_enrich(
                self._props(mark={"at": old, "got": got}), NOW.isoformat())
            self.assertFalse(should, got)

    def test_an_error_retries_but_only_after_the_window(self):
        recent = (NOW - timedelta(days=1)).isoformat()
        should, _ = patch.decide_enrich(
            self._props(mark={"at": recent, "got": "error"}), NOW.isoformat())
        self.assertFalse(should)

        old = (NOW - timedelta(days=30)).isoformat()
        should, why = patch.decide_enrich(
            self._props(mark={"at": old, "got": "error"}), NOW.isoformat())
        self.assertTrue(should)
        self.assertIn("retry", why)

    def test_an_unreadable_mark_retries_rather_than_stalls(self):
        should, _ = patch.decide_enrich(
            self._props(mark={"got": "error"}), NOW.isoformat())
        self.assertTrue(should)
        should, _ = patch.decide_enrich(
            self._props(mark="not a dict"), NOW.isoformat())
        self.assertTrue(should)


class TakeWholeMoviesTests(unittest.TestCase):
    """A bounded run must never leave a movie half-measured.

    Ranking compares a movie's copies against each other, and a copy with no
    audio data scores zero -- so a half-enriched comparison set can rank an
    enriched stereo track above an unmeasured surround one. Partial coverage of
    a movie is worse than none, which makes the movie, not the relation, the
    unit a run is allowed to stop at.
    """

    def _g(self, *sizes):
        return [(i, ["r%d-%d" % (i, j) for j in range(n)])
                for i, n in enumerate(sizes)]

    def test_takes_whole_movies_only(self):
        got = patch.take_whole_movies(self._g(3, 3, 3), 7)
        self.assertEqual(len(got), 6)        # not 7 -- would have split the third

    def test_exact_fit_is_taken(self):
        self.assertEqual(len(patch.take_whole_movies(self._g(3, 3), 6)), 6)

    def test_zero_limit_means_everything(self):
        self.assertEqual(len(patch.take_whole_movies(self._g(3, 4, 5), 0)), 12)

    def test_a_movie_bigger_than_the_limit_is_still_taken(self):
        # Otherwise a title with more copies than the batch size could never be
        # enriched at all -- and those are the titles ranking matters most for.
        got = patch.take_whole_movies(self._g(9), 5)
        self.assertEqual(len(got), 9)

    def test_oversized_is_truncated_when_the_limit_is_a_safety_ceiling(self):
        # For stream measurement the limit is not a target. Taking an oversized
        # title whole meant a setting that said three did several times that --
        # over a minute of continuous connections on a one-connection provider,
        # which timed out the request that started it.
        got = patch.take_whole_movies(self._g(14), 3, allow_oversized=False)
        self.assertEqual(len(got), 3)

    def test_a_capped_run_fills_its_budget_exactly(self):
        # 2 whole + 3 of the next. Stopping at 2 to avoid splitting would waste
        # the run for nothing: exactly one title ends up partial either way.
        got = patch.take_whole_movies(self._g(2, 14), 5, allow_oversized=False)
        self.assertEqual(len(got), 5)

    def test_at_most_one_title_is_ever_partial(self):
        # Titles are filled in order, so only the one straddling the boundary
        # is incomplete -- and stable ordering means it is resumed first.
        got = patch.take_whole_movies(self._g(2, 2, 2, 9), 7, allow_oversized=False)
        self.assertEqual(len(got), 7)      # three whole titles, then 1 of the next

    def test_no_limit_still_takes_everything_when_capped(self):
        self.assertEqual(
            len(patch.take_whole_movies(self._g(9, 4), 0, allow_oversized=False)), 13)

    def test_an_oversized_movie_does_not_drag_in_the_next_one(self):
        got = patch.take_whole_movies(self._g(9, 2), 5)
        self.assertEqual(len(got), 9)

    def test_nothing_to_do(self):
        self.assertEqual(patch.take_whole_movies([], 5), [])


class EnrichmentPreservesEssentialTests(unittest.TestCase):
    """Enrichment's write is a WHOLE REPLACE of detailed_info, so it can drop a
    tmdb_id the detail sweep captured -- the merge plugin's strongest movie
    signal, and precisely the failure `preserve_detail` exists to stop. That
    guard wraps CORE's refresh and does not reach this path, so the same rule
    has to be applied here explicitly.

    Structural rather than behavioral, because the bug is an OMISSION: a later
    rewrite of the write path that simply forgot the call would pass any test
    that did not happen to construct the drop case. This fails on absence.
    """

    def _impl(self):
        import ast
        src = open(patch.__file__, encoding="utf-8").read()
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "enrich_movies_impl":
                return node
        self.fail("enrich_movies_impl not found")

    def _fn(self, name):
        import ast
        tree = ast.parse(open(patch.__file__, encoding="utf-8").read())
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == name:
                return node
        self.fail("%s not found" % name)

    def test_the_probe_pass_treats_its_limit_as_a_hard_ceiling(self):
        """The call site, not the function -- this is where it actually broke.

        `take_whole_movies` defaults to taking an oversized title whole, which
        is right for cheap detail lookups and wrong for measurement. With the
        default, a setting of three ran several times that many probes: over a
        minute of continuous connections on a provider that allows one, and a
        timed-out request. The policy lives in the keyword at the call site, so
        that is what has to be asserted; every test of the function itself
        passed throughout.
        """
        import ast
        fn = self._fn("probe_movies_impl")
        calls = [c for c in ast.walk(fn)
                 if isinstance(c, ast.Call)
                 and getattr(c.func, "id", None) == "take_whole_movies"]
        self.assertEqual(len(calls), 1, "expected exactly one batching call")
        kw = {k.arg: k.value for k in calls[0].keywords}
        self.assertIn("allow_oversized", kw,
                      "the probe pass must pass allow_oversized explicitly")
        self.assertIsInstance(kw["allow_oversized"], ast.Constant)
        self.assertFalse(kw["allow_oversized"].value,
                         "allow_oversized must be False for stream measurement")

    def test_the_write_path_restores_essential_keys(self):
        fn = self._impl()
        called = {c.func.id for c in ast.walk(fn)
                  if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
        self.assertIn(
            "restore_essential", called,
            "enrich_movies_impl replaces detailed_info wholesale and must call "
            "restore_essential, or a provider reply lacking tmdb_id silently "
            "destroys a captured merge signal")

    def test_restore_actually_protects_the_merge_signal(self):
        # The policy itself, on the case that matters: sweep captured a tmdb,
        # the fresh payload has richer video but no id.
        old = {"tmdb_id": "555", "video": {}, "audio": None}
        new = {"video": {"width": 1920}, "audio": {"codec": "ac3"}}
        merged, restored = patch.restore_essential(old, new)
        self.assertEqual(merged.get("tmdb_id"), "555")
        self.assertEqual(merged["video"], {"width": 1920})
        self.assertIn("tmdb_id", restored)

    def test_a_value_the_provider_sent_always_wins(self):
        old = {"tmdb_id": "111"}
        new = {"tmdb_id": "222", "video": {"width": 1}, "audio": {"c": 1}}
        merged, restored = patch.restore_essential(old, new)
        self.assertEqual(merged["tmdb_id"], "222")
        self.assertNotIn("tmdb_id", restored)


class ParseFfprobeTests(unittest.TestCase):
    """ffprobe output is reshaped into the form providers already use, rather
    than having fields picked out of it -- a provider's `detailed_info.video`
    IS an ffprobe stream object, so copying it wholesale carries anything
    useful along without enumerating it here."""

    def _payload(self, *streams, **fmt):
        return {"streams": list(streams), "format": fmt}

    def test_first_video_and_audio_are_taken(self):
        out = patch.parse_ffprobe(self._payload(
            {"codec_type": "video", "width": 3840, "height": 2160},
            {"codec_type": "video", "width": 99},
            {"codec_type": "audio", "codec_name": "ac3", "channels": 6},
            {"codec_type": "audio", "codec_name": "aac"},
        ))
        self.assertEqual(out["video"]["width"], 3840)
        self.assertEqual(out["audio"]["codec_name"], "ac3")

    def test_the_dovi_record_survives(self):
        # The entire reason probing beats the API: no provider payload has ever
        # carried side_data_list, and avoid-DV cannot work without it.
        out = patch.parse_ffprobe(self._payload({
            "codec_type": "video", "width": 3840,
            "side_data_list": [{"side_data_type": "DOVI configuration record",
                                "dv_profile": 5, "dv_bl_signal_compatibility_id": 0}],
        }))
        self.assertEqual(out["video"]["side_data_list"][0]["dv_profile"], 5)

    def test_format_duration_and_bitrate_are_carried(self):
        out = patch.parse_ffprobe(self._payload(
            {"codec_type": "video", "width": 1},
            duration="5400.0", bit_rate="12000000"))
        self.assertEqual(out["duration_secs"], "5400.0")
        self.assertEqual(out["bitrate"], "12000000")

    def test_junk_and_empties_do_not_raise(self):
        self.assertEqual(patch.parse_ffprobe(None), {})
        self.assertEqual(patch.parse_ffprobe("nope"), {})
        self.assertEqual(patch.parse_ffprobe({"streams": [None, "x"]}), {})


class ClassifyProbeTests(unittest.TestCase):
    """'none' means ffprobe RAN and the stream has nothing -- permanent for
    that stream. 'error' means we never got an answer, and is the only outcome
    worth retrying. Collapsing them would either re-probe dead streams for ever
    or abandon good ones after one bad moment."""

    def test_full(self):
        self.assertEqual(patch.classify_probe(
            0, {"video": {"width": 1920}, "audio": {"codec_name": "ac3"}}), "full")

    def test_ran_but_nothing_useful(self):
        self.assertEqual(patch.classify_probe(0, {"video": {"width": 1920}}), "none")
        self.assertEqual(patch.classify_probe(0, {"audio": {"c": 1}}), "none")

    def test_a_video_stream_with_no_dimensions_is_a_truncated_read(self):
        # Every real video stream has dimensions, so their absence is not a
        # property of the media -- it is a read that was cut short. On a
        # provider capped at one connection that happens whenever a probe
        # collides with playback. Recording it as "none" would turn a transient
        # collision into a permanently unmeasurable copy.
        self.assertEqual(
            patch.classify_probe(0, {"video": {"codec_name": "hevc"}}), "error")
        self.assertEqual(
            patch.classify_probe(0, {"video": {}, "audio": {"c": 1}}), "error")

    def test_failure_is_an_error_not_an_absence(self):
        self.assertEqual(patch.classify_probe(1, None), "error")
        self.assertEqual(patch.classify_probe(0, None), "error")
        self.assertEqual(patch.classify_probe(255, {"video": {"width": 1}}), "error")


class StoreProbeTests(unittest.TestCase):
    """Two destinations on purpose: our own key is durable and nothing else
    writes it, and the mirror into detailed_info is what makes the data usable
    with no change to the plugin that consumes it."""

    def test_writes_our_key_and_mirrors_into_detail(self):
        parsed = {"video": {"width": 1920}, "audio": {"codec_name": "ac3"}}
        props = patch.store_probe({}, parsed)
        self.assertEqual(props[patch.PROBE_KEY], parsed)
        self.assertEqual(props["detailed_info"]["video"]["width"], 1920)
        self.assertEqual(props["detailed_info"]["audio"]["codec_name"], "ac3")

    def test_a_value_the_provider_sent_is_not_overwritten(self):
        props = {"detailed_info": {"video": {"width": 1280, "from": "provider"}}}
        props = patch.store_probe(props, {"video": {"width": 3840},
                                          "audio": {"codec_name": "ac3"}})
        self.assertEqual(props["detailed_info"]["video"]["from"], "provider")
        self.assertEqual(props["detailed_info"]["audio"]["codec_name"], "ac3")
        # but our measurement is still recorded in full
        self.assertEqual(props[patch.PROBE_KEY]["video"]["width"], 3840)

    def test_an_empty_block_counts_as_absent(self):
        props = patch.store_probe({"detailed_info": {"video": {}}},
                                  {"video": {"width": 3840}})
        self.assertEqual(props["detailed_info"]["video"]["width"], 3840)

    def test_junk_detail_is_replaced_not_crashed_on(self):
        props = patch.store_probe({"detailed_info": "nope"},
                                  {"video": {"width": 1}})
        self.assertEqual(props["detailed_info"]["video"]["width"], 1)


class ProbeDecisionAndBreakerTests(unittest.TestCase):

    def _props(self, mark=None, essentials=False, lookup="partial"):
        d = ({"video": {"width": 1}, "audio": {"c": 1}} if essentials else {})
        p = {"detailed_info": d}
        own = {}
        if lookup is not None:
            own["enrich"] = {"at": NOW.isoformat(), "got": lookup}
        if mark is not None:
            own["probe"] = mark
        if own:
            p[patch.OWN_PROPS_KEY] = own
        return p

    def test_a_copy_that_already_has_data_is_not_probed(self):
        self.assertFalse(patch.decide_probe(
            self._props(essentials=True), NOW.isoformat())[0])

    def test_never_probed_is_probed(self):
        self.assertTrue(patch.decide_probe(self._props(), NOW.isoformat())[0])

    def test_nothing_is_measured_before_the_provider_lookup_has_tried(self):
        # A measurement holds the connection for seconds; the lookup is a light
        # request that often fills the gap for free. Never spend the expensive
        # one first.
        should, why = patch.decide_probe(self._props(lookup=None), NOW.isoformat())
        self.assertFalse(should)
        self.assertIn("lookup", why)

    def test_a_failed_lookup_still_counts_as_tried(self):
        # Otherwise a provider whose detail endpoint always fails could never
        # be measured at all.
        self.assertTrue(patch.decide_probe(
            self._props(lookup="error"), NOW.isoformat())[0])

    def test_a_stream_with_nothing_is_not_probed_again(self):
        # The most expensive possible mistake: a connection slot per re-ask,
        # for the streams guaranteed to yield nothing.
        # The timestamp is deliberately OLD. With a recent one this assertion
        # passes even when the "not an error" branch is removed, because the
        # retry window would decline it anyway -- so it would not actually test
        # the rule it claims to.
        old = (NOW - timedelta(days=90)).isoformat()
        self.assertFalse(patch.decide_probe(
            self._props({"at": old, "got": "none"}), NOW.isoformat())[0])

    def test_errors_retry_only_after_the_window(self):
        recent = (NOW - timedelta(days=1)).isoformat()
        self.assertFalse(patch.decide_probe(
            self._props({"at": recent, "got": "error"}), NOW.isoformat())[0])
        old = (NOW - timedelta(days=30)).isoformat()
        self.assertTrue(patch.decide_probe(
            self._props({"at": old, "got": "error"}), NOW.isoformat())[0])

    def test_a_tripped_breaker_blames_the_provider_not_the_streams(self):
        # An outage must not put every queued copy into a week-long retry
        # window. That is how a bad hour becomes permanently missing data.
        deferred = {"good": ["r1", "r2"], "down": ["r3", "r4", "r5"]}
        self.assertEqual(patch.errors_to_stamp(deferred, ["down"]), ["r1", "r2"])

    def test_with_no_breaker_every_failure_is_the_streams(self):
        deferred = {"a": ["r1"], "b": ["r2"]}
        self.assertEqual(patch.errors_to_stamp(deferred, []), ["r1", "r2"])

    def test_nothing_deferred(self):
        self.assertEqual(patch.errors_to_stamp({}, ["x"]), [])


class _FakeRedis:
    """Just enough of redis-py for the run lock: SET NX EX, GET, EXPIRE, DELETE."""

    def __init__(self, fail=False):
        self.store = {}
        self.ttl = {}
        self.fail = fail

    def _check(self):
        if self.fail:
            raise ConnectionError("redis down")

    def set(self, key, value, nx=False, ex=None):
        self._check()
        if nx and key in self.store:
            return None
        self.store[key] = value
        self.ttl[key] = ex
        return True

    def get(self, key):
        self._check()
        return self.store.get(key)

    def expire(self, key, ttl):
        self._check()
        self.ttl[key] = ttl
        return key in self.store

    def delete(self, key):
        self._check()
        self.store.pop(key, None)

    def exists(self, key):
        self._check()
        return int(key in self.store)


class ProbeRunLockTests(unittest.TestCase):
    """One measuring run at a time. On a provider that allows a single
    connection, two runs probing at once collide with each other exactly as a
    probe collides with playback."""

    def test_a_second_run_does_not_start_while_one_holds_the_lock(self):
        r = _FakeRedis()
        calls = []

        def inner(_hb):
            calls.append("inner")
            return "inner"

        def outer(_hb):
            calls.append("outer")
            # A second run arriving mid-run must do nothing at all.
            self.assertEqual(patch.run_locked(r, "b", 60, inner), (False, None))
            return "outer"

        self.assertEqual(patch.run_locked(r, "a", 60, outer), (True, "outer"))
        self.assertEqual(calls, ["outer"])

    def test_the_lock_is_released_however_the_run_ends(self):
        r = _FakeRedis()

        def boom(_hb):
            raise RuntimeError("probe blew up")

        with self.assertRaises(RuntimeError):
            patch.run_locked(r, "a", 60, boom)
        self.assertNotIn(patch.RUN_LOCK_KEY, r.store)
        # ...so the next run is not locked out.
        self.assertEqual(patch.run_locked(r, "b", 60, lambda hb: 1), (True, 1))

    def test_release_never_deletes_another_runs_lock(self):
        r = _FakeRedis()
        r.set(patch.RUN_LOCK_KEY, "other")
        patch.release_run_lock(r, "mine")
        self.assertEqual(r.store[patch.RUN_LOCK_KEY], "other")

    def test_heartbeat_stops_the_run_when_another_has_taken_over(self):
        r = _FakeRedis()
        r.set(patch.RUN_LOCK_KEY, "other")
        self.assertFalse(patch.refresh_run_lock(r, "mine", 60))

    def test_heartbeat_extends_our_own_lock(self):
        r = _FakeRedis()
        patch.acquire_run_lock(r, "mine", 10)
        self.assertTrue(patch.refresh_run_lock(r, "mine", 99))
        self.assertEqual(r.ttl[patch.RUN_LOCK_KEY], 99)

    def test_heartbeat_retakes_a_lapsed_lock_nobody_else_took(self):
        r = _FakeRedis()
        self.assertTrue(patch.refresh_run_lock(r, "mine", 60))
        self.assertEqual(r.store[patch.RUN_LOCK_KEY], "mine")

    def test_heartbeat_reads_bytes_replies(self):
        r = _FakeRedis()
        r.set(patch.RUN_LOCK_KEY, b"mine")
        self.assertTrue(patch.refresh_run_lock(r, "mine", 60))

    def test_heartbeat_fails_closed_when_redis_errors(self):
        # Unable to confirm the lock means unable to rule out a second run.
        self.assertFalse(patch.refresh_run_lock(_FakeRedis(fail=True), "x", 60))

    def test_ttl_outlasts_the_longest_gap_between_heartbeats(self):
        for delay_ms in (0, 2000, 60000):
            gap = patch.PROBE_TIMEOUT_S + delay_ms / 1000.0
            self.assertGreater(patch.run_lock_ttl(delay_ms), gap)

    def test_ttl_stays_short_so_a_killed_worker_frees_it_soon(self):
        self.assertLessEqual(patch.run_lock_ttl(patch.DEFAULT_PROBE_DELAY_MS), 300)

    def test_ttl_tolerates_junk_delay(self):
        self.assertGreater(patch.run_lock_ttl(None), patch.PROBE_TIMEOUT_S)
        self.assertGreater(patch.run_lock_ttl(-5), patch.PROBE_TIMEOUT_S)


class ProbeEnqueueTests(unittest.TestCase):
    """The button queues work; it must never do it. A probe can hold a provider
    connection for 30 seconds, and the inline version timed out a request."""

    class _Task:
        def __init__(self):
            self.calls = []

        def apply_async(self, **kw):
            self.calls.append(kw)

    def setUp(self):
        self._saved = (patch.run_enrichment, patch._redis_client)
        self.task = self._Task()
        self.redis = _FakeRedis()
        patch.run_enrichment = self.task
        patch._redis_client = lambda: self.redis

    def tearDown(self):
        patch.run_enrichment, patch._redis_client = self._saved

    def _cfg(self, on=True, queue="dvr"):
        return {"enrich_movies": on, "schedule_queue": queue}

    def test_routes_to_the_configured_queue(self):
        started, _ = patch.enqueue_enrichment(self._cfg(queue="dvr"))
        self.assertTrue(started)
        self.assertEqual(self.task.calls, [{"queue": "dvr"}])

    def test_off_means_nothing_is_queued(self):
        started, why = patch.enqueue_enrichment(self._cfg(on=False))
        self.assertFalse(started)
        self.assertIn("off", why)
        self.assertEqual(self.task.calls, [])

    def test_a_run_in_progress_is_reported_not_queued_behind(self):
        self.redis.set(patch.RUN_LOCK_KEY, "someone")
        started, why = patch.enqueue_enrichment(self._cfg())
        self.assertFalse(started)
        self.assertIn("in progress", why)
        self.assertEqual(self.task.calls, [])

    def test_an_unreadable_lock_still_queues(self):
        # The pre-check is only for a nicer message; the task takes the lock
        # itself and fails closed, so overlap is still impossible.
        self.redis.fail = True
        started, _ = patch.enqueue_enrichment(self._cfg())
        self.assertTrue(started)


class ProbeCallSiteTests(unittest.TestCase):
    """Policy chosen by an argument at a call site is invisible to tests of the
    function. Two bugs this project shipped lived exactly there, so each such
    choice here is asserted structurally."""

    def _tree(self, module):
        return ast.parse(open(module.__file__, encoding="utf-8").read())

    def _fn(self, name):
        for node in ast.walk(self._tree(patch)):
            if isinstance(node, ast.FunctionDef) and node.name == name:
                return node
        self.fail("%s not found" % name)

    @staticmethod
    def _called_names(node):
        out = set()
        for c in ast.walk(node):
            if isinstance(c, ast.Call):
                f = c.func
                out.add(f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None))
        return out

    def _action_branch(self, action):
        import plugin as plugin_mod
        for node in ast.walk(self._tree(plugin_mod)):
            if (isinstance(node, ast.If) and isinstance(node.test, ast.Compare)
                    and any(isinstance(c, ast.Constant) and c.value == action
                            for c in node.test.comparators)):
                return node
        return None

    def test_the_button_never_works_inline(self):
        branch = self._action_branch("enrich_now")
        self.assertIsNotNone(branch, "enrich_now branch not found")
        called = self._called_names(ast.Module(body=branch.body, type_ignores=[]))
        for inline in ("enrich_movies_impl", "probe_movies_impl", "enrich_run_impl"):
            self.assertNotIn(inline, called,
                             "the button must enqueue, not work inside the request")
        self.assertIn("enqueue_enrichment", called)

    def test_there_is_no_separate_measuring_button(self):
        # Measuring is a step of 'Enrich now'. A button of its own would let it
        # run without the lookup first -- the expensive step before the free one.
        import plugin as plugin_mod
        ids = [a["id"] for a in plugin_mod.Plugin.actions]
        self.assertNotIn("probe_now", ids)
        self.assertIsNone(self._action_branch("probe_now"))

    def test_the_task_runs_lookup_before_measuring(self):
        calls = [c for c in ast.walk(self._fn("_run_enrichment"))
                 if isinstance(c, ast.Call)
                 and getattr(c.func, "id", None) == "enrich_run_impl"]
        self.assertEqual(len(calls), 1)
        args = [getattr(a, "id", None) for a in calls[0].args]
        self.assertEqual(args[1:3], ["enrich_movies_impl", "probe_movies_impl"],
                         "lookup must be passed as the first step, measuring second")

    def test_the_enqueue_names_its_queue(self):
        # Without an explicit queue the task goes to the default prefork worker,
        # which never imports plugins and silently drops it.
        calls = [c for c in ast.walk(self._fn("enqueue_enrichment"))
                 if isinstance(c, ast.Call)
                 and getattr(c.func, "attr", None) == "apply_async"]
        self.assertEqual(len(calls), 1)
        self.assertIn("queue", {k.arg for k in calls[0].keywords})

    def test_the_task_hands_the_run_a_heartbeat(self):
        calls = [c for c in ast.walk(self._fn("_run_enrichment"))
                 if isinstance(c, ast.Call)
                 and getattr(c.func, "id", None) == "enrich_run_impl"]
        self.assertEqual(len(calls), 1)
        self.assertIn("heartbeat", {k.arg for k in calls[0].keywords},
                      "without a heartbeat the lock lapses mid-run and a second "
                      "run can start alongside this one")

    def test_the_probe_loop_checks_the_heartbeat(self):
        loops = [n for n in ast.walk(self._fn("_measure_chosen"))
                 if isinstance(n, ast.For) and getattr(n.iter, "id", None) == "rels"]
        self.assertEqual(len(loops), 1)
        self.assertIn("heartbeat", self._called_names(loops[0]),
                      "the heartbeat must be checked before each probe")

    def test_the_lookup_loop_checks_the_heartbeat(self):
        loops = [n for n in ast.walk(self._fn("enrich_movies_impl"))
                 if isinstance(n, ast.For) and getattr(n.iter, "id", None) == "rels"]
        self.assertEqual(len(loops), 1)
        self.assertIn("heartbeat", self._called_names(loops[0]),
                      "the heartbeat must be checked before each lookup")


class EnrichRunOrderTests(unittest.TestCase):
    """One run, two steps: the free lookup always first, the connection-holding
    measurement only for what it could not fill."""

    def _run(self, probe_enabled=True, lookup_result=None):
        calls = []

        def lookup(heartbeat=None, skip_accounts=None):
            calls.append(("lookup", heartbeat))
            return lookup_result if lookup_result is not None else {"fetched": 5}

        def measure(heartbeat=None, skip_accounts=None):
            calls.append(("measure", heartbeat))
            return {"probed": 2}

        hb = object()
        out = patch.enrich_run_impl(probe_enabled, lookup, measure, heartbeat=hb)
        return out, calls, hb

    def test_lookup_then_measure_both_with_the_heartbeat(self):
        out, calls, hb = self._run()
        self.assertEqual(calls, [("lookup", hb), ("measure", hb)])
        self.assertEqual(out, {"lookup": {"fetched": 5}, "measure": {"probed": 2}})

    def test_the_nights_skip_list_reaches_the_measuring_step(self):
        got = []

        def measure(heartbeat=None, skip_accounts=None):
            got.append(skip_accounts)
            return {}

        patch.enrich_run_impl(True, lambda heartbeat=None, skip_accounts=None: {}, measure,
                              skip_accounts={7})
        self.assertEqual(got, [{7}])

    def test_measuring_off_means_lookup_only(self):
        out, calls, _ = self._run(probe_enabled=False)
        self.assertEqual([c[0] for c in calls], ["lookup"])
        self.assertNotIn("measure", out)

    def test_an_untrusted_wanted_set_stops_both_steps(self):
        # Fail closed on scope: if the lookup refused the wanted set, measuring
        # must not go on to use it.
        _, calls, _ = self._run(lookup_result={"aborted": "wanted set stale"})
        self.assertEqual([c[0] for c in calls], ["lookup"])

    def test_losing_the_lock_during_lookup_stops_measuring(self):
        _, calls, _ = self._run(lookup_result={"stopped": "lost the run lock"})
        self.assertEqual([c[0] for c in calls], ["lookup"])


class LastProbeReportTests(unittest.TestCase):
    """The button no longer waits, so this line is the only way to tell a run
    that is still going from one that ended. It has to say which, outright."""

    def setUp(self):
        import plugin as plugin_mod
        self.fmt = plugin_mod._format_last_run
        self.short = plugin_mod._short_time

    def test_no_run_yet(self):
        self.assertIn("none yet", self.fmt(None))

    def test_a_running_run_says_so(self):
        out = self.fmt({"state": "running",
                        "started_at": "2030-01-02T03:00:00.1+00:00"})
        self.assertIn("IN PROGRESS", out)
        self.assertNotIn("finished", out)

    def _finished(self, result):
        return self.fmt({"state": "finished",
                         "finished_at": "2030-01-02T03:04:05.123456+00:00",
                         "result": result})

    def test_a_finished_run_reports_both_steps(self):
        out = self._finished({
            "lookup": {"fetched": 25, "got_essentials": 4, "errors": 1},
            "measure": {"probed": 3, "gained": 3, "errors": 2}})
        self.assertIn("last run 01-02 03:04 UTC", out)
        self.assertIn("+4 lookup", out)
        self.assertIn("+3 measured", out)
        self.assertIn("3 errors", out)          # summed across both steps
        self.assertEqual(len(out.splitlines()), 1)

    def test_measuring_off_is_said(self):
        out = self._finished({"lookup": {"fetched": 25, "got_essentials": 4}})
        self.assertIn("measuring off", out)

    def test_a_refused_wanted_set_is_said(self):
        out = self._finished({"lookup": {"aborted": "wanted set stale (old)"}})
        self.assertIn("nothing done -- wanted set stale", out)

    def test_a_tripped_breaker_and_a_lost_lock_are_said(self):
        out = self._finished({
            "lookup": {"fetched": 1},
            "measure": {"probed": 1, "broken": ["ProviderX"],
                        "stopped": "lost the run lock"}})
        self.assertIn("ProviderX", out)
        self.assertIn("lost the run lock", out)

    def test_a_failed_run_shows_why(self):
        out = self.fmt({"state": "failed", "finished_at": "x",
                        "error": "Redis is unavailable"})
        self.assertIn("failed", out)
        self.assertIn("Redis is unavailable", out)

    def test_short_time(self):
        self.assertEqual(self.short("2030-01-02T03:04:05.12+00:00"),
                         "2030-01-02 03:04 UTC")
        self.assertEqual(self.short("2030-01-02T03:04:05-07:00"),
                         "2030-01-02 03:04")
        self.assertEqual(self.short(None), "None")


class EnrichStatusMessageTests(unittest.TestCase):
    """The action popup does not scroll. The first version of this message ran
    past it, so its size is a requirement, not a style choice."""

    def _st(self, accounts=4, on=True):
        return {
            "enrich_movies": on, "generated_at": "2030-01-01T00:00:00Z",
            "movies": 10, "tmdb_resolved": 6, "tmdb_total": 6,
            "unid_resolved": 4, "unid_total": 4, "relations": 100,
            "have_essentials": 20, "need_fetch": 50, "runs_at_current_limit": 2,
            "need_measure": 30, "measure_runs_at_current_limit": 10,
            "last_enrich_run": {
                "state": "finished",
                "finished_at": "2030-01-02T03:04:05+00:00",
                "result": {"lookup": {"fetched": 25, "got_essentials": 4,
                                      "errors": 0},
                           "measure": {"probed": 3, "gained": 3, "errors": 1}}},
            "per_account": {"Provider%d" % i: {"relations": 30, "need": 20,
                                               "measure": 25}
                            for i in range(accounts)},
        }

    def _fmt(self, st):
        import plugin as plugin_mod
        return plugin_mod._format_enrich_status(st)

    def test_fits_in_four_lines_however_many_providers(self):
        for n in (1, 4, 12):
            self.assertLessEqual(len(self._fmt(self._st(n)).splitlines()), 4, n)

    def test_carries_the_numbers_that_matter(self):
        out = self._fmt(self._st())
        for needle in ("measure 30", "lookup 50", "done 20",
                       "last run 01-02 03:04 UTC", "10 movies, 100 copies",
                       "Provider0 20/25"):
            self.assertIn(needle, out)

    def test_a_full_scale_status_fits_the_popup(self):
        # The popup shows a fixed number of characters and cuts the rest from
        # BOTH ends; a full wanted set overflowed it twice. Budget a realistic
        # worst case: four providers, five-digit counts, a nightly run.
        import plugin as plugin_mod
        st = dict(self._st(4), movies=12345, relations=99999, have_essentials=99999,
                  need_fetch=99999, need_measure=99999, need_dv_check=999, nights=99)
        st["per_account"] = {"Provider%d" % i: {"need": 99999, "measure": 99999,
                                                 "not_describing": i % 2 == 0,
                                                 "dead": 9999}
                             for i in range(4)}
        st["last_enrich_run"] = {
            "state": "finished", "nightly": True,
            "finished_at": "2030-01-02T03:04:05+00:00",
            "result": {"batches": 999, "ended": "time limit reached",
                       "lookup": {"got_essentials": 9999, "errors": 99},
                       "measure": {"gained": 9999, "dv_found": 999,
                                   "dv_no_fallback": 99, "errors": 99}}}
        out = plugin_mod._format_enrich_status(st)
        self.assertLessEqual(len(out), 400, out)

    def test_unresolved_is_mentioned_only_when_there_is_some(self):
        import plugin as plugin_mod
        self.assertNotIn("unresolved", plugin_mod._format_enrich_status(self._st()))
        self.assertIn("2 unresolved", plugin_mod._format_enrich_status(
            dict(self._st(), unid_resolved=2)))

    def test_off_is_said_first(self):
        self.assertTrue(self._fmt(self._st(on=False)).startswith("ENRICHMENT IS OFF"))
        self.assertNotIn("OFF", self._fmt(self._st()))


class ProbeStatusIsDurableTests(unittest.TestCase):
    """Uploading a zip replaces the plugin folder, so anything stored beside the
    plugin is erased by every upgrade. The run record lost its first version
    exactly that way."""

    def test_the_run_record_is_not_a_file_beside_the_plugin(self):
        tree = ast.parse(open(patch.__file__, encoding="utf-8").read())
        for name in ("write_run_status", "read_run_status"):
            fn = next(n for n in ast.walk(tree)
                      if isinstance(n, ast.FunctionDef) and n.name == name)
            called = {getattr(c.func, "id", None) for c in ast.walk(fn)
                      if isinstance(c, ast.Call)}
            self.assertFalse(called & {"open", "_write_json_file", "_plugin_file"},
                             "%s must not store the record in the plugin folder"
                             % name)
            names = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)}
            self.assertIn("RUN_STATUS_KEY", names)


class MeasureBacklogTests(unittest.TestCase):

    def test_status_counts_the_backlog_with_the_runs_own_decision(self):
        # A status that estimated the backlog its own way would drift from what
        # a run actually does, and nothing would notice.
        tree = ast.parse(open(patch.__file__, encoding="utf-8").read())
        fn = next(n for n in ast.walk(tree)
                  if isinstance(n, ast.FunctionDef) and n.name == "enrich_status")
        called = {getattr(c.func, "id", None) for c in ast.walk(fn)
                  if isinstance(c, ast.Call)}
        self.assertIn("decide_probe", called)


class _Profile:
    def __init__(self, pid, default=False, free=True):
        self.id, self.is_default, self.free = pid, default, free


class BusyProviderTests(unittest.TestCase):
    """Never probe a provider that is busy with real playback. On a
    one-connection account a probe during playback is a certainty of
    collision, and the stream that gets dropped may be the viewer's."""

    def _pick(self, *profiles):
        got = patch.pick_probe_profile(profiles, lambda p: p.free)
        return got.id if got else None

    def test_an_idle_account_is_probed_through_its_default_profile(self):
        self.assertEqual(self._pick(_Profile(2), _Profile(1, default=True)), 1)

    def test_a_busy_default_falls_back_to_another_free_profile(self):
        # Same order the VOD proxy uses to admit a viewer.
        self.assertEqual(
            self._pick(_Profile(1, default=True, free=False), _Profile(2)), 2)

    def test_every_profile_busy_means_no_probe(self):
        self.assertIsNone(self._pick(_Profile(1, default=True, free=False),
                                     _Profile(2, free=False)))

    def test_no_profiles_means_no_probe(self):
        self.assertIsNone(self._pick())

    def test_unable_to_tell_counts_as_busy(self):
        # Offline there is no Dispatcharr to ask, which is exactly the "could
        # not check" case: it must answer busy, never free.
        self.assertIsNone(patch._probe_profile(object(), lambda p: True))

    def _probe_loop(self):
        # The batch is chosen in probe_movies_impl; the per-copy loop runs in
        # the helper movies and episodes share (1.6.0).
        tree = ast.parse(open(patch.__file__, encoding="utf-8").read())
        fns = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        fn = fns["probe_movies_impl"]
        return fn, next(n for n in ast.walk(fns["_measure_chosen"])
                        if isinstance(n, ast.For) and getattr(n.iter, "id", None) == "rels")

    def test_busy_is_checked_before_every_probe(self):
        # Per probe, not per run: playback can start at any moment.
        _fn, loop = self._probe_loop()
        calls = {}
        for c in ast.walk(loop):
            if isinstance(c, ast.Call):
                name = getattr(c.func, "id", None) or getattr(c.func, "attr", None)
                calls.setdefault(name, c.lineno)
        self.assertIn("_probe_profile", calls)
        self.assertLess(calls["_probe_profile"], calls["run_ffprobe"])

    def test_a_busy_account_is_actually_skipped(self):
        # Calling the check is not enough; its answer has to stop the probe.
        _fn, loop = self._probe_loop()
        branches = [n for n in ast.walk(loop) if isinstance(n, ast.If)
                    and isinstance(n.test, ast.Compare)
                    and getattr(n.test.left, "id", None) == "profile"
                    and isinstance(n.test.ops[0], ast.Is)]
        self.assertEqual(len(branches), 1, "expected one `if profile is None`")
        body = branches[0].body
        self.assertTrue(any(isinstance(s, (ast.Continue, ast.Break)) for s in body),
                        "a busy account must not fall through to the probe")
        self.assertIn("busy", ast.dump(ast.Module(body=body, type_ignores=[])))

    def test_an_unloadable_capacity_check_measures_nothing(self):
        # A future Dispatcharr that moves the check must stop probing loudly,
        # not probe blind.
        fn, _loop = self._probe_loop()
        tries = [t for t in ast.walk(fn) if isinstance(t, ast.Try)
                 and any(isinstance(c, ast.Call)
                         and getattr(c.func, "id", None) == "_capacity_checker"
                         for c in ast.walk(ast.Module(body=t.body, type_ignores=[])))]
        self.assertEqual(len(tries), 1)
        handler = ast.dump(ast.Module(body=tries[0].handlers[0].body, type_ignores=[]))
        self.assertIn("aborted", handler)
        self.assertTrue(any(isinstance(s, ast.Return) for s in tries[0].handlers[0].body))

    def test_the_probe_uses_the_profile_that_was_checked(self):
        # Otherwise the slot checked and the connection opened can belong to
        # different logins.
        _fn, loop = self._probe_loop()
        urls = [c for c in ast.walk(loop) if isinstance(c, ast.Call)
                and getattr(c.func, "attr", None) == "get_stream_url"]
        self.assertEqual(len(urls), 1)
        self.assertEqual([getattr(a, "id", None) for a in urls[0].args], ["profile"])

    def test_no_slot_is_ever_reserved(self):
        # Core has no cleanup for a leaked counter; a reserved slot left behind
        # by a killed worker would block all playback on a one-connection
        # account until Redis restarts.
        src = open(patch.__file__, encoding="utf-8").read()
        for forbidden in ("reserve_profile_slot", "release_profile_slot",
                          "profile_connections:", ".incr("):
            self.assertNotIn(forbidden, src)

    class _Rel:
        def __init__(self, rid, account_id):
            self.id, self.m3u_account_id = rid, account_id
            self.m3u_account = account_id

    def test_busy_accounts_are_found_and_each_is_asked_once(self):
        R = self._Rel
        groups = [(1, [R(1, "busy"), R(2, "free")]),
                  (2, [R(3, "busy"), R(4, "free")])]
        asked = []

        def profile_for(account):
            asked.append(account)
            return None if account == "busy" else object()

        self.assertEqual(patch.busy_account_ids(groups, profile_for), {"busy"})
        self.assertEqual(sorted(asked), ["busy", "free"])

    def test_the_batch_filter_is_fed_the_busy_check(self):
        # The filter is only as good as its input: an empty or inverted set at
        # the call site would leave every test of the filter itself green.
        fn, _loop = self._probe_loop()
        assigns = {}
        for n in ast.walk(fn):
            if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call):
                for t in n.targets:
                    if isinstance(t, ast.Name):
                        assigns.setdefault(t.id, getattr(n.value.func, "id", None))
        call = next(c for c in ast.walk(fn) if isinstance(c, ast.Call)
                    and getattr(c.func, "id", None) == "without_accounts")
        arg = call.args[1]
        self.assertIsInstance(arg, ast.Name)
        self.assertEqual(assigns.get(arg.id), "busy_account_ids")
        check = next(c for c in ast.walk(fn) if isinstance(c, ast.Call)
                     and getattr(c.func, "id", None) == "busy_account_ids")
        self.assertIn("_probe_profile", ast.dump(check))

    def test_a_busy_account_does_not_use_up_the_batch(self):
        # Seen live: the next title's waiting copies were all on the busy
        # provider, so a batch chosen first and checked later measured nothing
        # while another provider had copies waiting.
        R = self._Rel
        groups = [(1, [R(1, "busy"), R(2, "busy"), R(3, "busy")]),
                  (2, [R(4, "free"), R(5, "busy")]),
                  (3, [R(6, "free"), R(7, "free")])]
        kept = patch.without_accounts(groups, {"busy"})
        self.assertEqual([m for m, _ in kept], [2, 3])
        chosen = patch.take_whole_movies(kept, 3, allow_oversized=False)
        self.assertEqual([r.id for r in chosen], [4, 6, 7])

    def test_no_busy_accounts_changes_nothing(self):
        groups = [(1, [self._Rel(1, "a")])]
        self.assertEqual(patch.without_accounts(groups, set()), groups)

    def test_busy_accounts_are_removed_before_the_batch_is_chosen(self):
        fn, _loop = self._probe_loop()
        lines = {}
        for c in ast.walk(fn):
            if isinstance(c, ast.Call):
                name = getattr(c.func, "id", None)
                if name in ("without_accounts", "take_whole_movies"):
                    lines.setdefault(name, c.lineno)
        self.assertIn("without_accounts", lines)
        self.assertLess(lines["without_accounts"], lines["take_whole_movies"])

    def test_status_names_the_busy_account(self):
        import plugin as plugin_mod
        out = plugin_mod._format_last_run({
            "state": "finished", "finished_at": "2030-01-02T03:04:05+00:00",
            "result": {"lookup": {"fetched": 1},
                       "measure": {"probed": 0, "busy": ["ProviderX"]}}})
        self.assertIn("ProviderX", out)
        self.assertIn("busy", out)


class RunGuardTests(unittest.TestCase):
    """Called before every lookup and probe. It must stop a nightly run at its
    time limit and say so, distinctly from losing the run lock."""

    def test_carries_on_with_time_and_the_lock(self):
        g = patch.RunGuard(lambda: True, deadline=100, clock=lambda: 50)
        self.assertTrue(g())
        self.assertIsNone(g.reason)

    def test_stops_at_the_time_limit_without_touching_the_lock(self):
        refreshed = []
        g = patch.RunGuard(lambda: refreshed.append(1) or True,
                           deadline=100, clock=lambda: 100)
        self.assertFalse(g())
        self.assertEqual(g.reason, "time limit reached")
        self.assertEqual(refreshed, [])

    def test_a_lost_lock_is_reported_as_such(self):
        g = patch.RunGuard(lambda: False, deadline=100, clock=lambda: 1)
        self.assertFalse(g())
        self.assertEqual(g.reason, "lost the run lock")

    def test_a_manual_run_has_no_time_limit(self):
        g = patch.RunGuard(lambda: True, clock=lambda: 10 ** 12)
        self.assertTrue(g.time_left())
        self.assertTrue(g())

    def test_the_stop_reason_reaches_the_record(self):
        g = patch.RunGuard(lambda: True, deadline=0, clock=lambda: 1)
        g()
        self.assertEqual(patch._stop_reason(g), "time limit reached")
        self.assertEqual(patch._stop_reason(lambda: False), "lost the run lock")


class NightlyBatchTests(unittest.TestCase):
    """A nightly run repeats batches. Every way it can end has to end it, and a
    provider that stopped answering must not be asked again all night."""

    def _batches(self, results, time_ok=None):
        calls = []
        it = iter(results)

        def batch(skip):
            calls.append(set(skip))
            return next(it)

        clock = iter(time_ok) if time_ok is not None else None
        time_left = (lambda: next(clock)) if clock else (lambda: True)
        return patch.run_batches(batch, time_left), calls

    def _res(self, fetched=0, probed=0, **meas):
        out = {"lookup": {"fetched": fetched, "got_essentials": 0}}
        if probed is not None:
            out["measure"] = dict({"probed": probed, "gained": probed}, **meas)
        return out

    def test_repeats_until_a_batch_finds_nothing_to_do(self):
        tot, calls = self._batches([self._res(25, 3), self._res(10, 3),
                                    self._res(0, 0)])
        self.assertEqual(len(calls), 3)
        self.assertEqual(tot["batches"], 3)
        self.assertEqual(tot["lookup"]["fetched"], 35)
        self.assertEqual(tot["measure"]["probed"], 6)
        self.assertEqual(tot["ended"], "nothing left to try")

    def test_no_batch_starts_after_the_time_limit(self):
        tot, calls = self._batches([self._res(25, 3)] * 5,
                                   time_ok=[True, True, False])
        self.assertEqual(len(calls), 2)
        self.assertEqual(tot["ended"], "time limit reached")

    def test_a_batch_stopped_mid_way_ends_the_night_with_its_reason(self):
        tot, calls = self._batches([self._res(5, None) | {"lookup": {
            "fetched": 5, "stopped": "time limit reached"}}, self._res(1, 1)])
        self.assertEqual(len(calls), 1)
        self.assertEqual(tot["ended"], "time limit reached")

    def test_a_refused_wanted_set_ends_the_night(self):
        tot, calls = self._batches([{"lookup": {"aborted": "wanted set stale"}},
                                    self._res(1, 1)])
        self.assertEqual(len(calls), 1)
        self.assertIn("wanted set stale", tot["ended"])

    def test_a_provider_that_stopped_answering_is_skipped_for_the_night(self):
        # Its failures are deliberately not stamped, so nothing else would
        # stop the next batch picking exactly the same copies again.
        tot, calls = self._batches([
            self._res(5, 1, broken=["ProviderX"], broken_ids=[7], errors=3),
            self._res(5, 1), self._res(0, 0)])
        self.assertEqual(calls[0], set())
        self.assertEqual(calls[1], {7})
        self.assertEqual(calls[2], {7})
        self.assertEqual(tot["measure"]["broken"], ["ProviderX"])

    def test_ending_blocked_by_busy_providers_is_said(self):
        tot, _ = self._batches([self._res(0, 0, busy=["ProviderY"])])
        self.assertIn("busy", tot["ended"])
        self.assertEqual(tot["measure"]["busy"], ["ProviderY"])

    def test_a_provider_busy_earlier_does_not_mislabel_a_finished_backlog(self):
        tot, _ = self._batches([self._res(5, 0, busy=["ProviderY"]),
                                self._res(0, 0)])
        self.assertEqual(tot["ended"], "nothing left to try")

    def test_unstamped_copies_do_not_count_as_progress(self):
        # A copy with no stream URL is never stamped, so it is picked again
        # every batch; counting it as progress would loop all night.
        tot, calls = self._batches([self._res(0, 0, no_url=3)] * 3)
        self.assertEqual(len(calls), 1)

    def test_a_safety_cap_bounds_the_batches(self):
        n = []

        def batch(skip):
            n.append(1)
            return self._res(1, 0)

        tot = patch.run_batches(batch, lambda: True, max_batches=4)
        self.assertEqual(len(n), 4)
        self.assertIn("safety", tot["ended"])

    def test_measuring_off_leaves_no_measure_totals(self):
        tot, _ = self._batches([self._res(3, None), self._res(0, None)])
        self.assertNotIn("measure", tot)


class NightlyScheduleTests(unittest.TestCase):

    def _cfg(self, **kw):
        cfg = {"enrich_nightly": True, "probe_movies": True, "enrich_minutes": 60,
               "enrich_delay_ms": 0, "probe_delay_ms": 0}
        cfg.update(kw)
        return cfg

    def _n(self, per_account, **kw):
        return patch.estimate_nights(per_account, self._cfg(**kw))

    def test_episodes_ahead_delay_the_movies_on_the_same_lane(self):
        # 600 movie measurements at 6s = 1 hour; 600 episode copies ahead on
        # the SAME provider make it 2 nights, on ANOTHER provider still 1
        # (lanes run side by side).
        m = {"A": {"measure": 600, "answered": 0, "full": 0}}
        cfg = self._cfg()
        self.assertEqual(patch.estimate_nights(m, cfg), 1)
        self.assertEqual(patch.estimate_nights(m, cfg, ahead={"A": 600}), 2)
        self.assertEqual(patch.estimate_nights(m, cfg, ahead={"B": 600}), 1)
        self.assertEqual(patch.estimate_nights(m, cfg, ahead={"B": 1200}), 2)
        # Without ffprobe nothing is measured, episodes included.
        self.assertEqual(patch.estimate_nights(
            m, self._cfg(probe_movies=False), ahead={"A": 6000}), 0)

    def test_episode_nights(self):
        e = patch.estimate_episode_nights
        cfg = self._cfg()
        self.assertEqual(e({}, cfg), 0)
        self.assertEqual(e({"A": {"measure": 599, "dv": 1}, "B": {"measure": 5}},
                           cfg), 1)
        self.assertEqual(e({"A": {"measure": 600, "dv": 1}}, cfg), 2)
        self.assertIsNone(e({"A": {"measure": 9}}, self._cfg(enrich_nightly=False)))
        self.assertIsNone(e({"A": {"measure": 9}}, self._cfg(probe_movies=False)))

    def test_lookups_add_up(self):
        # 3600 lookups at 1s, all of them filling their copy: one 60-minute night.
        full = {"answered": 100, "full": 100}
        self.assertEqual(self._n({"A": dict(full, need=3600)}), 1)
        self.assertEqual(self._n({"A": dict(full, need=3601)}), 2)
        self.assertEqual(self._n({"A": dict(full, need=0)}), 0)

    def test_measuring_runs_side_by_side(self):
        # Two providers with an hour of measuring each take ONE hour, not two:
        # the busiest lane sets the pace.
        one_hour = 3600 // int(patch.PROBE_EST_S)
        self.assertEqual(self._n({"A": {"measure": one_hour},
                                  "B": {"measure": one_hour}}), 1)
        self.assertEqual(self._n({"A": {"measure": one_hour + 1},
                                  "B": {"measure": 1}}), 2)

    def test_future_measuring_is_projected_from_each_accounts_yield(self):
        # 100 lookups that will fill nothing also mean 100 measurements later.
        never = {"need": 100, "answered": 100, "full": 0}
        always = {"need": 100, "answered": 100, "full": 100}
        ten_min = dict(enrich_minutes=10)
        self.assertEqual(self._n({"A": never}, **ten_min), 2)
        self.assertEqual(self._n({"A": always}, **ten_min), 1)
        self.assertAlmostEqual(patch.projected_measures(
            {"need": 100, "answered": 100, "full": 25}), 75)

    def test_a_small_sample_assumes_the_worst(self):
        lucky = {"need": 100, "answered": patch.YIELD_SAMPLE - 1,
                 "full": patch.YIELD_SAMPLE - 1}
        self.assertEqual(patch.projected_measures(lucky), 100)

    def test_waiting_and_4k_checks_count(self):
        self.assertEqual(patch.projected_measures({"measure": 3, "dv": 4}), 7)

    def test_measuring_off_adds_nothing(self):
        self.assertEqual(self._n({"A": {"measure": 10 ** 6}}, probe_movies=False), 0)

    def test_no_estimate_when_nightly_is_off(self):
        self.assertIsNone(self._n({"A": {"need": 10}}, enrich_nightly=False))

    def test_spacing_counts(self):
        full = {"answered": 100, "full": 100}
        self.assertEqual(self._n({"A": dict(full, need=1800)}, enrich_delay_ms=1000), 1)
        self.assertEqual(self._n({"A": dict(full, need=1801)}, enrich_delay_ms=1000), 2)

    def test_time_limit_setting_is_bounded_and_never_unlimited(self):
        f = patch._enrich_minutes
        self.assertEqual(f(30), 30)
        for junk in (0, -5, patch.MAX_ENRICH_MINUTES + 1, "abc", None):
            self.assertEqual(f(junk), patch.DEFAULT_ENRICH_MINUTES, junk)

    def test_start_hour_setting(self):
        self.assertEqual(patch._sweep_hour(2, patch.DEFAULT_ENRICH_HOUR), 2)
        self.assertEqual(patch._sweep_hour(24, patch.DEFAULT_ENRICH_HOUR),
                         patch.DEFAULT_ENRICH_HOUR)
        self.assertEqual(patch._sweep_hour("x"), patch.DEFAULT_SWEEP_HOUR)

    def _fn(self, name):
        tree = ast.parse(open(patch.__file__, encoding="utf-8").read())
        return next(n for n in ast.walk(tree)
                    if isinstance(n, ast.FunctionDef) and n.name == name)

    def test_only_the_nightly_run_has_a_deadline_and_the_guard_gets_it(self):
        fn = self._fn("_run_enrichment")
        src = ast.unparse(fn)
        self.assertRegex(src, r"deadline = .*enrich_minutes.* if nightly else None")
        guards = [c for c in ast.walk(fn) if isinstance(c, ast.Call)
                  and getattr(c.func, "id", None) == "RunGuard"]
        self.assertEqual(len(guards), 1)
        kw = {k.arg: k.value for k in guards[0].keywords}
        self.assertEqual(getattr(kw.get("deadline"), "id", None), "deadline")

    def test_the_nightly_run_repeats_batches_with_the_guards_clock(self):
        fn = self._fn("_run_enrichment")
        src = ast.unparse(fn)
        self.assertIn("run_batches(one_batch, guard.time_left)", src)
        self.assertIn("heartbeat=guard", src)
        # The single-batch shortcut must be taken ONLY for a manual run.
        shortcut = [n for n in ast.walk(fn) if isinstance(n, ast.If)
                    and any(isinstance(s, ast.Return)
                            and "one_batch()" in ast.unparse(s) for s in n.body)]
        self.assertEqual(len(shortcut), 1)
        self.assertEqual(ast.unparse(shortcut[0].test), "not nightly")

    def test_the_nightly_task_rechecks_its_switch_when_it_fires(self):
        fn = self._fn("run_nightly_enrichment")
        ifs = [n for n in fn.body if isinstance(n, ast.If)]
        self.assertTrue(ifs, "expected a switch check before running")
        self.assertIn("enrich_nightly", ast.unparse(ifs[0].test))
        # Movies or episodes (1.6.0): either one is enrichment to run.
        self.assertIn("enrichment_wanted(cfg)", ast.unparse(ifs[0].test))
        run_line = next(c.lineno for c in ast.walk(fn) if isinstance(c, ast.Call)
                        and getattr(c.func, "id", None) == "_run_enrichment")
        self.assertLess(ifs[0].lineno, run_line)

    def test_both_timers_are_removed_on_disable(self):
        src = ast.unparse(self._fn("remove_schedule"))
        self.assertIn("SWEEP_PERIODIC_NAME", src)
        self.assertIn("ENRICH_PERIODIC_NAME", src)

    def test_the_enrichment_timer_needs_enrichment_itself_on(self):
        src = ast.unparse(self._fn("ensure_schedule"))
        self.assertRegex(src, r"ENRICH_NIGHTLY_TASK_PATH,\s*cfg\['enrich_nightly'\] "
                              r"and enrichment_wanted\(cfg\)")

    def test_status_reports_a_nightly_run_and_how_it_ended(self):
        import plugin as plugin_mod
        out = plugin_mod._format_last_run({
            "state": "finished", "nightly": True,
            "finished_at": "2030-01-02T03:04:05+00:00",
            "result": {"lookup": {"fetched": 40, "got_essentials": 9},
                       "measure": {"probed": 12, "gained": 11},
                       "batches": 5, "ended": "time limit reached"}})
        self.assertIn("last nightly 01-02 03:04 UTC, 5 batches, "
                      "time limit reached: +9 lookup, +11 measured", out)
        self.assertEqual(len(out.splitlines()), 1)

    def test_status_shows_the_nights_estimate_only_when_there_is_one(self):
        import plugin as plugin_mod
        base = EnrichStatusMessageTests()._st()
        self.assertIn("| ~4 nights\n",
                      plugin_mod._format_enrich_status(dict(base, nights=4)))
        self.assertIn("| ~1 night\n",
                      plugin_mod._format_enrich_status(dict(base, nights=1)))
        for none in (None, 0):
            self.assertNotIn(" night",
                             plugin_mod._format_enrich_status(dict(base, nights=none)))

    def test_the_probe_pass_honors_the_skip_list(self):
        fn = self._fn("probe_movies_impl")
        self.assertIn("without_accounts(per_movie, set(skip_accounts or ()))",
                      ast.unparse(fn))


class DolbyVisionCheckTests(unittest.TestCase):
    """A provider that describes a copy never includes its Dolby Vision record,
    so 4K copies get a probe anyway -- and the record has to land where the
    ranking plugin actually reads it."""

    DOVI = [{"side_data_type": "DOVI configuration record", "dv_profile": 5,
             "dv_bl_signal_compatibility_id": 0}]

    def _described(self, w=3840, h=2160, mark=None, **video):
        props = {"detailed_info": {"video": dict({"width": w, "height": h}, **video),
                                   "audio": {"codec_name": "eac3"}}}
        own = {"enrich": {"at": NOW.isoformat(), "got": "full"}}
        if mark is not None:
            own["probe"] = mark
        props[patch.OWN_PROPS_KEY] = own
        return props

    # --- what counts as 4K: the same rule vod_preferences ranks by ---------
    def test_4k_threshold_matches_the_ranking_plugin(self):
        f = patch.is_4k_video
        self.assertTrue(f({"width": 3840, "height": 2160}))
        self.assertTrue(f({"width": 3840, "height": 1600}))   # scope crop
        self.assertTrue(f({"width": 3700, "height": 1540}))   # within 5%
        self.assertTrue(f({"width": 2880, "height": 2160}))   # 4:3 at 2160
        self.assertFalse(f({"width": 3600, "height": 1500}))  # outside 5%
        self.assertFalse(f({"width": 1920, "height": 1080}))

    def test_a_poster_is_never_4k_video(self):
        f = patch.is_4k_video
        self.assertFalse(f({"width": 2160, "height": 3840,
                            "disposition": {"attached_pic": 1}}))
        self.assertFalse(f({"width": 3840, "height": 2160, "codec_name": "mjpeg"}))

    def test_junk_is_not_4k(self):
        for junk in (None, "x", {}, {"width": "wide"}):
            self.assertFalse(patch.is_4k_video(junk))

    def test_dovi_detection(self):
        self.assertTrue(patch.has_dovi({"side_data_list": self.DOVI}))
        self.assertFalse(patch.has_dovi({"side_data_list": [
            {"side_data_type": "Mastering display metadata"}]}))
        self.assertFalse(patch.has_dovi({}))
        self.assertFalse(patch.has_dovi(None))

    # --- which described copies get a check --------------------------------
    def test_a_described_4k_copy_is_checked_once(self):
        now = NOW.isoformat()
        self.assertTrue(patch.decide_dv_check(self._described(), now)[0])
        old = (NOW - timedelta(days=90)).isoformat()
        for got in ("full", "none"):
            self.assertFalse(patch.decide_dv_check(
                self._described(mark={"at": old, "got": got}), now)[0], got)

    def test_a_failed_check_retries_after_the_window(self):
        now = NOW.isoformat()
        recent = (NOW - timedelta(days=1)).isoformat()
        old = (NOW - timedelta(days=30)).isoformat()
        self.assertFalse(patch.decide_dv_check(
            self._described(mark={"at": recent, "got": "error"}), now)[0])
        self.assertTrue(patch.decide_dv_check(
            self._described(mark={"at": old, "got": "error"}), now)[0])

    def test_non_4k_and_already_known_are_not_checked(self):
        now = NOW.isoformat()
        self.assertFalse(patch.decide_dv_check(self._described(1920, 1080), now)[0])
        self.assertFalse(patch.decide_dv_check(
            self._described(side_data_list=self.DOVI), now)[0])

    def test_undescribed_copies_belong_to_gap_filling_not_here(self):
        props = {"detailed_info": {},
                 patch.OWN_PROPS_KEY: {"enrich": {"at": NOW.isoformat(), "got": "partial"}}}
        self.assertFalse(patch.decide_dv_check(props, NOW.isoformat())[0])
        self.assertTrue(patch.decide_probe(props, NOW.isoformat())[0])

    def test_gap_filling_still_skips_described_copies(self):
        self.assertFalse(patch.decide_probe(self._described(), NOW.isoformat())[0])

    # --- where the record lands --------------------------------------------
    def test_the_record_joins_the_providers_video_block(self):
        props = self._described(w=3840, h=1600)
        props = patch.store_probe(props, {
            "video": {"width": 3840, "height": 1608, "side_data_list": self.DOVI},
            "audio": {"codec_name": "aac"}})
        video = props["detailed_info"]["video"]
        self.assertEqual(video["side_data_list"], self.DOVI)
        # every value the provider sent is untouched
        self.assertEqual(video["height"], 1600)
        self.assertEqual(props["detailed_info"]["audio"]["codec_name"], "eac3")

    def test_known_side_data_is_never_overwritten(self):
        mine = [{"side_data_type": "Mastering display metadata"}]
        props = self._described(side_data_list=mine)
        props = patch.store_probe(props, {"video": {"side_data_list": self.DOVI}})
        self.assertEqual(props["detailed_info"]["video"]["side_data_list"], mine)

    def test_nothing_is_added_when_the_probe_found_no_side_data(self):
        props = patch.store_probe(self._described(), {"video": {"width": 3840}})
        self.assertNotIn("side_data_list", props["detailed_info"]["video"])

    # --- ordering and wiring -------------------------------------------------
    def _fn(self, name):
        tree = ast.parse(open(patch.__file__, encoding="utf-8").read())
        return next(n for n in ast.walk(tree)
                    if isinstance(n, ast.FunctionDef) and n.name == name)

    def test_gaps_go_before_dv_checks_and_the_switch_is_honored(self):
        src = ast.unparse(self._fn("probe_movies_impl"))
        self.assertIn("per_movie = held_last(fill + dv,", src)
        # elif: a copy needing gap-filling is never ALSO queued as a DV check
        self.assertRegex(src, r"if decide_probe\(props, now_iso\)\[0\]:\s*target = fill\s*"
                              r"elif cfg\['probe_4k_dv'\] and decide_dv_check\(props, now_iso\)\[0\]:")

    def test_status_counts_dv_checks_by_the_runs_own_rule(self):
        src = ast.unparse(self._fn("enrich_status"))
        self.assertRegex(src, r"cfg\['probe_movies'\] and cfg\['probe_4k_dv'\] and "
                              r"decide_dv_check\(props, now_iso\)\[0\]")
        self.assertIn("slot['dv'] += 1", src)
        self.assertIn("estimate_nights(per_account, cfg, ahead=_episode_load(cfg))",
                      src)

    def test_status_text(self):
        import plugin as plugin_mod
        base = EnrichStatusMessageTests()._st()
        self.assertIn("measure 30 + 5 DV checks",
                      plugin_mod._format_enrich_status(dict(base, need_dv_check=5)))
        self.assertNotIn("DV checks",
                         plugin_mod._format_enrich_status(dict(base, need_dv_check=0)))
        out = plugin_mod._format_last_run({
            "state": "finished", "finished_at": "2030-01-02T03:04:05+00:00",
            "result": {"lookup": {"fetched": 1},
                       "measure": {"probed": 6, "gained": 4, "dv_checked": 2,
                                   "dv_found": 1, "dv_no_fallback": 1}}})
        self.assertIn("DV 1 (1 no-fallback)", out)
        quiet = plugin_mod._format_last_run({
            "state": "finished", "finished_at": "2030-01-02T03:04:05+00:00",
            "result": {"lookup": {"fetched": 1},
                       "measure": {"probed": 6, "gained": 6}}})
        self.assertNotIn("DV", quiet)

    def test_dv_is_counted_on_every_measurement(self):
        # A copy measured to fill its gaps reveals DV exactly as a 4K check
        # does; counting only the checks would hide the likeliest problems.
        st = {}
        patch.note_dv(st, {"video": {"side_data_list": self.DOVI}}, False)
        patch.note_dv(st, {"video": {"width": 3840}}, True)
        patch.note_dv(st, None, True)
        self.assertEqual(st, {"dv_checked": 2, "dv_found": 1, "dv_no_fallback": 1})

    def test_no_fallback_matches_the_ranking_plugins_rule(self):
        f = patch.is_dv_no_fallback
        rec = lambda **kw: {"side_data_list": [dict(
            {"side_data_type": "DOVI configuration record"}, **kw)]}
        self.assertTrue(f(rec(dv_profile=5, dv_bl_signal_compatibility_id=0)))
        self.assertTrue(f(rec(dv_profile=5)))                 # compat missing
        self.assertFalse(f(rec(dv_profile=8, dv_bl_signal_compatibility_id=1)))
        self.assertFalse(f(rec(dv_profile=8, dv_bl_signal_compatibility_id=4)))
        self.assertFalse(f({"side_data_list": [{"side_data_type": "Mastering display",
                                                "dv_bl_signal_compatibility_id": 0}]}))
        self.assertFalse(f(None))

    def test_the_probe_loop_tallies_every_measurement(self):
        fn = self._fn("_measure_chosen")
        loop = next(n for n in ast.walk(fn)
                    if isinstance(n, ast.For) and getattr(n.iter, "id", None) == "rels")
        self.assertIn("note_dv(stats, parsed, rel.id in dv_ids)", ast.unparse(loop))

    def test_nightly_totals_carry_dv_counts(self):
        res = {"lookup": {"fetched": 1},
               "measure": {"probed": 2, "dv_checked": 2, "dv_found": 1}}
        it = iter([res, res, {"lookup": {}, "measure": {}}])
        tot = patch.run_batches(lambda skip: next(it), lambda: True)
        self.assertEqual(tot["measure"]["dv_checked"], 4)
        self.assertEqual(tot["measure"]["dv_found"], 2)


class MergeWhatIfTests(unittest.TestCase):
    """The preview has to answer one question correctly: which synced titles
    would get a new Dispatcharr id. A title keeps its id while anything still
    holds its row up; it loses it only when every copy moves away."""

    def _d(self, mid, action=None, tier="poster", into=100, new=False, name="T"):
        return {"movie_id": mid, "name": name, "action": action or patch.INJECT,
                "tier": tier, "canonical_id": None if new else into,
                "creates_new_row": new}

    def test_merges_and_new_titles_are_counted_by_tier(self):
        s = patch.whatif_summary(
            [self._d(1), self._d(2, tier="detail"), self._d(3, tier="detail", new=True),
             self._d(4, action=patch.NO_MATCH, tier=None)],
            {1: 1, 2: 1, 3: 1})
        self.assertEqual((s["copies"], s["merge"], s["create"]), (4, 2, 1))
        self.assertEqual(s["by_tier"], {"poster": 1, "detail": 2})
        self.assertEqual(s["projected"][patch.NO_MATCH], 1)

    def test_a_title_dies_only_when_every_copy_leaves(self):
        s = patch.whatif_summary(
            [self._d(1), self._d(1),           # both of movie 1's copies move
             self._d(2)],                      # one of movie 2's three
            {1: 2, 2: 3})
        self.assertEqual((s["titles_emptied"], s["titles_keep_id"]), (1, 1))

    def test_copies_on_other_accounts_keep_the_title_alive(self):
        # The count is of ALL copies, any account -- an in-scope provider's
        # unmatched copy still holds the row up.
        s = patch.whatif_summary([self._d(1)], {1: 2})
        self.assertEqual(s["titles_emptied"], 0)

    def test_synced_titles_that_would_be_renumbered(self):
        wanted = {1, 2, 3, 100}
        s = patch.whatif_summary(
            [self._d(1, into=100, name="A"),   # synced, into a synced title
             self._d(2, into=200, name="B"),   # synced, into an unsynced one
             self._d(3, into=100),             # synced but keeps its id
             self._d(9, into=100)],            # not synced at all
            {1: 1, 2: 1, 3: 2, 9: 1}, wanted)
        self.assertEqual(s["wanted_renumbered"], 2)
        self.assertEqual(s["wanted_into_wanted"], 1)
        self.assertEqual(s["wanted_lose_copy"], 1)
        names = {e["name"]: e["into_synced_title"] for e in s["wanted_examples"]}
        self.assertEqual(names, {"A": True, "B": False})

    def test_a_newly_tagged_title_is_never_already_synced(self):
        s = patch.whatif_summary([self._d(1, new=True)], {1: 1}, {1})
        self.assertEqual((s["wanted_renumbered"], s["wanted_into_wanted"]), (1, 0))

    def test_no_wanted_set_means_no_wanted_counts_not_zero(self):
        # "0 synced titles affected" would be a reassuring lie.
        s = patch.whatif_summary([self._d(1)], {1: 1}, None)
        self.assertIsNone(s["wanted_renumbered"])

    def _fn(self, name):
        tree = ast.parse(open(patch.__file__, encoding="utf-8").read())
        return next(n for n in ast.walk(tree)
                    if isinstance(n, ast.FunctionDef) and n.name == name)

    def test_the_preview_uses_the_real_decision_with_merging_on(self):
        src = ast.unparse(self._fn("merge_whatif"))
        self.assertIn("sim = dict(cfg, dry_run=False)", src)
        self.assertRegex(src, r"decide_movie\(basic, name, sid, detail_map, canon, idx, sim\)")

    def test_the_preview_only_looks_at_accounts_not_yet_in_scope(self):
        self.assertIn(".exclude(name__in=scoped)", ast.unparse(self._fn("merge_whatif")))

    def test_the_preview_writes_nothing(self):
        src = ast.unparse(self._fn("merge_whatif"))
        for verb in (".save(", ".update(", ".delete(", "bulk_", ".create(",
                     "_append_log", "write_run_status"):
            self.assertNotIn(verb, src, verb)

    def test_popup_text(self):
        import plugin as plugin_mod
        s = patch.whatif_summary([self._d(1, into=100), self._d(2, tier="detail")],
                                 {1: 1, 2: 2}, {1, 100})
        s["not_looked_up"] = 7
        out = plugin_mod._format_whatif({"accounts": {"ProviderX": s}, "wanted": "ok"})
        self.assertIn("ProviderX: 2 id-less copies, 2 would merge (detail 1, poster 1)", out)
        self.assertIn("1 titles would get a new id, 1 of them synced "
                      "(1 into another synced title)", out)
        self.assertIn("7 not yet looked up", out)
        none = patch.whatif_summary([self._d(1)], {1: 1}, None)
        none["not_looked_up"] = 0
        out = plugin_mod._format_whatif({"accounts": {"P": none},
                                         "wanted": "no wanted set configured"})
        self.assertNotIn("synced (", out)
        self.assertIn("synced-title counts unavailable", out)
        self.assertIn("already in scope",
                      plugin_mod._format_whatif({"accounts": {}, "note":
                          "Every account is already in scope: x"}))


class ProviderDownTests(unittest.TestCase):
    """A provider that is not answering is one fact about the provider. Asking
    anyway sends a doomed request per copy and, worse, records a week-long
    retry against every one -- one outage night parks a provider's backlog."""

    class _Client:
        def __init__(self, fails):
            self.fails, self.calls = fails, 0

        def authenticate(self):
            self.calls += 1
            if self.calls <= self.fails:
                raise ConnectionError("no answer")

    def test_a_panel_that_answers(self):
        c = self._Client(0)
        self.assertEqual(patch.panel_answers(c), (True, None))
        self.assertEqual(c.calls, 1)

    def test_one_dropped_call_is_not_an_outage(self):
        self.assertTrue(patch.panel_answers(self._Client(1))[0])

    def test_a_panel_that_never_answers(self):
        c = self._Client(99)
        ok, why = patch.panel_answers(c)
        self.assertFalse(ok)
        self.assertIsInstance(why, ConnectionError)
        self.assertEqual(c.calls, patch.PREFLIGHT_ATTEMPTS)

    def test_unable_to_check_counts_as_answering(self):
        # Fails OPEN, the opposite of the busy check: wrongly skipping a
        # healthy provider costs it a night; a doomed lookup costs one request.
        self.assertTrue(patch._account_panel_answers(object()))

    def test_account_names(self):
        class A:
            def __init__(self, name): self.name = name

        class Rel:
            def __init__(self, aid, name):
                self.m3u_account_id, self.m3u_account = aid, A(name)

        groups = [(1, [Rel(1, "B"), Rel(2, "A")]), (2, [Rel(1, "B")])]
        self.assertEqual(patch.account_names(groups, {1, 2}), ["A", "B"])
        self.assertEqual(patch.account_names(groups, {2}), ["A"])

    # --- wiring --------------------------------------------------------------
    def _fn(self, name):
        tree = ast.parse(open(patch.__file__, encoding="utf-8").read())
        return next(n for n in ast.walk(tree)
                    if isinstance(n, ast.FunctionDef) and n.name == name)

    def _before_batch(self, fn_name):
        fn = self._fn(fn_name)
        lines = {}
        for c in ast.walk(fn):
            if isinstance(c, ast.Call):
                lines.setdefault(ast.unparse(c), c.lineno)
        down = lines.get("without_accounts(per_movie, down_ids)")
        take = next(v for k, v in lines.items() if k.startswith("take_whole_movies("))
        self.assertIsNotNone(down, "%s must leave down providers out" % fn_name)
        self.assertLess(down, take, "...BEFORE the batch is chosen")
        self.assertIn("down_ids = down_account_ids(per_movie)", ast.unparse(fn))

    def test_lookups_leave_down_providers_out_before_batching(self):
        self._before_batch("enrich_movies_impl")

    def test_measuring_leaves_down_providers_out_before_batching(self):
        self._before_batch("probe_movies_impl")

    def test_down_check_finds_exactly_the_providers_not_answering(self):
        class A:
            def __init__(self, aid): self.id = aid

        class Rel:
            def __init__(self, aid): self.m3u_account_id, self.m3u_account = aid, A(aid)

        saved = patch._account_panel_answers
        asked = []
        patch._account_panel_answers = lambda acc: asked.append(acc.id) or acc.id != 2
        try:
            got = patch.down_account_ids([(1, [Rel(1), Rel(2)]), (2, [Rel(2), Rel(3)])])
        finally:
            patch._account_panel_answers = saved
        self.assertEqual(got, {2})
        self.assertEqual(sorted(asked), [1, 2, 3])   # each provider asked once

    def test_the_lookup_breaker_trips_quickly(self):
        # A provider gets a few failures' benefit of the doubt, no more: every
        # failure past the threshold is a doomed request and a held record.
        self.assertEqual(patch.LOOKUP_BREAKER, patch.PROBE_BREAKER)
        self.assertTrue(1 < patch.LOOKUP_BREAKER <= 5)

    def test_lookups_honor_the_nights_skip_list(self):
        self.assertIn("without_accounts(per_movie, set(skip_accounts or ()))",
                      ast.unparse(self._fn("enrich_movies_impl")))

    def test_a_failed_lookup_is_held_not_stamped(self):
        fn = self._fn("enrich_movies_impl")
        handlers = [h for h in ast.walk(fn) if isinstance(h, ast.ExceptHandler)
                    and "get_vod_info" in ast.unparse(
                        next(t for t in ast.walk(fn) if isinstance(t, ast.Try)
                             and h in t.handlers))]
        self.assertEqual(len(handlers), 1)
        body = ast.unparse(ast.Module(body=handlers[0].body, type_ignores=[]))
        self.assertIn("deferred_errors.setdefault(name, []).append(rel)", body)
        self.assertNotIn("_stamp_own", body)
        self.assertIn("consecutive[name] >= LOOKUP_BREAKER", body)
        self.assertIn("continue", body)

    def test_held_failures_are_stamped_only_for_providers_still_answering(self):
        self.assertIn("errors_to_stamp(deferred_errors, stats['broken'])",
                      ast.unparse(self._fn("enrich_movies_impl")))

    def test_a_success_resets_the_breaker(self):
        self.assertIn("consecutive[name] = 0", ast.unparse(self._fn("enrich_movies_impl")))

    # --- the night ----------------------------------------------------------
    def test_lookups_get_the_skip_list(self):
        got = []
        patch.enrich_run_impl(False, lambda heartbeat=None, skip_accounts=None:
                              got.append(skip_accounts) or {}, None,
                              skip_accounts={5})
        self.assertEqual(got, [{5}])

    def test_a_provider_that_stopped_answering_lookups_is_skipped_all_night(self):
        calls = []
        results = iter([
            {"lookup": {"fetched": 2, "broken": ["P"], "broken_ids": [5]}},
            {"lookup": {"fetched": 2}},
            {"lookup": {}}])

        def batch(skip):
            calls.append(set(skip))
            return next(results)

        tot = patch.run_batches(batch, lambda: True)
        self.assertEqual(calls, [set(), {5}, {5}])
        self.assertEqual(tot["lookup"]["broken"], ["P"])

    def test_ending_on_a_down_provider_is_said(self):
        tot = patch.run_batches(lambda skip: {"lookup": {"down": ["P"]}}, lambda: True)
        self.assertIn("not answering", tot["ended"])
        self.assertEqual(tot["lookup"]["down"], ["P"])

    def test_status_names_down_and_stopped_providers(self):
        import plugin as plugin_mod
        out = plugin_mod._format_last_run({
            "state": "finished", "finished_at": "2030-01-02T03:04:05+00:00",
            "result": {"lookup": {"fetched": 3, "down": ["P1"], "broken": ["P2"]},
                       "measure": {"probed": 1, "down": ["P1", "P3"]}}})
        self.assertIn("not answering: P1, P3", out)
        self.assertIn("stopped looking up: P2", out)


class ParallelLaneTests(unittest.TestCase):
    """Measuring runs one lane per provider LOGIN. Each provider has its own
    connection limit, so lanes side by side cost no provider more than before;
    but two accounts on ONE login share its limit and must never overlap."""

    class _Acct:
        def __init__(self, aid, url, user):
            self.id, self.server_url, self.username = aid, url, user

    class _Rel:
        def __init__(self, rid, acct):
            self.id, self.m3u_account = rid, acct

    def test_accounts_on_one_login_share_a_lane(self):
        a = self._Acct(1, "http://Panel.example:8080/", "Me")
        b = self._Acct(2, "https://panel.example", "me")
        self.assertEqual(patch.provider_login(a), patch.provider_login(b))

    def test_different_logins_get_different_lanes(self):
        a = self._Acct(1, "http://panel.example", "me")
        self.assertNotEqual(patch.provider_login(a),
                            patch.provider_login(self._Acct(2, "http://panel.example", "you")))
        self.assertNotEqual(patch.provider_login(a),
                            patch.provider_login(self._Acct(3, "http://other.example", "me")))

    def test_an_unreadable_login_keeps_the_account_alone(self):
        a, b = self._Acct(1, "", ""), self._Acct(2, None, None)
        self.assertNotEqual(patch.provider_login(a), patch.provider_login(b))

    def test_lanes_keep_each_providers_order(self):
        p = self._Acct(1, "http://p.example", "u")
        q = self._Acct(2, "http://q.example", "u")
        rels = [self._Rel(i, acct) for i, acct in enumerate([p, q, p, q, p])]
        lanes = patch.group_by_login(rels)
        self.assertEqual([[r.id for r in v] for v in lanes.values()], [[0, 2, 4], [1, 3]])

    def test_lanes_really_run_side_by_side(self):
        # Each lane waits for the other at a barrier: run one after another,
        # the first would time out and the result would be missing.
        barrier = threading.Barrier(2, timeout=5)
        met = []

        def work(key, items):
            barrier.wait()
            met.append(key)

        patch.run_lanes({"a": [1], "b": [2]}, work, close_db=False)
        self.assertEqual(sorted(met), ["a", "b"])

    def test_a_failing_lane_does_not_stop_the_others(self):
        done = []

        def work(key, items):
            if key == "bad":
                raise RuntimeError("lane blew up")
            done.extend(items)

        # A thread's exception never reaches the others anyway; what the
        # wrapper must guarantee is that the failure is LOGGED (and the
        # thread's DB connection closed) rather than lost to stderr.
        with self.assertLogs(patch.logger, level="ERROR") as logs:
            patch.run_lanes({"bad": [0], "ok": [1, 2]}, work, close_db=False)
        self.assertEqual(done, [1, 2])
        self.assertTrue(any("probe lane 'bad' failed" in m for m in logs.output))

    def _fn(self, name):
        tree = ast.parse(open(patch.__file__, encoding="utf-8").read())
        return next(n for n in ast.walk(tree)
                    if isinstance(n, ast.FunctionDef) and n.name == name)

    def _lane_src(self):
        return ast.unparse(self._fn("probe_lane"))

    def test_a_failed_probe_is_held_not_stamped(self):
        # The probe-side twin of the lookup rule: a failure is only recorded
        # once we know it was the stream and not the whole provider.
        lane = self._fn("probe_lane")
        stamps = [n for n in ast.walk(lane) if isinstance(n, ast.If)
                  and "_stamp_own(props, probe=" in ast.unparse(n)
                  and isinstance(n.test, ast.Compare)]
        tests = {ast.unparse(n.test) for n in stamps}
        self.assertIn("outcome != 'error'", tests,
                      "the probe record must be written only for answered probes")
        errs = [n for n in ast.walk(lane) if isinstance(n, ast.If)
                and ast.unparse(n.test) == "outcome == 'error'"
                and "deferred_errors" in ast.unparse(n)]
        self.assertEqual(len(errs), 1)
        body = ast.unparse(ast.Module(body=errs[0].body, type_ignores=[]))
        self.assertIn("deferred_errors.setdefault(name, []).append(rel)", body)
        self.assertNotIn("_stamp_own", body)

    def test_the_probe_breaker_trips_and_is_recorded(self):
        lane = self._fn("probe_lane")
        trips = [n for n in ast.walk(lane) if isinstance(n, ast.If)
                 and ast.unparse(n.test) == "consecutive[name] >= PROBE_BREAKER"]
        self.assertEqual(len(trips), 1)
        body = ast.unparse(ast.Module(body=trips[0].body, type_ignores=[]))
        self.assertIn("stats['broken'].append(name)", body)
        self.assertIn("stats.setdefault('broken_ids', []).append(", body)
        self.assertTrue(1 < patch.PROBE_BREAKER <= 5)

    def test_one_lane_stopping_stops_them_all(self):
        # Every lane checks the shared stop flag before each probe, so a time
        # limit or lost lock seen by one lane halts the others promptly.
        loop = next(n for n in ast.walk(self._fn("probe_lane"))
                    if isinstance(n, ast.For))
        first_with = next(s for s in loop.body if isinstance(s, ast.With))
        self.assertIn("if stats.get('stopped'):\n    return",
                      ast.unparse(ast.Module(body=first_with.body, type_ignores=[])))

    def test_measuring_runs_in_login_lanes(self):
        self.assertIn("run_lanes(group_by_login(chosen), probe_lane)",
                      ast.unparse(self._fn("_measure_chosen")))
        # ...and both kinds of measuring go through it, each with its own store.
        self.assertIn("_measure_chosen(chosen, dv_ids, stats, store_probe, ",
                      ast.unparse(self._fn("probe_movies_impl")))

    def test_every_shared_counter_is_touched_under_the_lock(self):
        lane = self._fn("probe_lane")
        parents = {}
        for node in ast.walk(lane):
            for child in ast.iter_child_nodes(node):
                parents[child] = node

        def under_lock(node):
            while node in parents:
                node = parents[node]
                if isinstance(node, ast.With) and any(
                        ast.unparse(i.context_expr) == "lock" for i in node.items):
                    return True
            return False

        shared = ("stats", "slot", "consecutive", "deferred_errors", "per_account")
        writes = []
        for node in ast.walk(lane):
            if isinstance(node, (ast.AugAssign, ast.Assign)):
                targets = [node.target] if isinstance(node, ast.AugAssign) else node.targets
                if any(ast.unparse(t).startswith(shared) for t in targets):
                    writes.append(node)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                owner = ast.unparse(node.func.value)
                if owner.startswith(shared) and node.func.attr in (
                        "append", "setdefault", "update"):
                    writes.append(node)
                if ast.unparse(node.func) == "note_dv" or ast.unparse(node) .startswith("note_dv("):
                    writes.append(node)
            elif isinstance(node, ast.Call) and getattr(node.func, "id", None) == "note_dv":
                writes.append(node)
        self.assertTrue(writes)
        loose = [ast.unparse(w)[:60] for w in writes if not under_lock(w)]
        self.assertEqual(loose, [], "shared state touched outside the lock")


class LearnedLookupSkipTests(unittest.TestCase):
    """An account whose lookups have never returned video and audio, over a
    real sample, stops being looked up: its copies go straight to measuring.
    Learned from what each account returns, so it names no provider."""

    def _props(self, got):
        return {patch.OWN_PROPS_KEY: {"enrich": {"at": NOW.isoformat(), "got": got}}}

    def test_only_real_answers_are_counted(self):
        y = {}
        for got in ("full", "partial", "none", "error", "skipped"):
            patch.tally_lookup_yield(y, 1, self._props(got))
        patch.tally_lookup_yield(y, 1, {})               # never looked up
        self.assertEqual(y, {1: [3, 1]})

    def test_the_threshold(self):
        n = patch.LEARN_AFTER
        self.assertEqual(patch.non_describing({1: [n - 1, 0]}), set())
        self.assertEqual(patch.non_describing({1: [n, 0]}), {1})

    def test_describing_even_once_disqualifies(self):
        self.assertEqual(patch.non_describing({1: [10 ** 4, 1]}), set())

    def test_a_skipped_lookup_counts_as_done_and_sends_the_copy_to_measuring(self):
        props = self._props("skipped")
        self.assertFalse(patch.decide_enrich(props, NOW.isoformat())[0])
        self.assertTrue(patch.decide_probe(props, NOW.isoformat())[0])

    def test_marking_nothing_touches_nothing(self):
        self.assertEqual(patch.mark_lookup_skipped([], NOW.isoformat()), 0)

    def _fn(self, name):
        tree = ast.parse(open(patch.__file__, encoding="utf-8").read())
        return next(n for n in ast.walk(tree)
                    if isinstance(n, ast.FunctionDef) and n.name == name)

    def test_the_mark_is_a_skip_in_the_lookup_key(self):
        src = ast.unparse(self._fn("mark_lookup_skipped"))
        self.assertIn("_stamp_own(props, enrich={'at': now_iso, 'got': 'skipped'})", src)

    def test_every_candidate_is_counted_and_silent_accounts_leave_before_batching(self):
        fn = self._fn("enrich_movies_impl")
        src = ast.unparse(fn)
        # Counted BEFORE the fetch decision, so copies that need no lookup
        # still teach us about their account.
        self.assertRegex(src, r"tally_lookup_yield\(yields, rel\.m3u_account_id, props\)\s*"
                              r"should, _why = decide_enrich\(props, now_iso\)")
        lines = {ast.unparse(c): c.lineno for c in ast.walk(fn) if isinstance(c, ast.Call)}
        drop = lines["without_accounts(per_movie, silent)"]
        take = next(v for k, v in lines.items() if k.startswith("take_whole_movies("))
        self.assertLess(drop, take)
        self.assertIn("mark_lookup_skipped(marked, now_iso)", src)

    def test_status_moves_silent_lookups_to_measuring(self):
        src = ast.unparse(self._fn("enrich_status"))
        self.assertIn("slot['measure'] += slot['need']", src)
        self.assertIn("slot['need'] = 0", src)
        self.assertIn("silent = non_describing(yields)", src)

    def test_status_marks_silent_accounts(self):
        import plugin as plugin_mod
        st = EnrichStatusMessageTests()._st()
        st["per_account"]["Provider1"]["not_describing"] = True
        out = plugin_mod._format_enrich_status(st)
        self.assertIn("Provider1* 20/25", out)
        self.assertNotIn("*", plugin_mod._format_enrich_status(
            EnrichStatusMessageTests()._st()).split("left lookup/measure:")[-1])

    def test_last_run_reports_skipped_lookups(self):
        import plugin as plugin_mod
        out = plugin_mod._format_last_run({
            "state": "finished", "finished_at": "2030-01-02T03:04:05+00:00",
            "result": {"lookup": {"fetched": 0, "lookup_skipped": 400,
                                  "not_describing": ["P"]},
                       "measure": {"probed": 25, "gained": 25}}})
        self.assertIn("lookups now skipped: P", out)

    def test_nightly_totals_carry_skips(self):
        it = iter([{"lookup": {"fetched": 1, "lookup_skipped": 400,
                               "not_describing": ["P"]}},
                   {"lookup": {}}])
        tot = patch.run_batches(lambda skip: next(it), lambda: True)
        self.assertEqual(tot["lookup"]["lookup_skipped"], 400)
        self.assertEqual(tot["lookup"]["not_describing"], ["P"])


class ProbeFailureReasonTests(unittest.TestCase):
    """A failed measurement says WHY, so a breaker trip or a pile of errors can
    be explained -- and the reason never carries the URL, because an XC stream
    URL contains the account's username and password."""

    URL = "http://panel.example:8080/movie/someuser/secretpass/12345.mkv"

    def _why(self, msg, rc=1):
        return patch.ffprobe_failure_reason("%s: %s\n" % (self.URL, msg), rc)

    def test_common_failures_get_short_codes(self):
        cases = {
            "Server returned 403 Forbidden (access denied)": "http 403",
            "Server returned 404 Not Found": "http 404",
            "Server returned 5XX Server Error reply": "http 5xx",
            "HTTP error 429 Too Many Requests": "http 429",
            "Connection refused": "connection refused",
            "Connection reset by peer": "connection reset",
            "Connection timed out": "connection timed out",
            "Invalid data found when processing input": "invalid data",
            "Stream ends prematurely at 1234": "ended early",
            "End of file": "ended early",
            "Input/output error": "i/o error",
        }
        for msg, code in cases.items():
            self.assertEqual(self._why(msg), code, msg)

    def test_unknown_and_empty(self):
        self.assertEqual(self._why("something nobody has seen"), "other error")
        self.assertEqual(patch.ffprobe_failure_reason("", 255), "exit 255")
        self.assertEqual(patch.ffprobe_failure_reason("x", 1, timed_out=True), "timeout")

    def test_no_reason_ever_carries_the_url_or_credentials(self):
        for msg in ("Server returned 401 Unauthorized", "weird failure",
                    "Failed to resolve hostname panel.example", "Connection refused"):
            why = self._why(msg)
            for secret in ("secretpass", "someuser", "panel.example", "12345"):
                self.assertNotIn(secret, why, (msg, why))

    def _run(self, result=None, raises=None):
        from unittest import mock
        with mock.patch("subprocess.run", side_effect=raises, return_value=result):
            with self.assertLogs(patch.logger, level="WARNING") as logs:
                patch.logger.warning("sentinel")
                out = patch.run_ffprobe(self.URL, "UA")
        return out, "\n".join(logs.output)

    def test_a_timeout_is_reported_without_the_command(self):
        import subprocess
        out, logs = self._run(raises=subprocess.TimeoutExpired(
            cmd=["ffprobe", self.URL], timeout=30))
        self.assertEqual(out, (1, None, "timeout"))
        self.assertNotIn("secretpass", logs)

    def test_a_failure_gets_its_reason(self):
        import subprocess
        done = subprocess.CompletedProcess(
            args=[], returncode=1, stdout=b"",
            stderr=("%s: Server returned 403 Forbidden" % self.URL).encode())
        out, logs = self._run(result=done)
        self.assertEqual(out, (1, None, "http 403"))
        self.assertNotIn("secretpass", logs)

    def test_a_success_has_no_reason(self):
        import subprocess
        done = subprocess.CompletedProcess(
            args=[], returncode=0, stderr=b"",
            stdout=b'{"streams": [{"codec_type": "video", "width": 1920}]}')
        rc, parsed, why = self._run(result=done)[0]
        self.assertEqual((rc, why), (0, None))
        self.assertEqual(parsed["video"]["width"], 1920)

    def test_a_crash_is_reported_without_its_text(self):
        out, logs = self._run(raises=OSError("cannot run " + self.URL))
        self.assertEqual(out, (1, None, "could not run"))
        self.assertNotIn("secretpass", logs)

    # --- wiring --------------------------------------------------------------
    def _lane(self):
        tree = ast.parse(open(patch.__file__, encoding="utf-8").read())
        return ast.unparse(next(n for n in ast.walk(tree)
                                if isinstance(n, ast.FunctionDef) and n.name == "probe_lane"))

    def test_the_lane_keeps_and_reports_the_reason(self):
        src = self._lane()
        self.assertIn("rc, parsed, why = run_ffprobe(url, ua)", src)
        self.assertIn("held_why[rel.id] = why", src)
        self.assertIn("stats.setdefault('broken_why', {})[name] = why", src)

    def test_which_failures_are_about_the_stream(self):
        for why in ("http 400", "http 404", "http 410"):
            self.assertTrue(patch.is_stream_level(why), why)
        # 401/403 usually mean the ACCOUNT; the rest can be the provider.
        for why in ("http 401", "http 403", "http 5xx", "http 500", "connection refused",
                    "connection reset", "connection timed out", "timeout", "dns failure",
                    "ended early", "truncated read", "invalid data", "other error", None):
            self.assertFalse(patch.is_stream_level(why), why)

    def test_a_bad_stream_never_trips_the_breaker_and_is_recorded_at_once(self):
        # Regression: three bad streams next to each other tripped the breaker,
        # which recorded nothing, so they stayed at the head of the queue and
        # stopped the provider's measuring at the same place every run.
        tree = ast.parse(open(patch.__file__, encoding="utf-8").read())
        lane = next(n for n in ast.walk(tree)
                    if isinstance(n, ast.FunctionDef) and n.name == "probe_lane")
        src = ast.unparse(lane)
        # Blamed on the stream when the provider says so now, OR said so last
        # time and the copy failed again (1.5.11).
        self.assertIn("bad_mark = bad_stream_mark(prior, now_iso, why) if outcome == "
                      "'error' and blames_stream(why, prior) else None", src)
        self.assertLess(src.index("prior = own_mark(rel, 'probe')"),
                        src.index("run_ffprobe(url, ua)"))
        branch = [n for n in ast.walk(lane) if isinstance(n, ast.If)
                  and ast.unparse(n.test) == "bad_mark is not None"]
        self.assertEqual(len(branch), 2, "one to count it, one to record it")
        counted, recorded = sorted(branch, key=lambda n: n.lineno)
        body = ast.unparse(ast.Module(body=counted.body, type_ignores=[]))
        self.assertNotIn("consecutive", body)
        self.assertNotIn("deferred_errors", body)
        # ... and the provider branch is the ELSE of it, so the two never overlap.
        self.assertTrue(counted.orelse and isinstance(counted.orelse[0], ast.If))
        self.assertIn("consecutive[name] = consecutive.get(name, 0) + 1",
                      ast.unparse(counted.orelse[0]))
        rec = ast.unparse(ast.Module(body=recorded.body, type_ignores=[]))
        self.assertIn("_stamp_own(props, probe=bad_mark)", rec)
        self.assertIn("rel.save(update_fields=['custom_properties'])", rec)

    def test_a_bad_stream_waits_out_the_normal_retry(self):
        old = (NOW - timedelta(days=1)).isoformat()
        props = {patch.OWN_PROPS_KEY: {"enrich": {"at": old, "got": "partial"},
                                       "probe": {"at": old, "got": "error", "why": "http 400"}}}
        self.assertFalse(patch.decide_probe(props, NOW.isoformat())[0])

    def test_a_cut_short_read_is_labeled(self):
        # ffprobe can exit cleanly having seen a video stream with no size --
        # classify_probe calls that an error; without a label it would be
        # recorded with no reason at all.
        tree = ast.parse(open(patch.__file__, encoding="utf-8").read())
        lane = next(n for n in ast.walk(tree)
                    if isinstance(n, ast.FunctionDef) and n.name == "probe_lane")
        labels = [n for n in ast.walk(lane) if isinstance(n, ast.If)
                  and "outcome == 'error'" in ast.unparse(n.test)
                  and "not why" in ast.unparse(n.test)]
        self.assertEqual(len(labels), 1)
        self.assertEqual(ast.unparse(ast.Module(body=labels[0].body, type_ignores=[])),
                         "why = 'truncated read'")

    def test_the_stored_error_carries_its_reason(self):
        tree = ast.parse(open(patch.__file__, encoding="utf-8").read())
        src = ast.unparse(next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
                               and n.name == "_measure_chosen"))
        self.assertIn("'why': held_why.get(rel.id)", src)

    def test_status_names_the_reason(self):
        import plugin as plugin_mod
        out = plugin_mod._format_last_run({
            "state": "finished", "finished_at": "2030-01-02T03:04:05+00:00",
            "result": {"lookup": {"got_essentials": 1},
                       "measure": {"gained": 5, "errors": 4,
                                   "why": {"http 404": 3, "connection refused": 1},
                                   "broken": ["P"], "broken_why": {"P": "connection refused"}}}})
        self.assertIn("4 errors, mostly http 404", out)
        self.assertIn("stopped measuring: P (connection refused)", out)

    def test_nightly_totals_add_up_reasons(self):
        it = iter([{"lookup": {"fetched": 1}, "measure": {"probed": 1, "errors": 2,
                                                          "why": {"http 404": 2}}},
                   {"lookup": {"fetched": 1}, "measure": {"probed": 1, "errors": 1,
                                                          "why": {"http 404": 1},
                                                          "broken_why": {"P": "http 404"}}},
                   {"lookup": {}, "measure": {}}])
        tot = patch.run_batches(lambda skip: next(it), lambda: True)
        self.assertEqual(tot["measure"]["why"], {"http 404": 3})
        self.assertEqual(tot["measure"]["broken_why"], {"P": "http 404"})


class HeldAfterTripTests(unittest.TestCase):
    """A failure a tripped breaker discarded must not leave its copy at the
    front of the queue. Regression: a few copies that always timed out sat at
    the front of one provider's queue, tripped the breaker at the start of
    every run, and stopped that provider's measuring for good."""

    class _Copy:
        def __init__(self, rid):
            self.id = rid
            self.movie_id = rid
            self.m3u_account_id = 1
            self.custom_properties = {}

    def _mark(self, c):
        return patch.own_mark(c, "probe")

    def _run(self, copies, bad, limit, now):
        """One measuring run, built from the plugin's own queue and breaker
        pieces: due copies in order, held ones last, stop after PROBE_BREAKER
        failures in a row, then stamp errors or holds. -> copies measured."""
        due = [c for c in copies
               if patch._probe_mark_decision(self._mark(c), now, 7)[0]]
        groups = patch.held_last([(c.movie_id, [c]) for c in due],
                                 lambda r: patch.is_held(self._mark(r)))
        chosen = patch.take_whole_movies(groups, limit, allow_oversized=False)
        consecutive, deferred, broken, measured = 0, {"P": []}, [], 0
        for c in chosen:
            if c.id in bad:
                consecutive += 1
                deferred["P"].append(c)
                if consecutive >= patch.PROBE_BREAKER:
                    broken = ["P"]
                    break
                continue
            consecutive = 0
            patch._stamp_own(c.custom_properties, probe={"at": now, "got": "full"})
            measured += 1
        for c in patch.errors_to_stamp(deferred, broken):
            patch._stamp_own(c.custom_properties, probe={"at": now, "got": "error"})
        for c in patch.held_after_trip(deferred, broken):
            patch._stamp_own(c.custom_properties,
                             probe=patch.held_mark(self._mark(c), now, "timeout"))
        return measured

    def test_failing_copies_at_the_front_no_longer_stall_the_queue(self):
        copies = [self._Copy(i) for i in range(1, 11)]
        bad = {1, 2, 3}
        now = NOW.isoformat()
        per_run = [self._run(copies, bad, 5, now) for _ in range(6)]
        self.assertEqual(per_run[0], 0)          # trips on the three, as before
        self.assertGreater(per_run[1], 0)        # ...but the next run moves on
        good = [c for c in copies if c.id not in bad]
        self.assertTrue(all(self._mark(c)["got"] == "full" for c in good))
        # The bad three end as ordinary errors, out of the queue for the window.
        for c in copies:
            if c.id in bad:
                self.assertEqual(self._mark(c)["got"], "error")
                self.assertEqual(self._mark(c)["holds"], patch.HOLD_LIMIT)
                self.assertFalse(patch._probe_mark_decision(self._mark(c), now, 7)[0])
        self.assertEqual(per_run[-1], 0)         # and then nothing is left to do

    def test_after_an_outage_held_copies_are_retried_at_once(self):
        copies = [self._Copy(i) for i in range(1, 4)]
        now = NOW.isoformat()
        self.assertEqual(self._run(copies, {1, 2, 3}, 5, now), 0)   # provider down
        self.assertTrue(all(patch.is_held(self._mark(c)) for c in copies))
        self.assertEqual(self._run(copies, set(), 5, now), 3)       # back up: no wait
        self.assertTrue(all(self._mark(c)["got"] == "full" for c in copies))

    def test_hold_counts_up_then_becomes_an_error(self):
        now = NOW.isoformat()
        m1 = patch.held_mark(None, now, "timeout")
        self.assertEqual((m1["got"], m1["holds"], m1["why"]), ("held", 1, "timeout"))
        m2 = patch.held_mark(m1, now)
        self.assertEqual((m2["got"], m2["holds"]), ("held", 2))
        self.assertNotIn("why", m2)
        m3 = patch.held_mark(m2, now, "http 5xx")
        self.assertEqual((m3["got"], m3["holds"], m3["why"]),
                         ("error", patch.HOLD_LIMIT, "http 5xx"))

    def test_only_consecutive_holds_count(self):
        now = NOW.isoformat()
        for prev in (None, {"at": now, "got": "error", "holds": 2},
                     {"at": now, "got": "full"}, {"got": "held", "holds": "junk"}):
            self.assertEqual(patch.held_mark(prev, now)["holds"], 1, prev)

    def test_a_held_copy_is_due_without_waiting(self):
        now = NOW.isoformat()
        held = {"at": now, "got": "held", "holds": 1}
        self.assertTrue(patch._probe_mark_decision(held, now, 7)[0])
        enrich = {patch.OWN_PROPS_KEY: {"enrich": held}, "detailed_info": {}}
        self.assertTrue(patch.decide_enrich(enrich, now)[0])
        probe = {patch.OWN_PROPS_KEY: {"enrich": {"at": now, "got": "none"},
                                       "probe": held}, "detailed_info": {}}
        self.assertTrue(patch.decide_probe(probe, now)[0])

    def test_held_go_last_and_keep_their_order(self):
        H = {"h1", "h2"}
        groups = [(1, ["a", "h1"]), (2, ["h2"]), (3, ["b"])]
        self.assertEqual(patch.held_last(groups, lambda r: r in H),
                         [(1, ["a"]), (3, ["b"]), (1, ["h1"]), (2, ["h2"])])
        self.assertEqual(patch.held_last(groups, lambda r: False), groups)

    def test_trip_splits_failures_into_errors_and_holds(self):
        deferred = {"good": ["r1"], "down": ["r2", "r3"]}
        self.assertEqual(patch.held_after_trip(deferred, ["down"]), ["r2", "r3"])
        self.assertEqual(patch.errors_to_stamp(deferred, ["down"]), ["r1"])
        self.assertEqual(patch.held_after_trip(deferred, []), [])

    # --- call sites: the policy lives where the queue is built --------------
    def _src(self, name):
        tree = ast.parse(open(patch.__file__, encoding="utf-8").read())
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == name:
                return ast.unparse(node)
        self.fail("%s not found" % name)

    def test_measuring_puts_held_last_before_choosing_the_batch(self):
        src = self._src("probe_movies_impl")
        call = "held_last(fill + dv, lambda r: is_held(own_mark(r, 'probe')))"
        self.assertIn(call, src)
        self.assertLess(src.index(call), src.index("take_whole_movies("))
        shared = self._src("_measure_chosen")
        self.assertIn("held_after_trip(deferred_errors, stats['broken'])", shared)
        self.assertIn("_stamp_own(props, probe=held_mark(own_mark(rel, 'probe'), now_iso, "
                      "held_why.get(rel.id), strike=True))", shared)

    def test_lookups_put_held_last_before_choosing_the_batch(self):
        src = self._src("enrich_movies_impl")
        call = "held_last(per_movie, lambda r: is_held(own_mark(r, 'enrich')))"
        self.assertIn(call, src)
        self.assertLess(src.index(call), src.index("take_whole_movies("))
        self.assertIn("held_after_trip(deferred_errors, stats['broken'])", src)
        self.assertIn("_stamp_own(props, enrich=held_mark(own_mark(rel, 'enrich'), now_iso))",
                      src)

    def test_nightly_totals_and_status_report_holds(self):
        self.assertIn("held", patch._LOOKUP_SUMS)
        self.assertIn("held", patch._MEASURE_SUMS)
        import plugin as plugin_mod
        out = plugin_mod._format_last_run({
            "state": "finished", "finished_at": "2030-01-02T03:04:05+00:00",
            "result": {"lookup": {"held": 1},
                       "measure": {"probed": 0, "errors": 3, "held": 3,
                                   "broken": ["P"], "broken_why": {"P": "timeout"}}}})
        self.assertIn("4 held for later", out)


class DeadStreamTests(unittest.TestCase):
    """Once a bad stream, treated as a bad stream. Regression: many copies a
    provider still listed but could not serve answered 400, then 5xx
    on their weekly retry; the 5xx counted toward the breaker, so every run
    stopped that provider after a handful and new copies waited for weeks."""

    OLD = (NOW - timedelta(days=8)).isoformat()

    def _bad(self, why="http 400", **extra):
        return dict({"at": self.OLD, "got": "error", "why": why}, **extra)

    def test_a_bad_stream_answer_is_remembered(self):
        self.assertTrue(patch.was_bad_stream(self._bad()))              # pre-1.5.11 mark
        self.assertTrue(patch.was_bad_stream(self._bad("http 5xx", bad_stream=True)))
        for mark in (self._bad("http 5xx"), self._bad("timeout"),
                     {"at": self.OLD, "got": "held", "holds": 1},
                     {"at": self.OLD, "got": "full"}, None):
            self.assertFalse(patch.was_bad_stream(mark), mark)

    def test_a_repeat_failure_is_blamed_on_the_stream(self):
        self.assertTrue(patch.blames_stream("http 5xx", self._bad()))
        self.assertTrue(patch.blames_stream("timeout", self._bad()))
        self.assertTrue(patch.blames_stream("http 404", None))
        # No such history: judged as before, so an outage still counts.
        for prev in (None, {"at": self.OLD, "got": "full"}, self._bad("timeout"),
                     {"at": self.OLD, "got": "held", "holds": 2}):
            self.assertFalse(patch.blames_stream("http 5xx", prev), prev)

    def test_strikes_count_up_and_keep_the_chain(self):
        now = NOW.isoformat()
        m1 = patch.bad_stream_mark(None, now, "http 400")
        self.assertEqual((m1["strikes"], m1["bad_stream"]), (1, True))
        self.assertFalse(patch.is_dead(m1))
        m2 = patch.bad_stream_mark(self._bad(), now, "http 5xx")   # legacy 400 -> 5xx
        self.assertEqual((m2["strikes"], m2["why"]), (2, "http 5xx"))
        self.assertTrue(patch.is_dead(m2))
        # The 5xx mark must still read as a bad stream, or the chain breaks.
        self.assertTrue(patch.was_bad_stream(m2))
        self.assertEqual(patch.bad_stream_mark(m2, now, "timeout")["strikes"], 3)
        self.assertEqual(patch.bad_stream_mark(self._bad(strikes="x"), now, "x")["strikes"], 2)

    def test_dead_copies_wait_a_month_others_a_week(self):
        now = NOW.isoformat()
        ten = (NOW - timedelta(days=10)).isoformat()
        month = (NOW - timedelta(days=patch.DEAD_RETRY_DAYS + 1)).isoformat()
        dead = {"at": ten, "got": "error", "why": "http 5xx", "bad_stream": True,
                "strikes": patch.DEAD_STRIKES}
        self.assertFalse(patch._probe_mark_decision(dead, now, 7)[0])
        self.assertTrue(patch._probe_mark_decision(dict(dead, at=month), now, 7)[0])
        once = dict(dead, strikes=1)
        self.assertTrue(patch._probe_mark_decision(once, now, 7)[0])
        self.assertGreater(patch.DEAD_RETRY_DAYS, patch.PROBE_ERROR_RETRY_DAYS)

    # --- a run, built from the plugin's own pieces --------------------------
    class _Copy:
        def __init__(self, rid, mark=None):
            self.id = self.movie_id = rid
            self.m3u_account_id = 1
            self.custom_properties = {}
            if mark is not None:
                patch._stamp_own(self.custom_properties, probe=mark)

    def _run(self, copies, fails, now):
        """Mirror of the measuring lane's decisions. `fails`: id -> reason.
        -> (measured, breaker tripped)."""
        due = [c for c in copies
               if patch._probe_mark_decision(patch.own_mark(c, "probe"), now, 7)[0]]
        consecutive, measured = 0, 0
        for c in due:
            prior, why = patch.own_mark(c, "probe"), fails.get(c.id)
            if why is None:
                consecutive = 0
                patch._stamp_own(c.custom_properties, probe={"at": now, "got": "full"})
                measured += 1
            elif patch.blames_stream(why, prior):
                patch._stamp_own(c.custom_properties,
                                 probe=patch.bad_stream_mark(prior, now, why))
            else:
                consecutive += 1
                if consecutive >= patch.PROBE_BREAKER:
                    return measured, True
        return measured, False

    def test_a_copy_held_to_the_limit_is_a_first_strike(self):
        # A stream that hangs while its provider serves everything else: held
        # run after run, then one more failure makes it dead (seen live: a copy
        # that timed out on every attempt and does not play).
        now = NOW.isoformat()
        m = None
        for _ in range(patch.HOLD_LIMIT):
            m = patch.held_mark(m, now, "timeout", strike=True)
        self.assertEqual((m["got"], m["strikes"]), ("error", 1))
        self.assertTrue(patch.was_bad_stream(m))
        self.assertFalse(patch.is_dead(m))
        self.assertTrue(patch.blames_stream("timeout", m))
        self.assertTrue(patch.is_dead(patch.bad_stream_mark(m, now, "timeout")))

    def test_holds_short_of_the_limit_strike_nothing(self):
        now = NOW.isoformat()
        m = patch.held_mark(None, now, "timeout", strike=True)
        self.assertNotIn("strikes", m)
        self.assertFalse(patch.blames_stream("timeout", m))

    def test_lookups_never_strike(self):
        now = NOW.isoformat()
        m = None
        for _ in range(patch.HOLD_LIMIT):
            m = patch.held_mark(m, now)
        self.assertEqual(m["got"], "error")
        self.assertNotIn("bad_stream", m)
        self.assertNotIn("strikes", m)
        src = self._src("enrich_movies_impl")
        self.assertNotIn("strike=True", src)

    def test_dead_copies_at_the_front_no_longer_trip_the_breaker(self):
        now = NOW.isoformat()
        dead = [self._Copy(i, self._bad()) for i in range(1, 11)]   # 400 last week
        fresh = [self._Copy(i) for i in range(11, 16)]
        measured, tripped = self._run(dead + fresh, {i: "http 5xx" for i in range(1, 11)}, now)
        self.assertFalse(tripped)
        self.assertEqual(measured, 5)                  # the new copies got through
        self.assertTrue(all(patch.is_dead(patch.own_mark(c, "probe")) for c in dead))
        # ...and next week they are not even tried.
        week = (NOW + timedelta(days=8)).isoformat()
        self.assertEqual(self._run(dead, {}, week), (0, False))
        self.assertTrue(all(patch.is_dead(patch.own_mark(c, "probe")) for c in dead))

    def test_an_outage_still_trips_the_breaker(self):
        now = NOW.isoformat()
        copies = [self._Copy(i) for i in range(1, 6)]                # no history
        self.assertEqual(self._run(copies, {i: "http 5xx" for i in range(1, 6)}, now),
                         (0, True))

    # --- call sites ----------------------------------------------------------
    def _src(self, name):
        tree = ast.parse(open(patch.__file__, encoding="utf-8").read())
        return ast.unparse(next(n for n in ast.walk(tree)
                                if isinstance(n, ast.FunctionDef) and n.name == name))

    def test_status_counts_dead_copies_apart_from_the_backlog(self):
        self.assertIn("elif is_dead(own_mark(rel, 'probe')):", self._src("enrich_status"))
        self.assertIn("dead", patch._MEASURE_SUMS)
        lane = self._src("probe_lane")
        self.assertIn("if is_dead(bad_mark):", lane)

    def test_status_shows_a_dead_column_only_when_there_are_dead(self):
        import plugin as plugin_mod
        st = EnrichStatusMessageTests()._st(2)
        self.assertNotIn("/dead", plugin_mod._format_enrich_status(st))
        st["per_account"]["Provider1"]["dead"] = 7
        out = plugin_mod._format_enrich_status(st)
        self.assertIn("left lookup/measure/dead:", out)
        self.assertIn("Provider0 20/25/0", out)
        self.assertIn("Provider1 20/25/7", out)


class ManifestParityTests(unittest.TestCase):
    """plugin.json and the Plugin class both declare the UI, so they must agree.

    Editing one and forgetting the other is the easiest mistake to make here, and
    it is invisible until Dispatcharr renders whichever it happens to read.
    """

    @classmethod
    def setUpClass(cls):
        import json
        import logging
        import os
        # Importing plugin.py runs install(), which cannot find Django here.
        # That is handled and logged; silence it so test output stays readable.
        logging.getLogger("plugins.dispatcharr_vod_merge").setLevel(logging.CRITICAL)
        import plugin
        cls.cls = plugin.Plugin
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, "plugin.json"), encoding="utf-8") as fh:
            cls.man = json.load(fh)

    def test_top_level_matches(self):
        for key in ("name", "version", "description", "author", "help_url"):
            if key in self.man or hasattr(self.cls, key):
                self.assertEqual(self.man.get(key), getattr(self.cls, key, None), key)

    def test_fields_match(self):
        jf = {f["id"]: f for f in self.man["fields"]}
        pf = {f["id"]: f for f in self.cls.fields}
        self.assertEqual(sorted(jf), sorted(pf))
        for fid in jf:
            self.assertEqual(jf[fid], pf[fid], "field %s" % fid)

    def test_field_ORDER_matches(self):
        # Order is what the UI renders, so it is part of the contract -- and
        # test_fields_match compares by id, which would not notice a reshuffle.
        self.assertEqual([f["id"] for f in self.man["fields"]],
                         [f["id"] for f in self.cls.fields])

    def test_status_fits_the_popup(self):
        import plugin as plugin_mod
        d = {"active": True, "pid": 440, "dry_run": False,
             "merge_series": True, "series_accounts": ["AccountA"],
             "merge_movies": True, "movie_accounts": ["AccountA", "AccountB"],
             "guards": [("merges", True, True), ("detail", True, True),
                        ("prune", True, True), ("episode carry", True, True)],
             "approvals": 2, "denylist": 0, "logged": 1234,
             "details_hour": None, "enrich_hour": 3,
             "enrich_kinds": ["movies", "episodes"], "queue": None}
        msg = plugin_mod._format_status(d)
        self.assertLessEqual(len(msg), 300, msg)
        self.assertEqual(len(msg.splitlines()), 5)
        self.assertIn("series: on, AccountA | movies: on, AccountA, AccountB", msg)
        self.assertIn("nightly: details off, enrichment 03:00 (movies + episodes)",
                      msg)
        self.assertNotIn("DRY RUN", msg)
        bad = dict(d, dry_run=True, active=False, merge_series=False,
                   movie_accounts=[], queue="custom",
                   guards=[("merges", True, False), ("prune", False, True)],
                   details_hour=4, enrich_hour=None)
        msg = plugin_mod._format_status(bad)
        self.assertTrue(msg.startswith("DRY RUN -- NOT ACTIVE in pid 440"))
        self.assertIn("series: off | movies: on, all accounts", msg)
        self.assertIn("guards: merges NOT INSTALLED, prune OFF", msg)
        self.assertIn("nightly: details 04:00, enrichment off, queue 'custom'", msg)

    def test_action_order(self):
        # Movies before series, and the two enrichment status buttons side by
        # side above the button that starts a run.
        ids = [a["id"] for a in self.cls.actions]
        self.assertLess(ids.index("movie_status"), ids.index("preview"))
        i = ids.index("enrich_status")
        self.assertEqual(ids[i:i + 3], ["enrich_status", "episode_status", "enrich_now"])

    def test_episode_settings_block(self):
        ids = [f["id"] for f in self.cls.fields]
        by_id = {f["id"]: f for f in self.cls.fields}
        i = ids.index("enrich_episodes")
        self.assertEqual(ids[i - 1], "wanted_set_path")
        self.assertEqual(ids[i:i + 4], ["enrich_episodes", "episode_mode",
                                        "episode_ahead", "episode_played_days"])
        self.assertEqual(by_id["enrich_episodes"]["type"], "boolean")
        self.assertIs(by_id["enrich_episodes"]["default"], False)
        # The switch is the off position; the scope has none.
        self.assertEqual([o["value"] for o in by_id["episode_mode"]["options"]],
                         ["tailored", "watchlist"])
        self.assertEqual(by_id["episode_mode"]["default"], "tailored")
        self.assertNotIn("episode_include_soon", ids)

    def test_each_kind_has_its_own_switch_and_its_own_scope(self):
        # Series and movies must stay symmetrical: a toggle and an account
        # allowlist each. An asymmetry here is what prompted the settings
        # rework, so pin it.
        ids = [f["id"] for f in self.cls.fields]
        for fid in ("merge_series", "merge_movies",
                    "allowed_accounts", "movie_accounts"):
            self.assertIn(fid, ids)
        by_id = {f["id"]: f for f in self.cls.fields}
        self.assertEqual(by_id["merge_series"]["type"], "boolean")
        self.assertEqual(by_id["merge_movies"]["type"], "boolean")
        # Each toggle sits above the scope it governs.
        self.assertLess(ids.index("merge_series"), ids.index("allowed_accounts"))
        self.assertLess(ids.index("merge_movies"), ids.index("movie_accounts"))

    def test_defaults_are_the_deliberate_asymmetry(self):
        # Series ON, movies OFF -- so neither an upgrade nor a fresh install
        # changes behavior on its own. Documented in patch.py; asserted here so
        # a "tidy up the defaults" edit has to be deliberate.
        self.assertIs(patch.DEFAULT_MERGE_SERIES, True)
        self.assertIs(patch.DEFAULT_MERGE_MOVIES, False)
        by_id = {f["id"]: f for f in self.cls.fields}
        self.assertIs(by_id["merge_series"]["default"], True)
        self.assertIs(by_id["merge_movies"]["default"], False)
        self.assertIs(by_id["dry_run"]["default"], True)

    def test_the_two_protective_settings_default_on(self):
        # Both fix upstream data loss rather than changing this plugin's
        # behavior, so an install that ignores them is still protected. And
        # neither may be gated by dry_run -- that would make dry run permit
        # the loss it exists to avoid.
        self.assertIs(patch.DEFAULT_PROTECT_MERGES, True)
        self.assertIs(patch.DEFAULT_PRESERVE_DETAIL, True)
        by_id = {f["id"]: f for f in self.cls.fields}
        self.assertIs(by_id["protect_merges"]["default"], True)
        self.assertIs(by_id["preserve_detail"]["default"], True)

    def test_actions_match(self):
        ja = {a["id"]: a for a in self.man["actions"]}
        pa = {a["id"]: a for a in self.cls.actions}
        self.assertEqual(sorted(ja), sorted(pa))
        for aid in ja:
            self.assertEqual(ja[aid], pa[aid], "action %s" % aid)

    def test_every_action_is_handled(self):
        import inspect
        src = inspect.getsource(self.cls.run)
        for a in self.man["actions"]:
            self.assertIn('"%s"' % a["id"], src, "action %s has no branch in run()" % a["id"])

    def test_variant_default_regex_compiles(self):
        # The manifest carries a JSON-escaped copy of the pattern; a bad escape
        # would only surface at runtime.
        for f in self.man["fields"]:
            if f["id"] == "variant_pattern":
                re.compile(f["default"], re.I)
                self.assertEqual(f["default"], patch.DEFAULT_VARIANT_PATTERN)


# --------------------------------------------------------------------------- #
# Dispatcharr 0.33.0: per-language identity
# --------------------------------------------------------------------------- #
# No Django on a laptop, so the DB-facing pieces run against tiny stand-ins:
# rows are flat dicts, and a lookup through a relation ("movie__language") is
# just a key on the row.

import contextlib
import sys
import types


def _match(row, key, want):
    if key.endswith("__in"):
        return row.get(key[:-4]) in want
    return row.get(key) == want


class _FakeQS:
    def __init__(self, rows, shape=None, flat=False):
        self.rows, self.shape, self.flat = list(rows), shape, flat

    def filter(self, **kw):
        return _FakeQS([r for r in self.rows
                        if all(_match(r, k, v) for k, v in kw.items())])

    def exclude(self, **kw):
        return _FakeQS([r for r in self.rows
                        if not all(_match(r, k, v) for k, v in kw.items())])

    def values(self, *fields):
        return _FakeQS(self.rows, shape=("dict", fields))

    def values_list(self, *fields, flat=False):
        return _FakeQS(self.rows, shape=("list", fields), flat=flat)

    def _out(self, row):
        if self.shape is None:
            return types.SimpleNamespace(**row)
        kind, fields = self.shape
        if kind == "dict":
            return {f: row.get(f) for f in fields}
        if self.flat:
            return row.get(fields[0])
        return tuple(row.get(f) for f in fields)

    def __iter__(self):
        return iter([self._out(r) for r in self.rows])

    def first(self):
        return self._out(self.rows[0]) if self.rows else None

    def iterator(self, chunk_size=None):
        return iter(self)


def _fake_model(rows=(), with_language=True):
    class Meta:
        @staticmethod
        def get_field(name):
            if name == "language" and with_language:
                return object()
            raise LookupError(name)

    class Manager:
        def filter(self, **kw):
            return _FakeQS(rows).filter(**kw)

    return type("FakeModel", (), {"_meta": Meta, "objects": Manager()})


class _FakeDjango:
    """Installs stand-in `apps.vod.models` and `django.db` for one test."""

    def __init__(self, test, **models):
        names = ("apps", "apps.vod", "apps.vod.models", "django", "django.db")
        saved = {n: sys.modules.get(n) for n in names}

        def restore():
            for n, mod in saved.items():
                if mod is None:
                    sys.modules.pop(n, None)
                else:
                    sys.modules[n] = mod
        test.addCleanup(restore)

        vod_models = types.ModuleType("apps.vod.models")
        for name in ("Movie", "Series", "M3UMovieRelation", "M3USeriesRelation"):
            setattr(vod_models, name, models.get(name) or _fake_model())
        db = types.ModuleType("django.db")
        db.transaction = types.SimpleNamespace(atomic=contextlib.nullcontext)
        sys.modules.update({
            "apps": types.ModuleType("apps"),
            "apps.vod": types.ModuleType("apps.vod"),
            "apps.vod.models": vod_models,
            "django": types.ModuleType("django"),
            "django.db": db,
        })


class _Cat:
    def __init__(self, cid):
        self.id = cid


class _CatRel:
    def __init__(self, language=None, enabled=True, props=True):
        self.enabled = enabled
        if props:
            self.custom_properties = {} if language is None else {"language": language}


class CategoryLanguageTests(unittest.TestCase):
    """The language core takes from an entry's category, resolved the same
    way the scan resolves the category itself."""

    def setUp(self):
        self.cats = {"7": _Cat(70), "8": _Cat(80), "__uncategorized__": _Cat(99)}
        self.rels = {70: _CatRel("EN"), 80: _CatRel(), 99: _CatRel("fr")}

    def test_tagged_category_lowercased_like_core(self):
        self.assertEqual(patch.category_language_of(
            {"category_id": 7}, self.cats, self.rels), "en")

    def test_untagged_category_is_empty(self):
        self.assertEqual(patch.category_language_of(
            {"category_id": "8"}, self.cats, self.rels), "")

    def test_no_or_unknown_category_falls_back_to_uncategorized(self):
        for entry in ({}, {"category_id": ""}, {"category_id": "404"}):
            self.assertEqual(patch.category_language_of(
                entry, self.cats, self.rels), "fr")

    def test_before_033_relations_have_no_language(self):
        # 0.32.0 relations carry no tag: same as untagged.
        rels = {70: _CatRel(props=False), 99: _CatRel(props=False)}
        self.assertEqual(patch.category_language_of(
            {"category_id": "7"}, self.cats, rels), "")

    def test_unresolvable_counts_as_untagged(self):
        for cats, rels in ((None, None), ({}, {}), ("junk", "junk")):
            self.assertEqual(patch.category_language_of(
                {"category_id": "7"}, cats, rels), "")
        self.assertEqual(patch.category_language_of(None, self.cats, {}), "")
        bad = {70: types.SimpleNamespace(custom_properties={"language": 5})}
        self.assertEqual(patch.category_language_of(
            {"category_id": "7"}, self.cats, bad), "")


class LanguageBlocksTests(unittest.TestCase):
    def test_truth_table(self):
        self.assertFalse(patch.language_blocks("", False))
        self.assertTrue(patch.language_blocks("en", False))
        self.assertTrue(patch.language_blocks("", True))
        self.assertTrue(patch.language_blocks("en", True))


class UntaggedFilterTests(unittest.TestCase):
    def test_033_filters_on_empty_language(self):
        model = _fake_model(with_language=True)
        self.assertTrue(patch.has_language(model))
        self.assertEqual(patch.untagged(model), {"language": ""})
        self.assertEqual(patch.untagged(model, "movie__"), {"movie__language": ""})

    def test_before_033_no_filter_at_all(self):
        model = _fake_model(with_language=False)
        self.assertFalse(patch.has_language(model))
        self.assertEqual(patch.untagged(model, "movie__"), {})

    def test_tagged_relation_ids(self):
        rel = _fake_model([
            {"m3u_account": "A", "stream_id": "1", "movie__language": ""},
            {"m3u_account": "A", "stream_id": "2", "movie__language": "en"},
            {"m3u_account": "B", "stream_id": "3", "movie__language": "en"},
        ])
        self.assertEqual(patch._tagged_relation_ids(
            rel, _fake_model(), "movie", "A", "stream_id", [1, 2, 3]), {"2"})
        # Before 0.33.0: no query, nothing tagged.
        self.assertEqual(patch._tagged_relation_ids(
            rel, _fake_model(with_language=False), "movie", "A", "stream_id",
            [1, 2, 3]), set())
        self.assertEqual(patch._tagged_relation_ids(
            rel, _fake_model(), "movie", "A", "stream_id", []), set())


class LanguageGuardInjectionTests(unittest.TestCase):
    """The scan wrappers stay out of language-tagged content and, on an
    untagged library, do exactly what they did before 0.33.0."""

    POSTER = "https://image.tmdb.org/t/p/w500/samplekey.jpg"

    def setUp(self):
        _FakeDjango(self)
        self.tagged = set()
        self.logged = []
        names = ("_load_config", "_get_movie_indexes", "_movie_detail_map",
                 "_canonical_map", "_movie_relation_current", "_append_log",
                 "_tagged_relation_ids", "_get_indexes", "_canonical_series_map",
                 "_series_relation_map")
        saved = {n: getattr(patch, n) for n in names}
        self.addCleanup(lambda: [setattr(patch, n, v) for n, v in saved.items()])
        idx = {"poster": {"samplekey.jpg": "603"}, "poster_amb": set(),
               "plot": {}, "plot_amb": set()}
        canon = {"603": {"id": 10, "uuid": None, "tmdb_id": "603", "name": "x"}}
        patch._load_config = lambda force=False: _cfg()
        patch._get_movie_indexes = lambda force=False: idx
        patch._get_indexes = lambda force=False: idx
        patch._movie_detail_map = lambda account, batch: {}
        patch._canonical_map = lambda ids: dict(canon)
        patch._canonical_series_map = lambda ids: dict(canon)
        patch._movie_relation_current = lambda account, ids: {}
        patch._series_relation_map = lambda account, ids: {}
        patch._append_log = lambda entries: self.logged.extend(entries)
        patch._tagged_relation_ids = lambda *a: set(self.tagged)
        self.cats = {"7": _Cat(70), "8": _Cat(80)}
        self.acct = types.SimpleNamespace(name="Provider1", account_type="XC")

    def _movies(self, rels):
        batch = [{"name": "Sample Movie %d" % i, "stream_id": i, "category_id": c,
                  "stream_icon": self.POSTER}
                 for i, c in ((1, "7"), (2, "8"))]
        tally = patch.inject_movie_batch(self.acct, batch, self.cats, rels)
        return tally, [e.get("tmdb_id") for e in batch]

    def _series(self, rels):
        batch = [{"name": "Sample Show %d" % i, "series_id": i, "category_id": c,
                  "cover": self.POSTER}
                 for i, c in ((1, "7"), (2, "8"))]
        tally = patch.inject_batch(self.acct, batch, self.cats, rels)
        return tally, [e.get("tmdb") for e in batch]

    def test_untagged_matches_pre_033_exactly(self):
        # PINNED: the compatibility guarantee for untagged libraries. A 0.33.0
        # library with no tag must inject, tally and log exactly as 0.32.0 did.
        for run in (self._movies, self._series):
            self.logged.clear()
            before = run({70: _CatRel(props=False), 80: _CatRel(props=False)})
            log_before = [dict(e, ts=0) for e in self.logged]
            self.logged.clear()
            after = run({70: _CatRel(), 80: _CatRel()})
            log_after = [dict(e, ts=0) for e in self.logged]
            self.assertEqual(before, after)
            self.assertEqual(log_before, log_after)
            self.assertEqual(after[1], ["603", "603"])
            self.assertNotIn(patch.TAGGED_LANGUAGE, after[0])

    def test_tagged_category_is_left_alone(self):
        for run, key in ((self._movies, "tmdb_id"), (self._series, "tmdb")):
            tally, got = run({70: _CatRel("en"), 80: _CatRel()})
            self.assertEqual(got, [None, "603"])
            self.assertEqual(tally[patch.TAGGED_LANGUAGE], 1)
            self.assertEqual(tally[patch.INJECT], 1)

    def test_entry_on_a_tagged_row_is_left_alone(self):
        # Category untagged now, but the relation still sits on a tagged row:
        # core keys it by the row's language, so injecting would land there.
        self.tagged = {"2"}
        for run in (self._movies, self._series):
            tally, got = run({70: _CatRel(), 80: _CatRel()})
            self.assertEqual(got, ["603", None])
            self.assertEqual(tally[patch.TAGGED_LANGUAGE], 1)


class LanguageScopedQueryTests(unittest.TestCase):
    """The DB lookups that pick a row by tmdb only ever pick an untagged one,
    or the same language's."""

    ROWS = [{"id": 1, "tmdb_id": "603", "imdb_id": None, "language": "en",
             "uuid": None, "name": "Sample [EN]"},
            {"id": 2, "tmdb_id": "603", "imdb_id": None, "language": "",
             "uuid": None, "name": "Sample"},
            {"id": 3, "tmdb_id": None, "imdb_id": None, "language": "",
             "uuid": None, "name": "Sample orphan"}]

    def setUp(self):
        _FakeDjango(self, Movie=_fake_model(self.ROWS), Series=_fake_model(self.ROWS))

    def test_canonical_maps_skip_tagged_rows(self):
        self.assertEqual(patch._canonical_map({"603"})["603"]["id"], 2)
        self.assertEqual(patch._canonical_series_map({"603"})["603"]["id"], 2)

    def test_canonical_map_with_only_a_tagged_row_is_empty(self):
        _FakeDjango(self, Movie=_fake_model(self.ROWS[:1]),
                    Series=_fake_model(self.ROWS[:1]))
        # So the detail tier treats it as no canonical: no row would be minted.
        self.assertEqual(patch._canonical_map({"603"}), {})
        self.assertEqual(patch._canonical_series_map({"603"}), {})

    def test_indexes_only_learn_from_untagged_rows(self):
        # A poster seen only on another language's row must not match: the
        # injected id would land on (tmdb, '') and mint a row there.
        def rel_rows(fk):
            return [
                {fk + "__tmdb_id": "603", fk + "__language": "en",
                 fk + "__description": None,
                 "custom_properties": {"basic_data": {
                     "cover": "https://image.tmdb.org/t/p/w500/tagonly.jpg",
                     "stream_icon": "https://image.tmdb.org/t/p/w500/tagonly.jpg"}}},
                {fk + "__tmdb_id": "604", fk + "__language": "",
                 fk + "__description": None,
                 "custom_properties": {"basic_data": {
                     "cover": "https://image.tmdb.org/t/p/w500/plain.jpg",
                     "stream_icon": "https://image.tmdb.org/t/p/w500/plain.jpg"}}},
            ]
        _FakeDjango(self, M3USeriesRelation=_fake_model(rel_rows("series")),
                    M3UMovieRelation=_fake_model(rel_rows("movie")))
        for idx in (patch._build_indexes(), patch._build_movie_indexes()):
            self.assertEqual(idx["poster"], {"plain.jpg": "604"})

    def test_every_id_less_query_is_scoped_to_untagged(self):
        # Preview, the detail sweep and the what-if all pick id-less rows to
        # act on; each must leave tagged ones out, as the scan wrapper does.
        tree = ast.parse(open(patch.__file__, encoding="utf-8").read())
        fns = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        for name in ("preview_impl", "movie_sweep_candidates", "merge_whatif",
                     "_build_indexes", "_build_movie_indexes",
                     "_canonical_map", "_canonical_series_map"):
            called = {c.func.id for c in ast.walk(fns[name])
                      if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
            self.assertIn("untagged", called, name)

    def test_wanted_set_takes_every_language_row(self):
        ids, stats = patch.wanted_movie_ids({"tmdb_ids": ["603"]})
        self.assertEqual(ids, {1, 2})
        self.assertEqual(stats["tmdb_resolved"], 1)

    def _conflict(self, current_language):
        saved = (patch._load_config, patch._append_log)
        self.addCleanup(lambda: (setattr(patch, "_load_config", saved[0]),
                                 setattr(patch, "_append_log", saved[1])))
        patch._load_config = lambda force=False: {"protect_merges": True}
        patch._append_log = lambda entries: None
        current = types.SimpleNamespace(id=3, name="orphan", language=current_language)
        saves = []
        relation = types.SimpleNamespace(
            id=50, stream_id="9", m3u_account=None, movie=current,
            save=lambda **kw: saves.append(kw))
        result = patch.patched_handle_movie_id_conflicts(current, relation, "603", None)
        return result, relation

    def test_conflict_repoints_onto_the_same_language_row(self):
        (target, updated), relation = self._conflict("")
        self.assertTrue(updated)
        self.assertEqual((target.id, relation.movie.id), (2, 2))
        (target, updated), relation = self._conflict("en")
        self.assertEqual((target.id, relation.movie.id), (1, 1))

    def test_conflict_with_no_same_language_holder_does_nothing(self):
        (target, updated), relation = self._conflict("fr")
        self.assertEqual((target.id, updated), (3, False))
        self.assertEqual(relation.movie.id, 3)


class AccountRefusalStrikeTests(unittest.TestCase):
    """A 401/403 refuses the login, not the file: a blocked account or address
    answers every stream that way, so it never adds a dead-stream strike."""

    BAD = {"got": "error", "why": "http 400", "bad_stream": True, "strikes": 1}

    def test_refusal_after_a_bad_stream_is_not_blamed(self):
        for why in ("http 401", "http 403"):
            self.assertFalse(patch.blames_stream(why, self.BAD))

    def test_other_repeats_still_blamed(self):
        for why in ("http 5xx", "timeout", "http 404", "connection refused"):
            self.assertTrue(patch.blames_stream(why, self.BAD))

    def test_fresh_refusal_unchanged(self):
        self.assertFalse(patch.blames_stream("http 403", None))
        self.assertTrue(patch.blames_stream("http 410", None))

# --------------------------------------------------------------------------- #
# Episode enrichment (1.6.0)
# --------------------------------------------------------------------------- #

EP_NOW = 1_800_000_000.0
EP_DAY = 86400.0


class ParsePlayedTests(unittest.TestCase):
    """VOD Preferences' played-shows record: read-only, version 1, and a
    missing or unknown one is "no signal", never an error."""

    def _row(self, **series):
        return {"version": 1, "series": series}

    def test_recent_shows_count_from_the_furthest_episode(self):
        row = self._row(**{"12": {"ts": EP_NOW - EP_DAY, "season": 1, "episode": 2,
                                  "max_season": 2, "max_episode": 4}})
        got, state = patch.parse_played(row, EP_NOW, 14)
        self.assertEqual(state, patch.SIG_OK)
        self.assertEqual(got, {12: (2, 4, EP_NOW - EP_DAY)})

    def test_old_plays_are_outside_the_window(self):
        row = self._row(**{"1": {"ts": EP_NOW - 20 * EP_DAY, "max_season": 1, "max_episode": 1}})
        self.assertEqual(patch.parse_played(row, EP_NOW, 14)[0], {})

    def test_latest_episode_is_the_fallback_when_furthest_is_absent(self):
        row = self._row(**{"5": {"ts": EP_NOW, "season": 3, "episode": 7}})
        self.assertEqual(patch.parse_played(row, EP_NOW, 14)[0], {5: (3, 7, EP_NOW)})

    def test_no_signal_states(self):
        self.assertEqual(patch.parse_played(None, EP_NOW, 14), (None, patch.SIG_MISSING))
        self.assertEqual(patch.parse_played({"version": 2, "series": {}}, EP_NOW, 14),
                         (None, patch.SIG_UNKNOWN))
        self.assertEqual(patch.parse_played({"version": 1}, EP_NOW, 14),
                         (None, patch.SIG_MISSING))

    def test_bad_entries_are_skipped_not_fatal(self):
        row = self._row(**{"x": {"ts": EP_NOW, "max_season": 1, "max_episode": 1},
                           "2": "junk", "3": {"ts": "?"},
                           "4": {"ts": EP_NOW, "max_season": "a", "max_episode": 1},
                           "6": {"ts": EP_NOW, "max_season": 1, "max_episode": 2}})
        self.assertEqual(patch.parse_played(row, EP_NOW, 14)[0], {6: (1, 2, EP_NOW)})


class ParseAiringTests(unittest.TestCase):
    """VOD Episode Sweep's public `airing` field (contract v1)."""

    def _row(self, at=EP_NOW - 3600, v=1, **series):
        return {"series": {}, "airing": {"v": v, "at": at, "series": series}}

    def test_airing_only_by_default(self):
        row = self._row(**{"1": "airing", "2": "soon", "3": "other"})
        self.assertEqual(patch.parse_airing(row, EP_NOW, False), ({1}, patch.SIG_OK))
        self.assertEqual(patch.parse_airing(row, EP_NOW, True)[0], {1, 2})

    def test_missing_null_unknown_and_stale_are_no_signal(self):
        self.assertEqual(patch.parse_airing(None, EP_NOW, False), (None, patch.SIG_MISSING))
        self.assertEqual(patch.parse_airing({"series": {}}, EP_NOW, False)[1], patch.SIG_MISSING)
        self.assertEqual(patch.parse_airing({"airing": None}, EP_NOW, False)[1], patch.SIG_MISSING)
        self.assertEqual(patch.parse_airing(self._row(v=2), EP_NOW, False)[1], patch.SIG_UNKNOWN)
        self.assertEqual(patch.parse_airing(self._row(at=EP_NOW - 3 * EP_DAY), EP_NOW, False),
                         (None, patch.SIG_STALE))

    def test_a_day_old_sweep_is_still_current(self):
        self.assertEqual(patch.parse_airing(self._row(at=EP_NOW - 30 * 3600, **{"7": "airing"}),
                                            EP_NOW, False)[0], {7})


class ParseWatchlistTests(unittest.TestCase):
    def test_watched_series_ids(self):
        row = {"series": {"1": 123.0, "22": 456.0, "bad": 1}}
        self.assertEqual(patch.parse_watchlist(row), ({1, 22}, patch.SIG_OK))
        self.assertEqual(patch.parse_watchlist(None), (None, patch.SIG_MISSING))
        self.assertEqual(patch.parse_watchlist({"series": None})[1], patch.SIG_MISSING)


def _eps(*pairs):
    """(season, episode) -> (season, episode, key) with key 'SxEy'."""
    return [(s, e, "S%dE%d" % (s, e)) for s, e in pairs]


class EpisodeOrderTests(unittest.TestCase):
    SHOW = _eps(*[(1, n) for n in range(1, 13)] + [(2, n) for n in range(1, 11)]
                + [(0, 1)])

    def test_next_episodes_cross_into_the_next_season(self):
        # The example in the design: furthest S1E10 of 12, five ahead.
        self.assertEqual(patch.next_episodes(self.SHOW, 1, 10, 5),
                         ["S1E11", "S1E12", "S2E1", "S2E2", "S2E3"])

    def test_next_episodes_edges(self):
        self.assertEqual(patch.next_episodes(self.SHOW, 2, 10, 5), [])
        self.assertEqual(patch.next_episodes(self.SHOW, 1, 1, 0), [])
        self.assertEqual(patch.next_episodes([], 1, 1, 5), [])
        self.assertEqual(patch.next_episodes(None, 1, 1, 5), [])
        # Specials and unnumbered rows never count.
        self.assertEqual(patch.next_episodes(_eps((0, 5)) + [(None, 3, "x"), (1, None, "y")],
                                             0, 0, 5), [])

    def test_unordered_input_is_put_in_viewing_order(self):
        shuffled = list(reversed(self.SHOW))
        self.assertEqual(patch.next_episodes(shuffled, 1, 11, 2), ["S1E12", "S2E1"])

    def test_latest_season_and_every_episode(self):
        self.assertEqual(patch.latest_season(self.SHOW),
                         ["S2E%d" % n for n in range(1, 11)])
        self.assertEqual(patch.latest_season(_eps((0, 1))), [])
        every = patch.every_episode(self.SHOW)
        self.assertEqual(every[0], "S1E1")
        self.assertEqual(len(every), 22)

    def test_walk_in_step(self):
        self.assertEqual(patch.walk_in_step([[1, 2, 3], [4], [], [5, 6]]),
                         [1, 4, 5, 2, 6, 3])
        self.assertEqual(patch.walk_in_step([]), [])

    def test_plan_puts_played_first_and_never_repeats(self):
        order = patch.plan_episode_order([["a", "b"], ["c"]], [["b", "d"], ["e"]],
                                         [["f", "a"], ["g"]])
        # Airing shows walk in step: b (dropped, already played), e, then d.
        self.assertEqual(order, ["a", "b", "c", "e", "d", "f", "g"])


DESCRIBED = {"width": 1920, "height": 1080, "codec_name": "h264"}
UHD = {"width": 3840, "height": 2160, "codec_name": "hevc"}
DOVI = [{"side_data_type": "DOVI configuration record",
         "dv_profile": 5, "dv_bl_signal_compatibility_id": 0}]
AUDIO = {"codec_name": "eac3", "channels": 6}


class DecideEpisodeTests(unittest.TestCase):
    NOW_ISO = "2030-01-10T00:00:00+00:00"

    def _d(self, video, audio, mark=None, dv=True):
        return patch.decide_episode_light(video, audio, mark, self.NOW_ISO, dv)

    def test_undescribed_copies_are_measured(self):
        self.assertEqual(self._d(None, None), "fill")
        self.assertEqual(self._d({}, "{}"), "fill")
        self.assertEqual(self._d(DESCRIBED, None), "fill")
        # An empty audio block read back as JSON text is still no audio.
        for empty in ("{}", "[]", "null", " "):
            self.assertEqual(self._d(DESCRIBED, empty), "fill", empty)
        self.assertEqual(self._d({"codec_name": "h264"}, json.dumps(AUDIO)), "fill")

    def test_described_copies_are_left_alone(self):
        self.assertIsNone(self._d(DESCRIBED, json.dumps(AUDIO)))

    def test_described_4k_gets_a_dv_check_only_when_enabled(self):
        self.assertEqual(self._d(UHD, json.dumps(AUDIO)), "dv")
        self.assertIsNone(self._d(UHD, json.dumps(AUDIO), dv=False))
        self.assertIsNone(self._d(dict(UHD, side_data_list=DOVI), json.dumps(AUDIO)))

    def test_the_probe_mark_decides_repeats(self):
        self.assertIsNone(self._d(None, None, {"at": "2030-01-09T00:00:00+00:00", "got": "full"}))
        self.assertIsNone(self._d(None, None, {"at": "2030-01-09T00:00:00+00:00", "got": "none"}))
        self.assertIsNone(self._d(None, None, {"at": "2030-01-09T00:00:00+00:00", "got": "error"}))
        self.assertEqual(self._d(None, None, {"at": "2030-01-01T00:00:00+00:00", "got": "error"}),
                         "fill")
        self.assertEqual(self._d(None, None, {"at": "2030-01-09T00:00:00+00:00", "got": "held",
                                              "holds": 1}), "fill")

    def test_full_payload_form_agrees(self):
        props = {"info": {"info": {"video": UHD, "audio": AUDIO}}}
        self.assertEqual(patch.decide_episode_probe(props, self.NOW_ISO), "dv")
        props["vod_merge"] = {"probe": {"at": "2030-01-09T00:00:00+00:00", "got": "full"}}
        self.assertIsNone(patch.decide_episode_probe(props, self.NOW_ISO))
        self.assertEqual(patch.decide_episode_probe({}, self.NOW_ISO), "fill")


class StoreEpisodeProbeTests(unittest.TestCase):
    """The measurement lands in the standard field core serves for an episode,
    `info.info`, and never changes what the provider sent."""

    PARSED = {"video": dict(UHD, side_data_list=DOVI), "audio": AUDIO}

    def test_fills_the_standard_fields(self):
        props = {"info": {"id": "1", "info": {"plot": "p"}}, "season_number": 1}
        out = patch.store_episode_probe(props, self.PARSED)
        self.assertEqual(out["info"]["info"]["video"]["width"], 3840)
        self.assertEqual(out["info"]["info"]["audio"], AUDIO)
        self.assertEqual(out["info"]["info"]["plot"], "p")
        self.assertEqual(out["info"]["id"], "1")
        self.assertEqual(out[patch.PROBE_KEY], self.PARSED)

    def test_provider_values_win_but_gain_the_dv_record(self):
        mine = {"width": 3840, "height": 2160, "codec_name": "provider"}
        props = {"info": {"info": {"video": mine, "audio": {"codec_name": "aac"}}}}
        out = patch.store_episode_probe(props, self.PARSED)
        self.assertEqual(out["info"]["info"]["video"]["codec_name"], "provider")
        self.assertEqual(out["info"]["info"]["audio"], {"codec_name": "aac"})
        self.assertEqual(out["info"]["info"]["video"]["side_data_list"], DOVI)

    def test_a_provider_dv_record_is_never_replaced(self):
        theirs = [{"side_data_type": "theirs"}]
        props = {"info": {"info": {"video": dict(UHD, side_data_list=theirs)}}}
        out = patch.store_episode_probe(props, self.PARSED)
        self.assertEqual(out["info"]["info"]["video"]["side_data_list"], theirs)

    def test_empty_placeholders_are_filled(self):
        for inner in ({}, [], None):
            props = {"info": {"info": inner}}
            out = patch.store_episode_probe(props, self.PARSED)
            self.assertEqual(out["info"]["info"]["audio"], AUDIO, inner)
        out = patch.store_episode_probe({}, self.PARSED)
        self.assertEqual(out["info"]["info"]["audio"], AUDIO)

    def test_an_unknown_shape_is_left_alone(self):
        props = {"info": {"info": ["something", "else"]}}
        out = patch.store_episode_probe(props, self.PARSED)
        self.assertEqual(out["info"]["info"], ["something", "else"])
        self.assertEqual(out[patch.PROBE_KEY], self.PARSED)
        props = {"info": "text"}
        self.assertEqual(patch.store_episode_probe(props, self.PARSED)["info"], "text")


class CarryForwardTests(unittest.TestCase):
    """Core replaces an episode copy's stored details on every refresh; our
    data is carried across it."""

    PARSED = {"video": dict(UHD, side_data_list=DOVI), "audio": AUDIO}
    MARK = {"probe": {"at": "2030-01-09T00:00:00+00:00", "got": "full"}}

    def _measured(self):
        props = {"info": {"info": {"plot": "old"}}, "season_number": 1}
        props = patch.store_episode_probe(props, self.PARSED)
        props["vod_merge"] = dict(self.MARK)
        return props

    def test_snapshot_keeps_only_copies_with_our_data(self):
        snap = patch.carry_snapshot([("1", self._measured()), (2, {"info": {}}),
                                     ("3", None), ("4", "junk")])
        self.assertEqual(sorted(snap), ["1"])
        self.assertEqual(sorted(snap["1"]), sorted([patch.PROBE_KEY, "vod_merge"]))

    def test_a_refresh_is_undone_for_our_fields_only(self):
        saved = patch.carry_snapshot([("1", self._measured())])["1"]
        rewritten = {"info": {"info": {"plot": "new"}}, "season_number": 1}
        props, changed = patch.reapply_carried(rewritten, saved)
        self.assertTrue(changed)
        self.assertEqual(props["info"]["info"]["plot"], "new")
        self.assertEqual(props["info"]["info"]["video"]["side_data_list"], DOVI)
        self.assertEqual(props["info"]["info"]["audio"], AUDIO)
        self.assertEqual(props["vod_merge"], self.MARK)

    def test_a_provider_that_starts_describing_wins(self):
        saved = patch.carry_snapshot([("1", self._measured())])["1"]
        theirs = {"width": 1920, "height": 1080, "codec_name": "provider"}
        rewritten = {"info": {"info": {"video": theirs, "audio": {"codec_name": "aac"}}}}
        props, _ = patch.reapply_carried(rewritten, saved)
        self.assertEqual(props["info"]["info"]["video"]["codec_name"], "provider")
        self.assertEqual(props["info"]["info"]["audio"], {"codec_name": "aac"})
        # Our own copy of the measurement is still kept.
        self.assertEqual(props[patch.PROBE_KEY], self.PARSED)

    def test_nothing_to_do_reports_no_change(self):
        props = self._measured()
        saved = patch.carry_snapshot([("1", props)])["1"]
        again, changed = patch.reapply_carried(json.loads(json.dumps(props)), saved)
        self.assertFalse(changed)
        self.assertEqual(again, props)

    def test_a_newer_mark_written_since_is_kept(self):
        saved = patch.carry_snapshot([("1", self._measured())])["1"]
        newer = {"probe": {"at": "2030-02-01T00:00:00+00:00", "got": "error"}}
        props, _ = patch.reapply_carried({"vod_merge": newer}, saved)
        self.assertEqual(props["vod_merge"], newer)

    def test_rewritten_payload_none_is_handled(self):
        saved = patch.carry_snapshot([("1", self._measured())])["1"]
        props, changed = patch.reapply_carried(None, saved)
        self.assertTrue(changed)
        self.assertEqual(props["info"]["info"]["audio"], AUDIO)


class EpisodeRunOrderTests(unittest.TestCase):
    def test_switches(self):
        self.assertFalse(patch.episodes_wanted({"episode_mode": "off", "probe_movies": True}))
        self.assertFalse(patch.episodes_wanted({"episode_mode": "tailored",
                                                "probe_movies": False}))
        self.assertTrue(patch.episodes_wanted({"episode_mode": "tailored",
                                               "probe_movies": True}))
        self.assertTrue(patch.enrichment_wanted({"enrich_movies": True}))
        self.assertTrue(patch.enrichment_wanted({"episode_mode": "watchlist",
                                                 "probe_movies": True}))
        self.assertFalse(patch.enrichment_wanted({"enrich_movies": False}))

    def test_episodes_go_first_and_their_breaker_carries_to_movies(self):
        seen = []

        def episodes(skip):
            seen.append(("episodes", set(skip)))
            return {"probed": 1, "broken_ids": [7]}

        def movies(skip):
            seen.append(("movies", set(skip)))
            return {"lookup": {"fetched": 1}, "measure": {}}

        out = patch.batch_with_episodes(True, True, episodes, movies, {3})
        self.assertEqual(seen, [("episodes", {3}), ("movies", {3, 7})])
        self.assertEqual(out["episodes"]["probed"], 1)
        self.assertEqual(out["lookup"], {"fetched": 1})

    def test_a_stopped_episode_pass_does_not_go_on_to_movies(self):
        called = []
        out = patch.batch_with_episodes(
            True, True, lambda s: {"stopped": "time limit reached"},
            lambda s: called.append(1) or {})
        self.assertEqual(called, [])
        self.assertEqual(out["lookup"], {})

    def test_either_part_can_be_off(self):
        out = patch.batch_with_episodes(False, True, None,
                                        lambda s: {"lookup": {"fetched": 2}})
        self.assertNotIn("episodes", out)
        out = patch.batch_with_episodes(True, False, lambda s: {"probed": 1}, None)
        self.assertEqual(out["lookup"], {})

    def test_nightly_totals_include_episodes(self):
        res = [{"episodes": {"probed": 2, "gained": 2, "errors": 1,
                             "why": {"http 400": 1}, "broken": ["P"],
                             "broken_ids": [9]},
                "lookup": {"fetched": 1}, "measure": {"probed": 1}},
               {"episodes": {}, "lookup": {}, "measure": {}}]
        skips = []
        it = iter(res)

        def batch(skip):
            skips.append(set(skip))
            return next(it)

        tot = patch.run_batches(batch, lambda: True)
        self.assertEqual(tot["episodes"]["gained"], 2)
        self.assertEqual(tot["episodes"]["why"], {"http 400": 1})
        self.assertEqual(tot["episodes"]["broken"], ["P"])
        self.assertEqual(skips[1], {9})
        # A provider skipped after its breaker tripped is "not answering".
        self.assertEqual(tot["ended"],
                         "the rest is on providers that are busy or not answering")

    def test_a_refused_wanted_set_stops_only_movies_while_episodes_progress(self):
        res = iter([{"episodes": {"probed": 3}, "lookup": {"aborted": "wanted set absent"}},
                    {"episodes": {"probed": 1}, "lookup": {"aborted": "wanted set absent"}},
                    {"episodes": {}, "lookup": {"aborted": "wanted set absent"}}])
        tot = patch.run_batches(lambda skip: next(res), lambda: True)
        self.assertEqual(tot["batches"], 3)
        self.assertEqual(tot["episodes"]["probed"], 4)
        self.assertEqual(tot["lookup"]["aborted"], "wanted set absent")
        self.assertTrue(tot["ended"].startswith("nothing done"))

    def test_movies_only_totals_are_unchanged(self):
        it = iter([{"lookup": {"fetched": 1}, "measure": {"probed": 1}},
                   {"lookup": {}, "measure": {}}])
        tot = patch.run_batches(lambda skip: next(it), lambda: True)
        self.assertNotIn("episodes", tot)

    def test_episode_progress_counts_as_progress(self):
        self.assertEqual(patch._attempted({"episodes": {"probed": 2, "errors": 1}}), 3)


class EpisodeWiringTests(unittest.TestCase):
    def _fn(self, name):
        tree = ast.parse(open(patch.__file__, encoding="utf-8").read())
        return next(n for n in ast.walk(tree)
                    if isinstance(n, ast.FunctionDef) and n.name == name)

    def test_episode_measuring_uses_the_shared_engine_and_its_own_store(self):
        src = ast.unparse(self._fn("probe_episodes_impl"))
        self.assertIn("_measure_chosen(chosen, dv_ids, stats, store_episode_probe,", src)
        self.assertIn("take_whole_movies(per_episode, limit, allow_oversized=False)", src)
        self.assertIn("held_last(_group_by_episode(fill) + _group_by_episode(dv), "
                      "lambda r: r.held)", src)
        self.assertLess(src.index("held_last("), src.index("take_whole_movies("))
        self.assertIn("without_accounts(per_episode, busy_ids)", src)
        self.assertIn("without_accounts(per_episode, down_ids)", src)
        self.assertIn("if aid in skip:", src)

    def test_scope_fails_closed(self):
        src = ast.unparse(self._fn("probe_episodes_impl"))
        self.assertIn("if not scope['episodes']:\n        return stats", src)
        self.assertIn("stats['aborted'] = 'episode enrichment is off'", src)
        self.assertIn("stats['aborted'] = 'stream probing is off'", src)

    def test_the_run_goes_through_episodes_first(self):
        self.assertIn("batch_with_episodes(", ast.unparse(self._fn("_run_enrichment")))

    def test_install_and_uninstall_use_the_protocol(self):
        self.assertIn("protocol_install(vod_tasks, 'batch_process_episodes', "
                      "patched_batch_process_episodes, 'apps.vod.tasks')",
                      ast.unparse(self._fn("install")))
        self.assertIn("protocol_uninstall(vod_tasks, 'batch_process_episodes', "
                      "patched_batch_process_episodes)",
                      ast.unparse(self._fn("uninstall")))
        self.assertNotIn("batch_process_episodes", ast.unparse(self._fn("_wrap")))

    def test_settings_parse(self):
        # The switch decides; the scope setting only picks which episodes.
        self.assertEqual(patch._episode_mode(False, "watchlist"), "off")
        self.assertEqual(patch._episode_mode(True, "Watchlist"), "watchlist")
        self.assertEqual(patch._episode_mode(True, "bogus"), "tailored")
        self.assertEqual(patch._episode_mode(True, "off"), "tailored")
        self.assertEqual(patch._episode_mode(True, None), "tailored")
        self.assertFalse(patch.DEFAULT_ENRICH_EPISODES)
        self.assertEqual(patch._clamp_int("500", 5, 1, 50), 50)
        self.assertEqual(patch._clamp_int("0", 5, 1, 50), 1)
        self.assertEqual(patch._clamp_int(None, 5, 1, 50), 5)


# --- the shared wrapping protocol ------------------------------------------- #

def _stock(*args, **kwargs):
    _stock.calls.append(args)
    return "stock"


_stock.__module__ = "apps.vod.tasks"


class _Owner:
    """Stands in for `apps.vod.tasks`."""


def _protocol_neighbor(tag, log):
    def w(*args, **kwargs):
        log.append(tag)
        return w.__wrapped__(*args, **kwargs)
    w._plugin_wrap_tag = tag
    w._plugin_wrap_self = w
    return w


def _legacy_neighbor(owner, log):
    """Today's pattern: saves whatever it finds and calls it from a closure."""
    orig = owner.batch_process_episodes

    def w(*args, **kwargs):
        log.append("legacy")
        return orig(*args, **kwargs)
    owner.batch_process_episodes = w
    return w, orig


class WrappingProtocolTests(unittest.TestCase):
    """Correct alone, under or over another plugin's wrapper, through reloads,
    and safe against a chain that loops back on itself."""

    NAME = "batch_process_episodes"
    W = staticmethod(patch.patched_batch_process_episodes)

    def setUp(self):
        _stock.calls = []
        self.owner = _Owner()
        self.owner.batch_process_episodes = _stock
        self.carried = []
        saved = {n: getattr(patch, n) for n in ("_carry_before", "_carry_after",
                                                "is_enabled", "_ACTIVE",
                                                "_carry_cycle_logged")}
        saved_attrs = {k: getattr(self.W, k, None) for k in (
            "__wrapped__", "_vodmerge_active", "_plugin_wrap_owner")}

        def restore():
            for n, v in saved.items():
                setattr(patch, n, v)
            for k, v in saved_attrs.items():
                setattr(self.W, k, v)
        self.addCleanup(restore)
        patch._carry_before = lambda account, series: (
            self.carried.append("before") or {"1": {"vod_merge": {}}})
        patch._carry_after = lambda account, saved: self.carried.append("after") or 1
        patch.is_enabled = lambda: True
        patch._ACTIVE = True

    def _install(self):
        return patch.protocol_install(self.owner, self.NAME, self.W, "apps.vod.tasks")

    def _uninstall(self):
        return patch.protocol_uninstall(self.owner, self.NAME, self.W)

    def _call(self):
        return self.owner.batch_process_episodes("acct", "series", [])

    def test_alone(self):
        self._install()
        self.assertIs(self.owner.batch_process_episodes, self.W)
        self.assertIs(self.owner._plugin_stock_batch_process_episodes, _stock)
        self.assertEqual(self._call(), "stock")
        self.assertEqual(self.carried, ["before", "after"])
        self.assertEqual(self._uninstall(), "top")
        self.assertIs(self.owner.batch_process_episodes, _stock)

    def test_installing_twice_never_wraps_twice(self):
        self._install()
        self._install()
        self.assertIs(self.W.__wrapped__, _stock)
        self._call()
        self.assertEqual(self.carried, ["before", "after"])
        self.assertEqual(len(_stock.calls), 1)

    def test_reinstall_after_uninstall_reactivates(self):
        self._install()
        self._uninstall()
        self._install()
        self._call()
        self.assertEqual(self.carried, ["before", "after"])

    def test_the_stash_is_only_ever_the_stock_function(self):
        log = []
        nb = _protocol_neighbor("other", log)
        nb.__wrapped__ = _stock
        self.owner.batch_process_episodes = nb
        self._install()
        self.assertFalse(hasattr(self.owner, "_plugin_stock_batch_process_episodes"))

    def _both_orders(self):
        for ours_first in (True, False):
            with self.subTest(ours_first=ours_first):
                self.setUp()
                log = []
                nb = _protocol_neighbor("other", log)
                if ours_first:
                    self._install()
                    nb.__wrapped__ = self.owner.batch_process_episodes
                    self.owner.batch_process_episodes = nb
                else:
                    nb.__wrapped__ = self.owner.batch_process_episodes
                    self.owner.batch_process_episodes = nb
                    self._install()
                yield ours_first, nb, log

    def test_with_a_protocol_neighbor_in_either_order(self):
        for _first, nb, log in self._both_orders():
            self.assertEqual(self._call(), "stock")
            self.assertEqual(log, ["other"])
            self.assertEqual(self.carried, ["before", "after"])
            # Reinstalling ours (a reload) must not wrap again.
            self._install()
            self._call()
            self.assertEqual(log, ["other", "other"])
            self.assertEqual(len(_stock.calls), 2)
            self.assertEqual(self.carried, ["before", "after"] * 2)

    def test_uninstall_in_either_position_keeps_the_neighbor(self):
        for ours_first, nb, log in self._both_orders():
            how = self._uninstall()
            self.assertEqual(how, "unlinked" if ours_first else "top")
            self.assertEqual(self._call(), "stock")
            self.assertEqual(log, ["other"])
            self.assertEqual(self.carried, [])

    def test_a_legacy_neighbor_over_us(self):
        self._install()
        legacy, orig = _legacy_neighbor(self.owner, log := [])
        self.assertIs(orig, self.W)
        self.assertEqual(self._uninstall(), "deactivated")
        self.assertEqual(self._call(), "stock")
        self.assertEqual(log, ["legacy"])
        self.assertEqual(self.carried, [], "a deactivated wrapper is a pass-through")
        # And a later install finds us again rather than stacking a second copy.
        self._install()
        self._call()
        self.assertEqual(self.carried, ["before", "after"])
        self.assertIs(self.owner.batch_process_episodes, legacy)

    def test_a_reload_under_a_legacy_neighbor_does_not_loop(self):
        # Our install() runs again (a reload) while an older-style wrapper sits
        # over us: wrapping again would put us on both sides of it.
        self._install()
        legacy, _orig = _legacy_neighbor(self.owner, log := [])
        self._install()
        self.assertIs(self.owner.batch_process_episodes, legacy)
        self.assertIs(self.W.__wrapped__, _stock)
        self.assertEqual(self._call(), "stock")
        self.assertEqual(log, ["legacy"])
        self.assertEqual(self.carried, ["before", "after"])

    def test_replaced_outright_means_installed_again_on_top(self):
        self._install()
        self.owner.batch_process_episodes = _stock      # someone reset it
        self._install()
        self.assertIs(self.owner.batch_process_episodes, self.W)
        self.assertIs(self.W.__wrapped__, _stock)
        self._call()
        self.assertEqual(self.carried, ["before", "after"])

    def test_a_legacy_neighbor_under_us(self):
        legacy, _orig = _legacy_neighbor(self.owner, log := [])
        self._install()
        self.assertFalse(hasattr(self.owner, "_plugin_stock_batch_process_episodes"))
        self.assertEqual(self._call(), "stock")
        self.assertEqual(log, ["legacy"])
        self.assertEqual(self._uninstall(), "top")
        self.assertIs(self.owner.batch_process_episodes, legacy)

    def test_a_functools_copy_over_us_is_not_mistaken_for_us(self):
        import functools
        self._install()
        log = []

        @functools.wraps(self.W)
        def copy(*args, **kwargs):
            log.append("copy")
            return self.W(*args, **kwargs)
        self.owner.batch_process_episodes = copy
        # It inherited our tag, but it is not a protocol link.
        self.assertEqual(copy._plugin_wrap_tag, patch.WRAP_TAG)
        self.assertFalse(patch._is_protocol_link(copy))
        self._install()
        self.assertIs(self.owner.batch_process_episodes, copy, "must not be spliced out")
        self.assertEqual(self._uninstall(), "deactivated")
        self.assertEqual(self._call(), "stock")
        self.assertEqual(log, ["copy"])
        self.assertEqual(self.carried, [])

    def test_a_looping_chain_falls_back_to_stock_and_logs_once(self):
        self._install()
        owner = self.owner

        def looper(*args, **kwargs):
            return owner.batch_process_episodes(*args, **kwargs)
        # Simulate a broken neighbor sitting under us that calls the TOP again.
        self.W.__wrapped__ = looper
        with self.assertLogs("plugins.dispatcharr_vod_merge", level="ERROR") as cm:
            self.assertEqual(self._call(), "stock")
            self.assertEqual(self._call(), "stock")
        self.assertEqual(len([m for m in cm.output if "loops back" in m]), 1)

    def test_a_loop_with_no_stash_raises_instead_of_recursing(self):
        log = []
        nb = _protocol_neighbor("other", log)
        nb.__wrapped__ = _stock
        self.owner.batch_process_episodes = nb
        self._install()                         # no stash: first link was a wrapper
        owner = self.owner
        self.W.__wrapped__ = lambda *a, **k: owner.batch_process_episodes(*a, **k)
        with self.assertLogs("plugins.dispatcharr_vod_merge", level="ERROR"):
            with self.assertRaises(RuntimeError):
                self._call()

    def test_inactive_or_disabled_is_a_pure_pass_through(self):
        self._install()
        patch._ACTIVE = False
        self.assertEqual(self._call(), "stock")
        patch._ACTIVE = True
        patch.is_enabled = lambda: False
        self.assertEqual(self._call(), "stock")
        self.assertEqual(self.carried, [])

    def test_a_carry_fault_never_breaks_the_refresh(self):
        self._install()

        def boom(*a):
            raise RuntimeError("db down")
        patch._carry_before = boom
        with self.assertLogs("plugins.dispatcharr_vod_merge", level="ERROR"):
            self.assertEqual(self._call(), "stock")
        patch._carry_before = lambda a, s: {"1": {}}
        patch._carry_after = boom
        with self.assertLogs("plugins.dispatcharr_vod_merge", level="ERROR"):
            self.assertEqual(self._call(), "stock")

    def test_core_errors_propagate_unchanged(self):
        def failing(*a, **k):
            raise ValueError("core")
        failing.__module__ = "apps.vod.tasks"
        self.owner.batch_process_episodes = failing
        self._install()
        with self.assertRaises(ValueError):
            self._call()

    def test_arguments_reach_core_exactly(self):
        self._install()
        self.owner.batch_process_episodes("a", "s", ["e"], "t", "r")
        self.assertEqual(_stock.calls[-1], ("a", "s", ["e"], "t", "r"))
        got = []
        patch._carry_before = lambda a, s: got.append((a, s)) or {}
        self.owner.batch_process_episodes(account="A", series="S", episodes_data=[])
        self.assertEqual(got, [("A", "S")])


class EpisodeStatusFormatTests(unittest.TestCase):
    def setUp(self):
        import plugin as plugin_mod
        self.fmt = plugin_mod._format_episode_status
        self.mod = plugin_mod

    def test_off(self):
        self.assertIn("off", self.fmt({"mode": "off"}))

    def test_missing_signals_are_explained(self):
        out = self.fmt({"mode": "tailored", "probe_movies": True,
                        "played": "missing", "airing": "stale", "episodes": 0})
        self.assertIn("no play record", out)
        self.assertIn("stale", out)

    def test_counts_per_provider(self):
        out = self.fmt({"mode": "tailored", "probe_movies": True, "played": "ok",
                        "played_shows": 2, "airing": "ok", "airing_shows": 9,
                        "episodes": 40,
                        "per_account": {"B": {"measure": 3, "dv": 1, "held": 1},
                                        "A": {"measure": 0, "dv": 2, "held": 0}}})
        self.assertIn("recently played shows: 2", out)
        self.assertIn("airing shows: 9", out)
        self.assertIn("A 0/2 | B 3/1 (1 held)", out)

    def test_ffprobe_off_is_called_out(self):
        out = self.fmt({"mode": "watchlist", "probe_movies": False, "played": "ok",
                        "watchlist": "ok", "watchlist_shows": 5, "episodes": 1})
        self.assertIn("ffprobe is off", out)
        self.assertIn("watched shows: 5", out)

    def test_last_run_line(self):
        lp = {"state": "finished", "nightly": True,
              "finished_at": "2030-01-02T03:04:05+00:00",
              "result": {"episodes": {"gained": 4, "errors": 2,
                                      "why": {"http 400": 2}, "held": 1}}}
        line = self.mod._format_episode_run(lp)
        self.assertIn("episodes +4 measured", line)
        self.assertIn("mostly http 400", line)
        self.assertIn("1 held for later", line)
        self.assertEqual(self.mod._format_episode_run(None), "")

    def test_enrichment_status_still_fits_with_episodes(self):
        lp = {"state": "finished", "nightly": True,
              "finished_at": "2030-01-02T03:04:05+00:00",
              "result": {"batches": 999, "ended": "time limit reached",
                         "lookup": {"got_essentials": 9999, "errors": 99},
                         "measure": {"gained": 9999, "dv_found": 999,
                                     "dv_no_fallback": 99, "errors": 99},
                         "episodes": {"gained": 9999}}}
        line = self.mod._format_last_run(lp)
        self.assertIn("episodes +9999", line)

    def test_an_episodes_only_run_is_not_reported_as_nothing_done(self):
        lp = {"state": "finished", "finished_at": "2030-01-02T03:04:05+00:00",
              "result": {"lookup": {"aborted": "enrichment is off"},
                         "episodes": {"gained": 3}}}
        self.assertIn("episodes +3", self.mod._format_last_run(lp))

if __name__ == "__main__":
    unittest.main(verbosity=2)
