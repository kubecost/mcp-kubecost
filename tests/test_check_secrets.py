"""The SHA-256 rule of the check-secrets hook and its two exceptions."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).parents[1] / "scripts" / "pre_commit_hooks" / "check_secrets.py"
_SPEC = importlib.util.spec_from_file_location("check_secrets", _SCRIPT)
assert _SPEC and _SPEC.loader
check_secrets = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(check_secrets)

# Assembled here so that this file holds no 64-character hex string of its own.
HEX = "0123456789abcdef" * 4


@pytest.mark.parametrize(
    ("line", "flagged"),
    [
        (HEX, True),
        (f"SIGNING_VALUE={HEX}", True),
        (f"SHA256={HEX}", True),
        (f"YQ_SHA256: {HEX}", True),
        (f"YQ_SHA256={HEX}", False),
        (f"FROM example/image:1@sha256:{HEX}", False),
    ],
)
def test_sha256_rule(tmp_path: Path, line: str, flagged: bool) -> None:
    path = tmp_path / "sample.txt"
    path.write_text(line + "\n")

    assert bool(check_secrets.check_file(str(path))) is flagged
