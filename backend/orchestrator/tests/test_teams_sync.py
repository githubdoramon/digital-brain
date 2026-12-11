from datetime import datetime, timedelta, timezone

from teams_sync import projection


def test_teams_projection_tracks_edits_deletes_and_reply_context():
    now = datetime.now(timezone.utc)
    source = {"kind": "channel", "archive_chat": "channel@teams.channel", "title": "General"}
    item = {"id": "message-1", "messageType": "message", "createdDateTime": now.isoformat(),
            "lastEditedDateTime": (now + timedelta(seconds=1)).isoformat(),
            "from": {"user": {"id": "person", "displayName": "Person"}},
            "body": {"contentType": "html", "content": "<p>Hello<br>there</p>"}}
    edit = projection(item, source, "tenant", "self", now - timedelta(days=1), "root")
    assert edit["kind"] == "edit"
    assert edit["body"] == "Hello\nthere"
    assert edit["reply_id"] == "root"
    deleted = projection({**item, "deletedDateTime": (now + timedelta(seconds=2)).isoformat()},
                         source, "tenant", "self", now - timedelta(days=1))
    assert deleted["kind"] == "revoke"


def test_old_and_non_user_events_are_not_imported():
    now = datetime.now(timezone.utc)
    source = {"kind": "chat", "archive_chat": "chat@teams.chat", "title": "Chat"}
    item = {"id": "1", "createdDateTime": (now - timedelta(days=200)).isoformat(),
            "from": {"user": {"id": "person"}}, "body": {"content": "Old"}}
    assert projection(item, source, "tenant", "self", now - timedelta(days=180)) is None
    assert projection({**item, "messageType": "systemEventMessage"}, source, "tenant", "self", now - timedelta(days=365)) is None


def test_image_only_message_is_retained_for_hosted_media_discovery():
    now = datetime.now(timezone.utc)
    source = {"kind": "chat", "archive_chat": "chat@teams.chat", "title": "Chat"}
    item = {"id": "1", "createdDateTime": now.isoformat(), "from": {"user": {"id": "person"}},
            "body": {"contentType": "html", "content": '<img src="../hostedContents/id/$value">'}}
    result = projection(item, source, "tenant", "self", now - timedelta(days=1))
    assert result is not None and result["body"] == ""


def test_audio_only_message_is_retained_for_hosted_media_discovery():
    now = datetime.now(timezone.utc)
    source = {"kind": "chat", "archive_chat": "chat@teams.chat", "title": "Chat"}
    item = {"id": "1", "createdDateTime": now.isoformat(), "from": {"user": {"id": "person"}},
            "body": {"contentType": "html", "content": '<audio><source src="../hostedContents/id/$value"></audio>'}}
    result = projection(item, source, "tenant", "self", now - timedelta(days=1))
    assert result is not None and result["body"] == ""
