"""Check the Automation Platform files, then run plan and apply the way a controller does.

The last test copies how a controller hands over the inventory, the form, the logins and the plan. It needs the same
collections as test_playbooks.py.
"""
import json
import os
import subprocess
import sys

import jinja2
import pytest
import yaml

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path[:0] = [os.path.dirname(__file__), os.path.join(ROOT, "aap", "filter_plugins")]
from ansible.errors import AnsibleFilterError  # noqa: E402
from test_playbooks import Lab, collections, ok, pytestmark as needs_collections  # noqa: E402,F401
from vsso_controller import controller_form, controller_inventory, controller_problems  # noqa: E402

HOSTS = os.path.join(ROOT, "inventory", "hosts.yml")
LOGIN = {"username": "svc", "password": "p:w #{9} '\"\\x"}
ARRAYS = {n: LOGIN for n in ("ARRAY-B85-1", "ARRAY-B85-2")}
SWITCHES = {n: LOGIN for n in ("SWITCH-A1", "SWITCH-B1")}

KEEP_STATS = """
import json, os
from ansible.plugins.callback import CallbackBase
class CallbackModule(CallbackBase):
    CALLBACK_VERSION, CALLBACK_TYPE, CALLBACK_NAME = 2.0, "aggregate", "keep_stats"
    def v2_playbook_on_stats(self, stats):
        with open(os.environ["VSSO_STATS"], "w") as handle:
            json.dump(stats.custom.get("_run", {}), handle)
"""


def load(name):
    with open(os.path.join(ROOT, "aap", name)) as handle:
        return json.load(handle) if name.endswith(".json") else yaml.safe_load(handle)


def test_inventory_keeps_templates_and_leaves_logins_out():
    got = controller_inventory(HOSTS)
    assert got["variables"]["vsso_policy"]["paths_per_hba"] == "{{ vsso_paths_per_hba | int }}"
    assert got["variables"]["vsso_connection"]["password"] == "{{ vault_vsso_arrays[inventory_hostname].password }}"
    assert got["variables"]["vault_vsso_arrays"] == "{{ vsso_array_logins | from_yaml }}"
    groups = {g["name"]: g for g in got["groups"]}
    assert groups["vsso_arrays"]["hosts"] == ["ARRAY-B85-1", "ARRAY-B85-2"]
    assert groups["vsso_switches"]["variables"]["vsso_switch_vfid"] == 128
    assert {h["name"]: h for h in got["hosts"]}["ARRAY-B85-1"]["variables"]["vsso_serial"] == "50001"


def test_example_values_and_missing_logins_are_refused():
    problems = controller_problems(controller_inventory(HOSTS), {"ARRAY-B85-1": LOGIN}, SWITCHES)
    assert "vsp360_url is still CHANGE_ME" in problems
    assert "ARRAY-B85-1 still has a setting that is CHANGE_ME" in problems
    assert "vault.yml has no login for ARRAY-B85-2" in problems
    assert not any("ARRAY-B28-1" in p or "SWITCH" in p for p in problems)


@pytest.mark.parametrize("name, text", [("all/more.yml", "vault_x: secret"), ("all/more.yml", "$ANSIBLE_VAULT;1.1;AES256"),
                                        ("vsso_arrays.yml", "a: 1")])
def test_settings_that_would_leak_or_be_lost_are_refused(tmp_path, name, text):
    (tmp_path / "group_vars" / "all").mkdir(parents=True)
    (tmp_path / "hosts.yml").write_text("all: {}")
    (tmp_path / "group_vars" / name).write_text(text)
    with pytest.raises(AnsibleFilterError):
        controller_inventory(str(tmp_path / "hosts.yml"))


def test_form_starts_from_the_inventory_limits():
    spec = {q["variable"]: q["default"] for q in controller_form(load("survey.json"), {"vsso_window_days": 3})["spec"]}
    assert spec["vsso_window_days"] == 3 and spec["vsso_pool_busy_limit_pct"] == 50 and spec["vsso_hosts"] == ""


def test_image_and_requirements_agree():
    with open(os.path.join(ROOT, "requirements.yml")) as handle:
        wanted = yaml.safe_load(handle)["collections"]
    assert load("execution-environment.yml")["dependencies"]["galaxy"]["collections"] == wanted


@needs_collections
def test_plan_and_apply_as_controller_jobs(tmp_path, collections):  # noqa: F811
    lab = Lab(tmp_path, collections)
    settings = controller_inventory(HOSTS)
    settings["variables"].update(vsp360_url=lab.vsp360.url, vsso_plan_file=str(tmp_path / "job" / "plan.json"))
    data = {"_meta": {"hostvars": {h["name"]: dict(h["variables"], **lab.hosts[h["name"]]) for h in settings["hosts"]}},
            "all": {"vars": settings["variables"], "children": [g["name"] for g in settings["groups"]]}}
    data.update({g["name"]: {"hosts": g["hosts"], "vars": g["variables"]} for g in settings["groups"]})
    inventory = tmp_path / "controller_inventory"
    inventory.write_text("#!%s\nprint(%r)\n" % (sys.executable, json.dumps(data)))
    inventory.chmod(0o755)

    # The controller fills in the credential type's templates and passes the result as a file of variables.
    class Files:
        filename = {"vsp360_ca": lab.vsp360.cert, "storage_ca": ""}
    fields = {"vsp360_client_id": "client-x", "vsp360_client_secret": "s3cret", "vsp360_ca": "a certificate",
              "array_logins": yaml.safe_dump(ARRAYS), "switch_logins": yaml.safe_dump(SWITCHES), "tower": Files}
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    logins = {k: env.from_string(v).render(fields) for k, v in load("login-injectors.json")["extra_vars"].items()}
    assert logins["vsp360_ca_path"] == lab.vsp360.cert and logins["vsso_storage_ca_cert"] == ""

    answers = {q["variable"]: q["default"] for q in load("survey.json")["spec"]}
    answers.update(vsso_volume_base_name="cluster01_ds", vsso_volume_count=2, vsso_window_days=1, vsso_hosts=(
        "esx-01 10:00:00:00:00:00:00:01 Fabric-A 10:00:00:00:00:00:00:02 Fabric-B\n"
        "esx-02 10:00:00:00:00:00:00:03 Fabric-A 10:00:00:00:00:00:00:04 Fabric-B"))

    # Everything from the form and from earlier steps is marked unsafe. Newer ansible-core versions then guess its type again.
    class Unsafe(yaml.SafeDumper):
        def represent_data(self, value):
            return self.represent_scalar("!unsafe", value) if isinstance(value, str) else super().represent_data(value)

    (tmp_path / "stats").mkdir()
    (tmp_path / "stats" / "keep_stats.py").write_text(KEEP_STATS)

    def job(playbook, **extra):
        (tmp_path / "answers.yml").write_text(yaml.dump(dict(answers, **extra), Dumper=Unsafe))
        (tmp_path / "logins.yml").write_text(yaml.safe_dump(logins))
        environment = dict(os.environ, ANSIBLE_COLLECTIONS_PATH=lab.collections, VSSO_FAKE_STATE=str(lab.state_file),
                           ANSIBLE_CONFIG=os.path.join(ROOT, "..", "ansible.cfg"), HOME=str(tmp_path),
                           ANSIBLE_CALLBACK_PLUGINS=str(tmp_path / "stats"), ANSIBLE_CALLBACKS_ENABLED="keep_stats",
                           VSSO_STATS=str(tmp_path / "stats.json"), NO_PROXY="localhost", no_proxy="localhost", PYTHONWARNINGS="ignore")
        done = subprocess.run([os.path.join(os.path.dirname(sys.executable), "ansible-playbook"), "-i", str(inventory),
                               "-e", "@%s" % (tmp_path / "answers.yml"), "-e", "@%s" % (tmp_path / "logins.yml"),
                               "vsso-provisioning/playbooks/%s" % playbook],
                              cwd=os.path.join(ROOT, ".."), env=environment, capture_output=True, text=True)
        assert "s3cret" not in done.stdout + done.stderr and "p:w" not in done.stdout + done.stderr
        return ok(done)

    shown = job("plan.yml").stdout
    assert "cluster01_ds002" in shown and "esx-02" in shown
    os.remove(str(tmp_path / "job" / "plan.json"))  # every job starts in a new container, so only the workflow carries the plan
    job("apply.yml", vsso_approved=True, **json.loads((tmp_path / "stats.json").read_text()))
    volumes = lab.read()["arrays"]["a2"]["volumes"] or lab.read()["arrays"]["a1"]["volumes"]
    assert [v["nickname"] for v in volumes] == ["cluster01_ds001", "cluster01_ds002"]
    assert all(len(v["servers"]) == 2 for v in volumes)
