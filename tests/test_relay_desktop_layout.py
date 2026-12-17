"""Relay Desktop layout: panes scroll inside the window and can be resized."""

from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "pawflow-relay-desktop" / "src"


def test_panes_are_bounded_by_the_viewport_and_scroll():
    css = (SRC / "styles.css").read_text(encoding="utf-8")
    assert "grid-template-rows: minmax(0, 100vh)" in css
    assert ".tree { flex: 1 1 auto; min-height: 0; padding: 10px; overflow: auto; }" in css
    assert ".detail-panel { min-height: 0; overflow: auto;" in css


def test_sidebar_and_logs_have_drag_handles():
    html = (SRC / "index.html").read_text(encoding="utf-8")
    css = (SRC / "styles.css").read_text(encoding="utf-8")
    js = (SRC / "renderer.js").read_text(encoding="utf-8")
    assert 'id="sidebarResizer"' in html and 'id="logsResizer"' in html
    assert "var(--sidebar-width) 5px minmax(0, 1fr)" in css
    assert "5px var(--logs-height)" in css
    # The narrow-window rule keeps the three columns (sidebar, handle, main).
    assert "min(var(--sidebar-width), 230px) 5px minmax(0, 1fr)" in css
    assert "setupResizers();" in js
    assert "relayDesktop.sidebarWidth" in js and "relayDesktop.logsHeight" in js
