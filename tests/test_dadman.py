import json
from datetime import datetime, timezone

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import dadman
from app.config import config
from app.db import Base
from app.models import Alarm, Camera, DadmanDelivery


def test_persistent_delivery_retries_and_posts_camera_status(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'bridge.db'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(dadman, "SessionLocal", sessions)
    monkeypatch.setattr(config, "dadman_source", "test-factory")
    monkeypatch.setattr(config, "dadman_url", "https://dadman.example/hse/intake/")
    monkeypatch.setattr(config, "dadman_token", "test-shared-key")
    bridge = dadman.DadmanBridge(lambda camera_id: {"online": True})
    assert bridge.enabled
    with sessions() as db:
        camera = Camera(name="Workshop", location="Gate", source="rtsp://user:secret@camera.local/live")
        db.add(camera)
        db.flush()
        alarm = Alarm(camera_id=camera.id, track_id=7, severity="high", kind="no_helmet",
                      created_at=datetime.now(timezone.utc).replace(tzinfo=None))
        db.add(alarm)
        bridge.queue_alarm(db, alarm, "session-a")
        db.commit()
        alarm_id, camera_key = alarm.id, dadman.camera_info(camera)["id"]

    requests = []
    statuses = iter([503, 201, 200])

    def handler(request):
        assert request.headers["Authorization"] == "Bearer test-shared-key"
        payload = json.loads(request.content)
        assert payload["source"] == "test-factory"
        assert b"rtsp" not in request.content and b"secret" not in request.content
        requests.append(payload)
        return httpx.Response(next(statuses))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        bridge.deliver(client)
        with sessions() as db:
            row = db.query(DadmanDelivery).filter_by(alarm_id=alarm_id).one()
            assert row.sent_at is None
        restarted = dadman.DadmanBridge(lambda camera_id: {"online": True})
        restarted.deliver(client)
        restarted.deliver(client)
        restarted.post_heartbeat(client)
    assert len(requests) == 3
    assert requests[0] == requests[1]
    assert requests[1]["alarm"]["camera"]["id"] == camera_key
    assert requests[1]["alarm"]["track_id"] == "session-a-7"
    states = {c["id"]: c["state"] for c in requests[2]["cameras"]}
    assert states[camera_key] == "online"
    engine.dispose()
