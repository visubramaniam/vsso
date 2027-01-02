"""Selection rules, tested without Ansible, an array or VSP 360."""
import copy
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "filter_plugins"))
import vsso_placement as p  # noqa: E402

NOW = datetime(2026, 12, 22, 22, 0, tzinfo=timezone.utc)
POLICY = {"pool_busy_limit_pct": 50, "mpb_busy_limit_pct": 60, "pool_used_limit_pct": 80,
          "port_transfer_limit_mib_s": 1500, "port_max_wwns": 64, "paths_per_hba": 2,
          "stale_array_action": "exclude", "min_coverage_pct": 80, "remote_site_action": "allow", "plan_valid_minutes": 240}
H1, H2 = "1000000000000001", "1000000000000002"
TB = 1024 * 1024


def port(port_id, n, **extra):
    return dict({"port_id": port_id, "port_type": "FIBRE", "port_mode": "SCSI", "port_attributes": ["TAR"],
                 "lun_security_setting": True, "wwn": "50060e80%08x" % n}, **extra)


def array(serial, used_tb=3, seed=0, **extra):
    ids = ["CL1-A", "CL2-A", "CL1-B", "CL2-B", "CL3-A", "CL4-A"]
    return dict({
        "serial": serial, "site": "site-1", "model": "VSP One B85", "excluded_pools": [], "port_layout": {},
        "port_fabrics": {"CL1-A": "Fabric-A", "CL2-A": "Fabric-A", "CL1-B": "Fabric-B", "CL2-B": "Fabric-B",
                         "CL3-A": "Fabric-A", "CL4-A": "Fabric-B"},
        "pools": [{"pool_id": 0, "pool_name": "Main", "pool_status": "NORMAL", "total_pool_capacity_mb": 45 * TB,
                   "available_volume_capacity_mb": (45 - used_tb) * TB}],
        "ports": [port(i, seed + n) for n, i in enumerate(ids)], "port_links": [], "host_groups": [], "servers": [],
        "volumes": []}, **extra)


def load(busy=(0, 0), mpb=10, fresh=True, rate=100):
    ports = ["CL1-A", "CL2-A", "CL1-B", "CL2-B", "CL3-A", "CL4-A"]
    return {"fresh": fresh, "latest_sample": "2026-12-22T21:30:00Z" if fresh else None, "coverage_pct": 100.0,
            "parity_groups": {"1-%d" % (i + 1): {"drive_type": "SSD NVMe", "busy_pct": b} for i, b in enumerate(busy)},
            "mpbs": {"MPB0": {"busy_pct": mpb}}, "pools": {"0": ["1-%d" % (i + 1) for i in range(len(busy))]},
            "ports": {i: {"kib_s": rate} for i in ports}}


def request(**volumes):
    return {"hosts": [{"name": "esx-01", "hbas": [{"wwn": "10:00:00:00:00:00:00:01", "fabric": "Fabric-A"},
                                                  {"wwn": H2, "fabric": "Fabric-B"}]}], "os_type": "VMware",
            "volumes": dict({"base_name": "ds", "count": 2, "capacity_gb": 500}, **volumes), "drive_type": "any"}


def build(arrays, loads, req=None, **policy):
    return p.build_plan(req or request(), arrays, loads, dict(POLICY, **policy), now=NOW)


def reasons(plan, name):
    return " ".join(r for row in plan["considered_pools"] if row["array"] == name for r in row["reasons"])


def test_least_used_pool_wins():
    plan = build({"A": array("1"), "B": array("2", used_tb=1)}, {"1": load(), "2": load()})
    assert plan["ok"] and plan["array"]["name"] == "B"
    assert [v["name"] for v in plan["volumes"]] == ["ds001", "ds002"]


def test_processor_load_breaks_a_tie():
    plan = build({"A": array("1"), "B": array("2")}, {"1": load(mpb=24), "2": load(mpb=11)})
    assert plan["array"]["name"] == "B"


def test_busiest_parity_group_decides_not_the_first():
    plan = build({"A": array("1", used_tb=1), "B": array("2")}, {"1": load(busy=(0, 90)), "2": load()})
    assert plan["array"]["name"] == "B" and "1-2 is 90% busy" in reasons(plan, "A")


def test_processor_limit():
    assert "processor is 61% busy" in reasons(build({"A": array("1")}, {"1": load(mpb=61)}), "A")


def test_stale_array_is_excluded_and_flagged():
    plan = build({"A": array("1", used_tb=0), "B": array("2")}, {"1": load(fresh=False), "2": load()})
    assert plan["array"]["name"] == "B" and "stale" in reasons(plan, "A")
    assert any(f.startswith("A: load data is stale") for f in plan["flags"])


def test_stale_array_allowed_only_as_last_resort():
    loads = {"1": load(fresh=False), "2": load()}
    plan = build({"A": array("1", used_tb=0), "B": array("2", used_tb=20)}, loads, stale_array_action="allow")
    assert plan["array"]["name"] == "B"
    plan = build({"A": array("1")}, loads, stale_array_action="allow")
    assert plan["ok"] and any("stale" in f for f in plan["flags"]) and plan["pool"]["busy_pct"] is None


def test_array_missing_from_metrics_counts_as_stale():
    assert not build({"A": array("1")}, {})["ok"]


def test_missing_history_is_flagged_not_hidden():
    data = load()
    data["parity_groups"]["1-2"]["busy_pct"] = None
    plan = build({"A": array("1")}, {"1": data})
    assert plan["ok"] and any("parity group 1-2" in f for f in plan["flags"])


def test_low_coverage_is_flagged():
    assert any("only 40" in f for f in build({"A": array("1")}, {"1": dict(load(), coverage_pct=40.0)})["flags"])


def test_short_history_is_excluded_or_flagged():
    short = dict(load(fresh=False), not_fresh_reason="too little load history (hours with samples: 1, needed: 24)")
    plan = build({"A": array("1", used_tb=0), "B": array("2")}, {"1": short, "2": load()})
    assert plan["array"]["name"] == "B" and "too little load history" in reasons(plan, "A")
    plan = build({"A": array("1")}, {"1": dict(load(), history_pct=20.0)})
    assert plan["ok"] and any("only 20.0% of the window" in f for f in plan["flags"])


def test_capacity_limit_counts_the_new_volumes():
    plan = build({"A": array("1", used_tb=35)}, {"1": load()}, request(count=10, capacity_gb=200))
    assert "would be 82" in reasons(plan, "A") and not plan["ok"]


def test_mainframe_pool_is_excluded_by_name_and_id():
    for value in ("Main", 0):
        assert "mainframe" in reasons(build({"A": array("1", excluded_pools=[value])}, {"1": load()}), "A")


def test_mainframe_pool_is_recognised_from_analytics():
    assert "mainframe" in reasons(build({"A": array("1")}, {"1": dict(load(), mainframe_pools=["0"])}), "A")


def test_drive_type():
    req = request()
    req["drive_type"] = "ssd"
    assert build({"A": array("1")}, {"1": load()}, req)["ok"]
    req["drive_type"] = "SAS"
    assert "drive type is SSD NVMe" in reasons(build({"A": array("1")}, {"1": load()}, req), "A")


def test_ports_follow_fabric_and_spread_over_controllers():
    plan = build({"A": array("1")}, {"1": load()}, paths_per_hba=1)
    ports = [q for path in plan["servers"][0]["new_paths"] for q in path["port_ids"]]
    assert len(ports) == 2 and {p.controller_of(q)[0] for q in ports} == {"CTL1", "CTL2"}
    fabrics = array("1")["port_fabrics"]
    assert all(fabrics[q] == path["fabric"] for path in plan["servers"][0]["new_paths"] for q in path["port_ids"])


def test_fewest_wwns_first():
    groups = [{"port_id": q, "wwns": [{"id": "200000000000000%d" % i}]} for i, q in enumerate(["CL1-A", "CL2-A"])]
    plan = build({"A": array("1", host_groups=groups)}, {"1": load()}, paths_per_hba=1)
    assert plan["servers"][0]["new_paths"][0]["port_ids"] == ["CL3-A"]


def test_one_controller_is_avoided_even_when_it_has_fewest_wwns():
    groups = [{"port_id": q, "wwns": [{"id": "2000000000000001"}]} for q in ("CL2-A", "CL2-B", "CL4-A")]
    plan = build({"A": array("1", host_groups=groups)}, {"1": load()}, paths_per_hba=1)
    ports = [q for path in plan["servers"][0]["new_paths"] for q in path["port_ids"]]
    assert {p.controller_of(q)[0] for q in ports} == {"CTL1", "CTL2"}


@pytest.mark.parametrize("change, text", [
    ({"port_type": "FICON"}, "port type is FICON"), ({"port_mode": "FC-NVMe"}, "NVMe"),
    ({"port_attributes": ["RCU"]}, "not a target"), ({"lun_security_setting": False}, "LUN security"),
    ({"wwn": ""}, "no WWN")])
def test_unusable_ports(change, text):
    a = array("1")
    a["ports"][0].update(change)
    plan = build({"A": a}, {"1": load()})
    row = [r for r in plan["considered_ports"] if r["port_id"] == "CL1-A"][0]
    assert text in " ".join(row["reasons"])
    assert "CL1-A" not in str(plan["servers"][0]["new_paths"])


def test_link_down_unmapped_and_busy_ports():
    a, data = array("1", port_links=[{"id": "CL1-A", "actual_port_speed": "LINK_DOWN"}]), load()
    del a["port_fabrics"]["CL2-A"]
    data["ports"]["CL3-A"]["kib_s"] = 1501 * 1024
    plan = build({"A": a}, {"1": data})
    assert not plan["ok"] and "too few usable ports" in reasons(plan, "A")


def test_next_array_is_used_when_the_best_has_no_ports():
    a = array("1", used_tb=0)
    a["port_fabrics"] = {}
    plan = build({"A": a, "B": array("2")}, {"1": load(), "2": load()})
    assert plan["array"]["name"] == "B"
    assert {r["array"] for r in plan["considered_ports"]} == {"A", "B"}


def test_existing_host_keeps_its_paths():
    server = {"id": 7, "nickname": "esx-01", "protocol": "FC",
              "paths": [{"hba_wwn": H1, "port_ids": ["CL1-A", "CL2-A"]}, {"hba_wwn": H2, "port_ids": ["CL1-B"]}]}
    plan = build({"A": array("1", servers=[server])}, {"1": load()})
    assert plan["servers"][0]["exists"] and [x["hba_wwn"] for x in plan["servers"][0]["new_paths"]] == [H2]
    assert len(plan["servers"][0]["new_paths"][0]["port_ids"]) == 1 and list(plan["zones"]) == ["Fabric-B"]


def test_wwn_owned_by_another_server_blocks_the_array():
    server = {"id": 7, "nickname": "other", "paths": [{"hba_wwn": H1.upper(), "port_ids": []}]}
    assert "already belongs to server other" in reasons(build({"A": array("1", servers=[server])}, {"1": load()}), "A")


def test_used_volume_name_blocks_the_array():
    assert "ds002 is already used" in reasons(build({"A": array("1", volumes=[{"nickname": "ds002"}])}, {"1": load()}), "A")


def test_zone_holds_one_hba_and_its_ports():
    plan = build({"A": array("1")}, {"1": load()})
    zone = plan["zones"]["Fabric-A"][0]
    assert zone["aliases"][0]["wwn"] == "10:00:00:00:00:00:00:01" and len(zone["aliases"]) == 3
    assert "-" not in zone["name"]


def test_existing_aliases_are_found_by_wwn():
    zones = build({"A": array("1")}, {"1": load()})["zones"]["Fabric-A"]
    host, first, second = zones[0]["aliases"]
    defined = [{"alias_name": "OLD-1", "member_entry": {"alias_entry_name": first["wwn"].upper()}},
               {"alias_name": "GROUP", "member_entry": {"alias_entry_name": [second["wwn"], "1,2"]}}]
    got = p.reuse_aliases(zones, defined)[0]["aliases"]
    assert [(a["name"], a["exists"]) for a in got] == [(host["name"], False), ("OLD-1", True), (second["name"], False)]
    with pytest.raises(p.AnsibleFilterError):
        p.reuse_aliases(zones, [{"alias_name": host["name"], "member_entry": {"alias_entry_name": ["1,2"]}}])


def test_single_fabric_host_is_flagged():
    req = request()
    req["hosts"][0]["hbas"].pop()
    assert any("one fabric only" in f for f in build({"A": array("1")}, {"1": load()}, req)["flags"])


@pytest.mark.parametrize("path, value", [
    (("hosts", 0, "name"), "bad name; x"), (("os_type",), "BeOS"), (("hosts", 0, "hbas"), []), (("hosts",), []),
    (("volumes", "count"), 0), (("volumes", "count"), 101), (("volumes", "capacity_gb"), 1.5),
    (("volumes", "base_name"), "a" * 31)])
def test_bad_requests(path, value):
    req = target = request()
    for step in path[:-1]:
        target = target[step]
    target[path[-1]] = value
    assert p.check_request(req)


def test_duplicate_wwn_is_rejected():
    req = request()
    req["hosts"][0]["hbas"][1]["wwn"] = H1
    assert "listed twice" in p.check_request(req)[0]


def test_plan_checks():
    plan = build({"A": array("1")}, {"1": load()})
    assert p.check_plan(plan, now=NOW) == []
    assert "expired" in p.check_plan(plan, now=NOW + timedelta(hours=5))[0]
    changed = copy.deepcopy(plan)
    changed["pool"]["pool_id"] = 9
    assert "changed" in p.check_plan(changed, now=NOW)[0]
    assert p.check_plan("", now=NOW)


def test_plan_does_not_depend_on_input_order():
    arrays, loads = {"A": array("1"), "B": array("2")}, {"1": load(), "2": load()}
    assert build(arrays, loads) == build(dict(reversed(list(arrays.items()))), loads)


def test_text_shows_failure_reasons():
    text = "\n".join(p.plan_text(build({"A": array("1")}, {})))
    assert "NO PLACEMENT FOUND" in text and "stale" in text


def test_find_gaps():
    plan = build({"A": array("1")}, {"1": load()})
    server = {"id": 7, "nickname": "esx-01", "paths": plan["servers"][0]["new_paths"]}
    volumes = [{"nickname": v["name"], "pool_id": 0, "total_capacity_in_mb": 500 * 1024,
                "luns": [{"lun": i, "port_id": q, "server_id": 7} for path in server["paths"] for q in path["port_ids"]]}
               for i, v in enumerate(plan["volumes"])]
    assert p.find_gaps(plan, [server], volumes) == []
    assert "ds002: 0 found" in p.find_gaps(plan, [server], volumes[:1])[0]
    assert "server esx-01 is missing" in p.find_gaps(plan, [], volumes)
    assert "has no path" in p.find_gaps(plan, [dict(server, paths=[])], volumes)[0]
    lost = volumes[1]["luns"].pop()["port_id"]
    assert p.find_gaps(plan, [server], volumes) == ["volume ds002 is attached to esx-01, but not through " + lost]
    volumes[1]["luns"] = []
    assert p.find_gaps(plan, [server], volumes) == ["volume ds002 is not attached to esx-01"]


def test_local_array_beats_an_emptier_remote_one():
    arrays = {"near": array("1", used_tb=20), "far": array("2", used_tb=0, site="site-2")}
    loads = {"1": load(), "2": load()}
    assert build(arrays, loads)["array"]["name"] == "far", "without a host site, only load counts"
    req = request()
    req["site"] = "site-1"
    plan = build(arrays, loads, req)
    assert plan["array"]["name"] == "near" and not plan["flags"]
    loads["1"] = load(mpb=90)
    plan = build(arrays, loads, req)
    assert plan["array"]["name"] == "far" and any("cross between sites" in f for f in plan["flags"])
    assert not build(arrays, loads, req, remote_site_action="exclude")["ok"]


def test_unknown_site_is_flagged():
    req = request()
    req["site"] = "DC9"
    assert any("no array that could be read is at the host's site" in f for f in build({"A": array("1")}, {"1": load()}, req)["flags"])


def test_shipped_port_maps():
    """With the port maps in the inventory, a host on both fabrics fits either B85."""
    yaml = pytest.importorskip("yaml")
    with open(os.path.join(os.path.dirname(__file__), "..", "inventory", "hosts.yml")) as f:
        hosts = yaml.safe_load(f)["all"]["children"]["vsso_arrays"]["hosts"]
    assert list(hosts) == ["ARRAY-B85-1", "ARRAY-B85-2"]
    for name, settings in hosts.items():
        ports = [port("CL%d-A" % n, n) for n in range(1, 9)]
        plan = build({name: array(settings["vsso_serial"], port_fabrics=settings["vsso_port_fabrics"], ports=ports)},
                     {settings["vsso_serial"]: load()})
        picked = {x["fabric"]: x["port_ids"] for x in plan["servers"][0]["new_paths"]}
        assert picked == {"Fabric-A": ["CL1-A", "CL3-A"], "Fabric-B": ["CL2-A", "CL4-A"]}


def host_on(pools, port_1="CL1-A", port_2="CL1-B"):
    server = {"id": 7, "nickname": "esx-01", "protocol": "FC",
              "paths": [{"hba_wwn": H1, "port_ids": [port_1]}, {"hba_wwn": H2, "port_ids": [port_2]}]}
    return {"servers": [server], "host_pools": pools}


def test_new_volumes_join_the_hosts_other_volumes():
    arrays = {"A": array("1", used_tb=20, **host_on([0])), "B": array("2", used_tb=1)}
    loads = {"1": load(), "2": load()}
    plan = build(arrays, loads, keep_host_together=True)
    assert plan["array"]["name"] == "A" and "already holds this host's volumes" in "\n".join(p.plan_text(plan))
    assert build(arrays, loads, keep_host_together=False)["array"]["name"] == "B"


def test_limits_win_over_keeping_a_host_together():
    arrays = {"A": array("1", **host_on([0])), "B": array("2", used_tb=20)}
    plan = build(arrays, {"1": load(busy=(0, 90)), "2": load()}, keep_host_together=True)
    assert plan["array"]["name"] == "B"
    assert any("host's volumes are on A pool 0, which was not chosen: parity group 1-2 is 90% busy" in f for f in plan["flags"])


def test_host_in_several_pools_gets_no_preference():
    arrays = {"A": array("1", used_tb=20, **host_on([0])), "B": array("2", used_tb=1, **host_on([0]))}
    plan = build(arrays, {"1": load(), "2": load()}, keep_host_together=True)
    assert plan["array"]["name"] == "B" and any("several pools (A pool 0, B pool 0)" in f for f in plan["flags"])


def test_host_group_without_a_server_is_flagged():
    groups = [{"port_id": "CL1-A", "wwns": [{"id": H1}]}]
    assert any("belongs to no registered server" in f for f in build({"A": array("1", host_groups=groups)}, {"1": load()})["flags"])
    known = array("1", host_groups=groups, **host_on([]))
    assert not any("no registered server" in f for f in build({"A": known}, {"1": load()})["flags"])


def test_processor_can_rank_first():
    arrays, loads = {"A": array("1", used_tb=1), "B": array("2", used_tb=20)}, {"1": load(mpb=30), "2": load(mpb=10)}
    assert build(arrays, loads)["array"]["name"] == "A"
    assert build(arrays, loads, rank_processor_first=True)["array"]["name"] == "B"
    del loads["2"]["mpbs"]["MPB0"]
    assert build(arrays, loads, rank_processor_first=True)["array"]["name"] == "A", "unknown load ranks last"


def subscribed(rate, located_tb):
    a = array("1")
    a["pools"][0].update(virtual_volume_capacity_rate=rate, total_located_capacity_mb=located_tb)
    return a


def test_subscription_limit():
    # 45 TB pool, limit 200%: 90 TB may be subscribed, and the request adds just under 1 TB.
    assert build({"A": subscribed(200, 89 * TB)}, {"1": load()})["ok"]
    plan = build({"A": subscribed(200, 89.5 * TB)}, {"1": load()})
    assert not plan["ok"] and "subscribed, the pool's limit is 200%" in reasons(plan, "A")
    assert build({"A": subscribed(-1, 500 * TB)}, {"1": load()})["ok"], "-1 means no limit"
    plan = build({"A": subscribed(200, None)}, {"1": load()})
    assert plan["ok"] and any("subscribed capacity is not known" in f for f in plan["flags"])


def test_two_wwns_of_a_host_do_not_share_a_port():
    req = request()
    req["hosts"][0]["hbas"][1]["fabric"] = "Fabric-A"
    groups = [{"port_id": q, "wwns": [{"id": "20000000000000%02d" % i} for i in range(9)]} for q in ("CL2-A", "CL3-A")]
    plan = build({"A": array("1", host_groups=groups)}, {"1": load()}, req, paths_per_hba=1)
    first, second = [x["port_ids"][0] for x in plan["servers"][0]["new_paths"]]
    assert first == "CL1-A" and second == "CL2-A"
    # Three ports for four paths: sharing is allowed when nothing else is left.
    assert build({"A": array("1")}, {"1": load()}, req)["ok"]


def test_ports_can_be_balanced_by_luns():
    def groups():
        yield {"port_id": "CL1-A", "wwns": [], "lun_paths": [{}] * 40}
        yield {"port_id": "CL2-A", "wwns": [{"id": "2000000000000001"}], "lun_paths": [{}] * 5}
        yield {"port_id": "CL3-A", "wwns": [], "lun_paths": [{}] * 30}
    arrays = {"A": array("1", host_groups=list(groups()))}
    by_hosts = build(arrays, {"1": load()}, paths_per_hba=1)
    by_volumes = build(arrays, {"1": load()}, paths_per_hba=1, port_balance="volumes")
    assert by_hosts["servers"][0]["new_paths"][0]["port_ids"] == ["CL1-A"]
    assert by_volumes["servers"][0]["new_paths"][0]["port_ids"] == ["CL2-A"]
    assert "5 LUNs" in "\n".join(p.plan_text(by_volumes))
    with pytest.raises(p.AnsibleFilterError):
        build(arrays, {"1": load()}, port_balance="luns")


# ---------------------------------------------------------------- several hosts

def cluster(count=3, **volumes):
    lines = ["esx-%02d 10:00:00:00:00:00:01:%02x Fabric-A 10:00:00:00:00:00:02:%02x Fabric-B" % (i, i, i) for i in range(1, count + 1)]
    return dict(request(**volumes), hosts=p.parse_hosts("\n".join(lines)))


def test_hosts_can_be_written_on_one_line_or_several():
    one = p.parse_hosts("esx-01 %s Fabric-A %s Fabric-B\n\n  esx-02 1000000000000003 Fabric-A\n" % (H1, H2))
    several = p.parse_hosts("esx-01 %s Fabric-A\nesx-02 1000000000000003 Fabric-A\nesx-01 %s Fabric-B" % (H1, H2))
    assert one == several and [len(h["hbas"]) for h in one] == [2, 1]
    assert p.parse_hosts("", " esx-01 ", "%s Fabric-A\n%s Fabric-B" % (H1, H2)) == one[:1], "the form for one host still works"
    with pytest.raises(p.AnsibleFilterError):
        p.parse_hosts("esx-01 %s Fabric-A" % H1, "esx-01", "")


@pytest.mark.parametrize("text, message", [
    ("esx-01", "needs at least one WWN"), ("esx-01 %s" % H1, "has no fabric"), ("esx-01 %s Fabric-A %s" % (H1, H2), "has no fabric"),
    ("esx-01 %s Fabric-A\nesx-02 %s Fabric-A" % (H1, H1), "listed twice"),
    ("esx-01 %s Fabric-A\nESX-01 %s Fabric-A" % (H1, H2), "host ESX-01 is listed twice"), ("esx-01 Fabric-A %s" % H1, "is not a WWN")])
def test_bad_host_lists(text, message):
    assert message in "; ".join(p.check_request(dict(request(), hosts=p.parse_hosts(text))))


def test_cluster_shares_one_array_and_spreads_over_ports():
    plan = build({"A": array("1"), "B": array("2", used_tb=1)}, {"1": load(), "2": load()}, cluster(), paths_per_hba=1)
    assert plan["array"]["name"] == "B" and [s["name"] for s in plan["servers"]] == ["esx-01", "esx-02", "esx-03"]
    ports = [q for s in plan["servers"] for path in s["new_paths"] for q in path["port_ids"]]
    assert len(set(ports)) == 6, "three hosts with two WWNs each fit six ports without sharing"
    assert [len(z) for z in plan["zones"].values()] == [3, 3] and len({z["name"] for f in plan["zones"].values() for z in f}) == 6
    assert plan["pool"]["used_after_pct"] == build({"B": array("2", used_tb=1)}, {"2": load()})["pool"]["used_after_pct"], "shared, so counted once"
    text = "\n".join(p.plan_text(plan))
    assert "2 x 500 GB for 3 hosts on B" in text and "Every host below gets every volume" in text
    assert not plan["flags"]


def test_wwn_limit_counts_the_hosts_in_the_request():
    assert build({"A": array("1")}, {"1": load()}, cluster(3), paths_per_hba=1, port_max_wwns=1)["ok"]
    plan = build({"A": array("1")}, {"1": load()}, cluster(4), paths_per_hba=1, port_max_wwns=1)
    assert not plan["ok"] and "esx-04: fabric Fabric-A has too few usable ports" in reasons(plan, "A")


def test_one_blocked_host_blocks_the_array():
    server = {"id": 7, "nickname": "other", "paths": [{"hba_wwn": "1000000000000202", "port_ids": []}]}
    plan = build({"A": array("1", servers=[server])}, {"1": load()}, cluster())
    assert not plan["ok"] and "esx-02: WWN 1000000000000202 already belongs to server other" in reasons(plan, "A")


def existing(luns=(0, 1), servers=(7,), **extra):
    """An array where esx-01 already has ds001 and ds002."""
    volumes = [dict({"id": 20 + i, "nickname": "ds00%d" % (i + 1), "pool_id": 0, "total_capacity_in_mb": 512000, "capacity_saving": "COMPRESSION",
                     "is_data_reduction_share_enabled": True,
                     "luns": [{"lun": lun, "port_id": "CL1-A", "server_id": s} for s in servers]}, **extra) for i, lun in enumerate(luns)]
    paths = [{"hba_wwn": "1000000000000101", "port_ids": ["CL1-A"]}, {"hba_wwn": "1000000000000201", "port_ids": ["CL2-B"]}]
    return array("1", servers=[{"id": 7, "nickname": "esx-01", "protocol": "FC", "paths": paths}], volumes=volumes,
                 server_volume_counts={"7": len(volumes)})


def join(count=3):
    return cluster(count, existing=True, capacity_gb=0)


def test_hosts_join_existing_volumes_where_they_are():
    plan = build({"A": existing(), "B": array("2", used_tb=0)}, {"1": load(), "2": load()}, join(), paths_per_hba=1)
    assert plan["ok"] and plan["array"]["name"] == "A" and [v["id"] for v in plan["volumes"]] == [20, 21]
    assert plan["pool"]["used_pct"] == plan["pool"]["used_after_pct"]
    assert [bool(s["new_paths"]) for s in plan["servers"]] == [False, True, True] and not plan["flags"]
    text = "\n".join(p.plan_text(plan))
    assert "No volume is created" in text and "ds001 (volume ID 20, 500 GB), attached to esx-01 at LUN 0" in text


def test_joining_ignores_pool_limits_but_shows_them():
    a = existing()
    a["pools"][0]["available_volume_capacity_mb"] = TB
    plan = build({"A": a}, {"1": load(busy=(0, 90))}, join(), paths_per_hba=1)
    assert plan["ok"] and any("limit is 80%" in f for f in plan["flags"]) and any("90% busy" in f for f in plan["flags"])
    assert build({"A": existing()}, {}, join(), paths_per_hba=1)["ok"], "volumes cannot move away from an array with stale data"


def test_joining_follows_todays_lun_order():
    plan = build({"A": existing(luns=(1, 0))}, {"1": load()}, join(), paths_per_hba=1)
    assert [v["name"] for v in plan["volumes"]] == ["ds002", "ds001"] and not plan["flags"]


@pytest.mark.parametrize("change, message", [
    (dict(luns=(3, 4)), "not at LUN 0 to 1"), (dict(capacity_saving="DISABLE"), "cannot be attached to more hosts"),
    (dict(is_data_reduction_share_enabled=False), "cannot be attached to more hosts"), (dict(luns=(0,)), "has a volume named ds002")])
def test_joining_problems_are_shown(change, message):
    plan = build({"A": existing(**change)}, {"1": load()}, join(), paths_per_hba=1)
    assert any(message in f for f in plan["flags"]) and plan["ok"] == ("LUN" in message)
    assert message in "\n".join(p.plan_text(plan))


def test_joining_needs_unambiguous_volumes():
    plan = build({"A": existing(), "B": existing()}, {"1": load()}, join(), paths_per_hba=1)
    assert not plan["ok"] and any("ds001 is used more than once" in f for f in plan["flags"])
    a = existing()
    a["volumes"][1]["pool_id"] = 5
    assert any("in different pools" in f for f in build({"A": a}, {"1": load()}, join())["flags"])


def test_hosts_with_other_volumes_may_get_other_lun_ids():
    plan = build({"A": array("1", servers=existing()["servers"], server_volume_counts={"7": 4})}, {"1": load()}, cluster(), paths_per_hba=1)
    assert any("esx-01 already has other volumes, so LUN IDs may differ" in f for f in plan["flags"])


def test_sharing_without_vmware_is_flagged():
    assert any("cluster file system" in f for f in build({"A": array("1")}, {"1": load()}, dict(cluster(), os_type="Linux"))["flags"])
    assert not build({"A": array("1")}, {"1": load()}, dict(request(), os_type="Linux"))["flags"]


def test_lun_report():
    servers = [{"id": 7, "nickname": "esx-01"}, {"id": 8, "nickname": "esx-02"}]
    luns = [{"lun": 0, "server_id": 7}, {"lun": 3, "server_id": 8}]
    report = p.lun_report([{"nickname": "ds001", "luns": luns}, {"nickname": "ds002", "luns": luns[:1]}], servers)
    assert report["differ"] == ["ds001"] and report["lines"] == ["ds001: LUN 0 on esx-01; LUN 3 on esx-02", "ds002: LUN 0 on esx-01"]


# ---------------------------------------------------------------- VSM

VSMS = {"VSM-1": {"virtual_model": "VSP One B85", "virtual_serial": 90001, "virtual_ldev_ranges": {"A": "0x1000-0x1FFF", "B": "20:00-2F:FF"}}}


def group(port_id, number, name, wwns=(), luns=()):
    return {"port_id": port_id, "host_group_id": number, "host_group_name": name, "host_mode": "VMWARE_EX",
            "wwns": [{"id": w} for w in wwns], "lun_paths": [{"ldev_id": i, "lun": n} for i, n in luns]}


def in_vsm(array_, first, volumes=(), ids=5, numbers=(5, 6), groups=(), spare=(), **extra):
    """An array with a VSM. volumes maps an LDEV ID to what differs from a usual volume."""
    members = list(range(first, first + ids))
    reserved = [{"port_id": p, "id": n} for p in array_["port_fabrics"] for n in numbers]
    raw = [dict({"id": 4, "name": "vsm", "virtual_serial_number": "90001", "virtual_model": "VSP One B85", "ldevs": members,
                 "host_groups": reserved, "ports": []}, **extra)]
    ldevs = [{"ldev_id": i, "emulation_type": "NOT DEFINED", "virtual_ldev_id": 65534} for i in members if i not in dict(volumes)]
    for ldev_id, values in dict(volumes).items():
        ldevs.append(dict({"ldev_id": ldev_id, "emulation_type": "OPEN-V-CVS", "virtual_ldev_id": ldev_id, "name": "vol", "pool_id": 0,
                           "total_capacity_in_mb": 512000.0, "deduplication_compression_mode": "compression", "is_data_reduction_share_enabled": True,
                           "ports": [{"port_id": g["port_id"], "host_group_number": g["host_group_id"], "host_group_name": g["host_group_name"],
                                      "lun": x["lun"]} for g in groups for x in g["lun_paths"] if x["ldev_id"] == ldev_id]}, **values))
    ldevs += [{"ldev_id": i, "emulation_type": "NOT DEFINED", "virtual_ldev_id": -1, "resource_group_id": 0} for i in spare]
    vsm = p.find_vsm("VSM-1", VSMS)
    return dict(array_, host_groups=array_["host_groups"] + list(groups), vsm=p.vsm_state(vsm, raw, ldevs, spare))


def vsm_build(a=None, b=None, req=None, **volumes):
    arrays = {"A": a or in_vsm(array("1", used_tb=1), 0x1000), "B": b or in_vsm(array("2"), 0x2000)}
    wanted = dict(req or request(**volumes), vsm=p.find_vsm("VSM-1", VSMS))
    return p.build_plan(wanted, arrays, {"1": load(), "2": load()}, dict(POLICY, paths_per_hba=1), now=NOW)


def why(plan):
    return " ".join(plan["flags"] + [r for row in plan["considered_pools"] for r in row["reasons"]])


@pytest.mark.parametrize("change, message", [
    ({"virtual_serial": ""}, "virtual_serial is missing"), ({"virtual_serial": "9x"}, "not a number"), ({"color": 1}, "color is not a setting"),
    ({"virtual_ldev_ranges": {"A": "0x1000"}}, "not two LDEV IDs"), ({"virtual_ldev_ranges": {"A": "0x2000-0x1000"}}, "must rise"),
    ({"virtual_ldev_ranges": {"A": "0x1000-0xFFFF"}}, "stay within"),
    ({"virtual_ldev_ranges": {"A": "0x1000-0x1FFF", "B": "0x1F00-0x2FFF"}}, "the ranges of A and B overlap")])
def test_vsm_definition_is_checked(change, message):
    with pytest.raises(p.AnsibleFilterError, match=message):
        p.find_vsm("VSM-1", {"VSM-1": dict(VSMS["VSM-1"], **change)})


def test_vsm_can_be_left_out_or_unknown():
    assert p.find_vsm("", VSMS) is p.find_vsm("None", {}) is p.find_vsm(None, None) is None
    assert p.find_vsm("VSM-1", VSMS)["ranges"] == {"A": [0x1000, 0x1FFF], "B": [0x2000, 0x2FFF]}
    assert p.find_vsm("VSM-2", VSMS)["serial"] == "", "it may be a resource group on an array"
    with pytest.raises(p.AnsibleFilterError, match="VSM-2 has no virtual LDEV ranges"):
        p.find_vsm("VSM-2", {})


def test_vsm_by_serial_number():
    ranges = "A 0x1000-0x1FFF\nB 0x2000-0x2FFF"
    assert p.find_vsm(90001, VSMS) == p.find_vsm("VSM-1", VSMS)
    vsm = p.find_vsm(90001, None, ranges)
    assert vsm == dict(p.find_vsm("VSM-1", VSMS), name="VSM 90001", model="")
    with pytest.raises(p.AnsibleFilterError, match="VSM 90002 is not valid: it has no virtual LDEV ranges"):
        p.find_vsm("90002", VSMS)
    with pytest.raises(p.AnsibleFilterError, match="VSM-1, VSM-2 in vsso_vsms all have serial number 90001"):
        p.find_vsm("90001", dict(VSMS, **{"VSM-2": VSMS["VSM-1"]}))

    def plan(**second):
        arrays = {"A": in_vsm(array("1", used_tb=1), 0x1000), "B": in_vsm(array("2"), 0x2000, **second)}
        return p.build_plan(dict(request(), vsm=vsm), arrays, {"1": load(), "2": load()}, dict(POLICY, paths_per_hba=1), now=NOW)
    good = plan()
    assert good["ok"] and good["vsm"]["model"] == "VSP One B85" and "VSM 90001" in p.plan_text(good)[0]
    assert "B reports VSM 90001 as model 'VSP G1500', not 'VSP One B85'" in why(plan(virtual_model="VSP G1500"))
    assert "B has no VSM with serial 90001" in why(plan(virtual_serial_number="90005"))


def test_vsm_by_resource_group_name():
    def find(name, vsms=None, ranges="A 0x1000-0x1FFF\nB 0x2000-0x2FFF", **more):
        groups = {"A": [{"name": "meta_resource", "virtual_serial_number": "50001"}, {"name": "example-vsm", "virtual_serial_number": "90001"},
                        {"name": "plain", "virtual_serial_number": None}, {"name": "twice", "virtual_serial_number": "90001"}],
                  "B": [{"name": "other_name", "virtual_serial_number": 90001}, {"name": "twice", "virtual_serial_number": "90002"}]}
        return p.name_vsm(p.find_vsm(name, vsms, ranges), groups, {"A": 50001, "B": "50002"}, vsms, ranges)
    want = p.find_vsm("VSM-1", VSMS)
    assert find("example-vsm") == dict(want, name="example-vsm", model="")
    assert find("other_name", VSMS, None) == dict(want, name="other_name")
    for name, message in (("nope", "no VSM is named 'nope'.*example-vsm on A .90001."), ("meta_resource", "on A does not belong to a VSM"),
                          ("plain", "on A does not belong to a VSM"), ("twice", "different VSMs: 90001 on A, 90002 on B")):
        with pytest.raises(p.AnsibleFilterError, match=message):
            find(name)


def test_vsm_plan_chooses_every_id():
    plan = vsm_build()
    assert plan["ok"] and plan["array"]["name"] == "A"
    assert [(v["id"], v["virtual_id"], v["lun"]) for v in plan["volumes"]] == [(0x1000, 0x1000, 0), (0x1001, 0x1001, 1)]
    assert [(g["port_id"], g["number"], g["name"], g["exists"], g["add_wwns"]) for g in plan["host_groups"]] == [
        ("CL1-A", 5, "esx-01_90001", False, [H1]), ("CL2-B", 5, "esx-01_90001", False, [H2])]
    assert "VSM: VSM-1, which hosts see as a VSP One B85 with serial 90001" in " ".join(p.plan_text(plan))


def test_virtual_id_of_a_moved_volume_is_not_reused():
    moved = in_vsm(array("2"), 0x2000, {0x2000: {"virtual_ldev_id": 0x1000}})
    plan = vsm_build(b=moved)
    assert [(v["id"], v["virtual_id"]) for v in plan["volumes"]] == [(0x1000, 0x1001), (0x1001, 0x1002)]


def test_an_ldev_without_a_virtual_id_uses_its_own():
    plan = vsm_build(a=in_vsm(array("1", used_tb=1), 0x1000, {0x1001: {"virtual_ldev_id": -1}}), count=1)
    assert p._virtual_ids_in_use({"A": in_vsm(array("1"), 0x1000, {0x1001: {"virtual_ldev_id": -1}})}) == {0x1001: {("A", 0x1001)}}
    assert plan["volumes"][0]["virtual_id"] == 0x1000


def test_ldev_ids_outside_the_virtual_range_get_one_inside():
    plan = vsm_build(a=in_vsm(array("1", used_tb=1), 0x0), count=1)
    assert (plan["volumes"][0]["id"], plan["volumes"][0]["virtual_id"]) == (1, 0x1000)


@pytest.mark.parametrize("a, message", [
    (dict(ids=1), "A has 1 free LDEV IDs in VSM-1 and 0 more that could be added from 0x1000-0x1FFF. The request needs 2"),
    (dict(groups=[group("CL1-A", 9, "old", [H1]), group("CL2-A", 9, "old", [H1]), group("CL3-A", 9, "old", [H1])]), "already has a host group outside the VSM"),
    (dict(groups=[group("CL1-A", 5, "shared", [H1, "10000000000000ff"])]), "also holds WWN 10000000000000ff")])
def test_array_short_of_something_is_passed_over(a, message):
    plan = vsm_build(a=in_vsm(array("1", used_tb=1), 0x1000, **a))
    assert plan["array"]["name"] == "B" and message in why(plan)


@pytest.mark.parametrize("values, message", [
    (dict(virtual_serial_number="90002"), "B has no VSM with serial 90001. It has: 90002 (VSP One B85)"),
    (dict(virtual_model="VSP G1500"), "B reports VSM-1 as model 'VSP G1500'")])
def test_vsm_must_match_every_array(values, message):
    plan = vsm_build(b=in_vsm(array("2"), 0x2000, **values))
    assert not plan["ok"] and message in why(plan)


def test_every_array_of_the_vsm_is_needed():
    wanted = dict(request(), vsm=p.find_vsm("VSM-1", VSMS))
    plan = p.build_plan(wanted, {"A": in_vsm(array("1"), 0x1000)}, {"1": load()}, dict(POLICY), unread=["B"], now=NOW)
    assert not plan["ok"] and "B is part of VSM-1 but could not be read" in why(plan)
    extra = {"A": in_vsm(array("1"), 0x1000), "B": in_vsm(array("2"), 0x2000), "C": in_vsm(array("3"), 0x3000)}
    plan = p.build_plan(wanted, extra, {n: load() for n in "123"}, dict(POLICY), now=NOW)
    assert not plan["ok"] and "C also holds VSM-1, but has no virtual LDEV range" in why(plan)


def test_an_arrays_own_serial_is_not_a_vsm():
    plan = vsm_build(a=in_vsm(array("90001"), 0x1000))
    assert not plan["ok"] and "serial 90001 is A itself" in why(plan)


def test_port_of_another_resource_group_is_not_used():
    a = in_vsm(array("1", used_tb=1), 0x1000)
    a["vsm"]["groups"].append({"id": 9, "name": "other-vsm", "serial": "90002", "model": "x", "ports": ["CL1-A"], "host_groups": []})
    plan = vsm_build(a=a)
    assert plan["host_groups"][0]["port_id"] == "CL2-A"


def test_lun_is_free_on_every_host_and_existing_groups_are_kept():
    a = in_vsm(array("1"), 0x1000, {0x1004: {}}, groups=[group("CL1-A", 5, "mine", [H1], [(0x1004, 0)]), group("CL2-B", 5, "mine", [H2], [(0x1004, 1)])])
    plan = p.build_plan(dict(request(), vsm=p.find_vsm("VSM-1", VSMS)), {"A": a, "B": in_vsm(array("2", used_tb=0), 0x2000)}, {"1": load(), "2": load()},
                        dict(POLICY, paths_per_hba=1, keep_host_together=True), now=NOW)
    assert plan["array"]["name"] == "A" and plan["pool"]["holds_host_volumes"]
    assert [v["lun"] for v in plan["volumes"]] == [2, 3] and not plan["zones"]
    assert all(g["exists"] and not g["add_wwns"] for g in plan["host_groups"])


def test_last_host_group_id_is_not_given_twice(monkeypatch):
    monkeypatch.setattr(p, "LAST_HOST_GROUP", 0)  # no IDs beyond the VSM's own
    hosts = [{"name": "h%d" % i, "hbas": [{"wwn": "10000000000000%02d" % i, "fabric": "Fabric-A"}]} for i in range(4)]
    plan = vsm_build(a=in_vsm(array("1", used_tb=1), 0x1000, numbers=(5,)), req=dict(request(), hosts=hosts[:3]))
    assert len({(g["port_id"], g["number"]) for g in plan["host_groups"]}) == 3
    plan = vsm_build(a=in_vsm(array("1", used_tb=1), 0x1000, numbers=(5,)), req=dict(request(), hosts=hosts))
    assert plan["array"]["name"] == "B"


def test_joining_keeps_the_lun_or_says_why_not():
    theirs = group("CL1-A", 5, "esx-09", ["1000000000000099"], [(0x1000, 3)])
    a = in_vsm(array("1"), 0x1000, {0x1000: {"name": "ds001"}}, groups=[theirs])
    plan = vsm_build(a=a, existing=True, count=1)
    assert plan["ok"] and plan["volumes"][0]["lun"] == 3 and plan["volumes"][0]["attached_to"] == ["esx-09"]
    mine = group("CL2-A", 5, "mine", [H1], [(0x1001, 3)])
    a = in_vsm(array("1"), 0x1000, {0x1000: {"name": "ds001"}, 0x1001: {}}, groups=[theirs, mine])
    assert "already use that LUN for another volume" in why(vsm_build(a=a, existing=True, count=1))


def test_missing_ids_are_added_to_the_vsm():
    a = in_vsm(array("1", used_tb=1), 0x1000, ids=1, numbers=(), spare=(0x1004, 0x1005))
    plan = vsm_build(a=a)
    assert plan["ok"] and [(v["id"], v["virtual_id"], v["add_id"]) for v in plan["volumes"]] == [(0x1000, 0x1000, False), (0x1004, 0x1004, True)]
    assert [(g["port_id"], g["number"], g["add_id"]) for g in plan["host_groups"]] == [("CL1-A", 1, True), ("CL2-B", 1, True)]
    assert "Unused IDs to add to the VSM first: LDEV 0x1004, host group 1 on CL1-A, host group 1 on CL2-B" in " ".join(p.plan_text(plan))
    arrays = {"A": a, "B": in_vsm(array("2"), 0x2000)}
    work = p.vsm_work(plan, arrays, [])
    assert not work["problems"] and len(work["not_added"]) == 3
    assert work["add"] == {"group_id": 4, "ldevs": [0x1004], "host_groups": [{"port_id": "CL1-A", "ids": [1]}, {"port_id": "CL2-B", "ids": [1]}]}
    a["vsm"]["outside"][0]["defined"] = True
    a["vsm"]["groups"].append({"id": 7, "name": "x", "serial": "", "model": None, "ports": [], "host_groups": [["CL1-A", 1]]})
    problems = "; ".join(p.vsm_work(plan, arrays, [])["problems"])
    assert "LDEV 0x1004 is no longer free to add" in problems and "host group ID 1 on CL1-A is not free to use" in problems


def test_host_group_ids_of_others_are_not_taken():
    a = in_vsm(array("1", used_tb=1), 0x1000, numbers=(), groups=[group("CL1-A", 1, "x")])
    a["vsm"]["groups"].append({"id": 7, "name": "x", "serial": "", "model": None, "ports": [], "host_groups": [["CL1-A", 2]]})
    assert vsm_build(a=a)["host_groups"][0]["number"] == 3


def test_unused_ldev_ids_are_looked_for_only_when_needed():
    vsm = p.find_vsm("VSM-1", {"VSM-1": dict(VSMS["VSM-1"], virtual_ldev_ranges={"A": "0-0x5DB"})})
    groups = [{"id": 4, "virtual_serial_number": "90001", "ldevs": [1]}, {"id": 5, "ldevs": [2]}]
    free = [{"ldev_id": 1, "emulation_type": "NOT DEFINED", "virtual_ldev_id": 65534}]
    assert p.vsm_spare_reads(vsm, groups, "A", free, 1) == p.vsm_spare_reads(vsm, groups, "B", free, 9) == p.vsm_spare_ids(vsm, groups, "A", free, [], 0) == []
    assert p.vsm_spare_reads(vsm, groups, "A", free, 2) == [{"start_ldev_id": 0, "end_ldev_id": 999}, {"start_ldev_id": 1000, "end_ldev_id": 1499}]
    assert p.vsm_spare_ids(vsm, groups, "A", free, [{"ldev_id": 3}], 2) == list(range(4, 25))


def test_ranges_can_come_with_the_request():
    bare = {"VSM-1": {"virtual_model": "VSP One B85", "virtual_serial": "90001"}}
    with pytest.raises(p.AnsibleFilterError, match="no virtual LDEV ranges"):
        p.find_vsm("VSM-1", bare)
    want = {"A": [0x1000, 0x1FFF], "B": [0x2000, 0x2FFF]}
    assert p.find_vsm("VSM-1", bare, "A 0x1000-0x1FFF\n\n B:  0x2000 - 0x2FFF ")["ranges"] == want
    assert p.find_vsm("VSM-1", bare, VSMS["VSM-1"]["virtual_ldev_ranges"])["ranges"] == want
    assert p.find_vsm("VSM-1", VSMS, "A 0x3000-0x3FFF")["ranges"] == {"A": [0x3000, 0x3FFF], "B": [0x2000, 0x2FFF]}
    with pytest.raises(p.AnsibleFilterError, match="overlap"):
        p.find_vsm("VSM-1", VSMS, "A 0x2000-0x2001")
    with pytest.raises(p.AnsibleFilterError, match="names no VSM"):
        p.find_vsm("none", VSMS, "A 1-2")


def test_large_resource_group_is_read_in_pieces():
    vsm = p.find_vsm("VSM-1", VSMS)
    groups = [{"id": 4, "virtual_serial_number": "90001", "ldevs": list(range(0x1000, 0x1000 + 1500)) + [0x5000]}, {"id": 5, "ldevs": [1]}]
    assert p.vsm_reads(vsm, groups) == [{"start_ldev_id": 4096, "end_ldev_id": 5095}, {"start_ldev_id": 5096, "end_ldev_id": 6095},
                                        {"start_ldev_id": 0x5000, "end_ldev_id": 0x5000 + 999}]
    unread = p.vsm_unread(vsm, groups, [{"ldev_id": 4096}], 1, [0x5000, 4096])
    assert unread == list(range(4097, 4118)) + [0x5000]
    assert p.vsm_reads(vsm, [dict(groups[0], ldevs=[7])]) == [{"resource_group_id": 4, "count": 1000}]


def test_no_vsm_is_pointed_out_when_there_are_some():
    plan = build({"A": array("1")}, {"1": load()}, dict(request(), vsm=None, vsm_choices=["VSM-1"]))
    assert plan["ok"] and plan["vsm"] is None and any("no VSM was chosen" in f for f in plan["flags"])


def vsm_arrays(volumes=(), other=()):
    return {"A": in_vsm(array("1"), 0x1000, volumes), "B": in_vsm(array("2"), 0x2000, other)}


MADE = {0x1000: {"name": "ds001"}, 0x1001: {"name": "ds002"}}
HOST_GROUPS = [group("CL1-A", 5, "esx-01_90001", [H1], [(0x1000, 0), (0x1001, 1)]), group("CL2-B", 5, "esx-01_90001", [H2], [(0x1000, 0), (0x1001, 1)])]


def test_reading_only_the_planned_ldevs():
    vsm = p.find_vsm("VSM-1", VSMS)

    def ldev(i, **values):
        return dict({"ldev_id": i, "emulation_type": "OPEN-V-CVS", "virtual_ldev_id": i, "name": "vol%d" % i}, **values)
    groups = [{"id": 4, "virtual_serial_number": "90001", "ldevs": [1, 2, 3, 4]}]
    before = p.vsm_state(vsm, groups, [ldev(i) for i in (1, 2, 3, 4)])
    # LDEV 1 was renamed, 2 is not in the reply, 3 has left the VSM, 4 was not read again and 9 is outside the VSM.
    now = p.vsm_refresh(vsm, [dict(groups[0], ldevs=[1, 2, 4])], [ldev(1, name="new"), ldev(9)], [1, 2, 9], before)
    assert [(v["id"], v["name"]) for v in now["ldevs"]] == [(1, "new"), (4, "vol4")] and [v["id"] for v in now["outside"]] == [9]


def test_vsm_work_shrinks_to_nothing():
    plan = vsm_build()
    work = p.vsm_work(plan, vsm_arrays(), [])
    assert not work["problems"] and [v["create"] for v in work["volumes"]] == [True, True]
    assert all(g["create"] and len(g["luns"]) == 2 for g in work["groups"]) and len(work["left"]) == 4
    work = p.vsm_work(plan, vsm_arrays(MADE), HOST_GROUPS)
    assert not work["problems"] and not work["left"]
    assert work["lines"][1] == "ds002: LDEV 0x1001, virtual LDEV 0x1001, LUN 1 in esx-01_90001 (CL1-A), esx-01_90001 (CL2-B)"


@pytest.mark.parametrize("volumes, groups, other, message", [
    ({0x1000: {"name": ""}}, [], {}, "is defined but has no name"),
    ({0x1000: {"name": "ds001", "pool_id": 3}}, [], {}, "is in pool 3"),
    ({0x1000: {"name": "ds001", "total_capacity_in_mb": 1024.0}}, [], {}, "with 1024 MiB"),
    ({0x1000: {"name": "ds001", "is_data_reduction_share_enabled": False}}, [], {}, "cannot be attached"),
    ({0x1000: {"name": "ds001", "virtual_ldev_id": 0x1003}}, [], {}, "now has virtual ID 0x1003"),
    ({}, [], {0x2000: {"virtual_ldev_id": 0x1001}}, "virtual LDEV ID 0x1001 is now used by B LDEV 0x2000"),
    ({}, [group("CL1-A", 5, "theirs", [])], {}, "host group ID 5 on CL1-A is now in use as theirs"),
    ({}, [group("CL1-A", 9, "theirs", [H1])], {}, "WWN %s is now in host group theirs" % H1),
    ({}, [group("CL1-A", 6, "esx-01_90001", [])], {}, "already has a host group named esx-01_90001, with ID 6"),
    ({}, [group("CL1-A", 5, "esx-01_90001", [H1, "1000000000000099"])], {}, "now also holds WWN 1000000000000099"),
    ({}, [group("CL1-A", 5, "esx-01_90001", [H1], [(0x1004, 1)])], {}, "LUN 1 in host group esx-01_90001 on CL1-A is now used")])
def test_vsm_change_since_the_plan_is_caught(volumes, groups, other, message):
    work = p.vsm_work(vsm_build(), vsm_arrays(volumes, other), groups)
    assert message in "; ".join(work["problems"])


def test_vsm_pool_is_checked_while_volumes_are_missing():
    full = {"pool_status": "NORMAL", "total_pool_capacity_mb": 10 * TB, "available_volume_capacity_mb": TB}
    assert "no longer has room" in p.vsm_work(vsm_build(), vsm_arrays(), [], full, POLICY)["problems"][0]
    assert not p.vsm_work(vsm_build(), vsm_arrays(MADE), HOST_GROUPS, full, POLICY)["problems"]


def test_sizes_rounded_by_the_module_still_match():
    assert p._same_size(1.07 * TB, 1100 * 1024) and not p._same_size(1024 * 1024, 1100 * 1024)


def test_lock_token_replaces_the_login():
    connection = {"address": "a", "username": "u", "password": "p", "validate_cert": True}
    assert p.locked_connection(connection, {"locked_resource_groups": {"lock_token": "t"}}) == {"address": "a", "validate_cert": True, "api_token": "t"}
    assert p.locked_connection(connection, {"skipped": True}) == connection
