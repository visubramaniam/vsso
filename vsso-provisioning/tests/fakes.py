"""Stand-ins for the arrays, the switches and VSP 360. Nothing here reaches a real system.

The array modules keep Hitachi's own argument checks: a copy of the real collection is made, and only
the part that would call the array is replaced. A wrong option name in a playbook therefore still fails.
The switch modules are Brocade's own, with only the function that sends the web request replaced.
"""
import json
import os
import re
import shutil
import ssl
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

TIME = "%Y%m%d_%H%M%S"

ARRAY_MODULES = {
    "hv_storagesystem_facts": ("VSPStorageSystemArguments", "storage_system_fact"),
    "hv_storagepool_facts": ("VSPStoragePoolArguments", "storage_pool_fact"),
    "hv_storage_port_facts": ("VSPStoragePortArguments", "storage_port_fact"),
    "hv_vsp_one_port_facts": ("VSPOnePortArguments", "get_vsp_one_port_facts_args"),
    "hv_hg_facts": ("VSPHostGroupArguments", "host_group_facts"),
    "hv_vsp_one_server_facts": ("VSPOneServerArguments", "get_vsp_one_server_facts_args"),
    "hv_vsp_one_volume_facts": ("VSPVolumeSimpleAPIArguments", "get_volume_simple_api_facts_args"),
    "hv_vsp_one_server": ("VSPOneServerArguments", "get_vsp_one_server_args"),
    "hv_vsp_one_volume": ("VSPVolumeSimpleAPIArguments", "get_volume_simple_api_args"),
    "hv_resource_group_facts": ("VSPResourceGroupArguments", "resource_group_facts"),
    "hv_resource_group": ("VSPResourceGroupArguments", "resource_group"),
    "hv_resource_group_lock": ("VSPResourceGroupLockArguments", "rg_lock"),
    "hv_ldev_facts": ("VSPVolumeArguments", "volume_fact"),
    "hv_ldev": ("VSPVolumeArguments", "volume"),
    "hv_hg": ("VSPHostGroupArguments", "host_group"),
}
STUB = '''#!/usr/bin/python
from ansible.module_utils.basic import AnsibleModule
from ansible_collections.hitachivantara.vspone_block.plugins.module_utils.common.vsp_utils import %(cls)s
from ansible_collections.hitachivantara.vspone_block.plugins.module_utils.vsso_fake import run
module = AnsibleModule(argument_spec=%(cls)s().%(method)s(), supports_check_mode=False)
run(module, "%(name)s")
'''
ARRAY_LOGIC = r'''
import json, os

def run(module, name):
    path = os.environ["VSSO_FAKE_STATE"]
    with open(path) as f:
        state = json.load(f)
    conn, spec = module.params["connection_info"], module.params.get("spec") or {}
    if not conn["validate_cert"]:
        module.fail_json(msg="validate_cert must stay on")
    array = state["arrays"].get(conn["address"])
    if array is None:
        module.fail_json(msg="cannot reach " + conn["address"])
    servers, volumes, changed, comments, errors = array["servers"], array["volumes"], False, [], []

    def facts(**data):
        module.exit_json(changed=False, ansible_facts=data)

    if name == "hv_storagesystem_facts":
        facts(storage_system={"serial_number": array["serial"], "model": array["model"]})
    if name == "hv_storagepool_facts":
        with open(path + ".reads", "a") as f:
            f.write(json.dumps([conn["address"], name, "all"]) + "\n")
        facts(storage_pool=[p for p in array["pools"] if spec.get("pool_id") in (None, p["pool_id"])])
    if name == "hv_storage_port_facts":
        facts(port_data=array["ports"])
    if name == "hv_vsp_one_port_facts":
        facts(port=[{"id": p["port_id"], "actual_port_speed": "NUMBER_32"} for p in array["ports"]])
    if name == "hv_hg_facts":
        keep = {"wwns": "wwns", "lun_paths": "ldevs"}  # a detail that was not asked for is left out
        facts(hostGroups=[{k: v for k, v in g.items() if keep.get(k) in [None] + spec["query"]}
                          for g in array["host_groups"] if g["port_id"] in spec["port_ids"]])
    if name == "hv_vsp_one_server_facts":
        facts(servers=[s for s in servers if spec.get("nickname") in (None, s["nickname"])])
    if name == "hv_vsp_one_volume_facts":
        # As on a real array: names match in part, a list leaves LUNs out, and one volume comes back without a list around it.
        found = [v for v in volumes if (spec.get("nickname") or "") in v["nickname"]]
        if spec.get("server_id") is not None:
            found = [v for v in found if spec["server_id"] in v["servers"]]
        found = [dict(v, number_of_connecting_servers=len(v["servers"])) for v in found]
        if spec.get("volume_id"):
            one = [v for v in found if v["id"] == int(spec["volume_id"]) and "read" not in (state.get("fail") or [])]
            facts(volumes=one[0] if one else "Did not find the volume", comments=[])
        facts(volumes=[dict(v, luns=[]) for v in found], comments=[])

    if name in ("hv_resource_group_facts", "hv_ldev_facts"):
        with open(path + ".reads", "a") as f:
            f.write(json.dumps([conn["address"], name, "planned" if spec.get("ldev_ids") else "all"]) + "\n")
        # Somebody else changes this array just before its resource groups are read for the nth time.
        other = state.get("somebody") or {}
        with open(path + ".reads") as f:
            count = [json.loads(line)[:2] for line in f].count([conn["address"], "hv_resource_group_facts"])
        if name == "hv_resource_group_facts" and other and [other["address"], other["read"]] == [conn["address"], count]:
            array["ldevs"].update(other.get("ldevs") or {})
            array["host_groups"] += other.get("host_groups") or []
            array["pools"][0].update(other.get("pool") or {})
            with open(path, "w") as f:
                json.dump(state, f)
    if name == "hv_resource_group_facts":
        facts(resource_groups=array.get("resource_groups") or [])
    if name == "hv_ldev_facts":
        owner = {i: g["id"] for g in array["resource_groups"] for i in g["ldevs"]}

        def show(i):
            ldev = array["ldevs"].get(str(i))
            paths = [{"port_id": g["port_id"], "host_group_number": g["host_group_id"], "host_group_name": g["host_group_name"],
                      "lun": p["lun"]} for g in array["host_groups"] for p in g.get("lun_paths") or [] if p["ldev_id"] == i]
            # An LDEV ID that is only reserved has no virtual LDEV ID yet, which reads as 65534.
            return dict({"ldev_id": i, "resource_group_id": owner.get(i, 0), "name": "", "emulation_type": "NOT DEFINED", "virtual_ldev_id": 65534,
                         "pool_id": -1, "total_capacity_in_mb": 0}, **dict(ldev or {}, ports=paths))
        if spec.get("resource_group_id") is not None:
            assert spec["count"] == 1000 and not spec.get("start_ldev_id"), "only this read is complete"
            wanted = sorted(i for i, g in owner.items() if g == spec["resource_group_id"])[:1000]
        elif spec.get("ldev_ids"):
            wanted = [int(i) for i in spec["ldev_ids"]]
        else:
            assert 0 <= int(spec["end_ldev_id"]) - int(spec["start_ldev_id"]) < 1000 and not spec.get("count")
            wanted = sorted(int(i) for i in array["ldevs"] if int(spec["start_ldev_id"]) <= int(i) <= int(spec["end_ldev_id"]))
        facts(volumes=[show(i) for i in wanted])

    state["calls"].append([name, module.params["state"], spec.get("name") or spec.get("nickname") or (spec.get("volume_name") or {}).get("base_name")])
    fail = state.get("fail") or []
    if name == "hv_vsp_one_server":
        if module.params["state"] == "present":
            servers.append({"id": len(servers) + 1, "nickname": spec["nickname"], "protocol": spec["protocol"],
                            "os_type": spec["os_type"], "paths": []})
        else:
            server = [s for s in servers if s["id"] == spec["server_id"]][0]
            if module.params["state"] == "add_hba":
                server["paths"] += [{"hba_wwn": h["hba_wwn"], "port_ids": []} for h in spec["hbas"]]
            elif "path" in fail:
                errors.append("Error validating existing paths: the port is not available")  # the real module also succeeds here
            else:
                for new in spec["paths"]:
                    [p for p in server["paths"] if p["hba_wwn"] == new["hba_wwn"]][0]["port_ids"] += new["port_ids"]
                    for v in volumes:  # volumes the server already has appear on its new path
                        lun = [x["lun"] for x in v["luns"] if x["server_id"] == server["id"]][:1]
                        v["luns"] += [{"lun": n, "port_id": q, "server_id": server["id"]} for n in lun for q in new["port_ids"]]
        changed = not errors
    if name == "hv_vsp_one_volume":
        saving = (spec.get("capacity_saving") or "disable").upper()
        volume = [v for v in volumes if spec.get("volume_id") is not None and v["id"] == int(spec["volume_id"])]
        if module.params["state"] == "present":
            assert not volume, "these playbooks do not change existing volumes"
            if fail and fail[0] == "volume2" and any(c[1] == "present" and c[0] == name for c in state["calls"][:-1]):
                state["fail"] = []
                with open(path, "w") as f:
                    json.dump(state, f)
                module.fail_json(msg="the array lost its connection")
            assert spec["capacity"].endswith("GB")
            volumes.append({"id": 100 + len(volumes), "nickname": spec["volume_name"]["base_name"], "pool_id": spec["pool_id"],
                            "total_capacity_in_mb": int(spec["capacity"][:-2]) * 1024, "servers": [], "luns": [],
                            "capacity_saving": saving, "is_data_reduction_share_enabled": spec["is_data_reduction_share_enabled"]})
            changed = True
        elif "attach" in fail or not volume[0]["is_data_reduction_share_enabled"] or volume[0]["capacity_saving"] == "DISABLE":
            # A real B85 refuses volumes without data reduction sharing and capacity saving (SSB 2EAC 0820), and the real module still succeeds.
            comments.append("Failed to attach servers to volume: ['The specified volume for this operation is not valid.']")
        else:
            volume = volume[0]
            for server_id in spec["server_ids"]:
                if server_id not in [x["server_id"] for x in volume["luns"]]:  # the real module looks at LUNs too
                    used = {x["lun"] for v in volumes for x in v["luns"] if x["server_id"] == server_id}
                    lun = min(set(range(2048)) - used)
                    ports = [q for s in servers if s["id"] == server_id for p in s["paths"] for q in p["port_ids"]]
                    volume["servers"] = sorted(set(volume["servers"]) | {server_id})
                    volume["luns"] += [{"lun": lun, "port_id": q, "server_id": server_id} for q in ports]
                    changed = True
    if name == "hv_resource_group":
        # The real array refuses this while locked. The real module leaves out LDEVs it cannot add, and still succeeds.
        assert not array.get("lock") and spec["state"] == "add_resource"
        group = [g for g in array["resource_groups"] if g["id"] == spec["id"]][0]
        owned = [i for g in array["resource_groups"] for i in g["ldevs"]]
        if "add" not in fail:
            group["ldevs"] += [int(i) for i in spec.get("ldevs") or [] if int(i) not in owned]
        for item in spec.get("host_groups") or []:
            for number in item["ids"]:
                entry = {"port_id": item["port_id"], "id": number}
                assert not any(entry in g["host_groups"] for g in array["resource_groups"])
                group["host_groups"].append(entry)
        changed = True
    if name == "hv_resource_group_lock":
        if module.params["state"] == "present":
            assert conn["username"] and not array.get("lock")
            array["lock"] = "token-4b1d"
        else:
            assert conn["api_token"] == array["lock"]
            array["lock"] = None
        with open(path, "w") as f:
            json.dump(state, f)
        module.exit_json(changed=True, **({"locked_resource_groups": {"lock_token": array["lock"], "lock_session_id": 7}} if array["lock"] else {}))
    if name in ("hv_ldev", "hv_hg"):
        # The real module ignores the token when it also gets a login, and the array then refuses the second session.
        if array.get("lock") and (conn.get("username") or conn.get("api_token") != array["lock"]):
            module.fail_json(msg="the resource groups are locked by another session")
        group = [g for g in array["resource_groups"] if g["virtual_serial_number"] != array["serial"]][0]
    if name == "hv_ldev":
        ldev_id = int(spec["ldev_id"])
        assert ldev_id in group["ldevs"] and ldev_id, "outside the VSM, or an ID the real module ignores"
        key = str(ldev_id)
        if spec.get("size"):
            assert key not in array["ldevs"], "the real module would change this volume"
            array["ldevs"][key] = {"name": spec["name"], "emulation_type": "OPEN-V-CVS", "pool_id": spec["pool_id"], "virtual_ldev_id": 65534,
                                   "total_capacity_in_mb": float(spec["size"][:-2]) * 1024, "resource_group_id": group["id"],
                                   "deduplication_compression_mode": spec["capacity_saving"],
                                   "is_data_reduction_share_enabled": bool(spec["data_reduction_share"])}
        if spec.get("vldev_id") and "virtual" in fail:
            with open(path, "w") as f:
                json.dump(state, f)
            module.fail_json(msg="the array refused the virtual LDEV ID")
        if spec.get("vldev_id"):
            assert int(spec["vldev_id"]) not in [v["virtual_ldev_id"] for v in array["ldevs"].values()]
            array["ldevs"][key]["virtual_ldev_id"] = int(spec["vldev_id"])
        changed = True
    if name == "hv_hg":
        here = [g for g in array["host_groups"] if g["port_id"] == spec["port_id"]]
        found = [g for g in here if g["host_group_name"] == spec["name"]]
        if not found:
            assert {"port_id": spec["port_id"], "id": spec["host_group_number"]} in group["host_groups"], "not reserved for the VSM"
            assert spec["host_group_number"] not in [g["host_group_id"] for g in here]
            found = [{"port_id": spec["port_id"], "host_group_id": spec["host_group_number"], "host_group_name": spec["name"], "wwns": [],
                      "lun_paths": [], "host_mode": spec["host_mode"], "options": spec["host_mode_options"], "resource_group_id": group["id"]}]
            array["host_groups"] += found
        for wwn in [w["wwn"] for w in spec.get("wwns") or []]:
            assert wwn == wwn.upper()
            if wwn.lower() in [w["id"] for g in here for w in g["wwns"]]:
                errors.append("WWN %s is already on this port" % wwn)
            else:
                found[0]["wwns"].append({"id": wwn.lower()})
        for path_ in spec.get("lun_paths") or []:
            ldev, used = array["ldevs"][path_["ldev"]], {p["lun"] for p in found[0]["lun_paths"]}
            if "attach" in fail or int(path_["lun"]) in used or ldev["virtual_ldev_id"] == 65534 or not ldev["is_data_reduction_share_enabled"]:
                errors.append("The specified volume for this operation is not valid")
            else:
                found[0]["lun_paths"].append({"ldev_id": int(path_["ldev"]), "lun": int(path_["lun"])})
        changed = not errors
    with open(path, "w") as f:
        json.dump(state, f)
    module.exit_json(changed=changed, comments=comments, errors=errors)
'''
SWITCH_LOGIC = r'''

# Added by the tests: answers like the REST interface of Fabric OS, in place of the real request.
def url_helper(url, body, method, auth, result, validate_certs, timeout, credential=None):
    import json, os
    from urllib.parse import urlparse
    path = os.environ["VSSO_FAKE_STATE"]
    with open(path) as f:
        state = json.load(f)
    host, target = urlparse(url).netloc, urlparse(url).path
    switch = state["switches"][host]
    if target == "/rest/login" and switch.get("refuse_login"):
        result.update(failed=True, msg="POST failed")
        return ERROR_GENERIC, ERROR_GENERIC, None, None

    class Reply(object):
        def __init__(self, data=None):
            self.data = b"" if data is None else json.dumps({"Response": data}).encode()

        def read(self):
            return self.data

        def info(self):
            return {"Authorization": "Custom_Basic x"}

    kinds = {"alias": ("aliases", "alias-name", "member-entry", "alias-entry-name"),
             "zone": ("zones", "zone-name", "member-entry", "entry-name"),
             "cfg": ("cfgs", "cfg-name", "member-zone", "zone-name")}

    def listing(kind):
        key, name, outer, inner = kinds[kind]
        extra = {"zone-type": 0} if kind == "zone" else {}
        return [dict({name: k, outer: {inner: v}}, **extra) for k, v in switch[key].items()] or None

    checksum = "0" * 32
    zoning = "/rest/running/brocade-zone/"
    if target in ("/rest/login", "/rest/logout"):
        return 0, 0, None, Reply()
    if method == "GET":
        if target.endswith("/fibrechannel-switch"):
            data = {"fibrechannel-switch": [{"firmware-version": "v9.2.2a"}]}
        elif target.endswith("/fabric-switch"):
            data = {"fabric-switch": [{"name": "10:00:00:00:00:00:00:AA", "domain-id": 1, "ip-address": m} for m in switch["fabric"]]}
        elif target == zoning + "effective-configuration":
            data = {} if switch.get("no_effective") else {"effective-configuration": {"checksum": checksum, "default-zone-access": 0}}
            if data and switch["active"]:
                data["effective-configuration"]["cfg-name"] = switch["active"]
        elif target == zoning + "defined-configuration":
            data = {} if switch.get("no_defined") else {"defined-configuration": {k: listing(k) for k in kinds}}
        else:
            kind = target.replace(zoning + "defined-configuration/", "")
            data = {kind: listing(kind)}
        return 0, 0, None, Reply(data)

    sent = json.loads(body)
    if method == "POST" and target == zoning + "defined-configuration":
        for kind, entries in sent["defined-configuration"].items():
            key, name, outer, inner = kinds[kind]
            for entry in entries:
                switch[key].setdefault(entry[name], []).extend(entry[outer][inner])
            state["calls"].append(["brocade_zoning_" + kind, host, None])
        switch["unsaved"] = True
    elif method == "PATCH" and target == zoning + "effective-configuration":
        assert sent["effective-configuration"]["checksum"] == checksum
        switch.update(active=sent["effective-configuration"]["cfg-name"], unsaved=False)
    else:
        raise AssertionError("not expected from these playbooks: %s %s" % (method, target))
    with open(path, "w") as f:
        json.dump(state, f)
    return 0, 0, None, Reply()
'''


def make_collections(real, real_brocade, target):
    """Copy the real collections, then replace the parts that would reach an array or a switch."""
    base = os.path.join(target, "ansible_collections")
    hitachi = os.path.join(base, "hitachivantara", "vspone_block")
    os.makedirs(os.path.join(hitachi, "plugins", "modules", "vsp"))
    shutil.copytree(os.path.join(real, "plugins", "module_utils"), os.path.join(hitachi, "plugins", "module_utils"))
    for item in ("galaxy.yml", "MANIFEST.json"):
        if os.path.exists(os.path.join(real, item)):
            shutil.copy(os.path.join(real, item), hitachi)
    with open(os.path.join(hitachi, "plugins", "module_utils", "vsso_fake.py"), "w") as f:
        f.write(ARRAY_LOGIC)
    for name, (cls, method) in ARRAY_MODULES.items():
        with open(os.path.join(hitachi, "plugins", "modules", "vsp", name + ".py"), "w") as f:
            f.write(STUB % {"cls": cls, "method": method, "name": name})
    fos = os.path.join(base, "brocade", "fos")
    shutil.copytree(real_brocade, fos)
    with open(os.path.join(fos, "plugins", "module_utils", "brocade_url.py"), "a") as f:
        f.write(SWITCH_LOGIC)


class FakeVsp360(object):
    """An HTTPS server that answers like VSP 360 Analytics, including its awkward habits."""

    def __init__(self, folder, loads, nested=True, max_hours=1):
        self.loads, self.nested, self.max_hours = loads, nested, max_hours
        self.queries, self.logins, self.expire_once = [], 0, False
        self.cert = os.path.join(folder, "cert.pem")
        key = os.path.join(folder, "key.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-keyout", key, "-out",
                        self.cert, "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost"],
                       check=True, capture_output=True)
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, body):
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"])).decode()
                if self.path.endswith("/auth/token"):
                    outer.logins += 1
                    good = parse_qs(raw).get("client_secret") == ["s3cret"]
                    return self.reply(200 if good else 401, {"access_token": "t%d" % outer.logins, "expires_in": 300})
                if outer.expire_once and outer.logins == 1 and len(outer.queries) > 3:
                    return self.reply(401, {})
                if self.headers["Authorization"] != "Bearer t%d" % outer.logins:
                    return self.reply(401, {})
                assert parse_qs(urlparse(self.path).query)["action"] == ["query"]
                self.reply(*outer.answer(json.loads(raw)))

        self.server = HTTPServer(("localhost", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.cert, key)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.url = "https://localhost:%d" % self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def answer(self, body):
        self.queries.append(body)
        assert body["utcOffset"] == "UTC+00:00"
        start, end = (datetime.strptime(body[k], TIME).replace(tzinfo=timezone.utc) for k in ("startTime", "endTime"))
        kind = re.search(r"/(raid\w+)\[", body["query"]).group(1)
        metric = re.search(r"@(\w+) rx", body["query"])
        if metric and end - start > timedelta(hours=self.max_hours):
            return 500, {"error": "out of memory"}
        result = []
        for serial, load in self.loads.items():
            if serial not in body["query"]:
                continue
            items = []
            for ident, info in load.get(kind, {}).items():
                item = {"signature": "%s#%s-%s" % (kind, serial, ident), "name": ident}
                if metric:
                    newest = datetime.now(timezone.utc) - timedelta(minutes=load.get("age_minutes", 30))
                    item["Display name"] = self.segments(start, min(end, newest), info)
                else:
                    item.update({k: {"type": "scalar", "data": v} for k, v in info.items()})
                items.append(item)
            result += [{"signature": "raidStorage#" + serial, "related": items}] if self.nested else items
        return 200, {"result": result, "status": {"completed": True, "hasErrors": False}}

    @staticmethod
    def segments(start, end, info):
        """Five minute samples, with one segment per UTC day."""
        out, when = [], start
        while when < end:
            midnight = (when + timedelta(days=1)).replace(hour=0, minute=0, second=0)
            count = -(-int((min(end, midnight) - when).total_seconds()) // 300)
            out.append({"type": "timeseries", "interval": 300, "start": when.strftime(TIME),
                        "data": [None if i % 7 == 6 else info["value"] for i in range(count)]})
            when = midnight
        return out
