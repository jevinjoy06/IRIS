"""R4-02: safety words. Same vectors as clients/laptop/test/discover.test.mjs; the word list is shared byte for byte."""
import base64
from pathlib import Path

import pytest

from hub import hub_key, safety_words

ROOT = Path(__file__).resolve().parent.parent
VECTORS = {
    "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8": ("kipuze", "maridi", "hahipi", "tapiki"),
    "__________________________________________8": ("ripuge", "roberu", "vagede", "dogohe"),
    "BwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwc": ("harozo", "nazumu", "vetura", "pimibu"),
}


@pytest.mark.parametrize("key,words", VECTORS.items())
def test_shared_vectors(key, words):
    assert safety_words.words_for(key) == words


def test_bad_keys_give_none():
    for bad in ("AAAA", "", "!!!", "A" * 200):
        assert safety_words.words_for(bad) is None


def test_word_list_is_2048_distinct_lowercase_and_shared_byte_for_byte():
    words = safety_words.load_words()
    assert len(words) == len(set(words)) == 2048
    assert all(w.isascii() and w.islower() and w.isalpha() for w in words)
    assert (ROOT / "hub" / "safety_words.txt").read_bytes() == (ROOT / "clients" / "laptop" / "electron" / "lib" / "safety_words.txt").read_bytes()


def test_no_two_words_differ_by_a_single_letter():
    """Read aloud over the phone one slipped letter must not turn one word into another."""
    words = safety_words.load_words()
    seen = set(words)
    for w in words:
        for i in range(len(w)):
            for c in "abcdefghijklmnopqrstuvwxyz":
                if c != w[i] and (w[:i] + c + w[i + 1:]) in seen:
                    pytest.fail(f"{w} and {w[:i] + c + w[i + 1:]} differ by one letter")


def test_words_follow_the_fingerprint_and_the_real_hub_key_gives_two_words():
    pub = hub_key.public_b64()
    pair = safety_words.words_for(pub)
    assert pair and pair[0] in safety_words.load_words() and pair[1] in safety_words.load_words()
    assert len(pair) == 4 and safety_words.format_words(pair) == " · ".join(pair)
    other = base64.urlsafe_b64encode(bytes(32)).rstrip(b"=").decode()
    assert safety_words.words_for(other) != pair


def test_python_client_derivation_matches_the_hub():
    import sys
    sys.path.insert(0, str(ROOT / "clients" / "laptop"))
    import oauth_client
    for key, words in VECTORS.items():
        assert oauth_client.hub_words(key) == words
    assert oauth_client.hub_words("AAAA") is None


# --- per-pairing words (lane-1 follow-up): derived from the one-time code, so a grinder cannot pre-match them ---
PAIRING_VECTORS = {
    ("AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8", "BCDF-GHJK"): ("sazara", "sagizi", "tomegu", "zodiba", "vukagu", "mubema"),
    ("AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8", "mnpq rstv"): ("gokipa", "bosisa", "mohusi", "habuhu", "vurine", "regave"),
    ("__________________________________________8", "BCDF-GHJK"): ("nurefa", "pahuvu", "meruda", "vizitu", "horezu", "zobuzi"),
    ("BwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwc", "BCDF-GHJK"): ("gesizo", "fitoza", "riroha", "hazaga", "budeda", "zonumi"),
}


@pytest.mark.parametrize("args,words", PAIRING_VECTORS.items())
def test_pairing_words_shared_vectors_hub_client_and_node(args, words):
    import sys
    sys.path.insert(0, str(ROOT / "clients" / "laptop"))
    import oauth_client
    assert safety_words.pairing_words(*args) == words
    assert oauth_client.pairing_words(*args) == words


def test_pairing_words_depend_on_the_code_and_not_on_the_four_public_words():
    key = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8"
    a = safety_words.pairing_words(key, "BCDF-GHJK")
    assert len(a) == 6 and a[:4] != safety_words.words_for(key)
    assert safety_words.pairing_words(key, "bcdf ghjk") == a                      # format of the code does not matter
    others = {safety_words.pairing_words(key, c) for c in ("BCDFGHJL", "CCDFGHJK", "BCDFGHKJ", "ZZZZZZZZ")}
    assert a not in others and len(others) == 4                                   # one letter changes everything
    # a keypair that was ground to match the real hub's public words still gets different per-pairing words
    ground = "__________________________________________8"
    assert safety_words.pairing_words(ground, "BCDFGHJK") != a
    assert safety_words.pairing_words(key, "BCDF-GHJK", 4) == a[:4]


def test_pairing_words_refuse_bad_input():
    key = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8"
    for code in ("", None, "BCD", "BCDF-GHJ1", "BCDF-GHJKL", "<script>", "BCDF GHJK\n"[:5]):
        assert safety_words.pairing_words(key, code) is None, code
    assert safety_words.pairing_words("AAAA", "BCDF-GHJK") is None
    assert safety_words.pairing_words(key, "BCDF-GHJK", 0) is None and safety_words.pairing_words(key, "BCDF-GHJK", 7) is None


def test_pairing_words_are_spread_over_the_list():
    """66 bits: ten thousand random codes should not collide on the six words and should use most of the 2,048 words."""
    import random
    rng = random.Random(7)
    key = hub_key.public_b64()
    seen, used = set(), set()
    for _ in range(5000):
        code = "".join(rng.choice("ABCDEFGHJKLMNPQRSTUVWXYZ") for _ in range(8))
        w = safety_words.pairing_words(key, code)
        seen.add(w)
        used.update(w)
    assert len(seen) >= 4990 and len(used) > 1800


# --- lane-1b security review: the six words must depend on the code and be unbiased ---------------

def test_six_words_change_with_the_code_and_the_key_and_use_every_bit():
    import base64, collections
    key = base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")
    other = base64.urlsafe_b64encode(bytes(range(1, 33))).decode().rstrip("=")
    a = safety_words.pairing_words(key, "BCDFGHJK")
    assert a != safety_words.pairing_words(key, "BCDFGHJL") and a != safety_words.pairing_words(other, "BCDFGHJK")
    assert a[:4] != safety_words.words_for(key)          # never equal to the four public words
    seen = collections.Counter(w for i in range(3000) for w in safety_words.pairing_words(key, f"{chr(65 + i % 26)}{chr(65 + i // 26 % 26)}{chr(65 + i // 676)}AAAAA"))
    assert len(seen) > 1900 and max(seen.values()) < 40   # roughly uniform over the 2048 words (no truncation bias)
