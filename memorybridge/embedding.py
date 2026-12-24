from __future__ import annotations

import asyncio
import hashlib
import math
from typing import Any

import httpx

EMBEDDING_INPUT_STRATEGY = "utf8-head-middle-tail-v1"
EMBEDDING_INPUT_MAX_BYTES = 2048


def embedding_input(text: str) -> tuple[str, dict[str, Any]]:
    """Project only derived vector input; never replace the archived/search text."""
    raw = text.encode("utf-8", errors="replace")
    full_text = len(raw) <= EMBEDDING_INPUT_MAX_BYTES
    if full_text:
        projected = raw.decode("utf-8")
    else:
        separator = "\n[...]\n"
        budget = EMBEDDING_INPUT_MAX_BYTES - 2 * len(separator.encode())
        head = budget // 3
        middle = budget // 3
        tail = budget - head - middle
        start = (len(raw) - middle) // 2
        # Discard only partial boundary codepoints, never emit malformed UTF-8.
        projected = separator.join(part.decode("utf-8", errors="ignore") for part in (
            raw[:head], raw[start:start + middle], raw[-tail:],
        ))
    encoded = projected.encode("utf-8")
    return projected, {
        "strategy": EMBEDDING_INPUT_STRATEGY,
        "version": 1,
        "budget_bytes": EMBEDDING_INPUT_MAX_BYTES,
        "source_bytes": len(raw),
        "input_bytes": len(encoded),
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        "input_sha256": hashlib.sha256(encoded).hexdigest(),
        "full_text": full_text,
    }


def embedding_error_kind(status_code: int | None) -> str:
    if status_code in {400, 413, 422}:
        return "input_rejected"
    if status_code in {401, 403}:
        return "authentication"
    if status_code == 429:
        return "rate_limit"
    if status_code is not None and status_code >= 500:
        return "provider_unavailable"
    return "unavailable"


class EmbeddingUnavailable(RuntimeError):
    def __init__(
        self, message: str, *, status_code: int | None = None, kind: str | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.kind = kind or embedding_error_kind(status_code)
        self.retryable = self.kind not in {"input_rejected", "context_length", "authentication"}


class OpenAICompatibleEmbedding:
    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        api_key: str = "",
        expected_dim: int | None = None,
        timeout: float = 30.0,
    ) -> None:
        headers = {"content-type": "application/json"}
        if api_key:
            headers["authorization"] = f"Bearer {api_key}"
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.expected_dim = expected_dim
        self.timeout = timeout
        self._client = httpx.AsyncClient(headers=headers, timeout=timeout)

    async def close(self) -> None:
        await self._client.aclose()

    async def embed(self, text: str, *, timeout: float | None = None) -> list[float]:
        return (await self.embed_many([text], timeout=timeout))[0]

    async def embed_many(
        self, texts: list[str], *, timeout: float | None = None
    ) -> list[list[float]]:
        if not texts:
            return []
        body: dict[str, object] = {"model": self.model, "input": texts}
        if self.expected_dim:
            body["dimensions"] = self.expected_dim
        deadline = self.timeout if timeout is None else timeout
        limits = httpx.Timeout(deadline, connect=min(5.0, deadline), pool=min(5.0, deadline),
                               write=min(10.0, deadline))
        try:
            # One request, no retries. A read timeout alone does not bound total
            # wall time when a slow provider keeps producing response bytes.
            async with asyncio.timeout(deadline):
                response = await self._client.post(f"{self.base_url}/embeddings", json=body, timeout=limits)
            response.raise_for_status()
            rows = response.json()["data"]
            if len(rows) != len(texts):
                raise ValueError("embedding provider returned the wrong number of vectors")
            if all(isinstance(row.get("index"), int) for row in rows):
                rows = sorted(rows, key=lambda row: row["index"])
                if [row["index"] for row in rows] != list(range(len(texts))):
                    raise ValueError("embedding provider returned invalid vector indices")
            vectors = [[float(value) for value in row["embedding"]] for row in rows]
        except httpx.HTTPStatusError as exc:
            kind = embedding_error_kind(exc.response.status_code)
            if exc.response.status_code in {400, 413, 422}:
                detail = exc.response.text[:4096].lower()
                if "context" in detail or "input length" in detail:
                    kind = "context_length"
            raise EmbeddingUnavailable(
                f"embedding provider returned HTTP {exc.response.status_code}",
                status_code=exc.response.status_code,
                kind=kind,
            ) from exc
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise EmbeddingUnavailable("embedding request timed out", kind="timeout") from exc
        except Exception as exc:  # provider/network errors are deliberately degradable
            # Never persist/log a provider body, request text, URL or credential.
            raise EmbeddingUnavailable(f"embedding unavailable: {type(exc).__name__}") from exc
        for vector in vectors:
            if not vector or all(value == 0.0 for value in vector):
                raise EmbeddingUnavailable("embedding provider returned an empty/all-zero vector")
            if any(math.isnan(value) or math.isinf(value) for value in vector):
                raise EmbeddingUnavailable("embedding provider returned NaN/Inf")
            if self.expected_dim is not None and len(vector) != self.expected_dim:
                raise EmbeddingUnavailable(
                    f"embedding dimension mismatch: expected {self.expected_dim}, got {len(vector)}"
                )
        if len({len(vector) for vector in vectors}) != 1:
            raise EmbeddingUnavailable("embedding provider returned mixed vector dimensions")
        return vectors
