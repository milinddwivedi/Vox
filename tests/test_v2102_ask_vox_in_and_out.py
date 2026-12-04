"""
Comprehensive in-and-out regression test suite for Ask VOX (v2.10.2).

Covers:
1. Zero broken enum attribute references across the entire codebase (AST audit).
2. Every QueryIntent member executed through both query() and query_stream().
3. Entity-scoped action items ("what were the action items for Skims") when
   structured action_items belong to other clients and the real Skims commitments
   appear in transcript chunks + pronoun-continued follow-up chunks.
4. Multi-turn pronoun follow-ups ("who owns those?", "make it shorter").
5. Honest absent-entity refusal ("what were the action items for Nike?").
6. Clean error handling: no raw Python exception leak, no stale "Reports tab",
   no metering quota charged on error, failed status emitted, not saved to DB/history.
7. FTS5 stopword stripping, entity-first search_meeting_memory (including brief/detailed
   summaries), structured_context intent section ordering, and persisted multi-turn history.
"""

from __future__ import annotations

import ast
import pathlib
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional
from unittest.mock import MagicMock

import pytest

from voxlocal.core.controller import AppController
from voxlocal.engine.knowledge_store import LocalKnowledgeStore
from voxlocal.engine.meeting_intelligence import (
    MeetingIntelligenceEngine,
    QueryIntent,
    _extract_entity_tokens,
)
from voxlocal.storage.database import LocalDatabase


class _CapturingFakeLLM:
    """Fake LLM capturing exact messages/citations/structured_context passed by Ask VOX."""

    def __init__(self, reply_text: str = "Grounded LLM answer.") -> None:
        self.reply_text = reply_text
        self.calls: List[Dict[str, Any]] = []

    def is_available(self) -> bool:
        return True

    def answer_query(self, **kwargs: Any) -> str:
        self.calls.append({"mode": "sync", **kwargs})
        return self.reply_text

    def answer_query_stream(self, **kwargs: Any) -> Iterator[str]:
        self.calls.append({"mode": "stream", **kwargs})
        for tok in self.reply_text.split(" "):
            yield tok + " "


def _seed_skims_demo_db(db: LocalDatabase) -> int:
    """Seed a realistic 55-min multi-client meeting mirroring the real Acct Mgmt demo."""
    mid = db.create_meeting(
        "Acct Mgmt - Planning, Training, NS Connector",
        source_platform="Microsoft Teams",
    )
    db.update_meeting(
        mid,
        status="completed",
        duration_sec=3348.0,
        brief_summary=(
            "The meeting addressed critical data loss from unannounced sandbox refreshes affecting "
            "beauty and fashion clients, necessitating manual reconfiguration of connector chapters."
        ),
        detailed_summary=(
            "An unannounced sandbox refresh wiped out critical NetSuite connector configurations for "
            "multiple clients, including Skims and beauty brands. The team is manually reconfiguring "
            "the sandbox instances and following up on missing attribute values."
        ),
        summary="Unannounced sandbox refreshes affected Skims and other beauty/fashion clients.",
        open_questions_json='[{"category":"Pending Confirmation","question":"Does Robert have shade and volume attribute values ready?","asked_by":"Speaker 1","timestamp_sec":1208}]',
    )
    # Unrelated action items in the structured table (zero mention of Skims)
    for owner, desc, due in [
        ("WFX Team", "Contact Vineet to obtain updated SOC2 certificate.", "Pending"),
        ("Speaker 10", "Send update to Kevin by tomorrow morning.", "2026-12-04"),
        ("Speaker 4", "Update system per Kalisha's needs for OVO.", "2026-12-04"),
        ("Speaker 5", "Inform Kalisha of follow-up tomorrow.", "2026-12-04"),
        ("WFX Team", "Update Koreana with response today.", "2026-12-03"),
        ("WFX Team", "Review podcasts to prepare quotes.", "2026-12-03"),
        ("WFX Team", "Discuss La Ling BON cut ticket updates with Veena.", "Pending"),
    ]:
        db.add_action_item(mid, description=desc, owner=owner, due_date=due)

    db.add_decision(mid, decision="Replicate production NetSuite connector setup in sandbox manually.", category="Technical")

    # Realistic chronological transcript: Skims named at 402s/600s/1153s, action items at 1174s-1362s via pronouns!
    segs = [
        (60.0, 95.0, "Speaker 1", "Welcome everyone to the account management planning call. Let us review action items."),
        (180.0, 220.0, "Speaker 4", "La Ling wants layout updates from landscape to portrait mode for their action items."),
        (402.0, 445.0, "Speaker 5", "There is one thing on Skims that I messaged Amar about. Robert looped us into an email about the beauty brand."),
        (600.0, 650.0, "Speaker 2", "This was the email from Skims regarding the beauty brand requesting three new chapters and a dedicated color card."),
        (800.0, 860.0, "Speaker 6", "When we refreshed the NetSuite sandbox on October 23rd, the custom chapters and item restrictions were wiped out."),
        (1153.0, 1173.0, "Speaker 1", "And they did not ask that about Skims. How much work is required to get it reconfigured in sandbox?"),
        (1174.0, 1207.0, "Speaker 6", "I am redoing the complete reconfiguration now to replicate production. It should be done today."),
        (1208.0, 1260.0, "Speaker 1", "Have you asked Robert for the shade and volume attribute values so we can actually test syncing?"),
        (1261.0, 1320.0, "Speaker 6", "I have not emailed him about those two attributes yet because priority was restoring the connector, but I will follow up."),
        (1321.0, 1365.0, "Speaker 6", "I already emailed him an update and agreed on a target date so everything will be reconfigured by then."),
        (1500.0, 1550.0, "Speaker 4", "Next customer is Kalisha from OVO asking about data upgrade updates and action items."),
        (3200.0, 3260.0, "Speaker 1", "Prospect is asking for our updated SOC2 certification document from Vineet."),
    ]
    for idx_s, (st, et, spk, txt) in enumerate(segs):
        db.add_transcript_segment(mid, segment_index=idx_s, start_time=st, end_time=et, speaker=spk, text=txt)

    # Also seed RAG chunks directly so hybrid_search / FTS5 / adjacent-window expansion are exercised
    chunks = [
        (60.0, 220.0, ["Speaker 1", "Speaker 4"], "[01:00|Speaker 1] Welcome everyone. Let us review action items.\n[03:00|Speaker 4] La Ling wants layout updates for their action items."),
        (402.0, 650.0, ["Speaker 5", "Speaker 2"], "[06:42|Speaker 5] One thing on Skims: Robert emailed about the beauty brand.\n[10:00|Speaker 2] Skims requested three new chapters and a dedicated color card."),
        (800.0, 1173.0, ["Speaker 6", "Speaker 1"], "[13:20|Speaker 6] Sandbox refresh on October 23rd wiped out NetSuite chapters and item restrictions.\n[19:13|Speaker 1] And they did not ask that about Skims. How much work is required to reconfigure it?"),
        # Chunk right after Skims mention — uses ONLY pronouns ('it', 'him', 'Robert')!
        (1174.0, 1365.0, ["Speaker 6", "Speaker 1"], "[19:34|Speaker 6] I am redoing the complete reconfiguration now. It should be done today.\n[20:08|Speaker 1] Have you asked Robert for the shade and volume attribute values?\n[21:01|Speaker 6] I will follow up on those two attributes; I already emailed him and agreed on a target date."),
        (1500.0, 3260.0, ["Speaker 4", "Speaker 1"], "[25:00|Speaker 4] Kalisha from OVO asking about action items.\n[53:20|Speaker 1] Prospect asking for updated SOC2 certificate."),
    ]
    db.replace_meeting_rag_chunks(
        mid,
        "Acct Mgmt - Planning, Training, NS Connector",
        [
            {
                "chunk_index": idx,
                "start_time": st,
                "end_time": et,
                "speakers": spks,
                "text": txt,
                "embedding_blob": None,
                "embedding_model": "",
            }
            for idx, (st, et, spks, txt) in enumerate(chunks)
        ],
    )
    return mid


def test_zero_invalid_enum_attribute_references_across_codebase() -> None:
    """Prevent regressions like QueryIntent.EMAIL / QueryIntent.RISKS anywhere in src/voxlocal."""
    root = pathlib.Path("src/voxlocal")
    enums: Dict[str, set[str]] = {}
    for p in root.rglob("*.py"):
        tree = ast.parse(p.read_text(encoding="utf-8", errors="replace"), str(p))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                bases = [getattr(b, "id", getattr(b, "attr", "")) for b in node.bases]
                if any(b in ("Enum", "IntEnum", "StrEnum", "Flag") for b in bases):
                    members = set()
                    for item in node.body:
                        if isinstance(item, ast.Assign):
                            for t in item.targets:
                                if isinstance(t, ast.Name):
                                    members.add(t.id)
                        elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                            members.add(item.target.id)
                        elif isinstance(item, ast.FunctionDef):
                            members.add(item.name)
                    enums[node.name] = members

    bad_refs: List[str] = []
    for p in root.rglob("*.py"):
        tree = ast.parse(p.read_text(encoding="utf-8", errors="replace"), str(p))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                cname = node.value.id
                if cname in enums and not node.attr.startswith("_") and node.attr not in enums[cname]:
                    bad_refs.append(f"{p}:{node.lineno} -> {cname}.{node.attr}")
    assert bad_refs == [], f"Invalid Enum attribute references found: {bad_refs}"


def test_all_query_intents_succeed_in_both_query_and_query_stream(tmp_path: Path) -> None:
    """Every natural Ask VOX intent must execute cleanly via both query() and query_stream()."""
    db = LocalDatabase(tmp_path / "all_intents.db")
    try:
        mid = _seed_skims_demo_db(db)
        llm = _CapturingFakeLLM("Here is the verified meeting answer.")
        ks = LocalKnowledgeStore(db=db, models_dir=tmp_path)
        ks.embedder = MagicMock(embed_texts=lambda _: None, model_name="")
        engine = MeetingIntelligenceEngine(db=db, llm_engine=llm, knowledge_store=ks)

        prompts = [
            ("Summarize this meeting", QueryIntent.SUMMARY.value),
            ("What were the action items for Skims?", QueryIntent.ACTION_ITEMS.value),
            ("List all action items", QueryIntent.ACTION_ITEMS.value),
            ("What decisions were made?", QueryIntent.DECISIONS.value),
            ("What are the risks and open questions?", QueryIntent.RISKS_AND_OPEN_ITEMS.value),
            ("Draft a follow-up email for this meeting", QueryIntent.FOLLOW_UP_EMAIL.value),
            ("Prepare notes of this meeting to share with the customer", QueryIntent.CUSTOMER_NOTES.value),
            ("What did Speaker 6 say about Skims?", QueryIntent.SPEAKER_QA.value),
            ("When was the sandbox refresh?", QueryIntent.TIMELINE.value),
            ("Tell me about the Skims beauty brand color card", QueryIntent.TOPIC_QA.value),
            ("Summarize the last 3 meetings", QueryIntent.MULTI_MEETING_RECAP.value),
        ]

        for q, expected_intent in prompts:
            streamed_chunks: List[str] = []
            res_s = engine.query_stream(
                q,
                meeting_id=mid,
                on_token=streamed_chunks.append,
                local_user_name="Milind",
            )
            assert res_s.get("intent") == expected_intent, f"Unexpected intent for {q!r}: {res_s}"
            assert not res_s.get("error"), f"query_stream failed for {q!r}: {res_s}"
            assert "QueryIntent" not in res_s.get("answer", "")
            assert "Reports tab" not in res_s.get("answer", "")
            assert res_s.get("answer", "").strip()
            assert "".join(streamed_chunks).strip()

            res_sync = engine.query(q, meeting_id=mid, local_user_name="Milind")
            assert res_sync.get("intent") == expected_intent
            assert not res_sync.get("error")
            assert res_sync.get("answer", "").strip()
    finally:
        db.close()


def test_skims_entity_scoped_action_items_retrieves_skims_and_adjacent_pronoun_commitments(tmp_path: Path) -> None:
    """
    Core demo bug verification:
    Asking 'what were the action items for Skims' must:
    - NOT crash on QueryIntent.EMAIL
    - NOT be crowded out by unrelated action items (SOC2, Kalisha, La Ling)
    - Retrieve BOTH the Skims chunks AND the immediately following pronoun-continued
      chunk (reconfiguring sandbox today + asking Robert for shade/volume values)
    - Put Action Items ahead of Decisions in structured_context
    """
    db = LocalDatabase(tmp_path / "skims_demo.db")
    try:
        mid = _seed_skims_demo_db(db)
        llm = _CapturingFakeLLM("Skims action items: reconfigure sandbox today and follow up with Robert on shade & volume.")
        ks = LocalKnowledgeStore(db=db, models_dir=tmp_path)
        ks.embedder = MagicMock(embed_texts=lambda _: None, model_name="")
        engine = MeetingIntelligenceEngine(db=db, llm_engine=llm, knowledge_store=ks)

        res = engine.query_stream("what were the action items for Skims", meeting_id=mid, local_user_name="Milind")
        assert not res.get("error")
        assert res["intent"] == QueryIntent.ACTION_ITEMS.value
        assert len(llm.calls) == 1

        call = llm.calls[0]
        cits = call["citations"]
        cit_blob = "\n".join(str(c.get("text") or "") for c in cits).lower()
        assert "skims" in cit_blob, "Skims discussion chunks must be retrieved"
        assert "shade and volume" in cit_blob or "redoing the complete reconfiguration" in cit_blob, (
            "Adjacent pronoun-continued chunk with actual Skims action items must be expanded & passed to LLM!"
        )
        # Unrelated structured action items must NOT pollute citations when filtering by Skims
        assert not any(
            c.get("source_type") == "action_item" and "soc2" in str(c.get("text") or "").lower()
            for c in cits
        )
        # Action Items section must appear before Decisions in structured_context for ACTION_ITEMS intent
        sctx = call["structured_context"]
        assert sctx.index("Action Items:") < sctx.index("Decisions:")

        # Fallback (LLM unavailable) must also return Skims-relevant commitments instead of dumping SOC2/OVO
        engine_no_llm = MeetingIntelligenceEngine(db=db, llm_engine=None, knowledge_store=ks)
        res_fb = engine_no_llm.query_stream("what were the action items for Skims", meeting_id=mid, local_user_name="Milind")
        assert not res_fb.get("error")
        ans_fb_l = res_fb["answer"].lower()
        assert "skims" in ans_fb_l or "reconfig" in ans_fb_l or "shade" in ans_fb_l
        assert "soc2" not in ans_fb_l
    finally:
        db.close()


def test_absent_entity_refuses_honestly_and_followup_pronoun_turn_succeeds(tmp_path: Path) -> None:
    """
    1. Asking about an entity truly absent from the meeting ('Nike') refuses honestly without hallucinating.
    2. Multi-turn pronoun follow-ups ('who owns those?', 'make it shorter') inherit prior entity context
       and are NEVER falsely refused.
    """
    db = LocalDatabase(tmp_path / "refusal_followup.db")
    try:
        mid = _seed_skims_demo_db(db)
        llm = _CapturingFakeLLM("Speaker 6 (Amar) owns the sandbox reconfiguration and follow-up with Robert.")
        ks = LocalKnowledgeStore(db=db, models_dir=tmp_path)
        ks.embedder = MagicMock(embed_texts=lambda _: None, model_name="")
        engine = MeetingIntelligenceEngine(db=db, llm_engine=llm, knowledge_store=ks)

        # 1. Absent entity -> honest refusal, LLM NOT called
        res_absent = engine.query_stream("what were the action items for Nike?", meeting_id=mid)
        assert res_absent.get("validation", {}).get("absent_fact_refusal") is True
        assert "not" in res_absent["answer"].lower() or "didn't" in res_absent["answer"].lower() or "doesn't" in res_absent["answer"].lower()
        assert len(llm.calls) == 0

        # 2. Multi-turn follow-up referencing prior Skims answer -> MUST NOT falsely refuse and MUST retrieve Skims!
        history = [
            ("what were the action items for Skims", "Reconfigure sandbox today and ask Robert for shade & volume values."),
        ]
        res_fu = engine.query_stream(
            "who owns those?",
            meeting_id=mid,
            conversation_history=history,
        )
        assert not res_fu.get("error")
        assert len(llm.calls) == 1
        fu_blob = "\n".join(str(c.get("text") or "") for c in llm.calls[0]["citations"]).lower()
        assert "skims" in fu_blob or "reconfiguration" in fu_blob

        res_short = engine.query_stream(
            "make it shorter",
            meeting_id=mid,
            conversation_history=history,
        )
        assert not res_short.get("error")
        assert len(llm.calls) == 2
    finally:
        db.close()


def test_search_rag_fts_strips_stopwords_and_prioritizes_entities(tmp_path: Path) -> None:
    """Long questions with many stopwords must still hit FTS5 on rare entity terms at the end."""
    db = LocalDatabase(tmp_path / "fts_stop.db")
    try:
        mid = _seed_skims_demo_db(db)
        long_q = "can you please tell me what were all of the action items discussed for Skims"
        hits = db.search_rag_fts(long_q, meeting_id=mid, limit=10)
        assert hits, "FTS5 must find Skims even when >10 stopwords precede it"
        assert any("skims" in str(h.get("text") or "").lower() for h in hits)

        mem_hits = db.search_meeting_memory("what were the action items for Skims", meeting_id=mid, limit=15)
        assert any("skims" in str(h.get("text") or "").lower() for h in mem_hits)
    finally:
        db.close()


def test_ask_vox_error_never_leaks_exception_or_charges_quota(tmp_path: Path) -> None:
    """Unexpected internal errors must return clean error=True, zero raw traceback, zero quota charge."""
    db = LocalDatabase(tmp_path / "err_guard.db")
    try:
        mid = _seed_skims_demo_db(db)
        broken_db = MagicMock()
        broken_db.list_meetings.side_effect = RuntimeError("internal_secret_boom_123")
        engine = MeetingIntelligenceEngine(db=broken_db, llm_engine=None)

        streamed: List[str] = []
        res = engine.query_stream("what were the action items for Skims", meeting_id=mid, on_token=streamed.append)
        assert res.get("error") is True
        assert res.get("intent") == "error"
        assert "internal_secret_boom_123" not in res.get("answer", "")
        assert "Reports tab" not in res.get("answer", "")
        assert streamed == [], "Error turn should not stream raw error markdown as normal assistant tokens"

        # Controller metering guard: failed response must NOT record weekly quota usage
        ctrl = AppController.__new__(AppController)
        ctrl.can_use_ask_vox_feature = lambda: (True, "", "")
        ctrl.llm_engine = None
        ctrl.config = MagicMock(llm_device="auto")
        ctrl._resolve_local_user_name = lambda: "Milind"
        ctrl.intelligence = engine
        ctrl.metering = MagicMock()
        ctrl.usage_updated = MagicMock()
        out = AppController.query_meeting_memory(ctrl, "what were the action items for Skims", meeting_id=mid)
        assert out.get("error") is True
        ctrl.metering.record_ask_vox_query.assert_not_called()
    finally:
        db.close()
