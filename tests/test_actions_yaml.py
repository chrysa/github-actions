"""Every composite action definition in this repo must be valid and runnable."""

from __future__ import annotations

import pathlib
import re
from collections.abc import Iterator

import pytest
import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
ACTION_FILES = sorted(REPO_ROOT.glob("*/action.yml"))
WORKFLOW_FILES = sorted((REPO_ROOT / ".github" / "workflows").glob("*.y*ml"))
FULL_SHA = re.compile(r"[0-9a-f]{40}")
RELEASE_TAG = re.compile(r"v\d+\.\d+\.\d+")


def _uses(node: object) -> Iterator[str]:
    """Yield every ``uses:`` value of a parsed workflow or action (comments excluded)."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "uses" and isinstance(value, str):
                yield value
            else:
                yield from _uses(value)
    elif isinstance(node, list):
        for item in node:
            yield from _uses(item)


def _is_pinned(reference: str) -> bool:
    """Third-party actions need a full commit SHA; our own may use a release tag."""
    if reference.startswith("./"):
        return True
    name, _, revision = reference.partition("@")
    if FULL_SHA.fullmatch(revision):
        return True
    return name.startswith("chrysa/") and RELEASE_TAG.fullmatch(revision) is not None


def test_repo_exposes_action_definitions() -> None:
    assert ACTION_FILES, "no */action.yml found — the actions repo cannot be empty"


@pytest.mark.parametrize("action_file", ACTION_FILES, ids=lambda path: path.parent.name)
def test_action_definition_is_valid(action_file: pathlib.Path) -> None:
    definition = yaml.safe_load(action_file.read_text(encoding="utf-8"))

    assert isinstance(definition, dict), f"{action_file} is not a YAML mapping"
    assert definition.get("name"), f"{action_file} has no name"
    assert definition.get("description"), f"{action_file} has no description"
    assert "runs" in definition, f"{action_file} has no runs section"


@pytest.mark.parametrize(
    "yaml_file", ACTION_FILES + WORKFLOW_FILES, ids=lambda path: str(path.relative_to(REPO_ROOT))
)
def test_action_references_are_pinned(yaml_file: pathlib.Path) -> None:
    references = _uses(yaml.safe_load(yaml_file.read_text(encoding="utf-8")))

    mutable = [reference for reference in references if not _is_pinned(reference)]

    assert not mutable, f"mutable action references: {mutable}"


@pytest.mark.parametrize(
    ("reference", "pinned"),
    [
        ("./.github/workflows/ci.yml", True),
        ("actions/checkout@" + "a" * 40, True),
        ("chrysa/github-actions/python-setup@v1.11.1", True),
        ("actions/checkout@v7", False),
        ("actions/checkout@v7.0.1", False),
        ("chrysa/github-actions/python-setup@main", False),
        ("chrysa/github-actions/python-setup@v1", False),
        ("actions/checkout", False),
    ],
)
def test_pinning_rule(reference: str, pinned: bool) -> None:
    assert _is_pinned(reference) is pinned
