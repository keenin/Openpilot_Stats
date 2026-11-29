"""95% confidence interval on the average per-drive engage percentage.

Each drive's percentage is engaged time / the page's engage-% denominator
(not-in-park, or wall-clock when that integral is missing). The Engage %
cell stays the pooled ratio.
"""

from __future__ import annotations

import math
import statistics
from datetime import datetime, timezone

import pytest
from helpers import drive_row

from op_usage import SITE_VERSION
from op_usage.aggregate import aggregate_commits
from op_usage.confidence import mean_interval, t_critical_95
from op_usage.site import render_drives, render_site

WHEN = datetime(2026, 9, 11, 10, 0, tzinfo=timezone.utc)
TZ = "America/Los_Angeles"

# 90%, 50%, 10%. Unequal denominators, so the pooled column is not 50%.
WIDE = ((900.0, 1000.0), (50.0, 100.0), (10.0, 100.0))
# Ten drives at 90% and ten at 91%. The interval is a fraction of a point.
TIGHT = tuple((900.0, 1000.0) for _ in range(10)) + tuple((910.0, 1000.0) for _ in range(10))
SOLO = ((934.0, 1000.0),)

_CORRELATION = (
    "Drives on the same route are correlated, so the real uncertainty "
    "is larger than this interval."
)
_WIDE_LINE = "avg per drive 50.0% ± 99.4 pts"
_TIGHT_LINE = "avg per drive 90.5% ± 0.2 pts"
_SOLO_LINE = "93.4% single drive, no reliability data"


def test_t_critical_known_values() -> None:
    assert t_critical_95(1) == pytest.approx(12.706, abs=0.0005)
    assert t_critical_95(2) == pytest.approx(4.303, abs=0.0005)
    assert t_critical_95(3) == pytest.approx(3.182, abs=0.0005)
    assert t_critical_95(9) == pytest.approx(2.262, abs=0.0005)
    assert t_critical_95(29) == pytest.approx(2.045, abs=0.0005)
    # Three drives are df = 2. 3.182 is df = 3 (four drives).
    assert abs(t_critical_95(2) - 3.182) > 1.0
    assert t_critical_95(30) > t_critical_95(31) > t_critical_95(10_000)
    assert t_critical_95(10_000) == pytest.approx(1.96, abs=0.005)
    with pytest.raises(ValueError):
        t_critical_95(0)


def test_three_drives_use_df2_and_sample_stdev() -> None:
    pcts = (90.0, 50.0, 10.0)
    interval = mean_interval(pcts)
    assert interval.n == 3
    assert interval.mean == pytest.approx(50.0)
    sample = statistics.stdev(pcts)
    population = math.sqrt(sum((x - 50.0) ** 2 for x in pcts) / 3)
    assert sample == pytest.approx(40.0)
    assert sample != pytest.approx(population)
    se = sample / math.sqrt(3)
    assert interval.half_width == pytest.approx(t_critical_95(2) * se)
    assert interval.half_width == pytest.approx(4.303 * se)
    assert interval.half_width != pytest.approx(3.182 * se, rel=0.01)
    assert interval.half_width != pytest.approx(1.96 * se, rel=0.01)
    # Wider than the distance to 0% and to 100%. The displayed ± is not clipped.
    assert interval.half_width > 50.0


def test_twenty_drives_are_tight_and_one_drive_has_no_interval() -> None:
    tight_pcts = tuple(engaged / nip * 100.0 for engaged, nip in TIGHT)
    tight = mean_interval(tight_pcts)
    assert tight.n == 20
    assert tight.mean == pytest.approx(90.5)
    assert tight.half_width is not None
    assert tight.half_width / tight.mean < 0.01
    assert tight.half_width < 1.0

    solo = mean_interval((93.4,))
    assert solo.n == 1
    assert solo.mean == pytest.approx(93.4)
    assert solo.half_width is None


def test_interval_uses_the_page_engage_percentage() -> None:
    """Missing not-in-park falls back to wall-clock, same as the Engage % cell."""
    drives = [
        drive_row(
            route_name="dongle|wall-a",
            git_commit="f" * 40,
            git_branch="wall",
            start_time_utc_ms=1_000,
            engaged_time_s=1800.0,
            not_in_park_time_s=None,
            total_drive_time_s=3600.0,
        ),
        drive_row(
            route_name="dongle|wall-b",
            git_commit="f" * 40,
            git_branch="wall",
            start_time_utc_ms=2_000,
            engaged_time_s=3600.0,
            not_in_park_time_s=None,
            total_drive_time_s=3600.0,
        ),
    ]
    row = aggregate_commits(drives)[0]
    assert [d.engage_pct for d in row.drives] == pytest.approx([50.0, 100.0])
    interval = mean_interval(tuple(d.engage_pct for d in row.drives))
    assert interval.mean == pytest.approx(75.0)
    # Pooled column is the same here only because the denominators match.
    assert row.engage_pct == pytest.approx(75.0)


def _rows(branch: str, commit: str, pairs: tuple[tuple[float, float], ...], t0: int, *, commute: bool):
    rows = []
    for i, (engaged, not_in_park) in enumerate(pairs):
        kind = "c" if commute else "o"
        rows.append(
            drive_row(
                route_name=f"dongle|{kind}-{branch}-{i}",
                git_commit=commit,
                git_branch=branch,
                start_time_utc_ms=t0 + i * 1000,
                length_miles=5.0,
                total_drive_time_s=3600.0,
                engaged_time_s=engaged,
                not_in_park_time_s=not_in_park,
            )
        )
    return rows


def _tbody(page: str, branch: str) -> str:
    marker = f'<td class="branch">{branch}</td>'
    start = page.index(marker)
    tbody_start = page.rindex("<tbody", 0, start)
    return page[tbody_start : page.index("</tbody>", start)]


def _note(chunk: str) -> str:
    start = chunk.index('<span class="reliability">')
    end = chunk.index("</span>", start)
    return chunk[start:end]


def test_branch_list_shows_wide_tight_and_single_drive() -> None:
    drives = []
    drives += _rows("solo-one", "s" * 40, SOLO, 3_000_000, commute=False)
    drives += _rows("wide-three", "w" * 40, WIDE, 2_000_000, commute=False)
    drives += _rows("tight-twenty", "t" * 40, TIGHT, 1_000_000, commute=False)
    # Fails the junk filter. It must not enter the wide group's interval.
    drives.append(
        drive_row(
            route_name="dongle|too-short",
            git_commit="w" * 40,
            git_branch="wide-three",
            start_time_utc_ms=2_500_000,
            length_miles=0.2,
            total_drive_time_s=60.0,
            engaged_time_s=99_999.0,
            not_in_park_time_s=100.0,
        )
    )
    commits = aggregate_commits(drives)
    assert [c.git_branch for c in commits] == ["solo-one", "wide-three", "tight-twenty"]
    assert [c.drive_count for c in commits] == [1, 3, 20]
    wide_row = commits[1]
    assert wide_row.engage_pct == pytest.approx(80.0)
    assert statistics.fmean(d.engage_pct for d in wide_row.drives) == pytest.approx(50.0)

    page = render_site(commits, generated_at=WHEN, display_tz=TZ)
    solo = _tbody(page, "solo-one")
    wide = _tbody(page, "wide-three")
    tight = _tbody(page, "tight-twenty")

    assert '<td class="num pct">93.4%</td>' in solo
    assert f'<span class="reliability">{_SOLO_LINE}</span>' in solo
    assert "±" not in solo
    assert "avg per drive" not in solo

    assert '<td class="num pct">80.0%</td>' in wide
    assert f'<span class="reliability">{_WIDE_LINE}</span>' in wide
    assert "73.5 pts" not in wide
    assert "45.3 pts" not in wide
    assert "single drive" not in wide
    # Engaged time stays the group total. The seconds interval is gone.
    assert "16m 00s" in wide
    assert "m" not in _note(wide)

    assert '<td class="num pct">90.5%</td>' in tight
    assert f'<span class="reliability">{_TIGHT_LINE}</span>' in tight
    assert "single drive" not in tight
    assert "5h 01m" in tight

    assert page.index("solo-one") < page.index("wide-three") < page.index("tight-twenty")
    assert _CORRELATION in page
    assert "user-scalable" not in page
    assert "maximum-scale" not in page
    assert ".reliability" in page and "color: var(--muted)" in page
    assert "± 49m" not in page
    assert "± 3s" not in page


def _slots(page: str, side: str) -> list[str]:
    needle = f'<div class="slot {side}">'
    chunks = []
    start = 0
    while True:
        i = page.find(needle, start)
        if i < 0:
            return chunks
        j = page.find("</div>", i)
        chunks.append(page[i:j])
        start = j


def _slot(page: str, side: str, branch: str) -> str:
    found = [chunk for chunk in _slots(page, side) if branch in chunk]
    assert len(found) == 1
    return found[0]


def test_commute_and_noncommute_intervals_use_that_column() -> None:
    drives = []
    drives += _rows("split-wide", "a" * 40, WIDE, 1_000_000, commute=True)
    drives += _rows("split-wide", "a" * 40, ((450.0, 1000.0),), 1_500_000, commute=False)
    drives += _rows("tight-other", "b" * 40, TIGHT, 2_000_000, commute=False)
    drives += _rows("solo-commute", "c" * 40, ((500.0, 1000.0),), 3_000_000, commute=True)
    route_ids = {
        drive.route_name.split("|", 1)[1]
        for drive in drives
        if "|c-" in drive.route_name
    }
    page = render_drives(
        drives,
        generated_at=WHEN,
        display_tz=TZ,
        commute_route_ids=route_ids,
    )
    assert "Commute ·" in page
    assert "Non-commute ·" in page

    commute_wide = _slot(page, "commute", "split-wide")
    other_single = _slot(page, "other", "split-wide")
    assert '<td class="num pct">80.0%</td>' in commute_wide
    assert f'<span class="reliability">{_WIDE_LINE}</span>' in commute_wide
    assert "single drive" not in commute_wide
    assert 'aria-label="3 Commute split-wide aaaaaaa drives"' in commute_wide
    assert "±" not in other_single
    assert "avg per drive" not in other_single
    assert "50.0%" not in other_single
    assert '<td class="num pct">45.0%</td>' in other_single
    assert '<span class="reliability">45.0% single drive, no reliability data</span>' in other_single
    assert 'aria-label="1 Non-commute split-wide aaaaaaa drive"' in other_single

    other_tight = _slot(page, "other", "tight-other")
    assert f'<span class="reliability">{_TIGHT_LINE}</span>' in other_tight
    assert "single drive" not in other_tight
    assert all("tight-other" not in chunk for chunk in _slots(page, "commute"))

    solo = _slot(page, "commute", "solo-commute")
    assert "±" not in solo
    assert '<td class="num pct">50.0%</td>' in solo
    assert '<span class="reliability">50.0% single drive, no reliability data</span>' in solo
    assert all("solo-commute" not in chunk for chunk in _slots(page, "other"))
    assert _CORRELATION in page


def test_visible_version_is_1_2_1() -> None:
    assert SITE_VERSION == "1.2.1"
    parts = SITE_VERSION.split(".")
    assert len(parts) == 3
    page = render_site([], generated_at=WHEN, display_tz=TZ)
    assert '<p class="updated">Version 1.2.1</p>' in page
