# Connect a single AWS account (`aws_account`)

For one standalone account (no Organization). The broker user and both roles live in the **same
account**. You need AWS CLI v2 with an **administrator profile for that account** (never the root
user) and the `rolemgr` CLI logged in as a super_admin.

## 0. Templates

```bash
rolemgr setup templates --out ./rolemgr-templates     # rolemgr-broker.yaml, rolemgr-member-roles.yaml
cd ./rolemgr-templates
export AWS_PROFILE=account-admin AWS_REGION=us-east-1
```

## 1. The broker user

No Organization, so leave `OrgId` empty:

```bash
aws cloudformation deploy --stack-name rolemgr-broker \
  --template-file rolemgr-broker.yaml --capabilities CAPABILITY_NAMED_IAM \
  --tags managed-by=rolemgr

BROKER_ARN=$(aws cloudformation describe-stacks --stack-name rolemgr-broker \
  --query "Stacks[0].Outputs[?OutputKey=='BrokerUserArn'].OutputValue" --output text)
echo "$BROKER_ARN"   # must look like arn:aws:iam::<account-id>:user/rolemgr-broker
```

`BROKER_ARN` is the **IAM user ARN** from the `BrokerUserArn` output, **not** the CloudFormation
stack ARN (`arn:aws:cloudformation:...`).

## 2. The roles (same account)

```bash
aws cloudformation deploy --stack-name rolemgr-member-roles \
  --template-file rolemgr-member-roles.yaml --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides BrokerPrincipalArn="$BROKER_ARN" IsManagementAccount=false \
                        AllowedSourceIdentityPattern='*' \
  --tags managed-by=rolemgr
```

Keep `AllowedSourceIdentityPattern='*'`: background jobs use the identity `rolemgr-system`; a
SourceIdentity is still required on every session.

## 3. The access key (by hand)

```bash
aws iam create-access-key --user-name rolemgr-broker \
  --query 'AccessKey.[AccessKeyId,SecretAccessKey]' --output text
```

**Do not paste it into the chat**, a file or a ticket.

## 4. Register the connection (secure prompt)

Tell the assistant the stacks are done and the connection name you want (e.g. `my-account`). A
super_admin's assistant then calls `request_connection_credentials(connection_type="aws_account")`:
the rolemgr CLI asks for the access key id and the secret **with hidden input in your own
terminal** and sends them straight to rolemgr. The assistant never sees them.

If validation fails:
- `credentials_invalid`: wrong or inactive key.
- `assume_role_failed`: the roles stack is missing, `BrokerPrincipalArn` is wrong (stack ARN
  instead of the user ARN?), or `AllowedSourceIdentityPattern` does not match.

## 5. After registration

rolemgr discovers the account and queues an IAM snapshot. Optionally create an environment and a
rule (`rolemgr environments add prod --risk high`, then an `account_id` rule) so the account gets a
risk level.
