"""Turn an inventory folder into what Automation Platform needs. Used only by aap/setup.yml."""

from __future__ import absolute_import, division, print_function

__metaclass__ = type

import os
import re

import yaml
from ansible.errors import AnsibleFilterError

# The credential hands the logins to a job as text. These inventory variables turn them back into what the playbooks read.
LOGIN_VARIABLES = {
    "vault_vsso_arrays": "{{ vsso_array_logins | from_yaml }}",
    "vault_vsso_switches": "{{ vsso_switch_logins | from_yaml }}",
}
PLACEHOLDER = "CHANGE_ME"


def _load(path):
    with open(path) as handle:
        return yaml.safe_load(handle) or {}


def _holds(value, text):
    if isinstance(value, dict):
        return any(_holds(v, text) for v in value.values())
    if isinstance(value, list):
        return any(_holds(v, text) for v in value)
    return text in str(value)


def controller_inventory(hosts_file):
    """Read hosts.yml and group_vars/all beside it. Return the variables, hosts and groups to create.

    The files are read as they are, so templates stay templates, and vault.yml is never read.
    """
    folder = os.path.dirname(os.path.abspath(hosts_file))
    for name in ("host_vars", "group_vars"):
        extra = [f for f in (os.listdir(os.path.join(folder, name)) if os.path.isdir(os.path.join(folder, name)) else [])
                 if f != "all" and not f.startswith(".")]
        if extra:
            raise AnsibleFilterError("Only group_vars/all and hosts.yml are copied. Move the settings in %s/%s to one of them"
                                     % (name, sorted(extra)[0]))
    variables = {}
    settings = os.path.join(folder, "group_vars", "all")
    for name in sorted(os.listdir(settings)):
        if name.endswith((".yml", ".yaml")) and name not in ("vault.yml", "vault.yaml"):
            with open(os.path.join(settings, name)) as handle:
                if handle.read(14) == "$ANSIBLE_VAULT":
                    raise AnsibleFilterError("%s is encrypted. Only vault.yml may be" % name)
            variables.update(_load(os.path.join(settings, name)))

    top = _load(hosts_file).get("all") or {}
    variables.update(top.get("vars") or {})
    secret = sorted(k for k in variables if k.startswith("vault_"))
    if secret:
        raise AnsibleFilterError("%s belongs in vault.yml, because every other setting can be read in the controller" % secret[0])
    variables.update(LOGIN_VARIABLES)

    hosts = {n: dict(v or {}) for n, v in (top.get("hosts") or {}).items()}
    groups = []
    for group, body in (top.get("children") or {}).items():
        body = body or {}
        if body.get("children"):
            raise AnsibleFilterError("%s holds other groups, which are not copied" % group)
        for host, values in (body.get("hosts") or {}).items():
            hosts.setdefault(host, {}).update(values or {})
        groups.append({"name": group, "variables": body.get("vars") or {}, "hosts": list(body.get("hosts") or {})})
    return {"variables": variables, "groups": groups,
            "hosts": [{"name": n, "variables": v} for n, v in hosts.items()]}


def controller_problems(inventory, array_logins, switch_logins):
    """Return what would make every job fail. Empty means the settings are complete."""
    problems = []
    members = {g["name"]: g["hosts"] for g in inventory["groups"]}
    hosts = {h["name"]: h["variables"] for h in inventory["hosts"]}
    problems += ["%s is still %s" % (k, PLACEHOLDER) for k, v in sorted(inventory["variables"].items()) if _holds(v, PLACEHOLDER)]
    vsm = str(inventory["variables"].get("vsso_vsm") or "none").strip()
    if vsm.lower() != "none" and vsm not in (inventory["variables"].get("vsso_vsms") or {}) and not re.match(r"^[0-9]+$", vsm):
        problems.append("vsso_vsm is %s, which is not in vsso_vsms and is not a serial number" % vsm)
    for group, logins in (("vsso_arrays", array_logins), ("vsso_switches", switch_logins)):
        if not members.get(group) and group == "vsso_arrays":
            problems.append("hosts.yml lists no arrays")
        for host in members.get(group) or []:
            if _holds(hosts[host], PLACEHOLDER):
                problems.append("%s still has a setting that is %s" % (host, PLACEHOLDER))
            login = (logins or {}).get(host) or {}
            if not (login.get("username") and login.get("password")):
                problems.append("vault.yml has no login for %s" % host)
    return problems


def controller_form(form, variables, leave_out=()):
    """Use the inventory's own limits and VSMs on the form, because what the form sends overrides the inventory."""
    spec = [dict(q, default=variables.get(q["variable"], q["default"])) for q in form["spec"] if q["variable"] not in leave_out]
    for question in spec:
        if question["variable"] == "vsso_vsm":
            known = sorted(variables.get("vsso_vsms") or {})
            question.update(default=str(question["default"] or "none"), question_description=question["question_description"]
                            + (". Names already set up: %s" % ", ".join(known) if known else ""))
    return dict(form, spec=spec)


class FilterModule(object):
    def filters(self):
        return {"vsso_controller_inventory": controller_inventory, "vsso_controller_problems": controller_problems,
                "vsso_controller_form": controller_form}
