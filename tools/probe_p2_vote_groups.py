"""Offline dissent and roll-call probes. Never used by the frozen scorer."""

import re
from dataclasses import dataclass
from datetime import datetime

from probe_p2_dissent import _NAME, MAX_BYTES, MAX_PARAGRAPHS, signals

from quantos.data.fomc import EXTRACTION_VERSION, FomcArchive, _paragraphs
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
    rf"Voting against (?:the monetary policy|this) action (?P<verb>was|were) "
    rf"(?P<first>{_GROUP})(?:[,;] and (?P<second>{_GROUP}))?\."
    rf"(?: Absent and not voting was (?P<absent>{_NAME})\.)?"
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


@dataclass(frozen=True)
class RollCall:
    supporters: tuple[str, ...]
    groups: tuple[VoteGroup, ...]
    absent: tuple[str, ...]


def _parse(text: str) -> RollCall | None:
    if len(text.encode("utf-8")) > MAX_BYTES:
        raise ValueError("paragraph exceeds probe limit")
    match = _VOTE.fullmatch(text)
    if not match:
        return None
    supporters = (
        tuple(item.split(",")[0] for item in re.split(r"; (?:and )?", match["support"]))
        if match["support"]
        else ()
    )
    absent = (match["absent"],) if match["absent"] else ()
    groups = []
    for key in ("first", "second"):
        if match[key] is None:
            continue
        names, preference = match[key].split(", who preferred ")
        voters = tuple(names.split(" and "))
        groups.append(VoteGroup(voters, preference.removeprefix("to "), match.span(key)))
    dissenters = tuple(name for group in groups for name in group.voters)
    if (match["verb"] == "was") != (len(dissenters) == 1):
        return None
    names = supporters + dissenters + absent
    if len(set(names)) != len(names):
        return None
    return RollCall(supporters, tuple(groups), absent)


def parse_groups(text: str) -> tuple[VoteGroup, ...]:
    """Preserve the original two-clause experiment, including its abstentions."""
    roll = _parse(text)
    if roll is None or len(roll.groups) != 2 or roll.absent:
        return ()
    return roll.groups


def parse_roll_call(text: str) -> RollCall | None:
    """Require a supporter list and one or two complete dissent clauses."""
    roll = _parse(text)
    return roll if roll and roll.supporters else None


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


def check_counts(archive: FomcArchive, uri: str, cutoff: datetime) -> dict:
    """Compare the explicit tally and named votes in one active revision only."""
    active = archive.as_of(uri, cutoff)
    if len(active.raw_body) > MAX_BYTES:
        raise ValueError("statement exceeds probe limit")
    if active.extraction_version != EXTRACTION_VERSION:
        raise ValueError("unsupported statement extraction version")
    paragraphs = _paragraphs(active.raw_body)
    if len(paragraphs) > MAX_PARAGRAPHS:
        raise ValueError("paragraph limit exceeded")
    tallies, lists, unresolved = [], [], []
    for number, text in enumerate(paragraphs, 1):
        tally = signals(text).get("tally")
        roll = _parse(text)
        if not tally and not roll and not re.search(
            r"\b(?:vot(?:e[ds]?|ing)|dissent\w*|against|absent)\b", text, re.IGNORECASE
        ):
            continue
        link = FomcStatementEvidenceProvider(archive, uri, number).evidence_link(
            cutoff, version_id=active.version_id
        )
        citation = {"paragraph": number, "id": link.evidence_id}
        if tally:
            tallies.append({**citation, "for": tally[0], "against": tally[1]})
        elif roll:
            lists.append({
                **citation,
                "for": len(roll.supporters) or None,
                "against": sum(len(group.voters) for group in roll.groups),
                "groups": len(roll.groups),
                "absent": len(roll.absent) or None,
            })
        else:
            unresolved.append(citation)

    status = "insufficient"
    if len({(t["for"], t["against"]) for t in tallies}) > 1:
        status = "conflict"
    elif len(lists) > 1 or len(tallies) > 1:
        status = "ambiguous"
    elif tallies and lists:
        stated, named = tallies[0], lists[0]
        if named["against"] != stated["against"] or (
            named["for"] is not None and named["for"] != stated["for"]
        ):
            status = "conflict"
        elif not unresolved:
            status = "named-counts-match" if named["for"] else "dissent-count-only-match"
    return {
        "version": active.version_id,
        "available": active.available_at.isoformat(),
        "uri": uri,
        "status": status,
        "tallies": tallies,
        "lists": lists,
        "unresolved": unresolved,
    }
