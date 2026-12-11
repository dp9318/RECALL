"""Retrieval service interfaces and default implementations for RECALL."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from typing import Optional
from uuid import UUID

from contracts.base import MemoryStatus, Result, Scope
from contracts.memory import Memory, MemorySearchParams
from contracts.retrieval import RetrievalRequest, RetrievalResult


class RetrievalService(ABC):
    """Service interface for memory retrieval operations."""

    @abstractmethod
    def retrieve(self, request: RetrievalRequest) -> Result[RetrievalResult]:
        """Retrieve memories based on the request."""
        ...

    @abstractmethod
    def search_structured(self, params: MemorySearchParams) -> Result[list[Memory]]:
        """Perform structured/keyword-based search."""
        ...

    @abstractmethod
    def search_semantic(self, query: str, project_id: Optional[UUID], limit: int) -> Result[list[tuple[UUID, float]]]:
        """Perform semantic search. Returns (memory_id, score) tuples."""
        ...

    @abstractmethod
    def rank_results(self, memories: list[Memory], query: str, project_id: Optional[UUID]) -> list[Memory]:
        """Rank memories by relevance to query and project context."""
        ...

    @abstractmethod
    def detect_conflicts(self, memories: list[Memory], query: str) -> Result[list[Memory]]:
        """Detect potential conflicts among retrieved memories."""
        ...


class EmbeddingService(ABC):
    """Service interface for embedding generation."""

    @abstractmethod
    def generate_embedding(self, text: str) -> Result[list[float]]:
        """Generate embedding for text."""
        ...

    @abstractmethod
    def generate_embeddings(self, texts: list[str]) -> Result[list[list[float]]]:
        """Generate embeddings for multiple texts."""
        ...


class DefaultEmbeddingService(EmbeddingService):
    """Deterministic lexical vector utility; it is not semantic retrieval."""

    def __init__(self, dimensions: int = 64):
        self.dimensions = max(8, dimensions)

    @staticmethod
    def _tokenize(text: str) -> list[str]:
        if not text:
            return []
        text = text.lower()
        text = re.sub(r"[^a-z0-9]+", " ", text)
        return [token for token in text.split() if token]

    def generate_embedding(self, text: str) -> Result[list[float]]:
        tokens = self._tokenize(text)
        vector = [0.0] * self.dimensions
        if not tokens:
            return Result.ok(vector)
        for token in tokens:
            index = abs(sum(ord(char) for char in token)) % self.dimensions
            vector[index] += 1.0
        norm = sum(value * value for value in vector) ** 0.5
        if norm:
            vector = [value / norm for value in vector]
        return Result.ok(vector)

    def generate_embeddings(self, texts: list[str]) -> Result[list[list[float]]]:
        return Result.ok([self.generate_embedding(text).value for text in texts])


class DefaultRetrievalService(RetrievalService):
    """Default retrieval implementation combining structured and semantic evidence."""

    MIN_SEMANTIC_SIMILARITY = 0.22
    CORROBORATED_SEMANTIC_SIMILARITY = 0.15
    MIN_STRUCTURED_TOKEN_COVERAGE = 0.40
    STOP_WORDS = frozenset({
        "a", "an", "and", "are", "as", "at", "be", "by", "can", "did", "do",
        "does", "for", "from", "had", "has", "have", "how", "i", "in", "into",
        "is", "it", "its", "may", "might", "of", "on", "or", "our", "shall",
        "should", "so", "than", "that", "the", "their", "them", "then",
        "there", "these", "they", "this", "to", "was", "we", "were", "what",
        "when", "where", "which", "who", "why", "will", "with", "would",
        "you", "your",
    })

    def __init__(
        self,
        memory_repo=None,
        semantic_index=None,
        embedding_service: Optional[EmbeddingService] = None,
        limit: int = 20,
    ) -> None:
        self.memory_repo = memory_repo
        self.semantic_index = semantic_index
        self.embedding_service = embedding_service
        self.limit = limit

    def retrieve(self, request: RetrievalRequest) -> Result[RetrievalResult]:
        memories: list[Memory] = []
        structured_memories: list[Memory] = []
        semantic_scores: dict[UUID, float] = {}
        include_global = getattr(request, "include_global", True)
        raw_query = (request.query or "").strip()

        if raw_query and not self._tokenize(raw_query) and not self._extract_identifiers(raw_query):
            return Result.ok(
                RetrievalResult(
                    memories=[],
                    total_found=0,
                    semantic_results=0,
                    structured_results=0,
                    query=request.query,
                    project_id=request.project_id,
                    abstained=True,
                )
            )

        if request.use_structured:
            search_params = MemorySearchParams(
                query=request.query,
                project_id=request.project_id,
                session_id=request.session_id,
                limit=request.limit,
                include_historical=request.include_historical,
                include_global=include_global,
            )
            structured = self.search_structured(search_params)
            if not structured.success:
                return Result.err(structured.error or "Structured retrieval failed")
            structured_memories = [
                memory
                for memory in (structured.value or [])
                if self._is_eligible_memory(memory, request)
            ]
            memories.extend(structured_memories)

        if request.use_semantic:
            semantic_fetch_limit = request.limit
            if (not include_global or request.session_id is not None) and request.limit > 0:
                semantic_fetch_limit = min(max(request.limit * 4, 20), 200)
            semantic_hits = self.search_semantic(
                request.query, request.project_id, semantic_fetch_limit
            )
            if not semantic_hits.success:
                return Result.err(semantic_hits.error or "Semantic retrieval failed")
            if semantic_hits.value:
                hit_scores = dict(semantic_hits.value)
                semantic_ids = [memory_id for memory_id, _ in semantic_hits.value]
                if self.memory_repo is not None:
                    fetch_result = self.memory_repo.get_by_ids(semantic_ids)
                    if not fetch_result.success:
                        return Result.err(
                            fetch_result.error or "Failed to load canonical semantic results"
                        )
                    canonical = {
                        memory.id: memory for memory in (fetch_result.value or [])
                    }
                    for memory_id, _score in semantic_hits.value:
                        memory = canonical.get(memory_id)
                        if memory is None or not self._is_eligible_memory(memory, request):
                            continue
                        memories.append(memory)
                        semantic_scores[memory_id] = hit_scores[memory_id]
                else:
                    semantic_scores = hit_scores

        deduped: dict[UUID, Memory] = {}
        for memory in memories:
            if memory.id not in deduped:
                deduped[memory.id] = memory

        eligible_ranked_pool = [
            memory
            for memory in deduped.values()
            if self._passes_relevance_gate(memory, request, semantic_scores.get(memory.id))
        ]

        ranked = self._rank_with_semantic_scores(
            eligible_ranked_pool,
            request.query,
            request.project_id,
            semantic_scores,
        )
        ranked = ranked[: request.limit]

        semantic_result_count = sum(1 for memory in ranked if memory.id in semantic_scores)
        structured_result_count = sum(
            1
            for memory in ranked
            if any(cand.id == memory.id for cand in structured_memories)
        )
        abstained = bool((request.query or "").strip()) and len(ranked) == 0

        return Result.ok(
            RetrievalResult(
                memories=ranked,
                total_found=len(ranked),
                semantic_results=semantic_result_count,
                structured_results=structured_result_count,
                query=request.query,
                project_id=request.project_id,
                abstained=abstained,
            )
        )

    @staticmethod
    def _is_eligible_memory(memory: Memory, request: RetrievalRequest) -> bool:
        if memory.status == MemoryStatus.DELETED:
            return False
        if not memory.is_active():
            if not getattr(request, "include_historical", False):
                return False
            if memory.status not in {MemoryStatus.SUPERSEDED, MemoryStatus.ARCHIVED}:
                return False
        if request.project_id is not None:
            include_global = getattr(request, "include_global", True)
            in_target_project = memory.project_id == request.project_id
            in_allowed_global = (
                include_global
                and memory.project_id is None
                and memory.scope == Scope.GLOBAL
            )
            if not (in_target_project or in_allowed_global):
                return False
        if request.session_id is not None and memory.session_id != request.session_id:
            return False
        return True

    def _passes_relevance_gate(
        self,
        memory: Memory,
        request: RetrievalRequest,
        semantic_similarity: Optional[float],
    ) -> bool:
        query = (request.query or "").strip()
        if not query:
            return True

        query_tokens = self._tokenize(query)
        content_lower = (memory.content or "").lower()
        if query_tokens:
            if len(query.split()) == 1:
                exact_phrase = bool(
                    re.search(
                        rf"(?<![a-z0-9]){re.escape(query.lower())}(?![a-z0-9])",
                        content_lower,
                    )
                )
            else:
                exact_phrase = query.lower() in content_lower
        else:
            exact_phrase = False
        coverage = self._query_token_coverage(memory.content, query)
        identifier_hit = self._has_identifier_match(memory.content, query)

        # Structured exact/high-coverage/identifier relevance is monotonic: enabling
        # semantic search must never discard a memory that matched structurally.
        if exact_phrase or coverage >= self.MIN_STRUCTURED_TOKEN_COVERAGE or identifier_hit:
            return True
        if semantic_similarity is not None:
            if semantic_similarity >= self.MIN_SEMANTIC_SIMILARITY:
                return True
            if (
                semantic_similarity >= self.CORROBORATED_SEMANTIC_SIMILARITY
                and coverage >= 0.25
            ):
                return True
            return False

        return False

    def search_structured(self, params: MemorySearchParams) -> Result[list[Memory]]:
        if self.memory_repo is None:
            return Result.ok([])

        query_text = (params.query or "").strip()
        query_tokens = self._tokenize(query_text) if query_text else set()
        query_idents = self._extract_identifiers(query_text) if query_text else set()
        if query_text and not query_tokens and not query_idents:
            return Result.ok([])

        result = self.memory_repo.search(params)
        if not result.success:
            return Result.err(result.error or "Structured memory search failed")
        items = list(result.value.items if hasattr(result.value, "items") else (result.value or []))

        if query_text and len(items) < params.limit:
            fallback_params = MemorySearchParams(
                query=None,
                project_id=params.project_id,
                session_id=params.session_id,
                scope=params.scope,
                memory_type=params.memory_type,
                status=params.status,
                limit=max(params.limit * 10, 500),
                offset=0,
                include_historical=getattr(params, "include_historical", False),
                include_global=getattr(params, "include_global", False),
            )
            pool_res = self.memory_repo.search(fallback_params)
            if pool_res.success and pool_res.value is not None:
                pool_items = (
                    pool_res.value.items
                    if hasattr(pool_res.value, "items")
                    else (pool_res.value or [])
                )
                seen_ids = {item.id for item in items}
                extra_scored: list[tuple[float, Memory]] = []
                for candidate in pool_items:
                    if candidate.id in seen_ids:
                        continue
                    coverage = self._query_token_coverage(candidate.content, query_text)
                    ident_hit = self._has_identifier_match(candidate.content, query_text)
                    if coverage >= self.MIN_STRUCTURED_TOKEN_COVERAGE or ident_hit:
                        score = coverage + (0.5 if ident_hit else 0.0)
                        extra_scored.append((score, candidate))
                        seen_ids.add(candidate.id)
                extra_scored.sort(key=lambda pair: pair[0], reverse=True)
                items.extend(candidate for _, candidate in extra_scored)

        return Result.ok(items[: params.limit] if params.limit > 0 else items)

    def search_semantic(self, query: str, project_id: Optional[UUID], limit: int) -> Result[list[tuple[UUID, float]]]:
        if self.semantic_index is not None:
            result = self.semantic_index.search_similar(query, project_id, limit)
            if not result.success:
                return Result.err(result.error or "Semantic search failed")
            return Result.ok(result.value or [])

        return Result.err(
            "Semantic retrieval is unavailable because no semantic index is configured. "
            "Install and configure RECALL's semantic extra, or disable semantic "
            "retrieval explicitly for this request."
        )

    def rank_results(self, memories: list[Memory], query: str, project_id: Optional[UUID]) -> list[Memory]:
        if not memories:
            return []

        ranked = []
        for memory in memories:
            score = self._base_result_score(memory, query, project_id)
            ranked.append((memory, score))

        ranked.sort(key=lambda item: item[1], reverse=True)
        return [memory for memory, _ in ranked]

    def _rank_with_semantic_scores(
        self,
        memories: list[Memory],
        query: str,
        project_id: Optional[UUID],
        semantic_scores: dict[UUID, float],
    ) -> list[Memory]:
        ranked = [
            (
                memory,
                self._base_result_score(memory, query, project_id)
                + self._query_token_coverage(memory.content, query) * 0.25
                + max(semantic_scores.get(memory.id, 0.0), 0.0) * 0.75,
            )
            for memory in memories
        ]
        ranked.sort(key=lambda item: item[1], reverse=True)
        return [memory for memory, _ in ranked]

    def _base_result_score(
        self,
        memory: Memory,
        query: str,
        project_id: Optional[UUID],
    ) -> float:
        score = self._keyword_similarity(memory.content, query)
        score += 0.15 if memory.project_id == project_id else 0.0
        score += 0.2 if memory.is_active() else 0.0
        score += (
            0.1
            if memory.provenance in {"user_explicit", "explicit_user_update"}
            else 0.0
        )
        return score

    def detect_conflicts(self, memories: list[Memory], query: str) -> Result[list[Memory]]:
        if len(memories) < 2:
            return Result.ok([])

        conflicts: list[Memory] = []
        for index, left in enumerate(memories):
            for right in memories[index + 1 :]:
                if left.id == right.id:
                    continue
                if left.project_id != right.project_id and left.project_id is not None and right.project_id is not None:
                    continue
                if not left.is_active() or not right.is_active():
                    continue
                left_tokens = set(self._tokenize(left.content))
                right_tokens = set(self._tokenize(right.content))
                overlap = len(left_tokens & right_tokens)
                if overlap == 0 and query:
                    continue
                if self._keyword_similarity(left.content, right.content) > 0.15:
                    conflicts.extend([left, right])
        seen: set[UUID] = set()
        ordered: list[Memory] = []
        for memory in conflicts:
            if memory.id not in seen:
                seen.add(memory.id)
                ordered.append(memory)
        return Result.ok(ordered)

    @staticmethod
    def _extract_identifiers(text: str) -> set[str]:
        if not text:
            return set()
        identifiers: set[str] = set()
        for raw in re.findall(r"[A-Za-z0-9_]+", text):
            lowered = raw.lower()
            if lowered in DefaultRetrievalService.STOP_WORDS:
                continue
            has_snake = "_" in raw and len(raw.strip("_")) >= 3
            has_camel = any(c.islower() for c in raw) and any(c.isupper() for c in raw)
            has_digit_mixed = any(c.isalpha() for c in raw) and any(c.isdigit() for c in raw)
            is_upper_token = raw.isupper() and len(raw) >= 3
            if has_snake or has_camel or has_digit_mixed or is_upper_token:
                identifiers.add(lowered)
        return identifiers

    @staticmethod
    def _tokenize(text: str) -> set[str]:
        if not text:
            return set()
        # Split CamelCase and underscores while preserving full composite tokens
        split_camel = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
        split_camel = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", split_camel)
        sub_tokens = re.sub(r"[^a-z0-9]+", " ", split_camel.lower()).split()
        raw_compounds = re.findall(r"[a-z0-9_]{3,}", text.lower())
        all_tokens = set(sub_tokens) | {tok.strip("_") for tok in raw_compounds if tok.strip("_")}
        return {
            token
            for token in all_tokens
            if token and token not in DefaultRetrievalService.STOP_WORDS
        }

    @staticmethod
    def _query_token_coverage(content: str, query: str) -> float:
        query_tokens = DefaultRetrievalService._tokenize(query)
        if not query_tokens or not content:
            return 0.0
        content_tokens = DefaultRetrievalService._tokenize(content)
        if not content_tokens:
            return 0.0
        return len(content_tokens & query_tokens) / len(query_tokens)

    @staticmethod
    def _has_identifier_match(content: str, query: str) -> bool:
        q_idents = DefaultRetrievalService._extract_identifiers(query)
        if not q_idents or not content:
            return False
        content_words = {w.lower() for w in re.findall(r"[A-Za-z0-9_]+", content)}
        content_idents = DefaultRetrievalService._extract_identifiers(content)
        return bool(q_idents & (content_words | content_idents))

    @staticmethod
    def _keyword_similarity(left: str, right: str) -> float:
        if not left or not right:
            return 0.0
        left_tokens = DefaultRetrievalService._tokenize(left)
        right_tokens = DefaultRetrievalService._tokenize(right)
        if not left_tokens or not right_tokens:
            return 0.0
        overlap = len(left_tokens & right_tokens)
        denominator = max(len(left_tokens), len(right_tokens))
        if denominator == 0:
            return 0.0
        return overlap / denominator
