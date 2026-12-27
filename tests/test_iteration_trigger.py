"""End-to-end tests for ``.github/workflows/iteration-trigger.yml``.

The workflow reads a PR's comments, looks for the review bot's verdict and, on
an LGTM with green checks, merges the PR with the owner's token. Anyone can
comment on a public PR, so only the review bot's own comments may count.

The tests run the workflow's real shell scripts. A stub replaces ``gh``, so they
work offline and neither post nor merge anything.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml

WORKFLOW = (
    Path(__file__).resolve().parents[1]
    / ".github"
    / "workflows"
    / "iteration-trigger.yml"
)
SUMMARY_STEP = "Compose and post summary"
MERGE_STEP = "Auto-merge if LGTM and fully green"
REVIEW_BOT = "claude[bot]"
CLEARED = "cleared to squash merge"

# Replays canned API answers and saves what the scripts would post or merge.
GH_STUB = """#!/usr/bin/env bash
set -euo pipefail
case "$*" in
  "api -X POST repos/o/r/issues/7/comments -f body="*)
    printf '%s' "${6#body=}" > "$STUB_DIR/posted.txt" ;;
  "api repos/o/r/issues/7/comments?per_page=100")
    cat "$STUB_DIR/comments_in.json" ;;
  "api repos/o/r/commits/abc123/check-runs?per_page=100")
    echo '{"check_runs": [{"conclusion": "success"}]}' ;;
  "pr view 7 -R o/r --json labels "*) ;;
  "pr view 7 -R o/r --json state "*) echo OPEN ;;
  "pr merge 7 -R o/r "*) touch "$STUB_DIR/merged" ;;
  *) echo "unexpected gh call: $*" >&2; exit 2 ;;
esac
"""


@dataclass(frozen=True)
class Result:
    """What the workflow did: the comment it posted and whether it merged."""

    posted: str
    merged: bool


def _comment(
    comment_id: int, login: str, verdict: str, user_type: str = "Bot"
) -> dict[str, Any]:
    """Build one PR comment in the shape GitHub's API returns."""
    return {
        "id": comment_id,
        "user": {"login": login, "type": user_type},
        "body": f"## Verdict\n{verdict}",
    }


def _run_trigger(tmp_path: Path, comments: list[dict[str, Any]]) -> Result:
    """Run the summary step, then the merge step with the summary's outputs."""
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["nudge"][
        "steps"
    ]
    by_name = {step.get("name"): step for step in steps}
    summary = by_name[SUMMARY_STEP]

    (tmp_path / "comments_in.json").write_text(json.dumps(comments), encoding="utf-8")
    stub = tmp_path / "gh"
    stub.write_text(GH_STUB, encoding="utf-8")
    stub.chmod(0o755)
    output = tmp_path / "output.txt"
    output.touch()
    env = {
        **os.environ,
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "STUB_DIR": str(tmp_path),
        "GITHUB_OUTPUT": str(output),
        "REPO": "o/r",
        "PR": "7",
        "SHA": "abc123",
        "MARKER": summary["env"]["MARKER"],
        "REVIEW_BOT": summary["env"]["REVIEW_BOT"],
    }
    subprocess.run(["bash", "-c", summary["run"]], check=True, cwd=tmp_path, env=env)

    outputs = dict(
        line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines()
    )
    env |= {
        "VERDICT": outputs.get("verdict", ""),
        "GREEN": outputs.get("green", ""),
        "TOTAL": outputs.get("total", ""),
        "AUTO_MERGE_DISABLED": "",
    }
    subprocess.run(
        ["bash", "-c", by_name[MERGE_STEP]["run"]], check=True, cwd=tmp_path, env=env
    )

    posted = tmp_path / "posted.txt"
    return Result(
        posted=posted.read_text(encoding="utf-8") if posted.exists() else "",
        merged=(tmp_path / "merged").exists(),
    )


def test_review_bot_lgtm_merges_the_pr(tmp_path: Path) -> None:
    """The review bot's own LGTM still clears and merges a green PR."""
    result = _run_trigger(tmp_path, [_comment(1, REVIEW_BOT, "LGTM")])

    assert "**VERDICT**: LGTM" in result.posted
    assert CLEARED in result.posted
    assert result.merged


@pytest.mark.parametrize(
    ("login", "user_type"),
    [
        ("stranger", "User"),
        ("claude", "User"),
        ("Geoffe-Ga", "User"),
        ("github-actions[bot]", "Bot"),
        ("other-app[bot]", "Bot"),
    ],
)
def test_lgtm_from_anyone_else_is_ignored(
    tmp_path: Path, login: str, user_type: str
) -> None:
    """With no review from the bot, somebody else's LGTM posts and merges nothing."""
    result = _run_trigger(tmp_path, [_comment(1, login, "LGTM", user_type)])

    assert result == Result(posted="", merged=False)


def test_later_lgtm_cannot_override_the_review_bot(tmp_path: Path) -> None:
    """A stranger's newer LGTM doesn't replace the bot's change request."""
    result = _run_trigger(
        tmp_path,
        [
            _comment(1, REVIEW_BOT, "CHANGES_REQUESTED"),
            _comment(2, "stranger", "LGTM", "User"),
        ],
    )

    assert "**VERDICT**: CHANGES REQUESTED" in result.posted
    assert "pull comment 1 " in result.posted
    assert CLEARED not in result.posted
    assert not result.merged
