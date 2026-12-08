from __future__ import annotations

from .conftest import TOKEN, auth


def test_health_is_open(client):
    response = client.get("/v1/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": "0.1.0"}


def test_gateway_status_requires_auth(client):
    assert client.get("/v1/gateway/status").status_code == 401


def test_gateway_status_with_auth(client):
    response = client.get("/v1/gateway/status", headers=auth())
    assert response.status_code == 200
    body = response.json()
    assert body["gateway_state"] == "available"
    assert body["armed"] is True
    assert body["phone"]["name"] == "zte_a31"


def test_bad_token_rejected(client):
    assert client.get("/v1/calls", headers=auth("wrong")).status_code == 401


def test_token_via_query_param(client):
    response = client.get("/v1/gateway/status", params={"token": TOKEN})
    assert response.status_code == 200


def test_ami_action_payload_multi_variable():
    from app.adapters.asterisk_ami import build_action_payload

    payload = build_action_payload(
        "Originate",
        7,
        {"Channel": "Mobile/zte_a31/+251911000000", "Variable": ["CALL_ID=call_1", "FOO=bar"]},
    ).decode()
    lines = payload.split("\r\n")
    assert "Action: Originate" in lines
    assert "ActionID: 7" in lines
    var_lines = [line for line in lines if line.startswith("Variable: ")]
    assert var_lines == ["Variable: CALL_ID=call_1", "Variable: FOO=bar"]
    assert payload.endswith("\r\n\r\n")
