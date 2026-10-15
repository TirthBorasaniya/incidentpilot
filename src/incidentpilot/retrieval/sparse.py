"""BM25 sparse vectors computed in project code, because fastembed 0.2.7 has no sparse model.
Documents carry the BM25 term-frequency component; Qdrant applies IDF server-side through
the collection's IDF modifier, so the score of a query is the BM25 score of the document."""

import hashlib
import re
from collections import Counter

# ============= Constants =============

BM25_K1 = 1.2
BM25_B = 0.75
TOKEN_PATTERN = re.compile(r"[a-z0-9_]+")
STOPWORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "has",
        "have",
        "in",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "that",
        "the",
        "this",
        "to",
        "was",
        "were",
        "will",
        "with",
        "not",
        "no",
        "if",
        "then",
        "than",
        "when",
        "which",
        "while",
        "into",
        "over",
        "under",
        "after",
        "before",
    ]
)
INDEX_SPACE = 2**31 - 1


def tokenize(text: str) -> list[str]:
    """
    Lowercase, split on non-word characters, and drop stopwords and one-character tokens.

    Parameters
    ----------
    text : str
        Input text.

    Returns
    -------
    tokens_list : list[str]
        Tokens in order; metric names such as `sandbox_input_psi` stay whole.
    """
    return [
        token
        for token in TOKEN_PATTERN.findall(text.lower())
        if len(token) > 1 and token not in STOPWORDS
    ]


def term_index(token: str) -> int:
    """One-line helper mapping a token to a stable sparse index (not process-salted)."""
    return (
        int.from_bytes(hashlib.blake2b(token.encode(), digest_size=4).digest(), "big") % INDEX_SPACE
    )


def document_vector(text: str, average_length: float) -> tuple[list[int], list[float]]:
    """
    BM25 term-frequency weights of a document.

    Parameters
    ----------
    text : str
        Document text.
    average_length : float
        Mean token count over the corpus.

    Returns
    -------
    indices : list[int]
        Sorted term indices.
    values : list[float]
        `tf (k1 + 1) / (tf + k1 (1 - b + b dl / avgdl))` per term.
    """
    tokens_list = tokenize(text)
    counts = Counter(term_index(token) for token in tokens_list)
    length_norm = 1 - BM25_B + BM25_B * len(tokens_list) / max(average_length, 1.0)
    indices = sorted(counts)
    values = [
        counts[index] * (BM25_K1 + 1) / (counts[index] + BM25_K1 * length_norm) for index in indices
    ]
    return indices, values


def query_vector(text: str) -> tuple[list[int], list[float]]:
    """
    Query weights: 1 per distinct term; IDF is applied by Qdrant.

    Parameters
    ----------
    text : str
        Query text.

    Returns
    -------
    indices : list[int]
        Sorted term indices.
    values : list[float]
        All ones.
    """
    indices = sorted({term_index(token) for token in tokenize(text)})
    return indices, [1.0] * len(indices)


def average_document_length(texts_list: list[str]) -> float:
    """One-line helper returning the mean token count of a corpus."""
    return sum(len(tokenize(text)) for text in texts_list) / max(len(texts_list), 1)
