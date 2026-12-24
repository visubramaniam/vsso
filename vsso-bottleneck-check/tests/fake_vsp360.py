"""A stand-in for VSP 360 Analytics that answers this project's queries. Nothing here reaches a real system."""
import re
from datetime import datetime, timedelta, timezone

TIME = "%Y%m%d_%H%M%S"


def text(value):
    return {"type": "scalar", "name": "", "unit": "", "data": str(value)}


class FakeAnalytics:
    """Volume 50 on 50001 is the one that tests make slow. `slow(minutes_ago)` says when."""

    def __init__(self, now, slow=lambda ago: False, busy=None, age=0, upper=None, refuse_over=None, broken=None, gap=lambda ago: False):
        self.now, self.slow, self.busy, self.age, self.upper = now, slow, busy or {}, age, upper
        self.refuse_over, self.broken, self.gap, self.queries = refuse_over, broken, gap, []

    def series(self, start, end, step, value):
        first = datetime.fromtimestamp(-(-start.timestamp() // step) * step, timezone.utc)
        data, at = [], first
        while at <= min(end, self.now - timedelta(minutes=self.age)):
            data.append(value((self.now - at).total_seconds() / 60))
            at += timedelta(seconds=step)
        return [{"type": "timeseries", "interval": step, "start": first.strftime(TIME), "data": data}] if data else []

    def answer(self, mql, start, end):
        """Return the result list, or None for a query the server refuses."""
        self.queries.append(mql)
        if (self.refuse_over and end - start > self.refuse_over) or (self.broken and self.broken in mql):
            return None
        if mql.startswith("raidPair"):
            return [{"signature": "raidPair#50001-00^00^78-50001-3", "pVol": text("00:00:78"), "pSerial": text("50001"), "sSerial": text("50001")}]
        if "/raidPort[=name rx .*]" in mql and mql.startswith("raidLdev"):
            return [{"signature": "raidLdev#50001-00^00^50", "related": [{"signature": "raidPort#50001-CL1-B"}]}]
        if mql.startswith("raidLdev"):
            return [self.volume("50001-00:00:50", start, end)]
        out = []
        for serial in ("50001", "50002"):
            if serial not in mql:
                continue
            if "=ldevNaming" in mql:
                rows = [self.settings("50001-00:00:50", "ESXi|store", None, None), self.settings("50001-00:00:78", "datastore-1", None, None),
                        self.settings("50002-00:00:78", "datastore-1", "50001", "00:00:78")]
                rows = [r for r in rows if serial in r["signature"]] + [
                    {"signature": "raidLdev#%s-00^FF^00" % serial, "volumeAttribute": text("POOL")}]
            elif "=parentPoolId" in mql:
                rows = [{"signature": "raidLdev#%s-00^FF^00" % serial, "volumeAttribute": text("POOL"), "parentPoolId": text(0),
                         "parityGroup": text("01-02")}, {"signature": "raidLdev#%s-00^00^50" % serial}]
            elif "raidLdev[@" in mql:
                rows = [self.volume(n, start, end) for n in ("50001-00:00:50", "50001-00:00:78", "50002-00:00:78") if n.startswith(serial)]
            else:
                kind = re.search(r"/(raid\w+)", mql).group(1)
                metric = "writePendingRate" if kind == "raidClpr" else "utilization"
                names = {"raidMPB": ["MPU-010", "MPU-020"], "raidPG": ["1-2"], "raidClpr": ["0"], "raidPort": ["CL1-B"]}[kind]
                rows = [{"signature": "%s#%s-%s" % (kind, serial, n), metric: self.series(
                    start, end, 60, lambda _ago, n=n: self.busy.get(n, 5))} for n in names]
            out.append({"signature": "raidStorage#" + serial, "serialNumber": text(serial), "related": rows})
        return out

    def settings(self, name, label, virtual, ident):
        item = {"signature": "raidLdev#" + name.replace(":", "^"), "ldevNaming": text(label), "mpb": text("MPU-010"),
                "associatedPoolId": text(0), "volumeAttribute": text("V-VOL")}
        if virtual:
            item.update(virtualSerialNumber=text(virtual), virtualLdevNumber=text(ident))
        if self.upper and name.endswith("50"):
            item["upperIOPS"] = text(self.upper)
        return item

    def volume(self, name, start, end):
        target = name == "50001-00:00:50"
        def pick(slow, normal):
            return lambda ago: None if target and self.gap(ago) else slow if target and self.slow(ago) else normal
        return {"signature": "raidLdev#" + name.replace(":", "^"),
                "responseTime": self.series(start, end, 300, pick(8.0, 0.2)), "totalIOPS": self.series(start, end, 300, pick(5000, 50))}
