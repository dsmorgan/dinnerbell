# SPDX-License-Identifier: AGPL-3.0-or-later
"""CI builds with the BuildKit image that .github/buildkit/Containerfile pins by digest.

Dependabot bumps that file, and each `setup-buildx-action` step in ci.yml reads the pin from
it, so the two can't drift and no step falls back to the floating `buildx-stable-1` tag.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STUB = ROOT / ".github" / "buildkit" / "Containerfile"
CI = ROOT / ".github" / "workflows" / "ci.yml"


def test_the_stub_pins_one_buildkit_by_tag_and_digest() -> None:
    froms = [line for line in STUB.read_text().splitlines() if line.startswith("FROM ")]
    assert len(froms) == 1
    assert re.fullmatch(r"FROM moby/buildkit:v\d+\.\d+\.\d+@sha256:[0-9a-f]{64}", froms[0])


def test_every_buildx_step_uses_the_image_read_from_the_stub() -> None:
    workflow = CI.read_text()
    steps = workflow.split("      - ")
    buildx = [i for i, step in enumerate(steps) if step.startswith("uses: docker/setup-buildx-action@")]
    assert buildx
    for i in buildx:
        assert "driver-opts: image=${{ steps.buildkit.outputs.image }}" in steps[i]
        assert steps[i - 1].startswith("name: Read the BuildKit image from .github/buildkit/Containerfile")
        assert 'echo "image=mirror.gcr.io/$image"' in steps[i - 1]


def test_no_step_names_a_buildkit_image_of_its_own() -> None:
    workflow = CI.read_text()
    assert "buildx-stable" not in workflow
    for line in workflow.splitlines():
        if "moby/buildkit" in line:
            assert ".github/buildkit/Containerfile" in line, line
