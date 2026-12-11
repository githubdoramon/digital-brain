from datetime import datetime, timezone

import pytest

import teams_media


def test_channel_reply_uses_parent_and_escapes_identifiers():
    job = {"source_kind": "channel", "source_metadata": {"team_id": "team/a", "channel_id": "chan"},
           "thread_parent": "root", "external_message_id": "reply"}
    assert teams_media.message_path(job) == "/v1.0/teams/team%2Fa/channels/chan/messages/root/replies/reply"


def test_file_redirect_cannot_send_token_to_external_host(monkeypatch):
    calls = []
    class Response:
        status_code = 302
        def __init__(self):
            self.headers = {"Location": "https://attacker.invalid/download"}
        def __enter__(self): return self
        def __exit__(self, *args): return False
    def get(url, **kwargs):
        calls.append((url, kwargs))
        return Response()
    monkeypatch.setattr(teams_media.requests, "get", get)
    with pytest.raises(teams_media.TeamsMediaError, match="download_failed"):
        teams_media._download_share("share", "private-token")
    assert len(calls) == 1
    assert calls[0][1]["allow_redirects"] is False


def test_file_redirect_fetch_does_not_forward_graph_token(monkeypatch):
    calls = []
    class Response:
        def __init__(self, status, headers, body=b""):
            self.status_code, self.headers, self.body = status, headers, body
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def iter_content(self, chunk_size): yield self.body
    def get(url, **kwargs):
        calls.append((url, kwargs))
        return (Response(302, {"Location": "https://tenant.sharepoint.com/temp"}) if len(calls) == 1
                else Response(200, {"Content-Type": "audio/ogg"}, b"OggSdata"))
    monkeypatch.setattr(teams_media.requests, "get", get)
    assert teams_media._download_share("share", "private-token") == (b"OggSdata", "audio/ogg")
    assert "headers" not in calls[1][1]
    assert calls[1][1]["allow_redirects"] is False


def test_changed_message_is_rejected(monkeypatch):
    monkeypatch.setattr(teams_media, "graph_get", lambda *a, **k: {"createdDateTime": "2026-01-02T00:00:00Z"})
    job = {"effective_at": datetime(2026, 1, 1, tzinfo=timezone.utc)}
    with pytest.raises(teams_media.TeamsMediaError, match="download_failed"):
        teams_media.current_message("/v1.0/test", "token", job)


def test_binary_classification_does_not_treat_video_as_audio():
    assert teams_media.classify(b"OggScontent", "application/octet-stream") == "audio"
    with pytest.raises(teams_media.TeamsMediaError, match="unsupported_kind"):
        teams_media.classify(b"0000ftypvideo", "video/mp4")


def test_graph_rate_limit_is_bounded_and_propagated():
    response = type("Response", (), {"status_code": 429, "headers": {"Retry-After": "90000"}})()
    with pytest.raises(teams_media.TeamsMediaError) as error:
        teams_media._read(response, 100)
    assert error.value.retry_after == 3600
