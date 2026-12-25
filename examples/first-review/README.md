# First-review demo fixture

A synthetic, credential-free Git repository used to demonstrate and verify a
full cross-agent Mission Control loop: **Round 1 review → apply uncommitted fix
→ Round 2 re-review (`likely_fixed`)**.

`notes.py` starts at `HEAD` with a safe, parameterized `sqlite3` query. The
generator leaves an uncommitted working-tree change that rewrites `search()` to
interpolate the caller's keyword into SQL with an f-string — a real,
explainable SQL-injection bug.

```bash
# 1. Create the demo repo (safe base is committed; the SQLi bug is uncommitted)
python3 examples/first-review/make_demo_repo.py /tmp/amc-demo-notes

# 2. Round 1 review — expect a critical/high SQL-injection finding on notes.py
amc review --repo /tmp/amc-demo-notes --format json --exit-code
# (No global install? Prefix with: uvx agent-mission-control review ...)

# 3. Apply the fix (restores parameterized query + escapes LIKE wildcards, still uncommitted)
python3 examples/first-review/make_demo_repo.py /tmp/amc-demo-notes --apply-fix

# 4. Round 2 cross-agent re-review — switch backend or reasoning to verify the fix
amc review --repo /tmp/amc-demo-notes --backend codex --reasoning high --format json --exit-code
```

## What to expect

- **Zero repo pollution**: nothing is written back to the `mission-control`
  repo, and `/tmp/amc-demo-notes`'s git index and `HEAD` remain untouched.
  Delete `/tmp/amc-demo-notes` whenever you are done.
- **Non-empty Round 2 diff**: `--apply-fix` restores the parameterized query
  and adds LIKE-wildcard escaping (`%`, `_`, `\`) so Round 2 has a real
  uncommitted diff to inspect rather than an empty worktree identical to `HEAD`.
- **Truthful cross-round tracking (`likely_fixed` vs `unverified`)**:
  - In incremental mode (default), Mission Control compares the Round 1 and
    Round 2 frozen snapshot commits in SQLite (`FindingTracker`).
  - Because `--apply-fix` modified the SQL-injection lines in `notes.py` and
    Round 2 no longer reports the bug, the Round 1 finding transitions to
    **`likely_fixed`** — never automatically `resolved` (only an explicit human
    disposition marks a finding `resolved`).
  - If a prior finding is omitted in a later round while the code at that
    location did **not** change between snapshots, it remains **`unverified`**.
  - Pass `--no-incremental` to run a fresh full review that replaces prior
    findings instead of carrying them forward.
