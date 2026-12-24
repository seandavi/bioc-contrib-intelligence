"""DuckDB views over the raw JSONL. No import step — query the files directly.

comments and events are both derived from the per-issue timeline stream.
`union_by_name` tolerates the two repos having slightly different JSON shapes.
"""
from __future__ import annotations

import sys

import duckdb

# {base} is the data directory (default "data"); glob picks up both repo subdirs.
# Raw string so regex backrefs (\1) and classes (\s, \.) reach DuckDB intact.
VIEWS = r"""
-- A write cut short (disk full) leaves a partial line. Skip it rather than fail
-- every build; ignore_errors returns it as an all-NULL row, hence the WHERE.
-- connect() warns about the lines skipped here.
CREATE OR REPLACE VIEW issues_raw AS
  SELECT * FROM read_json_auto('{base}/*/issues.jsonl',
                               union_by_name=true, ignore_errors=true)
  WHERE number IS NOT NULL;
CREATE OR REPLACE VIEW timeline_raw AS
  SELECT * FROM read_json_auto('{base}/*/timeline.jsonl',
                               union_by_name=true, ignore_errors=true);

CREATE OR REPLACE VIEW issues AS
SELECT _repo AS repo, number, title, state, state_reason,
       user.login AS author, created_at, updated_at, closed_at,
       [l.name FOR l IN labels] AS labels,
       [a.login FOR a IN assignees] AS assignees,
       comments AS comment_count, body
FROM issues_raw
QUALIFY row_number() OVER (PARTITION BY _repo, number ORDER BY updated_at DESC) = 1;

CREATE OR REPLACE VIEW comments AS
SELECT _repo AS repo, _issue AS issue_number, id,
       user.login AS author, author_association, created_at, updated_at,
       user.login IN ('bioc-issue-bot','github-actions[bot]')
         OR user.login LIKE '%[bot]' AS is_bot,
       body
FROM timeline_raw
WHERE event = 'commented'
QUALIFY row_number() OVER (PARTITION BY id ORDER BY updated_at DESC) = 1;

-- Assumes the timeline contains at least one labeled/assigned event so DuckDB
-- infers the label/assignee/actor columns. True for both target repos.
CREATE OR REPLACE VIEW events AS
SELECT _repo AS repo, _issue AS issue_number, id, event,
       coalesce(actor.login, user.login) AS actor,
       label.name AS label, assignee.login AS assignee, created_at
FROM timeline_raw
QUALIFY row_number() OVER (PARTITION BY _repo, _issue, event,
                                       coalesce(id, 0), coalesce(created_at, '')
                          ORDER BY created_at DESC) = 1;

-- Consecutive label changes per issue — the raw edges of the lifecycle state
-- machine. Includes build-status labels (OK/ERROR/…); filter to the stage set
-- ('1. awaiting moderation', 'pre-check passed', 'pre-review',
--  '2. review in progress', '3a'..'3e') to get the review state machine.
CREATE OR REPLACE VIEW label_transitions AS
SELECT repo, issue_number,
       lag(label) OVER (PARTITION BY repo, issue_number ORDER BY created_at) AS from_label,
       label AS to_label,
       created_at AS changed_at
FROM events
WHERE event = 'labeled';

-- ── Derived views (parsed from issue bodies + bot comments) ──────────────────

-- One row per submission: package name, source repo, and final outcome.
-- package_name comes from the "Repository:" URL in the body, falling back to the
-- title with any "(inactive)"/"(declined)" prefix stripped.
CREATE OR REPLACE VIEW packages AS
WITH x AS (
  SELECT repo, number, author, title, state, labels, created_at, closed_at,
         regexp_extract(body, '[Rr]epository:\s*(\S+)', 1) AS source_url
  FROM issues
)
SELECT repo, number AS issue_number, author AS submitter, source_url,
       coalesce(nullif(regexp_replace(source_url, '^.*/([^/]+?)(\.git)?$', '\1'), ''),
                regexp_replace(title, '^\(\w+\)\s*', '')) AS package_name,
       CASE WHEN list_contains(labels, '3a. accepted')                 THEN 'accepted'
            WHEN list_contains(labels, '3b. declined')                 THEN 'declined'
            WHEN list_contains(labels, '3c. inactive')                 THEN 'inactive'
            WHEN list_contains(labels, '3d. needs interop')            THEN 'needs_interop'
            WHEN list_contains(labels, '3e. pending pre-review changes') THEN 'pending'
            -- new tracker (BiocContributions)
            WHEN list_contains(labels, 'package accepted')             THEN 'accepted'
            WHEN list_contains(labels, 'package declined')             THEN 'declined'
            WHEN list_contains(labels, 'duplicate')                    THEN 'duplicate'
            WHEN state = 'closed' AND list_contains(labels, 'inactive review') THEN 'inactive'
            WHEN state = 'open'                                        THEN 'in_progress'
            ELSE 'unknown' END AS outcome,
       created_at, closed_at
FROM x;

-- Per-build result posted by the bot: the state string (comma-separated across
-- platforms, e.g. "skipped, ERROR") and the build-report URL, in time order.
CREATE OR REPLACE VIEW builds AS
SELECT repo, issue_number, created_at,
       regexp_extract(body, 'build results were: "([^"]+)"', 1) AS state,
       regexp_extract(body, '(https?://\S+buildreport\S+?\.html)', 1) AS report_url
FROM comments
WHERE body LIKE '%build results were%';

-- New tracker: one row per r-universe "build detected" bot comment. kind is
-- first | new | invalid_version (a rejected bump: version is the attempted one,
-- no checks). Run/staging/r-universe links are absent on invalid bumps.
CREATE OR REPLACE VIEW build_reports_base AS
SELECT repo, issue_number, id AS comment_id, created_at AS posted_at, body,
       CASE WHEN body LIKE '%invalid version bump%' THEN 'invalid_version'
            WHEN body LIKE '%First build detected%' THEN 'first'
            ELSE 'new' END AS kind,
       regexp_extract(body, 'uild detected for (\S+?)[ ,]', 1) AS package,
       coalesce(nullif(regexp_extract(body, ', version ([0-9][0-9.]*[0-9])', 1), ''),
                regexp_extract(body, '-> ([0-9][0-9.]*[0-9])\)', 1)) AS version,
       nullif(regexp_extract(body, 'Detailed run: (\S+)', 1), '') AS run_url,
       nullif(regexp_extract(body, 'staging repository: (\S+)', 1), '') AS staging_url,
       nullif(regexp_extract(body, 'package page: (\S+)', 1), '') AS runiverse_url
FROM comments
WHERE is_bot AND body LIKE '%uild detected for%';

-- One row per (build report, platform) from the report's check table:
-- | source | 4.6.1 | ✅ OK | [run](url) |. Platforms vary by run; don't hardcode.
CREATE OR REPLACE VIEW checks AS
WITH l AS (
  SELECT repo, issue_number, comment_id, posted_at, version,
         unnest(regexp_extract_all(
           body, '\| [a-z0-9_-]+ \| [^|\n]+ \| [^|\n]+ \| \[run\]\([^)]+\) \|')) AS line
  FROM build_reports_base
)
SELECT repo, issue_number, comment_id, posted_at, version,
       regexp_extract(line, '^\| ([a-z0-9_-]+) ', 1) AS platform,
       trim(regexp_extract(line, '^\| [a-z0-9_-]+ \| ([^|]+)\|', 1)) AS r_version,
       regexp_extract(line, '([A-Z]+) \| \[run\]', 1) AS status,
       regexp_extract(line, '\[run\]\(([^)]+)\)', 1) AS url
FROM l;

-- Build reports with their worst check status (ERROR > WARNING > NOTE > UNKNOWN >
-- OK). BUILD_FAILED = R-universe build failed or the package isn't in R-universe.
-- NULL = invalid bump, or an early test-package format with no table.
CREATE OR REPLACE VIEW build_reports AS
SELECT b.* EXCLUDE (body),
       CASE WHEN b.kind = 'invalid_version' THEN NULL
            WHEN b.body LIKE '%not available in R-universe%'
              OR b.body LIKE '%R-universe build failed%' THEN 'BUILD_FAILED'
            ELSE (SELECT arg_max(c.status, CASE c.status WHEN 'ERROR' THEN 4 WHEN 'WARNING' THEN 3
                                            WHEN 'NOTE' THEN 2 WHEN 'UNKNOWN' THEN 1 ELSE 0 END)
                  FROM checks c WHERE c.comment_id = b.comment_id) END AS worst
FROM build_reports_base b;

-- The build commit sha per issue, parsed from the bot's "starting a build"
-- comment. A new sha here = a new build = the bot should re-review (see state.py).
CREATE OR REPLACE VIEW commits AS
SELECT repo, issue_number, created_at,
       regexp_extract(body, 'commit id: ([0-9a-f]{{7,40}})', 1) AS commit_sha
FROM comments
WHERE body LIKE '%starting a build for commit id%';

-- The "AdditionalPackage: <url>" bundling — one issue can carry N packages.
CREATE OR REPLACE VIEW additional_packages AS
SELECT repo, issue_number,
       unnest(regexp_extract_all(body, 'AdditionalPackage:\s*(\S+)', 1)) AS source_url
FROM comments
WHERE body LIKE '%AdditionalPackage%';
-- ── Reviewer dashboard ───────────────────────────────────────────────────────

-- Human activity per issue, tagged by role. The new tracker's bot comment
-- "New build detected for <pkg>, version X" (or "...invalid version
-- bump") marks a submitter push, so it counts as submitter activity. Slash
-- commands ("/accept-policies") are bot instructions, not conversation: dropped.
CREATE OR REPLACE VIEW activity AS
SELECT c.repo, c.issue_number, c.created_at AS occurred_at,
       CASE WHEN c.is_bot THEN 'push' ELSE 'comment' END AS kind,
       CASE WHEN c.is_bot THEN i.author ELSE c.author END AS who,
       CASE WHEN c.is_bot OR c.author = i.author THEN 'submitter'
            WHEN list_contains(i.assignees, c.author) THEN 'reviewer'
            ELSE 'other' END AS role,
       c.body
FROM comments c JOIN issues i ON i.repo = c.repo AND i.number = c.issue_number
WHERE (NOT c.is_bot AND NOT starts_with(ltrim(c.body), '/'))
   OR (c.is_bot AND c.body LIKE '%uild detected for%'
       AND c.body NOT LIKE '%First build detected%');  -- the first build isn't a resubmission

-- One row per (open issue, assigned reviewer): whose move it is and since when.
-- The move belongs to the submission, not the assignee: the assigned reviewers are
-- one side (a core-team member who adds themselves and reviews answers for the
-- original reviewer too). Rule: the reviewers owe a move if none of them has
-- commented since the first assignment, or the submitter commented/pushed after the
-- latest reviewer comment. reviewer_last stays per person. A submitter
-- "thanks, working on it" also flips the ball (known false positive; the
-- dashboard shows the last comment so a human can tell).
CREATE OR REPLACE VIEW reviewer_queue AS
WITH q AS (
  SELECT repo, number AS issue_number, title, author AS submitter,
         unnest(assignees) AS reviewer, labels, created_at
  FROM issues WHERE state = 'open'
), t AS (
  SELECT q.*,
    coalesce((SELECT max(e.created_at) FROM events e
              WHERE e.repo = q.repo AND e.issue_number = q.issue_number
                AND e.event = 'assigned' AND e.assignee = q.reviewer),
             q.created_at) AS assigned_at,
    (SELECT max(a.occurred_at) FROM activity a
     WHERE a.repo = q.repo AND a.issue_number = q.issue_number
       AND a.kind = 'comment' AND a.who = q.reviewer) AS reviewer_last,
    -- role 'reviewer' = a current assignee (activity view)
    (SELECT arg_max(a.who, a.occurred_at) FROM activity a
     WHERE a.repo = q.repo AND a.issue_number = q.issue_number
       AND a.kind = 'comment' AND a.role = 'reviewer') AS team_last_by,
    (SELECT max(a.occurred_at) FROM activity a
     WHERE a.repo = q.repo AND a.issue_number = q.issue_number
       AND a.kind = 'comment' AND a.role = 'reviewer') AS team_last,
    list_filter(labels, l -> l LIKE 'Build %') AS build,
    list_filter(labels, l -> l IN ('pre-review', 'review in progress', 'inactive review',
                                   'administration required'))[1] AS stage
  FROM q
), t2 AS (
  SELECT *, min(assigned_at) OVER (PARTITION BY repo, issue_number) AS first_assigned FROM t
), s AS (
  SELECT t.*,
    (SELECT min(a.occurred_at) FROM activity a
     WHERE a.repo = t.repo AND a.issue_number = t.issue_number AND a.role = 'submitter'
       AND a.occurred_at > coalesce(t.team_last, t.first_assigned)) AS submitter_first_since,
    (SELECT count(*) FROM activity a
     WHERE a.repo = t.repo AND a.issue_number = t.issue_number AND a.role = 'submitter'
       AND a.kind = 'comment'
       AND a.occurred_at > coalesce(t.team_last, t.first_assigned)) AS comments_since,
    (SELECT count(*) FROM activity a
     WHERE a.repo = t.repo AND a.issue_number = t.issue_number
       AND a.kind = 'push'
       AND a.occurred_at > coalesce(t.team_last, t.first_assigned)) AS pushes_since,
    (SELECT max(e.created_at) FROM events e
     WHERE e.repo = t.repo AND e.issue_number = t.issue_number
       AND e.event = 'labeled' AND e.label = t.stage) AS stage_since,
    (SELECT arg_max(a.who || ': ' || left(a.body, 300), a.occurred_at) FROM activity a
     WHERE a.repo = t.repo AND a.issue_number = t.issue_number
       AND a.kind = 'comment') AS last_comment
  FROM t2 AS t
)
SELECT *,
  team_last IS NULL OR submitter_first_since IS NOT NULL AS reviewer_turn,
  CASE WHEN team_last IS NULL THEN first_assigned
       WHEN submitter_first_since IS NOT NULL THEN submitter_first_since
       ELSE team_last END AS waiting_since
FROM s;
"""


def connect(base: str = "data") -> duckdb.DuckDBPyConnection:
    """A DuckDB connection with the issues/comments/events views registered."""
    con = duckdb.connect()
    con.execute(VIEWS.format(base=base))  # runs all CREATE VIEW statements
    _warn_unreadable_issues(con, base)
    return con


def _warn_unreadable_issues(con: duckdb.DuckDBPyConnection, base: str) -> None:
    """Say on stderr how many issues.jsonl lines issues_raw skipped, so damage gets noticed."""
    row = con.execute(
        "SELECT count(*) FROM read_json_auto(?, union_by_name=true, ignore_errors=true)"
        " WHERE number IS NULL",
        [f"{base}/*/issues.jsonl"],
    ).fetchone()
    if row and row[0]:
        print(
            f"WARNING: skipped {row[0]} unreadable line(s) in {base}/*/issues.jsonl",
            file=sys.stderr,
        )
