"""Write the Alertmanager webhook token file read by the sandbox Compose secret."""

import os
from pathlib import Path

from dotenv import load_dotenv

from incidentpilot.common.settings import REPO_ROOT

# ============= Constants =============

SECRET_PATH = REPO_ROOT / "data" / "secrets" / "webhook_token"

# ============= Main =============

if __name__ == "__main__":
    load_dotenv()
    token = os.environ.get("WEBHOOK_TOKEN", "")
    if not token:
        raise SystemExit("WEBHOOK_TOKEN is not set in the environment or .env")
    SECRET_PATH.parent.mkdir(parents=True, exist_ok=True)
    SECRET_PATH.write_text(token)
    os.chmod(SECRET_PATH, 0o600)
    for directory in ["data/agent", "data/faults", "data/sandbox-logs"]:
        Path(REPO_ROOT / directory).mkdir(parents=True, exist_ok=True)
    print(f"Wrote {SECRET_PATH.relative_to(REPO_ROOT)}")
