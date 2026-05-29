"""Offline embeddings for EXOCORTEX GraphRAG.

This module intentionally avoids LLM calls, hosted APIs, and runtime model
downloads. It uses feature hashing over words, word bigrams, and character
trigrams to produce deterministic vectors suitable for Chroma cosine search.

The result is less "semantic" than a neural embedding model, but it is fast,
private, reproducible, and excellent as a always-on retrieval backbone for a
personal knowledge base.
"""

from __future__ import annotations

import hashlib
import math
import re
import unicodedata


EMBEDDING_DIMENSIONS = 512

_TOKEN_RE = re.compile(r"[a-z0-9_#+.-]{2,}")
_STOPWORDS = {
    "avec", "dans", "pour", "des", "les", "une", "que", "qui", "sur",
    "the", "and", "or", "de", "du", "la", "le", "un", "to", "of",
    "en", "et", "est", "ce", "ces", "son", "ses", "aux", "au", "par",
    "pas", "plus", "mais", "donc", "comme", "from", "this", "that",
}


def _normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _tokens(text: str) -> list[str]:
    return [
        token
        for token in _TOKEN_RE.findall(_normalize(text))
        if token not in _STOPWORDS
    ]


def _hash_feature(feature: str) -> tuple[int, float]:
    digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
    value = int.from_bytes(digest, "big")
    index = value % EMBEDDING_DIMENSIONS
    sign = 1.0 if (value >> 63) == 0 else -1.0
    return index, sign


def embed_text(text: str) -> list[float]:
    """Return a deterministic unit vector for *text*."""
    vector = [0.0] * EMBEDDING_DIMENSIONS
    tokens = _tokens(text)
    if not tokens:
        return vector

    features: list[tuple[str, float]] = []
    features.extend((f"w:{token}", 1.0) for token in tokens)
    features.extend(
        (f"b:{left}_{right}", 1.25)
        for left, right in zip(tokens, tokens[1:])
    )
    for token in tokens:
        if len(token) < 4:
            continue
        padded = f"_{token}_"
        features.extend((f"c:{padded[i:i + 3]}", 0.35) for i in range(len(padded) - 2))

    for feature, weight in features:
        index, sign = _hash_feature(feature)
        vector[index] += sign * weight

    norm = math.sqrt(sum(value * value for value in vector))
    if norm <= 0.0:
        return vector
    return [round(value / norm, 6) for value in vector]


def embed_texts(texts: list[str]) -> list[list[float]]:
    """Return deterministic unit vectors for a batch of texts."""
    return [embed_text(text) for text in texts]
