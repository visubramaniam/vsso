# Running VSSO in Automation Platform

One form, one plan, one approval. A requester fills in the form, the plan job reads the arrays and VSP 360 and shows its choice,
an approver reads it, and only then does the apply job change anything.

Written for Ansible Automation Platform 2.7. **Status:** the setup and the plan have worked on a real 2.7 controller. Apply has worked from a terminal and against stand-ins, but not yet
on that controller. The portal form has been tested against the API of AWX 24.6.1, the open source version of the controller.

| File | Purpose |
|---|---|
| `execution-environment.yml` | The container image the jobs run in |
| `setup.yml` | Creates or updates everything in the controller. Safe to run again |
| `survey.json` | The request form |
| `login-injectors.json` | How a job receives the logins |
| `../playbooks/request.yml` | Starts the workflow for the automation portal |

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
  -t PLATFORM/vsso-ee:1 --extra-build-cli-args="--platform linux/amd64"
```

`PLATFORM` is the address you open Automation Platform at, without `https://`. In 2.7, images and API calls both go through it. Keep the
platform option on a Mac with Apple silicon, or the image will not start on an Intel or AMD controller. Use `docker` in place of `podman` if that is what you have.

### 2. Push it to your hub

```
podman login PLATFORM
podman push PLATFORM/vsso-ee:1
```

Log in with your Automation Platform user name and password, because tokens do not work here. If the platform uses a certificate your computer
does not trust, add `--tls-verify=false` to both commands.

If the controller needs a login to pull the image, create a credential of type Container Registry in the controller first, and give its
name to the setup as `aap_ee_registry_credential`. Turn off its Verify SSL option if the certificate is not trusted.

### 3. Create everything in the controller

Platform 2.7 needs Red Hat's `ansible.controller` collection, version 4.8.0 or later, which is not on Galaxy. Get an offline token from the
"Connect to Hub" page at console.redhat.com/ansible/automation-hub and install it once. Each `read` line waits for you to paste a token, which keeps
it out of your shell history:

```
read -s ANSIBLE_GALAXY_SERVER_RH_TOKEN && export ANSIBLE_GALAXY_SERVER_RH_TOKEN
export ANSIBLE_GALAXY_SERVER_LIST=rh
export ANSIBLE_GALAXY_SERVER_RH_URL=https://console.redhat.com/api/automation-hub/content/published/
export ANSIBLE_GALAXY_SERVER_RH_AUTH_URL=https://sso.redhat.com/auth/realms/redhat-external/protocol/openid-connect/token
ansible-galaxy collection install 'ansible.controller:>=4.8.0'
unset ANSIBLE_GALAXY_SERVER_LIST
```

In Automation Platform, open Access Management > API Tokens and create a token with Write scope and no application. Controller tokens from before
an upgrade to 2.7 no longer work. Then:

```
export CONTROLLER_HOST=https://PLATFORM
read -s CONTROLLER_OAUTH_TOKEN && export CONTROLLER_OAUTH_TOKEN
ansible-playbook -i inventory.local/hosts.yml aap/setup.yml -e aap_ee_image=PLATFORM/vsso-ee:1 --ask-vault-pass
```

If the certificate is not trusted, also run `export CONTROLLER_VERIFY_SSL=false`. Other names, such as the organization, are at the top of
`setup.yml` and can be set with `-e`.

The controller must reach github.com to download the playbooks. It does so during setup and when someone syncs the project, never on its
own, so merged changes reach your jobs only after a sync.

### 4. Give people access

| Who | Access |
|---|---|
| Requesters | Execute on the workflow **VSSO smart provisioning**, or on **VSSO storage request** for the [automation portal](#automation-portal) |
| Approvers | Approve on that workflow, and View on the job template **VSSO plan**, or they cannot read the plan |
| Everyone else | Nothing on **VSSO apply**. Anyone who can start it directly can skip the approval |

Administrators of the organization can do all of this already.

## Automation portal

The portal shows job templates but not workflows. The job template **VSSO storage request** has the same form, and starts the workflow with
the answers. The plan and the approval then work as before. Someone who requests through the portal needs no access to the workflow itself.

1. In Automation Platform, create a normal user, such as `vsso-portal`, with no administrator role. Give it Execute on the workflow
   **VSSO smart provisioning** and nothing else. The request job signs in as this user, so the most its password can do is start a request.
2. Add it to your vault with `ansible-vault edit inventory.local/group_vars/all/vault.yml`:
   `vault_vsso_portal_user: {username: vsso-portal, password: "..."}`
3. Run the setup again, as in step 3 above. The image stays the same.
4. Give requesters Execute on the job template **VSSO storage request**. People only see tiles for job templates they have access to.
5. To hide the plan and apply tiles from administrators and approvers too, edit `app-config.production.yaml` on the portal. Under `catalog`,
   `providers`, `rhaap`, your environment, `sync`, find the `jobTemplates` section that is already there, and add this line inside it:
   `excludeLabels: [portal-hidden]`. If `excludeLabels` is there already, add the label to its list, because a second copy of a key stops the
   portal. Restart the portal. The tiles go at its next sync.

The portal run ends as soon as the workflow has started, and shows its number and address. It does not wait for the plan, so a plan that
finds no placement shows only in Automation Platform. Mistakes in the form, such as a bad WWN, show in the portal at once.
A misspelled VSM name shows in the plan, because only the arrays know the names.

The workflow is listed as started by `vsso-portal`. The plan job's "Show who asked" step names the person who filled in the form.

## First run

Start with hosts that already have their volumes. Fill in the form with their names, WWNs and volume name, and set **Volumes already exist** to Yes.
The plan should then list those volumes and hosts with nothing left to add. You can deny the approval and still have tested the image, logins, network and form.

## Good to know

- The workflow carries the plan from the plan job to the apply job. Apply checks that it is unchanged and less than 4 hours old.
- One request runs at a time. A second one waits until the first is approved, denied or timed out after 4 hours.
- **VSM** on the form takes the VSM's name: its resource group name, exactly as `raidcom get resource` shows it, and typically the same on all
  its arrays. It also takes the virtual serial number, a name from `vsm.yml`, or `none`. A VSM that is not in `vsm.yml` also needs
  **Virtual LDEV ranges**, one line for each of its arrays. After you add or change a VSM in `vsm.yml`, run the setup again.
- The limits on the form start from the values in `inventory.local` and override them for that request.
- If apply stops partway, fix the cause and relaunch that **VSSO apply** job within the 4 hours. It has the same plan and finishes only what is missing.
