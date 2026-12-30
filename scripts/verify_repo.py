"""Check plan navigation, stage accounting, and public tree boundaries."""

import re
import subprocess
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PLAN = REPO / "Plans/0.DevelopPhase"
VERSIONS = [f"0.{number}.0" for number in range(10)] + ["1.0.0"]


def main() -> None:
    directories = sorted(
        path.name
        for path in PLAN.iterdir()
        if path.is_dir() and re.fullmatch(r"(?:0\.[0-9]\.0|1\.0\.0)", path.name)
    )
    assert directories == VERSIONS, "version directories differ from the roadmap"

    all_phases = []
    for version in VERSIONS:
        directory = PLAN / version
        assert (directory / "README.md").exists()
        files = sorted(directory.glob("[0-9][0-9]-*.md"))
        assert len(files) == 5, f"{version}: expected five phase documents"
        all_phases.extend(files)
    assert len(all_phases) == 55

    version = (REPO / "VERSION").read_text(encoding="utf-8").strip()
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    package = (REPO / "src/yoyackbot/__init__.py").read_text(encoding="utf-8")
    assert version == project["project"]["version"] == "1.4.4.17"
    assert f'__version__ = "{version}"' in package

    matrix = (PLAN / "TEST_MATRIX.md").read_text()
    checks = re.findall(r"^\| `(T\d+-P\d-[AB])` \|", matrix, re.MULTILINE)
    assert len(checks) == len(set(checks)) == 110
    requirements = (PLAN / "REQUIREMENTS.md").read_text()
    assert len(re.findall(r"^\| R\d{2} \|", requirements, re.MULTILINE)) == 39
    assert "§53" in requirements and "§54" in requirements

    status = (PLAN / "STATUS.md").read_text()
    rows = [line for line in status.splitlines() if re.match(r"^\| (?:0\.\d\.0|1\.0\.0)-P[1-5] \|", line)]
    assert len(rows) == 55
    completed = sum("| DONE |" in row for row in rows)
    assert f"개발 완료 **{completed} / 55**" in status

    patch = PLAN / "1.0.1"
    patch_phases = sorted(patch.glob("0[1-6]-*.md"))
    assert len(patch_phases) == 6, "1.0.1: expected six phase documents"
    patch_checks = re.findall(
        r"^\| `(T101-P[1-6]-[AB])` \|", (patch / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(patch_checks) == len(set(patch_checks)) == 12
    patch_rows = [
        line for line in (patch / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.0\.1-P[1-6]\]", line)
    ]
    assert len(patch_rows) == 6
    patch_done = sum("| DONE |" in row for row in patch_rows)

    notices = PLAN / "1.0.2"
    assert len(sorted(notices.glob("0[1-5]-*.md"))) == 5, "1.0.2: expected five phase documents"
    notice_checks = re.findall(
        r"^\| `(T102-P[1-5]-[AB])` \|", (notices / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(notice_checks) == len(set(notice_checks)) == 10
    notice_rows = [
        line for line in (notices / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.0\.2-P[1-5]\]", line)
    ]
    assert len(notice_rows) == 5
    notice_done = sum("| DONE |" in row for row in notice_rows)

    listing = PLAN / "1.0.2b"
    assert len(sorted(listing.glob("0[1-3]-*.md"))) == 3, "1.0.2b: expected three phase documents"
    listing_checks = re.findall(
        r"^\| `(T102b-P[1-3]-[AB])` \|", (listing / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(listing_checks) == len(set(listing_checks)) == 6
    listing_rows = [
        line for line in (listing / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.0\.2b-P[1-3]\]", line)
    ]
    assert len(listing_rows) == 3
    listing_done = sum("| DONE |" in row for row in listing_rows)

    tone = PLAN / "1.0.2c"
    assert len(sorted(tone.glob("0[1-4]-*.md"))) == 4, "1.0.2c: expected four phase documents"
    tone_checks = re.findall(
        r"^\| `(T102c-P[1-4]-[AB])` \|", (tone / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(tone_checks) == len(set(tone_checks)) == 8
    tone_rows = [
        line for line in (tone / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.0\.2c-P[1-4]\]", line)
    ]
    assert len(tone_rows) == 4
    tone_done = sum("| DONE |" in row for row in tone_rows)

    minor = PLAN / "1.1.0"
    assert len(sorted(minor.glob("0[1-5]-*.md"))) == 5, "1.1.0: expected five phase documents"
    minor_checks = re.findall(
        r"^\| `(T110-P[1-5]-[AB])` \|", (minor / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(minor_checks) == len(set(minor_checks)) == 10
    minor_rows = [
        line for line in (minor / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.1\.0-P[1-5]\]", line)
    ]
    assert len(minor_rows) == 5
    minor_done = sum("| DONE |" in row for row in minor_rows)

    readable = PLAN / "1.1.0a"
    assert len(sorted(readable.glob("0[1-4]-*.md"))) == 4, "1.1.0a: expected four phase documents"
    readable_checks = re.findall(
        r"^\| `(T110a-P[1-4]-[AB])` \|", (readable / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(readable_checks) == len(set(readable_checks)) == 8
    readable_rows = [
        line for line in (readable / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.1\.0a-P[1-4]\]", line)
    ]
    assert len(readable_rows) == 4
    readable_done = sum("| DONE |" in row for row in readable_rows)

    priority = PLAN / "1.1.1"
    assert len(sorted(priority.glob("0[1-4]-*.md"))) == 4, "1.1.1: expected four phase documents"
    priority_checks = re.findall(
        r"^\| `(T111-P[1-4]-[AB])` \|", (priority / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(priority_checks) == len(set(priority_checks)) == 8
    priority_rows = [
        line for line in (priority / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.1\.1-P[1-4]\]", line)
    ]
    assert len(priority_rows) == 4
    priority_done = sum("| DONE |" in row for row in priority_rows)

    ongoing = PLAN / "1.1.1a"
    assert len(sorted(ongoing.glob("0[1-4]-*.md"))) == 4, "1.1.1a: expected four phase documents"
    ongoing_checks = re.findall(
        r"^\| `(T111a-P[1-4]-[AB])` \|", (ongoing / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(ongoing_checks) == len(set(ongoing_checks)) == 8
    ongoing_rows = [
        line for line in (ongoing / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.1\.1a-P[1-4]\]", line)
    ]
    assert len(ongoing_rows) == 4
    ongoing_done = sum("| DONE |" in row for row in ongoing_rows)

    lively = PLAN / "1.1.2"
    assert len(sorted(lively.glob("0[1-4]-*.md"))) == 4, "1.1.2: expected four phase documents"
    lively_checks = re.findall(
        r"^\| `(T112-P[1-4]-[AB])` \|", (lively / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(lively_checks) == len(set(lively_checks)) == 8
    lively_rows = [
        line for line in (lively / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.1\.2-P[1-4]\]", line)
    ]
    assert len(lively_rows) == 4
    lively_done = sum("| DONE |" in row for row in lively_rows)

    markdown = PLAN / "1.1.2a"
    assert len(sorted(markdown.glob("0[1-5]-*.md"))) == 5, "1.1.2a: expected five phase documents"
    markdown_checks = re.findall(
        r"^\| `(T112a-P[1-5]-[AB])` \|", (markdown / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(markdown_checks) == len(set(markdown_checks)) == 10
    markdown_rows = [
        line for line in (markdown / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.1\.2a-P[1-5]\]", line)
    ]
    assert len(markdown_rows) == 5
    markdown_done = sum("| DONE |" in row for row in markdown_rows)

    managers = PLAN / "1.1.3"
    assert len(sorted(managers.glob("0[1-3]-*.md"))) == 3, "1.1.3: expected three phase documents"
    manager_checks = re.findall(
        r"^\| `(T113-P[1-3]-[AB])` \|", (managers / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(manager_checks) == len(set(manager_checks)) == 6
    manager_rows = [
        line for line in (managers / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.1\.3-P[1-3]\]", line)
    ]
    assert len(manager_rows) == 3
    manager_done = sum("| DONE |" in row for row in manager_rows)

    notices = PLAN / "1.1.3a"
    assert len(sorted(notices.glob("0[1-3]-*.md"))) == 3, "1.1.3a: expected three phase documents"
    notice_emoji_checks = re.findall(
        r"^\| `(T113a-P[1-3]-[AB])` \|", (notices / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(notice_emoji_checks) == len(set(notice_emoji_checks)) == 6
    notice_emoji_rows = [
        line for line in (notices / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.1\.3a-P[1-3]\]", line)
    ]
    assert len(notice_emoji_rows) == 3
    notice_emoji_done = sum("| DONE |" in row for row in notice_emoji_rows)

    def seven_phase(name: str, prefix: str, letters: str, total: int) -> tuple[int, int]:
        """1.2.0 and the planned 1.3.0: seven phases and their matrix checks."""
        directory = PLAN / name
        assert len(sorted(directory.glob("0[1-7]-*.md"))) == 7, f"{name}: expected seven phases"
        found = re.findall(
            rf"^\| `({prefix}-P[1-7]-[{letters}])` \|", (directory / "TEST_MATRIX.md").read_text(),
            re.MULTILINE,
        )
        assert len(found) == len(set(found)) == total, f"{name}: expected {total} checks"
        rows = [
            line for line in (directory / "STATUS.md").read_text().splitlines()
            if re.match(rf"^\| \[{re.escape(name)}-P[1-7]\]", line)
        ]
        assert len(rows) == 7
        return sum("| DONE |" in row for row in rows), len(found)

    fixes_done, fixes_checks = seven_phase("1.2.0", "T120", "A-D", 28)
    tone_next_done, tone_next_checks = seven_phase("1.3.0", "T130", "A-C", 16)

    tidy = PLAN / "1.3.1"
    assert len(sorted(tidy.glob("0[1-4]-*.md"))) == 4, "1.3.1: expected four phase documents"
    tidy_checks = re.findall(
        r"^\| `(T131-P[1-4]-[AB])` \|", (tidy / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(tidy_checks) == len(set(tidy_checks)) == 8
    tidy_rows = [
        line for line in (tidy / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.3\.1-P[1-4]\]", line)
    ]
    assert len(tidy_rows) == 4
    tidy_done = sum("| DONE |" in row for row in tidy_rows)

    timed = PLAN / "1.3.2"
    assert len(sorted(timed.glob("0[1-2]-*.md"))) == 2, "1.3.2: expected two phase documents"
    timed_checks = re.findall(
        r"^\| `(T132-P[1-2]-[AB])` \|", (timed / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(timed_checks) == len(set(timed_checks)) == 4
    timed_rows = [
        line for line in (timed / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.3\.2-P[1-2]\]", line)
    ]
    assert len(timed_rows) == 2
    timed_done = sum("| DONE |" in row for row in timed_rows)

    faster = PLAN / "1.3.3"
    assert len(sorted(faster.glob("0[1-6]-*.md"))) == 6, "1.3.3: expected six phase documents"
    faster_checks = re.findall(
        r"^\| `(T133-P[1-6]-[ABC])` \|", (faster / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(faster_checks) == len(set(faster_checks)) == 13
    faster_rows = [
        line for line in (faster / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.3\.3-P[1-6]\]", line)
    ]
    assert len(faster_rows) == 6
    faster_done = sum("| DONE |" in row for row in faster_rows)

    hidden = PLAN / "1.3.4"
    assert len(sorted(hidden.glob("0[1-2]-*.md"))) == 2, "1.3.4: expected two phase documents"
    hidden_checks = re.findall(
        r"^\| `(T134-P[1-2]-[AB])` \|", (hidden / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(hidden_checks) == len(set(hidden_checks)) == 4
    hidden_rows = [
        line for line in (hidden / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.3\.4-P[1-2]\]", line)
    ]
    assert len(hidden_rows) == 2
    hidden_done = sum("| DONE |" in row for row in hidden_rows)

    executed = PLAN / "1.4.0"
    assert len(sorted(executed.glob("0[1-7]-*.md"))) == 7, "1.4.0: expected seven phase documents"
    executed_checks = re.findall(
        r"^\| `(T140-P[1-7]-[ABC])` \|", (executed / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(executed_checks) == len(set(executed_checks)) == 15
    executed_rows = [
        line for line in (executed / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.4\.0-P[1-7]\]", line)
    ]
    assert len(executed_rows) == 7
    executed_done = sum("| DONE |" in row for row in executed_rows)

    pardoned = PLAN / "1.4.1"
    assert len(sorted(pardoned.glob("0[1-2]-*.md"))) == 2, "1.4.1: expected two phase documents"
    pardoned_checks = re.findall(
        r"^\| `(T141-P[1-2]-[AB])` \|", (pardoned / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(pardoned_checks) == len(set(pardoned_checks)) == 4
    pardoned_rows = [
        line for line in (pardoned / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.4\.1-P[1-2]\]", line)
    ]
    assert len(pardoned_rows) == 2
    pardoned_done = sum("| DONE |" in row for row in pardoned_rows)

    relogged = PLAN / "1.4.1b"
    assert len(sorted(relogged.glob("0[1-2]-*.md"))) == 2, "1.4.1b: expected two phase documents"
    relogged_checks = re.findall(
        r"^\| `(T141b-P[1-2]-[AB])` \|", (relogged / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(relogged_checks) == len(set(relogged_checks)) == 4
    relogged_rows = [
        line for line in (relogged / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.4\.1b-P[1-2]\]", line)
    ]
    assert len(relogged_rows) == 2
    relogged_done = sum("| DONE |" in row for row in relogged_rows)

    marked = PLAN / "1.4.1c"
    assert len(sorted(marked.glob("0[1-2]-*.md"))) == 2, "1.4.1c: expected two phase documents"
    marked_checks = re.findall(
        r"^\| `(T141c-P[1-2]-[AB])` \|", (marked / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(marked_checks) == len(set(marked_checks)) == 4
    marked_rows = [
        line for line in (marked / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.4\.1c-P[1-2]\]", line)
    ]
    assert len(marked_rows) == 2
    marked_done = sum("| DONE |" in row for row in marked_rows)

    ranked = PLAN / "1.4.2"
    assert len(sorted(ranked.glob("0[1-5]-*.md"))) == 5, "1.4.2: expected five phase documents"
    ranked_checks = re.findall(
        r"^\| `(T142-P[1-5]-[AB])` \|", (ranked / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(ranked_checks) == len(set(ranked_checks)) == 10
    ranked_rows = [
        line for line in (ranked / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.4\.2-P[1-5]\]", line)
    ]
    assert len(ranked_rows) == 5
    ranked_done = sum("| DONE |" in row for row in ranked_rows)

    voiced = PLAN / "1.4.2a"
    assert len(sorted(voiced.glob("0[1-3]-*.md"))) == 3, "1.4.2a: expected three phase documents"
    voiced_checks = re.findall(
        r"^\| `(T142a-P[1-3]-[AB])` \|", (voiced / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(voiced_checks) == len(set(voiced_checks)) == 6
    voiced_rows = [
        line for line in (voiced / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.4\.2a-P[1-3]\]", line)
    ]
    assert len(voiced_rows) == 3
    voiced_done = sum("| DONE |" in row for row in voiced_rows)

    diet = PLAN / "1.4.3"
    assert len(sorted(diet.glob("0[1-5]-*.md"))) == 5, "1.4.3: expected five phase documents"
    diet_checks = re.findall(
        r"^\| `(T143-P[1-5]-[AB])` \|", (diet / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(diet_checks) == len(set(diet_checks)) == 10
    diet_rows = [
        line for line in (diet / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.4\.3-P[1-5]\]", line)
    ]
    assert len(diet_rows) == 5
    diet_done = sum("| DONE |" in row for row in diet_rows)

    pinged = PLAN / "1.4.3a"
    assert len(sorted(pinged.glob("0[1-2]-*.md"))) == 2, "1.4.3a: expected two phase documents"
    pinged_checks = re.findall(
        r"^\| `(T143a-P[1-2]-[AB])` \|", (pinged / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(pinged_checks) == len(set(pinged_checks)) == 4
    pinged_rows = [
        line for line in (pinged / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.4\.3a-P[1-2]\]", line)
    ]
    assert len(pinged_rows) == 2
    pinged_done = sum("| DONE |" in row for row in pinged_rows)

    tally = PLAN / "1.4.4"
    assert len(sorted(tally.glob("0[1-5]-*.md"))) == 5, "1.4.4: expected five phase documents"
    tally_checks = re.findall(
        r"^\| `(T144-P[1-5]-[AB])` \|", (tally / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(tally_checks) == len(set(tally_checks)) == 10
    tally_rows = [
        line for line in (tally / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.4\.4-P[1-5]\]", line)
    ]
    assert len(tally_rows) == 5
    tally_done = sum("| DONE |" in row for row in tally_rows)

    cli = PLAN / "1.4.4a"
    assert len(sorted(cli.glob("0[1-2]-*.md"))) == 2, "1.4.4a: expected two phase documents"
    cli_checks = re.findall(
        r"^\| `(T144a-P[1-2]-[AB])` \|", (cli / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(cli_checks) == len(set(cli_checks)) == 4
    cli_rows = [
        line for line in (cli / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.4\.4a-P[1-2]\]", line)
    ]
    assert len(cli_rows) == 2
    cli_done = sum("| DONE |" in row for row in cli_rows)

    terra = PLAN / "1.4.4b"
    assert len(sorted(terra.glob("0[1-2]-*.md"))) == 2, "1.4.4b: expected two phase documents"
    terra_checks = re.findall(
        r"^\| `(T144b-P[1-2]-[AB])` \|", (terra / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(terra_checks) == len(set(terra_checks)) == 4
    terra_rows = [
        line for line in (terra / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.4\.4b-P[1-2]\]", line)
    ]
    assert len(terra_rows) == 2
    terra_done = sum("| DONE |" in row for row in terra_rows)

    medium = PLAN / "1.4.4c"
    assert len(sorted(medium.glob("0[1-2]-*.md"))) == 2, "1.4.4c: expected two phase documents"
    medium_checks = re.findall(
        r"^\| `(T144c-P[1-2]-[AB])` \|", (medium / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(medium_checks) == len(set(medium_checks)) == 4
    medium_rows = [
        line for line in (medium / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.4\.4c-P[1-2]\]", line)
    ]
    assert len(medium_rows) == 2
    medium_done = sum("| DONE |" in row for row in medium_rows)

    resume = PLAN / "1.4.4d"
    assert len(sorted(resume.glob("0[1-2]-*.md"))) == 2, "1.4.4d: expected two phase documents"
    resume_checks = re.findall(
        r"^\| `(T144d-P[1-2]-[AB])` \|", (resume / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(resume_checks) == len(set(resume_checks)) == 4
    resume_rows = [
        line for line in (resume / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.4\.4d-P[1-2]\]", line)
    ]
    assert len(resume_rows) == 2
    resume_done = sum("| DONE |" in row for row in resume_rows)

    edits = PLAN / "1.4.4e"
    assert len(sorted(edits.glob("0[1-2]-*.md"))) == 2, "1.4.4e: expected two phase documents"
    edit_checks = re.findall(
        r"^\| `(T144e-P[1-2]-[AB])` \|", (edits / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert len(edit_checks) == len(set(edit_checks)) == 4
    edit_rows = [
        line for line in (edits / "STATUS.md").read_text().splitlines()
        if re.match(r"^\| \[1\.4\.4e-P[1-2]\]", line)
    ]
    assert len(edit_rows) == 2
    edit_done = sum("| DONE |" in row for row in edit_rows)

    marine = PLAN / "1.4.4f"
    assert (marine / "01-marine.md").is_file()
    marine_checks = re.findall(
        r"^\| `(T144f-P1-[AB])` \|", (marine / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert sorted(marine_checks) == ["T144f-P1-A", "T144f-P1-B"]
    marine_rows = [
        line for line in (marine / "STATUS.md").read_text().splitlines()
        if line.startswith("| [1.4.4f-P1]")
    ]
    assert len(marine_rows) == 1
    marine_done = int("| DONE |" in marine_rows[0])

    summary_model = PLAN / "1.4.4g"
    assert (summary_model / "01-summary.md").is_file()
    summary_model_checks = re.findall(
        r"^\| `(T144g-P1-[AB])` \|", (summary_model / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert sorted(summary_model_checks) == ["T144g-P1-A", "T144g-P1-B"]
    summary_model_rows = [
        line for line in (summary_model / "STATUS.md").read_text().splitlines()
        if line.startswith("| [1.4.4g-P1]")
    ]
    assert len(summary_model_rows) == 1
    summary_model_done = int("| DONE |" in summary_model_rows[0])

    timeout = PLAN / "1.4.4h"
    assert (timeout / "01-timeout.md").is_file()
    timeout_checks = re.findall(
        r"^\| `(T144h-P1-[AB])` \|", (timeout / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert sorted(timeout_checks) == ["T144h-P1-A", "T144h-P1-B"]
    timeout_rows = [
        line for line in (timeout / "STATUS.md").read_text().splitlines()
        if line.startswith("| [1.4.4h-P1]")
    ]
    assert len(timeout_rows) == 1
    timeout_done = int("| DONE |" in timeout_rows[0])

    topic_links = PLAN / "1.4.4i"
    assert (topic_links / "01-topic-links.md").is_file()
    topic_link_checks = re.findall(
        r"^\| `(T144i-P1-[AB])` \|", (topic_links / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert sorted(topic_link_checks) == ["T144i-P1-A", "T144i-P1-B"]
    topic_link_rows = [
        line for line in (topic_links / "STATUS.md").read_text().splitlines()
        if line.startswith("| [1.4.4i-P1]")
    ]
    assert len(topic_link_rows) == 1
    topic_link_done = int("| DONE |" in topic_link_rows[0])

    auto_range = PLAN / "1.4.4j"
    assert (auto_range / "01-auto-range.md").is_file()
    auto_range_checks = re.findall(
        r"^\| `(T144j-P1-[AB])` \|", (auto_range / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert sorted(auto_range_checks) == ["T144j-P1-A", "T144j-P1-B"]
    auto_range_rows = [
        line for line in (auto_range / "STATUS.md").read_text().splitlines()
        if line.startswith("| [1.4.4j-P1]")
    ]
    assert len(auto_range_rows) == 1
    auto_range_done = int("| DONE |" in auto_range_rows[0])

    nicknames = PLAN / "1.4.4k"
    assert (nicknames / "01-guild-nicknames.md").is_file()
    nickname_checks = re.findall(
        r"^\| `(T144k-P1-[AB])` \|", (nicknames / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert sorted(nickname_checks) == ["T144k-P1-A", "T144k-P1-B"]
    nickname_rows = [
        line for line in (nicknames / "STATUS.md").read_text().splitlines()
        if line.startswith("| [1.4.4k-P1]")
    ]
    assert len(nickname_rows) == 1
    nickname_done = int("| DONE |" in nickname_rows[0])

    speech_style = PLAN / "1.4.4l"
    assert (speech_style / "01-speech-style.md").is_file()
    style_checks = re.findall(
        r"^\| `(T144l-P1-[AB])` \|", (speech_style / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert sorted(style_checks) == ["T144l-P1-A", "T144l-P1-B"]
    style_rows = [
        line for line in (speech_style / "STATUS.md").read_text().splitlines()
        if line.startswith("| [1.4.4l-P1]")
    ]
    assert len(style_rows) == 1
    style_done = int("| DONE |" in style_rows[0])

    recovery = PLAN / "1.4.4m"
    assert (recovery / "01-live-recovery.md").is_file()
    recovery_checks = re.findall(
        r"^\| `(T144m-P1-[AB])` \|", (recovery / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert sorted(recovery_checks) == ["T144m-P1-A", "T144m-P1-B"]
    recovery_rows = [
        line for line in (recovery / "STATUS.md").read_text().splitlines()
        if line.startswith("| [1.4.4m-P1]")
    ]
    assert len(recovery_rows) == 1
    recovery_done = int("| DONE |" in recovery_rows[0])

    detailed_style = PLAN / "1.4.4n"
    assert (detailed_style / "01-style.md").is_file()
    detailed_style_checks = re.findall(
        r"^\| `(T144n-P1-[AB])` \|", (detailed_style / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert sorted(detailed_style_checks) == ["T144n-P1-A", "T144n-P1-B"]
    detailed_style_rows = [
        line for line in (detailed_style / "STATUS.md").read_text().splitlines()
        if line.startswith("| [1.4.4n-P1]")
    ]
    assert len(detailed_style_rows) == 1
    detailed_style_done = int("| DONE |" in detailed_style_rows[0])

    style_channel = PLAN / "1.4.4o"
    assert (style_channel / "01-style-channel.md").is_file()
    style_channel_checks = re.findall(
        r"^\| `(T144o-P1-[AB])` \|", (style_channel / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert sorted(style_channel_checks) == ["T144o-P1-A", "T144o-P1-B"]
    style_channel_rows = [
        line for line in (style_channel / "STATUS.md").read_text().splitlines()
        if line.startswith("| [1.4.4o-P1]")
    ]
    assert len(style_channel_rows) == 1
    style_channel_done = int("| DONE |" in style_channel_rows[0])

    style_preview = PLAN / "1.4.4p"
    assert (style_preview / "01-style-preview.md").is_file()
    style_preview_checks = re.findall(
        r"^\| `(T144p-P1-[AB])` \|", (style_preview / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert sorted(style_preview_checks) == ["T144p-P1-A", "T144p-P1-B"]
    style_preview_rows = [
        line for line in (style_preview / "STATUS.md").read_text().splitlines()
        if line.startswith("| [1.4.4p-P1]")
    ]
    assert len(style_preview_rows) == 1
    style_preview_done = int("| DONE |" in style_preview_rows[0])

    praise = PLAN / "1.4.4q"
    assert (praise / "01-praise.md").is_file()
    praise_checks = re.findall(
        r"^\| `(T144q-P1-[AB])` \|", (praise / "TEST_MATRIX.md").read_text(), re.MULTILINE
    )
    assert sorted(praise_checks) == ["T144q-P1-A", "T144q-P1-B"]
    praise_rows = [
        line for line in (praise / "STATUS.md").read_text().splitlines()
        if line.startswith("| [1.4.4q-P1]")
    ]
    assert len(praise_rows) == 1
    praise_done = int("| DONE |" in praise_rows[0])

    for document in [REPO / "README.md", *PLAN.rglob("*.md")]:
        text = document.read_text()
        assert text.count("```") % 2 == 0, f"unclosed fence: {document}"
        for link in re.findall(r"\[[^\]]*\]\(([^)]+)\)", text):
            if link.startswith(("https://", "http://", "mailto:", "#")):
                continue
            target = (document.parent / link.split("#", 1)[0]).resolve()
            assert target.exists(), f"broken link: {document} -> {link}"

    tracked = subprocess.check_output(
        ["git", "ls-files", "-z"], cwd=REPO
    ).decode().strip("\0").split("\0")
    assert not any(path.startswith(".private/") for path in tracked)
    assert not any(path.startswith(("runtime/", "data/", "tmp/", "logs/")) for path in tracked)
    print(
        f"Plan/source check passed: {len(VERSIONS)} versions, {len(all_phases)} phases, "
        f"{len(checks)} checks, {completed} completed; 1.0.1 {patch_done}/6 phases, "
        f"{len(patch_checks)} checks; 1.0.2 {notice_done}/5 phases, {len(notice_checks)} checks; "
        f"1.0.2b {listing_done}/3 phases, {len(listing_checks)} checks; "
        f"1.0.2c {tone_done}/4 phases, {len(tone_checks)} checks; "
        f"1.1.0 {minor_done}/5 phases, {len(minor_checks)} checks; "
        f"1.1.0a {readable_done}/4 phases, {len(readable_checks)} checks; "
        f"1.1.1 {priority_done}/4 phases, {len(priority_checks)} checks; "
        f"1.1.1a {ongoing_done}/4 phases, {len(ongoing_checks)} checks; "
        f"1.1.2 {lively_done}/4 phases, {len(lively_checks)} checks; "
        f"1.1.2a {markdown_done}/5 phases, {len(markdown_checks)} checks; "
        f"1.1.3 {manager_done}/3 phases, {len(manager_checks)} checks; "
        f"1.1.3a {notice_emoji_done}/3 phases, {len(notice_emoji_checks)} checks; "
        f"1.2.0 {fixes_done}/7 phases, {fixes_checks} checks; "
        f"1.3.0 {tone_next_done}/7 phases, {tone_next_checks} checks; "
        f"1.3.1 {tidy_done}/4 phases, {len(tidy_checks)} checks; "
        f"1.3.2 {timed_done}/2 phases, {len(timed_checks)} checks; "
        f"1.3.3 {faster_done}/6 phases, {len(faster_checks)} checks; "
        f"1.3.4 {hidden_done}/2 phases, {len(hidden_checks)} checks; "
        f"1.4.0 {executed_done}/7 phases, {len(executed_checks)} checks; "
        f"1.4.1 {pardoned_done}/2 phases, {len(pardoned_checks)} checks; "
        f"1.4.1b {relogged_done}/2 phases, {len(relogged_checks)} checks; "
        f"1.4.1c {marked_done}/2 phases, {len(marked_checks)} checks; "
        f"1.4.2 {ranked_done}/5 phases, {len(ranked_checks)} checks; "
        f"1.4.2a {voiced_done}/3 phases, {len(voiced_checks)} checks; "
        f"1.4.3 {diet_done}/5 phases, {len(diet_checks)} checks; "
        f"1.4.3a {pinged_done}/2 phases, {len(pinged_checks)} checks; "
        f"1.4.4 {tally_done}/5 phases, {len(tally_checks)} checks; "
        f"1.4.4a {cli_done}/2 phases, {len(cli_checks)} checks; "
        f"1.4.4b {terra_done}/2 phases, {len(terra_checks)} checks; "
        f"1.4.4c {medium_done}/2 phases, {len(medium_checks)} checks; "
        f"1.4.4d {resume_done}/2 phases, {len(resume_checks)} checks; "
        f"1.4.4e {edit_done}/2 phases, {len(edit_checks)} checks; "
        f"1.4.4f {marine_done}/1 phase, {len(marine_checks)} checks; "
        f"1.4.4g {summary_model_done}/1 phase, {len(summary_model_checks)} checks; "
        f"1.4.4h {timeout_done}/1 phase, {len(timeout_checks)} checks; "
        f"1.4.4i {topic_link_done}/1 phase, {len(topic_link_checks)} checks; "
        f"1.4.4j {auto_range_done}/1 phase, {len(auto_range_checks)} checks; "
        f"1.4.4k {nickname_done}/1 phase, {len(nickname_checks)} checks; "
        f"1.4.4l {style_done}/1 phase, {len(style_checks)} checks; "
        f"1.4.4m {recovery_done}/1 phase, {len(recovery_checks)} checks; "
        f"1.4.4n {detailed_style_done}/1 phase, {len(detailed_style_checks)} checks; "
        f"1.4.4o {style_channel_done}/1 phase, {len(style_channel_checks)} checks; "
        f"1.4.4p {style_preview_done}/1 phase, {len(style_preview_checks)} checks; "
        f"1.4.4q {praise_done}/1 phase, {len(praise_checks)} checks"
    )


if __name__ == "__main__":
    main()
