"""Release go-ahead mail: every tunable in one place.

The sign-off thresholds are PROPOSED, not approved by the manager. The mail footnote and the tab say so
until CRITERIA_APPROVED is switched to True (do that only once the manager has approved the numbers).
"""
import os

# ---- sign-off thresholds (proposed) -------------------------------------------------------------
MIN_PASS = 90.0      # pass rate (passed / (passed + failed)) must be at least this, and so must every nightly run
TOLERANCE = 3.0      # non-inferiority margin in pass-rate points (lower 95% bound of the difference must be above -TOLERANCE)
SPREAD = 3.0         # highest minus lowest pass rate over the latest nightly runs, in points
KEEP_MIN = 95.0      # share of previous-RC passes that must still pass
RUN_MIN = 98.0       # share of applicable tests that must have run
RUN_MIN_ENFORCED = True   # open question for the owner: True = hard check, False = shown in the table but does not block Go-Ahead
CRITERIA_APPROVED = False

# ---- data sources and fetch behaviour -----------------------------------------------------------
# The mail reads the dashboard's own API (build-log, release-tickets, test-report-summary).
API_BASE = os.environ.get("RELEASE_MAIL_API_BASE", "http://127.0.0.1:8000")
REPORT_GAP_SEC = 3.0      # minimum gap between two /test-report-summary calls (the network filter redirects bursts)
REPORT_RETRIES = 4
REPORT_BACKOFF_SEC = 20   # wait is BACKOFF * attempt number
REPORT_TIMEOUT_SEC = 240
HIGHLIGHT_FALLBACK_COUNT = 10
MAX_HIGHLIGHTS = 15

# label -> (build-log product, report platform). The two D210 labels are inferred from the product names:
# K1_UK was verified against the report API, K1_US was not.
PLATFORM_TABLE = {
    "D450 US": ("BAGHEERA3_NA", "B3_US"),
    "D215 US": ("KRAIT2_NA", "K2_US"),
    "D210 US": ("KRAIT_NA", "K1_US"),
    "D210 UK": ("KRAIT_UK", "K1_UK"),
    "D430 US": ("BAGHEERA2_NA", "B2_US"),
    "D450 IN": ("BAGHEERA3_IN", "B3_IN"),
    "D215 IN": ("KRAIT2_IN", "K2_IN"),
}
RUNS_WINDOW = 4          # nightly runs of the RC offered in the picker; the chosen one is shown, the others are the multiple-runs check
DEFAULT_PLATFORMS = ["D450 US", "D215 US"]

# Jira statuses that count as "done" for the release-ticket check
DONE_STATUSES = ("Resolved", "Closed", "Integration Tested", "INTEGRATED", "Done")

# ---- sending ------------------------------------------------------------------------------------
JENKINS_MAILER_URL = "https://build-device.netradyne.info/job/Build_Report_Mailer/buildWithParameters"
ALLOWED_DOMAIN = "netradyne.com"
MAX_RECIPIENTS = 50
# Credentials are read from the environment (.env) at send time, never stored here:
#   JENKINS_USER, JENKINS_TOKEN

# ---- automatic highlight drafting (same route as the test-case worker: the `claude` CLI, `claude -p`) ----
CLAUDE_BIN = os.environ.get("RELEASE_MAIL_CLAUDE", "claude")
DRAFT_MODEL = os.environ.get("RELEASE_MAIL_DRAFT_MODEL", os.environ.get("TC_WORKER_MODEL", "sonnet"))
# The test-case worker logs in to Claude with CLAUDE_CODE_OAUTH_TOKEN from its own settings file. When the backend itself has no Claude
# login, the drafting call reads ONLY that one variable from this file, at call time, and hands it to the `claude` command alone.
CLAUDE_TOKEN_FILE = os.environ.get("RELEASE_MAIL_CLAUDE_TOKEN_FILE", "~/.config/perda-tc-worker.env")
CLAUDE_TOKEN_VAR = "CLAUDE_CODE_OAUTH_TOKEN"
DRAFT_TIMEOUT_SEC = 300
DRAFT_COUNT = 6           # items asked for (the tab lets the owner add or remove)
DRAFT_MAX_TICKETS = 150   # non-bug tickets sent to the model
ANALYSIS_MAX_TICKETS = 150  # release tickets listed in the analysis prompt as context (all of them in practice)
ANALYSIS_TICKET_CHARS = 70
# what the pasted analysis prompt tells the other Claude session about reaching Jenkins and the dashboard (names only, never a token)
ANALYSIS_JENKINS_USER = os.environ.get("RELEASE_MAIL_ANALYSIS_JENKINS_USER", "s.shankar@netradyne.com")
ANALYSIS_DASHBOARD_URL = os.environ.get("RELEASE_MAIL_ANALYSIS_DASHBOARD_URL", "http://172.16.23.15:8000")
NOT_STATED = "Not described in the ticket"
