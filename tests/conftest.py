import os
import tempfile
from pathlib import Path


if "DATABASE_URL" not in os.environ:
    os.environ["DATABASE_URL"] = os.getenv(
        "TOMATO_TEST_DATABASE_URL",
        "sqlite:///"
        + str(Path(tempfile.gettempdir()) / f"tomato-backend-tests-{os.getpid()}.db"),
    )
os.environ.setdefault("ENABLE_EVAL_ACTORS", "true")
os.environ.setdefault("WEBHOOK_SECRET", "whsec_aiopen_r2_test")
os.environ.setdefault("JWT_SECRET", "local-test-secret-not-for-deployment")
