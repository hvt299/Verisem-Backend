"""P3-1c, SEC-16: rich text keeps only the CSS the editor produces.

Before the fix any `style` on p/h2/h3/h4/li was stored as is, so a job description or
company profile could carry `position:fixed` overlays or `background:url(...)` beacons
onto the public job page.
"""
from app.core.html_sanitizer import sanitize_rich_html


def test_editor_alignment_and_indent_are_kept():
    out = sanitize_rich_html('<p style="text-align:center">a</p><p style="margin-left:40px">b</p>')
    assert 'text-align:center' in out
    assert 'margin-left:40px' in out


def test_overlay_and_remote_background_are_dropped():
    out = sanitize_rich_html(
        '<p style="position:fixed;top:0;left:0;width:100%;height:100%;z-index:9999;'
        'background:url(https://evil.example/track.png);text-align:right">x</p>')
    assert "position" not in out
    assert "evil.example" not in out
    assert "z-index" not in out
    assert "text-align:right" in out


def test_script_and_event_handlers_still_removed():
    out = sanitize_rich_html('<p onclick="x()">a</p><script>x()</script><img src=x onerror=y()>')
    assert "onclick" not in out and "<script" not in out and "<img" not in out
