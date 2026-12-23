"""Offline dissent and roll-call probes. Never used by the frozen scorer."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from probe_p2_dissent import _NAME, MAX_BYTES, MAX_PARAGRAPHS, signals

from quantos.data.fomc import EXTRACTION_VERSION, FomcArchive, StatementVersion, _paragraphs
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


@dataclass(frozen=True)
class CitedTally:
    """The statement's explicit release vote, with its own paragraph citation."""

    link: EvidenceLink
    paragraph: int
    votes_for: int
    votes_against: int


@dataclass(frozen=True)
class CitedRollCall:
    """All disclosed names share vote.link. Missing disclosures stay unknown."""

    vote: VoteParagraph
    supporters: tuple[str, ...] | None
    absent: tuple[str, ...] | None
    tally: CitedTally | None
    count_status: str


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


_PREFERENCES = {
    f"no change to {_TARGET}": ("maintain", 0),
    f"maintain {_TARGET}": ("maintain", 0),
    **{
        f"{action} {_TARGET} by {amount} percentage point": (action, sign * bps)
        for action, sign in (("raise", 1), ("lower", -1))
        for amount, bps in (("1/4", 25), ("1/2", 50))
    },
}


def cited_preference(group: VoteGroup, text: str) -> dict:
    """Summarize a complete group from its resolved, normalized vote paragraph.

    Changes are signed relative to the pre-meeting rate. An unrecognized
    amount stays unknown. A missing or mismatched citation fails the check.
    """
    roll = _parse(text)
    if roll is None or group not in roll.groups or any(type(i) is not int for i in group.span):
        raise ValueError("preference does not belong to the cited vote paragraph")
    start, end = group.span
    names, _, choice = text[start:end].partition(", who preferred ")
    if names != " and ".join(group.voters) or choice.removeprefix("to ") != group.preference:
        raise ValueError("preference does not match the cited span")
    key = group.preference.removesuffix(" at this meeting")
    direction, bps = _PREFERENCES.get(key, (None, None))
    return {
        "direction": direction,
        "change_bps": bps,
        "voters": len(group.voters),
        "span": [start, end],
    }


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
    counts, _ = _scan(archive, archive.as_of(uri, cutoff), cutoff)
    return counts


def cited_roll_call(archive: FomcArchive, uri: str, cutoff: datetime) -> CitedRollCall | None:
    """Read one unambiguous list at cutoff, even without a numerical tally.

    None means the probe abstains. Archive and extraction errors propagate.
    """
    active = archive.as_of(uri, cutoff)

    def link_for(number: int) -> EvidenceLink:
        # Only positions enumerated from this checked version are cited.
        return FomcStatementEvidenceProvider(archive, active.canonical_uri, number)._link(active)

    _, _, result = _scan_version(active, link_for)
    return result


def _scan(
    archive: FomcArchive, active: StatementVersion, cutoff: datetime,
) -> tuple[dict, list[VoteParagraph]]:
    def link_for(number: int) -> EvidenceLink:
        return FomcStatementEvidenceProvider(archive, active.canonical_uri, number).evidence_link(
            cutoff, version_id=active.version_id
        )

    counts, votes, _ = _scan_version(active, link_for)
    return counts, votes


def _scan_version(
    active: StatementVersion, link_for: Callable[[int], EvidenceLink],
) -> tuple[dict, list[VoteParagraph], CitedRollCall | None]:
    uri = active.canonical_uri
    if len(active.raw_body) > MAX_BYTES:
        raise ValueError("statement exceeds probe limit")
    if active.extraction_version != EXTRACTION_VERSION:
        raise ValueError("unsupported statement extraction version")
    paragraphs = active.paragraphs()
    if len(paragraphs) > MAX_PARAGRAPHS:
        raise ValueError("paragraph limit exceeded")
    votes = []
    tallies, lists, unresolved = [], [], []
    named_roll = None
    stated_tally = None
    for number, text in enumerate(paragraphs, 1):
        tally = signals(text).get("tally")
        roll = _parse(text)
        if not tally and not roll and not re.search(
            r"\b(?:vot(?:e[ds]?|ing)|dissent\w*|against|absent)\b", text, re.IGNORECASE
        ):
            continue
        link = link_for(number)
        citation = {"paragraph": number, "id": link.evidence_id}
        if tally:
            stated_tally = CitedTally(link, number, *tally)
            tallies.append({**citation, "for": tally[0], "against": tally[1]})
        elif roll:
            named_roll = roll
            votes.append(VoteParagraph(link, number, roll.groups))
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
    result = None
    if (
        len(votes) == 1
        and named_roll is not None
        and not unresolved
        and status not in {"conflict", "ambiguous"}
    ):
        result = CitedRollCall(
            votes[0], named_roll.supporters or None, named_roll.absent or None, stated_tally, status
        )
    return {
        "version": active.version_id,
        "available": active.available_at.isoformat(),
        "uri": uri,
        "status": status,
        "tallies": tallies,
        "lists": lists,
        "unresolved": unresolved,
    }, votes, result


@dataclass(frozen=True)
class DissentRevision:
    before: VoteParagraph
    after: VoteParagraph
    changed: tuple[str, ...]
    only_before: tuple[str, ...]
    only_after: tuple[str, ...]


def _choices(vote: VoteParagraph) -> dict[str, str]:
    # Compare the bounded grammar only. Keep the original wording and spans in vote.
    choices = {}
    for group in vote.groups:
        choice = group.preference.removesuffix(" at this meeting")
        if choice == f"no change to {_TARGET}":
            choice = f"maintain {_TARGET}"
        for name in group.voters:
            choices[name] = choice
    return choices


def compare_dissent(archive: FomcArchive, uri: str, cutoff: datetime) -> DissentRevision:
    """Compare named dissent in the active text and its direct predecessor at cutoff."""
    current = archive.as_of(uri, cutoff)
    if current.supersedes_version_id is None:
        raise ValueError("no predecessor available at cutoff")
    previous = archive.as_of(uri, cutoff, version_id=current.supersedes_version_id)

    def unique_vote(version: StatementVersion) -> VoteParagraph:
        counts, votes = _scan(archive, version, cutoff)
        # A missing numerical tally alone does not invalidate an explicit list.
        if (
            len(votes) != 1
            or counts["unresolved"]
            or counts["status"] in {"conflict", "ambiguous"}
        ):
            raise ValueError(f"cannot compare dissent in version {version.version_id}")
        return votes[0]

    before, after = unique_vote(previous), unique_vote(current)
    old, new = _choices(before), _choices(after)
    return DissentRevision(
        before, after,
        changed=tuple(sorted(n for n in old.keys() & new.keys() if old[n] != new[n])),
        only_before=tuple(sorted(old.keys() - new.keys())),
        only_after=tuple(sorted(new.keys() - old.keys())),
    )


def reconciled_dissent(archive: FomcArchive, uri: str, cutoff: datetime) -> VoteParagraph | None:
    """Return cited dissent only when the active tally and named list reconcile.

    None means abstention, never unanimity. The two-clause experiment stays separate.
    """
    counts, votes = _scan(archive, archive.as_of(uri, cutoff), cutoff)
    if counts["status"] not in {"named-counts-match", "dissent-count-only-match"}:
        return None
    vote, = votes
    return vote
