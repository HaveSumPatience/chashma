"""Settings loaded from chashma/.env. Secrets never leave this module as plain text in logs."""
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

DATA_DIR = Path(os.getenv("CHASHMA_DATA_DIR", ROOT / "data"))
UPLOAD_DIR = DATA_DIR / "uploads"
FRAME_DIR = DATA_DIR / "frames"
DB_PATH = DATA_DIR / "chashma.db"
for d in (DATA_DIR, UPLOAD_DIR, FRAME_DIR):
    d.mkdir(parents=True, exist_ok=True)

STRIPE_SECRET_KEY = os.getenv("STR_TEST_KEY", "")
STRIPE_WEBHOOK_SECRET = os.getenv("STR_WEBHOOK_SECRET", "")
ANTHROPIC_API_KEY = os.getenv("ANT_TEST_KEY", "")

if STRIPE_SECRET_KEY.startswith(("sk_live", "rk_live")):
    raise SystemExit("Refusing to start: a live Stripe key was found. Chashma runs in test mode only.")

# "fake" returns canned AI answers so building and testing costs nothing.
# Set CHASHMA_AI=real in .env (or the shell) to call Claude.
AI_MODE = os.getenv("CHASHMA_AI", "fake").lower()
MODEL = os.getenv("CHASHMA_MODEL", "claude-opus-5-5")

CURRENCY = "inr"
PRICE_PER_MINUTE_INR = int(os.getenv("CHASHMA_PRICE_PER_MINUTE_INR", "20"))
DEFAULT_MONTHLY_BUDGET_INR = int(os.getenv("CHASHMA_MONTHLY_BUDGET_INR", "2000"))
CONTRACT_READ_INR = int(os.getenv("CHASHMA_CONTRACT_READ_INR", "10"))  # flat fee each time Claude reads a contract

# Brand manager login (demo). On Render set both; locally the defaults in .env.example apply.
ON_RENDER = bool(os.getenv("RENDER"))
MANAGER_EMAIL = os.getenv("CHASHMA_MANAGER_EMAIL", "" if ON_RENDER else "manager@chashma.test").strip().lower()
MANAGER_PASSWORD = os.getenv("CHASHMA_MANAGER_PASSWORD", "" if ON_RENDER else "chashma-demo")
MANAGER_NAME = os.getenv("CHASHMA_MANAGER_NAME", "Brand manager")

# One brand, several managers (regions or channels). Extra logins, one line in the environment:
# CHASHMA_MORE_MANAGERS="Priya (India, Instagram), priya@brand.test, pass1; Tom (UK, YouTube), tom@brand.test, pass2"
MANAGERS: dict[str, tuple[str, str]] = {}  # email -> (password, display name)
if MANAGER_EMAIL and MANAGER_PASSWORD:
    MANAGERS[MANAGER_EMAIL] = (MANAGER_PASSWORD, MANAGER_NAME)
for _entry in os.getenv("CHASHMA_MORE_MANAGERS", "").split(";"):
    _parts = [p.strip() for p in _entry.split(",")]
    _at = next((i for i, p in enumerate(_parts) if "@" in p and " " not in p), None)
    if _at is not None and _at + 1 < len(_parts):
        _pw = ",".join(_parts[_at + 1:]).strip()
        if _pw:
            MANAGERS[_parts[_at].lower()] = (_pw, ", ".join(_parts[:_at]) or _parts[_at])

MAX_FRAMES = 20
FRAME_LONG_SIDE = 768
