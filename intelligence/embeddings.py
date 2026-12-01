"""Local embedding providers used by semantic retrieval."""

from __future__ import annotations

import os
from dataclasses import dataclass
from threading import Lock
from typing import Any

from contracts.base import Result
from intelligence.retrieval import EmbeddingService

SUPPORTED_EMBEDDING_PROVIDERS = ("onnxruntime", "sentence-transformers")
_SUPPORTED_ONNX_MODELS = {"all-MiniLM-L6-v2", "sentence-transformers/all-MiniLM-L6-v2"}


@dataclass(frozen=True)
class EmbeddingConfig:
    """Configuration for the local embedding provider."""

    provider: str = "onnxruntime"
    model: str = "all-MiniLM-L6-v2"
    device: str = "cpu"

    def __post_init__(self) -> None:
        if self.provider not in SUPPORTED_EMBEDDING_PROVIDERS:
            raise ValueError(
                "Unsupported RECALL_EMBEDDING_PROVIDER "
                f"{self.provider!r}; supported values: {SUPPORTED_EMBEDDING_PROVIDERS}"
            )
        if not self.model.strip():
            raise ValueError("RECALL_EMBEDDING_MODEL must not be empty")
        if not self.device.strip():
            raise ValueError("RECALL_EMBEDDING_DEVICE must not be empty")

    @classmethod
    def from_env(cls) -> EmbeddingConfig:
        """Read the documented local embedding configuration."""
        provider = os.environ.get("RECALL_EMBEDDING_PROVIDER", "onnxruntime").strip() or "onnxruntime"
        default_model = (
            "sentence-transformers/all-MiniLM-L6-v2"
            if provider == "sentence-transformers"
            else "all-MiniLM-L6-v2"
        )
        return cls(
            provider=provider,
            model=os.environ.get("RECALL_EMBEDDING_MODEL", default_model),
            device=os.environ.get("RECALL_EMBEDDING_DEVICE", "cpu"),
        )


class OnnxEmbeddingService(EmbeddingService):
    """Lightweight ONNX Runtime implementation of EmbeddingService (all-MiniLM-L6-v2)."""

    _REQUIRED_ONNX_FILES = (
        "config.json",
        "model.onnx",
        "special_tokens_map.json",
        "tokenizer_config.json",
        "tokenizer.json",
        "vocab.txt",
    )

    def __init__(self, config: EmbeddingConfig) -> None:
        self.config = config
        self._session: Any = None
        self._tokenizer: Any = None
        self._load_error: str | None = None
        self._load_lock = Lock()

    def generate_embedding(self, text: str) -> Result[list[float]]:
        result = self.generate_embeddings([text])
        if not result.success:
            return Result.err(result.error or "Embedding generation failed")
        return Result.ok((result.value or [[]])[0])

    def generate_embeddings(
        self, texts: list[str], *, batch_size: int = 32
    ) -> Result[list[list[float]]]:
        if not texts:
            return Result.ok([])

        model_result = self._get_model()
        if not model_result.success:
            return Result.err(model_result.error or "ONNX embedding model unavailable")
        session, tokenizer = model_result.value
        try:
            import numpy as np

            all_vectors: list[list[float]] = []
            for start in range(0, len(texts), batch_size):
                batch = texts[start : start + batch_size]
                encoded = tokenizer.encode_batch(batch)
                input_ids = np.array([e.ids for e in encoded], dtype=np.int64)
                attention_mask = np.array([e.attention_mask for e in encoded], dtype=np.int64)
                token_type_ids = np.zeros_like(input_ids, dtype=np.int64)

                last_hidden_state = session.run(
                    None,
                    {
                        "input_ids": input_ids,
                        "attention_mask": attention_mask,
                        "token_type_ids": token_type_ids,
                    },
                )[0]

                mask_expanded = np.broadcast_to(
                    np.expand_dims(attention_mask, -1), last_hidden_state.shape
                )
                pooled = np.sum(last_hidden_state * mask_expanded, axis=1) / np.clip(
                    mask_expanded.sum(axis=1), a_min=1e-9, a_max=None
                )
                norms = np.linalg.norm(pooled, axis=1, keepdims=True)
                norms = np.where(norms == 0, 1e-12, norms)
                normalized = (pooled / norms).astype(np.float32)
                all_vectors.extend(normalized.tolist())
            return Result.ok(all_vectors)
        except Exception as exc:
            return Result.err(
                f"ONNX embedding failed for model {self.config.model!r}: {exc}"
            )

    def _get_model(self) -> Result[tuple[Any, Any]]:
        if self._session is not None and self._tokenizer is not None:
            return Result.ok((self._session, self._tokenizer))
        if self._load_error is not None:
            return Result.err(self._load_error)

        with self._load_lock:
            if self._session is not None and self._tokenizer is not None:
                return Result.ok((self._session, self._tokenizer))
            if self._load_error is not None:
                return Result.err(self._load_error)

            if self.config.model not in _SUPPORTED_ONNX_MODELS:
                self._load_error = (
                    f"Unsupported ONNX embedding model {self.config.model!r}. "
                    f"Supported ONNX models: {sorted(_SUPPORTED_ONNX_MODELS)}. "
                    "Set RECALL_EMBEDDING_PROVIDER=sentence-transformers for custom Hugging Face models."
                )
                return Result.err(self._load_error)

            try:
                from pathlib import Path
                import onnxruntime as ort
                from tokenizers import Tokenizer
                from chromadb.utils.embedding_functions import ONNXMiniLM_L6_V2

                model_dir = (
                    Path(ONNXMiniLM_L6_V2.DOWNLOAD_PATH)
                    / ONNXMiniLM_L6_V2.EXTRACTED_FOLDER_NAME
                )
                if not all((model_dir / fname).is_file() for fname in self._REQUIRED_ONNX_FILES):
                    ONNXMiniLM_L6_V2()._download_model_if_not_exists()

                tokenizer = Tokenizer.from_file(str(model_dir / "tokenizer.json"))
                tokenizer.enable_truncation(max_length=256)
                tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")

                so = ort.SessionOptions()
                so.log_severity_level = 3
                so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
                so.intra_op_num_threads = min(4, os.cpu_count() or 4)
                so.inter_op_num_threads = 1

                providers = (
                    ["CPUExecutionProvider"]
                    if self.config.device.lower() == "cpu"
                    else ort.get_available_providers()
                )
                session = ort.InferenceSession(
                    str(model_dir / "model.onnx"),
                    providers=providers,
                    sess_options=so,
                )
                self._tokenizer = tokenizer
                self._session = session
                return Result.ok((self._session, self._tokenizer))
            except Exception as exc:
                self._load_error = (
                    f"Could not initialize ONNX Runtime embedding model "
                    f"{self.config.model!r}: {exc}. "
                    "Install RECALL's semantic extra with `python -m pip install -e '.[semantic]'`."
                )
                return Result.err(self._load_error)

    def warmup(self) -> Result[bool]:
        """Download/load ONNX model weights and execute a 1-token dummy forward pass."""
        res = self.generate_embeddings(["warmup"])
        if not res.success:
            return Result.err(res.error or "ONNX embedding warmup failed")
        return Result.ok(True)


class SentenceTransformerEmbeddingService(EmbeddingService):
    """Lazy, local Sentence Transformers implementation of EmbeddingService."""

    def __init__(self, config: EmbeddingConfig) -> None:
        self.config = config
        self._model: Any = None
        self._load_error: str | None = None
        self._load_lock = Lock()

    def generate_embedding(self, text: str) -> Result[list[float]]:
        result = self.generate_embeddings([text])
        if not result.success:
            return Result.err(result.error or "Embedding generation failed")
        return Result.ok((result.value or [[]])[0])

    def generate_embeddings(self, texts: list[str]) -> Result[list[list[float]]]:
        if not texts:
            return Result.ok([])

        model_result = self._get_model()
        if not model_result.success:
            return Result.err(model_result.error or "Embedding model unavailable")
        try:
            vectors = model_result.value.encode(
                texts,
                convert_to_numpy=True,
                normalize_embeddings=True,
            )
            return Result.ok(vectors.tolist())
        except Exception as exc:
            return Result.err(
                f"Sentence Transformers embedding failed for model "
                f"{self.config.model!r} on {self.config.device}: {exc}"
            )

    def _get_model(self) -> Result[Any]:
        if self._model is not None:
            return Result.ok(self._model)
        if self._load_error is not None:
            return Result.err(self._load_error)

        with self._load_lock:
            if self._model is not None:
                return Result.ok(self._model)
            if self._load_error is not None:
                return Result.err(self._load_error)
            try:
                from sentence_transformers import SentenceTransformer

                cache_errors: tuple[type[Exception], ...] = (OSError, ValueError)
                try:
                    from huggingface_hub.utils import (
                        CorruptedCacheException,
                        EntryNotFoundError,
                        SafetensorsParsingError,
                    )

                    cache_errors = (
                        OSError,
                        ValueError,
                        CorruptedCacheException,
                        EntryNotFoundError,
                        SafetensorsParsingError,
                    )
                except ImportError:
                    pass

                try:
                    self._model = SentenceTransformer(
                        self.config.model,
                        device=self.config.device,
                        local_files_only=True,
                    )
                except cache_errors:
                    self._model = SentenceTransformer(
                        self.config.model,
                        device=self.config.device,
                    )
                return Result.ok(self._model)
            except Exception as exc:
                self._load_error = (
                    f"Could not load Sentence Transformers model "
                    f"{self.config.model!r} on {self.config.device}: {exc}. "
                    "Install RECALL's semantic extra with "
                    "`python -m pip install -e '.[semantic-torch]'`, then verify "
                    "the model name and local model cache/network access."
                )
                return Result.err(self._load_error)

    def warmup(self) -> Result[bool]:
        """Pre-load model weights and perform a 1-token dummy forward pass."""
        model_result = self._get_model()
        if not model_result.success:
            return Result.err(model_result.error or "Embedding model unavailable")
        try:
            model_result.value.encode(["warmup"], convert_to_numpy=True, normalize_embeddings=True)
            return Result.ok(True)
        except Exception as exc:
            return Result.err(f"Embedding warmup forward pass failed: {exc}")


def create_embedding_service(config: EmbeddingConfig) -> EmbeddingService:
    """Create the configured local EmbeddingService instance."""
    if config.provider == "onnxruntime":
        return OnnxEmbeddingService(config)
    return SentenceTransformerEmbeddingService(config)


class ChromaSentenceTransformerEmbeddingFunction:
    """Chroma embedding-function adapter using the configured local provider."""

    def __init__(
        self,
        service: EmbeddingService,
        config: EmbeddingConfig,
    ) -> None:
        self._service = service
        self._config = config

    def __call__(self, input: list[str]) -> list[list[float]]:
        result = self._service.generate_embeddings(input)
        if not result.success:
            raise RuntimeError(result.error or "Embedding generation failed")
        return result.value or []

    def embed_query(self, input: list[str]) -> list[list[float]]:
        return self(input)

    def warmup(self) -> Result[bool]:
        """Warm up the underlying embedding service."""
        if hasattr(self._service, "warmup"):
            return self._service.warmup()
        return Result.ok(True)

    @staticmethod
    def name() -> str:
        return "recall_sentence_transformers"

    def is_legacy(self) -> bool:
        return False

    def default_space(self) -> str:
        return "cosine"

    def supported_spaces(self) -> list[str]:
        return ["cosine"]

    def get_config(self) -> dict[str, str]:
        return {
            "provider": self._config.provider,
            "model": self._config.model,
            "device": self._config.device,
        }

    @staticmethod
    def build_from_config(config: dict[str, Any]) -> ChromaSentenceTransformerEmbeddingFunction:
        embedding_config = EmbeddingConfig(
            provider=config["provider"],
            model=config["model"],
            device=config["device"],
        )
        return ChromaSentenceTransformerEmbeddingFunction(
            create_embedding_service(embedding_config),
            embedding_config,
        )


ChromaEmbeddingFunction = ChromaSentenceTransformerEmbeddingFunction
