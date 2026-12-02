from unittest.mock import Mock

import pytest
import requests

import teams_graph


def response(payload, status=200):
    result = Mock()
    result.ok = status < 400
    result.status_code = status
    result.json.return_value = payload
    return result


def test_discovery_pages_and_keeps_channel_under_team(monkeypatch):
    responses = iter([
        response({"value": [{"id": "chat-1", "topic": "Planning"}],
                  "@odata.nextLink": "https://graph.microsoft.com/v1.0/me/chats?$skip=1"}),
        response({"value": []}),
        response({"value": [{"id": "team-1", "displayName": "Work"}]}),
        response({"value": [{"id": "channel-1", "displayName": "General"}]}),
    ])
    monkeypatch.setattr(teams_graph.requests, "get", lambda *a, **k: next(responses))
    sources, complete = teams_graph.discover("secret")
    assert complete
    assert sources[0]["source_key"] == "chat:chat-1"
    assert sources[1]["parent_title"] == "Work"
    assert sources[1]["title"] == "General"


def test_discovery_does_not_send_token_to_pagination_host(monkeypatch):
    get = Mock(return_value=response({"value": [], "@odata.nextLink": "https://evil.example/v1.0/me/chats"}))
    monkeypatch.setattr(teams_graph.requests, "get", get)
    with pytest.raises(teams_graph.TeamsGraphError, match="invalid_pagination"):
        list(teams_graph.pages("secret", "/v1.0/me/chats"))
    assert get.call_count == 1


def test_failed_page_fails_discovery_instead_of_returning_partial(monkeypatch):
    get = Mock(side_effect=[response({"value": [{"id": "chat-1"}]}), requests.Timeout()])
    monkeypatch.setattr(teams_graph.requests, "get", get)
    with pytest.raises(teams_graph.TeamsGraphError, match="graph_unreachable"):
        teams_graph.discover("secret")


def test_inaccessible_team_does_not_hide_other_sources(monkeypatch):
    responses = iter([
        response({"value": [{"id": "chat-1"}]}),
        response({"value": [{"id": "team-1"}, {"id": "team-2"}]}),
        response({}, 403),
        response({"value": [{"id": "channel-2", "displayName": "General"}]}),
    ])
    monkeypatch.setattr(teams_graph.requests, "get", lambda *a, **k: next(responses))
    sources, complete = teams_graph.discover("secret")
    assert not complete
    assert {source["kind"] for source in sources} == {"chat", "channel"}


def test_shared_channel_uses_host_team_and_deduplicates(monkeypatch):
    shared = {"id": "19:channel@thread", "displayName": "Shared",
              "@odata.id": "https://graph.microsoft.com/v1.0/tenants/tenant/teams/host/channels/19:channel@thread"}
    responses = iter([
        response({"value": []}),
        response({"value": [{"id": "team-1"}, {"id": "team-2"}]}),
        response({"value": [shared]}),
        response({"value": [shared]}),
    ])
    monkeypatch.setattr(teams_graph.requests, "get", lambda *a, **k: next(responses))
    sources, complete = teams_graph.discover("secret")
    assert complete and len(sources) == 1
    assert sources[0]["source_metadata"]["team_id"] == "host"


def test_rate_limit_exposes_retry_delay(monkeypatch):
    limited = response({}, 429)
    limited.headers = {"Retry-After": "900"}
    monkeypatch.setattr(teams_graph.requests, "get", lambda *a, **k: limited)
    with pytest.raises(teams_graph.TeamsRateLimited) as error:
        list(teams_graph.pages("secret", "/v1.0/me/chats"))
    assert error.value.retry_after == 900


def test_discovery_retains_identifiable_chat_members(monkeypatch):
    responses = iter([
        response({"value": [{"id": "chat-1", "members": [
            {"@odata.type": "#microsoft.graph.aadUserConversationMember", "id": "opaque-membership",
             "userId": "member-1", "tenantId": "tenant-1", "displayName": "Colleague"},
            {"@odata.type": "#microsoft.graph.anonymousGuestConversationMember", "id": "guest",
             "displayName": "Guest"},
        ]}]}),
        response({"value": []}),
    ])
    monkeypatch.setattr(teams_graph.requests, "get", lambda *a, **k: next(responses))
    sources, _ = teams_graph.discover("secret")
    assert sources[0]["people"] == [{"user_id": "member-1", "tenant_id": "tenant-1", "display_name": "Colleague"}]
