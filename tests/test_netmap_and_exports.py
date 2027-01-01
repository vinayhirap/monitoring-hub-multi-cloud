import json
from datetime import datetime

from app import export_reports
from app.netmap import lambda_links
from app.netmap.aws import build, parse_route
from app.netmap.model import exposure
from app.cloud_catalog import describe
from app import inventory_details
from app.netmap import azure_links

LONG_ID = ("/subscriptions/1b2c3d4e-1111-2222-3333-444455556666/resourceGroups/rg-production-central-india/providers/"
           "Microsoft.Network/networkSecurityGroups/nsg-application-tier-frontend-01")


def test_route_targets_and_exposure():
    igw = parse_route({"DestinationCidrBlock": "0.0.0.0/0", "GatewayId": "igw-1"})
    nat = parse_route({"DestinationCidrBlock": "0.0.0.0/0", "NatGatewayId": "nat-1"})
    local = parse_route({"DestinationCidrBlock": "10.0.0.0/16", "GatewayId": "local"})
    assert (igw["target_kind"], nat["target_kind"], local["target_kind"]) == ("igw", "natgw", "local")
    assert [exposure([igw, local]), exposure([nat, local]), exposure([local])] == ["public", "private", "isolated"]


def test_lambda_triggers_come_from_the_policy_and_uses_from_env_names():
    policy = json.dumps({"Statement": [{"Effect": "Allow", "Principal": {"Service": "apigateway.amazonaws.com"},
                                        "Condition": {"ArnLike": {"AWS:SourceArn": "arn:aws:execute-api:ap-south-1:1:abc123/*/GET/x"}}}]})
    ((_svc, arn),) = lambda_links.policy_source_arns(policy)
    assert lambda_links.source_candidates(arn, {"abc123": "orders-api"})[0] == "orders-api"
    known = {"jobs": "sqs", "orders": "dynamodb", "maindb": "rds", "web": "ec2"}
    env = {"Q": "https://sqs.ap-south-1.amazonaws.com/1/jobs", "T": "orders",
           "DB": "maindb.abc.ap-south-1.rds.amazonaws.com", "HOST": "web", "SECRET": "hunter2"}
    assert lambda_links.env_references(env, known) == ["jobs", "maindb", "orders"]


class _Client:
    def __init__(self, answers):
        self.answers = answers

    def can_paginate(self, _op):
        return False

    def __getattr__(self, op):
        def call(**_kw):
            if op in self.answers:
                return self.answers[op]
            raise PermissionError(op)
        return call


class _Session:
    def __init__(self, answers):
        self.answers = answers

    def client(self, service, **_kw):
        return _Client(self.answers.get(service, {}))


def test_aws_map_places_lambda_in_its_subnet_and_survives_denied_calls():
    session = _Session({"ec2": {
        "describe_vpcs": {"Vpcs": [{"VpcId": "vpc-1", "CidrBlock": "10.0.0.0/16"}]},
        "describe_subnets": {"Subnets": [{"VpcId": "vpc-1", "SubnetId": "s-1"}]},
        "describe_route_tables": {"RouteTables": [{"VpcId": "vpc-1", "RouteTableId": "rtb-1", "Associations": [{"Main": True}],
                                                   "Routes": [{"DestinationCidrBlock": "0.0.0.0/0", "NatGatewayId": "nat-1"}]}]},
    }, "lambda": {
        "list_functions": {"Functions": [{"FunctionArn": "arn:fn", "FunctionName": "fn", "VpcConfig": {"VpcId": "vpc-1", "SubnetIds": ["s-1"]}}]},
        "list_event_source_mappings": {"EventSourceMappings": [{"EventSourceArn": "arn:aws:sqs:r:1:jobs", "FunctionArn": "arn:fn"}]},
    }})
    m = build(session, "ap-south-1", {"jobs": ("sqs", "jobs")})
    subnet = m["vpcs"][0]["subnets"][0]
    assert (subnet["route_table_id"], subnet["exposure"]) == ("rtb-1", "private")
    assert {r["id"]: r["subnet_ids"] for r in m["resources"]} == {"arn:fn": ["s-1"], "jobs": []}
    assert m["links"] == [{"source": "jobs", "target": "arn:fn", "label": "event source"}]
    assert any(w.startswith("RDS") for w in m["warnings"])


def test_reports_keep_the_whole_resource_id_and_neutralise_formulas():
    row = {"account_name": "=cmd", "account_provider": "azure", "severity": "HIGH", "check_id": "azure_nsg_open_to_world",
           "resource_id": LONG_ID, "status": "open", "first_seen_at": datetime(2026, 12, 1), "last_seen_at": None, "description": "d"}
    text = export_reports.findings_csv([row])
    assert LONG_ID in text and "\r\n'=cmd," in text
    assert "Recommended action" in text
    assert export_reports.findings_pdf([row], scope_label="All accounts", filter_label="status open").startswith(b"%PDF")
    assert export_reports.inventory_pdf([], scope_label="All accounts", filter_label="All").startswith(b"%PDF")
    assert export_reports.tag_text('{"env": "prod", "lock_token": "x", "_replica_source": "y"}') == "env=prod"


def test_slow_network_read_answers_collecting_then_returns_the_map(monkeypatch):
    import threading
    from app.netmap import service
    release = threading.Event()

    def slow(_account, _known):
        release.wait(5)
        return {"vpcs": []}

    monkeypatch.setattr(service, "_collect", slow)
    account = {"id": 991}
    assert service.get_network_map(account, {}, wait=0.05) == {"status": "collecting"}
    release.set()
    assert service.get_network_map(account, {}, wait=5)["vpcs"] == []


def test_a_deleted_internet_gateway_does_not_make_a_subnet_public():
    dead = parse_route({"DestinationCidrBlock": "0.0.0.0/0", "GatewayId": "igw-1", "State": "blackhole"})
    assert exposure([dead]) == "isolated"


def test_resource_report_has_cloud_facts_only():
    row = {"account_id": 1, "account_name": "A", "account_ref": "111122223333", "provider": "aws", "resource_type": "logs",
           "resource_id": "/aws/lambda/x", "name": "/aws/lambda/x", "region": "ap-south-1", "instance_state": "unknown",
           "tags": '{"arn": "made-up-by-discovery"}'}
    plain = describe(row, None)
    assert (plain["status"], plain["service"], plain["kind"], plain["name"]) == ("Active", "Amazon CloudWatch", "Log group", "/aws/lambda/x")
    assert (plain["tagged"], plain["tags"]) == ("", "")          # tags not read yet: not reported as "No"
    full = describe(row, {"state": "Active", "config": "retention 30 days", "created": "2025-01-09",
                          "tags": {"Owner": "ops", "aws:cloudformation:stack-name": "s"}})
    assert (full["tagged"], full["owner"], full["tags"]) == ("Yes", "ops", "Owner=ops")
    text = export_reports.inventory_csv([full]).lower()
    assert "unknown" not in text and "alert" not in text and "environment" not in text


def test_details_collector_records_what_it_can_and_names_what_it_cannot():
    session = _Session({"logs": {"describe_log_groups": {"logGroups": [
        {"logGroupName": "/a", "creationTime": 1736380800000, "storedBytes": 2048, "arn": "arn:aws:logs:r:1:log-group:/a:*"}]}}})
    rows, failed = inventory_details.collect(session, "ap-south-1", "111122223333")
    assert rows[("logs", "/a")]["config"] == "never expires, 2.0 KB stored"
    assert rows[("logs", "/a")]["created"] == "2025-01-09"
    assert any(f.startswith("ec2:") for f in failed)


def test_azure_links_use_stored_ids_and_skip_ends_that_were_not_discovered():
    netmap = {"links": [{"source": "/S/lb", "target": "/S/VM1", "label": "routes to"},
                        {"source": "/S/pe", "target": "/S/missing", "label": "private link to"}],
              "storage_links": [("/S/VM1", "/S/Disk1")]}
    assert azure_links.edges(netmap, ["/s/lb", "/s/vm1", "/s/disk1", "/s/pe"]) == {
        "routes_to": [("/s/lb", "/s/vm1")], "attached_disk": [("/s/vm1", "/s/disk1")]}
