#!/usr/bin/python
"""Report volumes that are slow now and were slow over the last 24 hours. Read-only: it logs in and runs queries."""

from __future__ import absolute_import, division, print_function

__metaclass__ = type

DOCUMENTATION = r"""
---
module: ldev_check
short_description: Find slow volumes in VSP 360 Analytics and what was busy at the time
description:
  - Reads response time and IOPS of every volume for the last 24 hours. A volume is reported when its last hour is slow.
  - It is confirmed when enough earlier hours were slow too. Otherwise it is on watch.
  - Missing or old data is reported as unknown.
  - Changes nothing.
options:
  url: {description: "VSP 360 address, https only.", type: str, required: true}
  client_id: {description: Service account client ID., type: str, required: true}
  client_secret: {description: Service account client secret., type: str, required: true}
  serials: {description: Serial numbers of the arrays to check., type: list, elements: str, required: true}
  limits: {description: Limits that replace the defaults. See LIMITS in this file., type: dict, default: {}}
  first_chunk_hours: {description: Query window to try first. It is halved when the server refuses it., type: int, default: 25}
  request_timeout: {description: Seconds to wait for one query., type: int, default: 120}
  validate_certs: {description: Check the server certificate., type: bool, default: true}
  ca_path: {description: CA certificate file., type: path}
"""

EXAMPLES = r"""
- name: Check volumes
  ldev_check:
    url: https://vsp360.example.com
    client_id: "{{ client_id }}"
    client_secret: "{{ client_secret }}"
    serials: ["50001", "50002"]
    limits: {response_ms: 5}
"""

RETURN = r"""
arrays: {description: "Per serial, whether data was current and how many volumes got each verdict.", returned: success, type: dict}
volumes: {description: "Volumes that are confirmed, on watch, or slow with too little history.", returned: success, type: list}
complete: {description: False when an array had no current data or a query failed., returned: success, type: bool}
report: {description: The same as Markdown., returned: success, type: str}
"""

import re
from datetime import datetime, timedelta, timezone

from ansible.module_utils.basic import AnsibleModule
from ansible.module_utils.ldev_rules import STEP, find_cause, judge, obstacles, percentile95, slow_samples
from ansible.module_utils.vsp360_client import (
    SETTLE, TIME, Analytics, Fatal, QueryFailed, parity_group, scalar, split_signature, walk)

LIMITS = {
    "response_ms": 3.0, "min_iops": 10.0, "slow_samples_per_hour": 6, "min_samples_per_hour": 10,
    "slow_hours": 3, "min_known_hours": 19, "max_sample_age_minutes": 45, "baseline_days": 14,
    "mpb_pct": 60.0, "parity_group_pct": 50.0, "write_pending_pct": 30.0, "port_pct": 40.0,
}
WHOLE = {"slow_samples_per_hour": (1, 12), "min_samples_per_hour": (1, 12), "slow_hours": (1, 23), "min_known_hours": (1, 23),
         "max_sample_age_minutes": (15, 1440), "baseline_days": (1, 30)}


def read_limits(given):
    unknown = sorted(set(given) - set(LIMITS))
    if unknown:
        raise ValueError("unknown limits: " + ", ".join(unknown))
    limits = dict(LIMITS)
    for name, value in given.items():
        try:
            limits[name] = int(value) if name in WHOLE else float(value)
        except (TypeError, ValueError):
            raise ValueError("%s must be a number, not %r" % (name, value))
    for name, value in limits.items():
        low, high = WHOLE.get(name, (0, float("inf")))
        if not low <= value <= high or (name not in WHOLE and value <= 0):
            raise ValueError("%s is out of range: %s" % (name, value))
    if limits["slow_samples_per_hour"] > limits["min_samples_per_hour"]:
        raise ValueError("slow_samples_per_hour cannot be above min_samples_per_hour")
    if limits["slow_hours"] > limits["min_known_hours"]:
        raise ValueError("slow_hours cannot be above min_known_hours")
    return limits


def add_samples(target, resource, metric):
    for segment in resource.get(metric) or []:
        start = datetime.strptime(segment["start"], TIME).replace(tzinfo=timezone.utc)
        for index, value in enumerate(segment["data"]):
            if value is not None:
                target[start + timedelta(seconds=index * float(segment["interval"]))] = float(value)


def volume_name(signature):
    _kind, serial, ident = split_signature(signature)
    return "%s-%s" % (serial, ident.replace("^", ":"))


class Check(object):
    def __init__(self, api, serials, limits, now, chunk):
        self.api, self.limits, self.now, self.chunk = api, limits, now, chunk
        self.serials = [str(s).lstrip("0") for s in serials]
        self.scope = "raidStorage[=serialNumber rx %s]" % "|".join(re.escape(s) for s in self.serials)
        self.end = now - SETTLE
        self.problems = []

    def read(self, mql, start, end, what):
        found, share, error = self.api.history(mql, start, end, min(self.chunk, end - start))
        if share < 0.999:
            self.problems.append("%s: read %d%% of the period. %s" % (what, round(100 * share), error or ""))
        return found

    def resources(self, kind, mql, start, what):
        """Yield (serial, resource) for one resource type on the wanted arrays."""
        for item in self.read(mql, start, self.end, what):
            found, serial, _ident = split_signature(item["signature"])
            if found == kind and serial in self.serials:
                yield serial, item

    def volumes(self):
        """Every volume except pool volumes, with its settings and 24 hours of samples."""
        volumes, pool_volumes = {}, set()
        attributes = ("ldevNaming", "mpb", "associatedPoolId", "volumeAttribute", "virtualSerialNumber", "virtualLdevNumber",
                      "upperIOPS")
        query = self.scope + "/raidLdev" + "".join("[=%s rx .*]" % a for a in attributes)
        for _serial, item in self.resources("raidLdev", query, self.end - timedelta(minutes=10), "volume settings"):
            name = volume_name(item["signature"])
            if scalar(item, "volumeAttribute") == "POOL":
                pool_volumes.add(name)
                continue
            virtual, upper = scalar(item, "virtualSerialNumber"), scalar(item, "upperIOPS")
            volumes[name] = {
                "label": scalar(item, "ldevNaming"), "mpb": scalar(item, "mpb"), "pool": scalar(item, "associatedPoolId"),
                "virtual_serial": virtual.lstrip("0") if virtual else None, "virtual_id": scalar(item, "virtualLdevNumber"),
                "upper_iops": float(upper) if upper and re.match(r"^\d+(\.\d+)?$", upper) else None,
                "ports": [], "response": {}, "iops": {}}
        query = self.scope + "/raidLdev[@responseTime rx b .*][@totalIOPS rx b .*]"
        for _serial, item in self.resources("raidLdev", query, self.end - timedelta(hours=24, minutes=5), "volume history"):
            name = volume_name(item["signature"])
            if name in pool_volumes:
                continue
            volume = volumes.setdefault(name, {"ports": [], "response": {}, "iops": {}})
            add_samples(volume["response"], item, "responseTime")
            add_samples(volume["iops"], item, "totalIOPS")
        return volumes

    def load(self, start):
        """What could be busy: processors, parity groups, cache and ports."""
        arrays = {s: {"mpbs": {}, "parity_groups": {}, "pools": {}, "ports": {}, "cache": {}} for s in self.serials}
        for kind, metric, family in (("raidMPB", "utilization", "mpbs"), ("raidPG", "utilization", "parity_groups"),
                                     ("raidClpr", "writePendingRate", "cache"), ("raidPort", "utilization", "ports")):
            query = "%s/%s[=name rx .*][@%s rx b .*]" % (self.scope, kind, metric)
            for serial, item in self.resources(kind, query, start, "%s load" % kind):
                ident = split_signature(item["signature"])[2]
                add_samples(arrays[serial][family].setdefault(parity_group(ident) if kind == "raidPG" else ident, {}), item, metric)
        query = self.scope + "/raidLdev[=volumeAttribute rx POOL][=parentPoolId rx .*][=parityGroup rx .*]"
        for serial, item in self.resources("raidLdev", query, self.end - timedelta(minutes=10), "pool layout"):
            pool, group = scalar(item, "parentPoolId"), parity_group(scalar(item, "parityGroup"))
            if scalar(item, "volumeAttribute") == "POOL" and pool and group:
                groups = arrays[serial]["pools"].setdefault(pool, [])
                if group not in groups:
                    groups.append(group)
        return arrays

    def details(self, volumes, names):
        """Ports, copy pairs and usual response time, for the slow volumes only."""
        pairs, usual = [], {}
        recent = self.end - timedelta(minutes=10)
        start = self.end - timedelta(hours=24)
        for at in range(0, len(names), 25):
            some = names[at:at + 25]
            exact = "^(%s)$" % "|".join(some)
            for item in self.read("raidLdev[=name rx %s]/raidPort[=name rx .*]" % exact, recent, self.end, "volume ports"):
                if item["signature"].startswith("raidLdev#") and volume_name(item["signature"]) in some:
                    volumes[volume_name(item["signature"])]["ports"] = sorted(
                        {split_signature(r["signature"])[2] for r in walk(item.get("related") or [])})
            for side in ("pVol", "sVol"):
                query = "raidPair[=%s rx ^(%s)$]&[=pVol rx .*][=sVol rx .*][=pSerial rx .*][=sSerial rx .*]" % (
                    side, "|".join(sorted({n.split("-", 1)[1] for n in some})))
                for item in self.read(query, recent, self.end, "copy pairs"):
                    if item["signature"].startswith("raidPair#"):
                        pair = {"%s-%s" % ((scalar(item, s) or "").lstrip("0"), scalar(item, v))
                                for s, v in (("pSerial", "pVol"), ("sSerial", "sVol"))}
                        if (item["signature"], pair) not in pairs:
                            pairs.append((item["signature"], pair))
            history = {}
            query = "raidLdev[=name rx %s]&[@responseTime rx b .*][@totalIOPS rx b .*]" % exact
            days = timedelta(days=self.limits["baseline_days"])
            chunk, self.chunk = self.chunk, days
            for item in self.read(query, start - days, start, "usual response time"):
                if item["signature"].startswith("raidLdev#"):
                    response, iops = history.setdefault(volume_name(item["signature"]), ({}, {}))
                    add_samples(response, item, "responseTime")
                    add_samples(iops, item, "totalIOPS")
            self.chunk = chunk
            for name, (response, iops) in history.items():
                values = [v for t, v in response.items() if iops.get(t, 0) >= self.limits["min_iops"]]
                if len(values) >= 288:  # a day's worth
                    usual[name] = round(percentile95(values), 2)
        return [p for _s, p in pairs], usual

    def run(self):
        volumes = self.volumes()
        arrays, flagged = {}, []
        for serial in self.serials:
            mine = {n: v for n, v in volumes.items() if n.startswith(serial + "-")}
            newest = max([max(v["response"]) for v in mine.values() if v["response"]] or [None])
            age = None if newest is None else int((self.now - newest).total_seconds() // 60)
            fresh = age is not None and age <= self.limits["max_sample_age_minutes"]
            counts = dict.fromkeys(("ok", "watch", "confirmed", "incomplete", "unknown"), 0)
            for name, volume in sorted(mine.items()):
                verdict, slow, known = judge(volume["response"], volume["iops"], newest, self.limits) if fresh else ("unknown", 0, 0)
                counts[verdict] += 1
                if verdict in ("watch", "confirmed", "incomplete"):
                    flagged.append((name, newest, verdict, slow, known))
            if not fresh:
                self.problems.append("array %s: %s" % (
                    serial, "no volume samples" if age is None else "newest sample is %d minutes old" % age))
            arrays[serial] = {"current": fresh, "sample_age_minutes": age, "volumes": len(mine), "verdicts": counts}
        found = self.explain(volumes, flagged) if flagged else []
        return {"arrays": arrays, "volumes": found, "complete": not self.problems, "problems": self.problems, "limits": self.limits}

    def explain(self, volumes, flagged):
        pairs, usual = self.details(volumes, [f[0] for f in flagged])
        load = self.load(min(f[1] for f in flagged) - timedelta(hours=1, minutes=5))
        found = []
        for name, newest, verdict, slow, known in flagged:
            volume = volumes[name]
            times = slow_samples(volume["response"], volume["iops"], [newest - STEP * i for i in range(12)], self.limits)
            found.append({
                "volume": name, "label": volume.get("label"), "verdict": verdict,
                "slow_samples_last_hour": len(times), "slow_hours_before": slow, "known_hours_before": known,
                "response_ms": round(sum(volume["response"][t] for t in times) / len(times), 2),
                "iops": round(sum(volume["iops"][t] for t in times) / len(times)),
                "usual_p95_ms": usual.get(name),
                "cause": find_cause(volume, load[name.split("-", 1)[0]], times, self.limits),
                "obstacles": obstacles(name, volumes, pairs)})
        order = {"confirmed": 0, "incomplete": 1, "watch": 2}
        return sorted(found, key=lambda v: (order[v["verdict"]], -v["response_ms"]))


def cell(value):
    return re.sub(r"[\r\n]+", " ", str(value)).replace("|", "\\|")


def render(result, now):
    lines = ["# Slow volume check", "", "Run at %s UTC. Nothing was changed." % now.strftime("%Y-%m-%d %H:%M"), ""]
    if result["problems"]:
        lines += ["**This check is incomplete.** Missing data does not mean healthy.", ""] + ["- " + p for p in result["problems"]] + [""]
    lines += ["| Array | Newest sample | Volumes | Not slow | Watch | Confirmed | Slow, too little history | Unknown |",
              "|---|---|---|---|---|---|---|---|"]
    for serial, a in result["arrays"].items():
        v = a["verdicts"]
        age = "none" if a["sample_age_minutes"] is None else "%d min ago" % a["sample_age_minutes"]
        lines.append("| %s | %s | %d | %d | %d | %d | %d | %d |" % (
            serial, age, a["volumes"], v["ok"], v["watch"], v["confirmed"], v["incomplete"], v["unknown"]))
    lines.append("")
    if not result["volumes"]:
        lines.append("No slow volumes were found in the data that was read.")
    for v in result["volumes"]:
        cause = v["cause"]
        title = {"confirmed": "Confirmed", "watch": "Watch", "incomplete": "Slow, too little history"}[v["verdict"]]
        usual = "not known" if v["usual_p95_ms"] is None else "%s ms (95th percentile)" % v["usual_p95_ms"]
        busy = ", ".join("%s %s at %s%%" % (b["kind"], b["name"], b["value_pct"]) for b in cause["busy"]) or "nothing measured"
        lines += ["## %s: %s %s" % (title, v["volume"], cell(v["label"] or "")), "",
                  "- Response time: %s ms at %s IOPS in the slow samples. Usual: %s." % (v["response_ms"], v["iops"], usual),
                  "- Slow in %d of 12 samples in the last hour, and in %d of the %d earlier hours with data." % (
                      v["slow_samples_last_hour"], v["slow_hours_before"], v["known_hours_before"]),
                  "- Busy at the time: %s." % busy,
                  "- Next step: %s Migration: %s." % (cause["action"], cause["migration"])]
        if cause["no_data"]:
            lines.append("- No load data for: %s." % ", ".join(cause["no_data"]))
        if v["obstacles"]:
            lines.append("- Before any move: %s." % "; ".join(v["obstacles"]))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def main():
    module = AnsibleModule(
        argument_spec=dict(
            url=dict(type="str", required=True), client_id=dict(type="str", required=True),
            client_secret=dict(type="str", required=True, no_log=True),
            serials=dict(type="list", elements="str", required=True), limits=dict(type="dict", default={}),
            first_chunk_hours=dict(type="int", default=25), request_timeout=dict(type="int", default=120),
            validate_certs=dict(type="bool", default=True), ca_path=dict(type="path")),
        supports_check_mode=True)
    params = module.params
    if not params["url"].startswith("https://"):
        module.fail_json(msg="url must start with https://, because the client secret is sent to it")
    if not params["serials"] or not all(re.match(r"^\d+$", s) for s in params["serials"]):
        module.fail_json(msg="serials must be a list of array serial numbers")
    if params["first_chunk_hours"] < 1:
        module.fail_json(msg="first_chunk_hours must be at least 1")
    try:
        limits = read_limits(params["limits"])
    except ValueError as err:
        module.fail_json(msg="limits: %s" % err)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    api = Analytics(module)
    try:
        result = Check(api, params["serials"], limits, now, timedelta(hours=params["first_chunk_hours"])).run()
    except (Fatal, QueryFailed) as err:
        module.fail_json(msg="Could not read VSP 360 Analytics. %s" % err)
    module.exit_json(changed=False, checked_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"), requests=api.requests,
                     report=render(result, now), **result)


if __name__ == "__main__":
    main()
