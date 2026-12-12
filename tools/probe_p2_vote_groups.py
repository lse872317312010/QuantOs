"""Offline candidate for two dissent clauses. Never used by the frozen scorer."""

import re
from dataclasses import dataclass
from datetime import datetime

from probe_p2_dissent import _NAME, MAX_BYTES, MAX_PARAGRAPHS

from quantos.data.fomc import FomcArchive, _paragraphs
from quantos.evidence.fomc import FomcStatementEvidenceProvider
from quantos.learning import EvidenceLink

_TARGET = "the target range for the federal funds rate"
_GROUP = (
    rf"{_NAME}(?: and {_NAME})?, who preferred "
    rf"(?:no change to {_TARGET}|to maintain {_TARGET}|"
    rf"to (?:lower|raise) {_TARGET} by (?:1/4|1/2) percentage point)"
    r"(?: at this meeting)?"
)
_SUPPORTER = rf"{_NAME}(?:, (?:Chair|Vice Chair))?"
_SUPPORT = rf"{_SUPPORTER}(?:; {_SUPPORTER}){{0,10}}; and {_SUPPORTER}"
# Only accept a complete paragraph. Never return a subset after a failed clause.
_VOTE = re.compile(
    rf"(?:Voting for the monetary policy action were (?P<support>{_SUPPORT})\. )?"
    rf"Voting against (?:the monetary policy|this) action were (?P<first>{_GROUP})[,;] "
    rf"and (?P<second>{_GROUP})\."
)


@dataclass(frozen=True)
class VoteGroup:
    voters: tuple[str, ...]
    preference: str
    span: tuple[int, int]  # Half-open character offsets in StatementVersion.paragraph().


@dataclass(frozen=True)
class VoteParagraph:
    link: EvidenceLink
    paragraph: int
    groups: tuple[VoteGroup, ...]


def parse_groups(text: str) -> tuple[VoteGroup, ...]:
    """Empty means abstention, including negation, unknown wording or repeated names."""
    if len(text.encode("utf-8")) > MAX_BYTES:
        raise ValueError("paragraph exceeds probe limit")
    match = _VOTE.fullmatch(text)
    if not match:
        return ()
    supporters = (
        [item.split(",")[0] for item in re.split(r"; (?:and )?", match["support"])]
        if match["support"]
        else []
    )
    seen = set(supporters)
    if len(seen) != len(supporters):
        return ()
    groups = []
    for key in ("first", "second"):
        names, preference = match[key].split(", who preferred ")
        voters = tuple(names.split(" and "))
        if len(set(voters)) != len(voters) or seen.intersection(voters):
            return ()
        seen.update(voters)
        groups.append(VoteGroup(voters, preference.removeprefix("to "), match.span(key)))
    return tuple(groups)


def inspect_vote(archive: FomcArchive, uri: str, cutoff: datetime, paragraph: int) -> VoteParagraph:
    """Resolve one requested paragraph, keeping both groups under one citation."""
    active = archive.as_of(uri, cutoff)
    if len(active.raw_body) > MAX_BYTES:
        raise ValueError("statement exceeds probe limit")
    if len(_paragraphs(active.raw_body)) > MAX_PARAGRAPHS:
        raise ValueError("paragraph limit exceeded")
    text = active.paragraph(paragraph)
    link = FomcStatementEvidenceProvider(archive, uri, paragraph).evidence_link(
        cutoff, version_id=active.version_id
    )
    return VoteParagraph(link, paragraph, parse_groups(text))
