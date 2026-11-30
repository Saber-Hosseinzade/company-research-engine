"""Synth test for the AgentCore stack (AgentCore spec R12-R15, R17): no AWS calls, no Docker build."""

import json
from pathlib import Path
from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template
from research_stack import ResearchStack


@pytest.fixture(scope="module")
def template() -> dict[str, Any]:
    app = cdk.App()
    stack = ResearchStack(
        app,
        "Test",
        owner="test-owner",
        model_id="anthropic/claude-haiku-5.5",
        embedding_model_id="amazon/titan-embed-text-v2",
        env=cdk.Environment(account="111111111111", region="eu-central-1"),
    )
    result: dict[str, Any] = Template.from_stack(stack).to_json()
    return result


def resources(template: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [r for r in template["Resources"].values() if r["Type"] == kind]


def only(template: dict[str, Any], kind: str) -> dict[str, Any]:
    (found,) = resources(template, kind)
    return found


def statements(template: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for policy in resources(template, "AWS::IAM::Policy"):
        out.extend(policy["Properties"]["PolicyDocument"]["Statement"])
    return out


def as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value]


def test_no_nat_or_internet_gateway_and_isolated_subnets(template: dict[str, Any]) -> None:
    assert resources(template, "AWS::EC2::NatGateway") == []
    assert resources(template, "AWS::EC2::InternetGateway") == []
    subnets = resources(template, "AWS::EC2::Subnet")
    assert len(subnets) == 2
    assert all(not s["Properties"].get("MapPublicIpOnLaunch") for s in subnets)


def test_aurora_scales_to_zero_with_data_api_and_no_public_endpoint(template: dict[str, Any]) -> None:
    cluster = only(template, "AWS::RDS::DBCluster")
    props = cluster["Properties"]
    assert props["Engine"] == "aurora-postgresql"
    assert props["EngineVersion"] == "18.6"
    assert props["ServerlessV2ScalingConfiguration"] == {
        "MinCapacity": 0,
        "MaxCapacity": 2,
        "SecondsUntilAutoPause": 300,
    }
    assert props["EnableHttpEndpoint"] is True
    assert props["StorageEncrypted"] is True
    assert cluster["DeletionPolicy"] == "Delete"  # no final snapshot (R17)
    instance = only(template, "AWS::RDS::DBInstance")
    assert instance["Properties"]["DBInstanceClass"] == "db.serverless"
    assert instance["Properties"].get("PubliclyAccessible") is not True
    for group in resources(template, "AWS::EC2::SecurityGroup"):
        assert "SecurityGroupIngress" not in group["Properties"]
    assert resources(template, "AWS::EC2::SecurityGroupIngress") == []


def test_runtime_is_v2_public_http_iam_with_short_idle(template: dict[str, Any]) -> None:
    props = only(template, "AWS::BedrockAgentCore::Runtime")["Properties"]
    assert props["PlatformVersion"] == "V2"
    assert props["NetworkConfiguration"] == {"NetworkMode": "PUBLIC"}
    assert props["ProtocolConfiguration"] == "HTTP"
    assert "AuthorizerConfiguration" not in props  # none means IAM (SigV4) only (R15)
    assert props["LifecycleConfiguration"]["IdleRuntimeSessionTimeout"] == 300
    assert set(props["EnvironmentVariables"]) == {
        "APP_SECRET_ID",
        "DB_CLUSTER_ARN",
        "DB_SECRET_ARN",
        "DB_NAME",
        "MODEL_PROVIDER",
        "MODEL_ID",
        "EMBEDDING_MODEL_ID",
        "MEMORY_ID",  # V1 chat spec R9
    }
    assert props["EnvironmentVariables"]["MODEL_PROVIDER"] == "openrouter"


def test_no_resource_policy_endpoint_or_public_url(template: dict[str, Any]) -> None:
    kinds = {r["Type"] for r in template["Resources"].values()}
    assert not {k for k in kinds if "ResourcePolicy" in k or "Endpoint" in k or k.startswith("AWS::Lambda")}


def test_role_has_only_scoped_statements(template: dict[str, Any]) -> None:
    found = statements(template)
    for statement in found:
        actions, targets = as_list(statement["Action"]), as_list(statement["Resource"])
        assert not ("*" in actions and "*" in targets), statement  # S4
        assert all(not a.endswith(":*") for a in actions), statement
    by_action = {a: s for s in found for a in as_list(s["Action"])}
    assert len(as_list(by_action["secretsmanager:GetSecretValue"]["Resource"])) == 2  # app + cluster
    rds_actions = {a for a in by_action if a.startswith("rds-data:")}
    assert rds_actions == {"rds-data:ExecuteStatement", "rds-data:BatchExecuteStatement"}
    assert "ecr:BatchGetImage" in by_action
    assert {a.split(":")[0] for a in by_action} <= {
        "secretsmanager",
        "rds-data",
        "ecr",
        "logs",
        "xray",
        "cloudwatch",
        "bedrock-agentcore",
    }


def test_trust_is_agentcore_in_this_account(template: dict[str, Any]) -> None:
    role = only(template, "AWS::IAM::Role")["Properties"]["AssumeRolePolicyDocument"]["Statement"][0]
    assert role["Principal"] == {"Service": "bedrock-agentcore.amazonaws.com"}
    assert role["Condition"]["StringEquals"] == {"aws:SourceAccount": "111111111111"}


def test_secret_has_no_real_value_in_the_template(template: dict[str, Any]) -> None:
    secret = [
        s
        for s in resources(template, "AWS::SecretsManager::Secret")
        if s["Properties"].get("Name") == "company-research-engine/app"
    ]
    assert len(secret) == 1
    assert "SecretString" not in secret[0]["Properties"]
    assert "OPENROUTER" not in json.dumps(secret[0]["Properties"]["GenerateSecretString"])


def test_stack_leaves_the_runtime_log_group_to_agentcore(template: dict[str, Any]) -> None:
    # AgentCore creates `<runtime id>-DEFAULT` while the runtime is still creating, before the stack could;
    # a stack-owned group with that name fails with AlreadyExists (first deploy, 2026-11-29).
    assert resources(template, "AWS::Logs::LogGroup") == []


def test_make_keeps_runtime_logs_30_days_and_removes_them() -> None:
    makefile = (Path(__file__).resolve().parents[1] / "Makefile").read_text()
    deploy = makefile.split("\ndeploy:", 1)[1].split("\n\n", 1)[0]
    assert "$(MAKE) --no-print-directory log-retention" in deploy
    assert 'put-retention-policy --log-group-name "$(LOG_GROUP)" --retention-in-days 30' in makefile
    assert 'delete-log-group --log-group-name "$(LOG_GROUP)"' in makefile
    assert "LOG_GROUP = /aws/bedrock-agentcore/runtimes/" in makefile


def test_every_taggable_resource_has_owner_and_project(template: dict[str, Any]) -> None:
    checked = 0
    for resource in template["Resources"].values():
        tags = resource["Properties"].get("Tags")
        if tags is None:
            continue
        pairs = tags if isinstance(tags, dict) else {t["Key"]: t["Value"] for t in tags}
        assert pairs.get("owner") == "test-owner", resource["Type"]
        assert pairs.get("project") == "company-research-engine", resource["Type"]
        checked += 1
    assert checked >= 8


# Portfolio app caller (portfolio caller spec R1-R4): a Vercel OIDC provider and an invoke-only role.
TEAM, PROJECT = "test-team", "test-app"
ISSUER = f"oidc.vercel.com/{TEAM}"


def synth(**caller: str) -> dict[str, Any]:
    app = cdk.App()
    stack = ResearchStack(
        app,
        "Test",
        owner="test-owner",
        model_id="anthropic/claude-haiku-5.5",
        embedding_model_id="amazon/titan-embed-text-v2",
        env=cdk.Environment(account="111111111111", region="eu-central-1"),
        **caller,
    )
    result: dict[str, Any] = Template.from_stack(stack).to_json()
    return result


@pytest.fixture(scope="module")
def with_caller() -> dict[str, Any]:
    return synth(vercel_team=TEAM, vercel_project=PROJECT)


def caller_role(template: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    (found,) = [
        (k, r)
        for k, r in template["Resources"].items()
        if r["Type"] == "AWS::IAM::Role"
        and "Federated" in json.dumps(r["Properties"]["AssumeRolePolicyDocument"])
    ]
    return found


def test_without_vercel_names_there_is_no_provider_or_caller_role(template: dict[str, Any]) -> None:
    assert resources(template, "AWS::IAM::OIDCProvider") == []
    assert len(resources(template, "AWS::IAM::Role")) == 1
    assert "CallerRoleArn" not in template.get("Outputs", {})


def test_one_native_vercel_provider_with_team_issuer_and_audience(with_caller: dict[str, Any]) -> None:
    props = only(with_caller, "AWS::IAM::OIDCProvider")["Properties"]
    assert props["Url"] == f"https://{ISSUER}"
    assert props["ClientIdList"] == [f"https://vercel.com/{TEAM}"]
    kinds = {r["Type"] for r in with_caller["Resources"].values()}
    assert not {k for k in kinds if k.startswith(("AWS::Lambda", "Custom::"))}  # no custom-resource Lambda


def test_caller_trusts_only_production_and_preview_of_one_project(with_caller: dict[str, Any]) -> None:
    _, role = caller_role(with_caller)
    (statement,) = role["Properties"]["AssumeRolePolicyDocument"]["Statement"]
    assert statement["Action"] == "sts:AssumeRoleWithWebIdentity"
    assert set(statement["Condition"]) == {"StringEquals"}
    assert statement["Condition"]["StringEquals"] == {
        f"{ISSUER}:aud": f"https://vercel.com/{TEAM}",
        f"{ISSUER}:sub": [
            f"owner:{TEAM}:project:{PROJECT}:environment:production",
            f"owner:{TEAM}:project:{PROJECT}:environment:preview",
        ],
    }
    assert "*" not in json.dumps(statement["Condition"])
    assert role["Properties"]["MaxSessionDuration"] == 3600


def test_caller_may_only_invoke_this_runtime(with_caller: dict[str, Any]) -> None:
    key, _ = caller_role(with_caller)
    policies = [
        p for p in resources(with_caller, "AWS::IAM::Policy") if {"Ref": key} in p["Properties"]["Roles"]
    ]
    found = [s for p in policies for s in p["Properties"]["PolicyDocument"]["Statement"]]
    assert len(found) == 1
    assert found[0]["Action"] == "bedrock-agentcore:InvokeAgentRuntime"
    runtime = next(
        k for k, r in with_caller["Resources"].items() if r["Type"] == "AWS::BedrockAgentCore::Runtime"
    )
    targets = json.dumps(found[0]["Resource"])
    assert len(found[0]["Resource"]) == 2
    assert targets.count(runtime) == 2 and "/runtime-endpoint/*" in targets
    assert '"*"' not in targets


def test_caller_role_arn_is_an_output(with_caller: dict[str, Any]) -> None:
    key, _ = caller_role(with_caller)
    assert with_caller["Outputs"]["CallerRoleArn"]["Value"] == {"Fn::GetAtt": [key, "Arn"]}


def test_runtime_stays_iam_only_with_a_caller(with_caller: dict[str, Any]) -> None:
    assert "AuthorizerConfiguration" not in only(with_caller, "AWS::BedrockAgentCore::Runtime")["Properties"]


def test_half_the_vercel_names_is_an_error() -> None:
    with pytest.raises(ValueError):
        synth(vercel_team=TEAM)


# --- V1 chat memory (V1 chat spec R9, R12) ---


def test_one_chat_memory_with_30_day_expiry_no_strategies_and_no_role(template: dict[str, Any]) -> None:
    props = only(template, "AWS::BedrockAgentCore::Memory")["Properties"]
    assert props["EventExpiryDuration"] == 30
    assert props["Name"] == "company_research_chat"
    assert "MemoryStrategies" not in props  # no long-term strategies: no model calls
    assert "MemoryExecutionRoleArn" not in props
    assert len(resources(template, "AWS::IAM::Role")) == 1  # still only the runtime role


def test_runtime_gets_the_memory_id_and_the_stack_outputs_it(template: dict[str, Any]) -> None:
    memory = next(k for k, r in template["Resources"].items() if r["Type"] == "AWS::BedrockAgentCore::Memory")
    env = only(template, "AWS::BedrockAgentCore::Runtime")["Properties"]["EnvironmentVariables"]
    assert env["MEMORY_ID"] == {"Fn::GetAtt": [memory, "MemoryId"]}
    assert template["Outputs"]["MemoryId"]["Value"] == {"Fn::GetAtt": [memory, "MemoryId"]}


def test_runtime_role_may_only_create_and_list_events_as_the_chat_actor(template: dict[str, Any]) -> None:
    memory = next(k for k, r in template["Resources"].items() if r["Type"] == "AWS::BedrockAgentCore::Memory")
    found = [
        s
        for s in statements(template)
        if any(a.startswith("bedrock-agentcore:") and "Event" in a for a in as_list(s["Action"]))
    ]
    assert len(found) == 1
    (statement,) = found
    assert sorted(as_list(statement["Action"])) == [
        "bedrock-agentcore:CreateEvent",
        "bedrock-agentcore:ListEvents",
    ]
    assert statement["Resource"] == {"Fn::GetAtt": [memory, "MemoryArn"]}
    assert statement["Condition"] == {"StringEquals": {"bedrock-agentcore:actorId": "chat"}}
