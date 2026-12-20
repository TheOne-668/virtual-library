from pathlib import Path
def test_pool_guard():
    t=Path("backend/app/db/session.py").read_text()
    assert "\"pool_size\": 20" in t and "\"max_overflow\": 20" in t
    assert "pool_timeout" in t and "statement_timeout=60000" in t
    assert "idle_in_transaction_session_timeout=60000" in t
