from app.main import _ago, _short_duration


def test_short_duration_drops_fractional_seconds():
    assert _short_duration("00:00:02.6966448") == "00:00:02"
    assert _short_duration("1.00:00:00.1234567") == "1.00:00:00"
    assert _short_duration("00:12:34") == "00:12:34"
    assert _short_duration("") == ""
    assert _short_duration(None) == ""


def test_ago_humanizes():
    assert _ago(0) == "just now"
    assert _ago(45) == "45 seconds ago"
    assert _ago(90) == "1 minute, 30 seconds ago"
    assert _ago(3600) == "1 hour ago"
    assert _ago(3 * 86400 + 2 * 3600) == "3 days, 2 hours ago"
