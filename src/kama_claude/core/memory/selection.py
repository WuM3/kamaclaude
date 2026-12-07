from __future__ import annotations

import re
from collections.abc import Iterable

from kama_claude.core.compact.budget import estimate_tokens

_WORD = re.compile(r"[\u3400-\u9fff]+|[^\W_\u3400-\u9fff]+")
_STOP_WORDS = frozenset("a an are can do for how i in is of on please the to what we".split())


def search_terms(text: str) -> set[str]:
    terms: set[str] = set()
    for word in _WORD.findall(text.casefold()):
        if "\u3400" <= word[0] <= "\u9fff":
            # Character pairs match overlapping Chinese phrases without a tokenizer dependency.
            terms.update(word[i:i + 2] for i in range(len(word) - 1))
        elif len(word) > 1 and word not in _STOP_WORDS:
            terms.add(word.removesuffix("s") if len(word) > 3 else word)
    return terms


def join_with_budget(items: Iterable[str], budget: int, *, limit: int) -> str:
    selected: list[str] = []
    for item in items:
        cost = estimate_tokens(item + "\n\n")
        if cost > budget:
            continue
        selected.append(item)
        budget -= cost
        if len(selected) == limit:
            break
    return "\n\n".join(selected)
