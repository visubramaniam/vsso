"""How the metrics module reads and reduces Analytics replies."""
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "library"))
import vsp360_metrics as m  # noqa: E402

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)


class Api(m.Analytics):
    """Refuses windows over `limit`, and everything inside `hole`."""

    def __init__(self, limit=timedelta(hours=1), hole=None):
        self.limit, self.hole, self.windows = limit, hole, []

    def query(self, mql, start, end):
        self.windows.append((start, end))
        if end - start > self.limit or (self.hole and start < self.hole[1] and end > self.hole[0]):
            raise m.QueryFailed("HTTP 500")
        return [{"signature": "raidPG#1-1-1", "x": [{"start": start.strftime(m.TIME), "interval": 300, "data": [1]}]}]


@pytest.mark.parametrize("value", ["01-02", "1-2"])
def test_parity_group(value):
    assert m.parity_group(value) == "1-2"


def test_external_parity_group_stays_separate():
    assert m.parity_group("E1-2") == "E1-2"


def test_segments_are_joined_and_gaps_skipped():
    item = {"signature": "a#1-1", "Display": [
        {"start": "20261221_235500", "interval": 300, "data": [1]}, {"start": "20261222_000000", "interval": 300, "data": [2, None, 3]}]}
    got = list(m.series(item))
    assert [v for _t, v in got] == [1, 2, 3] and got[-1][0] == datetime(2026, 12, 22, 0, 10, tzinfo=timezone.utc)


def test_statistics():
    values = list(range(1, 101))
    assert [m.reduce_samples(values, s) for s in ("average", "p95", "peak")] == [50.5, 95, 100]
    assert m.reduce_samples([], "p95") is None and m.reduce_samples([0], "p95") == 0


def test_window_shrinks_and_covers_everything():
    api = Api()
    found, share, _error = api.history("q", NOW - timedelta(days=1), NOW, timedelta(hours=6))
    good = [w for w in api.windows if w[1] - w[0] <= api.limit]
    assert share == 1 and len(found) == len(good)
    assert sum((b - a for a, b in good), timedelta(0)) == timedelta(days=1)


def test_a_hole_lowers_coverage_but_does_not_stop():
    hole = (NOW - timedelta(hours=5), NOW - timedelta(hours=4, minutes=30))
    _found, share, error = Api(hole=hole).history("q", NOW - timedelta(days=1), NOW, timedelta(hours=1))
    assert 0.9 < share < 1 and error


def test_gives_up_when_the_server_is_down():
    api = Api(limit=timedelta(0))
    found, share, _error = api.history("q", NOW - timedelta(days=14), NOW, timedelta(hours=6))
    assert share == 0 and not found and len(api.windows) < 20


def test_one_silent_metric_makes_the_array_stale():
    class Partial(object):
        requests = 0

        def query(self, mql, start, end):
            return []

        def history(self, mql, start, end, chunk):
            if "raidPort" in mql:
                return [], 1.0, None
            kind = "raidPG" if "raidPG" in mql else "raidMPB"
            at = (end - timedelta(minutes=10)).strftime(m.TIME)
            return [{"signature": kind + "#50001-1-1", "x": [{"start": at, "interval": 60, "data": [5]}]}], 1.0, None

    params = {"serials": ["50001"], "window_days": 1, "first_chunk_hours": 1, "statistic": "p95", "max_sample_age_minutes": 240,
              "min_history_hours": 0}
    array = m.collect(Partial(), params, NOW)["50001"]
    assert array["fresh"] is False and array["latest_sample"]


@pytest.mark.parametrize("days, hours, fresh, busy", [(14, 1, False, 9), (14, 30, True, 9), (1, 13, True, 9), (1, 11, False, 9)])
def test_recent_samples_after_an_outage_are_not_enough(days, hours, fresh, busy):
    """Collection resumed `hours` ago, and nulls inside the series are never read as zero."""
    class Resumed(object):
        def query(self, mql, start, end):
            return []

        def history(self, mql, start, end, chunk):
            kind = mql.split("/")[1].split("[")[0]
            data = [9, None, 9] * (20 * hours)
            at = (end - timedelta(hours=hours)).strftime(m.TIME)
            return [{"signature": kind + "#800003-1-1", "x": [{"start": at, "interval": 60, "data": data}]}], 1.0, None

    params = {"serials": ["800003"], "window_days": days, "first_chunk_hours": 1, "statistic": "average",
              "max_sample_age_minutes": 240, "min_history_hours": 24}
    array = m.collect(Resumed(), params, NOW)["800003"]
    assert array["fresh"] is fresh and array["history_hours"] == hours and array["mpbs"]["1-1"]["busy_pct"] == busy
    assert fresh or "too little load history" in array["not_fresh_reason"]


SAMPLES = os.path.join(os.path.dirname(__file__), "..", "samples")


@pytest.mark.skipif(not os.path.isdir(SAMPLES), reason="no samples")
def test_real_replies():
    """Replies captured from VSP 360, trimmed, with example identifiers."""
    class Recorded(object):
        def query(self, mql, start, end):
            kind = mql.split("/")[1].split("[")[0]
            with open(os.path.join(SAMPLES, kind + ".json")) as f:
                return json.load(f)["result"]

        def history(self, mql, start, end, chunk):
            return list(m.walk(self.query(mql, start, end))), 1.0, None

    params = {"serials": ["50001", "50002", "800003"], "window_days": 1, "first_chunk_hours": 1, "statistic": "p95",
              "max_sample_age_minutes": 240, "min_history_hours": 0}
    got = m.collect(Recorded(), params, datetime(2026, 12, 22, 17, 0, tzinfo=timezone.utc))
    dc1, dc2, b28 = got["50001"], got["50002"], got["800003"]
    assert dc2["pools"] == {"0": ["1-1"], "1": ["1-2"]} and dc2["mainframe_pools"] == ["1"]
    assert dc2["parity_groups"]["1-1"]["drive_type"] == "SSD NVMe" and dc2["parity_groups"]["1-1"]["busy_pct"] == 0
    assert dc2["mpbs"]["MPU-110"]["busy_pct"] == 22 and dc1["mpbs"]["MPU-010"]["busy_pct"] == 5
    assert dc2["ports"]["CL1-B"]["kib_s"] == 685 and "CL8-A" not in dc2["ports"]  # FICON port, no metric
    assert dc1["fresh"] and dc2["fresh"] and not b28["fresh"] and b28["latest_sample"] is None
