# Setting up AWS for rolemgr

This guide connects rolemgr to an AWS Organization. The example uses an Organization with three accounts:

| Account | Role in the org | rolemgr environment | Risk |
|---|---|---|---|
| **management-account** | Organization management account | `management` | critical |
| **prod-account** | member, production | `prod` | high |
| **nonprod-account** | member, staging + dev | `nonprod` | medium |

## How it works

```
rolemgr server ── env/DB: access key of IAM user `rolemgr-broker` (management-account)
     │  the broker can ONLY call sts:AssumeRole + sts:SetSourceIdentity
     ▼
AssumeRole(SourceIdentity = <operator email>)
     ├─► RoleManagerRead   in management-account, prod-account, nonprod-account   (IAM read; + Organizations read in management-account)
     └─► RoleManagerWrite  in each account  (IAM users/groups/attachments/keys; executor only, after approval)
```

- The broker user holds no permissions of its own beyond assuming the two rolemgr roles.
- Both roles trust **only** the broker. They refuse any session without a `SourceIdentity`, so every
  CloudTrail event in every account names the rolemgr operator behind it.
- `RoleManagerWrite` has explicit Deny guard rails. It can't modify `RoleManager*` roles or the
  broker, can't create keys for `RoleManager*` users, and can't touch the root user. Optionally it
  can only create users that carry a permissions boundary you choose.
- rolemgr manages **access only**. Neither role has any non-IAM permission (no S3, EC2, ...).

Templates:
- `infra/aws/rolemgr-broker.yaml`: the broker IAM user (one stack, in management-account)
- `infra/aws/rolemgr-member-roles.yaml`: the two roles (a StackSet for the members, plus one normal
  stack in management-account)

## Prerequisites

- AWS CLI v2, with an **administrator profile for management-account** (an IAM Identity Center admin
  permission set or an admin role). **Never use the root user** for any of this.
- AWS Organizations with all features enabled; prod-account and nonprod-account are members.
- A running rolemgr server (see `infra/docker/README.md`) and the `rolemgr` CLI, logged in as a
  `super_admin`.

```bash
export AWS_PROFILE=mgmt-admin      # your admin profile in the management account
export AWS_REGION=us-east-1           # IAM is global; this is only where the stacks live

ORG_ID=$(aws organizations describe-organization --query 'Organization.Id' --output text)
ROOT_ID=$(aws organizations list-roots --query 'Roots[0].Id' --output text)
aws organizations list-accounts --query 'Accounts[].[Id,Name,Status]' --output table
echo "org=$ORG_ID root=$ROOT_ID"
```

## Step 1: the broker user (management-account)

```bash
aws cloudformation deploy \
  --stack-name rolemgr-broker \
  --template-file infra/aws/rolemgr-broker.yaml \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides OrgId="$ORG_ID" \
  --tags managed-by=rolemgr

BROKER_ARN=$(aws cloudformation describe-stacks --stack-name rolemgr-broker \
  --query "Stacks[0].Outputs[?OutputKey=='BrokerUserArn'].OutputValue" --output text)
echo "$BROKER_ARN"    # arn:aws:iam::<management-account-id>:user/rolemgr-broker
```

With `OrgId` set, the broker can only assume `RoleManager*` roles in accounts that belong to your
organization (`aws:ResourceOrgID`).

### Create the access key by hand

The template deliberately creates **no** access key, so the secret never appears in CloudFormation
parameters, outputs or events. Create one yourself and paste it straight into rolemgr in Step 4.
Don't store it in a file, a ticket or a chat.

```bash
aws iam create-access-key --user-name rolemgr-broker \
  --query 'AccessKey.[AccessKeyId,SecretAccessKey]' --output text
```

## Step 2: the roles in every member account (service-managed StackSet)

Enable trusted access between CloudFormation StackSets and Organizations (once per org):

```bash
aws cloudformation activate-organizations-access
```

Create the StackSet with auto-deployment. Every current **and future** member account gets the
roles, and accounts that leave the org lose them.

```bash
aws cloudformation create-stack-set \
  --stack-set-name rolemgr-member-roles \
  --description "rolemgr RoleManagerRead / RoleManagerWrite roles" \
  --template-body file://infra/aws/rolemgr-member-roles.yaml \
  --permission-model SERVICE_MANAGED \
  --auto-deployment Enabled=true,RetainStacksOnAccountRemoval=false \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameters \
    ParameterKey=BrokerPrincipalArn,ParameterValue="$BROKER_ARN" \
    ParameterKey=IsManagementAccount,ParameterValue=false \
    ParameterKey=AllowedSourceIdentityPattern,ParameterValue='*'

# Deploy to the whole org (root). To limit it, pass specific OU ids instead of $ROOT_ID.
# ONE region only: IAM is global, so a second region would collide on the role names.
aws cloudformation create-stack-instances \
  --stack-set-name rolemgr-member-roles \
  --deployment-targets OrganizationalUnitIds="$ROOT_ID" \
  --regions "$AWS_REGION" \
  --operation-preferences FailureToleranceCount=0,MaxConcurrentCount=5

# Follow progress
aws cloudformation list-stack-set-operations --stack-set-name rolemgr-member-roles \
  --query 'Summaries[0].[OperationId,Status]' --output text
aws cloudformation list-stack-instances --stack-set-name rolemgr-member-roles \
  --query 'Summaries[].[Account,Status,StackInstanceStatus.DetailedStatus]' --output table
```

Optional hardening parameters:
- `PermissionsBoundaryArn=arn:aws:iam::<acct>:policy/...`: `RoleManagerWrite` can then only create
  users with exactly this boundary, can't remove boundaries, and can't edit the boundary policy.
  The policy must exist in **every** account, at the same path and name. Deploy it with its own
  StackSet first.
- `ManagedPolicyPath` (default `/rolemgr/`): the only IAM path where rolemgr may create or edit
  customer managed policies.

## Step 3: the same roles in management-account (normal stack)

Service-managed StackSets **never deploy to the management account**, so management-account needs its own
stack. `IsManagementAccount=true` adds read-only Organizations access (`organizations:Describe*`,
`organizations:List*`) to `RoleManagerRead`. rolemgr uses it to discover the accounts.

```bash
aws cloudformation deploy \
  --stack-name rolemgr-member-roles \
  --template-file infra/aws/rolemgr-member-roles.yaml \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides \
    BrokerPrincipalArn="$BROKER_ARN" \
    IsManagementAccount=true \
    AllowedSourceIdentityPattern='*' \
  --tags managed-by=rolemgr
```

### Check the setup with the broker key (optional)

```bash
aws configure --profile rolemgr-broker        # paste the broker key
MGMT_ACCOUNT_ID=$(aws sts get-caller-identity --profile rolemgr-broker --query Account --output text)

# Must FAIL (AccessDenied): no SourceIdentity
aws sts assume-role --profile rolemgr-broker \
  --role-arn "arn:aws:iam::$MGMT_ACCOUNT_ID:role/RoleManagerRead" --role-session-name check

# Must SUCCEED
aws sts assume-role --profile rolemgr-broker \
  --role-arn "arn:aws:iam::$MGMT_ACCOUNT_ID:role/RoleManagerRead" --role-session-name check \
  --source-identity you@example.com --query 'AssumedRoleUser.Arn'
```

Delete that local profile afterwards (`~/.aws/credentials`). The key belongs only in rolemgr.

## Step 4: register the organization in rolemgr

One connection covers the whole org. rolemgr validates it before saving. It calls
`sts:GetCallerIdentity`, then assumes `RoleManagerRead` in management-account with your email as
`SourceIdentity`, then calls `organizations:DescribeOrganization`. After that it queues account
discovery.

```bash
rolemgr connections add --name example-org --type aws_org
# prompts for the access key id and the secret access key (hidden input)
rolemgr connections list
rolemgr accounts list        # after discovery: management-account, prod-account, nonprod-account
```

> The exact CLI flags may differ slightly; check `rolemgr connections add --help`. The API
> equivalent is `POST /api/v1/connections` with
> `{"provider":"aws","name":"example-org","type":"aws_org","auth_method":"access_key","credentials":{...}}`
> (see `docs/api/phase1.md`). The secret is encrypted at rest and is never returned by the API.

If validation fails:
- `credentials_invalid`: wrong or inactive key.
- `assume_role_failed`: the management-account stack from Step 3 is missing, the broker ARN in the trust
  policy is wrong, or your email doesn't match `AllowedSourceIdentityPattern`.
- `not_an_organization`: `IsManagementAccount` wasn't `true` in management-account, or the key isn't from the
  management account.

## Step 5: environments and classification rules

```bash
rolemgr environments add management --risk critical \
  --description "Organization management account (management-account)"
rolemgr environments add prod    --risk high   --description "Production (prod-account)"
rolemgr environments add nonprod --risk medium --description "Staging + dev (nonprod-account)"
```

Rules are checked in order and the first match wins. Save this as `example-rules.json`:

```json
{
  "rules": [
    {"match_type": "name_regex", "match_key": null,  "match_value": "management-account",    "environment": "management"},
    {"match_type": "tag",        "match_key": "env", "match_value": "prod",       "environment": "prod"},
    {"match_type": "name_regex", "match_key": null,  "match_value": ".*-ops",     "environment": "prod"},
    {"match_type": "name_regex", "match_key": null,  "match_value": ".*-engg",    "environment": "nonprod"}
  ]
}
```

```bash
rolemgr env-rules set --file example-rules.json
rolemgr env-rules show
rolemgr accounts list        # management-account=management, prod-account=prod, nonprod-account=nonprod
```

- `name_regex` is a Python `fullmatch` on the account name. The other match types are `tag`,
  `ou_path` (a glob such as `/Workloads/Prod/*`) and `account_id`. A safer rule for management-account is
  `{"match_type":"account_id","match_value":"<management-account-id>","environment":"management"}`, because
  it can't be fooled by renaming an account.
- An account can be pinned by hand: `PATCH /accounts/{id}` with `{"environment": "prod"}`.
- To tell dev from staging *inside* nonprod-account, tag IAM principals (`env=dev|staging`) or use
  IAM paths (`/dev/`). Principal-level environments come in a later phase.

## Security notes

- **Never use the root user** for setup or day-to-day work. Lock root down with MFA and no access
  keys. `RoleManagerWrite` explicitly can't act on `arn:aws:iam::*:root`.
- **Rotate the broker key** at least every 90 days, and immediately if it may have leaked:
  1. `aws iam create-access-key --user-name rolemgr-broker` (a user can have two keys)
  2. `rolemgr connections rotate example-org`. rolemgr validates the new key and checks that it
     belongs to the same account.
  3. `aws iam update-access-key --user-name rolemgr-broker --access-key-id <OLD> --status Inactive`,
     wait a day, then `aws iam delete-access-key ... --access-key-id <OLD>`.
- **Don't recreate the broker user casually.** Trust policies are bound to the user's internal id.
  If you delete and recreate `rolemgr-broker`, update the StackSet and the management-account stack (same
  `BrokerPrincipalArn`) so IAM re-resolves the principal.
- **Keep `AllowedSourceIdentityPattern` at `*` for now.** Background jobs (discovery, snapshots) use the identity
  `rolemgr-system`, and operators use their email. A narrower single pattern such as `*@example.com` would
  block the jobs. A SourceIdentity is still *required* either way.
- **Watch CloudTrail** for `AssumeRole` events on `RoleManager*`. Each one carries `sourceIdentity`.
  Alert on any `rolemgr-broker` activity that isn't `sts:AssumeRole`.
- **Protect the master key** (`ROLEMGR_MASTER_KEY`). It decrypts the stored broker secret. Back it
  up separately from the database.
- **Later: get the broker out of the management account.** Move it to a dedicated security or tools
  account. Register that account as a delegated administrator for Organizations
  (`aws organizations register-delegated-administrator`) and for StackSets, so discovery and role
  deployment don't need management-account credentials.
- **Later: no long-lived keys at all.** Run rolemgr on ECS or EKS with a task or pod role, or use IAM
  Roles Anywhere or OIDC federation from outside AWS. Set `BrokerPrincipalArn` to that role's ARN
  (the template accepts `user/` and `role/` ARNs) and delete the broker user and its keys.

## Tearing down

```bash
aws cloudformation delete-stack-instances --stack-set-name rolemgr-member-roles \
  --deployment-targets OrganizationalUnitIds="$ROOT_ID" --regions "$AWS_REGION" --no-retain-stacks
aws cloudformation delete-stack-set --stack-set-name rolemgr-member-roles   # after the operation finishes
aws cloudformation delete-stack --stack-name rolemgr-member-roles           # management-account
aws iam delete-access-key --user-name rolemgr-broker --access-key-id <KEY_ID>
aws cloudformation delete-stack --stack-name rolemgr-broker
```
