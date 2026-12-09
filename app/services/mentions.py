"""Was a work item really talked about in a standup? A deterministic check on the LLM's extraction.

The extraction prompt lists the member's active work items so the model can look ids up, and a model (a small
local one especially) tends to hand the whole list back as "matched", with summaries such as "No update" or a
rewording of the title. Every matched item must therefore pass two plain checks before it counts as mentioned:

1. Its summary does not say the item was not talked about ("Not mentioned", "No update provided", ...).
2. The meeting text (notes, action items and transcript) refers to it: by id (``#1234``, ``story 1234``, or a bare
   number of four digits or more), or by at least one distinctive word of its title. When the notes give the member
   lines of their own (``Alex:`` or a ``### Alex`` section), only those lines, their transcript lines and their
   action items count: an item someone else talked about is not the member's update. A word is distinctive when it
   is not a common English or work word ("the", "implement", "story", "test", ...) and, for a member with three or
   more items, it is not in the titles of more than half of them: an area or epic prefix such as "Checkout" or
   "Automation" does not say which item was meant. A title with no distinctive word can only be matched by id.

Words are compared after light stemming (plurals, -ing, -ed), and a shared prefix of four letters or more also
counts ("auth" matches "authentication").

For each kept item the check also records what was said about it (``said``): the clause of the meeting that refers
to it, preferring the member's own lines (a ``Name:`` prefix, a ``### Name`` section, their transcript lines or
their action items), then a clause with its id, then the one with the most title words. The weekly summaries show
that, because a model's own ``summary`` is often just the item's title again (:func:`update_text`).

Plain Python: no LLM, no network.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

# Bump when the rules change: stored extractions checked under an older version are checked again.
MENTION_CHECK_VERSION = 3  # 2: kept items record what was said about them; 3: the member's own lines decide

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

# Words that add nothing to an item's title: "Working on the checkout retry" says no more than "Checkout retry".
FILLER_WORDS = _words("""
    work working worked progress continue continued continuing ongoing still currently also item items story stories
    task tasks bug bugs ticket tickets update updates updated regarding related wip mention mentioned discuss
    discussed talked spoke said going will
""")

_BOLD_LINE = re.compile(r"^\s*(?:\*\*|__)[^*_]+(?:\*\*|__)\s*:?\s*$")
_HEADING = re.compile(r"^\s*#{1,6}\s+")
_BULLET = re.compile(r"^\s*(?:[-*•+>]|\d{1,2}[.)])\s+")
_MARKUP = re.compile(r"\*\*|__|`")
_LABEL = re.compile(r"^([^:\n]{1,40}?):\s+(?=\S)")
_CLAUSE_END = re.compile(r"(?<=[^\s.]{3}[.!?])\s+(?=[A-Z0-9#\"'(])|;\s+")
MAX_LABEL_WORDS = 4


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
_FILLER_STEMS = frozenset(stem(w) for w in FILLER_WORDS)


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


def _name_words(name: str | None) -> list[str]:
    return [w.casefold() for w in _WORD.findall(name or "")]


def is_person(label: str | None, name: str | None) -> bool:
    """Whether a notes label ("Alex", "Alex A.", "Alpha, Alex") names the member called ``name``."""
    said, full = _name_words(label), _name_words(name)
    if not said or not full or len(said) > MAX_LABEL_WORDS:
        return False
    return set(said) <= set(full) or said[0] == full[0]


# Who or what a line is about. Notes: (section heading, the line's own "Name:" / "Topic:" prefix), either "".
# Action items and transcript lines: (owner or speaker,).
Labels = tuple[str, ...]


def _is_member(labels: Labels, name: str | None) -> bool:
    return any(is_person(label, name) for label in labels)


def _prefix(text: str) -> str:
    """A short ``Label:`` at the start of ``text`` ("Alex", "Payment retry", "#101"), else ``""``."""
    match = _LABEL.match(text)
    label = match.group(1).strip() if match else ""
    return label if label and len(label.split()) <= MAX_LABEL_WORDS else ""


def _note_segments(notes: str) -> list[tuple[Labels, str]]:
    """``(labels, line)`` for each line of the notes. A heading (``### Alex``, ``**Alex**``, ``Updates:``) names
    a section; a line's own ``Label:`` prefix is a person or a topic. Both are kept as labels, and the prefix stays
    in the text, since a topic prefix is often the item's name."""
    out: list[tuple[Labels, str]] = []
    section = ""
    for raw in notes.splitlines():
        if not raw.strip():
            continue
        heading = bool(_HEADING.match(raw) or _BOLD_LINE.match(raw))
        line = _BULLET.sub("", _HEADING.sub("", _MARKUP.sub("", raw))).strip()
        if not line:
            continue
        if heading or (line.endswith(":") and len(line.split()) <= MAX_LABEL_WORDS):
            section = line.rstrip(":").strip()
            out.append((("", ""), section))  # a topic heading may name an item
            continue
        prefix = _prefix(line)
        out.append(((section, "" if any(c.isdigit() for c in prefix) else prefix), line))
    return out


NOTES, ACTION_ITEMS, TRANSCRIPT = "notes", "action_items", "transcript"


def meeting_segments(meeting: Mapping[str, Any]) -> list[tuple[Labels, str, str]]:
    """``(labels, text, source)``: notes lines, then action items (labelled with their owner), then transcript
    lines (with their speaker)."""
    out = [(labels, text, NOTES) for labels, text in _note_segments(str(meeting.get("notes") or ""))]
    out += [((a.get("assignee_name") or "",), str(a.get("title") or ""), ACTION_ITEMS)
            for a in meeting.get("action_items") or []]
    out += [((s.get("speaker") or "",), str(s.get("text") or ""), TRANSCRIPT) for s in meeting.get("transcript") or []]
    return [seg for seg in out if seg[1].strip()]


def _clauses(segments: Iterable[tuple[Labels, str, str]]) -> list[tuple[Labels, str, int, str]]:
    """``(labels, clause, block, source)``: each line split into sentences and ``;``-separated parts. A ``Name:``
    later in a line starts that person's part of it: a new label and a new block (what one person said in one go)."""
    out = []
    block = 0
    for labels, text, source in segments:
        block += 1
        current = labels
        for index, part in enumerate(_CLAUSE_END.split(" ".join(text.split()))):
            part = part.strip(" ;,")
            speaker = _prefix(part) if index else ""
            if speaker and not any(c.isdigit() for c in speaker):  # someone else, or a new topic, takes over
                current = (labels[0], speaker) if source == NOTES else (speaker,)
                block += 1
            if len(part.split()) >= 2:
                out.append((current, part, block, source))
    return out


_ID_LABEL = re.compile(rf"(?:{_ID_WORDS}\s*)?#?\s?\d+", re.IGNORECASE)


def _without_own_prefix(text: str, name: str | None) -> str:
    """Drop a leading "Alex:" (the member) or "#101:" (an id) from what is shown; keep a topic prefix."""
    prefix = _prefix(text)
    if prefix and (is_person(prefix, name) or _ID_LABEL.fullmatch(prefix)):
        return text[_LABEL.match(text).end():]  # type: ignore[union-attr]
    return text


def _same_word(a: str, b: str) -> bool:
    if a == b:
        return True
    short, long_ = sorted((a, b), key=len)
    return len(short) >= MIN_PREFIX and long_.startswith(short)


def adds_to_title(text: str | None, title: str | None) -> bool:
    """Whether ``text`` says more than the item's title ("Fixed the flaky test", not "Working on <title>")."""
    title_stems = _content_stems(title or "")
    return any(s not in _FILLER_STEMS and not any(_same_word(s, t) for t in title_stems)
               for s in _content_stems(text or ""))


def shares_words(text: str | None, source: str | None) -> bool:
    """Whether ``text`` uses at least one of the content words of ``source`` (a rewrite still about the same thing)."""
    source_stems = _content_stems(source or "")
    return any(s not in _FILLER_STEMS and any(_same_word(s, t) for t in source_stems)
               for s in _content_stems(text or ""))


def tidy(text: str | None) -> str:
    """One line, first letter capitalised, no trailing separator."""
    text = " ".join(str(text or "").split()).strip(" ;,")
    return text[:1].upper() + text[1:]


def update_text(item: Mapping[str, Any], title: str | None) -> str:
    """What the member reported about an item: the meeting's own words when they say more than the title, else the
    LLM's summary when that does, else "" (the item came up, with nothing more said)."""
    for candidate in (item.get("said"), item.get("summary")):
        if candidate and not says_not_discussed(candidate) and adds_to_title(candidate, title):
            return tidy(candidate)
    return ""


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
    """The words of one meeting, indexed for the id and keyword checks, and split into labelled clauses."""

    def __init__(self, text: str, segments: Sequence[tuple[Labels, str, str]] | None = None) -> None:
        self.text = text
        self.stems = _content_stems(text)
        self._ordered = sorted(self.stems)
        if segments is None:
            segments = [(labels, line, NOTES) for labels, line in _note_segments(text)]
        self.clauses = _clauses(segments)
        self._clause_stems = [_content_stems(c[1]) for c in self.clauses]

    @classmethod
    def from_meeting(cls, meeting: Mapping[str, Any]) -> MeetingText:
        return cls(meeting_text(meeting), meeting_segments(meeting))

    def has_word(self, word: str) -> bool:
        if word in self.stems:
            return True
        if len(word) < MIN_PREFIX:
            return False
        if any(word[:n] in self.stems for n in range(MIN_PREFIX, len(word))):
            return True  # a shorter form was said: "auth" for "authentication"
        i = bisect_left(self._ordered, word)
        return i < len(self._ordered) and self._ordered[i].startswith(word)  # a longer form was said

    @staticmethod
    def _id_pattern(work_item_id: int) -> re.Pattern[str]:
        n = str(int(work_item_id))
        patterns = [rf"#\s?{n}(?!\d)", rf"\b{_ID_WORDS}\s*[#:]?\s*{n}(?!\d)"]
        if len(n) >= MIN_BARE_ID_DIGITS:
            patterns.append(rf"(?<![\w/.:-]){n}(?!\w|[/.:-]\d)")  # not part of a word, date, time or version
        return re.compile("|".join(patterns), re.IGNORECASE)

    def has_id(self, work_item_id: int) -> bool:
        return self._id_pattern(work_item_id).search(self.text) is not None

    def own_clauses(self, member_name: str | None) -> list[int]:
        """The member's own clauses, when the notes give them lines of their own (else ``[]``: the notes are not
        split by person, so the whole meeting counts)."""
        own = [i for i, c in enumerate(self.clauses) if _is_member(c[0], member_name)]
        return own if any(self.clauses[i][3] == NOTES for i in own) else []

    def _refers(self, index: int, pattern: re.Pattern[str], words: Iterable[str]) -> bool:
        return pattern.search(self.clauses[index][1]) is not None or self._hits(index, words) > 0

    def mentions(self, work_item_id: int, keywords: Iterable[str], member_name: str | None = None) -> bool:
        own = self.own_clauses(member_name)
        if own:
            pattern, words = self._id_pattern(work_item_id), list(keywords)
            return any(self._refers(i, pattern, words) for i in own)
        return self.has_id(work_item_id) or any(self.has_word(k) for k in keywords)

    def _hits(self, index: int, words: Iterable[str]) -> int:
        stems = self._clause_stems[index]
        return sum(1 for k in words if any(_same_word(k, s) for s in stems))

    def said_about(self, work_item_id: int, keywords: Iterable[str], member_name: str | None = None,
                   other_items: Iterable[tuple[int, Iterable[str]]] = ()) -> str:
        """What the meeting says about the item: the clause that best refers to it (the member's own lines first,
        then a clause with its id, then the most title words), followed by the rest of that line up to a clause
        about another item (``other_items``: ``(id, title keywords)``), so "...; PR is in review" stays with it."""
        pattern, words = self._id_pattern(work_item_id), list(keywords)
        best: tuple[tuple[bool, bool, int, int], int] | None = None
        for index, (labels, clause, _block, _source) in enumerate(self.clauses):
            by_id = pattern.search(clause) is not None
            hits = self._hits(index, words)
            if not by_id and not hits:
                continue
            score = (_is_member(labels, member_name), by_id, min(hits, 3), -index)
            if best is None or score > best[0]:
                best = (score, index)
        if best is None:
            return ""
        start = best[1]
        others = [(self._id_pattern(wid), list(words)) for wid, words in other_items]
        parts = [self.clauses[start][1]]
        for index in range(start + 1, len(self.clauses)):
            if self.clauses[index][2] != self.clauses[start][2] or any(self._refers(index, p, w) for p, w in others):
                break
            parts.append(self.clauses[index][1])
        text = _without_own_prefix(parts[0], member_name)
        for part in parts[1:]:
            text += (" " if text.endswith((".", "!", "?")) else "; ") + part
        return tidy(text)


def check_mentions(
    matched: Sequence[Mapping[str, Any]], titles: Mapping[int, str], text: str | MeetingText,
    member_name: str | None = None,
) -> tuple[list[dict[str, Any]], list[int]]:
    """Split the LLM's matched items into those the meeting really refers to and the ids left out.

    ``matched`` is ``[{id, summary}]``; ``titles`` maps every work item of the member (as listed in the prompt) to
    its title, so shared words can be told from distinctive ones. Each kept item gets ``said``: what the meeting
    says about it (see :meth:`MeetingText.said_about`; ``""`` when no clause can be singled out).
    """
    words = text if isinstance(text, MeetingText) else MeetingText(text)
    keywords = title_keywords({**titles, **{int(m["id"]): titles.get(int(m["id"]), "") for m in matched}})
    kept: list[dict[str, Any]] = []
    left_out: list[int] = []
    for m in matched:
        wid = int(m["id"])
        if says_not_discussed(m.get("summary")) or not words.mentions(wid, keywords.get(wid, frozenset()), member_name):
            left_out.append(wid)
        else:
            others = [(other, k) for other, k in keywords.items() if other != wid]
            kept.append({**m, "said": words.said_about(wid, keywords.get(wid, frozenset()), member_name, others)})
    return kept, sorted(set(left_out))
