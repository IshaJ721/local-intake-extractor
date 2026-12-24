"""Runtime configuration. Everything is local; non-loopback endpoints are refused."""
import os
from pathlib import Path
from urllib.parse import urlparse

BASE_DIR = Path(__file__).resolve().parent.parent

HOST = "127.0.0.1"
PORT = int(os.environ.get("INTAKE_PORT", "8765"))

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3.1:8b")
OLLAMA_TIMEOUT_S = float(os.environ.get("OLLAMA_TIMEOUT_S", "300"))
OLLAMA_NUM_CTX = int(os.environ.get("OLLAMA_NUM_CTX", "16384"))

# Reviewed records live in a local SQLite DB (protect with full-disk encryption).
DATA_DIR = Path(os.environ.get("INTAKE_DATA_DIR", BASE_DIR / "data")).resolve()
DB_PATH = DATA_DIR / "records.sqlite3"
AUDIT_LOG = Path(os.environ.get("INTAKE_AUDIT_LOG", BASE_DIR / "audit.log")).resolve()

MAX_UPLOAD_BYTES = 15 * 1024 * 1024
MAX_PAGES = 20
SESSION_TTL_S = int(os.environ.get("INTAKE_SESSION_TTL_S", "900"))  # 15 min idle timeout

_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def assert_loopback(url: str) -> None:
    host = urlparse(url).hostname
    if host not in _LOOPBACK:
        raise RuntimeError(f"Refusing non-loopback endpoint: {url}")


assert_loopback(OLLAMA_URL)
