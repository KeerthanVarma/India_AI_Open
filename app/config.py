import os


DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./tomato.db")
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = "postgresql+psycopg://" + DATABASE_URL.removeprefix("postgres://")
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = "postgresql+psycopg://" + DATABASE_URL.removeprefix("postgresql://")
JWT_SECRET = os.getenv("JWT_SECRET", "")
if len(JWT_SECRET.encode("utf-8")) < 32:
    raise RuntimeError("JWT_SECRET must be set to at least 32 bytes")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")
if len(WEBHOOK_SECRET.encode("utf-8")) < 16:
    raise RuntimeError("WEBHOOK_SECRET must be set to at least 16 bytes")
ADMIN_BOOTSTRAP_TOKEN = os.getenv("ADMIN_BOOTSTRAP_TOKEN", "")
ENABLE_EVAL_ACTORS = os.getenv("ENABLE_EVAL_ACTORS", "false").lower() in {
    "1",
    "true",
    "yes",
}
DISPATCH_RADIUS_KM = float(os.getenv("DISPATCH_RADIUS_KM", "5"))
OFFER_TTL_SECONDS = 30
RIDER_OFFLINE_SECONDS = 60
