"""Only synthetic material and identities. No access to the forecast journal."""

import json
import shutil
from hashlib import sha256
from pathlib import Path

import pytest


@pytest.fixture
def archive(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import p3_opinion as cli

    card = {
        "card": {
            "draft_at": "2024-11-03T01:30:00.000001-05:00",
            "hypothesis": {
                "hypothesis_id": "synthetic",
                "version": 1,
                "claim": '"><script>throw "external"</script>',
                "mechanism": "synthetic",
                "signal_definition": "input",
                "benchmark": "unchanged",
                "falsification_rule": "first sample",
                "counterarguments": ["counterargument"],
            },
        },
        "statement": {"version": "1" * 64, "citations": {"2": "a" * 64}},
    }
    args = []
    for key, text in [
        ("card", json.dumps(card)),
        ("brief", "## 真实反例与限制\n</pre><img src=x>"),
    ]:
        file = tmp_path / key
        data = text.encode()
        file.write_bytes(data)
        monkeypatch.setattr(cli, key.upper(), (len(data), sha256(data).hexdigest()))
        args.extend(["--" + key, str(file)])
    note = {
        "material": cli._binding(card),
        "recorded_at": "2024-11-03T06:30:00.001Z",
        "reviewer": "synthetic-reader",
        "disposition": "observe",
        "comment": "合成反例\n仅用于测试",
    }
    return cli, args, note


def _result(capsys):
    out, err = capsys.readouterr()
    assert not err and "synthetic" not in out and "合成" not in out and "private" not in out
    status = json.loads(out)
    assert status["identity_verified"] is status["forecast_approval"] is False
    return status


def test_form_uses_both_originals_and_never_overwrites(archive, tmp_path, capsys):
    cli, args, _ = archive
    path = tmp_path / "private.html"
    assert cli.main([*args, "--form", str(path)]) == 0
    assert _result(capsys)["opinion_created"] is False
    page = path.read_text(encoding="utf-8")
    assert "&lt;img src=x&gt;" in page and "<img src=x>" not in page
    assert "&lt;script&gt;" in page and page.count("<script>") == 1
    assert "default-src 'none'" in page and "form-action 'none'" in page
    path.write_bytes(b"keep")
    assert cli.main([*args, "--form", str(path)]) == 1
    assert _result(capsys)["error"] == "form_not_written" and path.read_bytes() == b"keep"
    for option in ("card", "brief"):
        original = tmp_path / option
        data = original.read_bytes()
        original.write_bytes(b"!" + data[1:])
        assert cli.main([*args, "--form", str(tmp_path / "new")]) == 1
        assert _result(capsys)["error"] == "unverified_material"
        assert not (tmp_path / "new").exists()
        original.write_bytes(data)


@pytest.mark.parametrize("choice", ["observe", "revise", "reject"])
def test_valid_unsigned_and_no_silent_digest_downgrade(archive, tmp_path, capsys, choice):
    cli, args, note = archive
    path = tmp_path / "private"
    data = json.dumps(dict(note, disposition=choice), ensure_ascii=False).encode()
    path.write_bytes(data)
    digest = sha256(data).hexdigest()
    verify = [*args, "--verify", str(path)]
    assert cli.main(verify) == 0
    report = _result(capsys)
    assert report["opinion_sha256"] == digest and report["compared_digest"] is False
    assert cli.main([*verify, "--sha256", digest]) == 0
    assert _result(capsys)["compared_digest"] is True
    # Still well formed, but the separately retained digest must catch the edit.
    path.write_bytes(data.replace(b"reader", b"writer"))
    assert cli.main([*verify, "--sha256", digest]) == 1
    assert _result(capsys)["error"] == "opinion_check_failed"
    for invalid in (
        ["--sha256", ""],
        ["--verify", "private"],
        ["--card", "private"],
        ["--form", "private"],
        ["--approve", "private"],
    ):
        assert cli.main([*verify, *invalid]) == 1
        assert _result(capsys)["error"] == "invalid_arguments"


@pytest.mark.parametrize(
    "key,value",
    [
        ("material.version", True),
        ("material.version", 1.0),
        ("material.card_sha256", "0" * 64),
        ("material.brief_sha256", "b" * 64),
        ("material.citations_by_paragraph", {}),
        ("material.counterexamples", ""),
        ("material.scope", "forecast"),
        ("disposition", "approve"),
        ("disposition", []),
        ("reviewer", " "),
        ("reviewer", "\u200b"),
        ("reviewer", "\ufe0f"),
        ("reviewer", "\u115f\u1160\u3164\uffa0"),
        ("comment", "\u2800"),
        ("comment", "\u034f"),
        ("reviewer", "x" * 65),
        ("comment", "secret\u202e"),
        ("comment", "\ud800"),
        ("comment", "x" * 1001),
        ("recorded_at", "2024-11-03T06:30:00.000Z"),
        ("recorded_at", "2024-11-03T06:30:00.010"),
        ("recorded_at", "9999-12-31T23:59:59.999Z"),
        ("forecast_approval", True),
    ],
)
def test_opinion_is_bound_and_never_an_approval(archive, tmp_path, capsys, key, value):
    cli, args, note = archive
    if "." in key:
        note["material"][key.split(".")[1]] = value
    else:
        note[key] = value
    path = tmp_path / "private"
    path.write_bytes(json.dumps(note).encode())
    assert cli.main([*args, "--verify", str(path)]) == 1
    assert _result(capsys)["error"] == "opinion_check_failed"


def test_untrusted_json(archive, tmp_path, capsys):
    cli, args, note = archive
    data = json.dumps(note).encode()
    path = tmp_path / "private"
    for raw in (
        b"\xff",
        b"[]",
        b"[" * 1500 + b"]" * 1500,
        data + b" " * 16384,
        b'{"disposition":"approve",' + data[1:],
        data.replace(b'"version": 1', b'"version": 2, "version": 1'),
    ):
        path.write_bytes(raw)
        assert cli.main([*args, "--verify", str(path)]) == 1
        assert _result(capsys)["error"] == "opinion_check_failed"
    link = tmp_path / "link"
    try:
        link.symlink_to(path)
    except (OSError, NotImplementedError):
        return  # Some hosts cannot create symlinks.
    path.write_bytes(data)
    assert cli.main([*args, "--verify", str(link)]) == 1
    assert _result(capsys)["error"] == "opinion_check_failed"


def test_browser_exports_only_a_deliberate_opinion(archive, tmp_path):
    browser = pytest.importorskip("playwright.sync_api")
    chromium = shutil.which("chromium")
    if not chromium:
        pytest.skip("Requires a locally installed Chromium")
    cli, args, note = archive
    form = tmp_path / "form.html"
    assert cli.main([*args, "--form", str(form)]) == 0
    with browser.sync_playwright() as pw:
        app = pw.chromium.launch(executable_path=chromium)
        page = app.new_page(offline=True, viewport={"width": 355, "height": 818})
        events = []
        for event in ("request", "pageerror", "download"):
            page.on(event, lambda item: events.append(item))
        page.set_content(form.read_text(encoding="utf-8"))
        assert page.locator("input:checked").count() == 0
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.locator("button").click()
        page.locator("input[value=revise]").check()
        assert not page.locator("#reviewer").evaluate("field => field.spellcheck")
        page.fill("#reviewer", "\ufe0f")
        page.fill("#comment", "\u2800")
        page.locator("button").click()
        assert not page.locator("#reviewer").evaluate("field => field.checkValidity()")
        note["reviewer"] = "合成测试员 3"
        page.fill("#reviewer", note["reviewer"])
        page.locator("button").click()
        assert not page.locator("#comment").evaluate("field => field.checkValidity()")
        page.fill("#comment", "   ")
        page.locator("button").click()
        assert not events
        page.fill("#comment", note["comment"])
        with page.expect_download() as download:
            page.locator("button").click()
        path = tmp_path / "note"
        download.value.save_as(path)
        assert events == [download.value]
        saved = json.loads(path.read_bytes())
        assert saved == dict(note, disposition="revise", recorded_at=saved["recorded_at"])
        assert cli.main([*args, "--verify", str(path)]) == 0
        app.close()
