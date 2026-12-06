"""Moto-backed AWS fixture organization for backend-aws tests.

Organization (management account = moto's default account 123456789012):

    Root
    ├── mgmt            (management account)            tags: env=management
    └── Workloads/
        ├── Prod/  prod-account                             tags: env=prod, team=platform
        └── Engg/  nonprod-account                            tags: env=nonprod

IAM in nonprod-account: group `analysts` (policy AnalystsRead attached), user `bob`
(member of analysts, tag team=data, inline policy, one access key), user `ci-bot` (one access
key), role `deployer` (trusts the broker user, ec2.amazonaws.com and a SAML provider, with an
ExternalId condition), plus moto's own OrganizationAccountAccessRole (trusts mgmt root).
The broker user `rolemgr-broker` lives in mgmt; its access key is what a connection stores.

Use inside an active `mock_aws()` context:

    with mock_aws():
        org = build_org()
"""

import json
from dataclasses import dataclass

import boto3
from moto import mock_aws
from moto.core import DEFAULT_ACCOUNT_ID
from moto.organizations.models import organizations_backends

from src.connectors.aws import sessions

MGMT_ID = DEFAULT_ACCOUNT_ID  # "123456789012"


@dataclass
class FixtureOrg:
    mgmt_id: str
    ops_id: str
    engg_id: str
    broker_key_id: str
    broker_secret: str
    bob_key_id: str


def _client(service: str, creds: dict | None = None):
    if creds is None:
        return boto3.client(service, region_name="us-east-1")
    return boto3.client(
        service,
        region_name="us-east-1",
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretAccessKey"],
        aws_session_token=creds["SessionToken"],
    )


def as_account(account_id: str) -> dict:
    """Admin credentials inside a member account (moto lets AssumeRole switch accounts)."""
    return _client("sts").assume_role(
        RoleArn=f"arn:aws:iam::{account_id}:role/OrganizationAccountAccessRole",
        RoleSessionName="fixture",
    )["Credentials"]


def create_broker(iam=None, user: str = "rolemgr-broker") -> tuple[str, str]:
    iam = iam or _client("iam")
    iam.create_user(UserName=user)
    key = iam.create_access_key(UserName=user)["AccessKey"]
    return key["AccessKeyId"], key["SecretAccessKey"]


def build_org() -> FixtureOrg:
    org = _client("organizations")
    org.create_organization(FeatureSet="ALL")
    # moto names the management account "master"; rename it like the real deployment.
    backend = organizations_backends[MGMT_ID]["aws"]
    for acct in backend.accounts:
        if acct.id == MGMT_ID:
            acct.name = "management-account"
    org.tag_resource(ResourceId=MGMT_ID, Tags=[{"Key": "env", "Value": "management"}])

    root_id = org.list_roots()["Roots"][0]["Id"]
    workloads = org.create_organizational_unit(ParentId=root_id, Name="Workloads")
    workloads_id = workloads["OrganizationalUnit"]["Id"]
    prod_id = org.create_organizational_unit(ParentId=workloads_id, Name="Prod")[
        "OrganizationalUnit"]["Id"]
    engg_ou_id = org.create_organizational_unit(ParentId=workloads_id, Name="Engg")[
        "OrganizationalUnit"]["Id"]

    def member(name: str, email: str, tags: dict[str, str], ou_id: str) -> str:
        status = org.create_account(
            AccountName=name, Email=email,
            Tags=[{"Key": k, "Value": v} for k, v in tags.items()],
        )["CreateAccountStatus"]
        account_id = status["AccountId"]
        org.move_account(AccountId=account_id, SourceParentId=root_id,
                         DestinationParentId=ou_id)
        return account_id

    ops_id = member("prod-account", "aws-ops@example.com",
                    {"env": "prod", "team": "platform"}, prod_id)
    engg_id = member("nonprod-account", "aws-engg@example.com", {"env": "nonprod"}, engg_ou_id)

    broker_key_id, broker_secret = create_broker()
    bob_key_id = seed_engg_iam(engg_id)
    return FixtureOrg(MGMT_ID, ops_id, engg_id, broker_key_id, broker_secret, bob_key_id)


def seed_engg_iam(account_id: str) -> str:
    iam = _client("iam", as_account(account_id))
    policy_arn = iam.create_policy(
        PolicyName="AnalystsRead",
        PolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": [
            {"Effect": "Allow", "Action": ["s3:GetObject", "s3:ListBucket"], "Resource": "*"}]}),
    )["Policy"]["Arn"]
    iam.create_group(GroupName="analysts")
    iam.attach_group_policy(GroupName="analysts", PolicyArn=policy_arn)

    iam.create_user(UserName="bob", Tags=[{"Key": "team", "Value": "data"}])
    iam.add_user_to_group(GroupName="analysts", UserName="bob")
    iam.attach_user_policy(UserName="bob", PolicyArn=policy_arn)
    iam.put_user_policy(
        UserName="bob", PolicyName="bob-extra",
        PolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": [
            {"Effect": "Allow", "Action": "athena:*", "Resource": "*"}]}),
    )
    bob_key = iam.create_access_key(UserName="bob")["AccessKey"]["AccessKeyId"]

    iam.create_user(UserName="ci-bot", Path="/automation/")
    iam.create_access_key(UserName="ci-bot")

    iam.create_role(
        RoleName="deployer",
        AssumeRolePolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": [
            {"Effect": "Allow",
             "Principal": {"AWS": f"arn:aws:iam::{MGMT_ID}:user/rolemgr-broker"},
             "Action": ["sts:AssumeRole", "sts:SetSourceIdentity"],
             "Condition": {"StringEquals": {"sts:ExternalId": "example"}}},
            {"Effect": "Allow", "Principal": {"Service": "ec2.amazonaws.com"},
             "Action": "sts:AssumeRole"},
            {"Effect": "Allow",
             "Principal": {"Federated": f"arn:aws:iam::{account_id}:saml-provider/okta"},
             "Action": "sts:AssumeRoleWithSAML"},
        ]}),
        Tags=[{"Key": "team", "Value": "platform"}],
    )
    iam.attach_role_policy(RoleName="deployer", PolicyArn=policy_arn)
    return bob_key


# --- fixture generator and API helpers ---------------------------------------------------

def aws_world():
    """Generator for a test fixture: a fresh moto world with the fixture organization.

        @pytest.fixture
        def aws_org():
            yield from aws_world()
    """
    sessions.invalidate()
    with mock_aws():
        yield build_org()
    sessions.invalidate()


def connection_body(org: FixtureOrg, **overrides) -> dict:
    body = {
        "provider": "aws", "name": "example-org", "type": "aws_org",
        "auth_method": "access_key",
        "credentials": {"access_key_id": org.broker_key_id,
                        "secret_access_key": org.broker_secret},
    }
    body.update(overrides)
    return body


def create_connection(client, org: FixtureOrg, **overrides) -> dict:
    r = client.post("/api/v1/connections", json=connection_body(org, **overrides))
    assert r.status_code == 201, r.text
    return r.json()


def put_rules(client, rules: list[dict]) -> dict:
    r = client.put("/api/v1/environment-rules", json={"rules": rules})
    assert r.status_code == 200, r.text
    return r.json()


def make_envs(client) -> None:
    for name, risk in (("management", "critical"), ("prod", "high"), ("nonprod", "medium")):
        r = client.post("/api/v1/environments", json={"name": name, "risk_level": risk})
        assert r.status_code == 201, r.text


def accounts_by_name(client) -> dict[str, dict]:
    return {a["name"]: a for a in client.get("/api/v1/accounts").json()["items"]}


def broker_in_account(account_id: str, user: str = "rolemgr-broker") -> tuple[str, str]:
    """An access key for a broker user in another (e.g. standalone) account."""
    return create_broker(_client("iam", as_account(account_id)), user)
