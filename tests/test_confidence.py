"""95% confidence interval on mean engaged time per branch.

The per-drive input is engaged_time_s, the same seconds that sum to the
group total shown in the engaged-time cell.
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
from op_usage.site import format_duration, render_drives, render_site

WHEN = datetime(2026, 9, 11, 10, 0, tzinfo=timezone.utc)
TZ = "America/Los_Angeles"

# Three drives, spread far enough that df = 2 makes the interval wider than the mean.
WIDE = (600.0, 1800.0, 3000.0)
# Twenty drives, one second apart, so the interval is a few seconds.
TIGHT = tuple(1440.0 + i for i in range(20))
SOLO = 1446.0

_CORRELATION = (
    "Drives on the same route are correlated, so the real uncertainty "
    "is larger than this interval."
)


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
    interval = mean_interval(WIDE)
    assert interval.n == 3
    assert interval.mean_s == pytest.approx(1800.0)
    sample = statistics.stdev(WIDE)
    population = math.sqrt(sum((x - 1800.0) ** 2 for x in WIDE) / 3)
    assert sample == pytest.approx(1200.0)
    assert sample != pytest.approx(population)
    se = sample / math.sqrt(3)
    assert interval.half_width_s == pytest.approx(t_critical_95(2) * se)
    assert interval.half_width_s == pytest.approx(4.303 * se)
    assert interval.half_width_s != pytest.approx(3.182 * se, rel=0.01)
    assert interval.half_width_s != pytest.approx(1.96 * se, rel=0.01)
    assert interval.half_width_s > interval.mean_s


def test_twenty_drives_are_tight_and_one_drive_has_no_interval() -> None:
    tight = mean_interval(TIGHT)
    assert tight.n == 20
    assert tight.half_width_s is not None
    assert tight.half_width_s / tight.mean_s < 0.01
    assert tight.half_width_s < mean_interval(WIDE).half_width_s / 100

    solo = mean_interval((SOLO,))
    assert solo.n == 1
    assert solo.mean_s == pytest.approx(SOLO)
    assert solo.half_width_s is None


def _rows(branch: str, commit: str, engaged: tuple[float, ...], t0: int, *, commute: bool):
    rows = []
    for i, seconds in enumerate(engaged):
        kind = "c" if commute else "o"
        rows.append(
            drive_row(
                route_name=f"dongle|{kind}-{branch}-{i}",
                git_commit=commit,
                git_branch=branch,
                start_time_utc_ms=t0 + i * 1000,
                length_miles=5.0,
                total_drive_time_s=3600.0,
                engaged_time_s=seconds,
                not_in_park_time_s=3000.0,
            )
        )
    return rows


def _tbody(page: str, branch: str) -> str:
    marker = f'<td class="branch">{branch}</td>'
    start = page.index(marker)
    tbody_start = page.rindex("<tbody", 0, start)
    return page[tbody_start : page.index("</tbody>", start)]


def test_branch_list_shows_wide_tight_and_single_drive() -> None:
    drives = []
    drives += _rows("solo-one", "s" * 40, (SOLO,), 3_000_000, commute=False)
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
        )
    )
    commits = aggregate_commits(drives)
    assert [c.git_branch for c in commits] == ["solo-one", "wide-three", "tight-twenty"]
    assert [c.drive_count for c in commits] == [1, 3, 20]

    page = render_site(commits, generated_at=WHEN, display_tz=TZ)
    solo = _tbody(page, "solo-one")
    wide = _tbody(page, "wide-three")
    tight = _tbody(page, "tight-twenty")

    assert "24m 06s" in solo
    assert '<span class="reliability">single drive, no reliability data</span>' in solo
    assert "±" not in solo

    se = statistics.stdev(WIDE) / math.sqrt(3)
    assert format_duration(4.303 * se) == "49m 41s"
    assert format_duration(3.182 * se) == "36m 45s"
    assert "1h 30m" in wide
    assert '<td colspan="8"><span class="reliability">30m 00s ± 49m 41s</span></td>' in wide
    assert "36m 45s" not in wide
    assert "single drive" not in wide

    assert "8h 03m" in tight
    assert '<td colspan="8"><span class="reliability">24m 10s ± 3s</span></td>' in tight
    assert "single drive" not in tight

    # Newest qualifying drive still sorts first. A one-drive branch stays listed.
    assert page.index("solo-one") < page.index("wide-three") < page.index("tight-twenty")
    assert _CORRELATION in page
    assert "user-scalable" not in page
    assert "maximum-scale" not in page
    assert ".reliability" in page and "color: var(--muted)" in page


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
    drives += _rows("split-wide", "a" * 40, (900.0,), 1_500_000, commute=False)
    drives += _rows("tight-other", "b" * 40, TIGHT, 2_000_000, commute=False)
    drives += _rows("solo-commute", "c" * 40, (500.0,), 3_000_000, commute=True)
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
    assert "1h 30m" in commute_wide
    assert '<td colspan="8"><span class="reliability">30m 00s ± 49m 41s</span></td>' in commute_wide
    assert "single drive" not in commute_wide
    assert 'aria-label="3 Commute split-wide aaaaaaa drives"' in commute_wide
    assert "±" not in other_single
    assert "30m 00s" not in other_single
    assert "15m 00s" in other_single
    assert '<span class="reliability">single drive, no reliability data</span>' in other_single
    assert 'aria-label="1 Non-commute split-wide aaaaaaa drive"' in other_single

    other_tight = _slot(page, "other", "tight-other")
    assert "8h 03m" in other_tight
    assert '<td colspan="8"><span class="reliability">24m 10s ± 3s</span></td>' in other_tight
    assert "single drive" not in other_tight
    assert all("tight-other" not in chunk for chunk in _slots(page, "commute"))

    solo = _slot(page, "commute", "solo-commute")
    assert "±" not in solo
    assert "8m 20s" in solo
    assert '<span class="reliability">single drive, no reliability data</span>' in solo
    assert all("solo-commute" not in chunk for chunk in _slots(page, "other"))
    assert _CORRELATION in page


def test_visible_version_is_1_2_0() -> None:
    assert SITE_VERSION == "1.2.0"
    parts = SITE_VERSION.split(".")
    assert len(parts) == 3
    page = render_site([], generated_at=WHEN, display_tz=TZ)
    assert '<p class="updated">Version 1.2.0</p>' in page
