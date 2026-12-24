# Hourly LDEV check (report only)

Finds volumes that are slow now and were also slow over the last 24 hours, and says what was busy at the time.
It only reads VSP 360. It never contacts an array or a switch, and it does not migrate anything.

**Status:** tested against a stand-in for VSP 360, and its rules replayed on real data. It has not
been run against VSP 360 itself or on Automation Platform, and nothing is scheduled.

## What it decides

| Verdict | Meaning |
|---|---|
| Confirmed | At least 6 of the last hour's 12 samples were slow, and so were at least 3 of the earlier 23 hours |
| Watch | Slow in the last hour, but not often enough earlier |
| Slow, too little history | Slow now, but fewer than 19 of the earlier 23 hours have data |
| Unknown | Too few samples in the last hour, or the array's newest sample is over 45 minutes old |

A sample is slow at 3 ms or more with at least 10 IOPS. Change the limit with `ldev_response_limit_ms`. The other limits are in
`inventory/group_vars/all/settings.yml`. All of them are starting values.

For each slow volume the report gives:

- its usual response time over the 14 days before, for comparison only
- what was busy: the volume's IOPS limit, processor, parity groups, cache write pending or host ports
- whether moving it to another array may help, and what to try first
- what stands in the way of a move: snapshots, a likely GAD pair, a journal name, or no host port

## Run it

1. Copy `inventory/` to `inventory.local/`, which Git ignores. In the copy's `group_vars/all/settings.yml`, set `vsp360_url` and
   the array serials in `ldev_arrays`.
2. Beside it, copy `vault.yml.example` to `vault.yml`, add a VSP 360 service account that can only read, and encrypt it.
3. Run `ansible-playbook -i inventory.local/hosts.yml playbooks/check.yml --ask-vault-pass`. For another limit, add `-e ldev_response_limit_ms=5`.

It writes a Markdown and a JSON report to `reports/`. The job fails, after writing the report, when data was missing or old.
A slow volume does not fail the job. It needs only `ansible-core`.

On Automation Platform, the `reports/` folder is lost when the job ends. The report is also in the job output, and later workflow
steps can use `ldev_check_complete` and `ldev_check_volumes`.

## Known limits

- GAD pairs are guessed from virtual serial numbers, because VSP 360 pair data showed none. Confirm on the array.
- A transfer rate (MB/s) limit on a volume is not checked, only an IOPS limit.
- "Busy at the time" shows what happened together. It does not prove the cause.
- `module_utils/vsp360_client.py` is a copy of code from `../vsso-provisioning/library/vsp360_metrics.py`. Carry fixes across.

## Tests

`pip install ansible-core pytest`, then `python -m pytest tests`. The tests also need `openssl`.
