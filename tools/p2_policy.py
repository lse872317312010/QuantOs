"""Cited alternatives to a specific FOMC rate change. Retrospective, never a forecast."""

import re
from datetime import datetime

from probe_p2_dissent import signals
from probe_p2_vote_groups import _TARGET, _scan_version, cited_preference

from quantos.data.catalog import SourceAvailabilityError
from quantos.data.fomc import FomcArchive
from quantos.evidence.fomc import fomc_timeline, resolve_fomc_link
from quantos.learning import EvidenceRole, KnowledgeKind

# A complete opening sentence, including both range endpoints. Deliberately
# separate from the frozen retrieval baseline. No dates, document IDs or labels.
_RATE = r"[0-9]{1,2}(?:[-‑](?:1/4|1/2|3/4))?"
_DECISION = re.compile(
    r"(?:The|In support of its goals(?: and in light of the shift in the balance of risks)?, the)"
    rf" Committee decided to (?:maintain {_TARGET} at|"
    rf"(?P<move>lower|raise) {_TARGET} by (?P<amount>1/4|1/2) percentage point to)"
    rf" (?P<lo>{_RATE}) to (?P<hi>{_RATE}) percent"
    r"(?:, in support of the Federal Reserve's dual mandate)?\.(?= |$)"
)
# Additional action, withdrawal or opposition language is a reason to abstain.
_ACTION = (
    r"raise[ds]|lower(?:s|ed)|increase[ds]|decrease[ds]|reduce[ds]|maintain(?:s|ed)|"
    r"held|kept|cut|changed|set"
)
_OTHER = re.compile(
    rf"\b(?:decided|decides|voted|agreed|chose|opted|{_ACTION})\b[^.?!]*?\b(?:target range|funds rate)\b"
    rf"|\b(?:target range|funds rate) (?:is|was|has been) (?:instead )?(?:{_ACTION})\b"
    r"|\b(?:rescind(?:s|ed)?|revok(?:es|ed)|withdraws?|withdrew|withdrawn|supersed(?:es|ed)|"
    r"retract(?:s|ed)|revers(?:es|ed)|overturn(?:s|ed)|cancell?(?:s|ed)|opposed|objected|"
    r"rejected|disagreed)\b",
    re.IGNORECASE,
)
_TOPIC = re.compile(r"\b(inflation|employment)\b")


def _quarters(endpoint: str) -> int:
    whole, _, fraction = endpoint.replace("‑", "-").partition("-")
    return int(whole) * 4 + {"": 0, "1/4": 1, "1/2": 2, "3/4": 3}[fraction]


def _reason_count(text: str) -> int | None:
    # signals() already required a complete named clause. It does not enforce
    # distinct names or number agreement, so apply those checks separately.
    clause, _, option = text.partition(", who preferred to ")
    if " by " in option and (
        option.startswith("maintain ") or not re.search(" by (?:1/2|1/4) percentage point ", option)
    ):
        return None
    verb, _, people = clause.removeprefix("Voting against the monetary policy action ").partition(
        " "
    )
    names = people.split(" and ")
    if len(set(names)) == len(names) and (verb == "was") == (len(names) == 1):
        return len(names)
    return None


def _read(paragraphs, refs):
    decisions, background, reasons = [], [], []
    uncertain = False
    for ref, text in zip(refs, paragraphs, strict=True):
        match = _DECISION.match(text)
        rest = text[match.end() :] if match else text
        if _OTHER.search(rest):
            uncertain = True
        if match:
            if _quarters(match["lo"]) >= _quarters(match["hi"]):
                uncertain = True
            change = {"lower": -1, "raise": 1, None: 0}[match["move"]]
            bps = change * {"1/4": 25, "1/2": 50, None: 0}[match["amount"]]
            decisions.append({**ref, "change_bps": bps, "span": list(match.span())})

        # The existing full-clause rule is the only source of a stated reason.
        signal = signals(text)
        if reason := signal.get("statedReason"):
            start = text.index(reason)
            reasons.append(
                {
                    **ref,
                    "reason": reason,
                    "preference": signal["preference"],
                    "span": [start, start + len(reason)],
                }
            )
        elif topics := sorted(set(_TOPIC.findall(text.lower()))):
            background.append({**ref, "topics": topics})
    return decisions, uncertain, background, reasons


def policy_positions(
    archive: FomcArchive, uri: str, cutoff: datetime, *, change_bps: int | None = None
) -> dict:
    """Compare expressly chosen adjustments, relative to the pre-meeting rate.

    The default question is about the committee's stated change. A different
    choice is contrary evidence for this comparison only, not a claim that a
    vote took place on the hypothetical option.
    """
    if change_bps is not None and (
        type(change_bps) is not int or change_bps not in (-50, -25, 0, 25, 50)
    ):
        raise ValueError("expected a signed change of 0, 25 or 50 basis points")

    view = fomc_timeline(archive, uri, cutoff)
    version = archive.as_of(uri, view.as_of)
    if version.version_id != view.active.version_id:
        raise SourceAvailabilityError("active statement changed during comparison")
    paragraphs = version.paragraphs()
    links, refs = {}, []
    for n, (citation, text) in enumerate(zip(view.active.citations, paragraphs, strict=True), 1):
        link = citation.link
        row = resolve_fomc_link(archive, link, as_of=view.as_of)
        if (
            citation.paragraph != n
            or link.source_uri != uri
            or link.content_sha256 != version.version_id
            or link.role != EvidenceRole.CONTEXT
            or row.metadata["paragraph_number"] != n
            or row.metadata["evidence_id"] != link.evidence_id
            or row.summary != text
            or row.available_at != version.available_at
        ):
            raise SourceAvailabilityError("policy citation mismatch")
        links[n] = link
        refs.append({"paragraph": n, "id": link.evidence_id})

    decisions, uncertain, background, reasons = _read(paragraphs, refs)
    counts, _, roll = _scan_version(version, links.__getitem__)
    groups = []
    if roll:
        n = roll.vote.paragraph
        for group in roll.vote.groups:
            pref = cited_preference(group, paragraphs[n - 1])
            groups.append({**refs[n - 1], **pref})

    reason = reasons[0] if len(reasons) == 1 else None
    named = _reason_count(paragraphs[reason["paragraph"] - 1]) if reason else None
    if reason and (not named or counts["lists"] or len(counts["unresolved"]) != 1):
        uncertain = True
    status = counts["status"]
    if len({d["change_bps"] for d in decisions}) > 1 or (
        named and any(t["against"] != named for t in counts["tallies"])
    ):
        status = "conflict"
    elif status not in ("conflict", "ambiguous"):
        if uncertain or len(decisions) > 1 or len(reasons) > 1:
            status = "ambiguous"
        elif not decisions or counts["unresolved"] or any(g["change_bps"] is None for g in groups):
            status = "insufficient"
        elif any(g["change_bps"] == decisions[0]["change_bps"] for g in groups):
            # Dissent may concern something else. Do not manufacture an alternative.
            status = "ambiguous"
        else:
            status = "compared" if groups else "decision_only"

    positions = []
    if status in ("compared", "decision_only"):
        (decision,) = decisions
        if change_bps is None:
            change_bps = decision["change_bps"]
        for origin, item in [("committee", decision), *(("dissent", g) for g in groups)]:
            same = item["change_bps"] == change_bps
            role = EvidenceRole.SUPPORTS if same else EvidenceRole.CONTRADICTS
            positions.append({**item, "origin": origin, "role": role.value})

    if fomc_timeline(archive, uri, view.as_of) != view:
        raise SourceAvailabilityError("active statement changed during comparison")
    return {
        "scope": "retrospective-rate-options",
        "kind": KnowledgeKind.INTERPRETATION.value,
        "uri": uri,
        "version": version.version_id,
        "extraction": version.extraction_version,
        "source_family": version.source_family,
        "citation_kind": KnowledgeKind.OBSERVATION.value,
        "citation_role": EvidenceRole.CONTEXT.value,
        "cutoff": view.as_of.isoformat(),
        "published_at": version.published_at.isoformat(),
        "first_seen_at": version.first_seen_at.isoformat(),
        "recorded_at": version.recorded_at.isoformat(),
        "available_at": version.available_at.isoformat(),
        "status": status,
        "count_status": counts["status"],
        "query_bps": change_bps,
        "positions": positions,
        "background": background,
        "stated_reason": reason if status == "insufficient" else None,
        "references": refs,
    }
