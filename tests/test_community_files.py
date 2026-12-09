"""The community files: what a contributor is asked for, and where a report goes.

Dependabot watches both ecosystems weekly. The issue templates ask for what a fix or a
new language needs; the pull-request template asks for the sections review needs; the
three documents at the root are the ones GitHub points a newcomer at. All are read here,
so that a file that quietly disappears, or loses a section, is seen first.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

_ROOT = Path(__file__).resolve().parents[1]
_DEPENDABOT = _ROOT / ".github" / "dependabot.yml"
_TEMPLATES = _ROOT / ".github" / "ISSUE_TEMPLATE"
_PR_TEMPLATE = _ROOT / ".github" / "pull_request_template.md"
_DOCUMENTS = ("CONTRIBUTING.md", "SECURITY.md", "CODE_OF_CONDUCT.md")


def _yaml_file(path: Path) -> dict[str, Any]:
    assert path.is_file(), f"{path.relative_to(_ROOT)} does not exist"
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def _said_to_the_reporter(item: dict[str, Any]) -> str:
    """What a form item says to the person filling it in, as one lower-case string."""
    return str(item.get("attributes", {}).get("description", "")).lower()


def test_dependabot_watches_uv_and_github_actions_weekly() -> None:
    """The Python project is locked with uv, and CI installs it with `uv sync --locked`, which
    refuses a pyproject.toml that uv.lock does not match. Dependabot's pip ecosystem would
    change the requirement in pyproject.toml and leave uv.lock behind, so every job that
    installs would fail on its pull request; the uv ecosystem makes the lockfile from the
    change. No pip entry may return beside it."""
    assert (_ROOT / "uv.lock").is_file()
    config = _yaml_file(_DEPENDABOT)
    assert config.get("version") == 2
    updates = config.get("updates")
    assert isinstance(updates, list)
    watched = {
        (
            entry.get("package-ecosystem"),
            entry.get("directory"),
            (entry.get("schedule") or {}).get("interval"),
        )
        for entry in updates
        if isinstance(entry, dict)
    }
    assert watched == {("uv", "/", "weekly"), ("github-actions", "/", "weekly")}


def test_blank_issues_are_off_and_a_report_is_sent_to_security_md() -> None:
    config = _yaml_file(_TEMPLATES / "config.yml")
    assert config.get("blank_issues_enabled") is False
    links = config.get("contact_links")
    assert isinstance(links, list) and links
    assert any(
        "SECURITY.md" in str(link.get("url", "")) for link in links if isinstance(link, dict)
    ), links


def test_the_bug_report_and_the_feature_request_are_offered() -> None:
    bug = _yaml_file(_TEMPLATES / "bug_report.yml")
    assert bug.get("name") == "Bug report"
    assert bug.get("labels") == ["bug"]
    feature = _yaml_file(_TEMPLATES / "feature_request.yml")
    assert feature.get("name") == "Feature request"
    assert feature.get("labels") == ["enhancement"]


def test_the_new_language_form_asks_for_what_a_parser_needs() -> None:
    form = _yaml_file(_TEMPLATES / "new_language.yml")
    assert form.get("name") == "New language"
    body = form.get("body")
    assert isinstance(body, list)
    asked = {item.get("id"): item for item in body if isinstance(item, dict) and "id" in item}
    assert set(asked) == {"language", "runner-report", "dockerfile", "test-command"}
    runner = _said_to_the_reporter(asked["runner-report"])
    assert "junit xml" in runner and "sample" in runner
    dockerfile = _said_to_the_reporter(asked["dockerfile"])
    assert "pinned" in dockerfile
    for item in asked.values():
        assert item.get("validations", {}).get("required") is True, item.get("id")


def test_the_pull_request_template_has_its_sections_in_order() -> None:
    assert _PR_TEMPLATE.is_file(), ".github/pull_request_template.md does not exist"
    headings = [
        line[3:].strip()
        for line in _PR_TEMPLATE.read_text(encoding="utf-8").splitlines()
        if line.startswith("## ")
    ]
    assert headings == [
        "Summary",
        "Motivation",
        "Changes",
        "Testing",
        "Breaking changes / migration",
        "Stack",
    ]


def test_the_community_documents_are_there_and_name_the_reporting_path() -> None:
    for name in _DOCUMENTS:
        assert (_ROOT / name).is_file(), f"{name} does not exist"
    security = (_ROOT / "SECURITY.md").read_text(encoding="utf-8")
    # Private vulnerability reporting, named by its direct URL.
    assert "https://github.com/hagel86/assay/security/advisories/new" in security
    conduct = (_ROOT / "CODE_OF_CONDUCT.md").read_text(encoding="utf-8")
    assert "24737575+hagel86@users.noreply.github.com" in conduct
    assert "https://www.contributor-covenant.org/version/2/1" in conduct
