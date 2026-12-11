"""Focused regression tests for RECALL v3.1.5 quality & retrieval remediation.

Covers all eight verification areas (A-H):
  A. Custom instruction enforcement regardless of candidate count / agreement
  B. Semantic no-match abstention and gated ranking bonuses
  C. Compaction fidelity beyond 500 chars and multi-section semantic indexing
  D. Consistent historical (SUPERSEDED/ARCHIVED) & DELETED filtering
  E. Consistent project vs global scope handling across structured & semantic paths
  F. Multi-clause negation and instruction-matching precision
  G. Explicit conflict / Ollama abstention propagation into AssembledContext
  H. Stopword-clean keyword matching and identifier tokenization
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from contracts.base import (
    ConflictResolutionStatus,
    MemoryStatus,
    Result,
    Scope,
)
from contracts.capture import CaptureEventRequest
from contracts.conflict import (
    ConflictCandidate,
    ConflictResolutionRequest,
)
from contracts.instruction import CustomInstructionCreateRequest
from contracts.memory import Memory, MemoryCreateRequest, MemoryUpdateRequest
from contracts.project import ProjectCreateRequest
from contracts.retrieval import (
    CompactRequest,
    ContextAssemblyRequest,
    RetrievalRequest,
)
from database.config import DatabaseConfig
from database.connection import get_connection
from database.schema.ddl import SCHEMA_VERSION
from intelligence.conflict import DefaultConflictResolver
from intelligence.embeddings import EmbeddingConfig, SentenceTransformerEmbeddingService
from intelligence.retrieval import DefaultRetrievalService
from recall_core.bootstrap import create_memory_manager
import recall_mcp.server as mcp_server
from scripts.verify_and_repair_chroma import inspect_consistency, repair_with_backup


class _FailingLocalAdapter:
    def arbitrate(self, context):
        raise RuntimeError("Local Ollama daemon unavailable")


class _AbstainingLocalAdapter:
    def arbitrate(self, context):
        return {"outcome": "abstained", "reason": "Insufficient deterministic certainty"}


@pytest.fixture(scope="module")
def shared_real_embedder():
    cfg = EmbeddingConfig.from_env()
    svc = SentenceTransformerEmbeddingService(cfg)
    warm = svc.warmup()
    assert warm.success, f"Local embedding warmup failed: {warm.error}"
    return cfg, svc


def _isolated_manager(tmp_path, name: str, shared_real_embedder=None):
    cfg = DatabaseConfig.from_path(tmp_path / f"{name}.sqlite3")
    if shared_real_embedder is not None:
        emb_cfg, emb_svc = shared_real_embedder
        return create_memory_manager(
            cfg,
            embedding_config=emb_cfg,
            embedding_service=emb_svc,
        )
    return create_memory_manager(cfg)


# ---------------------------------------------------------------------------
# A / F / G: Custom Instruction Enforcement, Multi-Clause Negation & Abstention
# ---------------------------------------------------------------------------


def test_a_single_active_memory_violating_instruction_is_blocked(tmp_path, shared_real_embedder):
    mgr = _isolated_manager(tmp_path, "single_bypass", shared_real_embedder)
    try:
        proj = mgr.create_project(ProjectCreateRequest(name="SingleBypass")).value
        mgr.create_instruction(
            CustomInstructionCreateRequest(
                scope=Scope.PROJECT,
                project_id=proj.id,
                content="Never use PostgreSQL for canonical data storage.",
            )
        )
        violating = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                memory_type="decision",
                provenance="agent_inferred",
                content="Use PostgreSQL for canonical data storage.",
            )
        ).value

        ctx = mgr.assemble_context(
            ContextAssemblyRequest(project_id=proj.id, query="canonical data storage")
        )
        assert ctx.success, ctx.error
        active_ids = {m.id for m in ctx.value.active_memories}
        assert violating.id not in active_ids
        assert len(ctx.value.conflict_resolutions) >= 1
        assert ctx.value.conflict_resolutions[0].has_unresolved()
        assert any(
            c.id == violating.id for c in ctx.value.conflict_resolutions[0].unresolved_candidates
        )
    finally:
        mgr.close()


def test_a_two_agreeing_violating_memories_both_blocked(tmp_path, shared_real_embedder):
    mgr = _isolated_manager(tmp_path, "agreeing_bypass", shared_real_embedder)
    try:
        proj = mgr.create_project(ProjectCreateRequest(name="AgreeBypass")).value
        mgr.create_instruction(
            CustomInstructionCreateRequest(
                scope=Scope.PROJECT,
                project_id=proj.id,
                content="Never use PostgreSQL for storage.",
            )
        )
        m1 = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                provenance="agent_inferred",
                content="Use PostgreSQL for primary storage.",
            )
        ).value
        m2 = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                provenance="agent_inferred",
                content="Choose PostgreSQL for durable persistence storage.",
            )
        ).value

        ctx = mgr.assemble_context(
            ContextAssemblyRequest(project_id=proj.id, query="primary storage")
        )
        assert ctx.success, ctx.error
        active_ids = {m.id for m in ctx.value.active_memories}
        assert m1.id not in active_ids
        assert m2.id not in active_ids
        assert len(ctx.value.conflict_resolutions) >= 1
        assert ctx.value.conflict_resolutions[0].has_unresolved()
    finally:
        mgr.close()


def test_f_multi_clause_negation_keeps_sqlite_and_blocks_postgresql(tmp_path, shared_real_embedder):
    mgr = _isolated_manager(tmp_path, "multiclause", shared_real_embedder)
    try:
        proj = mgr.create_project(ProjectCreateRequest(name="MultiClause")).value
        mgr.create_instruction(
            CustomInstructionCreateRequest(
                scope=Scope.PROJECT,
                project_id=proj.id,
                content="Never use PostgreSQL for canonical data storage; always use SQLite.",
            )
        )
        violating = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                provenance="agent_inferred",
                content="Use PostgreSQL for canonical data storage.",
            )
        ).value
        compliant = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                provenance="agent_inferred",
                content="Use SQLite for canonical data storage.",
            )
        ).value
        orthogonal = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                provenance="user_explicit",
                content="Use Tailwind CSS high contrast dark tokens for the dashboard.",
            )
        ).value

        ctx = mgr.assemble_context(
            ContextAssemblyRequest(project_id=proj.id, query="canonical data storage")
        )
        assert ctx.success, ctx.error
        active_ids = {m.id for m in ctx.value.active_memories}
        assert violating.id not in active_ids
        assert compliant.id in active_ids
        assert orthogonal.id in active_ids
        assert any(m.id == compliant.id for m in ctx.value.resolved_memories)
        assert len(ctx.value.conflict_resolutions) >= 1
    finally:
        mgr.close()


def test_g_unresolved_conflict_and_adapter_abstention_stay_visible(tmp_path, shared_real_embedder):
    mgr = _isolated_manager(tmp_path, "abstention_prop", shared_real_embedder)
    try:
        proj = mgr.create_project(ProjectCreateRequest(name="AbstainProp")).value
        m1 = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                provenance="agent_inferred",
                content="Use Redis for local session cache.",
            )
        ).value
        m2 = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                provenance="agent_inferred",
                content="Use SQLite for local session cache.",
            )
        ).value
        # Give both equal-authority inferred records identical timestamps so
        # deterministic precedence ties and requires local arbitration / abstention.
        conn = mgr._uow._ensure_connection()
        conn.execute(
            "UPDATE memories SET updated_at = ? WHERE memory_id IN (?, ?)",
            ("2026-01-01T00:00:00+00:00", str(m1.id), str(m2.id)),
        )
        conn.commit()

        # Keep unit test deterministic even if a local Ollama daemon is running.
        mgr._conflict_service._resolver._llm_adapter = _FailingLocalAdapter()

        ctx = mgr.assemble_context(
            ContextAssemblyRequest(project_id=proj.id, query="local session cache")
        )
        assert ctx.success, ctx.error
        assert len(ctx.value.conflict_resolutions) == 1
        resolution = ctx.value.conflict_resolutions[0]
        assert resolution.has_unresolved()
        assert resolution.status in {
            ConflictResolutionStatus.UNRESOLVED,
            ConflictResolutionStatus.ABSTAINED,
        }
        assert {c.id for c in resolution.unresolved_candidates} >= {m1.id, m2.id}

        # Direct resolver check with explicit abstaining/failing LLM adapters
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        m1_tied = Memory(**{**m1.__dict__, "updated_at": now, "created_at": now})
        m2_tied = Memory(**{**m2.__dict__, "updated_at": now, "created_at": now})
        c1 = ConflictCandidate(id=m1.id, memory=m1_tied, created_at=now, updated_at=now)
        c2 = ConflictCandidate(id=m2.id, memory=m2_tied, created_at=now, updated_at=now)
        for adapter in (_FailingLocalAdapter(), _AbstainingLocalAdapter()):
            resolver = DefaultConflictResolver(llm_adapter=adapter)
            res = resolver.resolve(ConflictResolutionRequest(candidates=[c1, c2]))
            assert res.success
            assert res.value.status in {
                ConflictResolutionStatus.UNRESOLVED,
                ConflictResolutionStatus.ABSTAINED,
            }
            assert {c.id for c in res.value.unresolved_candidates} == {m1.id, m2.id}
    finally:
        mgr.close()


# ---------------------------------------------------------------------------
# B / H: No-Match Abstention, Threshold Calibration & Stopwords
# ---------------------------------------------------------------------------


def test_b_h_no_match_abstention_and_stopword_insensitivity(tmp_path, shared_real_embedder):
    mgr = _isolated_manager(tmp_path, "nomatch", shared_real_embedder)
    try:
        proj = mgr.create_project(ProjectCreateRequest(name="NoMatchProj")).value
        memories_text = [
            "SQLite WAL mode uses BEGIN IMMEDIATE transactions for canonical persistence.",
            "ChromaDB is a derived semantic index rebuildable via rebuild_semantic_index() when SQLite is intact.",
            "The React dashboard uses solid black, white, and dark grey Tailwind CSS theme tokens.",
            "DefaultRetrievalService combines SQLiteMemoryRepository structured search with vector hits.",
            "CaptureService executes redact_secrets fail-closed before saving inferred events.",
        ]
        for idx, text in enumerate(memories_text):
            mgr.create_memory(
                MemoryCreateRequest(
                    project_id=proj.id,
                    scope=Scope.PROJECT,
                    provenance="user_explicit" if idx % 2 == 0 else "agent_inferred",
                    content=text,
                )
            )

        negative_queries = [
            "quantum chromodynamics lattice gauge theory",
            "recipe for sourdough cinnamon rolls with cream cheese frosting",
            "medieval feudal taxation in eleventh century Normandy",
            "Kubernetes HorizontalPodAutoscaler custom metrics YAML manifest",
            "for the and of in with to",
        ]
        for q in negative_queries:
            res = mgr.retrieve(RetrievalRequest(query=q, project_id=proj.id, limit=5))
            assert res.success, res.error
            assert res.value.memories == [], f"Expected abstention for {q!r}, got {[m.content for m in res.value.memories]}"
            assert res.value.total_found == 0
            assert res.value.abstained is True

        # Stopword keyword similarity helper check
        kw_stop = DefaultRetrievalService._keyword_similarity(
            "recipe for sourdough rolls",
            "SQLite WAL mode uses BEGIN IMMEDIATE transactions for canonical persistence.",
        )
        assert kw_stop == 0.0

        # Positive controls must still pass cleanly
        pos_paraphrase = mgr.retrieve(
            RetrievalRequest(
                query="high contrast dark web interface styling",
                project_id=proj.id,
                limit=5,
            )
        )
        assert pos_paraphrase.success and pos_paraphrase.value.memories
        assert "React dashboard" in pos_paraphrase.value.memories[0].content
        assert pos_paraphrase.value.abstained is False

        pos_ident = mgr.retrieve(
            RetrievalRequest(
                query="DefaultRetrievalService",
                project_id=proj.id,
                limit=5,
            )
        )
        assert pos_ident.success and pos_ident.value.memories
        assert "DefaultRetrievalService" in pos_ident.value.memories[0].content
    finally:
        mgr.close()


# ---------------------------------------------------------------------------
# C: Compaction Fidelity > 500 chars & Post-Compaction Recovery
# ---------------------------------------------------------------------------


def test_c_compaction_preserves_tail_constraints_identifiers_and_retrieval(tmp_path, shared_real_embedder):
    mgr = _isolated_manager(tmp_path, "compact_fidelity", shared_real_embedder)
    try:
        proj = mgr.create_project(ProjectCreateRequest(name="CompactFidelity")).value
        lead = (
            "Architecture Overview: RECALL stores durable project knowledge in SQLite and maintains a "
            "derived vector index inside ChromaDB for semantic similarity lookup across sessions. "
        )
        repeated_filler = (
            "Standard background telemetry and routine debug formatting apply consistently across modules. " * 6
        )
        critical_tail = (
            "CRITICAL_REBUILD_PRECONDITION: Deleting the ChromaDB directory is ONLY safe when canonical "
            "recall.sqlite3 passes PRAGMA integrity_check and rebuild_semantic_index() runs cleanly. "
            "EXACT_TOKEN: REBUILD_GUARD_TOKEN_V315."
        )
        long_mem = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                memory_type="architecture",
                provenance="agent_inferred",
                content=lead + repeated_filler + critical_tail,
            )
        ).value

        # Add extra memories so compacted summary crosses >256 tokens and multiple entries
        extra_topics = [
            f"Auxiliary subsystem note {i}: component_{i} uses RetryPolicy_{i} because backoff prevents storms."
            for i in range(6)
        ]
        for text in extra_topics:
            mgr.create_memory(
                MemoryCreateRequest(
                    project_id=proj.id,
                    scope=Scope.PROJECT,
                    provenance="agent_inferred",
                    content=text,
                )
            )

        compact_res = mgr.compact(CompactRequest(project_id=proj.id, max_active_memories=1))
        assert compact_res.success, compact_res.error
        assert compact_res.value.summary_id is not None

        summary = mgr.get_memory(compact_res.value.summary_id).value
        assert summary is not None
        assert "CRITICAL_REBUILD_PRECONDITION" in summary.content
        assert "REBUILD_GUARD_TOKEN_V315" in summary.content
        assert "rebuild_semantic_index()" in summary.content
        assert "PRAGMA integrity_check" in summary.content
        # Filler repetition should be deduplicated/condensed rather than bloated verbatim
        assert summary.content.count("Standard background telemetry") <= 1

        # Exact token active retrieval (include_historical=False) hits compacted summary, NOT superseded source
        active_token_hit = mgr.retrieve(
            RetrievalRequest(
                query="REBUILD_GUARD_TOKEN_V315",
                project_id=proj.id,
                include_historical=False,
                limit=5,
            )
        )
        assert active_token_hit.success
        active_ids = [m.id for m in active_token_hit.value.memories]
        assert summary.id in active_ids
        assert long_mem.id not in active_ids

        # Natural-language active semantic query also finds the compacted condition
        active_sem_hit = mgr.retrieve(
            RetrievalRequest(
                query="When is deleting the ChromaDB directory safe during rebuild?",
                project_id=proj.id,
                include_historical=False,
                use_structured=False,
                limit=5,
            )
        )
        assert active_sem_hit.success
        assert summary.id in {m.id for m in active_sem_hit.value.memories}
    finally:
        mgr.close()


# ---------------------------------------------------------------------------
# D / E: Historical Filtering, Deleted Exclusion & Global/Project Consistency
# ---------------------------------------------------------------------------


def test_d_e_historical_global_and_deleted_consistency_across_paths(tmp_path, shared_real_embedder):
    mgr = _isolated_manager(tmp_path, "hist_global", shared_real_embedder)
    try:
        proj_a = mgr.create_project(ProjectCreateRequest(name="ProjA")).value
        proj_b = mgr.create_project(ProjectCreateRequest(name="ProjB")).value

        m_active = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj_a.id,
                scope=Scope.PROJECT,
                content="ProjA uses DefaultRetrievalService with snake_case helper search_semantic.",
            )
        ).value
        m_superseded = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj_a.id,
                scope=Scope.PROJECT,
                content="Legacy PySide6 client once called DefaultRetrievalService during startup.",
            )
        ).value
        mgr.update_memory(m_superseded.id, MemoryUpdateRequest(status=MemoryStatus.SUPERSEDED))

        m_archived = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj_a.id,
                scope=Scope.PROJECT,
                content="Archived prototype note referencing DefaultRetrievalService.",
            )
        ).value
        mgr.update_memory(m_archived.id, MemoryUpdateRequest(status=MemoryStatus.ARCHIVED))

        m_deleted = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj_a.id,
                scope=Scope.PROJECT,
                content="Deleted secret record referencing DefaultRetrievalService.",
            )
        ).value
        mgr.delete_memory(m_deleted.id)

        m_global = mgr.create_memory(
            MemoryCreateRequest(
                project_id=None,
                scope=Scope.GLOBAL,
                content="Global DefaultRetrievalService policy applies across all projects.",
            )
        ).value
        m_other_proj = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj_b.id,
                scope=Scope.PROJECT,
                content="ProjB private DefaultRetrievalService note must remain isolated.",
            )
        ).value

        for use_struct, use_sem in [(True, False), (False, True), (True, True)]:
            # 1. include_historical=False, include_global=True
            r_active_global = mgr.retrieve(
                RetrievalRequest(
                    query="DefaultRetrievalService",
                    project_id=proj_a.id,
                    include_historical=False,
                    include_global=True,
                    use_structured=use_struct,
                    use_semantic=use_sem,
                    limit=10,
                )
            ).value
            ids_ag = {m.id for m in r_active_global.memories}
            assert m_active.id in ids_ag
            assert m_global.id in ids_ag, f"Missing global memory in mode struct={use_struct}, sem={use_sem}"
            assert m_superseded.id not in ids_ag
            assert m_archived.id not in ids_ag
            assert m_deleted.id not in ids_ag
            assert m_other_proj.id not in ids_ag

            # 2. include_global=False excludes global memory consistently
            r_no_global = mgr.retrieve(
                RetrievalRequest(
                    query="DefaultRetrievalService",
                    project_id=proj_a.id,
                    include_historical=False,
                    include_global=False,
                    use_structured=use_struct,
                    use_semantic=use_sem,
                    limit=10,
                )
            ).value
            ids_ng = {m.id for m in r_no_global.memories}
            assert m_active.id in ids_ng
            assert m_global.id not in ids_ng
            assert m_other_proj.id not in ids_ng

        # 3. include_historical=True surfaces superseded/archived on structured/hybrid WITHOUT leaking deleted or proj_b
        r_hist = mgr.retrieve(
            RetrievalRequest(
                query="DefaultRetrievalService",
                project_id=proj_a.id,
                include_historical=True,
                include_global=True,
                use_structured=True,
                use_semantic=True,
                limit=10,
            )
        ).value
        ids_h = {m.id for m in r_hist.memories}
        assert {m_active.id, m_superseded.id, m_archived.id, m_global.id} <= ids_h
        assert m_deleted.id not in ids_h
        assert m_other_proj.id not in ids_h

        # 4. Natural-language multi-word structured search (no exact literal substring)
        r_multi = mgr.retrieve(
            RetrievalRequest(
                query="PySide6 startup legacy DefaultRetrievalService",
                project_id=proj_a.id,
                include_historical=True,
                use_structured=True,
                use_semantic=False,
                limit=10,
            )
        ).value
        assert m_superseded.id in {m.id for m in r_multi.memories}
    finally:
        mgr.close()


def test_f_instead_of_and_project_overrides_global_instruction_e2e(tmp_path, shared_real_embedder):
    mgr = _isolated_manager(tmp_path, "proj_over_global", shared_real_embedder)
    try:
        proj = mgr.create_project(ProjectCreateRequest(name="ProjOverride")).value
        mgr.create_instruction(
            CustomInstructionCreateRequest(
                scope=Scope.GLOBAL,
                content="Use PostgreSQL for persistence.",
            )
        )
        mgr.create_instruction(
            CustomInstructionCreateRequest(
                scope=Scope.PROJECT,
                project_id=proj.id,
                content="Use SQLite instead of PostgreSQL for persistence.",
            )
        )
        mem_sqlite = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                provenance="agent_inferred",
                content="Use SQLite for persistence.",
            )
        ).value
        mem_pg = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                provenance="agent_inferred",
                content="Use PostgreSQL for persistence.",
            )
        ).value

        ctx = mgr.assemble_context(
            ContextAssemblyRequest(project_id=proj.id, query="persistence")
        )
        assert ctx.success, ctx.error
        active_ids = {m.id for m in ctx.value.active_memories}
        assert mem_sqlite.id in active_ids
        assert mem_pg.id not in active_ids
    finally:
        mgr.close()


def test_b_h_short_technical_identifier_and_mixed_nl_queries(tmp_path, shared_real_embedder):
    mgr = _isolated_manager(tmp_path, "tech_ident_mixed", shared_real_embedder)
    try:
        proj = mgr.create_project(ProjectCreateRequest(name="TechIdentProj")).value
        m_wal = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                content="SQLite uses WAL journal mode and BEGIN IMMEDIATE locking.",
            )
        ).value
        m_snake = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                content="Semantic helper search_similar enforces scope metadata filters.",
            )
        ).value

        r_short = mgr.retrieve(
            RetrievalRequest(query="WAL", project_id=proj.id, use_semantic=False, limit=5)
        ).value
        assert [m.id for m in r_short.memories] == [m_wal.id]

        r_mixed = mgr.retrieve(
            RetrievalRequest(
                query="how search_similar handles filters",
                project_id=proj.id,
                use_semantic=False,
                limit=5,
            )
        ).value
        assert [m.id for m in r_mixed.memories] == [m_snake.id]

        r_common_stopword_short = mgr.retrieve(
            RetrievalRequest(query="for", project_id=proj.id, limit=5)
        ).value
        assert r_common_stopword_short.memories == []
        assert r_common_stopword_short.abstained is True
    finally:
        mgr.close()


def test_c_lineage_and_historical_recovery_after_compaction(tmp_path, shared_real_embedder):
    mgr = _isolated_manager(tmp_path, "lineage_recovery", shared_real_embedder)
    try:
        proj = mgr.create_project(ProjectCreateRequest(name="LineageRecovery")).value
        full_tail_token = "LINEAGE_RECOVERY_TAIL_981"
        long_text = (
            "Lead architecture note on session storage. "
            + ("Repeated filler sentence about routine logging formatting. " * 9)
            + f"CRITICAL_CONDITION: Recovery only succeeds if {full_tail_token} stays intact."
        )
        src = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                provenance="agent_inferred",
                content=long_text,
            )
        ).value
        src2 = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                provenance="agent_inferred",
                content="Companion decision referencing canonical SQLite checkpoint.",
            )
        ).value

        comp = mgr.compact(CompactRequest(project_id=proj.id, max_active_memories=1))
        assert comp.success and comp.value.summary_id is not None

        lineage = mgr.traverse_lineage(comp.value.summary_id)
        assert lineage.success
        assert {src.id, src2.id} <= set(lineage.value["ancestors"])

        # Canonical source row remains un-truncated in SQLite and reachable historically
        hist = mgr.retrieve(
            RetrievalRequest(
                query=f"Recovery only succeeds {full_tail_token}",
                project_id=proj.id,
                include_historical=True,
                limit=10,
            )
        ).value
        assert src.id in {m.id for m in hist.memories}
        loaded_src = mgr.get_memory(src.id).value
        assert loaded_src.status == MemoryStatus.SUPERSEDED
        assert len(loaded_src.content) == len(long_text)
    finally:
        mgr.close()


def test_existing_v2_database_capture_update_and_mcp_contract(tmp_path, shared_real_embedder):
    mgr = _isolated_manager(tmp_path, "v2_compat_mcp", shared_real_embedder)
    try:
        db_cfg = mgr._uow._config
        with get_connection(db_cfg) as conn:
            ver = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
            assert ver == SCHEMA_VERSION == 2

        proj = mgr.create_project(ProjectCreateRequest(name="CompatProj")).value
        cap = mgr.capture_memory(
            CaptureEventRequest(
                project_id=proj.id,
                project_name=proj.name,
                event_category="architecture",
                content="Canonical SQLite ledger uses BEGIN IMMEDIATE; token sk-1234567890abcdefghij1234 must be scrubbed.",
            )
        )
        assert cap.success and cap.value.status == "persisted"
        assert cap.value.redactions_applied >= 1

        updated = mgr.update_memory(
            cap.value.memory_id,
            MemoryUpdateRequest(
                content="Canonical SQLite ledger uses BEGIN IMMEDIATE with SAFE_V2_COMPAT_MARKER.",
            ),
        )
        assert updated.success and updated.value is not None

        server = mcp_server.create_server(mgr)

        async def _verify_mcp():
            async with create_connected_server_and_client_session(server) as session:
                tools = await session.list_tools()
                names = {t.name for t in tools.tools}
                assert names == {
                    "recall_search",
                    "recall_get_context",
                    "recall_save_memory",
                    "recall_compact_memory",
                    "recall_create_custom_instruction",
                    "recall_save_project",
                }
                res = await session.call_tool(
                    "recall_search",
                    {
                        "query": "SAFE_V2_COMPAT_MARKER",
                        "project_id": str(proj.id),
                        "limit": 5,
                    },
                )
                assert not res.isError
                assert any(
                    m["id"] == str(cap.value.memory_id)
                    for m in res.structuredContent["memories"]
                )
                ctx_res = await session.call_tool(
                    "recall_get_context",
                    {
                        "project_id": str(proj.id),
                        "query": "SAFE_V2_COMPAT_MARKER",
                    },
                )
                assert not ctx_res.isError
                assert any(
                    m["id"] == str(cap.value.memory_id)
                    for m in ctx_res.structuredContent["active_memories"]
                )

        asyncio.run(_verify_mcp())
    finally:
        mgr.close()


def test_review_major1_complementary_and_clause_isolated_instructions(tmp_path, shared_real_embedder):
    mgr = _isolated_manager(tmp_path, "rev_major1", shared_real_embedder)
    try:
        proj = mgr.create_project(ProjectCreateRequest(name="RevMajor1")).value
        mgr.create_instruction(
            CustomInstructionCreateRequest(
                scope=Scope.PROJECT,
                project_id=proj.id,
                content=(
                    "Use TypeScript for frontend; always use SQLite for canonical data storage. "
                    "Do not use PostgreSQL instead of SQLite."
                ),
            )
        )
        m_wal = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                provenance="agent_inferred",
                content="Use WAL mode for SQLite storage.",
            )
        ).value
        m_tailwind = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                provenance="agent_inferred",
                content="Use Tailwind CSS for frontend.",
            )
        ).value
        m_sqlite = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                provenance="agent_inferred",
                content="Use SQLite for persistence.",
            )
        ).value
        m_global_cfg = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                provenance="agent_inferred",
                content="Use global configuration for defaults.",
            )
        ).value
        m_pg = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                provenance="agent_inferred",
                content="Use PostgreSQL for canonical data storage.",
            )
        ).value

        ctx = mgr.assemble_context(ContextAssemblyRequest(project_id=proj.id))
        assert ctx.success, ctx.error
        active_ids = {m.id for m in ctx.value.active_memories}
        assert m_wal.id in active_ids
        assert m_tailwind.id in active_ids
        assert m_sqlite.id in active_ids
        assert m_global_cfg.id in active_ids
        assert m_pg.id not in active_ids
    finally:
        mgr.close()


def test_review_major2_innocent_companions_and_llm_override_preserved(tmp_path, shared_real_embedder):
    mgr = _isolated_manager(tmp_path, "rev_major2", shared_real_embedder)
    try:
        proj = mgr.create_project(ProjectCreateRequest(name="RevMajor2")).value
        mgr.create_instruction(
            CustomInstructionCreateRequest(
                scope=Scope.PROJECT,
                project_id=proj.id,
                content="Never use PostgreSQL for canonical storage.",
            )
        )
        m_violating = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                provenance="agent_inferred",
                content="Use PostgreSQL for canonical storage.",
            )
        ).value
        m_innocent = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                provenance="agent_inferred",
                content="Use Tailwind CSS for high contrast UI.",
            )
        ).value

        ctx = mgr.assemble_context(ContextAssemblyRequest(project_id=proj.id))
        assert ctx.success, ctx.error
        active_ids = {m.id for m in ctx.value.active_memories}
        assert m_innocent.id in active_ids
        assert m_violating.id not in active_ids
        assert ctx.value.conflict_resolutions
        unresolved_ids = {
            c.id for c in ctx.value.conflict_resolutions[0].unresolved_candidates
        }
        assert m_violating.id in unresolved_ids
        assert m_innocent.id not in unresolved_ids

        # Also verify direct LLM override blocking only blocks violating candidates, not innocent companions
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        c_bad = ConflictCandidate(id=m_violating.id, memory=m_violating, created_at=now, updated_at=now)
        c_good = ConflictCandidate(id=m_innocent.id, memory=m_innocent, created_at=now, updated_at=now)
        inst_list = mgr.get_active_instructions(proj.id).value

        class _BadPicker:
            def arbitrate(self, context):
                return {"outcome": "resolved", "preferred_candidate": str(m_violating.id)}

        res_llm_block = DefaultConflictResolver(llm_adapter=_BadPicker()).resolve(
            ConflictResolutionRequest(candidates=[c_bad, c_good], custom_instructions=inst_list)
        )
        assert res_llm_block.success
        assert res_llm_block.value.metadata["rule"] == "llm_instruction_override_blocked"
        assert {c.id for c in res_llm_block.value.unresolved_candidates} == {m_violating.id}
        assert {d.candidate_id for d in res_llm_block.value.decisions if d.action == "instruction_blocked"} == {m_violating.id}
    finally:
        mgr.close()


def test_review_minor4_pre_v315_unchunked_v2_database_round_trip(tmp_path, shared_real_embedder):
    # Simulate opening a canonical v3.1.4 SQLite DB with single-chunk Chroma record
    db_path = tmp_path / "legacy_v314.sqlite3"
    mgr1 = create_memory_manager(
        DatabaseConfig.from_path(db_path),
        embedding_config=shared_real_embedder[0],
        embedding_service=shared_real_embedder[1],
    )
    try:
        proj = mgr1.create_project(ProjectCreateRequest(name="LegacyV314")).value
        legacy_mem = mgr1.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                content="Legacy v3.1.4 canonical record persisted before chunking.",
            )
        ).value
    finally:
        mgr1.close()

    # Reopen under v3.1.5 and verify retrieval + consistency check with zero migration needed
    mgr2 = create_memory_manager(
        DatabaseConfig.from_path(db_path),
        embedding_config=shared_real_embedder[0],
        embedding_service=shared_real_embedder[1],
    )
    try:
        res = mgr2.retrieve(
            RetrievalRequest(query="pre-chunking canonical record", project_id=proj.id, limit=5)
        )
        assert res.success and legacy_mem.id in {m.id for m in res.value.memories}
        report = inspect_consistency(mgr2.runtime_paths.sqlite_path, mgr2.runtime_paths.chroma_path)
        assert report["consistent"] is True
    finally:
        mgr2.close()


def test_adversarial_c_alias_and_rather_than_instruction_compliance(tmp_path, shared_real_embedder):
    mgr = _isolated_manager(tmp_path, "adv_c_alias", shared_real_embedder)
    try:
        proj = mgr.create_project(ProjectCreateRequest(name="AdvAlias")).value
        mgr.create_instruction(
            CustomInstructionCreateRequest(
                scope=Scope.PROJECT,
                project_id=proj.id,
                content=(
                    "Never use PostgreSQL for canonical data storage. "
                    "Use ONNX Runtime rather than PyTorch for embeddings."
                ),
            )
        )
        m_pg_abbr = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                provenance="agent_inferred",
                content="Store canonical records in Postgres.",
            )
        ).value
        m_torch = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                provenance="agent_inferred",
                content="Use PyTorch for embeddings.",
            )
        ).value
        m_onnx = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                provenance="agent_inferred",
                content="Use ONNX Runtime for embeddings.",
            )
        ).value

        ctx = mgr.assemble_context(ContextAssemblyRequest(project_id=proj.id)).value
        active_ids = {m.id for m in ctx.active_memories}
        assert m_pg_abbr.id not in active_ids
        assert m_torch.id not in active_ids
        assert m_onnx.id in active_ids
    finally:
        mgr.close()


def test_review_major3_verify_and_repair_chroma_handles_chunked_ids(tmp_path, shared_real_embedder):
    mgr = _isolated_manager(tmp_path, "rev_major3", shared_real_embedder)
    try:
        proj = mgr.create_project(ProjectCreateRequest(name="RevMajor3")).value
        # Distinct sentences > 900 chars guarantee ::chunk::1 creation both directly and compacted
        long_body = " ".join(
            f"Invariant_{i}: component_{i} must preserve canonical constraint token_{i} across compaction."
            for i in range(18)
        )
        assert len(long_body) > 950
        mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                provenance="agent_inferred",
                content=long_body,
            )
        )
        mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                provenance="agent_inferred",
                content="Second memory for compaction summary chunking verification.",
            )
        )
        mgr.compact(CompactRequest(project_id=proj.id, max_active_memories=1))
        sqlite_path = mgr.runtime_paths.sqlite_path
        chroma_path = mgr.runtime_paths.chroma_path
        health = mgr.get_stats()
        assert health.success
        assert health.value["semantic_index"]["memory_count"] == 1
        assert health.value["semantic_index"]["chunk_count"] >= 2
    finally:
        mgr.close()

    report = inspect_consistency(sqlite_path, chroma_path)
    assert report["consistent"] is True, report
    assert report["chroma_chunk_count"] >= 2
    assert report["missing_in_chroma"] == []
    assert report["stale_in_chroma"] == []

    repaired = repair_with_backup(sqlite_path, chroma_path)
    assert repaired["consistent"] is True, repaired


def test_review_major4_major5_and_minor1_minor2_retrieval_edges(tmp_path, shared_real_embedder):
    mgr = _isolated_manager(tmp_path, "rev_retrieval", shared_real_embedder)
    try:
        proj = mgr.create_project(ProjectCreateRequest(name="RevRet")).value
        m_walk = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                content="Walkthrough of deployment steps for local servers.",
            )
        ).value
        m_wal = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                content="SQLite journal mode uses WAL locking.",
            )
        ).value
        m_stop = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                content="Wait for it.",
            )
        ).value
        m_ident = mgr.create_memory(
            MemoryCreateRequest(
                project_id=proj.id,
                scope=Scope.PROJECT,
                content="Architecture note tail reference token REBUILD_GUARD_TOKEN_V315.",
            )
        ).value
        m_global1 = mgr.create_memory(
            MemoryCreateRequest(scope=Scope.GLOBAL, content="Global WAL transaction guide one.")
        ).value
        m_global2 = mgr.create_memory(
            MemoryCreateRequest(scope=Scope.GLOBAL, content="Global WAL transaction guide two.")
        ).value

        # Major 5: WAL must match m_wal (token boundary), NOT m_walk ("Walkthrough"), and ALL-CAPS stopwords ignored
        r_wal = mgr.retrieve(
            RetrievalRequest(
                query="WAL", project_id=proj.id, include_global=False, use_semantic=False, limit=5
            )
        ).value
        assert [m.id for m in r_wal.memories] == [m_wal.id]
        assert m_walk.id not in {m.id for m in r_wal.memories}
        r_caps = mgr.retrieve(RetrievalRequest(query="WHAT ARE THE RULES", project_id=proj.id, use_semantic=False, limit=5)).value
        assert r_caps.memories == [] and r_caps.abstained is True

        # Minor 1: stopword-only query must abstain in semantic mode too
        r_for = mgr.retrieve(RetrievalRequest(query="for", project_id=proj.id, limit=5)).value
        assert r_for.memories == [] and r_for.abstained is True and m_stop.id not in {m.id for m in r_for.memories}

        # Minor 2: include_global=False must not be starved by top-scoring global hits
        r_no_global = mgr.retrieve(
            RetrievalRequest(
                query="WAL transaction guide",
                project_id=proj.id,
                include_global=False,
                use_structured=False,
                limit=2,
            )
        ).value
        no_global_ids = {m.id for m in r_no_global.memories}
        assert m_wal.id in no_global_ids
        assert m_global1.id not in no_global_ids and m_global2.id not in no_global_ids

        # Major 4: exact identifier structured hit survives even when semantic score < 0.10
        orig_search = mgr._semantic_index.search_similar
        mgr._semantic_index.search_similar = lambda q, p, l: Result.ok([(m_ident.id, 0.05)])
        try:
            r_hybrid_ident = mgr.retrieve(
                RetrievalRequest(
                    query="note REBUILD_GUARD_TOKEN_V315 reference",
                    project_id=proj.id,
                    use_structured=True,
                    use_semantic=True,
                    limit=5,
                )
            ).value
            assert m_ident.id in {m.id for m in r_hybrid_ident.memories}
        finally:
            mgr._semantic_index.search_similar = orig_search
    finally:
        mgr.close()
