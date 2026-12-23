import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("secret", [None, "too-short"])
def test_jwt_secret_must_be_configured(secret):
    env = os.environ.copy()
    if secret is None:
        env.pop("JWT_SECRET", None)
    else:
        env["JWT_SECRET"] = secret

    result = subprocess.run(
        [sys.executable, "-c", "import app.config"],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert "JWT_SECRET must be set to at least 32 bytes" in result.stderr
