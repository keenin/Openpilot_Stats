from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest
from helpers import drive_row

from op_usage import SITE_VERSION
from op_usage.aggregate import aggregate_commits
from op_usage.pipeline import load_fixture_drives
from op_usage.site import commit_url, render_drives, render_site, write_site

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "drives.json"


def test_demo_html_lists_qualified_commits_newest_first() -> None:
    commits = aggregate_commits(load_fixture_drives(FIXTURE))
    assert [c.short_hash for c in commits] == [
        "7c3a91b",
        "aaaaaaa",
        "1e9d2c4",
        "0f1e2d3",
        "bbbbbbb",
    ]
    html = render_site(
        commits,
        generated_at=datetime(2026, 9, 11, 10, 0, tzinfo=timezone.utc),
        display_tz="America/Los_Angeles",
    )
    assert "nightly-togo" in html
    assert "experimental-long" in html
    assert "release-c3" in html
    assert "wip-two-drives" in html
    assert "mixed-filters" in html
    assert 'aria-label="2 wip-two-drives aaaaaaa drives"' in html
    assert 'aria-label="2 mixed-filters bbbbbbb drives"' in html
    assert html.index("nightly-togo") < html.index("experimental-long") < html.index("release-c3")
    assert "Engage %" in html
    assert "Weighted engaged" not in html
    assert "Updated 2026-09-11 03:00 PDT" in html
    assert 'content="width=1280"' in html
    assert "width=device-width" not in html
    assert "user-scalable" not in html
    assert "maximum-scale" not in html
    assert "minimum-scale" not in html
    assert "touch-action" not in html
    assert 'name="color-scheme" content="dark"' in html
    assert "color-scheme: dark" in html
    assert 'name="text-scale" content="scale"' in html
    assert 'scope="col">Branch' in html
    assert "@media (max-width:" not in html
    assert "flex-direction: column" not in html
    assert 'aria-label="5 nightly-togo 7c3a91b drives"' in html
    assert "<h1" not in html


def test_generated_html_shows_version() -> None:
    commits = aggregate_commits(load_fixture_drives(FIXTURE))
    html = render_site(
        commits,
        generated_at=datetime(2026, 9, 11, 10, 0, tzinfo=timezone.utc),
        display_tz="America/Los_Angeles",
    )
    parts = SITE_VERSION.split(".")
    assert len(parts) == 3
    assert all(part.isdigit() for part in parts)
    marker = f'<p class="updated">Version {SITE_VERSION}</p>'
    assert marker in html
    assert html.index("Updated 2026-09-11 03:00 PDT") < html.index(marker)
    assert html.index(marker) < html.index("<script>")


def test_generated_html_uses_desktop_viewport_and_allows_zoom() -> None:
    html = render_site(
        [],
        generated_at=datetime(2026, 9, 11, 10, 0, tzinfo=timezone.utc),
        display_tz="America/Los_Angeles",
    )
    assert '<meta name="viewport" content="width=1280">' in html
    assert "maximum-scale" not in html
    assert "user-scalable" not in html
    assert "touch-action" not in html
    assert "gesturestart" not in html
    assert "@media (max-width:" not in html
    split = render_drives(
        [
            drive_row(route_name="dongle|split-a", git_branch="split-a"),
            drive_row(
                route_name="dongle|split-b",
                git_commit="b" * 40,
                git_branch="split-b",
                start_time_utc_ms=2_000,
            ),
        ],
        generated_at=datetime(2026, 9, 11, 10, 0, tzinfo=timezone.utc),
        display_tz="UTC",
        commute_route_ids={"split-a"},
    )
    assert '<meta name="viewport" content="width=1280">' in split
    assert "maximum-scale" not in split
    assert "user-scalable" not in split
    assert "touch-action" not in split
    assert "@media (max-width:" not in split
    assert "grid-template-columns: minmax(0, 1fr) minmax(0, 1fr)" in split
    assert "max-width: 1600px" in split


_FORK = "https://github.com/keenin/openpilot.git/"
_SHA = "a" * 40


def test_commit_url_uses_the_parsed_remote() -> None:
    assert commit_url(_FORK, _SHA) == f"https://github.com/keenin/openpilot/commit/{_SHA}"
    assert commit_url("github.com/keenin/openpilot", _SHA) == (
        f"https://github.com/keenin/openpilot/commit/{_SHA}"
    )
    assert commit_url("ssh://git@github.com/keenin/openpilot.git", _SHA) == (
        f"https://github.com/keenin/openpilot/commit/{_SHA}"
    )
    assert commit_url("git@github.com:keenin/openpilot.git", _SHA) == (
        f"https://github.com/keenin/openpilot/commit/{_SHA}"
    )
    assert commit_url("", _SHA) is None
    assert commit_url("git@gitlab.com:keenin/openpilot.git", _SHA) is None
    assert commit_url(_FORK, "") is None


def test_parsed_remote_renders_the_existing_hash_link() -> None:
    when = datetime(2026, 9, 11, 10, 0, tzinfo=timezone.utc)
    drives = [
        drive_row(
            route_name="dongle|fork",
            git_commit=_SHA,
            git_branch="fork-branch",
            git_remote="github.com/keenin/openpilot",
            start_time_utc_ms=3_000,
        ),
        drive_row(
            route_name="dongle|blank",
            git_commit="b" * 40,
            git_branch="blank-branch",
            git_remote="",
            start_time_utc_ms=2_000,
        ),
        drive_row(
            route_name="dongle|other-host",
            git_commit="c" * 40,
            git_branch="other-host",
            git_remote="git@gitlab.com:keenin/openpilot.git",
            start_time_utc_ms=1_000,
        ),
    ]
    html = render_drives(drives, generated_at=when, display_tz="UTC")
    linked = (
        f'<a class="hash" href="https://github.com/keenin/openpilot/commit/{_SHA}" '
        f'title="{_SHA}" target="_blank" rel="noopener noreferrer">{_SHA[:7]}</a>'
    )
    assert linked in html
    assert f"https://github.com/commaai/openpilot/commit/{'b' * 40}" not in html
    assert f'<span class="hash" title="{"c" * 40}">{"c" * 7}</span>' in html
    assert 'class="hash"' in html


def test_write_site_failure_leaves_the_previous_page(tmp_path, monkeypatch) -> None:
    index = write_site(tmp_path, "<html>old</html>")
    assert index.name == "index.html"
    assert index.read_text(encoding="utf-8") == "<html>old</html>"

    def boom(_fd: int) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("op_usage.site.os.fsync", boom)
    with pytest.raises(OSError, match="disk full"):
        write_site(tmp_path, "<html>new</html>")
    assert index.read_text(encoding="utf-8") == "<html>old</html>"
    assert not (tmp_path / ".index.html.tmp").exists()

    monkeypatch.undo()

    def no_replace(*_args, **_kwargs) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr("op_usage.site.os.replace", no_replace)
    with pytest.raises(OSError, match="replace failed"):
        write_site(tmp_path, "<html>new</html>")
    assert index.read_text(encoding="utf-8") == "<html>old</html>"
    assert not (tmp_path / ".index.html.tmp").exists()

    monkeypatch.undo()
    assert write_site(tmp_path, "<html>new</html>") == index
    assert index.read_text(encoding="utf-8") == "<html>new</html>"
    assert not (tmp_path / ".index.html.tmp").exists()
