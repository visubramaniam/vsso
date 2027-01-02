"""Run the real playbooks from start to finish against fakes.

Needs ansible-core, openssl, and Hitachi's and Brocade's collections:
  VSSO_HITACHI_COLLECTION=/path/to/vspone_block VSSO_BROCADE_COLLECTION=/path/to/brocade/fos python -m pytest tests
"""
import json
import os
import re
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from fakes import FakeVsp360, make_collections  # noqa: E402

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REAL = os.environ.get("VSSO_HITACHI_COLLECTION") or os.path.expanduser(
    "~/.ansible/collections/ansible_collections/hitachivantara/vspone_block")
REAL_BROCADE = os.environ.get("VSSO_BROCADE_COLLECTION") or os.path.expanduser(
    "~/.ansible/collections/ansible_collections/brocade/fos")
pytestmark = pytest.mark.skipif(not (os.path.isdir(REAL) and os.path.isdir(REAL_BROCADE)),
                                reason="Hitachi's or Brocade's collection is not installed")
TB = 1024 * 1024
FC = ["CL1-A", "CL2-A", "CL1-B", "CL2-B"]


def make_array(serial, model, used, total, pools=("Main",)):
    ports = [{"port_id": p, "port_type": "FIBRE", "port_mode": "SCSI", "port_attributes": ["TAR"],
              "lun_security_setting": True, "wwn": "50060e80%s%02d" % (serial.zfill(6), i)} for i, p in enumerate(FC)]
    ports.append({"port_id": "CL5-A", "port_type": "FICON", "wwn": "", "port_attributes": []})
    return {"serial": serial, "model": model, "servers": [], "volumes": [], "host_groups": [], "ports": ports,
            "pools": [{"pool_id": i, "pool_name": n, "pool_status": "NORMAL", "total_pool_capacity_mb": total * TB,
                       "available_volume_capacity_mb": (total - used) * TB} for i, n in enumerate(pools)]}


def make_load(mpb, age=30):
    return {"age_minutes": age,
            "raidPG": {"1-1": {"driveType": "SSD", "value": 0}, "1-2": {"driveType": "SSD", "value": 0}},
            "raidMPB": {"MPB0": {"value": mpb}}, "raidPort": {p: {"value": 2048} for p in FC},
            "raidLdev": {"00^00^01": {"volumeAttribute": "POOL", "parentPoolId": "0", "parityGroup": "01-01"},
                         "00^00^02": {"volumeAttribute": "POOL", "parentPoolId": "0", "parityGroup": "01-02"},
                         "00^00^09": {"volumeAttribute": "CVS", "parentPoolId": "", "parityGroup": "01-02"}}}


@pytest.fixture(scope="session")
def collections(tmp_path_factory):
    folder = tmp_path_factory.mktemp("collections")
    make_collections(REAL, REAL_BROCADE, str(folder))
    return str(folder)


class Lab(object):
    def __init__(self, folder, collections, **server):
        self.folder, self.collections = folder, collections
        self.state_file, self.plan_file = folder / "state.json", folder / "plan.json"
        self.write({"calls": [], "arrays": {
            "a1": make_array("50001", "VSP One B85", 3, 45), "a2": make_array("50002", "VSP One B85", 1, 45, ("Main", "Mainframe_Pool")),
            "a3": make_array("800003", "VSP One B28", 0, 183)},
            "switches": {s: {"active": "prod", "fabric": ["sw-far"], "aliases": {}, "zones": {}, "cfgs": {"prod": ["old_zone"]}} for s in ("s1", "s2")}})
        self.loads = {"50001": make_load(11), "50002": make_load(24), "800003": make_load(0, age=60 * 24 * 19)}
        self.vsp360 = FakeVsp360(str(folder), self.loads, **server)
        names = ("ARRAY-B85-1", "ARRAY-B85-2", "ARRAY-B28-1")
        fabrics = {"CL1-A": "Fabric-A", "CL2-A": "Fabric-A", "CL1-B": "Fabric-B", "CL2-B": "Fabric-B"}
        login = {"username": "svc-user", "password": "pw-9f3k"}
        self.hosts = {n: {"vsso_storage_address": "a%d" % (i + 1), "vsso_port_fabrics": fabrics} for i, n in enumerate(names)}
        self.hosts.update({n: {"vsso_switch_address": "s%d" % (i + 1), "vsso_zone_cfg": "prod", "vsso_fabric_switches": ["sw-far", "10:00:00:00:00:00:00:aa"]}
                           for i, n in enumerate(("SWITCH-A1", "SWITCH-B1"))})
        self.mixed = True  # adds ARRAY-B28-1 to the cluster
        self.extra = {"vsp360_url": self.vsp360.url, "vsp360_ca_path": self.vsp360.cert, "vsso_window_days": 1, "vsso_vsm": "none",
                      "vsso_plan_file": str(self.plan_file), "vault_vsp360_client_id": "client-x",
                      "vault_vsp360_client_secret": "s3cret", "vault_vsso_arrays": {n: login for n in names},
                      "vault_vsso_switches": {n: login for n in ("SWITCH-A1", "SWITCH-B1")}}

    def read(self):
        return json.loads(self.state_file.read_text())

    def write(self, state):
        self.state_file.write_text(json.dumps(state))

    def reads(self, address, module="hv_ldev_facts"):
        """What each read by one module covered on one array in the last run: all, or only the planned LDEVs."""
        reads = [json.loads(line) for line in open(str(self.state_file) + ".reads")]
        return [what for where, name, what in reads if (where, name) == (address, module)]

    def change(self, function):
        state = self.read()
        function(state)
        self.write(state)

    def plan(self):
        return json.loads(self.plan_file.read_text())

    def run(self, playbook, request="request.example.yml", **extra):
        overlay = self.folder / "overlay.json"
        group = {"vsso_arrays": {"hosts": {"ARRAY-B28-1": {}}}} if self.mixed else {}
        overlay.write_text(json.dumps({"all": {"hosts": self.hosts, "children": group}}))
        variables = self.folder / "extra.json"
        variables.write_text(json.dumps(dict(self.extra, **extra)))
        env = dict(os.environ, ANSIBLE_COLLECTIONS_PATH=self.collections, VSSO_FAKE_STATE=str(self.state_file),
                   ANSIBLE_CONFIG=os.path.join(ROOT, "ansible.cfg"), HOME=str(self.folder), NO_PROXY="localhost",
                   no_proxy="localhost", PYTHONWARNINGS="ignore")
        open(str(self.state_file) + ".reads", "w").close()
        done = subprocess.run(
            [os.path.join(os.path.dirname(sys.executable), "ansible-playbook"), "-i", "inventory/hosts.yml", "-i", str(overlay),
             "playbooks/%s.yml" % playbook, "-e", "@" + request, "-e", "@%s" % variables],
            cwd=ROOT, env=env, capture_output=True, text=True)
        assert not re.search("s3cret|pw-9f3k", done.stdout + done.stderr)
        # Older ansible-core puts quotes around long messages and doubles the quotes inside them.
        done.text = " ".join((done.stdout + done.stderr).split()).replace("''", "'")
        return done


@pytest.fixture
def lab(tmp_path, collections):
    return Lab(tmp_path, collections)


@pytest.fixture(scope="session")
def saved_plan(tmp_path_factory, collections):
    first = Lab(tmp_path_factory.mktemp("plan"), collections)
    ok(first.run("plan"))
    return first.plan_file.read_text()


@pytest.fixture
def planned(lab, saved_plan):
    """A lab where the plan has already been made."""
    lab.plan_file.write_text(saved_plan)
    return lab


def add_vsm(state):
    """Put VSM-1 on both B85 arrays, with five LDEV IDs and two host group IDs on each port. The first array already holds a volume."""
    for address, first in (("a1", 0x1000), ("a2", 0x2000)):
        array = state["arrays"][address]
        array["ldevs"] = {}
        array["resource_groups"] = [
            {"id": 3, "name": "other", "virtual_serial_number": array["serial"], "virtual_model": array["model"], "ldevs": [1], "host_groups": [], "ports": []},
            {"id": 4, "name": "vsm", "virtual_serial_number": "90001", "virtual_model": "VSP One B85", "ldevs": list(range(first, first + 5)),
             "host_groups": [{"port_id": p, "id": n} for p in FC for n in (5, 6)], "ports": []}]
        # A volume that has moved keeps the virtual LDEV ID of the array it came from.
        array["ldevs"][str(first)] = {"name": "moved", "emulation_type": "OPEN-V-CVS", "pool_id": 0, "virtual_ldev_id": 0x2001 if address == "a1" else 0x1001,
                                      "total_capacity_in_mb": 1024.0, "resource_group_id": 4, "deduplication_compression_mode": "compression",
                                      "is_data_reduction_share_enabled": True}


def ok(done):
    assert done.returncode == 0, done.stdout[-6000:] + done.stderr[-2000:]
    return done


def failed(done, message):
    assert done.returncode != 0
    assert message in done.text, done.stdout[-4000:] + done.stderr[-2000:]


def test_plan_then_apply(lab):
    before = lab.read()
    ok(lab.run("plan"))
    assert lab.read() == before, "planning must not change anything"
    plan = lab.plan()
    assert plan["array"]["name"] == "ARRAY-B85-2" and plan["pool"]["pool_id"] == 0  # least used with current data
    assert plan["pool"]["mpb_busy_pct"] == 24.0 and plan["pool"]["busy_pct"] == 0.0
    assert any("ARRAY-B28-1: load data is stale" in f for f in plan["flags"])
    ok(lab.run("apply", vsso_approved=True))
    state = lab.read()
    assert not state["arrays"]["a1"]["volumes"] and not state["arrays"]["a3"]["volumes"]
    volumes, server = state["arrays"]["a2"]["volumes"], state["arrays"]["a2"]["servers"][0]
    assert [v["nickname"] for v in volumes] == ["esx01_ds001", "esx01_ds002"]
    assert all(v["servers"] == [server["id"]] and v["total_capacity_in_mb"] == 512000 for v in volumes)
    assert all(v["capacity_saving"] == "COMPRESSION" and v["is_data_reduction_share_enabled"] for v in volumes)
    assert {p["hba_wwn"]: len(p["port_ids"]) for p in server["paths"]} == {"1000000000000001": 2, "1000000000000002": 2}
    for switch in state["switches"].values():
        assert "old_zone" in switch["cfgs"]["prod"] and len(switch["cfgs"]["prod"]) == 2
        assert switch["active"] == "prod" and switch["unsaved"] is False
    order = [c[0] for c in state["calls"]]
    assert order.index("brocade_zoning_cfg") < order.index("hv_vsp_one_server") < order.index("hv_vsp_one_volume")
    # Same plan again: nothing new is created.
    ok(lab.run("apply", vsso_approved=True))
    again = lab.read()
    assert again["arrays"] == state["arrays"] and again["switches"] == state["switches"]


def test_starting_pair_is_placed_by_load(lab):
    lab.mixed = False
    ok(lab.run("plan"))
    plan = lab.plan()
    assert plan["array"]["name"] == "ARRAY-B85-2" and [f.split(",")[0] for f in plan["flags"]] == ["no VSM was chosen"]
    assert {r["array"] for r in plan["considered_pools"]} == {"ARRAY-B85-1", "ARRAY-B85-2"}
    assert "800003" not in json.dumps(lab.vsp360.queries)


def test_host_site_comes_first_when_sites_are_set(lab):
    lab.mixed = False
    lab.hosts["ARRAY-B85-1"]["vsso_site"], lab.hosts["ARRAY-B85-2"]["vsso_site"] = "east", "west"
    ok(lab.run("plan", vsso_host_site="east"))
    assert lab.plan()["array"]["name"] == "ARRAY-B85-1"


def test_split_fabric_stops_before_any_change(planned):
    planned.change(lambda s: s["switches"]["s2"].update(fabric=[]))
    failed(planned.run("apply", vsso_approved=True), "does not see 10:00:00:00:00:00:00:aa, sw-far in its fabric")
    assert planned.read()["calls"] == []


def test_apply_needs_approval(planned):
    lab = planned
    failed(lab.run("apply"), "Nothing was changed")
    assert lab.read()["calls"] == []


def test_edited_plan_is_refused(planned):
    lab = planned
    plan = lab.plan()
    plan["pool"]["pool_id"] = 1
    lab.plan_file.write_text(json.dumps(plan))
    failed(lab.run("apply", vsso_approved=True), "changed after it was made")
    assert lab.read()["calls"] == []


def test_plan_can_arrive_from_the_workflow(planned):
    lab = planned
    plan = lab.plan()
    lab.plan_file.unlink()
    ok(lab.run("apply", vsso_approved=True, vsso_plan=json.dumps(plan)))


def test_wrong_zone_configuration_stops_before_any_change(planned):
    lab = planned
    lab.change(lambda s: s["switches"]["s2"].update(active="other"))
    failed(lab.run("apply", vsso_approved=True), "active zone configuration is 'other'")
    assert lab.read()["calls"] == []


def test_missing_active_configuration_stops_before_any_change(planned):
    planned.change(lambda s: s["switches"]["s2"].update(active=None))
    failed(planned.run("apply", vsso_approved=True), "active zone configuration is 'none'")
    assert planned.read()["calls"] == []


@pytest.mark.parametrize("missing", ["no_defined", "no_effective"])
def test_missing_zoning_stops_before_any_change(planned, missing):
    planned.change(lambda s: s["switches"]["s2"].update({missing: True}))
    failed(planned.run("apply", vsso_approved=True), "did not return its zoning")
    assert planned.read()["calls"] == []


def test_refused_switch_login_stops_before_any_change(planned):
    planned.change(lambda s: s["switches"]["s2"].update(refuse_login=True))
    failed(planned.run("apply", vsso_approved=True), "Read zoning")
    assert planned.read()["calls"] == []


def test_existing_alias_is_reused(planned):
    alias = planned.plan()["zones"]["Fabric-A"][0]["aliases"][1]
    planned.change(lambda s: s["switches"]["s1"]["aliases"].update({"ARRAY2-CL1-A-50002": [alias["wwn"].upper()]}))
    ok(planned.run("apply", vsso_approved=True))
    switch = planned.read()["switches"]["s1"]
    assert "ARRAY2-CL1-A-50002" in list(switch["zones"].values())[0] and alias["name"] not in switch["aliases"]


def test_alias_with_another_wwn_stops_before_any_change(planned):
    lab = planned
    alias = lab.plan()["zones"]["Fabric-A"][0]["aliases"][0]["name"]
    lab.change(lambda s: s["switches"]["s1"]["aliases"].update({alias: ["10:00:00:00:00:00:00:99"]}))
    failed(lab.run("apply", vsso_approved=True), "exists with other members")
    assert lab.read()["calls"] == []


def test_pool_filled_since_the_plan(planned):
    lab = planned
    lab.change(lambda s: s["arrays"]["a2"]["pools"][0].update(available_volume_capacity_mb=TB))
    failed(lab.run("apply", vsso_approved=True), "The array differs from the plan")
    assert lab.read()["calls"] == []


@pytest.mark.parametrize("broken, message", [
    ("attach", "volume esx01_ds001 is not attached to esx-01; volume esx01_ds002 is not attached to esx-01. The array said: esx01_ds001: Failed to attach servers to volume: ['The specified volume"),
    ("path", "The array said: esx-01: Error validating existing paths: the port is not available. Fix the cause")])
def test_silent_module_failure_is_caught(planned, broken, message):
    lab = planned
    lab.change(lambda s: s.update(fail=[broken]))
    failed(lab.run("apply", vsso_approved=True), message)
    lab.change(lambda s: s.update(fail=[]))
    ok(lab.run("apply", vsso_approved=True))


def existing_volumes(**values):
    volumes = [dict({"id": 200 + i, "nickname": "esx01_ds00%d" % (i + 1), "pool_id": 0, "total_capacity_in_mb": 512000,
                     "capacity_saving": "DISABLE", "is_data_reduction_share_enabled": False, "servers": [], "luns": []}, **values) for i in range(2)]
    return lambda s: s["arrays"]["a2"].update(volumes=volumes)


def test_volumes_that_cannot_be_attached_stop_before_any_change(planned):
    planned.change(existing_volumes())
    failed(planned.run("apply", vsso_approved=True), "cannot attach esx01_ds001 (volume ID 200), esx01_ds002 (volume ID 201)")
    assert planned.read()["calls"] == []


def test_usable_volumes_already_there_are_attached(planned):
    planned.change(existing_volumes(is_data_reduction_share_enabled=True, capacity_saving="COMPRESSION"))
    ok(planned.run("apply", vsso_approved=True))
    assert [(v["id"], v["servers"]) for v in planned.read()["arrays"]["a2"]["volumes"]] == [(200, [1]), (201, [1])]


def test_capacity_saving_cannot_be_off(planned):
    failed(planned.run("apply", vsso_approved=True, vsso_capacity_saving="disable"), "vsso_capacity_saving is 'disable'")
    assert planned.read()["calls"] == []


def test_rerun_finishes_a_half_done_job(planned):
    lab = planned
    lab.change(lambda s: s.update(fail=["volume2"]))
    failed(lab.run("apply", vsso_approved=True), "lost its connection")
    assert len(lab.read()["arrays"]["a2"]["volumes"]) == 1
    ok(lab.run("apply", vsso_approved=True))
    assert len(lab.read()["arrays"]["a2"]["volumes"]) == 2


def test_unreachable_and_misaddressed_arrays_are_left_out(lab):
    lab.hosts["ARRAY-B85-2"]["vsso_storage_address"] = "nowhere"
    done = ok(lab.run("plan"))
    assert lab.plan()["array"]["name"] == "ARRAY-B85-1" and "cannot reach nowhere" in done.text
    lab.hosts["ARRAY-B85-2"]["vsso_storage_address"] = "a3"
    assert "should be serial 50002" in ok(lab.run("plan")).text
    assert any("ARRAY-B85-2: could not be read" in f for f in lab.plan()["flags"])


def test_no_fit_shows_reasons(lab):
    failed(lab.run("plan", vsso_mpb_busy_limit_pct=5), "No pool and ports meet every limit")
    failed(lab.run("apply", vsso_approved=True), "found no placement")


def test_zoning_can_be_left_to_others(planned):
    lab = planned
    ok(lab.run("apply", vsso_approved=True, vsso_zoning_enabled=False))
    assert not [c for c in lab.read()["calls"] if c[0].startswith("brocade")]


def test_bad_request_stops_first(lab):
    failed(lab.run("plan", vsso_volume_count=500), "volumes.count must be a whole number")


def test_vsp360_login_failure(lab):
    done = lab.run("plan", vault_vsp360_client_secret="wrong")
    failed(done, "VSP 360 login failed")


@pytest.mark.parametrize("server", [dict(nested=False), dict(max_hours=100)])
def test_other_response_shapes(tmp_path, collections, server):
    lab = Lab(tmp_path, collections, **server)
    ok(lab.run("plan"))
    assert lab.plan()["array"]["name"] == "ARRAY-B85-2"


def test_token_expiry_is_handled(lab):
    lab.vsp360.expire_once = True
    ok(lab.run("plan"))
    assert lab.vsp360.logins == 2


def test_second_request_stays_with_the_hosts_volumes(planned):
    lab = planned
    ok(lab.run("apply", vsso_approved=True))
    lab.change(lambda s: s["arrays"]["a2"]["pools"][0].update(available_volume_capacity_mb=20 * TB))
    ok(lab.run("plan", vsso_volume_base_name="esx01_log"))
    plan = lab.plan()
    assert plan["array"]["name"] == "ARRAY-B85-2" and plan["pool"]["holds_host_volumes"]
    assert not plan["servers"][0]["new_paths"]
    ok(lab.run("plan", vsso_volume_base_name="esx01_log", vsso_keep_host_together=False))
    assert lab.plan()["array"]["name"] == "ARRAY-B85-1"


def test_ports_balanced_by_volumes(lab):
    luns = [{"port_id": "CL1-A", "wwns": [], "lun_paths": [{"ldev_id": i, "lun": i} for i in range(9)]}]
    lab.change(lambda s: s["arrays"]["a2"].update(host_groups=luns))
    ok(lab.run("plan", vsso_port_balance="volumes", vsso_paths_per_hba=1))
    plan = lab.plan()
    assert plan["servers"][0]["new_paths"][0]["port_ids"] == ["CL2-A"]
    assert {r["port_id"]: r["lun_count"] for r in plan["considered_ports"]}["CL1-A"] == 9


def test_subscription_filled_since_the_plan(planned):
    planned.change(lambda s: s["arrays"]["a2"]["pools"][0].update(virtual_volume_capacity_rate=100, total_located_capacity_mb=45 * TB))
    failed(planned.run("apply", vsso_approved=True), "The array differs from the plan")
    assert planned.read()["calls"] == []


CLUSTER = "request.cluster.example.yml"


def luns(array):
    """Every LUN ID of each volume, by server ID."""
    return {v["nickname"]: {x["server_id"]: x["lun"] for x in v["luns"]} for v in array["volumes"]}


def test_cluster_gets_shared_volumes(lab):
    text = ok(lab.run("plan", CLUSTER, vsso_paths_per_hba=1)).text
    assert "2 x 500 GB for 3 hosts" in text
    assert "LUN 1 on esx-01, esx-02, esx-03" in ok(lab.run("apply", CLUSTER, vsso_approved=True)).text
    state = lab.read()
    a2 = state["arrays"]["a2"]
    assert [s["nickname"] for s in a2["servers"]] == ["esx-01", "esx-02", "esx-03"] and all(len(s["paths"]) == 2 for s in a2["servers"])
    assert luns(a2) == {"cluster01_ds001": {1: 0, 2: 0, 3: 0}, "cluster01_ds002": {1: 1, 2: 1, 3: 1}}
    assert all(len(s["cfgs"]["prod"]) == 4 for s in state["switches"].values())
    ok(lab.run("apply", CLUSTER, vsso_approved=True))
    assert lab.read()["arrays"] == state["arrays"], "running it again changes nothing"


def test_hosts_join_a_host_that_has_the_volumes(planned):
    lab = planned
    ok(lab.run("apply", vsso_approved=True))
    before = lab.read()["arrays"]["a2"]
    lab.change(lambda s: s["arrays"]["a2"]["volumes"].append(dict(before["volumes"][0], id=900, nickname="old_esx01_ds001", luns=[], servers=[])))
    joining = dict(vsso_use_existing_volumes=True, vsso_volume_base_name="esx01_ds", vsso_volume_capacity_gb="")
    text = ok(lab.run("plan", CLUSTER, **joining)).text
    assert "give 3 hosts access to 2 existing volumes on ARRAY-B85-2" in text and "attached to esx-01 at LUN 1" in text
    ok(lab.run("apply", CLUSTER, vsso_approved=True))
    after = lab.read()["arrays"]["a2"]
    assert after["servers"][0] == before["servers"][0] and len(after["volumes"]) == 3
    assert luns(after) == {"esx01_ds001": {1: 0, 2: 0, 3: 0}, "esx01_ds002": {1: 1, 2: 1, 3: 1}, "old_esx01_ds001": {}}


def test_replaced_volume_stops_before_any_change(planned):
    lab = planned
    ok(lab.run("apply", vsso_approved=True))
    ok(lab.run("plan", CLUSTER, vsso_use_existing_volumes=True, vsso_volume_base_name="esx01_ds"))
    lab.change(lambda s: (s["arrays"]["a2"]["volumes"][0].update(id=555), s.update(calls=[])))
    failed(lab.run("apply", CLUSTER, vsso_approved=True), "The array differs from the plan")
    assert lab.read()["calls"] == []


def test_missing_volumes_cannot_be_joined(lab):
    done = lab.run("plan", CLUSTER, vsso_use_existing_volumes=True)
    failed(done, "These hosts cannot be given these volumes")
    assert "has a volume named cluster01_ds001, cluster01_ds002" in done.text


def test_different_lun_ids_are_a_failure(lab):
    def occupy(state):
        array = state["arrays"]["a2"]
        array["servers"].append({"id": 1, "nickname": "esx-02", "protocol": "FC", "os_type": "VMware", "paths": []})
        array["volumes"].append({"id": 50, "nickname": "boot", "pool_id": 0, "total_capacity_in_mb": 1024, "servers": [1], "capacity_saving": "COMPRESSION",
                                 "is_data_reduction_share_enabled": True, "luns": [{"lun": 0, "port_id": "CL1-A", "server_id": 1}]})
    lab.change(occupy)
    assert "esx-02 already has other volumes, so LUN IDs may differ" in ok(lab.run("plan", CLUSTER)).text
    failed(lab.run("apply", CLUSTER, vsso_approved=True), "not at the same LUN ID on every host: cluster01_ds001, cluster01_ds002")
    ok(lab.run("apply", CLUSTER, vsso_approved=True, vsso_require_same_lun=False))


def test_both_ways_of_naming_hosts_is_an_error(lab):
    failed(lab.run("plan", CLUSTER, vsso_host_name="esx-09"), "Use either vsso_hosts or vsso_host_name")


def test_volume_that_cannot_be_read_leaves_the_array_out(lab):
    lab.change(existing_volumes())
    lab.change(lambda s: s.update(fail=["read"]))
    done = ok(lab.run("plan"))
    assert lab.plan()["array"]["name"] == "ARRAY-B85-1" and "exists, but could not be read" in done.text


@pytest.fixture(scope="session")
def saved_vsm_plan(tmp_path_factory, collections):
    first = Lab(tmp_path_factory.mktemp("vsm_plan"), collections)
    first.change(add_vsm)
    text = ok(first.run("plan", CLUSTER, vsso_vsm="VSM-1", vsso_paths_per_hba=1)).text
    return first.plan_file.read_text(), text


@pytest.fixture
def vsm_planned(lab, saved_vsm_plan):
    """A lab where a plan for three hosts in VSM-1 has already been made."""
    lab.change(add_vsm)
    lab.plan_file.write_text(saved_vsm_plan[0])
    return lab


def test_vsm_gets_volumes_and_host_groups(vsm_planned, saved_vsm_plan):
    lab, text = vsm_planned, saved_vsm_plan[1]
    assert "ARRAY-B85-2, pool 0 (Main) in VSM-1" in text and "the array is not part of VSM-1" in text
    # 0x2001 is used in the VSM by a volume on the other array, so the LDEV with that ID gets another virtual one.
    assert "cluster01_ds001: LDEV 0x2001, virtual LDEV 0x2000, LUN 0 on every host" in text
    assert "cluster01_ds002: LDEV 0x2002, virtual LDEV 0x2002, LUN 1 on every host" in text
    other = lab.read()["arrays"]["a1"]
    done = ok(lab.run("apply", CLUSTER, vsso_approved=True))
    assert "Done and read back from VSM-1 on ARRAY-B85-2" in done.text and "token-4b1d" not in done.stdout + done.stderr
    state = lab.read()
    array = state["arrays"]["a2"]
    assert state["arrays"]["a1"] == other and not array["servers"] and not array["volumes"] and array["lock"] is None
    made = {v["name"]: v for v in array["ldevs"].values()}
    assert [made[n]["virtual_ldev_id"] for n in ("cluster01_ds001", "cluster01_ds002")] == [0x2000, 0x2002]
    assert all(made[n]["deduplication_compression_mode"] == "compression" and made[n]["is_data_reduction_share_enabled"]
               for n in ("cluster01_ds001", "cluster01_ds002"))
    groups = array["host_groups"]
    assert len(groups) == 6 and {g["host_group_name"] for g in groups} == {"esx-01_90001", "esx-02_90001", "esx-03_90001"}
    assert all(g["lun_paths"] == [{"ldev_id": 0x2001, "lun": 0}, {"ldev_id": 0x2002, "lun": 1}] for g in groups)
    assert all(g["host_mode"] == "VMWARE_EXTENSION" and g["options"] == [54, 63, 68, 110] for g in groups)
    # The whole VSM is read at the start and under the lock, and otherwise only the planned LDEVs.
    assert lab.reads("a1") == ["all"]
    assert lab.reads("a2") == ["all", "all", "planned"]
    # The pool is read before zoning and under the lock. New host groups get their volumes in the same call.
    assert len(lab.reads("a2", "hv_storagepool_facts")) == 2
    assert len([c for c in state["calls"] if c[0] == "hv_hg"]) == 6
    lab.change(lambda s: s.update(calls=[]))
    ok(lab.run("apply", CLUSTER, vsso_approved=True))
    again = lab.read()
    assert again["arrays"] == state["arrays"] and {c[0] for c in again["calls"]} == {"hv_resource_group_lock"}


def test_vsm_run_that_was_cut_off_is_finished(vsm_planned):
    lab = vsm_planned
    lab.change(lambda s: s.update(fail=["virtual"]))
    failed(lab.run("apply", CLUSTER, vsso_approved=True), "refused the virtual LDEV ID")
    half = lab.read()["arrays"]["a2"]
    assert half["lock"] is None, "the lock is released after a failure"
    assert half["ldevs"][str(0x2001)]["virtual_ldev_id"] == 65534
    lab.change(lambda s: s.update(fail=["attach"]))
    failed(lab.run("apply", CLUSTER, vsso_approved=True), "lacks volume cluster01_ds001")
    lab.change(lambda s: s.update(fail=[]))
    ok(lab.run("apply", CLUSTER, vsso_approved=True))
    assert lab.read()["arrays"]["a2"]["ldevs"][str(0x2001)]["virtual_ldev_id"] == 0x2000


@pytest.mark.parametrize("address, change, message", [
    ("a1", lambda a: a["ldevs"][str(0x1000)].update(virtual_ldev_id=0x2002), "virtual LDEV ID 0x2002 is now used by ARRAY-B85-1 LDEV 0x1000"),
    ("a2", lambda a: a["ldevs"].update({str(0x2002): dict(a["ldevs"][str(0x2000)], name="new", virtual_ldev_id=0x2002)}), "LDEV 0x2002 is now in use as 'new'")])
def test_vsm_changed_since_the_plan(vsm_planned, address, change, message):
    lab = vsm_planned
    lab.change(lambda s: change(s["arrays"][address]))
    failed(lab.run("apply", CLUSTER, vsso_approved=True), message)
    assert lab.read()["calls"] == []


@pytest.mark.parametrize("read, what, message", [
    (2, "virtual", "virtual LDEV ID 0x2002 is now used by ARRAY-B85-2 LDEV 0x2003"), (2, "ldev", "LDEV 0x2002 is now in use as 'new'"),
    (2, "group", "host group ID 5 on CL1-A is now in use as new"),
    (2, "pool", "the pool no longer has room within its limit of 80")])
def test_change_during_the_run_is_caught_under_the_lock(vsm_planned, read, what, message):
    lab = vsm_planned

    def somebody(state):
        new = dict(state["arrays"]["a2"]["ldevs"][str(0x2000)], name="new", virtual_ldev_id=0x2002)
        state["somebody"] = {"address": "a2", "read": read, "ldevs": {"virtual": {str(0x2003): new}, "ldev": {str(0x2002): new}}.get(what), "host_groups": [
            {"port_id": "CL1-A", "host_group_id": 5, "host_group_name": "new", "resource_group_id": 4, "wwns": [], "lun_paths": []}] if what == "group" else [],
            "pool": {"available_volume_capacity_mb": TB} if what == "pool" else {}}
    lab.change(somebody)
    failed(lab.run("apply", CLUSTER, vsso_approved=True), message)
    state = lab.read()
    assert {c[0] for c in state["calls"] if c[0].startswith("hv_")} == {"hv_resource_group_lock"} and state["arrays"]["a2"]["lock"] is None


def test_change_before_ids_are_added_is_caught(lab):
    def empty(state):
        add_vsm(state)
        for address in ("a1", "a2"):
            group = state["arrays"][address]["resource_groups"][1]
            group.update(ldevs=group["ldevs"][:1], host_groups=[])
    lab.change(empty)
    ok(lab.run("plan", vsso_vsm="VSM-1", vsso_paths_per_hba=1))
    lab.change(lambda s: s.update(somebody={"address": "a2", "read": 2, "ldevs": {str(0x2001): {"name": "new", "emulation_type": "OPEN-V-CVS"}}}))
    failed(lab.run("apply", vsso_approved=True), "LDEV 0x2001 is no longer free to add to VSM-1")
    state = lab.read()
    assert not [c for c in state["calls"] if c[0].startswith("hv_")] and state["arrays"]["a2"]["resource_groups"][1]["ldevs"] == [0x2000]


def test_vsm_without_free_ids_gets_them(lab):
    def empty(state):
        add_vsm(state)
        for address in ("a1", "a2"):
            group = state["arrays"][address]["resource_groups"][1]
            group.update(ldevs=group["ldevs"][:1], host_groups=[], name="example-vsm")
    lab.change(empty)
    ranges = "ARRAY-B85-1 0x1000-0x10FF\nARRAY-B85-2 0x2000-0x2FFF"
    text = ok(lab.run("plan", vsso_vsm="example-vsm", vsso_vsms={}, vsso_paths_per_hba=1, vsso_virtual_ldev_ranges=ranges)).text
    assert "Unused IDs to add to the VSM first: LDEV 0x2001, LDEV 0x2002, host group 1 on CL1-A, host group 1 on CL2-B" in text
    # The read that finds the VSM by name is used again.
    assert all(lab.reads(a, "hv_resource_group_facts") == ["all"] for a in ("a1", "a2"))
    lab.change(lambda s: s.update(fail=["add"]))
    failed(lab.run("apply", vsso_approved=True), "No volume or host group was created. LDEV ID 0x2001 is not in example-vsm; LDEV ID 0x2002 is not in example-vsm")
    half = lab.read()["arrays"]["a2"]
    assert len(half["ldevs"]) == 1 and not half["host_groups"] and half["lock"] is None
    lab.change(lambda s: s.update(fail=[]))
    ok(lab.run("apply", vsso_approved=True))
    state = lab.read()
    group = state["arrays"]["a2"]["resource_groups"][1]
    assert group["ldevs"] == [0x2000, 0x2001, 0x2002] and sorted(h["port_id"] for h in group["host_groups"]) == ["CL1-A", "CL2-B"]
    assert all(len(g["lun_paths"]) == 2 for g in state["arrays"]["a2"]["host_groups"]) and len(state["arrays"]["a2"]["host_groups"]) == 2
    ok(lab.run("apply", vsso_approved=True))
    assert lab.read()["arrays"] == state["arrays"]


def test_hosts_join_volumes_in_a_vsm(vsm_planned):
    lab = vsm_planned

    def share(state):
        array = state["arrays"]["a2"]
        volume = array["ldevs"][str(0x2000)]
        volume["name"] = "old_ds001"
        array["host_groups"].append({"port_id": "CL1-A", "host_group_id": 5, "host_group_name": "esx-09", "host_mode": "VMWARE_EX", "resource_group_id": 4,
                                     "wwns": [{"id": "1000000000000099"}], "lun_paths": [{"ldev_id": 0x2000, "lun": 7}]})
        # A large resource group is read in pieces.
        array["resource_groups"][1]["ldevs"] += list(range(0x3000, 0x3000 + 1500))
    lab.change(share)
    joining = dict(vsso_vsm="VSM-1", vsso_use_existing_volumes=True, vsso_volume_base_name="old_ds", vsso_volume_count=1, vsso_paths_per_hba=1)
    assert "old_ds001: LDEV 0x2000, virtual LDEV 0x1001, LUN 7 on every host" in ok(lab.run("plan", CLUSTER, **joining)).text
    ok(lab.run("apply", CLUSTER, vsso_approved=True))
    array = lab.read()["arrays"]["a2"]
    assert len(array["ldevs"]) == 1 and len(array["host_groups"]) == 7
    assert all(g["lun_paths"] == [{"ldev_id": 0x2000, "lun": 7}] for g in array["host_groups"])


def test_unknown_vsm_name_stops_the_plan(lab):
    lab.change(add_vsm)
    failed(lab.run("plan", vsso_vsm="VSM-9"), "no VSM is named 'VSM-9' in vsso_vsms or as a resource group on the arrays that answered. These have: vsm on ARRAY-B85-1 (90001)")
