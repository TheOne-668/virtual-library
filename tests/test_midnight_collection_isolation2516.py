from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "backend/app/emby_server/router.py"


def test_midnight_collection_name_and_mode_gate():
    s = SRC.read_text(encoding="utf-8")
    assert "def _is_midnight_collection_name" in s
    assert '("午夜" in nm) or ("情欲" in nm)' in s
    assert "def _collection_mode_allows" in s
    assert 'if mm == "living_room":\n        return not is_midnight' in s
    assert 'if mm == "midnight_only":\n        return is_midnight' in s
    assert "_collection_mode_allows(is_midnight_col, session)" in s
