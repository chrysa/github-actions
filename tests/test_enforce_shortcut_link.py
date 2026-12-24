"""Behaviour of the enforce-shortcut-link reusable workflow script.

The `run:` script is extracted from the workflow and executed with bash, as GitHub
runs it (`bash --noprofile --norc -eo pipefail`). `gh` is replaced by a stub that
knows which numbers are issues and which are pull requests of the repository.
"""

from __future__ import annotations

import os
import pathlib
import stat
import subprocess

import pytest
import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "enforce-shortcut-link.yml"

ISSUE = 99
PULL_REQUEST = 7
MISSING = 404

GH_STUB = """#!/usr/bin/env bash
# Records each call, then answers `gh api repos/<repo>/issues/<n> --jq ...` like GitHub.
printf '%s\\n' "$*" >> "$GH_CALLS"
n="${2##*/}"
for i in $STUB_ISSUES; do [[ "$n" == "$i" ]] && { echo true; exit 0; }; done
for p in $STUB_PULLS; do [[ "$n" == "$p" ]] && { echo false; exit 0; }; done
echo '{"message":"Not Found"}' >&2
exit 1
"""


def _step() -> dict:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return workflow["jobs"]["shortcut-link"]["steps"][0]


@pytest.fixture
def run_check(tmp_path: pathlib.Path):
    script = tmp_path / "check.sh"
    script.write_text(_step()["run"], encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(GH_STUB, encoding="utf-8")
    gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
    calls = tmp_path / "gh-calls.log"
    calls.touch()

    def _run(*, body: str = "", title: str = "chore: x", branch: str = "chore/x",
             private: str = "false", labels: str = "", accept_issue: str = "false"):
        env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "PR_TITLE": title,
            "PR_BODY": body,
            "BRANCH_NAME": branch,
            "PR_LABELS": labels,
            "ALLOW_LABEL": "no-story",
            "ACCEPT_ISSUE": accept_issue,
            "GH_TOKEN": "dummy",
            "REPO": "chrysa/example",
            "REPO_PRIVATE": private,
            "GH_CALLS": str(calls),
            "STUB_ISSUES": str(ISSUE),
            "STUB_PULLS": str(PULL_REQUEST),
        }
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)],
            env=env, capture_output=True, text=True, check=False, cwd=tmp_path,
        )
        result.gh_calls = calls.read_text(encoding="utf-8").splitlines()
        return result

    return _run


def test_untrusted_values_reach_the_script_only_through_env() -> None:
    step = _step()
    assert "${{" not in step["run"], "no expression may be expanded inside run:"
    assert step["env"]["PR_BODY"] == "${{ github.event.pull_request.body }}"
    assert step["env"]["REPO_PRIVATE"] == "${{ github.event.repository.private }}"


@pytest.mark.parametrize("keyword", ["Closes", "Fixes", "Resolves", "closes", "FIXES"])
def test_public_repo_accepts_closing_keyword_to_an_issue(run_check, keyword: str) -> None:
    result = run_check(body=f"## Why\n\n{keyword} #{ISSUE}. Lockfile drift.")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"Linked GitHub issue #{ISSUE} found." in result.stdout


def test_private_repo_still_requires_a_shortcut_story(run_check) -> None:
    result = run_check(body=f"Closes #{ISSUE}", private="true")
    assert result.returncode == 1
    assert "No Shortcut story reference found" in result.stdout
    assert result.gh_calls == []


def test_unknown_visibility_is_treated_as_private(run_check) -> None:
    result = run_check(body=f"Closes #{ISSUE}", private="")
    assert result.returncode == 1
    assert result.gh_calls == []


@pytest.mark.parametrize(
    "body",
    [
        f"Closes #{PULL_REQUEST}",  # a pull request, not an issue
        f"Closes #{MISSING}",  # no such issue
        f"See #{ISSUE}",  # bare reference: no closing keyword
        f"Refs #{ISSUE}",  # other keyword
        f"Prefixes #{ISSUE}",  # keyword only as a word suffix
        f"Closes{ISSUE}",  # no '#'
    ],
)
def test_public_repo_rejects_anything_else(run_check, body: str) -> None:
    result = run_check(body=body)
    assert result.returncode == 1, result.stdout
    assert "No Shortcut story reference found" in result.stdout
    assert "Closes #123" in result.stdout


@pytest.mark.parametrize("where", ["title", "branch"])
def test_public_repo_reads_closing_keyword_from_body_only(run_check, where: str) -> None:
    result = run_check(body="", **{where: f"Closes #{ISSUE}"})
    assert result.returncode == 1
    assert result.gh_calls == []


@pytest.mark.parametrize("private", ["true", "false"])
def test_shortcut_story_still_accepted(run_check, private: str) -> None:
    result = run_check(body="Story: sc-1234", private=private)
    assert result.returncode == 0
    assert "Shortcut story reference found." in result.stdout


def test_waiver_label_unchanged(run_check) -> None:
    result = run_check(labels="dependencies,no-story", private="true")
    assert result.returncode == 0


def test_opt_in_issue_input_unchanged_on_private_repo(run_check) -> None:
    result = run_check(body=f"See #{ISSUE}", private="true", accept_issue="true")
    assert result.returncode == 0
    assert f"Linked GitHub issue #{ISSUE} found." in result.stdout


def test_body_cannot_inject_shell(run_check, tmp_path: pathlib.Path) -> None:
    marker = tmp_path / "pwned"
    body = (
        f'$(touch {marker}) `touch {marker}` "; touch {marker}; exit 0; "\n'
        f"Closes #{ISSUE}$(touch {marker})"
    )
    result = run_check(body=body, private="true")
    assert result.returncode == 1
    assert not marker.exists()
    result = run_check(body=body, private="false")
    assert result.returncode == 0
    assert not marker.exists()
    assert all(call.startswith("api repos/chrysa/example/issues/") for call in result.gh_calls)
