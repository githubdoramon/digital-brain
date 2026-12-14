import hmac
import json
import os
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient

import db
import messaging_archive as archive
import messaging_sources
import slack_api
import slack_connection
import slack_events
import slack_sync
from graph_request_context import as_viewer
from messaging_links import source_link, trusted_url
from messaging_normalization import Provider
from routes.slack import router

TEAM = "TTEST1"
APP = "ATEST1"
CHANNEL = "CTEST1"
SECRET = "synthetic-webhook-secret"


@pytest.fixture
def settings(monkeypatch):
    for name, value in {
        "APP_ID": APP,
        "WORKSPACE_ID": TEAM,
        "CLIENT_ID": "123.456",
        "CLIENT_SECRET": "synthetic-client-secret",
        "SIGNING_SECRET": SECRET,
        "REDIRECT_URI": "https://example.test/api/slack/callback",
        "TOKEN_ENCRYPTION_KEY": Fernet.generate_key().decode(),
    }.items():
        monkeypatch.setenv(f"SLACK_{name}", value)
    return slack_connection.config()


def signed(payload, now=None):
    raw = json.dumps(payload, separators=(",", ":")).encode()
    timestamp = str(int(datetime.now(timezone.utc).timestamp()) if now is None else now)
    mac = hmac.new(SECRET.encode(), b"v0:" + timestamp.encode() + b":" + raw, sha256)
    return raw, {
        "x-slack-signature": f"v0={mac.hexdigest()}",
        "x-slack-request-timestamp": timestamp,
    }


def test_slack_challenge_authenticates_the_raw_body(settings):
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    raw, headers = signed({"type": "url_verification", "challenge": "synthetic"})
    url = "/messaging/slack/events"
    response = client.post(url, content=raw, headers=headers)
    assert response.status_code == 200 and response.json() == {"challenge": "synthetic"}
    assert client.post(url, content=raw + b" ", headers=headers).status_code == 401
    expired = int(datetime.now(timezone.utc).timestamp()) - 301
    raw, headers = signed({"type": "url_verification", "challenge": "old"}, expired)
    assert client.post(url, content=raw, headers=headers).status_code == 401


@pytest.mark.parametrize(
    ("flags", "kind", "subtype"),
    [
        ({"is_member": True}, "channel", "public"),
        ({"is_member": True, "is_private": True}, "channel", "private"),
        ({"is_im": True, "user": "UPEER1"}, "direct", "oneOnOne"),
        ({"is_mpim": True}, "group", "group"),
    ],
)
def test_supported_conversation_types(flags, kind, subtype):
    source = slack_api.source(TEAM, {"id": CHANNEL, **flags}, lambda user: user)
    assert source["source_metadata"]["archive_kind"] == kind
    assert source["source_metadata"]["chat_type"] == subtype


def test_private_workspace_scope_and_exact_thread_permalink():
    assert slack_api.source(TEAM, {"id": CHANNEL}, lambda _: "") is None
    assert (
        slack_api.source(
            TEAM, {"id": CHANNEL, "is_member": True, "is_ext_shared": True}, lambda _: ""
        )
        is None
    )
    source = slack_api.source(TEAM, {"id": CHANNEL, "is_member": True}, lambda _: "")
    reply = {
        "ts": "1761234567.000021",
        "thread_ts": "1761234567.000001",
        "user": "UPEER1",
        "text": "Hi &amp; welcome",
        "files": [{"name": "sample.pdf", "mimetype": "application/pdf", "url_private": "private"}],
    }
    record = slack_api.projection(
        TEAM, "USELF1", source, reply, origin="history", host="pilot-team.slack.com"
    )
    assert record["id"] == "1761234567.000021"
    assert record["sent_at"].endswith(".000021+00:00")
    assert record["body"] == "Hi & welcome"
    assert record["attachments"] == [
        {"filename": "sample.pdf", "type": "application/pdf", "size": 0}
    ]
    link = source_link(
        "slack",
        record["chat"],
        record["id"],
        source_username=record["source_username"],
        thread_parent=record["thread_parent"],
    )
    assert (
        link["url"]
        == "https://pilot-team.slack.com/archives/CTEST1/p1761234567000021?thread_ts=1761234567.000001&cid=CTEST1"
    )
    assert trusted_url(link["url"])
    assert not trusted_url(link["url"].replace(".slack.com", ".slack.com.example"))
    assert slack_sync._roots([reply], datetime.now(timezone.utc), older=True) == set()


def test_oauth_grant_checks_workspace_before_storing(settings, monkeypatch):
    def wrong_workspace(_method, **_kwargs):
        return {
            "app_id": APP,
            "team": {"id": "TOTHER"},
            "authed_user": {
                "id": "USELF1",
                "token_type": "user",
                "access_token": "synthetic",
                "scope": ",".join(slack_api.USER_SCOPES),
            },
        }

    monkeypatch.setattr(slack_connection, "request", wrong_workspace)
    with pytest.raises(ValueError, match="unexpected_slack_grant"):
        slack_connection.connect("pilot@example.com", "synthetic-code")


@pytest.mark.skipif(
    os.getenv("SLACK_GRAPH_TEST") != "1", reason="requires the disposable full graph database"
)
def test_graph_sync_replays_and_keeps_selections_and_owners_isolated(settings, monkeypatch):
    assert db.GRAPH_TASK_SCHEMA == "brain_graph"
    assert os.getenv("POSTGRES_HOST") == "127.0.0.1"
    owners = [f"slack-{uuid4().hex}@example.test" for _ in range(2)]
    users = ["USELF1", "UOTHER1"]
    monkeypatch.setattr(slack_connection, "allowed_owners", lambda: owners)

    def fake_grant(method, **kwargs):
        if method == "oauth.v2.access":
            return {
                "app_id": APP,
                "team": {"id": TEAM},
                "authed_user": {
                    "id": kwargs["data"]["code"],
                    "token_type": "user",
                    "access_token": kwargs["data"]["code"],
                    "scope": ",".join(slack_api.USER_SCOPES),
                },
            }
        assert method == "auth.test"
        return {
            "team_id": TEAM,
            "user_id": kwargs["token"],
            "team": "Pilot",
            "url": "https://pilot.slack.com/",
        }

    monkeypatch.setattr(slack_connection, "request", fake_grant)
    source = slack_api.source(TEAM, {"id": CHANNEL, "is_member": True}, lambda _: "")
    accounts = []
    for owner, user in zip(owners, users, strict=True):
        with as_viewer(owner):
            slack_connection.connect(owner, user)
            account = archive.account(owner, Provider.SLACK)
            assert account["state"] == "connected"
            with db.get_conn() as conn:
                assert (
                    conn.execute("SELECT COUNT(*) AS total FROM slack_connections").fetchone()[
                        "total"
                    ]
                    == 1
                )
        messaging_sources.replace_discovery(
            owner, account["account_id"], [source], generation=account["generation"]
        )
        selected = messaging_sources.list_sources(owner, account["account_id"])[0]
        assert not selected["selected"]
        accounts.append(account)

    first, second = accounts
    for owner, account in zip(owners, accounts, strict=True):
        with as_viewer(owner):
            messaging_sources.set_selected(
                owner,
                account["account_id"],
                source["source_key"],
                True,
                generation=account["generation"],
            )
    ts = slack_api.boundary(datetime.now(timezone.utc))
    parent = slack_api.boundary(datetime.now(timezone.utc) - timedelta(days=220))
    payload = {
        "type": "event_callback",
        "api_app_id": APP,
        "team_id": TEAM,
        "event_id": "Ev" + uuid4().hex.upper(),
        "authorizations": [{"team_id": TEAM, "user_id": users[0], "is_bot": False}],
        "event": {
            "type": "message",
            "channel": CHANNEL,
            "user": "UPEER1",
            "ts": ts,
            "thread_ts": parent,
            "text": "Slack synthetic reply",
        },
    }
    slack_events.capture(payload, settings)
    slack_events.capture(payload, settings)
    with db.get_conn() as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS total FROM slack_event_inbox WHERE event_id=%s",
                (payload["event_id"],),
            ).fetchone()["total"]
            == 1
        )
    slack_sync._drain_events()
    archive.drain_once()
    first_items = archive.search(owners[0], "synthetic", provider=Provider.SLACK)
    assert len(first_items) == 1 and first_items[0]["reply_id"] == parent
    assert first_items[0]["source_link"]["target"] == "message"
    assert archive.search(owners[1], "synthetic", provider=Provider.SLACK) == []
    context = archive.message_context(owners[0], first_items[0]["message_id"], Provider.SLACK)
    assert context["messages"][0]["body"] == "Slack synthetic reply"
    with db.get_conn() as conn:
        evidence = conn.execute(
            """SELECT historical,payload FROM intelligence_sources
               WHERE owner_email=%s AND entity_id=%s AND payload->>'text'<>''""",
            (owners[0], first_items[0]["message_id"]),
        ).fetchone()
        assert not evidence["historical"] and not evidence["payload"]["excluded"]

    # The other owner can fetch the same provider message with their own grant.
    record = slack_api.projection(
        TEAM, users[1], source, payload["event"], origin="live", host="pilot.slack.com"
    )
    assert (
        archive.stage_records(
            second["account_id"], second["generation"], [record], selection_version=1
        )
        == 1
    )
    archive.drain_once()
    second_items = archive.search(owners[1], "synthetic", provider=Provider.SLACK)
    assert len(second_items) == 1 and second_items[0]["message_id"] != first_items[0]["message_id"]

    payload["event_id"] = "Ev" + uuid4().hex.upper()
    payload["event"] = {
        "type": "message",
        "subtype": "message_deleted",
        "channel": CHANNEL,
        "deleted_ts": ts,
        "event_ts": slack_api.boundary(datetime.now(timezone.utc) + timedelta(seconds=1)),
    }
    slack_events.capture(payload, settings)
    slack_sync._drain_events()
    archive.drain_once()
    with db.get_conn() as conn:
        assert (
            conn.execute(
                "SELECT deleted FROM messaging_messages WHERE account_id=%s AND external_id=%s",
                (first["account_id"], ts),
            ).fetchone()["deleted"]
            is True
        )
    assert archive.search(owners[1], "synthetic", provider=Provider.SLACK) != []
    with as_viewer(owners[1]), db.get_conn() as conn:
        receipt = conn.execute(
            """SELECT graph_explicit_erase(node_id) AS receipt FROM graph_node_origins
               WHERE relation='messaging_messages' AND row_key=jsonb_build_array(%s::text)""",
            (second_items[0]["message_id"],),
        ).fetchone()["receipt"]
        assert receipt["status"] in ("erased", "held_for_review")
        conn.commit()
    replay = {**record, "thread_parent": "", "reply_id": None}
    archive.stage_records(second["account_id"], second["generation"], [replay], selection_version=1)
    archive.drain_once()
    assert archive.search(owners[1], "synthetic", provider=Provider.SLACK) == []

    payload["event_id"] = "Ev" + uuid4().hex.upper()
    payload["event"] = {
        "type": "message",
        "channel": CHANNEL,
        "user": "UPEER1",
        "ts": slack_api.boundary(datetime.now(timezone.utc)),
        "text": "Stale Slack event",
    }
    slack_events.capture(payload, settings)
    messaging_sources.set_selected(owners[0], first["account_id"], source["source_key"], False)
    slack_sync._drain_events()
    archive.drain_once()
    assert archive.search(owners[0], "stale", provider=Provider.SLACK) == []
    with as_viewer(owners[0]):
        slack_connection.disconnect(owners[0])
        assert not archive.account(owners[0], Provider.SLACK)["enabled"]


@pytest.mark.skipif(
    os.getenv("SLACK_GRAPH_TEST") != "1", reason="requires the disposable full graph database"
)
def test_backfill_checkpoints_old_thread_replies_after_staging(settings, monkeypatch):
    assert db.GRAPH_TASK_SCHEMA == "brain_graph"
    assert os.getenv("POSTGRES_HOST") == "127.0.0.1"
    owner = f"slack-{uuid4().hex}@example.test"
    monkeypatch.setattr(
        slack_connection,
        "request",
        lambda method, **kwargs: (
            {
                "app_id": APP,
                "team": {"id": TEAM},
                "authed_user": {
                    "id": "USELF1",
                    "token_type": "user",
                    "access_token": "synthetic",
                    "scope": ",".join(slack_api.USER_SCOPES),
                },
            }
            if method == "oauth.v2.access"
            else {
                "team_id": TEAM,
                "user_id": "USELF1",
                "team": "Pilot",
                "url": "https://pilot.slack.com/",
            }
        ),
    )
    with as_viewer(owner):
        slack_connection.connect(owner, "synthetic-code")
        account = archive.account(owner, Provider.SLACK)
    account.update(workspace_id=TEAM, workspace_host="pilot.slack.com", slack_user_id="USELF1")
    source = slack_api.source(TEAM, {"id": CHANNEL, "is_member": True}, lambda _: "")
    messaging_sources.replace_discovery(
        owner, account["account_id"], [source], generation=account["generation"]
    )
    messaging_sources.set_selected(owner, account["account_id"], source["source_key"], True)
    slack_sync._sync_state(account)
    now = datetime.now(timezone.utc)
    root = slack_api.boundary(now - timedelta(days=220))
    first = slack_api.boundary(now - timedelta(days=2))
    second = slack_api.boundary(now - timedelta(days=1))

    class Client:
        def label(self, _user):
            return "Participant"

        def call(self, method, **params):
            if method == "conversations.history":
                return (
                    {"messages": []}
                    if params["oldest"]
                    else {
                        "messages": [
                            {
                                "ts": root,
                                "user": "UPEER1",
                                "text": "Outside the window",
                                "reply_count": 2,
                                "latest_reply": second,
                            },
                        ]
                    }
                )
            assert method == "conversations.replies"
            replies = [
                {
                    "ts": first,
                    "user": "UPEER1",
                    "thread_ts": root,
                    "text": "First old-thread reply",
                },
                {
                    "ts": second,
                    "user": "UPEER1",
                    "thread_ts": root,
                    "text": "Second old-thread reply",
                },
            ]
            if params["oldest"] == first:
                return {"messages": replies[1:]}
            return {"messages": replies[:1], "has_more": True}

    client = Client()
    client.account = account
    slack_sync.scan_history(client, slack_sync._next_job(account), now)
    slack_sync.scan_history(client, slack_sync._next_job(account), now)
    slack_sync.scan_thread(client, slack_sync._next_job(account, thread=True), now)
    continued = slack_sync._next_job(account, thread=True)
    assert continued["after_ts"] == first and continued["latest_seen"] is None
    slack_sync.scan_thread(client, continued, now)
    assert slack_sync._next_job(account, thread=True) is None
    archive.drain_once()
    results = archive.search(owner, provider=Provider.SLACK)
    assert {row["body"] for row in results} == {"First old-thread reply", "Second old-thread reply"}
    with db.get_conn() as conn:
        rows = conn.execute(
            """SELECT historical,payload FROM intelligence_sources
            WHERE owner_email=%s AND kind='message' AND payload->>'text'<>''""",
            (owner,),
        ).fetchall()
    assert len(rows) == 2 and all(
        row["historical"] and not row["payload"]["excluded"] for row in rows
    )
