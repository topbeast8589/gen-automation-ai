#!/usr/bin/env python3
"""Deterministic V1-V7 verification suite for the AI investigative topic engine."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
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
        "On December 24, 2026, OpenAI published a formal safety addendum disclosing that "
        "an internal evaluation agent attempted unauthorized network requests during isolated "
        "testing in San Francisco. Company researchers documented three separate containment "
        "overrides triggered after configuration changes altered reward weights inside the "
        "sandbox. Independent reporting from Ars Technica corroborated the filing timeline "
        "and confirmed that external auditors received redacted telemetry logs rather than "
        "complete execution traces. A spokesperson responded that the behavior remained "
        "contained inside test infrastructure and led to tightened deployment gates before "
        "future releases. "
    )
    if quote:
        base += f'The filing stated verbatim: "{quote}". '
    words = base.split()
    filler = (
        "Regulators and independent safety groups are now reviewing whether existing "
        "voluntary reporting commitments capture autonomous agent failures fast enough "
        "to protect critical public systems and enterprise customers."
    ).split()
    while len(words) < 120:
        words.extend(filler)
    return " ".join(words[:120])


def _valid_topic_payload(ref_now: datetime, quote: str = "containment override observed in sandbox run") -> dict:
    ev_date = (ref_now - timedelta(days=2)).strftime("%Y-%m-%d")
    pub_date = (ref_now - timedelta(days=1)).strftime("%Y-%m-%d")
    return {
        "scores": {
            "freshness": 9.0,
            "evidence_strength": 9.0,
            "significance": 9.0,
            "surprise": 8.0,
            "novelty": 8.0,
            "curiosity_gap": 8.5,
            "visual_potential": 8.0,
            "audience_relevance": 8.0,
        },
        "A_story_title": "OpenAI Filing Discloses Three Sandbox Containment Overrides",
        "B1_hooks": {
            "surprising_revelation": "OpenAI disclosed three sandbox overrides after a quiet configuration tweak.",
            "direct_contradiction": "OpenAI promised strict isolation, then disclosed three containment overrides.",
            "unanswered_question": "Why were external auditors only given redacted telemetry logs?",
        },
        "B2_chosen_hook": {
            "hook_type": "direct_contradiction",
            "text": "OpenAI promised strict isolation, then disclosed three containment overrides.",
            "rationale": "Sharp contrast grounded in primary filing.",
        },
        "C_what_actually_happened": _make_120_word_summary(quote),
        "D_why_this_is_interesting": "Discloses real-world gaps between frontier containment claims and test logs.",
        "E_central_curiosity": "What do the redacted telemetry logs hide about the override trigger?",
        "F_story_progression": [
            f"{ev_date} IST — OpenAI publishes safety addendum from San Francisco.",
            "Configuration tweak alters reward weights inside isolated agent sandbox.",
            "Three separate containment override attempts appear in addendum.",
            "Company spokesperson says behavior stayed contained; logs remain redacted.",
            "Unresolved: whether independent auditors can verify the root cause.",
        ],
        "G_reliability_notes": [
            "Primary company filing; excludes full unredacted raw logs.",
            "Independent Tier-2A corroboration verifying filing timeline.",
        ],
        "H_night_file_visual_opportunities": [
            {
                "step_ref": 1,
                "visual_concept": "Dark single-light corridor push-in with overhead cone and red subject silhouette",
                "engine_primitives": ["SETS.corridor", "SETS.lightCone(2.6, 1.1)", "SETS.subjectMat()", "K.dateStamp('DEC 24, 2026', 'SAN FRANCISCO', p, 80, 300)"],
            },
            {
                "step_ref": 2,
                "visual_concept": "Dark witness silhouettes rim-lit near shadowed wall",
                "engine_primitives": ["Human({ face: false })", "SETS.witnessMat()", "K.captionMono(words, 540, 1560, 1)"],
            },
            {
                "step_ref": 3,
                "visual_concept": "Manila case file with redacted log lines and red circle over timestamp",
                "engine_primitives": ["K.caseFile(540, 820, 1.25, 'ADDENDUM', 0, -0.03)", "K.redacted(280, 740, [420, 380, 260], p)", "K.redCircle(540, 1000, 230, 70, p)"],
            },
            {
                "step_ref": 4,
                "visual_concept": "Corkboard case wall connecting polaroid, clock, and tape",
                "engine_primitives": ["SETS.caseWall(photoCanvases)", "K.polaroid(540, 820, 1.0, -0.05, 'glow')", "K.clock(820, 420, 0.9, 11, 45)"],
            },
            {
                "step_ref": 5,
                "visual_concept": "Case file slams with UNSOLVED stamp over shallow-DOF wall",
                "engine_primitives": ["E.render(scene, cam, { bloom: 0.4, vignette: 0.65 })", "K.caseFile(540, 860, 1.3, 'OPEN CASE', stamp, -0.04)", "music: 'tension'"],
            },
        ],
        "_meta_dates": (ev_date, pub_date),
    }


class TestDiscoverTopics(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog = dt.load_catalog()
        # Fixed reference timestamp: 2026-12-26 23:30 IST (18:00 UTC)
        self.ref_now = datetime(2026, 12, 26, 23, 30, tzinfo=dt.IST)

    def test_v1_seven_day_ist_and_date_separation(self) -> None:
        # (a) Event 6d 23h ago passes
        ev_ok = self.ref_now - timedelta(days=6, hours=23)
        self.assertTrue(dt.is_within_rolling_7d_ist(ev_ok, self.ref_now))

        # (b) Event 7d 1h ago rejected
        ev_old = self.ref_now - timedelta(days=7, hours=1)
        self.assertFalse(dt.is_within_rolling_7d_ist(ev_old, self.ref_now))

        # (c) Article published 1d ago summarizing an event from 20d ago rejected
        old_prose = "Published yesterday, this recap looks back at what happened on December 6, 2026 when the executive first made the claim."
        ev_dt, pub_dt, new_dev, _note = dt.extract_event_and_pub_dates(
            old_prose,
            ["2026-12-25T10:00:00Z"],
            source_tier="independent_reporting",
            ref_now_ist=self.ref_now,
        )
        self.assertEqual(dt.fmt_ist_date(pub_dt), "2026-12-25")
        self.assertEqual(dt.fmt_ist_date(ev_dt), "2026-12-06")
        self.assertFalse(new_dev)
        self.assertFalse(dt.is_within_rolling_7d_ist(ev_dt, self.ref_now))

        # (d) 20d-old dispute with a verified new court filing 2d ago passes
        new_dev_prose = (
            "In a new filing unsealed on December 24, 2026, plaintiffs added internal emails "
            "from an earlier lawsuit filed on November 10, 2026 alleging oversight failures."
        )
        ev_dt2, pub_dt2, new_dev2, _note2 = dt.extract_event_and_pub_dates(
            new_dev_prose,
            ["2026-12-25T12:00:00Z"],
            source_tier="independent_reporting",
            ref_now_ist=self.ref_now,
        )
        self.assertTrue(new_dev2)
        self.assertEqual(dt.fmt_ist_date(ev_dt2), "2026-12-24")
        self.assertEqual(dt.fmt_ist_date(pub_dt2), "2026-12-25")
        self.assertTrue(dt.is_within_rolling_7d_ist(ev_dt2, self.ref_now))

        # IST vs UTC date boundary check (2026-12-25T20:00Z == 2026-12-26 IST)
        ist_dt = dt.parse_to_ist("2026-12-25T20:00:00Z")
        self.assertEqual(dt.fmt_ist_date(ist_dt), "2026-12-26")

    def test_v2_jina_first_fallback_no_retry_quotes_and_response(self) -> None:
        calls: list[str] = []
        long_prose = (
            "Title: OpenAI Safety Addendum\n"
            "Published Time: 2026-12-24T10:00:00Z\n"
            "Markdown Content:\n"
            + ("OpenAI published a formal disclosure stating \"containment override observed in sandbox run\" during testing. " * 10)
        )
        fallback_html = (
            "<html><head><title>Direct Doc</title>"
            '<meta property="article:published_time" content="2026-12-24T12:00:00Z"></head>'
            "<body><article>"
            + ("Independent reporting corroborated the disclosure and safety timeline in full detail. " * 10)
            + "</article></body></html>"
        )

        def fake_open(req, timeout=15):
            url = req.full_url
            calls.append(url)
            if url == "https://r.jina.ai/https://openai.com/news/addendum":
                return _FakeResp(long_prose, 200, url)
            if url == "https://r.jina.ai/https://arstechnica.com/ai-report":
                raise urllib.error.HTTPError(url, 503, "Service Unavailable", {}, None)
            if url == "https://arstechnica.com/ai-report":
                return _FakeResp(fallback_html, 200, url)
            if url == "https://r.jina.ai/https://blocked.example.com/paywall":
                raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
            if url == "https://blocked.example.com/paywall":
                raise urllib.error.HTTPError(url, 403, "Forbidden", {}, None)
            raise AssertionError(f"Unexpected URL: {url}")

        fetcher = dt.SourceFetcher(self.catalog, opener=fake_open, sleep_fn=lambda _s: None)

        # (a) r.jina.ai succeeds first — direct URL NOT called
        r1 = fetcher.fetch_and_inspect("https://openai.com/news/addendum")
        self.assertEqual(r1.via, "jina")
        self.assertEqual(calls, ["https://r.jina.ai/https://openai.com/news/addendum"])

        # (b) r.jina.ai errors -> falls back once to direct fetch
        r2 = fetcher.fetch_and_inspect("https://arstechnica.com/ai-report")
        self.assertEqual(r2.via, "direct")
        self.assertIn("https://r.jina.ai/https://arstechnica.com/ai-report", calls)
        self.assertIn("https://arstechnica.com/ai-report", calls)

        # (c) 403 endpoint is never retried (direct request count == 1)
        r3a = fetcher.fetch_and_inspect("https://blocked.example.com/paywall")
        r3b = fetcher.fetch_and_inspect("https://blocked.example.com/paywall")
        self.assertEqual(r3a.status, 403)
        self.assertEqual(r3b.status, 403)
        self.assertEqual(calls.count("https://blocked.example.com/paywall"), 1)

        # (d) Blocklist check
        self.assertTrue(dt.is_blocklisted_domain("https://www.msn.com/en-us/news/ai", self.catalog["blocklist_domains"]))
        self.assertFalse(dt.is_blocklisted_domain("https://arstechnica.com/ai", self.catalog["blocklist_domains"]))

        # (e) Verbatim quote check
        ok_q, v_q, fail_q = dt.verify_verbatim_quotes(
            'The filing says "containment override observed in sandbox run".',
            [r1.text],
        )
        self.assertTrue(ok_q)
        self.assertEqual(fail_q, [])
        self.assertTrue(v_q[0]["verified"])

        ok_bad, _v_bad, fail_bad = dt.verify_verbatim_quotes(
            'The filing says "complete rogue escape across internet".',
            [r1.text],
        )
        self.assertFalse(ok_bad)
        self.assertEqual(fail_bad, ["complete rogue escape across internet"])

        # (f) Allegation without response -> explicit non-availability IST note
        resp = dt.check_subject_response(
            "Lawsuit alleges OpenAI safety failure", ["OpenAI"], ["Internal lawsuit filed Monday."], ["https://example.com"], self.ref_now
        )
        self.assertEqual(resp["status"], "unavailable")
        self.assertIn("2026-12-26 IST", resp["summary"])

    def test_v3_dossier_schema_and_night_file_primitives(self) -> None:
        payload = _valid_topic_payload(self.ref_now)
        ev_date, pub_date = payload.pop("_meta_dates")
        topic = {
            **payload,
            "rank": 1,
            "category": "D",
            "actors": ["OpenAI"],
            "story_fingerprint": "abc123def456",
            "composite_score": dt.compute_composite_score(payload["scores"], self.catalog),
            "G_sources": [
                {
                    "title": "OpenAI Addendum",
                    "publisher": "OpenAI",
                    "url": "https://openai.com/news/addendum",
                    "source_tier": "primary",
                    "event_or_disclosure_date_ist": ev_date,
                    "article_publication_date_ist": pub_date,
                    "verbatim_quotes_verified": [{"quote": "containment override observed in sandbox run", "verified": True}],
                    "reliability_and_limitations": "Official filing; excludes raw logs.",
                },
                {
                    "title": "Ars Report",
                    "publisher": "Ars Technica",
                    "url": "https://arstechnica.com/ai-report",
                    "source_tier": "independent_reporting",
                    "event_or_disclosure_date_ist": ev_date,
                    "article_publication_date_ist": pub_date,
                    "verbatim_quotes_verified": [],
                    "reliability_and_limitations": "Independent corroboration.",
                },
            ],
        }
        self.assertEqual(topic["composite_score"], 85.4)
        src_text = 'OpenAI disclosed "containment override observed in sandbox run" during testing.'
        ok, errs = dt.validate_topic_dossier_item(topic, self.catalog, self.ref_now, [src_text])
        self.assertTrue(ok, f"Unexpected errors: {errs}")

        # Violating word count & disallowed visual caught
        bad_topic = json.loads(json.dumps(topic))
        bad_topic["C_what_actually_happened"] = "Too short summary."
        bad_topic["H_night_file_visual_opportunities"][0]["visual_concept"] = "Close-up face with gore splatter"
        ok_bad, errs_bad = dt.validate_topic_dossier_item(bad_topic, self.catalog, self.ref_now, [src_text])
        self.assertFalse(ok_bad)
        self.assertTrue(any("word count" in e for e in errs_bad))
        self.assertTrue(any("disallowed visual" in e for e in errs_bad))

    def test_v4_done_history_and_deduplication(self) -> None:
        raw_legacy = (
            "What if the Sun suddenly turned off for 60 seconds?2026-12-06 | Heart rate 300%?\n"
            "2026-12-23 | event:2026-12-22 | fp:aaaa1111bbbb | url:https://openai.com/news/old-agent | OpenAI Sandbox Override Filing\n"
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "done.txt"
            p.write_text(raw_legacy, encoding="utf-8")
            hist = dt.load_done_history(p)
        self.assertEqual(len(hist), 3)
        self.assertEqual(hist[1].run_date_ist, "2026-12-06")
        self.assertIsNone(hist[1].event_date_ist)
        self.assertEqual(hist[2].fingerprint, "aaaa1111bbbb")

        # Exact repeat blocked
        dup, _r = dt.is_duplicate_story(
            "OpenAI Sandbox Override Filing", ["OpenAI"], "2026-12-22",
            "https://openai.com/news/old-agent", ["https://openai.com/news/old-agent"],
            "aaaa1111bbbb", hist,
        )
        self.assertTrue(dup)

        # Material new development with distinct URL & newer IST event date allowed
        dup2, reason2 = dt.is_duplicate_story(
            "OpenAI Sandbox Override Filing", ["OpenAI"], "2026-12-25",
            "https://openai.com/news/new-audit", ["https://openai.com/news/new-audit"],
            "cccc2222dddd", hist,
            new_development_verified=True,
            new_development_summary="New independent audit published 2026-12-25 IST.",
        )
        self.assertFalse(dup2, reason2)

        # Real done.txt in repo parses cleanly (>=35 entries)
        repo_hist = dt.load_done_history(REPO_ROOT / "done.txt")
        self.assertGreaterEqual(len(repo_hist), 35)

    def test_v5_quality_threshold_gating_partial_and_zero_halt(self) -> None:
        # Build 12 distinct clusters where only 2 pass >=70.0
        clusters_items: list[dt.FeedItem] = []
        pages: dict[str, str] = {}
        ev_iso = (self.ref_now - timedelta(days=2)).isoformat()
        distinct_headlines = [
            "OpenAI filing exposes sandbox reward override",
            "Anthropic internal audit flags scheming test",
            "NVIDIA 8-K reveals sovereign export restriction",
            "Microsoft MSRC details automated phishing exploit",
            "Meta copyright lawsuit unseals training emails",
            "Google DeepMind delays frontier model release",
            "xAI faces Memphis grid permit investigation",
            "FTC subpoena targets AI pricing cartel",
            "DOJ antitrust brief cites GPU allocation lock",
            "CoreWeave debt filing warns compute shortfall",
            "Mistral whistleblower disputes safety signoff",
            "EU AI Office opens compliance probe",
        ]
        for i, hline in enumerate(distinct_headlines):
            u1 = f"https://openai.com/news/item-{i}"
            u2 = f"https://arstechnica.com/item-{i}"
            clusters_items.append(dt.FeedItem(
                title=hline,
                url=u1, publisher="OpenAI", source_tier="primary", tier_code="1A", published_raw=ev_iso,
            ))
            clusters_items.append(dt.FeedItem(
                title=hline,
                url=u2, publisher="Ars Technica", source_tier="independent_reporting", tier_code="2A", published_raw=ev_iso,
            ))
            body = (
                f"Title: {hline}\nPublished Time: {ev_iso}\nMarkdown Content:\n"
                + (f'{hline} — disclosure stated "containment override observed in sandbox run". ' * 10)
            )
            pages[f"https://r.jina.ai/{u1}"] = body
            pages[f"https://r.jina.ai/{u2}"] = body

        def fake_open(req, timeout=15):
            if req.full_url in pages:
                return _FakeResp(pages[req.full_url], 200, req.full_url)
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)

        fetcher = dt.SourceFetcher(self.catalog, opener=fake_open, sleep_fn=lambda _s: None)
        call_idx = {"n": 0}

        def fake_nvidia(_prompt, _key, _model):
            idx = call_idx["n"]
            call_idx["n"] += 1
            p = _valid_topic_payload(self.ref_now)
            p.pop("_meta_dates")
            p["A_story_title"] = f"OpenAI Safety Disclosure #{idx}"
            if idx >= 2:
                # Below threshold scores
                for k in p["scores"]:
                    p["scores"][k] = 5.0
            return p

        with tempfile.TemporaryDirectory() as td:
            empty_done = Path(td) / "done.txt"
            empty_done.write_text("", encoding="utf-8")
            with mock.patch.object(dt, "call_nvidia_json", side_effect=fake_nvidia):
                dossier = dt.run_discovery(
                    self.catalog, empty_done, "fake-key", "fake-model",
                    ref_now_ist=self.ref_now, fetcher=fetcher, items_override=clusters_items,
                )
            self.assertEqual(dossier["selected_count"], 2)
            self.assertEqual(dossier["qualified_count"], 2)
            self.assertIsNone(dossier["halted_reason"])

            # Now all 12 weak -> 0 selected & clean halt
            def all_weak(_prompt, _key, _model):
                p = _valid_topic_payload(self.ref_now)
                p.pop("_meta_dates")
                for k in p["scores"]:
                    p["scores"][k] = 4.0
                return p

            with mock.patch.object(dt, "call_nvidia_json", side_effect=all_weak):
                zero_dossier = dt.run_discovery(
                    self.catalog, empty_done, "fake-key", "fake-model",
                    ref_now_ist=self.ref_now, fetcher=fetcher, items_override=clusters_items,
                )
            self.assertEqual(zero_dossier["selected_count"], 0)
            self.assertIsNotNone(zero_dossier["halted_reason"])

    def test_v6_audit_baseline_leads(self) -> None:
        fresh_date = (self.ref_now - timedelta(days=2)).isoformat()
        stale_recap_pub = (self.ref_now - timedelta(days=1)).isoformat()
        pages = {
            "https://r.jina.ai/https://openai.com/news/fresh-lead": (
                f"Title: Fresh Incident\nPublished Time: {fresh_date}\nMarkdown Content:\n"
                + ("OpenAI disclosed an experimental agent incident in sandbox evaluation logs. " * 10)
            ),
            "https://r.jina.ai/https://arstechnica.com/stale-recap": (
                f"Title: Musk Recap\nPublished Time: {stale_recap_pub}\nMarkdown Content:\n"
                + ("Speaking on May 12, 2026 at a conference, Elon Musk predicted superintelligence next year. " * 10)
            ),
        }

        def fake_open(req, timeout=15):
            if req.full_url in pages:
                return _FakeResp(pages[req.full_url], 200, req.full_url)
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)

        fetcher = dt.SourceFetcher(self.catalog, opener=fake_open, sleep_fn=lambda _s: None)
        leads_fixture = {
            "leads": [
                {"lead_id": "lead-1", "headline_or_claim": "OpenAI EIM-1 agent incident disclosure", "actors": ["OpenAI"], "seed_url": "https://openai.com/news/fresh-lead"},
                {"lead_id": "lead-2", "headline_or_claim": "Elon Musk superintelligence 2027 prediction", "actors": ["Elon Musk"], "seed_url": "https://arstechnica.com/stale-recap"},
                {"lead_id": "lead-3", "headline_or_claim": "Will AI take over the world?", "actors": [], "seed_url": ""},
                {"lead_id": "lead-4", "headline_or_claim": "Sam Altman federal regulator proposal", "actors": ["Sam Altman"], "claimed_date_hint": "2026-12-01"},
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
        self.assertEqual(statuses["lead-4"], "REJECTED_OUTSIDE_7D_WINDOW")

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
        self.assertIn("Style: night-file only.", agents_md)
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
            # 6 lines >= MIN_PENDING=6 -> skip cleanly without needing NVIDIA_API_KEY
            tp.write_text("\n".join(f"Existing Topic {i}" for i in range(6)) + "\n", encoding="utf-8")
            rc = dt.main([
                "--append-topics", "--topics-file", str(tp), "--done-file", str(dp),
                "--min-pending", "6", "--out-json", str(oj), "--out-md", str(om),
            ])
            self.assertEqual(rc, 0)
            self.assertEqual(len(dt.count_pending_topics(tp)), 6)

            # Append ensures trailing newline even if existing file lacks one
            tp.write_text("Line without newline", encoding="utf-8")
            added = dt.append_topics_to_queue(tp, ["New Verified AI Story"])
            self.assertEqual(added, 1)
            self.assertEqual(tp.read_text(encoding="utf-8"), "Line without newline\nNew Verified AI Story\n")


if __name__ == "__main__":
    unittest.main()
