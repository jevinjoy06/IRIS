"""Safety words: four words derived from the hub's public key (R4-02, hardened by the lane-1 security review).
Identical derivation to ``clients/laptop/electron/lib/safety_words.js``; ``tests/test_safety_words.py`` pins both to
shared vectors.

    h = SHA-256(raw public key); v = first 44 bits of h; word i = LIST[(v >> (11 * (3 - i))) & 0x7ff], i = 0..3

The words are the owner's only check that a discovered hub is HIS hub, and they are public (anyone can read the real
hub's key), so an impostor can grind keypairs until the words match. Two words (22 bits) fell to ~4 million keypairs,
minutes on a laptop; four words (44 bits) cost ~1.7e13 keypairs. The pinned key stays the real defence afterwards.
"""
from __future__ import annotations

import base64
import hashlib
import re
from functools import lru_cache
from pathlib import Path

WORDS_FILE = Path(__file__).resolve().parent / "safety_words.txt"


@lru_cache(maxsize=1)
def load_words(path: str | None = None) -> tuple[str, ...]:
    words = tuple(w for w in Path(path or WORDS_FILE).read_text(encoding="ascii").splitlines() if w)
    if len(words) != 2048 or len(set(words)) != 2048:
        raise ValueError("safety word list must hold 2048 distinct words")
    return words


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def words_for(pub_b64: str) -> tuple[str, str, str, str] | None:
    """The four words for a public key (urlsafe base64), or None when it is not a 32-byte key."""
    try:
        raw = _unb64(pub_b64)
    except (ValueError, TypeError):
        return None
    if len(raw) != 32:
        return None
    h = hashlib.sha256(raw).digest()
    v = int.from_bytes(h[:6], "big") >> 4
    words = load_words()
    return tuple(words[(v >> (11 * (3 - i))) & 0x7FF] for i in range(4))  # type: ignore[return-value]


PAIRING_WORDS = 6
_CODE_RE = re.compile(r"^[A-Z]{8}$")


def pairing_words(pub_b64: str, code: str, count: int = PAIRING_WORDS) -> tuple[str, ...] | None:
    """Per-pairing safety words (lane-1 follow-up): ``SHA-256("iris-sas-v1" 0x00 raw_key 0x00 CODE)``, first
    ``11 * count`` bits, one word per 11 bits. CODE is the one-time pairing code (8 letters, no dash) the hub made for THIS
    pairing and the owner types on the new device before anything is sent, so a rogue hub that ground a keypair to
    match the real hub's public four words has no idea which words this pairing needs (it does not know the code until
    the owner has already compared). Six words = 66 bits. Identical in ``oauth_client.pairing_words`` and
    ``electron/lib/safety_words.js`` (pinned by shared vectors). None for a bad key or code."""
    try:
        raw = _unb64(pub_b64)
    except (ValueError, TypeError):
        return None
    clean = re.sub(r"[\s-]", "", str(code or "")).upper()
    if len(raw) != 32 or not _CODE_RE.match(clean) or not 1 <= count <= 6:
        return None
    h = hashlib.sha256(b"iris-sas-v1\x00" + raw + b"\x00" + clean.encode("ascii")).digest()
    v = int.from_bytes(h[:9], "big") >> 6   # the first 66 bits
    words = load_words()
    return tuple(words[(v >> (11 * (5 - i))) & 0x7FF] for i in range(count))


def format_words(pair: tuple[str, ...] | None) -> str:
    return " · ".join(pair) if pair else ""
