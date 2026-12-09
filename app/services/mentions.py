"""Was a work item really talked about in a standup? A deterministic check on the LLM's extraction.

The extraction prompt lists the member's active work items so the model can look ids up, and a model (a small
local one especially) tends to hand the whole list back as "matched", with summaries such as "No update" or a
rewording of the title. Every matched item must therefore pass two plain checks before it counts as mentioned:

1. Its summary does not say the item was not talked about ("Not mentioned", "No update provided", ...).
2. The meeting text (notes, action items and transcript) refers to it: by id (``#1234``, ``story 1234``, or a bare
   number of four digits or more), or by at least one distinctive word of its title. A word is distinctive when it
   is not a common English or work word ("the", "implement", "story", "test", ...) and, for a member with three or
   more items, it is not in the titles of more than half of them: an area or epic prefix such as "Checkout" or
   "Automation" does not say which item was meant. A title with no distinctive word can only be matched by id.

Words are compared after light stemming (plurals, -ing, -ed), and a shared prefix of four letters or more also
counts ("auth" matches "authentication"). Plain Python: no LLM, no network.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

# Bump when the rules change: stored extractions checked under an older version are checked again.
MENTION_CHECK_VERSION = 1

MIN_WORD = 3
MIN_PREFIX = 4
SHARED_TITLE_SHARE = 0.5  # a word in more than half of a member's titles is not distinctive
MIN_ITEMS_FOR_SHARED = 3
MIN_BARE_ID_DIGITS = 4

_WORD = re.compile(r"[^\W_]+")


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


STOP_WORDS = _words("""
    about above after again against all also and any are around because been before being below between both but
    can could did does doing done down during each few for from further had has have having here how into its just
    may more most must not now off once only other our out over own same should some such than that the their them
    then there these they this those through too under until upon very via was were what when where which while who
    why will with within without would yet you your
""")

# Words that appear in almost any standup or title, whatever the item.
GENERIC_WORDS = _words("""
    add added adding allow api app application backend bug bugs build change changes check code create created
    creating defect defects dev develop development enable epic feature features fix fixed fixes fixing frontend
    implement implementation implemented implementing improve improvement improvements issue issues item items make
    new page pbi qa refactor remove review spike story stories support task tasks team test tested testing tests
    ticket tickets update updated updates updating use user users using work working
""")

_NOT_DISCUSSED = re.compile(
    r"\bnot\s+(?:explicitly\s+|specifically\s+|directly\s+|actually\s+)?"
    r"(?:mentioned|discussed|covered|referenced|talked\s+about|reported\s+on|brought\s+up|addressed)\b"
    r"|\bno\s+(?:explicit\s+|specific\s+|direct\s+)?(?:mention|discussion|reference)\b"
    r"|\b(?:did\s+not|didn[’']t|does\s+not|doesn[’']t)\s+(?:explicitly\s+|specifically\s+)?"
    r"(?:mention|discuss|talk\s+about|refer\s+to|bring\s+up|address|report\s+on|give|provide|share)\b"
    r"|\bno\s+(?:specific\s+|new\s+|explicit\s+|clear\s+)?(?:updates?|progress|information|details?)\s+"
    r"(?:was\s+|were\s+)?(?:given|provided|reported|mentioned|shared|available|discussed)\b"
    r"|^\W*(?:no\s+(?:specific\s+|new\s+)?updates?|n/?a|none|nothing|unknown|not\s+applicable|no\s+information)\W*$"
    r"|^\W+$",  # only punctuation, such as "-"
    re.IGNORECASE,
)
_ID_WORDS = r"(?:item|story|bug|task|ticket|pbi|feature|defect|ado|wi|card|epic|issue|us)"


def stem(word: str) -> str:
    """Lower-case and strip a plural, -ing or -ed ending (just enough for titles and standup notes)."""
    w = word.casefold()
    if len(w) >= 5 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) >= 5 and w.endswith(("shes", "ches", "xes", "sses", "zes")):
        return w[:-2]
    if len(w) >= 6 and w.endswith("ing"):
        return w[:-3]
    if len(w) >= 5 and w.endswith("ed"):
        return w[:-2]
    if len(w) >= 4 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    return w


_GENERIC_STEMS = frozenset(stem(w) for w in GENERIC_WORDS)


def _content_stems(text: str) -> set[str]:
    """Stems of the words worth comparing: not numbers, not too short, not stop words."""
    return {stem(w) for w in _WORD.findall(text)
            if len(w) >= MIN_WORD and not w.isdigit() and w.casefold() not in STOP_WORDS}


def says_not_discussed(summary: str | None) -> bool:
    """The LLM's own summary says the item did not come up (an item listed only because it was in the prompt)."""
    return bool(summary) and bool(_NOT_DISCUSSED.search(" ".join(str(summary).split())))


def meeting_text(meeting: Mapping[str, Any]) -> str:
    """Everything said or written in a meeting: notes, action items and the transcript."""
    parts = [str(meeting.get("notes") or "")]
    parts += [str(a.get("title") or "") for a in meeting.get("action_items") or []]
    parts += [str(s.get("text") or "") for s in meeting.get("transcript") or []]
    return "\n".join(p for p in parts if p)


def title_keywords(titles: Mapping[int, str]) -> dict[int, frozenset[str]]:
    """The distinctive title words of each of one member's work items (see the module docstring)."""
    words = {wid: frozenset(s for s in _content_stems(title or "") if s not in _GENERIC_STEMS)
             for wid, title in titles.items()}
    if len(words) < MIN_ITEMS_FOR_SHARED:
        return words
    counts = Counter(s for stems in words.values() for s in stems)
    shared = {s for s, n in counts.items() if n > SHARED_TITLE_SHARE * len(words)}
    # A title made only of shared words keeps them: better a broad match than none.
    return {wid: (stems - shared) or stems for wid, stems in words.items()}


class MeetingText:
    """The words of one meeting, indexed for the id and keyword checks."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.stems = _content_stems(text)
        self._ordered = sorted(self.stems)

    def has_word(self, word: str) -> bool:
        if word in self.stems:
            return True
        if len(word) < MIN_PREFIX:
            return False
        if any(word[:n] in self.stems for n in range(MIN_PREFIX, len(word))):
            return True  # a shorter form was said: "auth" for "authentication"
        i = bisect_left(self._ordered, word)
        return i < len(self._ordered) and self._ordered[i].startswith(word)  # a longer form was said

    def has_id(self, work_item_id: int) -> bool:
        n = str(int(work_item_id))
        patterns = [rf"#\s?{n}(?!\d)", rf"\b{_ID_WORDS}\s*[#:]?\s*{n}(?!\d)"]
        if len(n) >= MIN_BARE_ID_DIGITS:
            patterns.append(rf"(?<![\w/.:-]){n}(?!\w|[/.:-]\d)")  # not part of a word, date, time or version
        return re.search("|".join(patterns), self.text, re.IGNORECASE) is not None

    def mentions(self, work_item_id: int, keywords: Iterable[str]) -> bool:
        return self.has_id(work_item_id) or any(self.has_word(k) for k in keywords)


def check_mentions(
    matched: Sequence[Mapping[str, Any]], titles: Mapping[int, str], text: str | MeetingText
) -> tuple[list[dict[str, Any]], list[int]]:
    """Split the LLM's matched items into those the meeting really refers to and the ids left out.

    ``matched`` is ``[{id, summary}]``; ``titles`` maps every work item of the member (as listed in the prompt) to
    its title, so shared words can be told from distinctive ones.
    """
    words = text if isinstance(text, MeetingText) else MeetingText(text)
    keywords = title_keywords({**titles, **{int(m["id"]): titles.get(int(m["id"]), "") for m in matched}})
    kept: list[dict[str, Any]] = []
    left_out: list[int] = []
    for m in matched:
        wid = int(m["id"])
        if says_not_discussed(m.get("summary")) or not words.mentions(wid, keywords.get(wid, frozenset())):
            left_out.append(wid)
        else:
            kept.append(dict(m))
    return kept, sorted(set(left_out))
