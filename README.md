# VSSO automation

Ansible automation for a cluster of loosely coupled Hitachi VSP One Block arrays, using load data from VSP 360 Analytics.

| Folder | What it does | Changes anything? |
|---|---|---|
| [vsso-provisioning](vsso-provisioning/README.md) | Chooses an array, pool and ports for new volumes, shows the plan, and carries it out after approval | Yes, arrays and switches, after approval |
| [vsso-bottleneck-check](vsso-bottleneck-check/README.md) | Finds volumes that are slow now and were slow over the last 24 hours | No, it only reads VSP 360 |

**Status:** provisioning has worked on a real array and real switches, run from a terminal. The bottleneck check has been tested against
stand-ins only. In Automation Platform, provisioning has run up to the plan.

## Your own values

Every array name, serial, address and WWN here is an example. In each project, copy `inventory/` to `inventory.local/`, put your own
values and logins there, and run with `-i inventory.local/hosts.yml`. Git ignores `inventory.local/` and `vault.yml`.

## Tests

```
pip install ansible-core pytest pytest-xdist
ansible-galaxy collection install hitachivantara.vspone_block:4.9.2
python -m pytest -n 4
```

The provisioning playbook tests are skipped without Hitachi's collection. Set `VSSO_HITACHI_COLLECTION` if it is installed
somewhere other than `~/.ansible/collections`.
