# SPDX-License-Identifier: AGPL-3.0-or-later
"""The install bundle, as ``scripts/build-bundle.sh`` builds it on every CI run and for a release."""

from __future__ import annotations

import re
import subprocess
import tarfile
from pathlib import Path

from dinnerbell import __version__

ROOT = Path(__file__).parent.parent


def test_the_guide_links_to_the_docs_of_its_own_release(tmp_path: Path) -> None:
    """Regression (#516): INSTALL.md linked to main, whose docs may describe a newer release."""
    subprocess.run(["sh", ROOT / "scripts" / "build-bundle.sh", tmp_path], check=True, capture_output=True)  # noqa: S603, S607
    with tarfile.open(tmp_path / f"dinnerbell-{__version__}.tar.gz") as bundle:
        member = bundle.extractfile("dinnerbell/INSTALL.md")
        assert member is not None
        guide = member.read().decode()
        names = bundle.getnames()
    refs = re.findall(r"github\.com/dsmorgan/dinnerbell/blob/([^/]+)/", guide)
    source = (ROOT / "docs" / "install.md").read_text()
    assert set(refs) == {f"v{__version__}"} and len(refs) == source.count("/blob/main/")
    assert guide.replace(f"/blob/v{__version__}/", "/blob/main/") == source  # nothing else changes
    assert "INSTALL.md" not in names and "dinnerbell-test" not in names  # no leftovers beside the folder
