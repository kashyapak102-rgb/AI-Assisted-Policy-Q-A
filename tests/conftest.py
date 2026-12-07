import os
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_tmp = tempfile.mkdtemp(prefix="policyqa-test-")
os.environ["DATA_DIR"] = _tmp            # isolated database and index for tests
os.environ["LLM_PROVIDER"] = "extractive"  # deterministic, no network
os.environ["AUTO_SEED"] = "true"
os.environ["LOGIN_RATE_LIMIT"] = "1000/minute"
os.environ["RATE_LIMIT"] = "1000/minute"


@pytest.fixture(scope="session")
def client():
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="session")
def tokens(client):
    out = {}
    for u in ("employee", "hr", "auditor", "admin", "manager", "serving", "leavestoday"):
        r = client.post("/auth/login", json={"email": f"{u}@example.com", "password": "Demo@12345"})
        assert r.status_code == 200, r.text
        out[u] = {"Authorization": "Bearer " + r.json()["access_token"]}
    return out
