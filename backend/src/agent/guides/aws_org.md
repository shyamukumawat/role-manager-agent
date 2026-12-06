# Connect an AWS Organization (`aws_org`)

You need: AWS CLI v2, an **administrator profile for the management account** (never the root
user), Organizations with all features enabled, and the `rolemgr` CLI logged in as a super_admin.

## 0. Templates and variables

```bash
rolemgr setup templates --out ./rolemgr-templates     # rolemgr-broker.yaml, rolemgr-member-roles.yaml
cd ./rolemgr-templates
export AWS_PROFILE=mgmt-admin AWS_REGION=us-east-1
ORG_ID=$(aws organizations describe-organization --query 'Organization.Id' --output text)
ROOT_ID=$(aws organizations list-roots --query 'Roots[0].Id' --output text)
```

## 1. The broker user (management account)

```bash
aws cloudformation deploy --stack-name rolemgr-broker \
  --template-file rolemgr-broker.yaml --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides OrgId="$ORG_ID" --tags managed-by=rolemgr

BROKER_ARN=$(aws cloudformation describe-stacks --stack-name rolemgr-broker \
  --query "Stacks[0].Outputs[?OutputKey=='BrokerUserArn'].OutputValue" --output text)
echo "$BROKER_ARN"   # must look like arn:aws:iam::<mgmt-account-id>:user/rolemgr-broker
```

`BROKER_ARN` is the **IAM user ARN** from the `BrokerUserArn` output. Do **not** use the stack ARN
(`arn:aws:cloudformation:...:stack/...`): the role trust would not match and every AssumeRole fails.

## 2. The roles in every member account (service-managed StackSet)

```bash
aws cloudformation activate-organizations-access    # once per org

aws cloudformation create-stack-set --stack-set-name rolemgr-member-roles \
  --template-body file://rolemgr-member-roles.yaml \
  --permission-model SERVICE_MANAGED \
  --auto-deployment Enabled=true,RetainStacksOnAccountRemoval=false \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameters ParameterKey=BrokerPrincipalArn,ParameterValue="$BROKER_ARN" \
               ParameterKey=IsManagementAccount,ParameterValue=false \
               ParameterKey=AllowedSourceIdentityPattern,ParameterValue='*'

# ONE region only (IAM is global; a second region collides on the role names)
aws cloudformation create-stack-instances --stack-set-name rolemgr-member-roles \
  --deployment-targets OrganizationalUnitIds="$ROOT_ID" --regions "$AWS_REGION" \
  --operation-preferences FailureToleranceCount=0,MaxConcurrentCount=5
```

Follow it with `aws cloudformation list-stack-instances --stack-set-name rolemgr-member-roles`.

## 3. The same roles in the management account (normal stack)

StackSets never deploy to the management account, so it needs its own stack, with
`IsManagementAccount=true` (adds read-only Organizations access for account discovery):

```bash
aws cloudformation deploy --stack-name rolemgr-member-roles \
  --template-file rolemgr-member-roles.yaml --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides BrokerPrincipalArn="$BROKER_ARN" IsManagementAccount=true \
                        AllowedSourceIdentityPattern='*' \
  --tags managed-by=rolemgr
```

Keep `AllowedSourceIdentityPattern='*'`: background jobs use the identity `rolemgr-system`, so a
pattern like `*@example.com` would block snapshots. A SourceIdentity is still required.

## 4. The access key (by hand)

```bash
aws iam create-access-key --user-name rolemgr-broker \
  --query 'AccessKey.[AccessKeyId,SecretAccessKey]' --output text
```

Keep it on screen only. **Do not paste it into the chat**, a file or a ticket.

## 5. Register the connection (secure prompt)

Tell the assistant the stacks are done and the connection name you want (e.g. `example-org`).
A super_admin's assistant then calls `request_connection_credentials(connection_type="aws_org")`:
the rolemgr CLI asks for the access key id and the secret **with hidden input in your own
terminal** and sends them straight to rolemgr. The assistant never sees them.

If validation fails:
- `credentials_invalid`: wrong or inactive key.
- `assume_role_failed`: the step 3 stack is missing, `BrokerPrincipalArn` is wrong (stack ARN
  instead of the user ARN?), or `AllowedSourceIdentityPattern` does not match.
- `not_an_organization`: `IsManagementAccount` was not `true`, or the key is not from the
  management account.

## 6. After registration

Discovery finds the accounts and queues an IAM snapshot of each. Then define environments and
rules (`rolemgr environments add prod --risk high`, `rolemgr env-rules set --file rules.json`).
Accounts marked `unreachable` lack the roles: check the StackSet instances.
