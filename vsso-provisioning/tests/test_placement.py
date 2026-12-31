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
