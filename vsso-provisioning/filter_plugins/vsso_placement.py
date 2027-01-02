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
  * a request can name a virtual storage machine (VSM). Its volumes then get LDEV IDs, virtual LDEV IDs, LUN IDs and host groups
    chosen here, inside the VSM, and only the arrays of that VSM are considered
  * for clusters that span sites, an array at the host's own site can be put first (off unless a site is given)
"""

from __future__ import absolute_import, division, print_function

__metaclass__ = type

import copy
import hashlib
import itertools
import json
import re
from datetime import datetime, timedelta, timezone

try:
    from ansible.errors import AnsibleFilterError
except ImportError:  # unit tests without Ansible
    class AnsibleFilterError(Exception):
        pass

PLAN_VERSION = 3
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


# ---------------------------------------------------------------- virtual storage machines

VSM_KEYS = ("virtual_model", "virtual_serial", "virtual_ldev_ranges")
LAST_LDEV = 0xFEFF
NOT_SET, GAD_RESERVE = 65534, 65535  # what the array reports in place of a virtual LDEV ID
LAST_LUN = 1023
LAST_HOST_GROUP = 254
# Host mode and the host mode options Hitachi sets by default on VSP One Block for each operating system.
HOST_MODES = {"Linux": ("LINUX", [68]), "HP-UX": ("HP", [12, 60]), "Solaris": ("SOLARIS", []), "AIX": ("AIX", [15]),
              "VMware": ("VMWARE_EXTENSION", [54, 63, 68, 110]), "Windows": ("WINDOWS_EXTENSION", [110])}


def _hex(ldev_id):
    return "0x%04X" % ldev_id


def _ldev_number(text):
    """Read an LDEV ID written as 0x1000, 4096, 10:00 or 00:10:00."""
    text = str(text).strip()
    if re.match(r"^(00:)?[0-9A-Fa-f]{2}:[0-9A-Fa-f]{2}$", text):
        return int(text.replace(":", ""), 16)
    return int(text, 16 if text.lower().startswith("0x") else 10)


def _range_lines(ranges):
    """Read virtual LDEV ranges given with a request: "array first-last" on each line, or a dictionary."""
    if isinstance(ranges, dict):
        return dict(ranges)
    found = {}
    for line in str(ranges or "").splitlines():
        if line.strip():
            array, _space, text = line.strip().partition(" ")
            found[array.rstrip(":")] = "".join(text.split())
    return found


def find_vsm(name, vsms, ranges=None):
    """Return the checked definition of the VSM a request names, or None when it names none.

    name is a VSM in vsms, or the virtual serial number of any VSM. One that is not in vsms gets its model from the arrays.
    Any other name can only be that of a resource group on an array. Its serial is then empty until name_vsm has looked it up.
    ranges comes with the request. It replaces the range in the definition for each array it lists.
    """
    given = _range_lines(ranges)
    name, vsms = str(name or "").strip(), vsms or {}
    if name.lower() in ("", "none"):
        if given:
            raise AnsibleFilterError("vsso_virtual_ldev_ranges is set, but the request names no VSM")
        return None
    if name not in vsms and re.match(r"^[0-9]+$", name):
        known = sorted(n for n, v in vsms.items() if str((v or {}).get("virtual_serial") or "").strip() == name)
        if len(known) > 1:
            raise AnsibleFilterError("%s in vsso_vsms all have serial number %s. Name the one to use" % (", ".join(known), name))
        serial, name = name, known[0] if known else "VSM " + name
        if not known:
            vsms = {name: {"virtual_serial": serial}}
    elif name not in vsms:
        if given or vsms:
            return {"name": name, "model": "", "serial": "", "ranges": {}}
        raise AnsibleFilterError("%s has no virtual LDEV ranges. Give them with the request in vsso_virtual_ldev_ranges" % name)
    spec, problems, ranges = dict(vsms[name] or {}), [], {}
    spec["virtual_ldev_ranges"] = dict(spec.get("virtual_ldev_ranges") or {}, **given)
    problems += ["%s is not a setting" % k for k in sorted(set(spec) - set(VSM_KEYS))]
    if not spec.get("virtual_serial"):
        problems.append("virtual_serial is missing")
    if not spec["virtual_ldev_ranges"]:
        problems.append("it has no virtual LDEV ranges. Give them with the request in vsso_virtual_ldev_ranges, or in vsso_vsms")
    serial = str(spec.get("virtual_serial") or "").strip()
    if serial and not re.match(r"^\d+$", serial):
        problems.append("virtual_serial '%s' is not a number" % serial)
    for array, text in sorted((spec.get("virtual_ldev_ranges") or {}).items()):
        try:
            first, last = [_ldev_number(part) for part in str(text).split("-")]
        except ValueError:
            problems.append("the range of %s is '%s', not two LDEV IDs such as 0x1000-0x1FFF" % (array, text))
            continue
        if not 0 <= first <= last <= LAST_LDEV:
            problems.append("the range of %s, %s, must rise and stay within 0x0000-%s" % (array, text, _hex(LAST_LDEV)))
        problems += ["the ranges of %s and %s overlap" % (other, array)
                     for other, (low, high) in sorted(ranges.items()) if first <= high and low <= last]
        ranges[array] = [first, last]
    if problems:
        raise AnsibleFilterError("%s is not valid: %s" % (name, "; ".join(problems)))
    return {"name": name, "model": str(spec.get("virtual_model") or "").strip(), "serial": serial, "ranges": ranges}


def name_vsm(vsm, resource_groups, serials, vsms=None, ranges=None):
    """Return the checked VSM whose resource group has the name in a request.

    resource_groups and serials hold what each array reports, by array name. One match is enough.
    """
    found, known = {}, []
    for array, groups in sorted(resource_groups.items()):
        for group in groups or []:
            serial = str(group.get("virtual_serial_number") or "").strip()
            virtual = serial not in ("", str(serials[array]))
            if virtual:
                known.append("%s on %s (%s)" % (group.get("name"), array, serial))
            if group.get("name") == vsm["name"]:
                found[array] = serial if virtual else ""
    if not found:
        raise AnsibleFilterError("no VSM is named '%s' in vsso_vsms or as a resource group on the arrays that answered. These have: %s"
                                 % (vsm["name"], ", ".join(known) or "no VSM"))
    if "" in found.values():
        raise AnsibleFilterError("resource group %s on %s does not belong to a VSM"
                                 % (vsm["name"], ", ".join(a for a, s in sorted(found.items()) if not s)))
    if len(set(found.values())) > 1:
        raise AnsibleFilterError("resource group %s stands for different VSMs: %s. Give the virtual serial number instead"
                                 % (vsm["name"], ", ".join("%s on %s" % (s, a) for a, s in sorted(found.items()))))
    return dict(find_vsm(next(iter(found.values())), vsms, ranges), name=vsm["name"])


def _vsm_groups(vsm, resource_groups):
    return [g for g in resource_groups or [] if str(g.get("virtual_serial_number") or "") == vsm["serial"]]


def vsm_reads(vsm, resource_groups):
    """The reads that list every LDEV of a VSM on one array, as a list of specs for hv_ldev_facts.

    One reply holds 1000 LDEVs. A small resource group fits in one, which also lists LDEV IDs that are still undefined. A larger
    one is read by ID range, which lists only defined LDEVs. vsm_unread then names the IDs to read one by one.
    """
    specs = []
    for group in _vsm_groups(vsm, resource_groups):
        ids = sorted(int(i) for i in group.get("ldevs") or [])
        if len(ids) <= 1000:
            specs += [{"resource_group_id": group["id"], "count": 1000}] if ids else []
            continue
        while ids:
            specs.append({"start_ldev_id": ids[0], "end_ldev_id": min(ids[0] + 999, LAST_LDEV)})
            ids = [i for i in ids if i > ids[0] + 999]
    return specs


def vsm_unread(vsm, resource_groups, ldevs, count=0, also=()):
    """LDEV IDs to read one by one: the lowest ones of the VSM not seen yet, enough for a request, and those a plan names."""
    seen = {v["ldev_id"] for v in ldevs}
    ids = sorted({int(i) for g in _vsm_groups(vsm, resource_groups) for i in g.get("ldevs") or []} - seen - {0})
    return sorted(set(ids[:int(count) + 20 if count else 0]) | ({int(i) for i in also} - seen))


def _missing_ldevs(vsm, resource_groups, ldevs, count):
    """How many free LDEV IDs a VSM lacks for a request."""
    return int(count) - len([v for v in vsm_state(vsm, resource_groups, ldevs)["ldevs"] if _is_free(v)])


def vsm_spare_reads(vsm, resource_groups, name, ldevs, count=0):
    """The reads that show which LDEV IDs of an array's range are in use. None when the VSM has enough free ones."""
    if name not in vsm["ranges"] or not count or _missing_ldevs(vsm, resource_groups, ldevs, count) <= 0:
        return []
    first, last = vsm["ranges"][name]
    return [{"start_ldev_id": i, "end_ldev_id": min(i + 999, last)} for i in range(first, last + 1, 1000)]


def vsm_spare_ids(vsm, resource_groups, name, ldevs, in_use, count=0):
    """LDEV IDs that could be added to a VSM: in the array's range, not in use, and in no resource group but meta_resource."""
    if not vsm_spare_reads(vsm, resource_groups, name, ldevs, count):
        return []
    taken = {0} | {v["ldev_id"] for v in in_use} | {int(i) for g in resource_groups for i in g.get("ldevs") or []}
    first, last = vsm["ranges"][name]
    spare = (i for i in range(first, last + 1) if i not in taken)
    return list(itertools.islice(spare, _missing_ldevs(vsm, resource_groups, ldevs, count) + 20))


def vsm_state(vsm, resource_groups, ldevs, others=()):
    """Keep what matters of a VSM on one array: the resource groups, the VSM's LDEVs, and those in others that are not in it."""
    ours = {g["id"]: {int(i) for i in g.get("ldevs") or []} for g in _vsm_groups(vsm, resource_groups)}
    inside = set().union(*ours.values()) if ours else set()
    groups = [{"id": g["id"], "name": g.get("name"), "serial": str(g.get("virtual_serial_number") or ""),
               "model": g.get("virtual_model"), "ports": g.get("ports") or [],
               "host_groups": [[h.get("port_id") or h.get("port"), h["id"]] for h in g.get("host_groups") or []]}
              for g in resource_groups or []]
    kept, others = {}, {int(i) for i in others}
    for v in ldevs:
        if v["ldev_id"] in inside or v["ldev_id"] in others:
            virtual = v.get("virtual_ldev_id")
            kept[v["ldev_id"]] = {
                "id": v["ldev_id"], "name": v.get("name") or "", "group_id": v.get("resource_group_id"),
                "defined": not str(v.get("emulation_type") or "").upper().startswith("NOT DEFINED"),
                "virtual_id": None if virtual in (None, -1, "") else int(virtual),
                "pool_id": v.get("pool_id"), "mib": v.get("total_capacity_in_mb") or 0,
                "sharing": v.get("is_data_reduction_share_enabled"),
                "saving": str(v.get("deduplication_compression_mode") or "").lower(),
                "luns": [{"port_id": p.get("port_id"), "number": p.get("host_group_number"), "lun": p.get("lun"),
                          "group": p.get("host_group_name")} for p in v.get("ports") or []]}
    return {"groups": groups, "ldevs": [kept[i] for i in sorted(kept) if i in inside],
            "outside": [kept[i] for i in sorted(kept) if i not in inside]}


def vsm_refresh(vsm, resource_groups, ldevs, ids, before):
    """Update what an earlier read kept of a VSM, after reading only its resource groups and the LDEVs in ids.

    An LDEV in ids that the array did not return is left out. What was known of it before must not pass for its present state.
    """
    state, read = vsm_state(vsm, resource_groups, ldevs, ids), {int(i) for i in ids}
    inside = {int(i) for g in _vsm_groups(vsm, resource_groups) for i in g.get("ldevs") or []}
    kept = [v for v in before["ldevs"] if v["id"] in inside and v["id"] not in read]
    return dict(state, ldevs=sorted(state["ldevs"] + kept, key=lambda v: v["id"]))


def _is_free(ldev):
    """A VSM's own LDEV ID that a new volume can take. One set aside for global-active device has another virtual ID."""
    return bool(ldev["id"]) and not ldev["defined"] and ldev["virtual_id"] in (None, NOT_SET)


def _can_be_added(ldev):
    """An undefined LDEV ID outside every resource group. Its virtual ID, if shown, is its own and is cleared when it is added."""
    return bool(ldev["id"]) and not ldev["defined"] and ldev["group_id"] == 0 and ldev["virtual_id"] in (None, NOT_SET, ldev["id"])


def _virtual_id(ldev):
    """The ID hosts see. An LDEV without a virtual ID shows its own."""
    return ldev["id"] if ldev["virtual_id"] is None else ldev["virtual_id"]


def _virtual_ids_in_use(arrays):
    """Every virtual LDEV ID of a VSM and who holds it. An LDEV keeps its ID when it moves, so all arrays count."""
    used = {}
    for name, array in arrays.items():
        for ldev in array["vsm"]["ldevs"]:
            if _virtual_id(ldev) not in (NOT_SET, GAD_RESERVE):
                used.setdefault(_virtual_id(ldev), set()).add((name, ldev["id"]))
    return used


def _same_model(one, other):
    return re.sub(r"[^a-z0-9]", "", str(one).lower()) == re.sub(r"[^a-z0-9]", "", str(other).lower())


def _with_model(vsm, arrays):
    """Fill in the model of a VSM from the first array that reports one, when the request gave only its serial number."""
    models = [g["model"] for n in sorted(arrays) for g in arrays[n]["vsm"]["groups"] if g["serial"] == vsm["serial"] and g["model"]]
    return vsm if vsm["model"] or not models else dict(vsm, model=str(models[0]))


def _vsm_problems(vsm, arrays):
    """Compare a VSM's definition with every array, both ways. Empty means they agree."""
    problems = []
    for name in sorted(vsm["ranges"]):
        if name not in arrays:
            problems.append("%s is part of %s but could not be read. All its arrays are needed, to be sure a virtual LDEV ID is free on each"
                            % (name, vsm["name"]))
    for name, array in sorted(arrays.items()):
        if str(array["serial"]) == vsm["serial"]:
            problems.append("serial %s is %s itself, not a VSM" % (vsm["serial"], name))
            continue
        groups = [g for g in array["vsm"]["groups"] if g["serial"] == vsm["serial"]]
        if name in vsm["ranges"] and not groups:
            others = sorted({"%s (%s)" % (g["serial"], g["model"]) for g in array["vsm"]["groups"] if g["serial"]})
            problems.append("%s has no VSM with serial %s. It has: %s" % (name, vsm["serial"], ", ".join(others) or "none"))
        if groups and name not in vsm["ranges"]:
            problems.append("%s also holds %s, but has no virtual LDEV range" % (name, vsm["name"]))
        problems += ["%s reports %s as model '%s', not '%s'" % (name, vsm["name"], m, vsm["model"])
                     for m in sorted({str(g["model"]) for g in groups}) if not _same_model(m, vsm["model"])]
    return problems


def _wwns(group):
    return {normalize_wwn(w["id"] if isinstance(w, dict) else w) for w in group.get("wwns") or []}


def _number(group):
    return group.get("host_group_number") if group.get("host_group_id") is None else group["host_group_id"]


def _vsm_view(vsm, array, hosts):
    """What one array offers a request inside a VSM: host groups, free host group IDs, and where host WWNs already are.

    The VSM's own free host group IDs come first, then IDs that no resource group has and that apply can add.
    """
    ours = [g for g in array["vsm"]["groups"] if g["serial"] == vsm["serial"]]
    reserved = {(port, number) for g in ours for port, number in g["host_groups"]}
    defined = {(g["port_id"], _number(g)): g for g in array.get("host_groups") or []}
    free, outside = {}, {}
    for port, number in sorted(reserved - set(defined)):
        free.setdefault(port, []).append(number)
    claimed = {(port, number) for g in array["vsm"]["groups"] for port, number in g["host_groups"]} | set(defined)
    for port in array.get("port_fabrics") or {}:
        free.setdefault(port, []).extend(n for n in range(1, LAST_HOST_GROUP + 1) if (port, n) not in claimed)
    for key, group in defined.items():
        for wwn in _wwns(group) if key not in reserved else ():
            outside.setdefault(wwn, set()).add(group["port_id"])
    return {"vsm": vsm, "inside": {k: g for k, g in defined.items() if k in reserved}, "free": free, "outside": outside,
            "ldevs": {v["id"]: v for v in array["vsm"]["ldevs"]}, "reserved": reserved,
            "spare": [v["id"] for v in array["vsm"]["outside"] if _can_be_added(v)],
            "names": {(g["port_id"], g.get("host_group_name")): k for k, g in defined.items()},
            "wwns": {normalize_wwn(h["wwn"]) for host in hosts for h in host["hbas"]},
            "others": {p: g["name"] for g in array["vsm"]["groups"] if g not in ours for p in g["ports"]}, "groups": []}


def _rate_vsm_ports(rows, view):
    """Add the reasons a port cannot take a new host group in the VSM."""
    for port_id, row in rows.items():
        if port_id in view["others"]:
            row["reasons"].append("port belongs to resource group %s, outside %s" % (view["others"][port_id], view["vsm"]["name"]))
        elif not view["free"].get(port_id):
            row["reasons"].append("no host group ID is free on this port")


def _group_name(vsm, host):
    return "%s_%s" % (host["name"], vsm["serial"])


def _vsm_host(view, host):
    """Find a host in the VSM's host groups. Returns ({wwn: [ports]}, {wwn: ports it cannot use}, problem)."""
    wanted = [normalize_wwn(h["wwn"]) for h in host["hbas"]]
    paths, blocked = {}, {w: set(view["outside"].get(w, ())) for w in wanted}
    for (port_id, _id), group in sorted(view["inside"].items()):
        members = _wwns(group)
        if not members & set(wanted):
            continue
        strangers = sorted(members - view["wwns"])
        if strangers:
            return {}, {}, ("host group %s on %s also holds WWN %s, which is not in the request and would get the volumes too. "
                            "Add it to the request" % (group.get("host_group_name"), port_id, ", ".join(strangers)))
        for wwn in members & set(wanted):
            paths.setdefault(wwn, []).append(port_id)
    for port_id, name in view["names"]:
        # A host group of that name without this host's WWNs belongs to something else.
        if name == _group_name(view["vsm"], host) and not any(port_id in p for p in paths.values()):
            for wwn in wanted:
                blocked[wwn].add(port_id)
    return paths, blocked, None


def _add_host_groups(view, rows, host, new_paths):
    """Put a host's paths in host groups: the ones it has, or a new one on each new port."""
    wanted = {normalize_wwn(h["wwn"]) for h in host["hbas"]}
    mine = {}
    for (port_id, number), group in sorted(view["inside"].items()):
        if _wwns(group) & wanted:
            entry = next((g for g in view["groups"] if (g["port_id"], g["number"]) == (port_id, number)), None)
            if not entry:
                entry = {"port_id": port_id, "number": number, "name": group.get("host_group_name"), "exists": True,
                         "host_mode": group.get("host_mode"), "hosts": [], "wwns": sorted(_wwns(group)), "add_wwns": []}
                view["groups"].append(entry)
            entry["hosts"].append(host["name"])
            mine[port_id] = entry
    for path in new_paths:
        for port_id in path["port_ids"]:
            if port_id not in mine:
                number = view["free"][port_id].pop(0)
                mine[port_id] = {"port_id": port_id, "number": number, "name": _group_name(view["vsm"], host),
                                 "exists": False, "add_id": (port_id, number) not in view["reserved"], "hosts": [host["name"]], "wwns": [], "add_wwns": []}
                view["groups"].append(mine[port_id])
                if not view["free"][port_id]:
                    rows[port_id]["reasons"].append("this request uses the last free host group ID")
            mine[port_id]["add_wwns"].append(path["hba_wwn"])
            mine[port_id]["wwns"].append(path["hba_wwn"])


def _vsm_ldevs(view, name, count, used):
    """Choose free LDEV IDs and virtual LDEV IDs, lowest first. Returns ([(id, virtual id)], problem).

    When the VSM has too few LDEV IDs, unused ones from the array's range make up the rest.
    """
    vsm = view["vsm"]
    first, last = vsm["ranges"][name]
    own = [i for i, v in sorted(view["ldevs"].items()) if _is_free(v)]
    free = (own + view["spare"])[:count]
    if len(free) < count:
        return [], ("%s has %d free LDEV IDs in %s and %d more that could be added from %s-%s. The request needs %d" % (
            name, len(own), vsm["name"], len(view["spare"]), _hex(first), _hex(last), count))
    taken, pairs = set(), []
    for ldev_id in free:
        # The same number on both sides is the easiest to follow, so it is used when the range allows.
        choices = itertools.chain([ldev_id], range(max(first, 1), last + 1))
        virtual = next((v for v in choices if first <= v <= last and v not in taken and not used.get(v, set()) - {(name, ldev_id)}), None)
        if virtual is None:
            return [], "the virtual LDEV range of %s in %s, %s-%s, has too few unused IDs" % (name, vsm["name"], _hex(first), _hex(last))
        taken.add(virtual)
        pairs.append((ldev_id, virtual))
    return pairs, None


def _vsm_luns(view, volumes):
    """Give each volume one LUN ID that is free in every host group of the request. Returns a problem or None.

    A volume that hosts already have keeps its LUN ID.
    """
    used = {}
    for entry in view["groups"]:
        for path in (view["inside"].get((entry["port_id"], entry["number"])) or {}).get("lun_paths") or []:
            used.setdefault(int(path["lun"]), set()).add(path["ldev_id"])
    for volume in sorted(volumes, key=lambda v: not v["luns"]):
        here = {(x["port_id"], x["number"]) for x in (view["ldevs"][volume["id"]]["luns"] if volume["luns"] else [])}
        complete = all((g["port_id"], g["number"]) in here for g in view["groups"])
        options = volume["luns"] or range(LAST_LUN + 1)
        lun = next((n for n in options if complete or not used.get(n, set()) - {volume["id"]}), None)
        if lun is None:
            return "volume %s is at LUN %s on other hosts, but these hosts already use that LUN for another volume" % (
                volume["name"], ", ".join(map(str, volume["luns"]))) if volume["luns"] else "no LUN ID is free on every host"
        used.setdefault(lun, set()).add(volume["id"])
        volume["lun"] = lun
    return None


def _vsm_flags(view, volumes, os_type):
    out = ["volume %s already has more than one LUN ID (%s)" % (v["name"], ", ".join(map(str, v["luns"]))) for v in volumes if len(v["luns"]) > 1]
    mode = HOST_MODES[os_type][0].split("_")[0][:3]
    out += ["host group %s on %s has host mode %s, which is not the usual one for %s. It is left as it is" % (
        g["name"], g["port_id"], g["host_mode"], os_type) for g in view["groups"]
        if g["exists"] and g["host_mode"] and not str(g["host_mode"]).upper().startswith(mode)]
    return out


def _as_volumes(array):
    """A VSM's LDEVs in the form _find_existing reads."""
    return [{"id": v["id"], "nickname": v["name"], "pool_id": v["pool_id"], "total_capacity_in_mb": int(v["mib"]),
             "capacity_saving": "DISABLE" if v["saving"] in ("disabled", "disable") else v["saving"],
             "is_data_reduction_share_enabled": v["sharing"],
             "luns": [{"lun": x["lun"], "server_id": x["group"]} for x in v["luns"]]} for v in array["vsm"]["ldevs"] if v["defined"]]


def _same_size(mib, planned):
    """The module rounds sizes to two decimals of a GB or TB, so 1100 GB comes back as 1.07 TB."""
    return abs(mib - planned) <= max(1, 0.006 * planned)


def locked_connection(connection, lock):
    """Connect with the session that holds the lock. Hitachi's modules use its token only when no login is given."""
    token = ((lock or {}).get("locked_resource_groups") or {}).get("lock_token")
    if not token:
        return connection
    return dict({k: v for k, v in connection.items() if k not in ("username", "password")}, api_token=token)


def vsm_work(plan, arrays, host_groups, pool=None, limits=None):
    """Compare the arrays of a VSM with a plan. Returns what stops it, what is left to do, and what each host group has.

    arrays maps each array of the VSM to {"serial", "vsm"}. host_groups are those on the planned ports. Without a pool, the pool is not
    checked. Apply calls this before it
    changes anything, again under the lock, and once more at the end, when nothing may be left.
    """
    target, vsm = plan["array"]["name"], plan["vsm"]
    problems, volumes, groups, lines = _vsm_problems(vsm, arrays), [], [], []
    if problems:
        return {"problems": problems, "add": {}, "not_added": [], "volumes": [], "groups": [], "left": [], "lines": []}
    state = arrays[target]["vsm"]
    ldevs = {v["id"]: v for v in state["ldevs"]}
    outside = {v["id"]: v for v in state["outside"]}
    new_ldevs, new_numbers = [], {}
    used = _virtual_ids_in_use(arrays)

    for want in plan["volumes"]:
        ldev, label = ldevs.get(want["id"]), "LDEV %s" % _hex(want["id"])
        if not ldev and want.get("add_id") and want["id"] in outside:
            ldev = outside[want["id"]]
            if not _can_be_added(ldev):
                problems.append("%s is no longer free to add to %s" % (label, vsm["name"]))
                continue
            new_ldevs.append(want["id"])
        if not ldev:
            problems.append("%s is no longer part of %s, or could not be read" % (label, vsm["name"]))
            continue
        if ldev["defined"]:
            if ldev["name"] != want["name"]:
                problems.append("%s is now in use as '%s'" % (label, ldev["name"]) if ldev["name"] else
                                "%s is defined but has no name. If an earlier run was cut off there, delete that empty LDEV or name it %s" % (label, want["name"]))
            elif ldev["pool_id"] != plan["pool"]["pool_id"] or not _same_size(ldev["mib"], want["capacity_mib"]):
                problems.append("%s, %s, is in pool %s with %d MiB" % (label, ldev["name"], ldev["pool_id"], ldev["mib"]))
            elif ldev["saving"] in ("disabled", "disable") or ldev["sharing"] is False:
                problems.append("%s, %s, has no capacity saving or data reduction sharing, so it cannot be attached" % (label, ldev["name"]))
            elif ldev["virtual_id"] not in (None, NOT_SET, want["virtual_id"]):
                problems.append("%s, %s, now has virtual ID %s" % (label, ldev["name"], _hex(ldev["virtual_id"])))
        elif plan["existing_volumes"]:
            problems.append("%s, %s, no longer exists" % (label, want["name"]))
        elif want["id"] in ldevs and ldev["virtual_id"] not in (None, NOT_SET):
            problems.append("%s is now set aside, with virtual ID %s" % (label, _hex(ldev["virtual_id"])))
        holders = sorted(used.get(want["virtual_id"], set()) - {(target, want["id"])})
        if holders:
            problems.append("virtual LDEV ID %s is now used by %s" % (
                _hex(want["virtual_id"]), ", ".join("%s LDEV %s" % (a, _hex(i)) for a, i in holders)))
        right = _virtual_id(ldev) == want["virtual_id"]
        if not ldev["defined"] or not right:
            volumes.append({"name": want["name"], "id": want["id"], "capacity_mib": want["capacity_mib"], "create": not ldev["defined"],
                            "virtual_id": None if right else want["virtual_id"]})

    defined = {(g["port_id"], _number(g)): g for g in host_groups or []}
    ours = [g for g in state["groups"] if g["serial"] == vsm["serial"]]
    reserved = {(p, n) for g in ours for p, n in g["host_groups"]}
    elsewhere = {(p, n) for g in state["groups"] if g not in ours for p, n in g["host_groups"]}
    names = {v["id"]: v["name"] for v in plan["volumes"]}
    found = {}
    for want in plan["host_groups"]:
        key, label = (want["port_id"], want["number"]), "host group %s on %s" % (want["name"], want["port_id"])
        group = defined.get(key)
        if key not in reserved and want.get("add_id") and not group and key not in elsewhere:
            new_numbers.setdefault(want["port_id"], []).append(want["number"])
        elif key not in reserved:
            problems.append("host group ID %s on %s is not free to use in %s any more" % (want["number"], want["port_id"], vsm["name"]))
        if group and group.get("host_group_name") != want["name"]:
            problems.append("host group ID %s on %s is now in use as %s" % (want["number"], want["port_id"], group.get("host_group_name")))
            continue
        if not group and want["exists"]:
            problems.append("%s no longer exists" % label)
            continue
        have = _wwns(group or {})
        strangers = sorted(have - set(want["wwns"]))
        if strangers:
            problems.append("%s now also holds WWN %s" % (label, ", ".join(strangers)))
        for other_key, other in sorted(defined.items()):
            if other_key != key and other["port_id"] == want["port_id"]:
                moved = sorted(_wwns(other) & set(want["add_wwns"]))
                if moved:
                    problems.append("WWN %s is now in host group %s on %s" % (", ".join(moved), other.get("host_group_name"), want["port_id"]))
                if not group and other.get("host_group_name") == want["name"]:
                    problems.append("%s already has a host group named %s, with ID %s" % (want["port_id"], want["name"], other_key[1]))
        luns = {p["ldev_id"]: int(p["lun"]) for p in (group or {}).get("lun_paths") or []}
        for volume in plan["volumes"]:
            if volume["id"] in luns:
                found.setdefault(volume["id"], {}).setdefault(luns[volume["id"]], []).append("%s (%s)" % (want["name"], want["port_id"]))
            elif volume["lun"] in luns.values():
                problems.append("LUN %s in %s is now used by another volume" % (volume["lun"], label))
        groups.append({"name": want["name"], "port_id": want["port_id"], "number": want["number"], "create": not group,
                       "wwns": [w for w in want["wwns"] if w not in have],
                       "luns": [{"ldev": v["id"], "lun": v["lun"]} for v in plan["volumes"] if v["id"] not in luns]})

    new_mib = sum(v["capacity_mib"] for v in volumes if v["create"])
    if pool and not problems:
        total, room = pool.get("total_pool_capacity_mb") or 0, pool.get("available_volume_capacity_mb") or 0
        if str(pool.get("pool_status")).upper() not in ("NORMAL", "POLN"):
            problems.append("pool status is %s" % pool.get("pool_status"))
        if new_mib and (not total or 100.0 * (total - room + new_mib) / total > limits["pool_used_limit_pct"]):
            problems.append("the pool no longer has room within its limit of %s%%" % limits["pool_used_limit_pct"])
        if new_mib and not subscription_ok(pool, new_mib):
            problems.append("the volumes would take the pool over its subscription limit")

    add = {}
    if new_ldevs or new_numbers:
        add = {"group_id": min(g["id"] for g in ours), "ldevs": new_ldevs,
               "host_groups": [{"port_id": p, "ids": sorted(n)} for p, n in sorted(new_numbers.items())]}
    left = ["LDEV ID %s is not in %s" % (_hex(i), vsm["name"]) for i in new_ldevs]
    left += ["host group ID %s on %s is not in %s" % (n, p, vsm["name"]) for p, ids in sorted(new_numbers.items()) for n in sorted(ids)]
    added = list(left)
    left += ["volume %s is not %s" % (v["name"], "created" if v["create"] else "at its virtual LDEV ID") for v in volumes]
    for g in groups:
        label = "host group %s on %s" % (g["name"], g["port_id"])
        if g["create"]:
            left.append("%s is missing" % label)
            continue
        left += ["%s lacks WWN %s" % (label, w) for w in g["wwns"]]
        left += ["%s lacks volume %s" % (label, names[x["ldev"]]) for x in g["luns"]]
    for v in plan["volumes"]:
        lines.append("%s: LDEV %s, virtual LDEV %s, %s" % (v["name"], _hex(v["id"]), _hex(v["virtual_id"]), "; ".join(
            "LUN %s in %s" % (lun, ", ".join(where)) for lun, where in sorted(found.get(v["id"], {}).items())) or "not attached"))
    return {"problems": problems, "add": add, "not_added": added, "volumes": volumes, "groups": groups, "left": left, "lines": lines}


# ---------------------------------------------------------------- pools

def _not_fresh(load):
    return load.get("not_fresh_reason") or "load data is stale (newest sample: %s)" % (
        load.get("latest_sample") or "none in the window")


def _host_pools(hosts, arrays, views):
    """Every (array, pool ID) that already holds volumes of these hosts. With a VSM, only volumes inside it count."""
    found = set()
    for name, array in arrays.items():
        if views:
            view = views.get(name) or {"inside": {}}
            ldevs = [p["ldev_id"] for g in view["inside"].values() if _wwns(g) & view["wwns"] for p in g.get("lun_paths") or []]
            found |= {(name, view["ldevs"][i]["pool_id"]) for i in ldevs if i in view["ldevs"]}
            continue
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
    site, vsm = request.get("site"), request.get("vsm")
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
            if vsm and name not in vsm["ranges"]:
                reject("the array is not part of %s" % vsm["name"])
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


def _pick_ports(rows, hbas, existing, paths_per_hba, server_ports=(), new_luns=0, blocked=None):
    """Choose ports for each HBA. Returns (new paths, chosen ids, problem).

    server_ports are the ports any WWN of the host already uses, including WWNs that are not in the request.
    blocked names ports that one WWN cannot use, because it is already in another host group there.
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
                       and p not in have and p not in picked and p not in (blocked or {}).get(wwn, ())]
            if not options:
                taken = sorted(p for p in (blocked or {}).get(wwn, ()) if p in rows and rows[p]["fabric"] == hba["fabric"])
                return [], [], "fabric %s has too few usable ports for %d path(s) from %s%s" % (
                    hba["fabric"], paths_per_hba, wwn,
                    ". On %s this host already has a host group outside the VSM" % ", ".join(taken) if taken else "")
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
                   and r["ctl"] not in controllers and p not in used and p not in (blocked or {}).get(last["hba_wwn"], ())]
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


def _place_hosts(hosts, array, load, policy, new_luns, view=None):
    """Give every host its paths on one array. Returns (servers, port rows, chosen ports by host, problem)."""
    rows = _rate_ports(array, load, policy)
    if view:
        _rate_vsm_ports(rows, view)
    shown = copy.deepcopy(rows)  # the plan shows each port as it is before this request
    servers, chosen = [], {}
    for host in hosts:
        if view:
            server = None
            existing, blocked, problem = _vsm_host(view, host)
            server_ports = {q for ports in existing.values() for q in ports}
        else:
            blocked = None
            server, existing, problem = _existing_server(array, host)
            server_ports = {q for path in (server or {}).get("paths") or [] for q in path.get("port_ids") or []}
        if not problem:
            new_paths, chosen[host["name"]], problem = _pick_ports(
                rows, host["hbas"], existing, int(policy["paths_per_hba"]), server_ports, new_luns, blocked)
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
        if view:
            _add_host_groups(view, rows, host, new_paths)
        servers.append({"name": host["name"], "exists": bool(existing) if view else bool(server), "id": (server or {}).get("id"),
                        "hbas": [normalize_wwn(h["wwn"]) for h in host["hbas"]], "new_paths": new_paths})
    return servers, shown, chosen, None


def _find_existing(names, arrays, vsm=None):
    """Find volumes that must already exist. Returns (array name, volumes in LUN order, problem)."""
    where = {n: [(name, v) for name, a in sorted(arrays.items()) for v in a.get("volumes") or [] if v.get("nickname") == n]
             for n in names}
    missing = [n for n in names if not where[n]]
    if missing:
        return None, [], "no array that could be read has a volume named %s%s" % (
            ", ".join(missing), " in %s" % vsm["name"] if vsm else "")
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


def _planned_volumes(names, spec, found, array, pairs, view):
    """The volumes of a plan: the ones found, or new ones with the LDEV IDs chosen for them in a VSM."""
    if not spec.get("existing"):
        size = int(spec["capacity_gb"]) * GIB_IN_MIB
        return [dict({"name": n, "id": None, "capacity_mib": size, "attached_ids": [], "attached_to": [], "luns": []},
                     **({"id": pairs[i][0], "virtual_id": pairs[i][1], "add_id": pairs[i][0] not in view["ldevs"]} if pairs else {})) for i, n in enumerate(names)]
    nicknames = {s["id"]: s.get("nickname") or s.get("nick_name") for s in array.get("servers") or []}
    volumes = []
    for v in found:
        ids = sorted({x["server_id"] for x in v.get("luns") or []})
        volumes.append({"name": v["nickname"], "id": v["id"], "capacity_mib": v["total_capacity_in_mb"],
                        "attached_ids": [] if view else ids,
                        "attached_to": ids if view else [nicknames.get(i) or "server ID %s" % i for i in ids],
                        "luns": sorted({x["lun"] for x in v.get("luns") or []})})
        if view:
            volumes[-1]["virtual_id"] = _virtual_id(view["ldevs"][v["id"]])
    return volumes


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
    vsm, views, vsm_problems = request.get("vsm"), {}, []
    if vsm:
        vsm = _with_model(vsm, arrays)
        vsm_problems = _vsm_problems(vsm, arrays)
        views = {} if vsm_problems else {n: _vsm_view(vsm, arrays[n], hosts) for n in vsm["ranges"]}
        virtual_ids = {} if vsm_problems else _virtual_ids_in_use({n: arrays[n] for n in vsm["ranges"]})
    host_pools = _host_pools(hosts, arrays, views) if policy.get("keep_host_together") and not existing else []
    home = host_pools[0] if len(host_pools) == 1 else None
    pools = _rank_pools(request, arrays, metrics, policy, home)
    plan = {"version": PLAN_VERSION, "ok": False, "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "expires_at": (now + timedelta(minutes=int(policy["plan_valid_minutes"]))).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "request": request, "flags": ["%s: could not be read, so it was not considered" % name for name in unread or []],
            "considered_pools": pools, "considered_ports": []}

    found = []
    if vsm_problems:
        plan["flags"] += vsm_problems
        for pool in pools:
            pool.update(eligible=False, reasons=pool["reasons"] or ["%s cannot be used, for the reasons above" % vsm["name"]])
        pools = []
    elif not vsm and request.get("vsm_choices"):
        plan["flags"].append("no VSM was chosen, so this is placed on an array itself. To use one, set vsso_vsm to %s" % " or ".join(
            sorted(request["vsm_choices"])))
    if existing and not vsm_problems:
        home_array, found, problem = _find_existing(
            names, {n: dict(arrays[n], volumes=_as_volumes(arrays[n])) for n in views} if vsm else arrays, vsm)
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

        for host in [] if vsm else hosts:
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
        array, view = arrays[name], views.get(name)
        if name not in placed:
            servers, rows, chosen, problem = _place_hosts(
                hosts, array, metrics.get(str(array["serial"])) or {}, policy, len(names), view)
            taken = sorted(set(names) & {v["nickname"] for v in (array.get("volumes") or []) + (_as_volumes(array) if view else [])})
            if taken and not existing:
                problem = "volume name %s is already used there. To give hosts that volume, set vsso_use_existing_volumes" % taken[0]
            pairs = []
            if view and not existing and not problem:
                pairs, problem = _vsm_ldevs(view, name, len(names), virtual_ids)
            volumes = _planned_volumes(names, request["volumes"], found, array, pairs, view)
            if view and not problem:
                problem = _vsm_luns(view, volumes)
            placed[name] = (servers, rows, chosen, volumes, problem)
            plan["considered_ports"] += [dict(r, array=name) for _i, r in sorted(rows.items())]
        servers, rows, chosen, volumes, problem = placed[name]
        if problem:
            pool["eligible"] = False
            pool["reasons"].append(problem)
            continue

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
            "vsm": {k: vsm[k] for k in ("name", "model", "serial", "ranges")} if vsm else None,
            "host_groups": view["groups"] if view else [],
        })
        if vsm:
            mode, options = HOST_MODES[request["os_type"]]
            plan["vsm"].update(host_mode=mode, host_mode_options=sorted(set(options) | {int(o) for o in plan["os_type_options"]}))
        plan["flags"] += ["%s pool %s: %s" % (name, pool["pool_id"], f) for f in pool["flags"]]
        plan["flags"] += _vsm_flags(view, volumes, request["os_type"]) if view else _lun_flags(servers, volumes, array)
        if home and home != (name, pool["pool_id"]):
            rows_there = [row for row in pools if row["holds_host_volumes"]]
            why = [r for row in rows_there for r in row["reasons"]] if rows_there else ["it is not an open systems pool"]
            plan["flags"].append("%s volumes are on %s pool %s, which was not chosen: %s" % (
                (whose,) + home + ("; ".join(why) or "another pool ranked higher",)))
        for port_id in sorted({p for s in servers for path in s["new_paths"] for p in path["port_ids"]}):
            plan["flags"] += ["%s port %s: %s" % (name, port_id, f) for f in rows[port_id]["flags"]]
        if request["os_type"] != "VMware" and len({s["name"] for s in servers} | {n for v in volumes for n in v["attached_to"]} - {g["name"] for g in plan["host_groups"]}) > 1:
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
        vsm = plan["vsm"]
        if vsm:
            where += " in %s" % vsm["name"]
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
        if vsm:
            out.append("  VSM: %s, which hosts see as a %s with serial %s. It spans %s" % (
                vsm["name"], vsm["model"], vsm["serial"], ", ".join(sorted(vsm["ranges"]))))
            out += ["  %s: LDEV %s, virtual LDEV %s, LUN %s on every host" % (v["name"], _hex(v["id"]), _hex(v["virtual_id"]), v["lun"])
                    for v in plan["volumes"]]
            ids = ["LDEV %s" % _hex(v["id"]) for v in plan["volumes"] if v.get("add_id")]
            ids += ["host group %s on %s" % (g["number"], g["port_id"]) for g in plan["host_groups"] if g.get("add_id")]
            if ids:
                out.append("  Unused IDs to add to the VSM first: %s" % ", ".join(ids))
        out.append("  Busiest parity group: %s. Processor: %s" % (_show(pool["busy_pct"], "%"), _show(pool["mpb_busy_pct"], "%")))
        if len(servers) > 1:
            out.append("  Every host below gets every volume.")
        for server in servers:
            if vsm:
                out.append("  Host %s: %s" % (server["name"], "already in the VSM" if server["exists"] else "new to the VSM"))
            else:
                out.append("  Server %s: %s" % (
                    server["name"], "already registered" if server["exists"] else "will be registered as %s" % plan["os_type"]))
            out += ["    New path: %s on %s to %s" % (path["hba_wwn"], path["fabric"], ", ".join(path["port_ids"]))
                    for path in server["new_paths"]]
            if not server["new_paths"]:
                out.append("    Paths: already has enough, so its zoning is not changed")
        for g in plan["host_groups"]:
            out.append("  Host group %s on %s (ID %s): %s%s" % (
                g["name"], g["port_id"], g["number"], "already there" if g["exists"] else "new, host mode %s, options %s" % (
                    vsm["host_mode"], ", ".join(map(str, vsm["host_mode_options"])) or "none"),
                ", gains %s" % ", ".join(g["add_wwns"]) if g["add_wwns"] else ""))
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
            "vsso_find_vsm": find_vsm,
            "vsso_name_vsm": name_vsm,
            "vsso_vsm_reads": lambda groups, vsm: vsm_reads(vsm, groups),
            "vsso_vsm_unread": lambda groups, vsm, ldevs, count=0, also=(): vsm_unread(vsm, groups, ldevs, count, also),
            "vsso_vsm_spare_reads": lambda groups, vsm, name, ldevs, count=0: vsm_spare_reads(vsm, groups, name, ldevs, count),
            "vsso_vsm_spare_ids": lambda groups, vsm, name, ldevs, in_use, count=0: vsm_spare_ids(vsm, groups, name, ldevs, in_use, count),
            "vsso_vsm_state": lambda groups, vsm, ldevs, others=(): vsm_state(vsm, groups, ldevs, others),
            "vsso_vsm_refresh": lambda groups, vsm, ldevs, ids, before: vsm_refresh(vsm, groups, ldevs, ids, before),
            "vsso_vsm_work": vsm_work,
            "vsso_locked_connection": locked_connection,
            "vsso_wwn_specs": lambda wwns: [{"wwn": w.upper()} for w in wwns],
            "vsso_hba": lambda wwn: {"hba_wwn": normalize_wwn(wwn)},
        }
