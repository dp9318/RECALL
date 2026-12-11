"""Conflict resolution service interfaces and default implementations for RECALL."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from typing import Any, Optional
from uuid import UUID

from contracts.base import Result, ConflictResolutionStatus, MemoryStatus, Scope
from contracts.conflict import (
    ConflictCandidate,
    ConflictDetectionResult,
    ConflictResolutionRequest,
    ConflictResolutionResult,
    ConflictType,
    ResolutionDecision,
)
from contracts.instruction import CustomInstruction
from contracts.memory import Memory
from contracts.project import Project, Session
from intelligence.conflict_adapters import LocalContextWindowExceededError

MAX_ARBITRATION_CONTEXT_CHARS = 16_000


class ConflictDetector(ABC):
    """Service interface for conflict detection."""

    @abstractmethod
    def detect(self, memories: list[Memory], query: str, project_id: Optional[UUID] = None) -> Result[ConflictDetectionResult]:
        """Detect conflicts among memories for a query."""
        ...

    @abstractmethod
    def package_candidates(self, memories: list[Memory], conflict_type: str) -> list[ConflictCandidate]:
        """Package memories as conflict candidates with metadata."""
        ...


class ConflictResolver(ABC):
    """Service interface for conflict resolution."""

    @abstractmethod
    def resolve(self, request: ConflictResolutionRequest) -> Result[ConflictResolutionResult]:
        """Resolve conflicts using deterministic rules and optional LLM arbitration."""
        ...

    @abstractmethod
    def apply_deterministic_rules(self, candidates: list[ConflictCandidate], custom_instructions: list[CustomInstruction]) -> ConflictResolutionResult:
        """Apply deterministic precedence rules without LLM."""
        ...

    @abstractmethod
    def invoke_llm_arbitration(self, candidates: list[ConflictCandidate], context: str) -> Result[ConflictResolutionResult]:
        """Invoke local LLM for bounded arbitration."""
        ...


class ConflictResolutionService(ABC):
    """Combined service for conflict detection and resolution."""

    @abstractmethod
    def detect_and_resolve(self, request: ConflictResolutionRequest) -> Result[ConflictResolutionResult]:
        """Detect and resolve conflicts in one operation."""
        ...

    @property
    @abstractmethod
    def detector(self) -> ConflictDetector:
        ...

    @property
    @abstractmethod
    def resolver(self) -> ConflictResolver:
        ...


class DefaultConflictDetector(ConflictDetector):
    """Heuristic conflict detector for candidate memory sets."""

    def detect(self, memories: list[Memory], query: str, project_id: Optional[UUID] = None) -> Result[ConflictDetectionResult]:
        if not memories:
            return Result.ok(ConflictDetectionResult(conflicts_detected=False, candidates=[]))

        candidates: list[ConflictCandidate] = []
        seen: set[UUID] = set()
        for memory in memories:
            if memory.id in seen:
                continue
            seen.add(memory.id)
            if not memory.is_active():
                continue
            if project_id is not None and (
                memory.project_id != project_id
                and not (
                    memory.project_id is None
                    and memory.scope == Scope.GLOBAL
                )
            ):
                continue
            candidates.append(
                ConflictCandidate(
                    id=memory.id,
                    memory=memory,
                    relevance_score=self._relevance(memory, query, project_id),
                    conflict_type=ConflictType.CONTRADICTORY_CLAIM,
                    evidence=[memory.content],
                )
            )

        conflicts = []
        for left_index, left in enumerate(candidates):
            for right in candidates[left_index + 1 :]:
                if left.memory is None or right.memory is None:
                    continue
                if left.memory.project_id is not None and right.memory.project_id is not None:
                    if left.memory.project_id != right.memory.project_id:
                        continue
                if left.memory.id == right.memory.id:
                    continue
                if self._is_conflicting(left.memory, right.memory):
                    conflicts.extend([left, right])

        unique_conflicts = []
        seen_ids: set[UUID] = set()
        for candidate in conflicts:
            if candidate.memory is None or candidate.memory.id in seen_ids:
                continue
            seen_ids.add(candidate.memory.id)
            unique_conflicts.append(candidate)

        return Result.ok(
            ConflictDetectionResult(
                conflicts_detected=bool(unique_conflicts),
                candidates=unique_conflicts,
                topic=query or "memory conflict",
            )
        )

    def package_candidates(self, memories: list[Memory], conflict_type: str) -> list[ConflictCandidate]:
        packaged: list[ConflictCandidate] = []
        for memory in memories:
            packaged.append(
                ConflictCandidate(
                    id=memory.id,
                    memory=memory,
                    relevance_score=1.0,
                    conflict_type=ConflictType(conflict_type) if conflict_type in {item.value for item in ConflictType} else ConflictType.CONTRADICTORY_CLAIM,
                    evidence=[memory.content],
                )
            )
        return packaged

    @staticmethod
    def _relevance(memory: Memory, query: str, project_id: Optional[UUID]) -> float:
        if not memory.content:
            return 0.0
        score = 0.3 if memory.project_id == project_id else 0.0
        score += 0.2 if memory.is_active() else 0.0
        score += 0.2 if memory.provenance in {"user_explicit", "explicit_user_update"} else 0.0
        text = (query or memory.content).lower()
        content = memory.content.lower()
        overlap = len(set(text.split()) & set(content.split()))
        return score + min(overlap / max(len(set(text.split())), 1), 1.0)

    @staticmethod
    def _is_conflicting(left: Memory, right: Memory) -> bool:
        if left.id == right.id:
            return False

        left_text = re.sub(r"[^a-z0-9]+", " ", (left.content or "").lower()).strip()
        right_text = re.sub(r"[^a-z0-9]+", " ", (right.content or "").lower()).strip()
        if not left_text or not right_text:
            return False

        stop_words = {
            "a", "an", "and", "as", "for", "in", "is", "of", "on", "the",
            "to", "with",
        }
        left_tokens = set(left_text.split()) - stop_words
        right_tokens = set(right_text.split()) - stop_words
        if not left_tokens or not right_tokens:
            return False

        shared = left_tokens & right_tokens
        if not shared:
            return False

        negations = {"not", "never", "avoid", "without", "cannot"}
        left_negative = bool(set(left_text.split()) & negations)
        right_negative = bool(set(right_text.split()) & negations)
        if left_negative != right_negative:
            return True

        decision_verbs = {"use", "choose", "select", "prefer"}
        left_words = left_text.split()
        right_words = right_text.split()
        left_decision = next(
            (
                (word, left_words[index + 1])
                for index, word in enumerate(left_words[:-1])
                if word in decision_verbs
            ),
            None,
        )
        right_decision = next(
            (
                (word, right_words[index + 1])
                for index, word in enumerate(right_words[:-1])
                if word in decision_verbs
            ),
            None,
        )
        if (
            left_decision
            and right_decision
            and left_decision[0] == right_decision[0]
            and left_decision[1] != right_decision[1]
            and len(shared) >= 2
        ):
            # Complementary refinement (e.g. "Use WAL mode for SQLite storage" vs
            # "Use SQLite for persistence") shares one decision's target in the other.
            if right_decision[1] in left_tokens or left_decision[1] in right_tokens:
                return False
            return True
        return False


class DefaultConflictResolver(ConflictResolver):
    """Deterministic resolver with local arbitration and overflow-only cloud fallback."""

    def __init__(
        self,
        llm_adapter: Optional[Any] = None,
        cloud_adapter: Optional[Any] = None,
    ):
        self._llm_adapter = llm_adapter
        self._cloud_adapter = cloud_adapter

    def resolve(self, request: ConflictResolutionRequest) -> Result[ConflictResolutionResult]:
        if not request.candidates:
            return Result.ok(
                ConflictResolutionResult(
                    status=ConflictResolutionStatus.UNRESOLVED,
                    resolution_reason="No memory candidates available for resolution.",
                )
            )

        result = self.apply_deterministic_rules(request.candidates, request.custom_instructions)
        if result.status in {
            ConflictResolutionStatus.RESOLVED,
            ConflictResolutionStatus.PARTIALLY_RESOLVED,
        } or result.metadata.get("rule") == "all_candidates_violate_instructions":
            return Result.ok(result)

        if self._llm_adapter is not None:
            llm_context = self._build_evidence_context(request.candidates, request.custom_instructions)
            if llm_context is None:
                result.resolution_reason = (
                    f"{result.resolution_reason} Arbitration was skipped because "
                    f"the complete evidence exceeds {MAX_ARBITRATION_CONTEXT_CHARS} "
                    "characters."
                ).strip()
                result.metadata["arbitration_skipped"] = "evidence_limit"
                return Result.ok(result)
            llm_result = self.invoke_llm_arbitration(request.candidates, llm_context)
            if llm_result.success:
                active_instructions = [
                    inst for inst in (request.custom_instructions or []) if inst.is_active()
                ]
                project_instructions = [i for i in active_instructions if i.scope == Scope.PROJECT]
                global_instructions = [i for i in active_instructions if i.scope == Scope.GLOBAL]
                if (
                    llm_result.value is not None
                    and llm_result.value.preferred_candidates
                    and self._violates_effective_instructions(
                        llm_result.value.preferred_candidates[0].memory,
                        project_instructions,
                        global_instructions,
                    )
                ):
                    blocked_cands = [
                        c
                        for c in request.candidates
                        if c.memory is not None
                        and self._violates_effective_instructions(
                            c.memory, project_instructions, global_instructions
                        )
                    ] or list(llm_result.value.preferred_candidates)
                    blocked_ids = {c.id for c in blocked_cands}
                    return Result.ok(
                        ConflictResolutionResult(
                            status=ConflictResolutionStatus.ABSTAINED,
                            decisions=[
                                ResolutionDecision(
                                    candidate_id=c.id,
                                    action="instruction_blocked",
                                    reason="LLM selection blocked because it conflicts with active custom instruction.",
                                    confidence=1.0,
                                    model_used=True,
                                )
                                for c in blocked_cands
                            ],
                            unresolved_candidates=[
                                c for c in request.candidates if c.id in blocked_ids or c in blocked_cands
                            ],
                            resolution_reason=(
                                "Model arbitration selected a candidate that conflicts with an "
                                "active custom instruction; blocked by authority policy."
                            ),
                            model_used=True,
                            metadata={"rule": "llm_instruction_override_blocked"},
                        )
                    )
                if llm_result.value is not None and result.unresolved_candidates:
                    existing_unresolved = {
                        cand.id for cand in llm_result.value.unresolved_candidates
                    }
                    for cand in result.unresolved_candidates:
                        if cand.id not in existing_unresolved:
                            llm_result.value.unresolved_candidates.append(cand)
                            existing_unresolved.add(cand.id)
                if llm_result.value is not None and result.decisions:
                    blocked_decisions = [
                        d for d in result.decisions if d.action == "instruction_blocked"
                    ]
                    if blocked_decisions:
                        existing_dec_ids = {
                            (d.candidate_id, d.action)
                            for d in llm_result.value.decisions
                        }
                        for dec in blocked_decisions:
                            if (dec.candidate_id, dec.action) not in existing_dec_ids:
                                llm_result.value.decisions.append(dec)
                return llm_result

        return Result.ok(result)

    def apply_deterministic_rules(self, candidates: list[ConflictCandidate], custom_instructions: list[CustomInstruction]) -> ConflictResolutionResult:
        valid_candidates = []
        seen_ids: set[UUID] = set()
        for candidate in candidates:
            if (
                candidate.memory is not None
                and candidate.memory.status != MemoryStatus.DELETED
                and candidate.memory.id not in seen_ids
            ):
                valid_candidates.append(candidate)
                seen_ids.add(candidate.memory.id)
        if not valid_candidates:
            return ConflictResolutionResult(status=ConflictResolutionStatus.UNRESOLVED, resolution_reason="No valid memory candidates available.")

        active_instructions = [instruction for instruction in custom_instructions if instruction.is_active()]
        project_instructions = [i for i in active_instructions if i.scope == Scope.PROJECT]
        global_instructions = [i for i in active_instructions if i.scope == Scope.GLOBAL]

        violating_candidates = [
            candidate
            for candidate in valid_candidates
            if self._violates_effective_instructions(
                candidate.memory, project_instructions, global_instructions
            )
        ]
        violating_ids = {c.memory.id for c in violating_candidates if c.memory is not None}
        non_violating = [
            candidate
            for candidate in valid_candidates
            if candidate.memory is not None and candidate.memory.id not in violating_ids
        ]
        if active_instructions and not non_violating:
            return ConflictResolutionResult(
                status=ConflictResolutionStatus.UNRESOLVED,
                decisions=[
                    ResolutionDecision(
                        candidate_id=c.id,
                        action="instruction_blocked",
                        reason="Conflicts with active custom instructions.",
                        confidence=1.0,
                    )
                    for c in valid_candidates
                ],
                unresolved_candidates=valid_candidates,
                resolution_reason="All candidate memories conflict with active custom instructions.",
                metadata={"rule": "all_candidates_violate_instructions"},
            )

        project_matching = [
            candidate for candidate in non_violating
            if self._matches_instruction(candidate.memory, project_instructions)
        ]
        global_matching = [
            candidate for candidate in non_violating
            if self._matches_instruction(candidate.memory, global_instructions)
        ]
        matching_candidates = project_matching or global_matching
        eligible_candidates = matching_candidates or non_violating or valid_candidates
        candidate_ids = {
            candidate.memory.id
            for candidate in eligible_candidates
            if candidate.memory is not None
        }
        explicitly_superseded = {
            candidate.memory.supersedes_id
            for candidate in eligible_candidates
            if candidate.memory is not None
            and candidate.memory.status == MemoryStatus.ACTIVE
            and candidate.memory.supersedes_id in candidate_ids
        }
        winner_pool = [
            candidate
            for candidate in eligible_candidates
            if candidate.memory is not None
            and candidate.memory.id not in explicitly_superseded
        ] or eligible_candidates
        winner_priority = max(self._priority(candidate) for candidate in winner_pool)
        winners = [
            candidate
            for candidate in winner_pool
            if self._priority(candidate) == winner_priority
        ]
        if len(winners) != 1:
            return ConflictResolutionResult(
                status=ConflictResolutionStatus.UNRESOLVED,
                unresolved_candidates=valid_candidates,
                resolution_reason=(
                    "Multiple candidates have equal deterministic precedence; "
                    "arbitration is required."
                ),
                metadata={"rule": "ambiguous_equal_precedence"},
            )
        winner = winners[0]
        winner_memory = winner.memory
        if winner_memory is None:
            return ConflictResolutionResult(status=ConflictResolutionStatus.UNRESOLVED, resolution_reason="The winner could not be determined.")

        exposed_decisions: list[ResolutionDecision] = [
            ResolutionDecision(
                candidate_id=winner_memory.id,
                action="keep",
                reason="Highest deterministic precedence among competing memories.",
                confidence=0.9,
            )
        ]
        superseded: list[ConflictCandidate] = []
        unresolved: list[ConflictCandidate] = []
        for candidate in valid_candidates:
            if candidate.memory is None or candidate.memory.id == winner_memory.id:
                continue
            if candidate.memory.id in violating_ids:
                unresolved.append(candidate)
                exposed_decisions.append(
                    ResolutionDecision(
                        candidate_id=candidate.id,
                        action="instruction_blocked",
                        reason="Blocked because candidate conflicts with an active custom instruction.",
                        confidence=1.0,
                    )
                )
                continue
            superseded.append(candidate)
            exposed_decisions.append(
                ResolutionDecision(
                    candidate_id=candidate.id,
                    action="supersede",
                    reason="Lower precedence than the selected memory.",
                    confidence=0.7,
                )
            )

        if matching_candidates:
            return ConflictResolutionResult(
                status=ConflictResolutionStatus.RESOLVED,
                decisions=exposed_decisions,
                preferred_candidates=[winner],
                superseded_candidates=superseded,
                unresolved_candidates=unresolved,
                resolution_reason="Explicit custom instructions were applied to the selected memory.",
                metadata={"rule": "custom_instruction_precedence"},
            )

        if winner_memory.provenance in {"user_explicit", "explicit_user_update"}:
            return ConflictResolutionResult(
                status=ConflictResolutionStatus.RESOLVED,
                decisions=exposed_decisions,
                preferred_candidates=[winner],
                superseded_candidates=superseded,
                unresolved_candidates=unresolved,
                resolution_reason="Explicit user-supplied memory takes precedence over inferred alternatives.",
                metadata={"rule": "explicit_user_update"},
            )

        if not superseded:
            return ConflictResolutionResult(
                status=ConflictResolutionStatus.UNRESOLVED,
                decisions=exposed_decisions,
                preferred_candidates=[winner],
                unresolved_candidates=valid_candidates,
                resolution_reason="No deterministic precedence could be applied to competing memories.",
                metadata={"rule": "ambiguous"},
            )

        return ConflictResolutionResult(
            status=ConflictResolutionStatus.RESOLVED,
            decisions=exposed_decisions,
            preferred_candidates=[winner],
            superseded_candidates=superseded,
            unresolved_candidates=unresolved,
            resolution_reason="A deterministic rule selected the preferred memory.",
            metadata={"rule": "deterministic_precedence"},
        )

    @staticmethod
    def _abstain_result(
        candidates: list[ConflictCandidate],
        *,
        resolution_reason: str,
        model_used: bool,
        metadata: dict[str, Any],
    ) -> Result[ConflictResolutionResult]:
        return Result.ok(
            ConflictResolutionResult(
                status=ConflictResolutionStatus.ABSTAINED,
                unresolved_candidates=list(candidates),
                resolution_reason=resolution_reason,
                model_used=model_used,
                metadata=metadata,
            )
        )

    def invoke_llm_arbitration(self, candidates: list[ConflictCandidate], context: str) -> Result[ConflictResolutionResult]:
        if self._llm_adapter is None:
            return self._abstain_result(
                candidates,
                resolution_reason="No local model adapter is configured for arbitration.",
                model_used=False,
                metadata={"rule": "no_llm"},
            )

        selected_adapter = self._llm_adapter
        fallback_used = False
        try:
            try:
                raw_response = selected_adapter.arbitrate(context)
            except LocalContextWindowExceededError as overflow:
                if self._cloud_adapter is None:
                    return self._abstain_result(
                        candidates,
                        resolution_reason=f"{overflow} Cloud fallback is not configured.",
                        model_used=True,
                        metadata={"rule": "local_context_overflow"},
                    )
                selected_adapter = self._cloud_adapter
                fallback_used = True
                try:
                    raw_response = selected_adapter.arbitrate(context)
                except Exception as cloud_error:
                    return self._abstain_result(
                        candidates,
                        resolution_reason=(
                            "Local model context window was exceeded and cloud "
                            f"fallback failed: {cloud_error}"
                        ),
                        model_used=True,
                        metadata={
                            "rule": "cloud_fallback_failed",
                            "provider": getattr(
                                selected_adapter, "provider", "cloud"
                            ),
                            "model": getattr(selected_adapter, "model", None),
                        },
                    )
            provider = getattr(
                selected_adapter, "provider", "cloud" if fallback_used else "local"
            )
            model = getattr(selected_adapter, "model", None)
            model_metadata = {
                "provider": provider,
                "model": model,
                "fallback": fallback_used,
            }
            if hasattr(raw_response, "success"):
                if not raw_response.success:
                    return self._abstain_result(
                        candidates,
                        resolution_reason=raw_response.error or "LLM arbitration failed.",
                        model_used=True,
                        metadata={"rule": "llm_failed", **model_metadata},
                    )
                payload = raw_response.value
            else:
                payload = raw_response

            if not isinstance(payload, dict):
                return self._abstain_result(
                    candidates,
                    resolution_reason="LLM output was not a supported structured payload.",
                    model_used=True,
                    metadata={"rule": "invalid_response", **model_metadata},
                )

            outcome = payload.get("outcome") or payload.get("status")
            if outcome not in {member.value for member in ConflictResolutionStatus}:
                return self._abstain_result(
                    candidates,
                    resolution_reason="LLM outcome was not a valid RECALL status value.",
                    model_used=True,
                    metadata={"rule": "invalid_outcome", **model_metadata},
                )

            preferred_id = payload.get("preferred_candidate")
            candidate_ids = {
                str(identifier)
                for candidate in candidates
                for identifier in (
                    candidate.id,
                    candidate.memory.id if candidate.memory is not None else None,
                )
                if identifier is not None
            }
            if preferred_id is not None and str(preferred_id) not in candidate_ids:
                return self._abstain_result(
                    candidates,
                    resolution_reason=(
                        "Model selected an identifier that was not in the "
                        "conflict candidate set."
                    ),
                    model_used=True,
                    metadata={"rule": "invalid_candidate", **model_metadata},
                )
            if outcome == ConflictResolutionStatus.RESOLVED.value and preferred_id is None:
                return self._abstain_result(
                    candidates,
                    resolution_reason=(
                        "Model marked the conflict resolved without selecting "
                        "a supplied candidate."
                    ),
                    model_used=True,
                    metadata={
                        "rule": "missing_preferred_candidate",
                        **model_metadata,
                    },
                )

            resolved_status = ConflictResolutionStatus(outcome)
            result = ConflictResolutionResult(
                status=resolved_status,
                unresolved_candidates=(
                    list(candidates)
                    if resolved_status in {ConflictResolutionStatus.UNRESOLVED, ConflictResolutionStatus.ABSTAINED}
                    else []
                ),
                resolution_reason=str(payload.get("reason") or "Model arbitration completed."),
                model_used=True,
                metadata={"rule": "llm_arbitration", **model_metadata},
            )
            if preferred_id is not None:
                for candidate in candidates:
                    if str(getattr(candidate, "id", None)) == str(preferred_id) or (
                        candidate.memory is not None
                        and str(candidate.memory.id) == str(preferred_id)
                    ):
                        result.preferred_candidates.append(candidate)
                        break
            return Result.ok(result)
        except Exception as exc:
            return self._abstain_result(
                candidates,
                resolution_reason=f"Local model arbitration failed: {exc}",
                model_used=True,
                metadata={"rule": "llm_exception", "provider": "local"},
            )

    @staticmethod
    def _priority(candidate: ConflictCandidate) -> tuple[int, int, float]:
        memory = candidate.memory
        if memory is None:
            return (0, 0, 0.0)

        status_rank = {
            MemoryStatus.ACTIVE: 2,
            MemoryStatus.SUPERSEDED: 1,
            MemoryStatus.ARCHIVED: 0,
        }.get(memory.status, 0)
        provenance_rank = {
            "explicit_user_update": 4,
            "user_explicit": 3,
            "agent_saved": 2,
            "inferred": 1,
            "agent_inferred": 1,
        }.get(memory.provenance or "", 0)
        return (
            status_rank,
            provenance_rank,
            memory.updated_at.timestamp(),
        )

    _NEGATIONS = frozenset({
        "not", "never", "avoid", "without", "cannot", "no",
        "forbid", "prohibit", "ban", "disallow", "exclude",
    })
    _PROHIBITIVE_VERBS = frozenset({
        "avoid", "forbid", "prohibit", "ban", "disallow", "exclude",
    })
    _DECISION_VERBS = frozenset({
        "use", "choose", "select", "prefer", "adopt", "enable", "keep",
    })
    _TARGET_MODIFIERS = frozenset({
        "a", "an", "the", "any", "all", "new", "old", "using", "having",
        "choosing", "selecting", "global", "local", "project", "default",
        "canonical", "primary", "durable", "proper", "standard", "mutable",
    })
    _EXCLUSIVE_SLOTS = frozenset({
        "storage", "database", "persistence", "cache", "broker", "queue",
        "runtime", "engine", "provider", "backend", "index",
    })
    _PEER_GROUPS = (
        frozenset({"sqlite", "postgres", "postgresql", "duckdb", "mysql", "mongodb", "redis"}),
        frozenset({"chromadb", "pgvector", "faiss", "qdrant", "pinecone"}),
        frozenset({"kafka", "rabbitmq", "redis"}),
        frozenset({"onnx", "onnxruntime", "pytorch", "sentence_transformers"}),
        frozenset({"react", "vue", "angular", "svelte", "pyside6", "qt"}),
    )
    _STOP_WORDS = frozenset({
        "a", "an", "and", "as", "for", "in", "is", "of", "on", "the", "to", "with",
        "always", "only", "exclusively", "sole", "do", "does", "did", "should",
        "would", "could", "must", "will",
    }) | _DECISION_VERBS

    _TERM_ALIASES = (
        (re.compile(r"\bpostgres\b"), "postgresql"),
        (re.compile(r"\bmongo\b"), "mongodb"),
        (re.compile(r"\bk8s\b"), "kubernetes"),
    )

    @staticmethod
    def _normalize_text(text: str) -> str:
        lowered = (text or "").lower()
        contractions = {
            "don't": "do not",
            "doesn't": "does not",
            "didn't": "did not",
            "shouldn't": "should not",
            "wouldn't": "would not",
            "couldn't": "could not",
            "can't": "cannot",
            "won't": "will not",
            "isn't": "is not",
            "aren't": "are not",
            "mustn't": "must not",
        }
        for short, expanded in contractions.items():
            lowered = lowered.replace(short, expanded)
        normalized = re.sub(r"[^a-z0-9]+", " ", lowered).strip()
        for pattern, replacement in DefaultConflictResolver._TERM_ALIASES:
            normalized = pattern.sub(replacement, normalized)
        return normalized

    @classmethod
    def _extract_clauses(cls, text: str) -> list[dict[str, Any]]:
        if not text:
            return []
        initial_parts = re.split(
            r"(?<![a-zA-Z0-9])\.(?=\s|$)|\.(?=\s+[A-Z0-9]|\s*$)|[;\n]+|\b(?:but|however|whereas|while|although)\b",
            text,
            flags=re.IGNORECASE,
        )
        expanded_parts: list[str] = []
        for segment in initial_parts:
            seg = segment.strip()
            if not seg:
                continue
            seg_norm_head = cls._normalize_text(
                re.split(r"\b(?:instead of|rather than)\b", seg, maxsplit=1, flags=re.IGNORECASE)[0]
            )
            seg_has_neg = bool(set(seg_norm_head.split()) & cls._NEGATIONS)
            if not seg_has_neg and re.search(r"\b(?:instead of|rather than)\b", seg, re.IGNORECASE):
                pos_part, alt_part = re.split(
                    r"\b(?:instead of|rather than)\b", seg, maxsplit=1, flags=re.IGNORECASE
                )
                expanded_parts.append(pos_part.strip())
                expanded_parts.append(f"avoid {alt_part.strip()}")
            else:
                expanded_parts.append(seg)

        clauses: list[dict[str, Any]] = []
        prepositions = {"for", "to", "in", "on", "with", "as", "because", "when", "if", "instead", "rather"}
        for raw_part in expanded_parts:
            norm = cls._normalize_text(raw_part)
            if not norm:
                continue
            words = norm.split()
            word_set = set(words)
            is_negative = bool(word_set & cls._NEGATIONS)
            topic_tokens = word_set - cls._STOP_WORDS - cls._NEGATIONS

            decision: tuple[str, str] | None = None
            target_tokens: set[str] = set()
            action_verbs = cls._DECISION_VERBS | cls._PROHIBITIVE_VERBS
            for idx, word in enumerate(words[:-1]):
                if word in action_verbs:
                    phrase_words: list[str] = []
                    scan = idx + 1
                    while scan < len(words) and words[scan] not in prepositions:
                        if words[scan] not in cls._NEGATIONS and words[scan] not in action_verbs:
                            phrase_words.append(words[scan])
                        scan += 1
                    core_words = [w for w in phrase_words if w not in cls._TARGET_MODIFIERS]
                    selected = core_words[0] if core_words else (
                        phrase_words[0] if phrase_words else None
                    )
                    if selected is not None:
                        verb_group = "avoid" if word in cls._PROHIBITIVE_VERBS else word
                        decision = (verb_group, selected)
                        target_tokens = set(core_words or phrase_words)
                        break

            clauses.append(
                {
                    "normalized": norm,
                    "words": words,
                    "word_set": word_set,
                    "topic_tokens": topic_tokens,
                    "is_negative": is_negative,
                    "decision": decision,
                    "target_tokens": target_tokens,
                }
            )
        return clauses

    @classmethod
    def _are_peer_targets(cls, target_a: str, target_b: str) -> bool:
        return any(target_a in group and target_b in group for group in cls._PEER_GROUPS)

    @classmethod
    def _clause_violates(
        cls,
        mem_clause: dict[str, Any],
        inst_clause: dict[str, Any],
    ) -> bool:
        shared = mem_clause["topic_tokens"] & inst_clause["topic_tokens"]
        inst_neg = inst_clause["is_negative"]
        mem_neg = mem_clause["is_negative"]
        inst_decision = inst_clause["decision"]
        mem_decision = mem_clause["decision"]

        if inst_neg:
            if inst_decision is not None:
                forbidden_target = inst_decision[1]
                inst_targets = inst_clause["target_tokens"] or {forbidden_target}
                if not mem_neg and (
                    forbidden_target in mem_clause["word_set"]
                    or (
                        mem_decision is not None
                        and (
                            mem_decision[1] == forbidden_target
                            or (
                                len(inst_targets) > 1
                                and inst_targets.issubset(mem_clause["word_set"])
                            )
                        )
                    )
                ):
                    return True
                return False
            return bool(shared and not mem_neg)

        if not shared:
            return False

        if mem_neg:
            if mem_decision is None or inst_decision is None:
                return True
            return mem_decision[1] == inst_decision[1]

        if (
            mem_decision is not None
            and inst_decision is not None
            and inst_decision[0] != "avoid"
            and mem_decision[1] != inst_decision[1]
        ):
            inst_target = inst_decision[1]
            mem_target = mem_decision[1]
            if inst_target in mem_clause["word_set"] or mem_target in inst_clause["word_set"]:
                return False
            has_exclusivity = (
                bool(shared & cls._EXCLUSIVE_SLOTS)
                or bool(inst_clause["word_set"] & {"only", "exclusively", "sole"})
                or cls._are_peer_targets(inst_target, mem_target)
            )
            if has_exclusivity:
                return True
        return False

    @classmethod
    def _violates_effective_instructions(
        cls,
        memory: Optional[Memory],
        project_instructions: list[CustomInstruction],
        global_instructions: list[CustomInstruction],
    ) -> bool:
        if cls._violates_instructions(memory, project_instructions):
            return True
        if not cls._matches_instruction(memory, project_instructions):
            if cls._violates_instructions(memory, global_instructions):
                return True
        return False

    @staticmethod
    def _matches_instruction(memory: Optional[Memory], custom_instructions: list[CustomInstruction]) -> bool:
        if memory is None or not custom_instructions:
            return False
        mem_raw = (memory.content or "").lower()
        mem_clauses = DefaultConflictResolver._extract_clauses(memory.content or "")
        for instruction in custom_instructions:
            if not instruction.is_active() or not instruction.content:
                continue
            if DefaultConflictResolver._violates_instructions(memory, [instruction]):
                continue
            inst_raw = instruction.content.lower()
            if inst_raw in mem_raw or mem_raw in inst_raw:
                return True
            inst_clauses = DefaultConflictResolver._extract_clauses(instruction.content)
            for mc in mem_clauses:
                for ic in inst_clauses:
                    if not ic["is_negative"] and not mc["is_negative"]:
                        if ic["normalized"] in mc["normalized"] or mc["normalized"] in ic["normalized"]:
                            return True
                        if (
                            ic["decision"] is not None
                            and mc["decision"] is not None
                            and ic["decision"][1] == mc["decision"][1]
                            and (ic["topic_tokens"] & mc["topic_tokens"])
                        ):
                            return True
        return False

    @staticmethod
    def _violates_instructions(memory: Optional[Memory], custom_instructions: list[CustomInstruction]) -> bool:
        if memory is None or not custom_instructions:
            return False
        mem_clauses = DefaultConflictResolver._extract_clauses(memory.content or "")
        if not mem_clauses:
            return False

        for instruction in custom_instructions:
            if not instruction.is_active() or not instruction.content:
                continue
            inst_clauses = DefaultConflictResolver._extract_clauses(instruction.content)
            if not inst_clauses:
                continue
            for mc in mem_clauses:
                for ic in inst_clauses:
                    if DefaultConflictResolver._clause_violates(mc, ic):
                        return True
        return False

    @staticmethod
    def _is_explicitly_overridden(candidate: ConflictCandidate, custom_instructions: list[CustomInstruction]) -> bool:
        return DefaultConflictResolver._violates_instructions(candidate.memory, custom_instructions)

    @staticmethod
    def _build_evidence_context(candidates: list[ConflictCandidate], custom_instructions: list[CustomInstruction]) -> Optional[str]:
        evidence = []
        total_chars = 0
        for candidate in candidates:
            if candidate.memory is None:
                continue
            line = (
                f"memory_id={candidate.memory.id}, provenance={candidate.memory.provenance}, "
                f"content={candidate.memory.content}"
            )
            added_chars = len(line) + (1 if evidence else 0)
            if total_chars + added_chars > MAX_ARBITRATION_CONTEXT_CHARS:
                return None
            evidence.append(line)
            total_chars += added_chars
        for instruction in custom_instructions:
            if instruction.is_active():
                line = f"instruction={instruction.content}"
                added_chars = len(line) + (1 if evidence else 0)
                if total_chars + added_chars > MAX_ARBITRATION_CONTEXT_CHARS:
                    return None
                evidence.append(line)
                total_chars += added_chars
        return "\n".join(evidence)


class DefaultConflictResolutionService(ConflictResolutionService):
    """Concrete service for conflict detection and resolution."""

    def __init__(self, detector: Optional[ConflictDetector] = None, resolver: Optional[ConflictResolver] = None):
        self._detector = detector or DefaultConflictDetector()
        self._resolver = resolver or DefaultConflictResolver()

    @property
    def detector(self) -> ConflictDetector:
        return self._detector

    @property
    def resolver(self) -> ConflictResolver:
        return self._resolver

    def detect_and_resolve(self, request: ConflictResolutionRequest) -> Result[ConflictResolutionResult]:
        if not request.candidates:
            return Result.ok(ConflictResolutionResult(status=ConflictResolutionStatus.UNRESOLVED, resolution_reason="No candidates supplied."))

        memories = [candidate.memory for candidate in request.candidates if candidate.memory is not None]
        detection = self._detector.detect(memories, query=" ".join((candidate.memory.content or "") for candidate in request.candidates if candidate.memory), project_id=getattr(request.project_context, "id", None))
        if not detection.success:
            return Result.err(detection.error or "Conflict detection failed.")

        active_instructions = [
            inst for inst in (request.custom_instructions or []) if inst.is_active()
        ]
        project_instructions = [i for i in active_instructions if i.scope == Scope.PROJECT]
        global_instructions = [i for i in active_instructions if i.scope == Scope.GLOBAL]
        has_instruction_violation = bool(active_instructions) and any(
            candidate.memory is not None
            and candidate.memory.is_active()
            and DefaultConflictResolver._violates_effective_instructions(
                candidate.memory, project_instructions, global_instructions
            )
            for candidate in request.candidates
        )

        if (not detection.value or not detection.value.conflicts_detected) and not has_instruction_violation:
            return Result.ok(
                ConflictResolutionResult(
                    status=ConflictResolutionStatus.UNRESOLVED,
                    resolution_reason="No conflicting active memories were detected.",
                    metadata={"rule": "no_conflict"},
                )
            )
        if detection.value and detection.value.conflicts_detected:
            detected_map = {
                cand.memory.id: cand
                for cand in detection.value.candidates
                if cand.memory is not None
            }
            if has_instruction_violation:
                for cand in request.candidates:
                    if (
                        cand.memory is not None
                        and cand.memory.is_active()
                        and cand.memory.id not in detected_map
                        and DefaultConflictResolver._violates_effective_instructions(
                            cand.memory, project_instructions, global_instructions
                        )
                    ):
                        detected_map[cand.memory.id] = cand
            request.candidates = list(detected_map.values())
            return self._resolver.resolve(request)

        # No pairwise memory conflicts existed; enforce custom instructions without
        # falsely marking non-conflicting compliant companions as ambiguous.
        active_candidates = [
            cand
            for cand in request.candidates
            if cand.memory is not None and cand.memory.is_active()
        ]
        violating_candidates = [
            cand
            for cand in active_candidates
            if DefaultConflictResolver._violates_effective_instructions(
                cand.memory, project_instructions, global_instructions
            )
        ]
        violating_ids = {cand.memory.id for cand in violating_candidates if cand.memory is not None}
        compliant_candidates = [
            cand
            for cand in active_candidates
            if cand.memory is not None and cand.memory.id not in violating_ids
        ]
        blocked_decisions = [
            ResolutionDecision(
                candidate_id=cand.id,
                action="instruction_blocked",
                reason="Blocked because candidate conflicts with an active custom instruction.",
                confidence=1.0,
            )
            for cand in violating_candidates
        ]
        if not compliant_candidates:
            return Result.ok(
                ConflictResolutionResult(
                    status=ConflictResolutionStatus.UNRESOLVED,
                    decisions=blocked_decisions,
                    unresolved_candidates=violating_candidates,
                    resolution_reason="All candidate memories conflict with active custom instructions.",
                    metadata={"rule": "all_candidates_violate_instructions"},
                )
            )
        keep_decisions = [
            ResolutionDecision(
                candidate_id=cand.id,
                action="keep",
                reason="Compliant with active custom instructions and non-conflicting.",
                confidence=0.9,
            )
            for cand in compliant_candidates
        ]
        return Result.ok(
            ConflictResolutionResult(
                status=ConflictResolutionStatus.RESOLVED,
                decisions=keep_decisions + blocked_decisions,
                preferred_candidates=compliant_candidates,
                unresolved_candidates=violating_candidates,
                resolution_reason="Blocked instruction-violating candidates while preserving compliant memories.",
                metadata={"rule": "custom_instruction_precedence"},
            )
        )