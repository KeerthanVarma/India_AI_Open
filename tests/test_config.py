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


@pytest.mark.parametrize("secret", [None, "too-short"])
def test_webhook_secret_must_be_configured(secret):
    env = os.environ.copy()
    env["JWT_SECRET"] = "local-test-secret-not-for-deployment"
    if secret is None:
        env.pop("WEBHOOK_SECRET", None)
    else:
        env["WEBHOOK_SECRET"] = secret

    result = subprocess.run(
        [sys.executable, "-c", "import app.config"],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert "WEBHOOK_SECRET must be set to at least 16 bytes" in result.stderr


@pytest.mark.parametrize(
    ("database_url", "expected_url"),
    [
        (
            "postgres://tomato:secret@db.example.com/tomato",
            "postgresql+psycopg://tomato:secret@db.example.com/tomato",
        ),
        (
            "postgresql://tomato:secret@db.example.com/tomato",
            "postgresql+psycopg://tomato:secret@db.example.com/tomato",
        ),
    ],
)
def test_postgres_urls_use_the_installed_psycopg_driver(database_url, expected_url):
    env = os.environ.copy()
    env["JWT_SECRET"] = "local-test-secret-not-for-deployment"
    env["DATABASE_URL"] = database_url

    result = subprocess.run(
        [sys.executable, "-c", "from app.config import DATABASE_URL; print(DATABASE_URL)"],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.strip() == expected_url
