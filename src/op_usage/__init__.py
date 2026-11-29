"""Personal openpilot usage pipeline — private cache, public static HTML."""

__version__ = "0.1.0"

# Visible version on the generated page (MAJOR.MINOR.PATCH).
# Every change bumps this. See AGENTS.md. Do not duplicate it elsewhere.
SITE_VERSION = "1.2.1"

MIN_MILES = 1.0
# Wall-clock shorter than this is left out of every stat.
MIN_DURATION_S = 180.0
# A commit group is listed once it has one drive that passes the junk filter.
MIN_DRIVES_PER_COMMIT = 1
