from __future__ import annotations

import google_places


def test_search_nearby_normalizes_candidates(monkeypatch):
    monkeypatch.setenv("GOOGLE_PLACES_API_KEY", "test-key")

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "places": [
                    {
                        "id": "ChIJexample",
                        "displayName": {"text": "Example Cafe"},
                        "location": {"latitude": 38.7, "longitude": -9.1},
                        "primaryType": "cafe",
                        "types": ["cafe", "food"],
                        "formattedAddress": "1 Example Street",
                        "businessStatus": "OPERATIONAL",
                        "addressComponents": [
                            {"longText": "Example City", "types": ["locality"]},
                            {"longText": "Example Country", "types": ["country"]},
                        ],
                    }
                ]
            }

    captured: dict[str, object] = {}

    def fake_post(url, **kwargs):
        captured.update(url=url, kwargs=kwargs)
        return Response()

    monkeypatch.setattr(google_places.requests, "post", fake_post)

    result = google_places.search_nearby(lat=38.7, lon=-9.1, radius_m=100)

    assert result["available"] is True
    assert result["results"][0]["provider_place_id"] == "ChIJexample"
    assert result["results"][0]["title"] == "Example Cafe"
    assert result["results"][0]["primary_type"] == "cafe"
    assert result["results"][0]["city"] == "Example City"
    assert result["results"][0]["country"] == "Example Country"
    assert captured["kwargs"]["headers"]["X-Goog-Api-Key"] == "test-key"


def test_search_nearby_is_disabled_without_key(monkeypatch):
    monkeypatch.delenv("GOOGLE_PLACES_API_KEY", raising=False)

    result = google_places.search_nearby(lat=1, lon=2, radius_m=100)

    assert result == {"available": False, "results": [], "error": "missing_api_key"}


def test_permission_denial_backoff_is_bounded_and_scoped_to_key(monkeypatch, caplog):
    from unittest.mock import Mock

    import requests

    clock = Mock(return_value=100)
    monkeypatch.setattr(google_places, "_denied", None)
    monkeypatch.setattr(google_places, "time", Mock(monotonic=clock))
    monkeypatch.setenv("GOOGLE_PLACES_API_KEY", "private-key")
    denied = requests.Response()
    denied.status_code = 403
    denied._content = b'{"error":{"details":[{"reason":"SERVICE_DISABLED","metadata":"private-key"}]}}'
    post = Mock(return_value=denied)
    monkeypatch.setattr(google_places.requests, "post", post)
    point = {"lat": 1, "lon": 2, "radius_m": 100}
    assert google_places.search_nearby(**point)["status"] == 403
    assert google_places.search_nearby(**point)["skipped"]
    assert post.call_count == 1
    assert "SERVICE_DISABLED" in caplog.text and "private-key" not in caplog.text
    clock.return_value += 901
    google_places.search_nearby(**point)
    monkeypatch.setenv("GOOGLE_PLACES_API_KEY", "changed")
    google_places.search_nearby(**point)
    assert post.call_count == 3
