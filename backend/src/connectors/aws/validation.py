"""Validation of connection credentials, shared by create / verify / rotate.

Steps (see the contract, `POST /connections`):
1. sts:GetCallerIdentity with the broker key -> the caller's (management) account id
2. AssumeRole into arn:aws:iam::<that account>:role/<read_role_name> with SourceIdentity
3. aws_org only: organizations:DescribeOrganization with the assumed role
"""

from src.common.errors import ValidationFailed
from src.connectors.aws import sessions
from src.connectors.aws.credentials import AwsKeys


def validate_credentials(
    keys: AwsKeys,
    *,
    connection_type: str,
    read_role_name: str,
    region: str,
    source_identity: str,
    expected_account_id: str | None = None,
) -> str:
    """Return the management account id, or raise ValidationFailed with the contract's code."""
    broker = sessions.broker_session(keys, region)
    try:
        account_id = sessions.caller_identity(broker)["account"]
    except sessions.AwsCallError as exc:
        raise ValidationFailed(
            f"The credentials were rejected by AWS: {exc.message}",
            code="credentials_invalid",
            details={"aws_error_code": exc.code},
        ) from exc

    if expected_account_id is not None and account_id != expected_account_id:
        raise ValidationFailed(
            f"The key belongs to account {account_id}, "
            f"but this connection is for {expected_account_id}",
            code="account_mismatch",
            details={"expected_account_id": expected_account_id,
                     "actual_account_id": account_id},
        )

    arn = sessions.role_arn(account_id, read_role_name)
    try:
        assumed, _ = sessions.assume_role_session(broker, arn, source_identity, region)
    except sessions.AwsCallError as exc:
        raise ValidationFailed(
            f"Could not assume {arn}: {exc.message}",
            code="assume_role_failed",
            details={"role_arn": arn, "aws_error_code": exc.code},
        ) from exc

    if connection_type == "aws_org":
        try:
            sessions.client(assumed, "organizations").describe_organization()
        except sessions.AWS_ERRORS as exc:
            err = sessions.aws_error(exc)
            raise ValidationFailed(
                f"Account {account_id} is not the management account of an AWS Organization "
                f"(or the read role can't describe it): {err.message}",
                code="not_an_organization",
                details={"aws_error_code": err.code, "account_id": account_id},
            ) from exc
    return account_id
