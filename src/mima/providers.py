"""Embedding adapters. Each resolved provider accepts a batch of clipped strings."""

import array
import http.client
import json
import os
import urllib.request
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

from mima import diagnostics
from mima.config import INSTALLATION

type Batch = tuple[str, list[bytes]]
type Provider = Callable[[list[str]], Batch | None]

PROVIDERS = ("local", "off", "gemini", "openai", "compatible", "ollama")
EMBED_TIMEOUT_S = 4.0
GEMINI_BATCH_TIMEOUT_S = 15.0
MAX_EMBED_CHARS = 4000


def pack_vec(values: list[float]) -> bytes:
    return array.array("f", values).tobytes()


def _resolve(provider: str | None) -> tuple[str, Provider] | None:
    """Bind credentials only for the chosen adapter. Legacy libraries may auto-select."""
    explicit = os.environ.get("MIMA_EMBED_PROVIDER", "").strip().lower()
    if explicit and provider and explicit != provider:
        diagnostics.event("embedding.skipped", reason="provider_conflict")
        return None
    provider = provider or explicit
    if provider == "local":
        return "local", _embed_local
    if provider == "off":
        diagnostics.event("embedding.skipped", reason="off")
        return None
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    openai_key = os.environ.get("OPENAI_API_KEY", "").strip()
    custom_key = os.environ.get("MIMA_EMBED_API_KEY", "").strip()
    url = os.environ.get("MIMA_EMBED_URL", "").strip()
    if not provider:
        if gemini_key:
            provider = "gemini"
        elif custom_key or openai_key or url.rstrip("/").endswith("/embeddings"):
            return ("compatible" if url else "openai", partial(
                _embed_openai_compat, url=url or "https://api.openai.com/v1/embeddings",
                api_key=custom_key or openai_key))
        elif url:
            provider = "ollama"
    if provider == "gemini" and gemini_key:
        return provider, partial(_embed_gemini, api_key=gemini_key)
    if provider == "openai" and openai_key:
        return provider, partial(_embed_openai_compat, url="https://api.openai.com/v1/embeddings", api_key=openai_key)
    if provider == "compatible" and url:
        return provider, partial(_embed_openai_compat, url=url, api_key=custom_key)
    if provider == "ollama" and url:
        return provider, partial(_embed_ollama, url=url)
    diagnostics.event("embedding.skipped", reason="unconfigured")
    return None


def embed_texts(texts: list[str], *, provider: str | None = None) -> Batch | None:
    if not texts or os.environ.get("MIMA_NO_EMBED") == "1":
        diagnostics.event("embedding.skipped", reason="disabled" if texts else "empty")
        return None
    resolved = _resolve(provider)
    if resolved is None:
        return None
    name, embed = resolved
    result = embed([text[:MAX_EMBED_CHARS] for text in texts])
    diagnostics.event("embedding.batch", provider=name, count=len(texts), success=result is not None)
    return result


def _embed_gemini(texts: list[str], api_key: str) -> Batch | None:
    model = os.environ.get("MIMA_GEMINI_EMBED_MODEL", "gemini-embedding-001")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:batchEmbedContents"
    reqs = [{"model": f"models/{model}", "content": {"parts": [{"text": t}]}} for t in texts]
    body = json.dumps({"requests": reqs}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )
    timeout = GEMINI_BATCH_TIMEOUT_S if len(texts) > 1 else EMBED_TIMEOUT_S
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        embs = [pack_vec(e["values"]) for e in data["embeddings"]]
        return (model, embs) if len(embs) == len(texts) else None
    except (http.client.HTTPException, OSError, KeyError, ValueError, TypeError, OverflowError) as exc:
        diagnostics.event("embedding.error", error=type(exc).__name__)
        return None


def _embed_openai_compat(texts: list[str], url: str, api_key: str) -> Batch | None:
    if not url.startswith(("http://", "https://")):
        return None
    model = os.environ.get("MIMA_EMBED_MODEL", "text-embedding-3-small")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    body = json.dumps({"model": model, "input": texts}).encode("utf-8")
    try:
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=EMBED_TIMEOUT_S) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        items = sorted(data["data"], key=lambda d: d.get("index", 0))
        embs = [pack_vec(item["embedding"]) for item in items]
        return (model, embs) if len(embs) == len(texts) else None
    except (http.client.HTTPException, OSError, KeyError, ValueError, TypeError, AttributeError, OverflowError) as exc:
        diagnostics.event("embedding.error", error=type(exc).__name__)
        return None


def _embed_ollama(texts: list[str], url: str) -> Batch | None:
    if not url.startswith(("http://", "https://")):
        return None
    model = os.environ.get("MIMA_EMBED_MODEL", "nomic-embed-text")
    body = json.dumps({"model": model, "input": texts}).encode("utf-8")
    try:
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=EMBED_TIMEOUT_S) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        embs = [pack_vec(v) for v in data["embeddings"]]
        return (model, embs) if len(embs) == len(texts) else None
    except (http.client.HTTPException, OSError, KeyError, ValueError, TypeError, OverflowError) as exc:
        diagnostics.event("embedding.error", error=type(exc).__name__)
        return None


_LOCAL_MODELS: dict[str, Any] = {}


def _embed_local(texts: list[str]) -> Batch | None:
    model = os.environ.get("MIMA_EMBED_MODEL", "BAAI/bge-small-en-v1.5")
    stage = "load"
    try:
        embedder = _LOCAL_MODELS.get(model)
        if embedder is None:
            from fastembed import TextEmbedding

            cache = os.environ.get("FASTEMBED_CACHE_PATH") or str(
                Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / INSTALLATION / "models"
            )
            embedder = TextEmbedding(model_name=model, cache_dir=cache)
            _LOCAL_MODELS[model] = embedder
        stage = "encode"
        embs = [pack_vec([float(x) for x in v]) for v in embedder.embed(texts)]
        return (model, embs) if len(embs) == len(texts) else None
    except Exception as exc:
        diagnostics.event("embedding.error", error=type(exc).__name__, stage=stage)
        return None
