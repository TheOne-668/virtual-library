"""v2.3.79 Web 三档与播放器模式双向同步。"""
import pathlib
HTML = pathlib.Path("backend/app/static/index.html").read_text()

def test_mapping():
    assert "VIEW_TO_PLAYER_MODE={normal:'living_room',all:'normal',midnight:'midnight_only'}" in HTML
    assert "PLAYER_TO_VIEW_MODE={living_room:'normal',normal:'all',midnight_only:'midnight'}" in HTML

def test_web_to_player():
    assert "await syncPlayerModeFromView()" in HTML
    assert "midnight_mode:pm,adult_mode:adult" in HTML

def test_player_to_web_no_loop():
    assert "await setViewMode(targetView,{syncPlayer:false})" in HTML

def test_boot_reconcile():
    assert "_restoredRoute" in HTML
    assert "VIEW_TO_PLAYER_MODE[state.viewMode]" in HTML

if __name__ == "__main__":
    test_mapping(); test_web_to_player(); test_player_to_web_no_loop(); test_boot_reconcile(); print("ok")
