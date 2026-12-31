"""Pool and port selection for VSSO smart provisioning.

Pure functions with no network access, so every rule can be tested without an array.

Rules:
  pool: match drive type, drop pools over a limit, keep a host's volumes together, then rank by usage
  port: on the host's fabric, drop ports over the transfer limit, one host WWN per port where possible,
        fewest WWNs (or LUNs), then spread
Points to know:
  * a pool is judged on its busiest parity group
  * processor (MPB) load has its own limit, and breaks ties or ranks first
  * keeping a host's volumes together never overrides a limit
  * a resource without load history is flagged, never silently kept
  * an array whose newest sample is too old, or that has too little history, is not ranked on load
  * hosts in one request get the same volumes, so they are all placed on the same array
  * hosts can be added to volumes that already exist: the volumes decide the array, and no space is needed
  * for clusters that span sites, an array at the host's own site can be put first (off unless a site is given)
"""

from __future__ import absolute_import, division, print_function

__metaclass__ = type

import copy
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone

try:
    from ansible.errors import AnsibleFilterError
except ImportError:  # unit tests without Ansible
    class AnsibleFilterError(Exception):
        pass

PLAN_VERSION = 2
OS_TYPES = ("Linux", "HP-UX", "Solaris", "AIX", "VMware", "Windows")
GIB_IN_MIB = 1024
WWN_RE = re.compile(r"^[0-9a-f]{16}$")
HOST_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
VOLUME_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


def normalize_wwn(value):
    """Return a WWN as 16 lower-case hex digits."""
    wwn = re.sub(r"[:\-. ]", "", str(value)).lower()
    if not WWN_RE.match(wwn):
        raise AnsibleFilterError("'%s' is not a WWN of 16 hex digits" % value)
    return wwn


def colon_wwn(value):
    wwn = normalize_wwn(value)
    return ":".join(wwn[i:i + 2] for i in range(0, 16, 2))


def controller_of(port_id, layout=None):
    """Controller and channel board of a port.

    The default reads an odd CL number as controller 1 and an even one as controller 2.
    vsso_port_layout in the inventory overrides it, port by port.
    """
    override = (layout or {}).get(port_id) or {}
    match = re.match(r"^CL([0-9A-G])-([A-Z])$", port_id)
    ctl = None
    if match:
        ctl = "CTL1" if int(match.group(1), 17) % 2 else "CTL2"
    return str(override.get("ctl", ctl)), str(override.get("chb", port_id.split("-")[-1]))


def volume_names(spec):
    """Expand base name, start number and digits to the full list of names."""
    start, digits = int(spec.get("start_number", 1)), int(spec.get("digits", 3))
    return ["%s%s" % (spec["base_name"], str(start + i).zfill(digits)) for i in range(int(spec["count"]))]


def parse_hosts(text, name="", hbas=""):
    """Turn the form fields into a list of hosts.

    text (vsso_hosts) names any number of hosts: "host WWN fabric" on each line, with a host's other WWNs on more lines or
    as more "WWN fabric" pairs on the same line. name and hbas (vsso_host_name and vsso_host_hbas) describe a single host.
    """
    if str(text or "").strip():
        if str(name or "").strip() or str(hbas or "").strip():
            raise AnsibleFilterError("Use either vsso_hosts or vsso_host_name with vsso_host_hbas, not both")
        hosts = {}
        for line in str(text).splitlines():
            words = line.split()
            if words:
                found = hosts.setdefault(words[0], [])
                found += [{"wwn": words[i], "fabric": (words[i + 1:i + 2] or [""])[0]} for i in range(1, len(words), 2)]
        return [{"name": n, "hbas": h} for n, h in hosts.items()]
    lines = [line.split() for line in str(hbas or "").splitlines() if line.strip()]
    return [{"name": str(name or "").strip(), "hbas": [{"wwn": w[0], "fabric": (w[1:2] or [""])[0]} for w in lines]}]


def check_request(request):
    """Return a list of problems in a request. Empty means valid."""
    problems = []
    hosts, volumes = request.get("hosts") or [], request.get("volumes") or {}

    if request.get("os_type") not in OS_TYPES:
        problems.append("the host operating system must be one of: " + ", ".join(OS_TYPES))
    if not hosts:
        problems.append("the request needs at least one host")
    names, seen = set(), set()
    for host in hosts:
        name = str(host.get("name", ""))
        if not HOST_NAME_RE.match(name):
            problems.append("host name '%s' must be 1 to 32 letters, digits, '-' or '_'" % name)
        if name.lower() in names:
            problems.append("host %s is listed twice" % name)
        names.add(name.lower())
        for hba in host.get("hbas") or []:
            try:
                wwn = normalize_wwn(hba.get("wwn", ""))
            except AnsibleFilterError as err:
                problems.append("%s: %s" % (name, err))
                continue
            if wwn in seen:
                problems.append("WWN %s is listed twice" % wwn)
            seen.add(wwn)
            if not hba.get("fabric"):
                problems.append("WWN %s has no fabric" % wwn)
        if not host.get("hbas"):
            problems.append("host %s needs at least one WWN and its fabric" % name)

    # The size of volumes that already exist is read from the array.
    limits = (("count", 1, 100),) + (() if volumes.get("existing") else (("capacity_gb", 1, 262144),))
    for key, low, high in limits:
        try:
            number = int(volumes.get(key))
            if str(volumes.get(key)).strip() != str(number) or not low <= number <= high:
                raise ValueError
        except (TypeError, ValueError):
            problems.append("volumes.%s must be a whole number from %d to %d" % (key, low, high))
    if not VOLUME_NAME_RE.match(str(volumes.get("base_name", ""))):
        problems.append("volumes.base_name must be letters, digits, '-' or '_'")
    elif not problems and max(len(n) for n in volume_names(volumes)) > 32:
        problems.append("volume names would be longer than 32 characters")
    return problems


# ---------------------------------------------------------------- pools

def _not_fresh(load):
    return load.get("not_fresh_reason") or "load data is stale (newest sample: %s)" % (
        load.get("latest_sample") or "none in the window")


def _host_pools(hosts, arrays):
    """Every (array, pool ID) that already holds volumes of these hosts."""
    found = set()
    for name, array in arrays.items():
        servers = [_existing_server(array, host) for host in hosts]
        if any(server and not problem for server, _paths, problem in servers):
            found |= {(name, pool_id) for pool_id in array.get("host_pools") or []}
    return sorted(found)


def _unregistered_wwns(array, host):
    """Host WWNs that sit in host groups the array has not registered as a server, with their ports."""
    known = {normalize_wwn(p["hba_wwn"]) for s in array.get("servers") or [] for p in s.get("paths") or []
             if p.get("hba_wwn")}
    found = {}
    for group in array.get("host_groups") or []:
        for wwn in group.get("wwns") or []:
            found.setdefault(normalize_wwn(wwn["id"] if isinstance(wwn, dict) else wwn), set()).add(group.get("port_id"))
    wanted = [normalize_wwn(h["wwn"]) for h in host["hbas"]]
    return [(w, sorted(found[w])) for w in wanted if w in found and w not in known]


def _subscription(pool, new_mib):
    """Return (percent subscribed with the new volumes, limit). The limit is None when the pool has none."""
    limit = pool.get("virtual_volume_capacity_rate")
    if limit is None or limit < 0:
        return None, None
    total, located = pool.get("total_pool_capacity_mb"), pool.get("total_located_capacity_mb")
    if not total or total < 0 or located is None or located < 0:
        return None, limit
    return 100.0 * (located + new_mib) / total, limit


def subscription_ok(pool, new_mib):
    """False when new volumes would take a pool over its own subscription limit."""
    after, limit = _subscription(pool, new_mib)
    return limit is None or after is None or after <= limit


def _rank_pools(request, arrays, metrics, policy, home=None):
    site = request.get("site")
    wanted_drive = str(request.get("drive_type") or "any").strip().lower()
    new_mib = 0 if request["volumes"].get("existing") else (
        int(request["volumes"]["count"]) * int(request["volumes"]["capacity_gb"]) * GIB_IN_MIB)
    rows = []

    for name, array in sorted(arrays.items()):
        load = metrics.get(str(array["serial"])) or {}
        fresh = bool(load.get("fresh"))
        excluded = {str(p) for p in array.get("excluded_pools") or []}
        mpb_values = [m["busy_pct"] for m in (load.get("mpbs") or {}).values() if m.get("busy_pct") is not None]
        mpb_busy = max(mpb_values) if fresh and mpb_values else None

        for pool in array.get("pools") or []:
            pool_id = pool["pool_id"]
            row = {"array": name, "pool_id": pool_id, "pool_name": pool.get("pool_name"), "fresh": fresh,
                   "reasons": [], "flags": [], "mpb_busy_pct": mpb_busy, "site": array.get("site"),
                   "holds_host_volumes": (name, pool_id) == home,
                   "remote": bool(site) and array.get("site") != site}
            rows.append(row)
            reject, flag = row["reasons"].append, row["flags"].append

            total, free = pool.get("total_pool_capacity_mb"), pool.get("available_volume_capacity_mb")
            if row["remote"]:
                note = "host is at %s and this array is at %s, so all its I/O would cross between sites" % (
                    site, row["site"])
                (flag if policy["remote_site_action"] == "allow" else reject)(note)

            row["used_pct"] = row["used_after_pct"] = None
            if total and total > 0 and free is not None and free >= 0:
                row["used_pct"] = round(100.0 * (total - free) / total, 1)
                row["used_after_pct"] = round(100.0 * (total - free + new_mib) / total, 1)

            parity_groups = (load.get("pools") or {}).get(str(pool_id)) or []
            pg_info = load.get("parity_groups") or {}
            drives = sorted({pg_info[pg]["drive_type"] for pg in parity_groups
                             if pg in pg_info and pg_info[pg].get("drive_type")})
            busy = [(pg_info[pg]["busy_pct"], pg) for pg in parity_groups
                    if pg in pg_info and pg_info[pg].get("busy_pct") is not None]
            row["drive_types"] = drives
            row["busy_pct"], row["busiest_parity_group"] = max(busy) if fresh and busy else (None, None)

            if str(pool_id) in (load.get("mainframe_pools") or []) or str(pool_id) in excluded or str(pool.get("pool_name")) in excluded:
                reject("mainframe pool, or excluded in the inventory")
            if str(pool.get("pool_status", "")).upper() not in ("NORMAL", "POLN"):
                reject("pool status is %s" % pool.get("pool_status"))
            if wanted_drive != "any":
                if not drives:
                    reject("drive type is not known")
                elif [d for d in drives if wanted_drive not in d.lower()]:
                    reject("drive type is %s" % ", ".join(drives))
            if row["used_after_pct"] is None:
                reject("capacity is not known")
            elif row["used_after_pct"] > policy["pool_used_limit_pct"]:
                reject("would be %s%% full, limit is %s%%" % (row["used_after_pct"], policy["pool_used_limit_pct"]))
            row["subscribed_after_pct"], subscription_limit = _subscription(pool, new_mib)
            if subscription_limit is not None:
                if row["subscribed_after_pct"] is None:
                    flag("has a subscription limit of %s%%, but its subscribed capacity is not known" % subscription_limit)
                elif row["subscribed_after_pct"] > subscription_limit:
                    reject("would be %.1f%% subscribed, the pool's limit is %s%%" % (
                        row["subscribed_after_pct"], subscription_limit))

            if not fresh:
                note = _not_fresh(load)
                (flag if policy["stale_array_action"] == "allow" else reject)(note)
            else:
                if row["busy_pct"] is None:
                    flag("no parity group load history")
                elif row["busy_pct"] > policy["pool_busy_limit_pct"]:
                    reject("parity group %s is %s%% busy, limit is %s%%" % (
                        row["busiest_parity_group"], row["busy_pct"], policy["pool_busy_limit_pct"]))
                missing = [pg for pg in parity_groups if pg not in [b[1] for b in busy]]
                if busy and missing:
                    flag("no load history for parity group %s" % ", ".join(missing))
                if mpb_busy is None:
                    flag("no processor load history")
                elif mpb_busy > policy["mpb_busy_limit_pct"]:
                    reject("processor is %s%% busy, limit is %s%%" % (mpb_busy, policy["mpb_busy_limit_pct"]))
                coverage = load.get("coverage_pct")
                if coverage is not None and coverage < policy["min_coverage_pct"]:
                    flag("only %s%% of the load history could be read" % coverage)
                history = load.get("history_pct")
                if history is not None and history < policy["min_coverage_pct"]:
                    flag("load history has samples for only %s%% of the window" % history)
            row["eligible"] = not row["reasons"]

    def key(row):
        used, busy, processor = (101 if row[k] is None else row[k] for k in ("used_after_pct", "busy_pct", "mpb_busy_pct"))
        load = (processor, used, busy) if policy.get("rank_processor_first") else (used, busy, processor)
        return (not row["eligible"], not row["fresh"], row["remote"], not row["holds_host_volumes"]) + load + (
            row["array"], row["pool_id"])
    return sorted(rows, key=key)


# ---------------------------------------------------------------- ports

def _rate_ports(array, load, policy):
    """One row per storage port, with every reason it cannot be used."""
    fabrics, layout = array.get("port_fabrics") or {}, array.get("port_layout") or {}
    wwns_on_port, luns_on_port = {}, {}
    for group in array.get("host_groups") or []:
        luns_on_port[group.get("port_id")] = luns_on_port.get(group.get("port_id"), 0) + len(group.get("lun_paths") or [])
        for wwn in group.get("wwns") or []:
            wwns_on_port.setdefault(group.get("port_id"), set()).add(
                normalize_wwn(wwn["id"] if isinstance(wwn, dict) else wwn))
    link = {p.get("id"): p.get("actual_port_speed") for p in array.get("port_links") or []}
    fresh, history = bool(load.get("fresh")), load.get("ports") or {}

    rows = {}
    for port in array.get("ports") or []:
        port_id = port["port_id"]
        ctl, chb = controller_of(port_id, layout)
        rate = (history.get(port_id) or {}).get("kib_s") if fresh else None
        row = {"port_id": port_id, "wwn": port.get("wwn"), "fabric": fabrics.get(port_id), "ctl": ctl, "chb": chb,
               "wwn_count": len(wwns_on_port.get(port_id, ())),
               "lun_count": luns_on_port.get(port_id, 0) if policy.get("port_balance") == "volumes" else None,
               "kib_s": rate, "reasons": [], "flags": []}
        reject = row["reasons"].append
        if str(port.get("port_type", "")).upper() != "FIBRE":
            reject("port type is %s" % port.get("port_type"))
        if "NVM" in str(port.get("port_mode") or "").upper():
            reject("port runs NVMe")
        attributes = port.get("port_attributes") or []
        if attributes and "TAR" not in attributes:
            reject("not a target port")
        if str(link.get(port_id, "")).upper() == "LINK_DOWN":
            reject("link is down")
        if port.get("lun_security_setting") is False:
            reject("LUN security is off")
        if not row["fabric"]:
            reject("fabric is not set in vsso_port_fabrics")
        if not WWN_RE.match(re.sub(r"[:\-. ]", "", str(port.get("wwn") or "")).lower()):
            reject("port has no WWN")
        if row["wwn_count"] >= policy["port_max_wwns"]:
            reject("already has %d WWNs, limit is %d" % (row["wwn_count"], policy["port_max_wwns"]))
        if rate is None:
            row["flags"].append("no transfer history")
        elif rate > policy["port_transfer_limit_mib_s"] * 1024:
            reject("transfers %d MiB/s, limit is %s MiB/s" % (rate / 1024, policy["port_transfer_limit_mib_s"]))
        rows[port_id] = row
    return rows


def _pick_ports(rows, hbas, existing, paths_per_hba, server_ports=(), new_luns=0):
    """Choose ports for each HBA. Returns (new paths, chosen ids, problem).

    server_ports are the ports any WWN of the host already uses, including WWNs that are not in the request.
    """
    chosen, new_paths, added = [], [], []
    for ports in existing.values():
        chosen.extend(ports)

    def spread(port_id):
        row = rows[port_id]
        known = [rows[p] for p in chosen if p in rows]
        return (sum(1 for r in known if r["ctl"] == row["ctl"]), sum(1 for r in known if r["chb"] == row["chb"]))

    def key(port_id):
        row = rows[port_id]
        unknown_rate = row["kib_s"] is None
        wwns = row["wwn_count"] + added.count(port_id)
        balance = (wwns,) if row["lun_count"] is None else (row["lun_count"] + new_luns * added.count(port_id), wwns)
        # Two WWNs of one host on the same port would fail together, so that is a last resort.
        return (port_id in server_ports or port_id in added,) + balance + spread(port_id) + (
            unknown_rate, row["kib_s"] or 0, port_id)

    for hba in hbas:
        wwn, have = normalize_wwn(hba["wwn"]), list(existing.get(normalize_wwn(hba["wwn"]), []))
        picked = []
        while len(have) + len(picked) < paths_per_hba:
            options = [p for p, r in rows.items() if not r["reasons"] and r["fabric"] == hba["fabric"]
                       and p not in have and p not in picked]
            if not options:
                return [], [], "fabric %s has too few usable ports for %d path(s) from %s" % (
                    hba["fabric"], paths_per_hba, wwn)
            best = min(options, key=key)
            picked.append(best)
            chosen.append(best)
            added.append(best)
        if picked:
            new_paths.append({"hba_wwn": wwn, "fabric": hba["fabric"], "port_ids": picked})

    # Fewest WWNs comes first, so all paths can still land on one controller. Move the last one if so.
    controllers = {rows[p]["ctl"] for p in chosen if p in rows}
    if len(chosen) > 1 and len(controllers) == 1 and new_paths:
        last = new_paths[-1]
        used = set(last["port_ids"]) | set(existing.get(last["hba_wwn"], []))
        options = [p for p, r in rows.items() if not r["reasons"] and r["fabric"] == last["fabric"]
                   and r["ctl"] not in controllers and p not in used]
        if options:
            chosen.remove(last["port_ids"][-1])
            added.remove(last["port_ids"][-1])
            best = min(options, key=key)
            last["port_ids"][-1] = best
            chosen.append(best)
    return new_paths, chosen, None


def _existing_server(array, host):
    """Find the host on an array. Returns (server or None, {wwn: [ports]}, problem)."""
    wanted = {normalize_wwn(h["wwn"]) for h in host["hbas"]}
    found = None
    paths = {}
    for server in array.get("servers") or []:
        server_paths = {normalize_wwn(p["hba_wwn"]): list(p.get("port_ids") or [])
                        for p in server.get("paths") or [] if p.get("hba_wwn")}
        name = server.get("nickname") or server.get("nick_name")
        if name == host["name"]:
            if server.get("protocol") and server["protocol"] != "FC":
                return None, {}, "server %s exists there with protocol %s" % (name, server["protocol"])
            found, paths = server, server_paths
        elif wanted & set(server_paths):
            return None, {}, "WWN %s already belongs to server %s" % (sorted(wanted & set(server_paths))[0], name)
    return found, {w: p for w, p in paths.items() if w in wanted}, None


# ---------------------------------------------------------------- zoning and plan

def _zone_name(*parts):
    return re.sub(r"[^A-Za-z0-9_]", "_", "_".join(str(p) for p in parts))[:64]


def _add_zones(zones, host, array_name, rows, new_paths):
    """One zone per HBA (single initiator), holding every storage port it gains."""
    order = [normalize_wwn(h["wwn"]) for h in host["hbas"]]
    for path in new_paths:
        hba_alias = _zone_name(host["name"], "hba%d" % (order.index(path["hba_wwn"]) + 1), path["hba_wwn"][-6:])
        targets = [{"name": _zone_name(array_name, p), "wwn": colon_wwn(rows[p]["wwn"])} for p in path["port_ids"]]
        zones.setdefault(path["fabric"], []).append({
            "name": _zone_name(hba_alias, array_name),
            "aliases": [{"name": hba_alias, "wwn": colon_wwn(path["hba_wwn"])}] + targets,
        })


def reuse_aliases(zones, defined):
    """Swap planned aliases for ones the fabric already has for the same WWN.

    Existing names do not follow one pattern, so they are found by WWN. An alias with other members is not reused.
    """
    names, by_wwn = {}, {}
    for alias in defined or []:
        members = (alias.get("member_entry") or {}).get("alias_entry_name") or []
        members = members if isinstance(members, list) else [members]
        names[alias["alias_name"]] = members
        if len(members) == 1 and WWN_RE.match(re.sub(r"[:\-. ]", "", str(members[0])).lower()):
            by_wwn.setdefault(normalize_wwn(members[0]), []).append(alias["alias_name"])
    result = copy.deepcopy(zones)
    for zone in result:
        for alias in zone["aliases"]:
            found = sorted(by_wwn.get(normalize_wwn(alias["wwn"]), []))
            if found:
                alias.update(name=alias["name"] if alias["name"] in found else found[0], exists=True)
            elif alias["name"] in names:
                raise AnsibleFilterError("Alias %s exists with other members" % alias["name"])
            else:
                alias["exists"] = False
    return result


def plan_checksum(plan):
    body = {k: v for k, v in plan.items() if k != "checksum"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def _place_hosts(hosts, array, load, policy, new_luns):
    """Give every host its paths on one array. Returns (servers, port rows, chosen ports by host, problem)."""
    rows = _rate_ports(array, load, policy)
    shown = copy.deepcopy(rows)  # the plan shows each port as it is before this request
    servers, chosen = [], {}
    for host in hosts:
        server, existing, problem = _existing_server(array, host)
        if not problem:
            server_ports = {q for path in (server or {}).get("paths") or [] for q in path.get("port_ids") or []}
            new_paths, chosen[host["name"]], problem = _pick_ports(
                rows, host["hbas"], existing, int(policy["paths_per_hba"]), server_ports, new_luns)
        if problem:
            return [], shown, {}, problem if len(hosts) == 1 else "%s: %s" % (host["name"], problem)
        # Count what this host adds, so that the next one is spread over the ports left.
        for port_id in [q for path in new_paths for q in path["port_ids"]]:
            row = rows[port_id]
            row["wwn_count"] += 1
            if row["lun_count"] is not None:
                row["lun_count"] += new_luns
            if row["wwn_count"] >= policy["port_max_wwns"]:
                row["reasons"].append("reaches %d WWNs with this request" % row["wwn_count"])
        servers.append({"name": host["name"], "exists": bool(server), "id": (server or {}).get("id"),
                        "hbas": [normalize_wwn(h["wwn"]) for h in host["hbas"]], "new_paths": new_paths})
    return servers, shown, chosen, None


def _find_existing(names, arrays):
    """Find volumes that must already exist. Returns (array name, volumes in LUN order, problem)."""
    where = {n: [(name, v) for name, a in sorted(arrays.items()) for v in a.get("volumes") or [] if v.get("nickname") == n]
             for n in names}
    missing = [n for n in names if not where[n]]
    if missing:
        return None, [], "no array that could be read has a volume named %s" % ", ".join(missing)
    for name in names:
        if len(where[name]) > 1:
            return None, [], "volume name %s is used more than once (%s), so it is not clear which one is meant" % (
                name, ", ".join("%s volume ID %s" % (a, v["id"]) for a, v in where[name]))
    homes = sorted({(where[n][0][0], where[n][0][1].get("pool_id")) for n in names})
    if len(homes) > 1:
        return None, [], "the volumes are in different pools (%s). Make one request for each pool" % (
            ", ".join("%s pool %s" % h for h in homes))
    volumes = [where[n][0][1] for n in names]
    refused = cannot_attach(volumes)
    if refused:
        return None, [], "%s cannot be attached to more hosts, because they were made without capacity saving or data reduction sharing" % (
            ", ".join("%s (volume ID %s)" % (v["nickname"], v["id"]) for v in refused))
    # The array numbers LUNs itself. Attaching in the order of today's LUNs gives new hosts the best chance of the same ones.
    volumes.sort(key=lambda v: (not v.get("luns"), min([x["lun"] for x in v.get("luns") or []] or [0]), names.index(v["nickname"])))
    return homes[0][0], volumes, None


def cannot_attach(volumes):
    """Volumes a VSP One Block 85 refuses to attach: data reduction sharing or capacity saving is off."""
    return [v for v in volumes if v.get("capacity_saving") == "DISABLE" or v.get("is_data_reduction_share_enabled") is False]


def _lun_flags(servers, volumes, array):
    """Say when hosts are likely to end up with different LUN IDs for one volume. The array assigns them."""
    present = {v["name"]: sorted(v["luns"]) for v in volumes}
    attached = {s for v in volumes for s in v["attached_ids"]}
    counts = array.get("server_volume_counts") or {}
    out = ["volume %s already has more than one LUN ID (%s)" % (n, ", ".join(map(str, luns)))
           for n, luns in sorted(present.items()) if len(luns) > 1]
    joining = [s for s in servers if s["id"] is None or s["id"] not in attached]
    if not joining or len(servers) + len(attached) < 2:
        return out
    busy = [s["name"] for s in joining if s["exists"] and counts.get(str(s["id"]), 1)]
    if busy and (attached or len(joining) > 1):
        out.append("%s already has other volumes, so LUN IDs may differ between hosts" % ", ".join(busy))
    elif attached and [present[v["name"]] for v in volumes] != [[i] for i in range(len(volumes))]:
        out.append("the volumes are not at LUN 0 to %d on the hosts that have them, so new hosts may get other LUN IDs" % (len(volumes) - 1))
    return out


def build_plan(request, arrays, metrics, policy, unread=None, now=None):
    """Choose array, pool and ports. plan['ok'] says whether anything fits."""
    problems = check_request(request)
    if problems:
        raise AnsibleFilterError("Request is not valid: " + "; ".join(problems))
    if policy.get("port_balance", "hosts") not in ("hosts", "volumes"):
        raise AnsibleFilterError("vsso_port_balance must be hosts or volumes, not '%s'" % policy["port_balance"])
    request = copy.deepcopy(request)
    now = now or datetime.now(timezone.utc)
    site, hosts, existing = request.get("site"), request["hosts"], bool(request["volumes"].get("existing"))
    names = volume_names(request["volumes"])
    whose = "host's" if len(hosts) == 1 else "hosts'"
    host_pools = _host_pools(hosts, arrays) if policy.get("keep_host_together") and not existing else []
    home = host_pools[0] if len(host_pools) == 1 else None
    pools = _rank_pools(request, arrays, metrics, policy, home)
    plan = {"version": PLAN_VERSION, "ok": False, "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "expires_at": (now + timedelta(minutes=int(policy["plan_valid_minutes"]))).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "request": request, "flags": ["%s: could not be read, so it was not considered" % name for name in unread or []],
            "considered_pools": pools, "considered_ports": []}

    found = []
    if existing:
        home_array, found, problem = _find_existing(names, arrays)
        if problem:
            plan["flags"].append(problem)
        # The volumes stay where they are. Pool limits are for new volumes, so here they are only worth knowing.
        pools = [p for p in pools if found and (p["array"], p["pool_id"]) == (home_array, found[0].get("pool_id"))]
        for pool in pools:
            pool.update(flags=pool["flags"] + pool["reasons"], reasons=[], eligible=True)
        if found and not pools:
            plan["flags"].append("the volumes are in %s pool %s, which is not an open systems pool" % (home_array, found[0].get("pool_id")))
        plan["considered_pools"] = pools

    for name, array in sorted(arrays.items()):
        load = metrics.get(str(array["serial"])) or {}
        if existing and name not in [p["array"] for p in pools]:
            continue
        if not load.get("fresh"):
            plan["flags"].append("%s: %s" % (name, _not_fresh(load)))

        for host in hosts:
            for wwn, ports in _unregistered_wwns(array, host):
                plan["flags"].append("%s: %s is in host groups on %s but belongs to no registered server, so volumes there "
                                     "were not taken into account" % (name, wwn, ", ".join(ports)))

    if site and site not in [a.get("site") for a in arrays.values()]:
        plan["flags"].append("no array that could be read is at the host's site, %s" % site)

    if len(host_pools) > 1:
        plan["flags"].append("%s already volumes in several pools (%s), so none was preferred" % (
            "host has" if len(hosts) == 1 else "hosts have", ", ".join("%s pool %s" % item for item in host_pools)))

    placed = {}
    for pool in pools:
        if not pool["eligible"]:
            continue
        name = pool["array"]
        array = arrays[name]
        if name not in placed:
            servers, rows, chosen, problem = _place_hosts(
                hosts, array, metrics.get(str(array["serial"])) or {}, policy, len(names))
            taken = sorted(set(names) & {v["nickname"] for v in array.get("volumes") or []})
            if taken and not existing:
                problem = "volume name %s is already used there. To give hosts that volume, set vsso_use_existing_volumes" % taken[0]
            placed[name] = (servers, rows, chosen, problem)
            plan["considered_ports"] += [dict(r, array=name) for _i, r in sorted(rows.items())]
        servers, rows, chosen, problem = placed[name]
        if problem:
            pool["eligible"] = False
            pool["reasons"].append(problem)
            continue

        if existing:
            nicknames = {s["id"]: s.get("nickname") or s.get("nick_name") for s in array.get("servers") or []}
            volumes = []
            for v in found:
                ids = sorted({x["server_id"] for x in v.get("luns") or []})
                volumes.append({"name": v["nickname"], "id": v["id"], "capacity_mib": v["total_capacity_in_mb"],
                                "attached_ids": ids, "attached_to": [nicknames.get(i) or "server ID %s" % i for i in ids],
                                "luns": sorted({x["lun"] for x in v.get("luns") or []})})
        else:
            volumes = [{"name": n, "id": None, "capacity_mib": int(request["volumes"]["capacity_gb"]) * GIB_IN_MIB,
                        "attached_ids": [], "attached_to": [], "luns": []} for n in names]
        zones = {}
        for host, server in zip(hosts, servers):
            _add_zones(zones, host, name, rows, server["new_paths"])
        plan.update({
            "ok": True,
            "array": {"name": name, "site": array.get("site"), "serial": str(array["serial"]), "model": array.get("model")},
            "pool": {k: pool[k] for k in ("pool_id", "pool_name", "used_pct", "used_after_pct", "busy_pct",
                                          "busiest_parity_group", "mpb_busy_pct", "drive_types",
                                          "holds_host_volumes", "subscribed_after_pct")},
            "existing_volumes": existing,
            "volumes": volumes,
            "os_type": request["os_type"], "os_type_options": request.get("os_type_options") or [],
            "servers": servers,
            "zones": zones,
        })
        plan["flags"] += ["%s pool %s: %s" % (name, pool["pool_id"], f) for f in pool["flags"]]
        plan["flags"] += _lun_flags(servers, volumes, array)
        if home and home != (name, pool["pool_id"]):
            rows_there = [row for row in pools if row["holds_host_volumes"]]
            why = [r for row in rows_there for r in row["reasons"]] if rows_there else ["it is not an open systems pool"]
            plan["flags"].append("%s volumes are on %s pool %s, which was not chosen: %s" % (
                (whose,) + home + ("; ".join(why) or "another pool ranked higher",)))
        for port_id in sorted({p for s in servers for path in s["new_paths"] for p in path["port_ids"]}):
            plan["flags"] += ["%s port %s: %s" % (name, port_id, f) for f in rows[port_id]["flags"]]
        if request["os_type"] != "VMware" and len({s["name"] for s in servers} | {n for v in volumes for n in v["attached_to"]}) > 1:
            plan["flags"].append("several hosts will share these volumes, which corrupts data unless they use a cluster file system")
        for host in hosts:
            prefix = "host" if len(hosts) == 1 else host["name"]
            if len({h["fabric"] for h in host["hbas"]}) < 2:
                plan["flags"].append("%s has HBAs on one fabric only, so a fabric outage cuts access" % prefix)
            if len({rows[p]["ctl"] for p in chosen[host["name"]] if p in rows}) < 2:
                plan["flags"].append("all paths use one controller" if len(hosts) == 1 else "%s: all paths use one controller" % prefix)
        break

    plan["checksum"] = plan_checksum(plan)
    return plan


def check_plan(plan, now=None):
    """Return the reasons a plan must not be applied. Empty means it can go ahead."""
    problems = []
    now = now or datetime.now(timezone.utc)
    if not isinstance(plan, dict) or plan.get("version") != PLAN_VERSION:
        return ["this is not a version %d plan" % PLAN_VERSION]
    if not plan.get("ok"):
        problems.append("the plan found no placement")
    if plan.get("checksum") != plan_checksum(plan):
        problems.append("the plan was changed after it was made")
    expires = datetime.strptime(plan["expires_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    if now > expires:
        problems.append("the plan expired at %s, so make a new one" % plan["expires_at"])
    return problems


def _show(value, unit=""):
    return "-" if value is None else "%s%s" % (value, unit)


def plan_text(plan):
    """The plan as lines a person can approve from."""
    request, out = plan["request"], []
    volumes = request["volumes"]
    if plan["ok"]:
        pool, servers = plan["pool"], plan["servers"]
        who = servers[0]["name"] if len(servers) == 1 else "%d hosts" % len(servers)
        where = "%s, pool %s (%s)" % (plan["array"]["name"], pool["pool_id"], pool["pool_name"])
        if plan["existing_volumes"]:
            out.append("PLAN: give %s access to %d existing volumes on %s. No volume is created." % (who, len(plan["volumes"]), where))
            for v in plan["volumes"]:
                out.append("  Volume: %s (volume ID %s, %d GB), attached to %s%s" % (
                    v["name"], v["id"], v["capacity_mib"] // GIB_IN_MIB, ", ".join(v["attached_to"]) or "no server yet",
                    " at LUN %s" % ", ".join(map(str, v["luns"])) if v["luns"] else ""))
        else:
            out += [
                "PLAN: %d x %d GB for %s on %s" % (len(plan["volumes"]), volumes["capacity_gb"], who, where),
                "  Volumes: %s" % ", ".join(v["name"] for v in plan["volumes"]),
                "  Pool use: %s%% now, up to %s%% once the volumes are full" % (pool["used_pct"], pool["used_after_pct"]),
                "  Why this pool: %s" % (
                    "best ranked" if not pool["holds_host_volumes"]
                    else "it already holds %s volumes" % ("this host's" if len(servers) == 1 else "these hosts'")),
            ]
        out.append("  Busiest parity group: %s. Processor: %s" % (_show(pool["busy_pct"], "%"), _show(pool["mpb_busy_pct"], "%")))
        if len(servers) > 1:
            out.append("  Every host below gets every volume.")
        for server in servers:
            out.append("  Server %s: %s" % (
                server["name"], "already registered" if server["exists"] else "will be registered as %s" % plan["os_type"]))
            out += ["    New path: %s on %s to %s" % (path["hba_wwn"], path["fabric"], ", ".join(path["port_ids"]))
                    for path in server["new_paths"]]
            if not server["new_paths"]:
                out.append("    Paths: already has enough, so its zoning is not changed")
        for fabric, zones in sorted(plan["zones"].items()):
            out += ["  New zone on %s: %s" % (fabric, z["name"]) for z in zones]
        out.append("  Expires: %s" % plan["expires_at"])
    elif volumes.get("existing"):
        out.append("NOT POSSIBLE: %s could not be given to the hosts. Nothing will be changed." % ", ".join(volume_names(volumes)))
    else:
        out.append("NO PLACEMENT FOUND for %s x %s GB. Nothing will be changed." % (
            volumes["count"], volumes["capacity_gb"]))
    if plan["flags"]:
        out += ["CHECK BEFORE APPROVING:"] + ["  ! %s" % f for f in plan["flags"]]
    out.append("POOLS CONSIDERED:")
    for row in plan["considered_pools"]:
        verdict = "; ".join(row["reasons"]) if row["reasons"] else "ok"
        out.append("  %s pool %s (%s): used %s, busy %s, processor %s: %s" % (
            row["array"], row["pool_id"], row["pool_name"], _show(row["used_pct"], "%"), _show(row["busy_pct"], "%"),
            _show(row["mpb_busy_pct"], "%"), verdict))
    if plan["considered_ports"]:
        out.append("PORTS CONSIDERED:")
        for row in plan["considered_ports"]:
            rate = None if row["kib_s"] is None else int(row["kib_s"] / 1024)
            luns = "" if row["lun_count"] is None else ", %d LUNs" % row["lun_count"]
            out.append("  %s %s (%s): %d WWNs%s, %s: %s" % (
                row["array"], row["port_id"], row["fabric"] or "no fabric", row["wwn_count"], luns,
                _show(rate, " MiB/s"), "; ".join(row["reasons"]) or "ok"))
    return out


def find_gaps(plan, servers, volumes):
    """Compare the array with the plan after a run. Empty means everything is in place.

    volumes come from reading each one by its ID, because only that reply lists LUNs.
    """
    gaps, ids, new_ports = [], {}, {}
    for wanted in plan["servers"]:
        server = next((s for s in servers if (s.get("nickname") or s.get("nick_name")) == wanted["name"]), None)
        if not server:
            gaps.append("server %s is missing" % wanted["name"])
            continue
        ids[wanted["name"]] = server["id"]
        have = {normalize_wwn(p["hba_wwn"]): set(p.get("port_ids") or [])
                for p in server.get("paths") or [] if p.get("hba_wwn")}
        for path in wanted["new_paths"]:
            missing = sorted(set(path["port_ids"]) - have.get(path["hba_wwn"], set()))
            new_ports.setdefault(wanted["name"], set()).update(set(path["port_ids"]) - set(missing))
            if missing:
                gaps.append("%s: %s has no path to %s" % (wanted["name"], path["hba_wwn"], ", ".join(missing)))
    for wanted in plan["volumes"]:
        matches = [v for v in volumes if v.get("nickname") == wanted["name"]]
        if len(matches) != 1:
            gaps.append("volume %s: %d found, expected 1" % (wanted["name"], len(matches)))
            continue
        volume = matches[0]
        attached = {x["server_id"] for x in volume.get("luns") or []}
        missing = [name for name, server_id in ids.items() if server_id not in attached]
        if missing:
            gaps.append("volume %s is not attached to %s" % (wanted["name"], ", ".join(missing)))
        for name in [n for n in ids if n not in missing]:
            ports = {x["port_id"] for x in volume["luns"] if x["server_id"] == ids[name]}
            hidden = sorted(new_ports.get(name, set()) - ports)
            if hidden:
                gaps.append("volume %s is attached to %s, but not through %s" % (wanted["name"], name, ", ".join(hidden)))
        if volume.get("pool_id") != plan["pool"]["pool_id"]:
            gaps.append("volume %s is in pool %s" % (wanted["name"], volume.get("pool_id")))
        if volume.get("total_capacity_in_mb") != wanted["capacity_mib"]:
            gaps.append("volume %s is %s MiB" % (wanted["name"], volume.get("total_capacity_in_mb")))
    return gaps


def lun_report(volumes, servers):
    """LUN IDs by volume, as {"lines": what each host got, "differ": shared volumes with more than one LUN ID}."""
    names = {s["id"]: s.get("nickname") or s.get("nick_name") for s in servers}
    lines, differ = [], []
    for volume in volumes:
        by_lun = {}
        for x in volume.get("luns") or []:
            by_lun.setdefault(x["lun"], set()).add(names.get(x["server_id"]) or "server ID %s" % x["server_id"])
        lines.append("%s: %s" % (volume.get("nickname"), "; ".join(
            "LUN %s on %s" % (lun, ", ".join(sorted(who))) for lun, who in sorted(by_lun.items())) or "not attached"))
        if len(by_lun) > 1 and len({x["server_id"] for x in volume["luns"]}) > 1:
            differ.append(volume.get("nickname"))
    return {"lines": lines, "differ": differ}


def step_failures(steps):
    """Return the failures that Hitachi's modules put in a reply marked as successful.

    The server module lists them under errors. The volume module mixes them into comments, starting with "Failed".
    """
    found = []
    for step in steps:
        for reply in step.get("results") or [step]:
            texts = [str(t) for t in reply.get("errors") or []]
            texts += [str(t) for t in reply.get("comments") or [] if str(t).startswith("Failed")]
            item = reply.get("item")
            name = (item.get("nickname") or item.get("name")) if isinstance(item, dict) else None
            found += [("%s: %s" % (name, t) if name else t).rstrip(". ") for t in texts]
    return found


class FilterModule(object):
    def filters(self):
        return {
            "vsso_check_request": check_request,
            "vsso_build_plan": build_plan,
            "vsso_check_plan": check_plan,
            "vsso_plan_text": plan_text,
            "vsso_wwn": normalize_wwn,
            "vsso_volume_names": volume_names,
            "vsso_gaps": find_gaps,
            "vsso_cannot_attach": cannot_attach,
            "vsso_parse_hosts": parse_hosts,
            "vsso_lun_report": lun_report,
            "vsso_failures": step_failures,
            "vsso_subscription_ok": subscription_ok,
            "vsso_reuse_aliases": reuse_aliases,
            "vsso_hba": lambda wwn: {"hba_wwn": normalize_wwn(wwn)},
        }
