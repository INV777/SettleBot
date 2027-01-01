"""The look-alike rules lookalike.skeleton() folds with, besides Unicode's confusables.

Kept apart from lookalike.py because scripts/make_confusables.py folds with them too while it writes
settlebot/confusables.py: importing them must not need that file, which may be missing or out of date.
"""
from __future__ import annotations

# Visual confusables, folded to one canonical letter (multi-char first).
MULTI = [("rn", "m"), ("vv", "w"), ("cl", "d"), ("lh", "h"), ("lc", "k")]
SINGLE = str.maketrans({"0": "o", "1": "l", "i": "l", "3": "e", "5": "s", "8": "b", "q": "g", "u": "v"})
CYRILLIC = str.maketrans({"а": "a", "ь": "b", "с": "c", "ԁ": "d", "е": "e", "ԍ": "g", "һ": "h", "і": "i",
                          "ј": "j", "к": "k", "ӏ": "l", "м": "m", "о": "o", "р": "p", "ԛ": "q", "ѕ": "s",
                          "т": "t", "ѵ": "v", "ԝ": "w", "х": "x", "у": "y"})
