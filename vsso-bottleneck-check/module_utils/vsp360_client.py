"""VSP 360 Analytics client. Copied from library/vsp360_metrics.py in vsso-provisioning: carry fixes across."""

from __future__ import absolute_import, division, print_function

__metaclass__ = type

import json
import math
import re
from datetime import datetime, timedelta, timezone

try:
    from urllib.parse import urlencode
except ImportError:
    from urllib import urlencode

from ansible.module_utils.urls import fetch_url

TIME = "%Y%m%d_%H%M%S"
MIN_CHUNK = timedelta(minutes=15)
# The newest few minutes are still being written, so every query ends this long ago.
SETTLE = timedelta(minutes=10)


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
