#!/usr/bin/python
"""Read load history from VSP 360 Analytics. Read-only: it logs in and runs queries."""

from __future__ import absolute_import, division, print_function

__metaclass__ = type

DOCUMENTATION = r"""
---
module: vsp360_metrics
short_description: Read parity group, processor and port load from VSP 360 Analytics
description:
  - Queries the VSP 360 Analytics API and reduces the history of each resource to one number.
  - Reports the age of the newest sample per array, because a connected array can still have stopped reporting.
  - Changes nothing.
options:
  url: {description: "VSP 360 address, https only.", type: str, required: true}
  client_id: {description: Service account client ID., type: str, required: true}
  client_secret: {description: Service account client secret., type: str, required: true}
  serials: {description: Serial numbers of the arrays to read., type: list, elements: str, required: true}
  window_days: {description: Days of history to read., type: int, default: 14}
  max_sample_age_minutes: {description: An array with older samples than this is not fresh., type: int, default: 240}
  min_history_hours:
    description:
      - An array with samples in fewer hours of the window than this is not fresh, however recent its newest sample is.
      - Capped at half the window.
    type: int
    default: 24
  statistic: {description: How to reduce a series., type: str, choices: [average, p95, peak], default: p95}
  first_chunk_hours: {description: Query window to try first. It is halved when the server refuses it., type: int, default: 6}
  request_timeout: {description: Seconds to wait for one query., type: int, default: 120}
  validate_certs: {description: Check the server certificate., type: bool, default: true}
  ca_path: {description: CA certificate file., type: path}
"""

EXAMPLES = r"""
- name: Read load history
  vsp360_metrics:
    url: https://vsp360.example.com
    client_id: "{{ vsp360_client_id }}"
    client_secret: "{{ vsp360_client_secret }}"
    serials: ["50001", "50002"]
  register: load
"""

RETURN = r"""
arrays:
  description: Load per array serial number.
  returned: success
  type: dict
"""

import json
import math
import re
from datetime import datetime, timedelta, timezone

try:
    from urllib.parse import urlencode
except ImportError:
    from urllib import urlencode

from ansible.module_utils.basic import AnsibleModule
from ansible.module_utils.urls import fetch_url

TIME = "%Y%m%d_%H%M%S"
MIN_CHUNK = timedelta(minutes=15)
# The newest few minutes are still being written, so every query ends this long ago.
SETTLE = timedelta(minutes=10)
# metric family -> (resource type, metric)
SERIES = {"parity_groups": ("raidPG", "utilization"), "mpbs": ("raidMPB", "utilization"), "ports": ("raidPort", "transferRate")}


class QueryFailed(Exception):
    """A query the server could not finish, such as a window that is too long."""


class Fatal(Exception):
    """A failure that another window will not fix."""


def walk(node):
    """Yield every resource in a response, however deeply it is nested."""
    if isinstance(node, dict):
        if isinstance(node.get("signature"), str) and "#" in node["signature"]:
            yield node
        for value in node.values():
            for item in walk(value):
                yield item
    elif isinstance(node, list):
        for value in node:
            for item in walk(value):
                yield item


def split_signature(signature):
    """'raidPort#50001-CL1-A' -> ('raidPort', '50001', 'CL1-A')"""
    kind, rest = signature.split("#", 1)
    serial, _dash, ident = rest.partition("-")
    return kind, serial.lstrip("0"), ident


def scalar(resource, name):
    value = resource.get(name)
    if isinstance(value, dict):
        value = value.get("data")
    return None if value in (None, "") else str(value)


def parity_group(value):
    """'01-02' and '1-2' both become '1-2'."""
    numbers = re.findall(r"\d+", value or "")
    if len(numbers) < 2:
        return value
    return ("E" if re.search(r"(^|-)E\d", value) else "") + "-".join(str(int(n)) for n in numbers[-2:])


def series(resource):
    """Yield (time, value) for every sample, joining the segments the server splits at midnight."""
    for value in resource.values():
        segments = value if isinstance(value, list) else [value]
        for segment in segments:
            if not isinstance(segment, dict) or not isinstance(segment.get("data"), list) or not segment.get("start"):
                continue
            start = datetime.strptime(segment["start"], TIME).replace(tzinfo=timezone.utc)
            for index, sample in enumerate(segment["data"]):
                if sample is not None:
                    yield start + timedelta(seconds=index * float(segment["interval"])), float(sample)


def reduce_samples(values, statistic):
    if not values:
        return None
    if statistic == "peak":
        return round(max(values), 1)
    if statistic == "average":
        return round(sum(values) / len(values), 1)
    ordered = sorted(values)
    return round(ordered[max(0, int(math.ceil(0.95 * len(ordered))) - 1)], 1)


class Analytics(object):
    def __init__(self, module):
        self.module, self.p = module, module.params
        self.base = self.p["url"].rstrip("/")
        self.token = None
        self.requests = 0

    def _fetch(self, path, data, headers, method="POST"):
        self.requests += 1
        response, info = fetch_url(self.module, self.base + path, data=data, headers=headers, method=method,
                                   timeout=self.p["request_timeout"], ca_path=self.p["ca_path"])
        body = response.read() if response else info.get("body") or b""
        return info["status"], body, info

    def login(self):
        body = urlencode({"grant_type": "client_credentials", "client_id": self.p["client_id"],
                          "client_secret": self.p["client_secret"]})
        status, raw, info = self._fetch("/api/v1/vsp360/auth/token", body,
                                        {"Content-Type": "application/x-www-form-urlencoded"})
        if status != 200:
            raise Fatal("VSP 360 login failed (HTTP %s): %s" % (status, info.get("msg")))
        self.token = json.loads(raw)["access_token"]

    def query(self, mql, start, end):
        body = json.dumps({"query": mql, "startTime": start.strftime(TIME), "endTime": end.strftime(TIME),
                           "utcOffset": "UTC+00:00"})
        path = "/api/v1/analytics/dbapi.do?action=query&dataset=defaultDs&processSync=true"
        for attempt in (1, 2):
            if not self.token:
                self.login()
            status, raw, info = self._fetch(path, body, {"Content-Type": "application/json",
                                                         "Authorization": "Bearer " + self.token})
            if status == 401 and attempt == 1:
                self.token = None
                continue
            break
        if status in (400, 401, 403, 404):
            raise Fatal("Analytics refused the query (HTTP %s): %s" % (status, raw[:300]))
        if status == 206:
            self.abort(info.get("x-requestid"))
        if status != 200:
            raise QueryFailed("HTTP %s: %s" % (status, info.get("msg")))
        try:
            reply = json.loads(raw)
        except ValueError:
            raise QueryFailed("the reply was not JSON")
        if (reply.get("status") or {}).get("hasErrors") or reply.get("error"):
            raise QueryFailed("Analytics reported an error: %s" % reply.get("error"))
        return reply.get("result") or []

    def abort(self, request_id):
        """Free the memory a partial result holds on the server."""
        if request_id:
            path = "/api/v1/analytics/dbapi.do?" + urlencode(
                {"action": "abortRequest", "dataset": "defaultDs", "requestId": request_id})
            self._fetch(path, None, {"Authorization": "Bearer " + self.token}, method="GET")

    def history(self, mql, start, end, chunk):
        """Run one query over a long window, newest part first, in pieces the server accepts.

        Returns (resources, share of the window read, last error).
        """
        found, read, error = [], timedelta(0), None
        failures = 0
        upper = end
        while upper > start:
            lower = max(start, upper - chunk)
            try:
                found.extend(walk(self.query(mql, lower, upper)))
                read += upper - lower
                failures = 0
            except QueryFailed as err:
                error = str(err)
                if chunk > MIN_CHUNK:
                    chunk = max(MIN_CHUNK, chunk / 2)
                    continue
                failures += 1
                if failures >= 4:
                    break
            upper = lower
        return found, read.total_seconds() / (end - start).total_seconds(), error


def collect(api, params, now):
    serials = [str(s).lstrip("0") for s in params["serials"]]
    scope = "raidStorage[=serialNumber rx %s]" % "|".join(re.escape(s) for s in serials)
    end, chunk = now - SETTLE, timedelta(hours=params["first_chunk_hours"])
    start = end - timedelta(days=params["window_days"])
    arrays = {s: {"parity_groups": {}, "mpbs": {}, "ports": {}, "pools": {}, "mainframe_pools": [], "families": {}, "errors": []}
              for s in serials}
    recent = end - timedelta(minutes=10)

    # Configuration: drive types, and which parity groups each pool is built on.
    for item in walk(api.query(scope + "/raidPG[=driveType rx .*][=displayDriveType rx .*]", recent, end)):
        kind, serial, ident = split_signature(item["signature"])
        if kind == "raidPG" and serial in arrays:
            drive = " ".join(sorted({v for v in (scalar(item, "driveType"), scalar(item, "displayDriveType")) if v}))
            arrays[serial]["parity_groups"][parity_group(ident)] = {"drive_type": drive or None, "busy_pct": None, "samples": 0}
    query = scope + "/raidLdev[=volumeAttribute rx POOL][=parentPoolId rx .*][=parityGroup rx .*]"
    for item in walk(api.query(query, recent, end)):
        kind, serial, _ident = split_signature(item["signature"])
        pool, group = scalar(item, "parentPoolId"), scalar(item, "parityGroup")
        # Volumes that fail the filter still come back, as a bare signature.
        if kind != "raidLdev" or serial not in arrays or scalar(item, "volumeAttribute") != "POOL" or not pool or not group:
            continue
        groups = arrays[serial]["pools"].setdefault(str(int(pool)) if pool.isdigit() else pool, [])
        if parity_group(group) not in groups:
            groups.append(parity_group(group))
    for item in walk(api.query(scope + "/raidPool[=poolID rx .*][=emulationType rx .*]", recent, end)):
        kind, serial, ident = split_signature(item["signature"])
        if kind == "raidPool" and serial in arrays and ident and (scalar(item, "emulationType") or "").startswith("33"):
            arrays[serial]["mainframe_pools"].append(ident)

    # Load history.
    for family, (kind_wanted, metric) in SERIES.items():
        found, share, error = api.history("%s/%s[=name rx .*][@%s rx b .*]" % (scope, kind_wanted, metric), start, end, chunk)
        samples = {}
        for item in found:
            kind, serial, ident = split_signature(item["signature"])
            if kind != kind_wanted or serial not in arrays or not ident:
                continue
            key = parity_group(ident) if family == "parity_groups" else ident
            bucket = samples.setdefault((serial, key), {})
            for when, value in series(item):
                bucket[when] = value
        field = "kib_s" if family == "ports" else "busy_pct"
        for serial, data in arrays.items():
            newest, hours = None, set()
            for (owner, key), bucket in samples.items():
                if owner != serial or not bucket:
                    continue
                entry = data[family].setdefault(key, {})
                entry.update({field: reduce_samples(list(bucket.values()), params["statistic"]), "samples": len(bucket)})
                newest = max(bucket) if newest is None else max(newest, max(bucket))
                hours.update(int(max(0, (end - when).total_seconds() - 1) // 3600) for when in bucket if start <= when <= end)
            data["families"][family] = {"latest": newest, "coverage_pct": round(100 * share, 1), "hours": len(hours)}
            if error:
                data["errors"].append("%s: %s" % (family, error))

    for data in arrays.values():
        families = data.pop("families")
        latest = [f["latest"] for f in families.values()]
        data["coverage_pct"] = min(f["coverage_pct"] for f in families.values())
        known = [t for t in latest if t is not None]
        data["latest_sample"] = max(known).strftime("%Y-%m-%dT%H:%M:%SZ") if known else None
        # Fresh means every kind of metric is current, so the oldest one decides.
        oldest = None if None in latest else min(latest)
        data["age_minutes"] = None if oldest is None else int((now - oldest).total_seconds() // 60)
        # After an outage the newest sample is current but the window is mostly empty, so count hours with samples too.
        window_hours = 24 * params["window_days"]
        data["history_hours"] = min(f["hours"] for f in families.values())
        data["history_pct"] = min(100.0, round(100.0 * data["history_hours"] / window_hours, 1))
        needed = min(params["min_history_hours"], window_hours // 2)
        data["not_fresh_reason"] = None
        if data["age_minutes"] is None or data["age_minutes"] > params["max_sample_age_minutes"]:
            data["not_fresh_reason"] = "load data is stale (newest sample: %s)" % (data["latest_sample"] or "none in the window")
        elif data["history_hours"] < needed:
            data["not_fresh_reason"] = "too little load history (hours with samples: %d, needed: %d)" % (data["history_hours"], needed)
        data["fresh"] = data["not_fresh_reason"] is None
    return arrays


def main():
    module = AnsibleModule(
        argument_spec=dict(
            url=dict(type="str", required=True),
            client_id=dict(type="str", required=True),
            client_secret=dict(type="str", required=True, no_log=True),
            serials=dict(type="list", elements="str", required=True),
            window_days=dict(type="int", default=14),
            max_sample_age_minutes=dict(type="int", default=240),
            min_history_hours=dict(type="int", default=24),
            statistic=dict(type="str", choices=["average", "p95", "peak"], default="p95"),
            first_chunk_hours=dict(type="int", default=6),
            request_timeout=dict(type="int", default=120),
            validate_certs=dict(type="bool", default=True),
            ca_path=dict(type="path"),
        ),
        supports_check_mode=True,
    )
    params = module.params
    if not params["url"].startswith("https://"):
        module.fail_json(msg="url must start with https://, because the client secret is sent to it")
    if not 1 <= params["window_days"] <= 90:
        module.fail_json(msg="window_days must be from 1 to 90")
    if params["first_chunk_hours"] < 1:
        module.fail_json(msg="first_chunk_hours must be at least 1")
    api = Analytics(module)
    try:
        arrays = collect(api, params, datetime.now(timezone.utc).replace(microsecond=0))
    except (Fatal, QueryFailed) as err:
        module.fail_json(msg="Could not read VSP 360 Analytics. %s" % err)
    module.exit_json(changed=False, arrays=arrays, requests=api.requests)


if __name__ == "__main__":
    main()
