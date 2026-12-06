# Connecting AWS to rolemgr: overview

rolemgr reads IAM from your AWS accounts through **one IAM user, the broker** (`rolemgr-broker`),
and **two roles in every account**:

- `RoleManagerRead`: IAM read-only (plus read-only Organizations access in the management account).
- `RoleManagerWrite`: used only by approved changes in a later release. This release never uses it.

The broker can do nothing except `sts:AssumeRole` + `sts:SetSourceIdentity` into those roles. Every
session carries the operator's email as `SourceIdentity`, so CloudTrail shows who was behind it.
rolemgr manages access only: neither role has any non-IAM permission.

## Pick a setup

| Setup | Use it when | Guide |
|---|---|---|
| `aws_org` | You have an AWS Organization. One connection covers every member account. | `get_setup_guide(kind="aws_org")` |
| `aws_account` | A single standalone account (no Organization, or just a test account). | `get_setup_guide(kind="aws_account")` |

## The steps, in short

1. **Get the templates.** `rolemgr setup templates --out DIR` writes `rolemgr-broker.yaml` and
   `rolemgr-member-roles.yaml` to `DIR` (they are also in the repo under `infra/aws/`).
2. **Deploy the broker stack** (`rolemgr-broker.yaml`) with an admin profile. Never use the root user.
3. **Deploy the roles** (`rolemgr-member-roles.yaml`) in every account. Two parameters matter:
   - `BrokerPrincipalArn` = the broker **IAM user ARN**, the stack output `BrokerUserArn`, e.g.
     `arn:aws:iam::111111111111:user/rolemgr-broker`. Not the CloudFormation stack ARN.
   - `AllowedSourceIdentityPattern` = `'*'` (keep it: background jobs use the identity
     `rolemgr-system`, operators use their email; a SourceIdentity is still required).
4. **Create an access key** for `rolemgr-broker` by hand (`aws iam create-access-key`). The template
   creates none on purpose, so the secret never appears in CloudFormation.
5. **Register the connection.** A super_admin asks the assistant to connect AWS; the assistant opens a
   **secure prompt in the operator's own terminal**. The access key is typed there only, never in the
   chat. rolemgr validates it, stores it encrypted and starts account discovery.
6. **Environments and rules.** Define environments (e.g. `management`, `prod`, `nonprod`) and
   classification rules so each account gets a risk level (`rolemgr environments add`,
   `rolemgr env-rules set`).
7. **Snapshot.** Discovery queues an IAM snapshot of each account; after that, ask questions like
   "what can bob do?" or "any old access keys?".

Full reference: `docs/setup-aws.md`.
