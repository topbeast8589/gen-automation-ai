#!/usr/bin/env python3
"""Deterministic V1-V8 verification suite for the evergreen animal & pet behavior topic engine."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent.parent
sys.path.insert(0, str(SCRIPT_DIR))

import discover_topics as dt  # noqa: E402


class _FakeResp:
    def __init__(self, body: str, status: int = 200, url: str = "") -> None:
        self._body = body.encode("utf-8")
        self.status = status
        self._url = url
        self.headers = None

    def read(self, _n: int = -1) -> bytes:
        return self._body

    def getcode(self) -> int:
        return self.status

    def geturl(self) -> str:
        return self._url

    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *_args) -> bool:
        return False


def _make_120_word_summary(quote: str = "") -> str:
    base = (
        "Researchers at Queen's University Belfast tested whether pet dogs can smell "
        "human psychological stress using sweat and breath samples collected before and "
        "after a difficult math task. Four trained dogs successfully identified the "
        "stress samples in more than ninety percent of trials even though the samples "
        "came from people the dogs had never met. Scientists confirmed that acute stress "
        "changes volatile organic compounds in human breath and sweat rapidly. "
        "Independent reporting highlighted how the experiment rules out visual or vocal "
        "cues because dogs relied solely on scent. "
    )
    if quote:
        base += f'The study concluded verbatim: "{quote}". '
    words = base.split()
    filler = (
        "Understanding how dogs perceive human emotion through scent could help improve "
        "support training for anxiety and PTSD service dogs worldwide."
    ).split()
    while len(words) < 120:
        words.extend(filler)
    return " ".join(words[:120])


def _valid_topic_payload(ev_date: str = "2022-09-28", pub_date: str = "2022-09-28", quote: str = "dogs can smell human psychological stress") -> dict:
    return {
        "scores": {
            "freshness": 0.0,
            "evidence_strength": 9.0,
            "significance": 7.5,
            "surprise": 9.0,
            "novelty": 8.0,
            "curiosity_gap": 9.0,
            "visual_potential": 8.5,
            "audience_relevance": 9.0,
        },
        "A_story_title": "Can Your Dog Smell That You're Stressed?",
        "B1_hooks": {
            "surprising_revelation": "Dogs can tell you're stressed just by sniffing your breath and sweat.",
            "direct_contradiction": "Even when you smile calmly, a stranger's dog can smell your stress.",
            "unanswered_question": "What exact chemical signal gives your anxiety away to a dog's nose?",
        },
        "B2_chosen_hook": {
            "hook_type": "surprising_revelation",
            "text": "Dogs can tell you're stressed just by sniffing your breath and sweat.",
            "rationale": "Immediate, relatable curiosity hook backed by controlled experiment.",
        },
        "C_what_actually_happened": _make_120_word_summary(quote),
        "D_why_this_is_interesting": "Proves dogs detect invisible biochemical shifts linked to human stress.",
        "E_central_curiosity": "How accurately can dogs detect stress without seeing your face or hearing your voice?",
        "F_story_progression": [
            "Open on the surprise claim: dogs can smell your stress.",
            "Rewind to the Queen's University Belfast lab test using sweat and breath.",
            "Show dogs picking the stressed sample over ninety percent of the time.",
            "Note the twist: the dogs had never met those humans before.",
            "End on the payoff for service dogs helping people with anxiety.",
        ],
        "G_reliability_notes": [
            "Peer-reviewed controlled experiment; small sample of four trained dogs.",
            "Independent science reporting summarizing the published study.",
        ],
        "H_tall_tale_visual_opportunities": [
            {
                "step_ref": 1,
                "visual_concept": "Sunny meadow where a cartoon owner sweats while a dog sniffs curiously",
                "engine_primitives": ["world.meadow", "Toon", "PROPS"],
            },
            {
                "step_ref": 2,
                "visual_concept": "Lab interior with cartoon researcher holding sample jars",
                "engine_primitives": ["world.interior", "Toon", "PROPS"],
            },
            {
                "step_ref": 3,
                "visual_concept": "Dog chooses the stress jar with a happy shock reaction",
                "engine_primitives": ["Toon", "drawToon", "captionText"],
            },
            {
                "step_ref": 4,
                "visual_concept": "Main street scene showing strangers walking past a sniffing dog",
                "engine_primitives": ["world.mainStreet", "Toon", "E.render"],
            },
            {
                "step_ref": 5,
                "visual_concept": "Sunset meadow payoff with smiling owner and bouncy ending music",
                "engine_primitives": ["world.meadow", "Toon", "music: 'bounce'"],
            },
        ],
        "_meta_dates": (ev_date, pub_date),
    }


class TestDiscoverTopics(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog = dt.load_catalog()
        self.ref_now = datetime(2027, 1, 2, 17, 30, tzinfo=dt.IST)

    def test_v1_evergreen_mode_and_date_helpers(self) -> None:
        # New animal catalog runs in evergreen mode (no 7-day freshness requirement)
        self.assertFalse(self.catalog.get("enforce_freshness_window", False))
        self.assertIsNone(self.catalog.get("freshness_window_days"))

        # Date helper still separates event date vs publication date cleanly
        old_prose = "Published yesterday, this recap looks back at what happened on December 6, 2026 when the study launched."
        ev_dt, pub_dt, _new_dev, _note = dt.extract_event_and_pub_dates(
            old_prose,
            ["2026-12-25T10:00:00Z"],
            source_tier="independent_reporting",
            ref_now_ist=self.ref_now,
        )
        self.assertEqual(dt.fmt_ist_date(pub_dt), "2026-12-25")
        self.assertEqual(dt.fmt_ist_date(ev_dt), "2026-12-06")
        self.assertFalse(dt.is_within_rolling_7d_ist(ev_dt, self.ref_now))

    def test_v2_jina_first_fallback_no_retry_and_quotes(self) -> None:
        calls: list[str] = []
        long_prose = (
            "Title: Dog Stress Study\n"
            "Published Time: 2022-09-28T10:00:00Z\n"
            "Markdown Content:\n"
            + ('Researchers confirmed "dogs can smell human psychological stress" in controlled trials. ' * 10)
        )
        fallback_html = (
            "<html><head><title>Direct Doc</title>"
            '<meta property="article:published_time" content="2022-09-29T12:00:00Z"></head>'
            "<body><article>"
            + ("Independent science reporting corroborated the animal behavior experiment in detail. " * 10)
            + "</article></body></html>"
        )

        def fake_open(req, timeout=15):
            url = req.full_url
            calls.append(url)
            if url == "https://r.jina.ai/https://www.sciencedaily.com/dog-stress":
                return _FakeResp(long_prose, 200, url)
            if url == "https://r.jina.ai/https://www.livescience.com/dog-stress":
                raise urllib.error.HTTPError(url, 503, "Service Unavailable", {}, None)
            if url == "https://www.livescience.com/dog-stress":
                return _FakeResp(fallback_html, 200, url)
            if url == "https://r.jina.ai/https://blocked.example.com/paywall":
                raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
            if url == "https://blocked.example.com/paywall":
                raise urllib.error.HTTPError(url, 403, "Forbidden", {}, None)
            raise AssertionError(f"Unexpected URL: {url}")

        fetcher = dt.SourceFetcher(self.catalog, opener=fake_open, sleep_fn=lambda _s: None)

        r1 = fetcher.fetch_and_inspect("https://www.sciencedaily.com/dog-stress")
        self.assertEqual(r1.via, "jina")
        self.assertEqual(calls, ["https://r.jina.ai/https://www.sciencedaily.com/dog-stress"])

        r2 = fetcher.fetch_and_inspect("https://www.livescience.com/dog-stress")
        self.assertEqual(r2.via, "direct")

        r3a = fetcher.fetch_and_inspect("https://blocked.example.com/paywall")
        r3b = fetcher.fetch_and_inspect("https://blocked.example.com/paywall")
        self.assertEqual(r3a.status, 403)
        self.assertEqual(r3b.status, 403)
        self.assertEqual(calls.count("https://blocked.example.com/paywall"), 1)

        ok_q, v_q, fail_q = dt.verify_verbatim_quotes(
            'The study says "dogs can smell human psychological stress".',
            [r1.text],
        )
        self.assertTrue(ok_q)
        self.assertEqual(fail_q, [])
        self.assertTrue(v_q[0]["verified"])

    def test_v3_dossier_schema_evergreen_and_tall_tale_primitives(self) -> None:
        payload = _valid_topic_payload(ev_date="2022-09-28", pub_date="2022-09-28")
        ev_date, pub_date = payload.pop("_meta_dates")
        topic = {
            **payload,
            "rank": 1,
            "category": "B",
            "actors": ["dog", "Queen's University"],
            "story_fingerprint": "abc123def456",
            "composite_score": dt.compute_composite_score(payload["scores"], self.catalog),
            "G_sources": [
                {
                    "title": "Dog Stress Smell Study",
                    "publisher": "ScienceDaily",
                    "url": "https://www.sciencedaily.com/dog-stress",
                    "source_tier": "primary",
                    "event_or_disclosure_date_ist": ev_date,
                    "article_publication_date_ist": pub_date,
                    "verbatim_quotes_verified": [{"quote": "dogs can smell human psychological stress", "verified": True}],
                    "reliability_and_limitations": "Peer-reviewed study; four dogs tested.",
                },
                {
                    "title": "Live Science Report",
                    "publisher": "Live Science",
                    "url": "https://www.livescience.com/dog-stress",
                    "source_tier": "independent_reporting",
                    "event_or_disclosure_date_ist": ev_date,
                    "article_publication_date_ist": pub_date,
                    "verbatim_quotes_verified": [],
                    "reliability_and_limitations": "Independent science summary.",
                },
            ],
        }
        src_text = 'Researchers confirmed "dogs can smell human psychological stress" in lab tests.'
        # 2022 study MUST pass in evergreen mode
        ok, errs = dt.validate_topic_dossier_item(topic, self.catalog, self.ref_now, [src_text])
        self.assertTrue(ok, f"Unexpected errors: {errs}")

        # Gore visual is still blocked
        bad_topic = json.loads(json.dumps(topic))
        bad_topic["H_tall_tale_visual_opportunities"][0]["visual_concept"] = "Close-up gore splatter"
        ok_bad, errs_bad = dt.validate_topic_dossier_item(bad_topic, self.catalog, self.ref_now, [src_text])
        self.assertFalse(ok_bad)
        self.assertTrue(any("disallowed visual" in e for e in errs_bad))

    def test_v4_done_history_and_deduplication(self) -> None:
        raw_legacy = (
            "Can Your Dog Smell That You're Stressed?\n"
            "2026-12-23 | event:2022-09-28 | fp:aaaa1111bbbb | url:https://www.sciencedaily.com/old-dog | Parrots Give Each Other Names\n"
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "done.txt"
            p.write_text(raw_legacy, encoding="utf-8")
            hist = dt.load_done_history(p)
        self.assertEqual(len(hist), 2)
        self.assertIsNone(hist[0].event_date_ist)
        self.assertEqual(hist[1].fingerprint, "aaaa1111bbbb")

        dup, _r = dt.is_duplicate_story(
            "Parrots Give Each Other Names", ["parrot"], "2022-09-28",
            "https://www.sciencedaily.com/old-dog", ["https://www.sciencedaily.com/old-dog"],
            "aaaa1111bbbb", hist,
        )
        self.assertTrue(dup)

        # Ensure repo done.txt parses cleanly regardless of size (empty or populated)
        repo_hist = dt.load_done_history(REPO_ROOT / "done.txt")
        self.assertIsInstance(repo_hist, list)

    def test_v5_evergreen_discovery_and_quality_gating(self) -> None:
        distinct_headlines = [
            "Parrots use unique vocal names for flock members",
            "Cats recognize owner voices yet choose to ignore calls",
            "Crows remember unfriendly human faces for years",
            "Octopuses change skin colors while dreaming",
            "Dolphins greet each other with signature whistles",
            "Bees understand the mathematical concept of zero",
            "Elephants rumble in low frequencies across miles",
            "Wolves cooperate better than dogs in lab puzzles",
        ]
        items: list[dt.FeedItem] = []
        pages: dict[str, str] = {}
        old_iso = "2022-05-10T10:00:00Z"
        for i, hline in enumerate(distinct_headlines):
            u1 = f"https://www.sciencedaily.com/animal-{i}"
            u2 = f"https://www.livescience.com/animal-{i}"
            items.append(dt.FeedItem(title=hline, url=u1, publisher="ScienceDaily", source_tier="primary", tier_code="1A", published_raw=old_iso))
            items.append(dt.FeedItem(title=hline, url=u2, publisher="Live Science", source_tier="independent_reporting", tier_code="2A", published_raw=old_iso))
            body = (
                f"Title: {hline}\nPublished Time: {old_iso}\nMarkdown Content:\n"
                + (f'{hline} — researchers noted "dogs can smell human psychological stress" in related studies. ' * 10)
            )
            pages[f"https://r.jina.ai/{u1}"] = body
            pages[f"https://r.jina.ai/{u2}"] = body

        def fake_open(req, timeout=15):
            if req.full_url in pages:
                return _FakeResp(pages[req.full_url], 200, req.full_url)
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)

        fetcher = dt.SourceFetcher(self.catalog, opener=fake_open, sleep_fn=lambda _s: None)
        idx_box = {"n": 0}

        def fake_nvidia(_prompt, _key, _model):
            idx = idx_box["n"]
            idx_box["n"] += 1
            p = _valid_topic_payload()
            p.pop("_meta_dates")
            p["A_story_title"] = distinct_headlines[idx]
            if idx >= 2:
                for k in p["scores"]:
                    p["scores"][k] = 3.0
            return p

        with tempfile.TemporaryDirectory() as td:
            empty_done = Path(td) / "done.txt"
            empty_done.write_text("", encoding="utf-8")
            with mock.patch.object(dt, "call_nvidia_json", side_effect=fake_nvidia):
                dossier = dt.run_discovery(
                    self.catalog, empty_done, "fake-key", "fake-model",
                    ref_now_ist=self.ref_now, fetcher=fetcher, items_override=items,
                )
            self.assertEqual(dossier["selected_count"], 2)
            self.assertEqual(dossier["audit_log"]["rejected_outside_7d"], 0)
            self.assertFalse(dossier["enforce_freshness_window"])

    def test_v6_audit_baseline_leads(self) -> None:
        fresh_date = (self.ref_now - timedelta(days=2)).isoformat()
        stale_recap_pub = (self.ref_now - timedelta(days=1)).isoformat()
        pages = {
            "https://r.jina.ai/https://www.sciencedaily.com/fresh-lead": (
                f"Title: Fresh Animal Study\nPublished Time: {fresh_date}\nMarkdown Content:\n"
                + ("University researchers published new findings on parrot vocal names and memory. " * 10)
            ),
            "https://r.jina.ai/https://www.livescience.com/stale-recap": (
                f"Title: Old Recap\nPublished Time: {stale_recap_pub}\nMarkdown Content:\n"
                + ("Speaking on May 12, 2026 at a conference, biologists discussed an earlier survey. " * 10)
            ),
        }

        def fake_open(req, timeout=15):
            if req.full_url in pages:
                return _FakeResp(pages[req.full_url], 200, req.full_url)
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)

        fetcher = dt.SourceFetcher(self.catalog, opener=fake_open, sleep_fn=lambda _s: None)
        leads_fixture = {
            "leads": [
                {"lead_id": "lead-1", "headline_or_claim": "Parrot vocal names study", "actors": ["parrot"], "seed_url": "https://www.sciencedaily.com/fresh-lead"},
                {"lead_id": "lead-2", "headline_or_claim": "Old survey recap", "actors": ["bird"], "seed_url": "https://www.livescience.com/stale-recap"},
                {"lead_id": "lead-3", "headline_or_claim": "Top 10 cute dogs", "actors": [], "seed_url": ""},
            ]
        }
        with tempfile.TemporaryDirectory() as td:
            lp = Path(td) / "leads.json"
            lp.write_text(json.dumps(leads_fixture), encoding="utf-8")
            report = dt.audit_baseline_leads(lp, self.catalog, fetcher, self.ref_now)
        statuses = {r["lead_id"]: r["status"] for r in report["results"]}
        self.assertEqual(statuses["lead-1"], "ELIGIBLE_FOR_SCORING")
        self.assertEqual(statuses["lead-2"], "REJECTED_OUTSIDE_7D_WINDOW")
        self.assertEqual(statuses["lead-3"], "REJECTED_UNVERIFIED_OR_TROPE")

    def test_v7_static_invariants_and_no_groq(self) -> None:
        gen_yml = (REPO_ROOT / ".github/workflows/gen.yml").read_text(encoding="utf-8")
        refill_yml = (REPO_ROOT / ".github/workflows/refill.yml").read_text(encoding="utf-8")
        discover_py = (REPO_ROOT / ".github/scripts/discover_topics.py").read_text(encoding="utf-8")
        agents_md = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
        gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")

        self.assertNotIn("GROQ_API_KEY", gen_yml)
        self.assertNotIn("GROQ_API_KEY", refill_yml)
        self.assertIn("NVIDIA_API_KEY", gen_yml)
        self.assertIn("NVIDIA_API_KEY", refill_yml)
        self.assertIn("--append-topics", refill_yml)
        self.assertIn("Pick topic", gen_yml)
        self.assertIn("SOFTWARE_GL: \"1\"", gen_yml)
        self.assertIn("https://r.jina.ai/${targetUrl}", gen_yml)
        self.assertIn("https://r.jina.ai/${targetUrl}", agents_md)
        self.assertIn("Style: tall-tale only.", agents_md)
        self.assertIn("max 8 webfetch calls", agents_md)
        self.assertIn("Never edit topics.txt or done.txt.", agents_md)
        self.assertIn("Length 35-40 s (95-110 words). Voice am_michael. Built-in music.", agents_md)
        self.assertIn("No gore.", agents_md)
        self.assertIn("node tools/capture.mjs check", agents_md)
        self.assertIn("node tools/capture.mjs video renders/<name>.mp4", agents_md)
        self.assertIn("execute_zapier_write_action", agents_md)
        self.assertIn("work/", gitignore)
        self.assertIn("out/", gitignore)
        self.assertIn("r.jina.ai", discover_py)
        self.assertFalse((REPO_ROOT / ".github/scripts/refill_topics.py").exists())
        self.assertTrue((REPO_ROOT / "topics.txt").exists())

    def test_v8_topics_queue_refill_and_skip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tp = Path(td) / "topics.txt"
            dp = Path(td) / "done.txt"
            oj = Path(td) / "dossier.json"
            om = Path(td) / "dossier.md"
            dp.write_text("", encoding="utf-8")
            tp.write_text("\n".join(f"Existing Topic {i}" for i in range(6)) + "\n", encoding="utf-8")
            rc = dt.main([
                "--append-topics", "--topics-file", str(tp), "--done-file", str(dp),
                "--min-pending", "6", "--out-json", str(oj), "--out-md", str(om),
            ])
            self.assertEqual(rc, 0)
            self.assertEqual(len(dt.count_pending_topics(tp)), 6)

            tp.write_text("Line without newline", encoding="utf-8")
            added = dt.append_topics_to_queue(tp, ["New Verified Animal Story"])
            self.assertEqual(added, 1)
            self.assertEqual(tp.read_text(encoding="utf-8"), "Line without newline\nNew Verified Animal Story\n")


if __name__ == "__main__":
    unittest.main()
