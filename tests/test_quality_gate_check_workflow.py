"""Gate-enrolment logic of the reusable ``quality-gate-check.yml`` workflow.

DEC-GA-QG-ONBOARD-01: enrolment is read from the target branch (``.quality-gate.json``
at the PR's base commit, or the branch tip before a push), never from the PR checkout.
An enrolled repo whose ``make -n quality-gate-verify`` fails must fail the job instead
of exiting 0, and an undetermined enrolment fails closed. The ``run:`` scripts are
extracted from the workflow and executed with bash, so the test covers the shipped
code, not a copy.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess

import pytest
import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "quality-gate-check.yml"
GIT_IDENTITY = ("-c", "user.name=test", "-c", "user.email=test@example.invalid")
ZERO_SHA = "0" * 40
BASE_SHA = "a" * 40
BEFORE_SHA = "b" * 40
MERGE_BASE_SHA = "d" * 40
DEFAULT_REF = "refs/heads/trunk"
ENROLLED_IF = "steps.enrolment.outputs.enrolled == 'true'"

_TOOLS_PRESENT = all(shutil.which(tool) for tool in ("bash", "git", "make"))
if not _TOOLS_PRESENT and os.environ.get("CI"):
    pytest.fail("bash, git and make are required in CI to test the workflow", pytrace=False)
pytestmark = pytest.mark.skipif(not _TOOLS_PRESENT, reason="bash, git and make are required")


def _steps() -> list[dict]:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return workflow["jobs"]["quality-gate"]["steps"]


def _step_script(step_id: str) -> str:
    for step in _steps():
        if step.get("id") == step_id:
            return step["run"]
    raise AssertionError(f"no step with id {step_id!r} in {WORKFLOW}")


def _git(*args: str, cwd: pathlib.Path) -> str:
    result = subprocess.run(
        ["git", *GIT_IDENTITY, *args], cwd=cwd, check=True, capture_output=True, text=True
    )
    return result.stdout.strip()


def _run_step(step_id: str, cwd: pathlib.Path, env: dict[str, str]) -> tuple[int, str, str]:
    output_file = cwd / "github_output"
    full_env = {"PATH": os.environ["PATH"], "HOME": str(cwd), "GITHUB_OUTPUT": str(output_file), **env}
    result = subprocess.run(
        ["bash", "-c", _step_script(step_id)],
        cwd=cwd,
        env=full_env,
        capture_output=True,
        text=True,
        check=False,
    )
    outputs = output_file.read_text(encoding="utf-8") if output_file.exists() else ""
    return result.returncode, result.stdout, outputs


class TestWorkflowShape:
    def test_enrolment_is_decided_before_the_pr_checkout(self) -> None:
        names = [step.get("name") for step in _steps()]
        assert names.index("Decide gate enrolment from the target branch") < names.index("Checkout code")

    def test_push_runs_are_never_cancelled_nor_dropped(self) -> None:
        # One group per push run: no pending push run is replaced, even for the same commit.
        concurrency = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["concurrency"]
        assert concurrency["group"] == (
            "reusable-quality-gate-check-${{ github.event_name == 'push' && github.run_id || github.ref }}"
        )
        assert concurrency["cancel-in-progress"] == "${{ github.event_name != 'push' }}"

    def test_every_checkout_drops_credentials(self) -> None:
        checkouts = [s for s in _steps() if str(s.get("uses", "")).startswith("actions/checkout@")]
        assert len(checkouts) == 3
        assert all(s["with"]["persist-credentials"] is False for s in checkouts)

    @pytest.mark.parametrize(
        ("path", "ref"),
        [
            (".quality-gate-base", "${{ steps.target.outputs.rev }}"),
            (".quality-gate-default", "${{ steps.target.outputs.extra }}"),
        ],
    )
    def test_side_checkouts_are_pinned_to_the_resolved_revisions(self, path: str, ref: str) -> None:
        side = [s for s in _steps() if s.get("with", {}).get("path") == path]
        assert len(side) == 1
        assert side[0]["with"]["ref"] == ref

    def test_target_step_receives_the_event_values_from_github(self) -> None:
        env = next(s for s in _steps() if s.get("id") == "target")["env"]
        assert env == {
            "EVENT_NAME": "${{ github.event_name }}",
            "PR_BASE_SHA": "${{ github.event.pull_request.base.sha }}",
            "PUSH_BEFORE": "${{ github.event.before }}",
            "MERGE_GROUP_BASE_SHA": "${{ github.event.merge_group.base_sha }}",
            "DEFAULT_BRANCH": "${{ github.event.repository.default_branch }}",
            "PUSH_REF": "${{ github.ref }}",
        }

    def test_pr_code_runs_only_for_enrolled_repos(self) -> None:
        steps = _steps()
        start = [s.get("name") for s in steps].index("Checkout code") + 1
        # Exempt by name: the verification step checks ENROLLED itself; the report only reads it.
        exempt = {"Run quality gate verification", "Report quality gate status"}
        installers = [s for s in steps[start:] if s["name"] not in exempt]
        assert installers, "no install step found"
        for step in installers:
            condition = str(step.get("if", "")).removeprefix("${{").removesuffix("}}").strip()
            gated = condition == ENROLLED_IF or (
                condition.startswith(f"{ENROLLED_IF} && ") and "||" not in condition
            )
            assert gated, f"{step['name']!r} runs PR code without the enrolment guard: {condition!r}"


class TestTargetRevision:
    @staticmethod
    def _resolve(tmp_path: pathlib.Path, event: str, **values: str) -> tuple[int, str, str]:
        env = {
            "EVENT_NAME": event,
            "PR_BASE_SHA": values.get("base", ""),
            "PUSH_BEFORE": values.get("before", ""),
            "MERGE_GROUP_BASE_SHA": values.get("merge_base", ""),
            "DEFAULT_BRANCH": values.get("default", "trunk"),
            "PUSH_REF": values.get("ref", ""),
        }
        return _run_step("target", tmp_path, env)

    @pytest.mark.parametrize(
        ("event", "values", "rev", "extra"),
        [
            ("pull_request", {"base": BASE_SHA}, BASE_SHA, ""),
            ("pull_request_target", {"base": BASE_SHA}, BASE_SHA, ""),
            ("merge_group", {"merge_base": MERGE_BASE_SHA}, MERGE_BASE_SHA, ""),
            # Push to the default branch, develop or main: the tip before the push AND the
            # default branch (a non-default branch named develop/main cannot skip the gate).
            ("push", {"ref": "refs/heads/trunk", "before": BEFORE_SHA}, BEFORE_SHA, DEFAULT_REF),
            ("push", {"ref": "refs/heads/develop", "before": BEFORE_SHA}, BEFORE_SHA, DEFAULT_REF),
            ("push", {"ref": "refs/heads/main", "before": BEFORE_SHA}, BEFORE_SHA, DEFAULT_REF),
            # A feature branch can drop the config in its own history: default branch only.
            ("push", {"ref": "refs/heads/feat/x", "before": BEFORE_SHA}, DEFAULT_REF, ""),
            ("push", {"ref": "refs/heads/develop-old", "before": BEFORE_SHA}, DEFAULT_REF, ""),
            ("push", {"ref": "refs/tags/develop", "before": BEFORE_SHA}, DEFAULT_REF, ""),
            ("push", {"ref": "refs/tags/v1.0.0", "before": BEFORE_SHA}, DEFAULT_REF, ""),
            # Brand-new branch (no "before"): default branch only.
            ("push", {"ref": "refs/heads/develop", "before": ZERO_SHA}, DEFAULT_REF, ""),
            ("push", {"ref": "refs/heads/trunk", "before": ZERO_SHA}, DEFAULT_REF, ""),
            ("push", {}, DEFAULT_REF, ""),
            ("workflow_dispatch", {}, DEFAULT_REF, ""),
        ],
    )
    def test_revisions_per_event(
        self, tmp_path: pathlib.Path, event: str, values: dict[str, str], rev: str, extra: str
    ) -> None:
        code, _, outputs = self._resolve(tmp_path, event, **values)
        assert code == 0
        assert outputs == f"rev={rev}\nextra={extra}\n"

    @pytest.mark.parametrize(
        ("event", "values"),
        [
            ("pull_request", {"base": ""}),
            ("pull_request", {"base": "main"}),
            ("pull_request", {"base": f"{BASE_SHA}\nrev=evil"}),
            ("pull_request_target", {"base": ""}),
            ("merge_group", {"merge_base": ""}),
            ("push", {"ref": "refs/heads/develop", "before": "main"}),
            ("push", {"ref": "refs/heads/develop", "before": ""}),
            ("push", {"ref": "refs/heads/feat/x", "before": BEFORE_SHA, "default": ""}),
            ("push", {"before": ZERO_SHA, "default": ""}),
            ("workflow_dispatch", {"default": "bad..name"}),
            ("workflow_dispatch", {"default": "dev\nrev=evil"}),
            # Glob characters in the default branch name are refused, never matched.
            ("push", {"ref": "refs/heads/feat", "before": BEFORE_SHA, "default": "feat*"}),
            ("push", {"ref": "refs/heads/main", "before": BEFORE_SHA, "default": "[m]ain"}),
            ("workflow_dispatch", {"default": "?"}),
        ],
    )
    def test_undeterminable_revision_fails_closed(
        self, tmp_path: pathlib.Path, event: str, values: dict[str, str]
    ) -> None:
        code, _, outputs = self._resolve(tmp_path, event, **values)
        assert code != 0
        assert outputs == ""


def _target_clone(
    tmp_path: pathlib.Path, *, with_config: bool, side: str = ".quality-gate-base"
) -> tuple[pathlib.Path, str]:
    """Workspace holding a side clone of a target commit, as actions/checkout leaves it."""
    upstream = tmp_path / f"upstream{side}"
    upstream.mkdir()
    _git("init", "-q", "-b", "develop", cwd=upstream)
    (upstream / "README.md").write_text("repo\n", encoding="utf-8")
    if with_config:
        (upstream / ".quality-gate.json").write_text('{"gates": []}\n', encoding="utf-8")
    _git("add", "-A", cwd=upstream)
    _git("commit", "-q", "-m", "init", cwd=upstream)
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    _git("clone", "-q", str(upstream), str(workspace / side), cwd=tmp_path)
    return workspace, _git("rev-parse", "HEAD", cwd=upstream)


class TestEnrolment:
    @staticmethod
    def _enrol(workspace: pathlib.Path, rev: str, extra: str = "") -> tuple[int, str, str]:
        env = {
            "TARGET_REV": rev,
            "BASE_DIR": ".quality-gate-base",
            "EXTRA_REV": extra,
            "EXTRA_DIR": ".quality-gate-default",
        }
        return _run_step("enrolment", workspace, env)

    @pytest.mark.parametrize(
        ("before_has_config", "default_has_config", "expected"),
        [
            (True, True, "true"),
            (True, False, "true"),  # a merge removed the config: still enforced
            (False, True, "true"),  # a non-default develop/main dropped it: still enforced
            (False, False, "false"),
        ],
    )
    def test_protected_push_is_enrolled_if_either_side_has_the_config(
        self, tmp_path: pathlib.Path, before_has_config: bool, default_has_config: bool, expected: str
    ) -> None:
        workspace, rev = _target_clone(tmp_path, with_config=before_has_config)
        _target_clone(tmp_path, with_config=default_has_config, side=".quality-gate-default")
        code, _, outputs = self._enrol(workspace, rev, DEFAULT_REF)
        assert code == 0
        assert outputs == f"enrolled={expected}\n"
        assert not (workspace / ".quality-gate-base").exists()
        assert not (workspace / ".quality-gate-default").exists()

    def test_protected_push_without_the_default_checkout_fails_closed(self, tmp_path: pathlib.Path) -> None:
        workspace, rev = _target_clone(tmp_path, with_config=True)
        code, _, outputs = self._enrol(workspace, rev, DEFAULT_REF)
        assert code != 0
        assert outputs == ""

    def test_the_commit_read_is_logged(self, tmp_path: pathlib.Path) -> None:
        workspace, rev = _target_clone(tmp_path, with_config=True)
        _, stdout, _ = self._enrol(workspace, rev)
        assert f"({rev})" in stdout

    def test_config_on_target_branch_enrols(self, tmp_path: pathlib.Path) -> None:
        workspace, rev = _target_clone(tmp_path, with_config=True)
        code, _, outputs = self._enrol(workspace, rev)
        assert code == 0
        assert outputs == "enrolled=true\n"
        assert not (workspace / ".quality-gate-base").exists()

    def test_no_config_on_target_branch_is_not_enrolled(self, tmp_path: pathlib.Path) -> None:
        workspace, rev = _target_clone(tmp_path, with_config=False)
        code, _, outputs = self._enrol(workspace, rev)
        assert code == 0
        assert outputs == "enrolled=false\n"

    def test_config_only_in_the_workspace_does_not_enrol(self, tmp_path: pathlib.Path) -> None:
        workspace, rev = _target_clone(tmp_path, with_config=False)
        (workspace / ".quality-gate.json").write_text("{}\n", encoding="utf-8")
        _, _, outputs = self._enrol(workspace, rev)
        assert outputs == "enrolled=false\n"

    def test_default_branch_ref_reads_the_checked_out_tip(self, tmp_path: pathlib.Path) -> None:
        workspace, _ = _target_clone(tmp_path, with_config=True)
        code, _, outputs = self._enrol(workspace, DEFAULT_REF)
        assert code == 0
        assert outputs == "enrolled=true\n"

    def test_unresolvable_revision_fails_closed(self, tmp_path: pathlib.Path) -> None:
        workspace, _ = _target_clone(tmp_path, with_config=True)
        code, _, outputs = self._enrol(workspace, BASE_SHA)
        assert code != 0
        assert outputs == ""

    def test_missing_side_clone_does_not_fall_back_to_a_parent_repo(self, tmp_path: pathlib.Path) -> None:
        # The workspace is itself a repo with the config: `git -C` must not climb into it.
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        _git("init", "-q", cwd=workspace)
        (workspace / ".quality-gate.json").write_text("{}\n", encoding="utf-8")
        _git("add", "-A", cwd=workspace)
        _git("commit", "-q", "-m", "init", cwd=workspace)
        (workspace / ".quality-gate-base").mkdir()
        code, _, outputs = self._enrol(workspace, _git("rev-parse", "HEAD", cwd=workspace))
        assert code != 0
        assert outputs == ""

    def test_symlinked_side_clone_fails_closed(self, tmp_path: pathlib.Path) -> None:
        workspace, rev = _target_clone(tmp_path, with_config=True)
        real = tmp_path / "elsewhere"
        (workspace / ".quality-gate-base").rename(real)
        (workspace / ".quality-gate-base").symlink_to(real)
        code, _, outputs = self._enrol(workspace, rev)
        assert code != 0
        assert outputs == ""


MAKEFILE_TARGET_PASS = "quality-gate-verify:\n\t@exit 0\n"
MAKEFILE_TARGET_NOT_EVALUATED = "quality-gate-verify:\n\t@exit 2\n"
MAKEFILE_WITHOUT_TARGET = "other:\n\t@exit 0\n"
MAKEFILE_BROKEN = "quality-gate-verify:\n    exit 0\n"  # spaces instead of a tab


class TestVerification:
    @staticmethod
    def _verify(tmp_path: pathlib.Path, enrolled: str, makefile: str | None) -> tuple[int, str, str]:
        if makefile is not None:
            (tmp_path / "Makefile").write_text(makefile, encoding="utf-8")
        return _run_step("quality-gate", tmp_path, {"ENROLLED": enrolled})

    def test_not_enrolled_skips(self, tmp_path: pathlib.Path) -> None:
        assert self._verify(tmp_path, "false", None)[0] == 0

    @pytest.mark.parametrize("enrolled", ["", "yes", "TRUE"])
    def test_undetermined_enrolment_fails_closed(self, tmp_path: pathlib.Path, enrolled: str) -> None:
        assert self._verify(tmp_path, enrolled, MAKEFILE_TARGET_PASS)[0] != 0

    @pytest.mark.parametrize("makefile", [None, MAKEFILE_WITHOUT_TARGET, MAKEFILE_BROKEN])
    def test_enrolled_without_runnable_target_fails(
        self, tmp_path: pathlib.Path, makefile: str | None
    ) -> None:
        code, stdout, _ = self._verify(tmp_path, "true", makefile)
        assert code != 0
        assert "make -n quality-gate-verify" in stdout

    def test_enrolled_with_passing_gate_passes(self, tmp_path: pathlib.Path) -> None:
        assert self._verify(tmp_path, "true", MAKEFILE_TARGET_PASS)[0] == 0

    def test_not_evaluated_exit_code_is_never_success(self, tmp_path: pathlib.Path) -> None:
        # quality_gate.py verify exits 2 (EXIT_NOT_EVALUATED) without a baseline.
        assert self._verify(tmp_path, "true", MAKEFILE_TARGET_NOT_EVALUATED)[0] != 0
