"""1.1 - timestamps normalize to UTC + America/Los_Angeles day buckets."""

from worklog import timeutil


def test_iso_with_offset():
    utc, local, date_local = timeutil.normalize("2026-02-15T19:30:00-08:00")
    assert utc == "2026-02-16T03:30:00+00:00"
    assert local == "2026-02-15T19:30:00-08:00"
    assert date_local == "2026-02-15"


def test_utc_early_morning_rolls_back_a_day_in_LA():
    # 05:00 UTC on Mar 2 is 21:00 PST on Mar 1 -> the day bucket is Mar 1, not Mar 2.
    utc, local, date_local = timeutil.normalize("2026-03-02T05:00:00+00:00")
    assert date_local == "2026-03-01"
    assert local.startswith("2026-03-01T21:00:00")


def test_epoch_input():
    # 1770000000 = 2026-02-02T02:40:00+00:00 -> LA 18:40 PST on Feb 1, date 2026-02-01
    utc, local, date_local = timeutil.normalize(1770000000)
    assert utc.startswith("2026-02-02T02:40:00")
    assert local.startswith("2026-02-01T18:40:00")
    assert date_local == "2026-02-01"


def test_dst_summer_offset_is_minus_seven():
    # July is PDT (-07:00), not PST (-08:00): proves real tz data, not a fixed offset.
    _, local, _ = timeutil.normalize("2026-07-15T12:00:00+00:00")
    assert local == "2026-07-15T05:00:00-07:00"
