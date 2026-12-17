# SPDX-License-Identifier: AGPL-3.0-or-later
"""CI builds with the BuildKit image that .github/buildkit/Containerfile pins by digest.

Dependabot bumps that file, and every `setup-buildx-action` step reads the pin from it, so the
two can't drift. A step without `driver-opts: image=...`, or with an empty one, makes the action
fall back to the floating `moby/buildkit:buildx-stable-1` from Docker Hub; these tests stop that.
Each step also points BuildKit's Docker Hub pulls, such as the python base image, at the mirror.
"""

import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
STUB = ROOT / ".github" / "buildkit" / "Containerfile"
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.y*ml"))
BUILDX = "docker/setup-buildx-action@"
IMAGE = "image=${{ steps.buildkit.outputs.image }}"
MIRROR = '[registry."docker.io"]\n  mirrors = ["mirror.gcr.io"]\n'


def _jobs() -> list[tuple[str, list[dict[str, Any]]]]:
    jobs = []
    for path in WORKFLOWS:
        workflow = yaml.safe_load(path.read_text())
        for name, job in (workflow.get("jobs") or {}).items():
            jobs.append((f"{path.name}:{name}", job.get("steps") or []))
    return jobs


def test_the_stub_pins_one_buildkit_by_tag_and_digest() -> None:
    froms = [line for line in STUB.read_text().splitlines() if line.startswith("FROM ")]
    assert len(froms) == 1
    assert re.fullmatch(r"FROM moby/buildkit:v\d+\.\d+\.\d+@sha256:[0-9a-f]{64}", froms[0])


def test_every_buildx_step_uses_the_image_read_from_the_stub() -> None:
    found = 0
    for job, steps in _jobs():
        for i, step in enumerate(steps):
            if not str(step.get("uses", "")).startswith(BUILDX):
                continue
            found += 1
            options = step.get("with") or {}
            assert options.get("driver-opts") == IMAGE, job
            assert options.get("buildkitd-config-inline") == MIRROR, job
            readers = [s for s in steps[:i] if s.get("id") == "buildkit"]
            assert len(readers) == 1, f"{job}: one earlier step needs id: buildkit"
            run = readers[0].get("run", "")
            assert ".github/buildkit/Containerfile" in run, job
            assert 'echo "image=mirror.gcr.io/$image" >> "$GITHUB_OUTPUT"' in run, job
    assert found >= 2  # image and publish


def test_no_workflow_names_a_buildkit_image_of_its_own() -> None:
    for path in WORKFLOWS:
        text = path.read_text()
        assert "buildx-stable" not in text, path.name
        for line in text.splitlines():
            if "moby/buildkit" in line:
                assert ".github/buildkit/Containerfile" in line, f"{path.name}: {line.strip()}"
