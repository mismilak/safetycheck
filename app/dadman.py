"""Deliver camera reports to Dadman from a persistent SQLite queue."""
from base64 import b64encode
from datetime import datetime, timedelta, timezone
import logging
import re
import threading
import time
from uuid import uuid4

import httpx
from sqlalchemy.orm import joinedload

from .config import config
from .db import SessionLocal
from .models import Alarm, Camera, DadmanDelivery, DeliveryTrack

log = logging.getLogger("safetycheck.dadman")
MAX_IMAGE = 384 * 1024
HEARTBEAT_SECONDS = 60


def camera_info(camera):
    # SQLite can reuse IDs after a camera is deleted.
    key = f"{camera.id}-{camera.created_at:%Y%m%d%H%M%S%f}"
    return {"id": key, "name": camera.name[:128], "location": camera.location[:128]}


class DadmanBridge:
    def __init__(self, camera_status):
        self.camera_status = camera_status
        self.url = config.dadman_url.strip()
        self.source = config.dadman_source.strip()
        self.token = config.dadman_token.strip()
        try:
            url = httpx.URL(self.url)
        except httpx.InvalidURL:
            url = httpx.URL('')
        self.enabled = bool(
            self.token and url.scheme in ("https", "http") and url.host and not url.userinfo
            and re.fullmatch(r"[a-z0-9_-]{1,45}", self.source) and not self.source.startswith("demo")
        )
        if self.url and not self.enabled:
            log.warning("Dadman bridge configuration is incomplete or invalid")
        self.stop_event = threading.Event()
        self.wake = threading.Event()
        self.worker = None

    def start(self):
        if self.enabled and not self.worker:
            self.worker = threading.Thread(target=self._loop, name="dadman-bridge", daemon=True)
            self.worker.start()

    def stop(self):
        self.stop_event.set()
        self.wake.set()
        if self.worker:
            self.worker.join(timeout=5)

    def queue_alarm(self, db, alarm, tracking_session=None):
        db.flush()
        delivery = DadmanDelivery(id=uuid4().hex, alarm_id=alarm.id)
        if tracking_session and alarm.track_id > 0:
            delivery.track = DeliveryTrack(key=f"{tracking_session}-{alarm.track_id}")
        db.add(delivery)

    def _post(self, client, kind, **data):
        response = client.post(self.url, json={"type": kind, "source": self.source, **data},
                               headers={"Authorization": f"Bearer {self.token}"})
        response.raise_for_status()

    def post_heartbeat(self, client):
        with SessionLocal() as db:
            rows = []
            for camera in db.query(Camera).order_by(Camera.id):
                if camera.source.strip().lower() == "demo":
                    continue
                status = self.camera_status(camera.id)
                rows.append({**camera_info(camera), "state": "disabled" if not camera.enabled else (
                    "online" if status["online"] else "offline"
                )})
        stamp = datetime.now(timezone.utc).isoformat()
        for start in range(0, len(rows), 100):
            self._post(client, "heartbeat", cameras=rows[start:start + 100], checked_at=stamp)

    def _alarm(self, delivery):
        alarm = delivery.alarm
        payload = {
            "id": delivery.id, "camera": camera_info(alarm.camera), "kind": alarm.kind,
            "severity": alarm.severity, "occurred_at": alarm.created_at.replace(tzinfo=timezone.utc).isoformat(),
        }
        if delivery.track:
            payload["track_id"] = delivery.track.key
        if alarm.image:
            original = config.snapshots_dir / alarm.image
            thumbnail = original.with_name(original.stem + "_t.jpg")
            try:
                with thumbnail.open("rb") as stream:
                    image = stream.read(MAX_IMAGE + 1)
                if image and len(image) <= MAX_IMAGE:
                    payload["image_base64"] = b64encode(image).decode("ascii")
            except OSError:
                pass
        return payload

    def deliver(self, client):
        with SessionLocal() as db:
            batch = [(row.id, self._alarm(row)) for row in db.query(DadmanDelivery).options(
                joinedload(DadmanDelivery.track),
                joinedload(DadmanDelivery.alarm).joinedload(Alarm.camera),
            ).filter(DadmanDelivery.sent_at.is_(None), DadmanDelivery.next_attempt_at <= datetime.now(timezone.utc).replace(tzinfo=None))
             .order_by(DadmanDelivery.next_attempt_at, DadmanDelivery.id).limit(25)]
        for key, payload in batch:
            if self.stop_event.is_set():
                break
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            try:
                self._post(client, "alarm", alarm=payload)
            except httpx.HTTPStatusError as error:
                code = error.response.status_code
                log.warning("Dadman rejected camera report with status %s", code)
                if not 400 <= code < 500 or code in (401, 403, 429):
                    break
                values = {"next_attempt_at": now + timedelta(minutes=5)}
            except httpx.RequestError as error:
                log.warning("Dadman report delivery will retry: %s", type(error).__name__)
                break
            else:
                values = {"sent_at": now}
            with SessionLocal() as db:
                db.query(DadmanDelivery).filter_by(id=key, sent_at=None).update(values)
                db.commit()

    def _loop(self):
        next_heartbeat = 0.0
        with httpx.Client(timeout=5, follow_redirects=False) as client:
            while not self.stop_event.is_set():
                if time.monotonic() >= next_heartbeat:
                    try:
                        self.post_heartbeat(client)
                    except (httpx.HTTPError, OSError) as exc:
                        log.warning("Dadman heartbeat could not be sent: %s", type(exc).__name__)
                    next_heartbeat = time.monotonic() + HEARTBEAT_SECONDS
                try:
                    self.deliver(client)
                except Exception:
                    log.exception("Dadman delivery queue could not be processed")
                self.wake.wait(timeout=10)
                self.wake.clear()
