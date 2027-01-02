# VSSO smart provisioning

Chooses an array, pool and ports for new volumes in a virtual storage machine (VSM), shows the plan, and carries it out only after approval.
Ansible makes every change. VSP 360 is only read.

The starting cluster is two similar arrays, ARRAY-B85-1 and ARRAY-B85-2, in the same data center. All names, serials and
addresses in this folder are examples.

**Status:** new volumes for one host, and adding more hosts to them, have worked from start to finish on a real VSP One Block 85 and real
switches, run from a terminal. New volumes for four hosts in a VSM have worked there too, run from Automation Platform. For a VSM you have not used
before, do the [first VSM run](#first-vsm-run) with a small volume and a test host.

## How it works

1. `playbooks/plan.yml` reads the arrays and VSP 360 and picks a placement. It changes nothing.
2. A person reads the plan. It lists the choice, anything to check, and why each other pool and port was passed over.
3. `playbooks/apply.yml` checks again, then zones the hosts, creates the volumes, gives the hosts access and reads
   everything back. If it stops partway, run it again with the same plan and it finishes only what is missing.

## Requests

| To | Use |
|---|---|
| Give one host new volumes | `request.example.yml` |
| Give several hosts, such as an ESXi cluster, the same new volumes | `request.cluster.example.yml` |
| Add hosts to volumes that already exist | `request.cluster.example.yml` with `vsso_use_existing_volumes: true` |

`vsso_hosts` lists each host with its WWNs and fabrics. It replaces `vsso_host_name` and `vsso_host_hbas`, which still work for one
host. All hosts in a request use one operating system type, and every host gets every volume.

With `vsso_use_existing_volumes`, the volumes are found by name and nothing is created. They must all exist, in one pool of one
array. The plan shows each volume's ID, its size and the hosts that already have it: check that these are the right volumes, because
every added host can write to them. List only the new hosts, or the whole cluster. Hosts that already have the volumes are left
as they are. Pool limits are shown but do not stop the plan, because no space is used.

## Virtual storage machines

Hosts see a VSM as one array with its own model and serial number. A volume inside it can move to another array of the VSM while hosts keep
using it, which is what makes the arrays one pool of storage. `vsso_vsm` in `inventory/group_vars/all/vsm.yml` names the VSM volumes go in
by default, and a request can choose another. `none` places volumes on an array itself, as before, and the plan then points out that no VSM was chosen.

A request can use any VSM by giving its name, and the range of virtual LDEV IDs each of its arrays may hand out:

```
vsso_vsm: example-vsm
vsso_virtual_ldev_ranges: |
  ARRAY-B85-1 0x1000-0x1FFF
  ARRAY-B85-2 0x2000-0x2FFF
```

The name is that of the VSM's resource group, exactly as `raidcom get resource` shows it under `RS_GROUP`. It is typically the same on all arrays
of the VSM, while the resource group ID can differ. The plan looks the name up on the arrays to find the VSM's serial number. If the arrays use
the name for different VSMs, the plan stops and asks for the serial number.

`vsso_vsm` also takes the virtual serial number, such as `"90001"`, or a name you chose in `vsso_vsms`, which comes first.

The plan reads the VSM's model from the arrays. The VSM must already exist on all of its arrays, and the ranges must not overlap. Use the same
ranges for a VSM every time.

For VSMs you use often, list them in `vsso_vsms` in `vsm.yml` with a name, serial number, model and ranges. A request then needs no ranges. Ranges in a request replace the ones in `vsm.yml`, array by array.

New volumes need undefined LDEV IDs in the VSM's resource group, and new hosts need unused host group IDs there on each of their ports.
Whatever is missing is added to the VSM on the chosen array, and the plan lists those IDs before you approve:

- LDEV IDs come from the array's virtual LDEV range, so choose a range whose LDEV IDs are free on that array too.
- Only IDs that are not in use and belong to no other resource group are taken. LDEV 0 is never used.
- IDs are added just before the lock described below, because the array refuses it while locked. If the run then stops, they stay in the VSM for the next one.

| Step | Rule in a VSM |
|---|---|
| VSM | Each array with a range must report the serial number, all with the same model, and no other array in the cluster may hold the VSM. All of its arrays must be readable |
| Array and pool | The same rules as below, among the arrays of the VSM. Only the host's volumes inside the VSM count for keeping them together |
| LDEV ID | The lowest undefined one in the VSM, leaving out IDs that are set aside for global-active device. If there are too few, the lowest unused ones in the array's range |
| Virtual LDEV ID | The LDEV ID itself if it is in the array's range and unused, otherwise the lowest unused one in the range. Every array is checked, because a moved volume keeps its ID |
| Port | The same rules as below. The port also needs a free host group ID, and must not belong to another resource group |
| Host group | The one in the VSM that already holds the host's WWN, or a new one, with an ID the VSM already has if possible, named after the host and the virtual serial. A group that also holds WWNs outside the request is refused |
| LUN ID | The lowest one free on every host in the request, and the same for all of them. An existing volume keeps the one it has |

Apply works with LDEVs and host groups here. The array's own server objects are not used, because they do not support a VSM that was set
up by hand. New host groups get the host mode and options Hitachi sets by default for the operating system, plus any in `vsso_host_os_options`.
Apply checks every ID again, and then once more while it holds a lock on the array's resource groups. Others cannot change them during that time,
which can be several minutes. `vsso_vsm_lock: false` turns the lock off.

Apply reads the whole VSM twice, because that is slow: before it changes anything, and under the lock. Just before it adds IDs to the VSM, and at
the end, it reads only the resource groups, the LDEVs in the plan and the host groups on the planned ports. The pool takes about a minute to
read, so it is checked twice: before zoning, and under the lock. New host groups get their volumes as they are created.

### First VSM run

1. Plan one small volume for a test host, and compare the LDEV, virtual LDEV and host group IDs in the plan with the array.
2. Apply it. Then check on the host that the disk shows the VSM's serial number, and that every path is active.
3. Run apply again with the same plan. It should change nothing.

Apply reads back what the array holds, but it cannot see whether a host has logged in to a port. If a path is still missing after a rescan
while the zone is active and the host group is right, the host may need to log in again. On ESXi, `esxcli storage san fc reset -A vmhbaX` does
that. It interrupts I/O on that adapter, so do one adapter at a time, and first check that no device depends on that adapter alone.

If creating a host group fails because no host group ID is free, check the meta_resource group too: Hitachi's module wants one free there
on the same port, even though it uses the one from the VSM.

## LUN IDs without a VSM

In a VSM the plan chooses LUN IDs, so this section does not apply.

VMware requires a shared volume to have the same LUN ID on every host. The array chooses the IDs, and the interface these
playbooks use cannot ask for one. So the volumes are attached in one order to all hosts, starting from the IDs in use today. New hosts
without other volumes should then get matching IDs. That is what the first real host got, but Hitachi does not document it as a rule.

- The plan warns when IDs are likely to differ, as when a host already has other volumes.
- Apply reads the IDs back, lists them, and fails if a shared volume has more than one. `vsso_require_same_lun: false` turns that off.
- To correct a difference, detach the volumes from the new hosts only and attach them in VSP 360,
  setting LUN Range Assignment to the ID the other hosts use. This has not been tried here.

## Selection rules

| Step | Rule |
|---|---|
| Pool, leave out | Mainframe or excluded, wrong drive type, over the space limit, over the pool's own subscription limit, busiest parity group or processor over its limit, or stale load data |
| Pool, choose | The pool that already holds all of the host's volumes, then least used once the new volumes are full, then least busy parity group, then least busy processor |
| Port, leave out | Not a Fibre Channel target, NVMe, link down, LUN security off, no fabric listed, or over the transfer or WWN limit |
| Port, choose | Not already used by another WWN of the same host, then fewest WWNs, then spread over controllers and channel boards, then lowest transfer rate. Each host in a request counts toward the next one's choice |

Three settings in `inventory/group_vars/all/policy.yml` change how pools and ports are ranked:

- `vsso_keep_host_together` (on): when all of a host's volumes are in one pool, new ones go there too. The limits still
  apply. If that pool fails one, the next best is chosen and the plan says why. A host with volumes in several pools gets
  no preference, and the plan flags it. An array that could not be read is not counted.
- `vsso_rank_processor_first` (off): ranks pools by their array's busiest processor before pool use.
- `vsso_port_balance` (`hosts`): `volumes` prefers ports with the fewest LUNs instead of the fewest WWNs.

An array is stale when any of its parity group, processor or port samples is older than 4 hours, or when
samples cover fewer than 24 hours of the window, as after a collector outage. Gaps are skipped, not read as zero. Stale arrays are not
used unless `vsso_stale_array_action` is `allow`.

New volumes always have capacity saving on and share data reduction with snapshots, because a VSP One Block 85 does not attach
volumes without both. `vsso_capacity_saving` in `policy.yml` picks `compression` or `deduplication_and_compression`. The array
needs its Adaptive Data Reduction license. Sharing cannot be turned on later, so if a planned volume already exists without
capacity saving and is not attached, apply stops before any change and names it. Apply never deletes a volume.

For a cluster that spans sites, set `vsso_site` on each array and `vsso_host_site` in the request. An array at the host's
site then comes first. Neither is set today.

## Before the first run

1. Install the collections: `ansible-galaxy collection install -r requirements.yml`
2. Copy `inventory/` to `inventory.local/`, which Git ignores, and make every change below in the copy. In its `hosts.yml`, set the
   arrays, port maps and switches. Ports without a known fabric are left out and never chosen.
3. In `group_vars/all/connections.yml`, set the VSP 360 address and the CA files.
4. Copy `group_vars/all/vault.yml.example` to `vault.yml` beside it, fill it in, and encrypt it with `ansible-vault`. Use a read-only VSP 360 account.
5. Hitachi's modules send usage data to Hitachi by default. To opt out, run the collection's `accept_user_consent.yml`
   playbook with its argument set to No.
6. In `group_vars/all/vsm.yml`, set the default VSM and describe the VSMs you use often. For no default, set `vsso_vsm: none` and empty `vsso_vsms`.
7. Review the limits in `group_vars/all/policy.yml`. These are starting values:

| Setting | Value |
|---|---|
| Parity group busy limit | 50% |
| Processor busy limit | 60% |
| Port transfer limit | 1500 MiB/s |
| Pool space limit, with the new volumes full | 80% |
| Paths for each host WWN | 2 |
| Capacity saving for new volumes | compression |
| History and statistic | 14 days, 95th percentile |

## Run it

```
ansible-playbook -i inventory.local/hosts.yml playbooks/plan.yml  -e @request.example.yml --ask-vault-pass
ansible-playbook -i inventory.local/hosts.yml playbooks/apply.yml -e vsso_approved=true --ask-vault-pass
```

A plan is valid for 4 hours. An edited plan is refused, which guards against mistakes, not against someone who can
change these files.

VSP 360 can refuse long windows, so history is read in pieces, one at a time. If it accepts only one hour per query,
14 days takes about 1,000 queries. Set `vsso_window_days` lower for a first try.

## Automation Platform

[aap/README.md](aap/README.md) sets up the same flow there, with a request form and an approval step. One playbook run from your computer
creates everything, so your addresses and logins never pass through this repository.

## Assumptions to confirm

- The switches are Brocade on Fabric OS 9.2. Set `vsso_switch_vfid` to -1 when virtual fabrics are off.
- Zoning one switch reaches the whole fabric, including linked switches that VSP 360 does not manage. Apply first checks that
  SWITCH-A1 and SWITCH-B1 each see the other switches listed in the inventory, and stops if not. Run one apply at a time.
- The active zone configurations are named Fabric-A and Fabric-B. Apply reads the active name from each switch and stops
  before any change if it differs.
- Storage and host aliases the fabric already has are found by WWN and reused, whatever their names.
- Each host WWN gets its own new zone. The existing peer zones are not changed. Set `vsso_zoning_enabled: false` to leave
  zoning to someone else.
- Odd CL port numbers belong to controller 1 and even ones to controller 2. `vsso_port_layout` overrides this.
- Without a VSM, each host is either new or already registered as a server on the array under the same name.

## Adding an array later

Move its entry into `vsso_arrays` in `inventory/hosts.yml` and add its login to the vault. If it holds a VSM, give it a range in `vsm.yml`. ARRAY-B28-1 is already listed under
`vsso_later_arrays`. Check its load data and port map first.

## Tests

```
pip install ansible-core pytest pytest-xdist
VSSO_HITACHI_COLLECTION=/path/to/vspone_block VSSO_BROCADE_COLLECTION=/path/to/brocade/fos python -m pytest -n 4 tests
```

The playbook tests keep the option checks from Hitachi's own modules, and replace only the part that calls an array.
They run Brocade's own switch modules and replace only the web request. Without both collections they are skipped.
