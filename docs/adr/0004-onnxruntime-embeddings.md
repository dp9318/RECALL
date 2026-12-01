# ADR 0004: Default ONNX Runtime Embedding Provider (`v3.2.0`)

- **Status:** Accepted (`feat/onnxruntime-3.2.0`)
- **Date:** 2026-12-01

## Context

RECALL `3.1.4` used `sentence-transformers` (backed by PyTorch, Transformers, SciPy, SymPy, and scikit-learn) as its default embedding dependency. That added ~854 MB to `.venv\Lib\site-packages` (bringing the runtime environment to ~1.4 GB) while `chromadb` already bundles `onnxruntime` and `tokenizers`.

## Decision

1. Make **`onnxruntime`** (`chromadb.utils.embedding_functions.ONNXMiniLM_L6_V2`, model `all-MiniLM-L6-v2`) the default `EmbeddingService` in `intelligence/embeddings.py` (`OnnxEmbeddingService`).
2. Keep `sentence-transformers` supported via `RECALL_EMBEDDING_PROVIDER=sentence-transformers` and optional PEP 621 extra `.[semantic-torch]` for custom Hugging Face models.
3. Preserve vector-space compatibility in `SQLiteSemanticIndexRepository` across equivalent `all-MiniLM-L6-v2` identities (`sentence-transformers/all-MiniLM-L6-v2` and `onnxruntime` `all-MiniLM-L6-v2`), verified at `1.000000` cosine similarity.

## Consequences

- Eliminates ~854 MB of PyTorch/Transformers/SciPy runtime packages from the default distribution while keeping identical 384-dimensional cosine embeddings.
- Existing `~/.recall/recall.sqlite3.chromadb` collections remain compatible without mandatory re-indexing.
