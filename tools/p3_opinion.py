"""Create a local P3 v1 review form or check a separate, unsigned research opinion."""

import argparse
import json
import os
import re
import sys
import unicodedata
from datetime import UTC, datetime
from hashlib import sha256
from html import escape
from pathlib import Path
from string import Template

from review_inputs import read_regular

# Pinned independently in docs/architecture/p3-review.md before the form existed.
CARD = (5553, "794f87a6649e82a38de5504448cdc3ba2ba495db667265b0b6b8436309665965")
BRIEF = (4694, "25a4ed313b5458a44851fe6ce274757e85fee8a9c43328cc1dfbb6c67688a420")
SCOPE = "p3-hypothesis-opinion-v1"
ACTIONS = {"observe", "revise", "reject"}


def _pinned(path, pin):
    size, digest = pin
    raw = read_regular(path, size, exact=True)
    if sha256(raw).hexdigest() != digest:
        raise ValueError
    return raw.decode("utf-8")


def _binding(card):
    hypothesis = card["card"]["hypothesis"]
    return {
        "scope": SCOPE,
        "hypothesis_id": hypothesis["hypothesis_id"],
        "version": hypothesis["version"],
        "draft_at": card["card"]["draft_at"],
        "card_sha256": CARD[1],
        "brief_sha256": BRIEF[1],
        "statement_sha256": card["statement"]["version"],
        "citations_by_paragraph": card["statement"]["citations"],
        "counterexamples": "## 真实反例与限制",
    }


def _render(card, brief):
    study = card["card"]["hypothesis"]
    binding = _binding(card)
    values = {
        "binding": json.dumps(binding, ensure_ascii=False),
        "claim": study["claim"],
        "mechanism": study["mechanism"],
        "signal": study["signal_definition"],
        "benchmark": study["benchmark"],
        "rule": study["falsification_rule"],
        "objection": " ".join(study["counterarguments"]),
        "brief": brief,
        "card_sha": CARD[1],
        "brief_sha": BRIEF[1],
    }
    template = Path(__file__).with_suffix(".html").read_text(encoding="utf-8")
    return Template(template).substitute({k: escape(v) for k, v in values.items()})


def _unique(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError
    return value


def _text(value, limit, *, multiline=False):
    if not isinstance(value, str) or value.strip() != value or not value:
        raise ValueError
    if len(value.encode("utf-16-le")) > 2 * limit:
        raise ValueError
    # The four Hangul fillers are letters in Unicode, but render as blank.
    if not any(c.isalnum() and c not in "\u115f\u1160\u3164\uffa0" for c in value):
        raise ValueError
    for char in value:
        if multiline and char == "\n":
            continue
        if unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"}:
            raise ValueError


def _verify(card, data, expected):
    digest = sha256(data).hexdigest()
    if expected is not None and digest != expected:
        raise ValueError
    note = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(note, dict) or set(note) != {
        "material",
        "reviewer",
        "recorded_at",
        "disposition",
        "comment",
    }:
        raise ValueError
    # JSON true and 1.0 must not stand in for an integer version.
    material = note["material"]
    if material != _binding(card) or type(material["version"]) is not int:
        raise ValueError
    if not isinstance(note["disposition"], str) or note["disposition"] not in ACTIONS:
        raise ValueError
    _text(note["reviewer"], 64)
    _text(note["comment"], 1000, multiline=True)
    stamp = note["recorded_at"]
    if not isinstance(stamp, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z", stamp
    ):
        raise ValueError
    draft = datetime.fromisoformat(material["draft_at"])
    if not draft <= datetime.fromisoformat(stamp) <= datetime.now(UTC):
        raise ValueError
    return {
        "status": "matching_unsigned_opinion",
        "opinion_sha256": digest,
        "compared_digest": expected is not None,
    }


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError


def _args(argv):
    parser = _Parser(description=__doc__, allow_abbrev=False, add_help=argv in (["-h"], ["--help"]))
    parser.add_argument("--card", required=True, action="append", help="Archived JSON v1")
    parser.add_argument("--brief", required=True, action="append", help="Archived Markdown v1")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--form", action="append", help="Write a new local HTML file")
    mode.add_argument("--verify", action="append", help="Check a downloaded opinion JSON")
    parser.add_argument("--sha256", action="append", help="Compare an independently kept digest")
    args = parser.parse_args(argv)
    if args.form and args.sha256:
        raise ValueError
    for key, items in vars(args).items():
        if items is not None:
            if len(items) != 1 or not items[0].strip():
                raise ValueError
            setattr(args, key, items[0] if key == "sha256" else Path(items[0]))
    return args


def main(argv=None):
    error = "invalid_arguments"
    try:
        args = _args(list(sys.argv[1:] if argv is None else argv))
        error = "unverified_material"
        card = json.loads(_pinned(args.card, CARD))
        brief = _pinned(args.brief, BRIEF)
        if args.form:
            error = "form_not_written"
            page = _render(card, brief)
            with open(args.form, "xb", opener=lambda p, f: os.open(p, f, 0o600)) as out:
                out.write(page.encode("utf-8"))
            result = {"status": "form_created", "opinion_created": False}
        else:
            error = "opinion_check_failed"
            result = _verify(card, read_regular(args.verify, 16384), args.sha256)
    except (ValueError, OSError, RecursionError):
        result = {"error": error}
    print(
        json.dumps(
            {"scope": SCOPE, "identity_verified": False, "forecast_approval": False, **result}
        )
    )
    return int("error" in result)


if __name__ == "__main__":
    raise SystemExit(main())
