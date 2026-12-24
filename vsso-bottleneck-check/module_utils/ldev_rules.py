"""Decide which volumes are slow, and what was busy at the time. No I/O here, so it can be tested alone.

A series is a dict of {datetime: value}. Missing data is never read as healthy.
"""

from __future__ import absolute_import, division, print_function

__metaclass__ = type

from datetime import timedelta

STEP = timedelta(minutes=5)


def percentile95(values):
    ordered = sorted(values)
    return ordered[max(0, -(-95 * len(ordered) // 100) - 1)] if ordered else None


def hour_state(response, iops, end, limits):
    """True = slow, False = not slow, None = too few samples. The hour is the 12 samples ending at `end`."""
    times = [end - STEP * i for i in range(12)]
    known = [t for t in times if t in response and t in iops]
    if len(known) < limits["min_samples_per_hour"]:
        return None
    return len(slow_samples(response, iops, known, limits)) >= limits["slow_samples_per_hour"]


def slow_samples(response, iops, times, limits):
    return [t for t in times if t in response and t in iops
            and response[t] >= limits["response_ms"] and iops[t] >= limits["min_iops"]]


def judge(response, iops, end, limits):
    """Return (verdict, number of earlier slow hours, number of earlier hours with enough data).

    ok = not slow now. unknown = too few samples to tell. The rest are slow now: confirmed = slow earlier too,
    watch = not slow often enough earlier, incomplete = too little history to tell.
    """
    now = hour_state(response, iops, end, limits)
    if now is None:
        return "unknown", 0, 0
    if not now:
        return "ok", 0, 0
    earlier = [hour_state(response, iops, end - timedelta(hours=h), limits) for h in range(1, 24)]
    known, slow = sum(h is not None for h in earlier), sum(h is True for h in earlier)
    if slow >= limits["slow_hours"] and known >= limits["min_known_hours"]:
        return "confirmed", slow, known
    return ("watch" if known >= limits["min_known_hours"] else "incomplete"), slow, known


def busy_during(series, times):
    """Average of a resource's samples around the slow samples, or None without data."""
    values = [v for t, v in series.items() if any(s - STEP <= t < s + STEP for s in times)]
    return round(sum(values) / len(values), 1) if values else None


def find_cause(volume, array, times, limits):
    """Name what was busy while the volume was slow.

    volume: {mpb, pool, ports, iops, upper_iops}; array: {mpbs, parity_groups, pools, ports, cache}, holding series.
    Returns {busy: [...], no_data: [...], migration: may help | will not help | unknown, action}.
    """
    busy, no_data = [], []

    def check(kind, name, series, limit):
        value = busy_during(series or {}, times)
        if value is None:
            no_data.append("%s %s" % (kind, name))
        elif value >= limit:
            busy.append({"kind": kind, "name": name, "value_pct": value, "limit_pct": limit})
        return value

    upper = volume.get("upper_iops")
    if upper:
        peak = max([volume["iops"][t] for t in times] or [0])
        if peak >= 0.95 * upper:
            busy.append({"kind": "QoS limit", "name": "%g IOPS" % upper, "value_pct": round(100 * peak / upper, 1), "limit_pct": 95})
    owner = volume.get("mpb") or "(owner not known)"
    check("processor", owner, array["mpbs"].get(owner), limits["mpb_pct"])
    groups = array["pools"].get(volume.get("pool")) or []
    for group in groups:
        check("parity group", group, array["parity_groups"].get(group), limits["parity_group_pct"])
    if not groups:
        no_data.append("parity groups of pool %s" % volume.get("pool"))
    for name, series in array["cache"].items():
        check("cache write pending", name, series, limits["write_pending_pct"])
    if not array["cache"]:
        no_data.append("cache write pending")
    if not volume.get("ports"):
        no_data.append("ports, because no host port was found")
    for port in volume.get("ports") or []:
        check("port", port, array["ports"].get(port), limits["port_pct"])

    kinds = {b["kind"] for b in busy}
    others = [busy_during(s, times) for n, s in array["mpbs"].items() if n != owner]
    if "QoS limit" in kinds:
        migration, action = "will not help", "Raise or remove the volume's IOPS limit."
    elif "parity group" in kinds:
        migration, action = "may help", "The pool is busy. Consider moving a volume to another array."
    elif "cache write pending" in kinds:
        migration, action = "may help", "Cache is filling. Consider moving the heaviest writers to another array."
    elif "processor" in kinds:
        if None in others or not others:
            migration, action = "unknown", "The owning processor is busy. Load on the other processors is not known."
        elif min(others) < limits["mpb_pct"]:
            migration, action = "will not help", "Try a quieter processor on the same array first."
        else:
            migration, action = "may help", "Every processor is busy. Consider moving a volume to another array."
    elif "port" in kinds:
        migration, action = "will not help", "Spread the host's paths over other ports."
    elif no_data:
        migration, action = "unknown", "Nothing measured was busy, but some load data is missing."
    else:
        migration, action = "will not help", "Nothing on the array was busy. Check the host and the SAN."
    return {"busy": busy, "no_data": no_data, "migration": migration, "action": action}


def obstacles(name, volumes, pairs):
    """Reasons this volume cannot simply be moved. `volumes` holds every volume read, by name such as 50001-00:00:78."""
    serial, ident = name.split("-", 1)
    volume, found = volumes[name], []
    count = sum(1 for p in pairs if name in p)
    if count:
        found.append("in %d local copy pair(s), such as snapshots" % count)
    own = volume.get("virtual_serial")
    if own and own != serial:
        found.append("carries the identity of array %s, so it may already be in a GAD pair" % own)
    twins = [n for n, v in volumes.items() if n != name and v.get("virtual_serial") == serial
             and not n.startswith(serial + "-") and v.get("virtual_id") == ident]
    if twins:
        found.append("%s carries this volume's identity, so it may already be in a GAD pair" % ", ".join(sorted(twins)))
    if (volume.get("label") or "").upper().startswith("JNL"):
        found.append("named like a journal")
    if not volume.get("ports"):
        found.append("no host port found")
    return found
