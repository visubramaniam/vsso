# Running VSSO in Automation Platform

One form, one plan, one approval. A requester fills in the form, the plan job reads the arrays and VSP 360 and shows its choice,
an approver reads it, and only then does the apply job change anything.

Written for Ansible Automation Platform 2.5. **Status:** the setup has been run against the API of AWX 24.6.1, the open source
version of the same controller, and the jobs against stand-in arrays and switches. The image has not been built, and nothing has run on a real controller yet.

| File | Purpose |
|---|---|
| `execution-environment.yml` | The container image the jobs run in |
| `setup.yml` | Creates or updates everything in the controller. Safe to run again |
| `survey.json` | The request form |
| `login-injectors.json` | How a job receives the logins |

## Where your values go

This repository is public, so the setup copies your values from your computer straight to the controller:

- **Addresses, port maps and limits** in `inventory.local` become the controller's VSSO inventory. Anyone who can view that inventory can read them.
- **Logins** in `vault.yml` become one encrypted credential. The vault password stays with you.
- **CA files** named in `connections.yml` are stored in the same credential.

`inventory.local` stays the original. To change a setting or add an array, change it there and run the setup again. It does not remove
an array you deleted from the controller, but takes it out of its group, so jobs stop using it.

## Set it up

Run everything from the `vsso-provisioning` folder, on the computer that holds `inventory.local`.

### 1. Build the image

You need Podman or Docker, `pip install ansible-builder`, and a Red Hat login. Hitachi's modules send usage data to Hitachi by default. To opt
out, follow the note in `execution-environment.yml` first.

```
podman login registry.redhat.io
ansible-builder build --container-runtime podman -f aap/execution-environment.yml -c /tmp/vsso-ee \
  -t HUB/vsso-ee:1 --extra-build-cli-args="--platform linux/amd64"
```

`HUB` is the address of your private automation hub. Keep the platform option on a Mac with Apple silicon, or the image will not start on
an Intel or AMD controller. Use `docker` in place of `podman` if that is what you have.

### 2. Push it to your hub

```
podman login HUB
podman push HUB/vsso-ee:1
```

If the controller needs a login to pull from the hub, create a credential of type Container Registry in the controller first, and give its
name to the setup as `aap_ee_registry_credential`.

### 3. Create everything in the controller

Create a token with write scope for your user in Automation Platform. Then:

```
ansible-galaxy collection install awx.awx:24.6.1
export CONTROLLER_HOST=https://YOUR_PLATFORM_ADDRESS
export CONTROLLER_OPTIONAL_API_URLPATTERN_PREFIX=/api/controller/
read -s CONTROLLER_OAUTH_TOKEN && export CONTROLLER_OAUTH_TOKEN
ansible-playbook -i inventory.local/hosts.yml aap/setup.yml -e aap_ee_image=HUB/vsso-ee:1 --ask-vault-pass
```

The `read` line waits for you to paste the token, which keeps it out of your shell history. Other names, such as the organization, are at the
top of `setup.yml` and can be set with `-e`. A warning about the collection version and the platform is expected.

The controller must reach github.com to download the playbooks. It does so during setup and when someone syncs the project, never on its
own, so merged changes reach your jobs only after a sync.

### 4. Give people access

| Who | Access |
|---|---|
| Requesters | Execute on the workflow **VSSO smart provisioning** |
| Approvers | Approve on that workflow, and View on the job template **VSSO plan**, or they cannot read the plan |
| Everyone else | Nothing on **VSSO apply**. Anyone who can start it directly can skip the approval |

Administrators of the organization can do all of this already.

## First run

Start with hosts that already have their volumes. Fill in the form with their names, WWNs and volume name, and set **Volumes already exist** to Yes.
The plan should then list those volumes and hosts with nothing left to add. You can deny the approval and still have tested the image, logins, network and form.

## Good to know

- The workflow carries the plan from the plan job to the apply job. Apply checks that it is unchanged and less than 4 hours old.
- One request runs at a time. A second one waits until the first is approved, denied or timed out after 4 hours.
- The limits on the form start from the values in `inventory.local` and override them for that request.
- If apply stops partway, fix the cause and relaunch that **VSSO apply** job within the 4 hours. It has the same plan and finishes only what is missing.
