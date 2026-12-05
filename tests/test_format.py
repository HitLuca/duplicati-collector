from app.main import _ago
from app.reports import human_size, short_duration


def test_human_size():
    assert human_size("0") == "0 B"
    assert human_size(1536) == "1.5 KB"
    assert human_size("98765432100") == "92.0 GB"
    assert human_size("1.2 GB") == "1.2 GB"
    assert human_size(None) == ""


def test_short_duration_drops_fractional_seconds():
    assert short_duration("00:00:02.6966448") == "00:00:02"
    assert short_duration("1.00:00:00.1234567") == "1.00:00:00"
    assert short_duration("00:12:34") == "00:12:34"
    assert short_duration("") == ""
    assert short_duration(None) == ""


def test_ago_humanizes():
    assert _ago(0) == "just now"
    assert _ago(45) == "45 seconds ago"
    assert _ago(90) == "1 minute, 30 seconds ago"
    assert _ago(3600) == "1 hour ago"
    assert _ago(3 * 86400 + 2 * 3600) == "3 days, 2 hours ago"
