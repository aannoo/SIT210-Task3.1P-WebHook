"""Drop-in paho-mqtt-compatible client backed by ntfy.sh HTTP API.

Used in sandboxed environments where raw MQTT (TCP/TLS) connections are blocked
by an HTTP-only egress proxy (e.g. Anthropic Claude Code sandbox).

Translates MQTT topics to ntfy.sh topics and uses HTTP POST/long-poll for pub/sub.
"""

import hashlib
import json
import os
import threading
import time
import urllib.request
import urllib.error
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Callable

NTFY_BASE = os.environ.get("HCOM_NTFY_URL", "https://ntfy.sh")
_NTFY_MAX_TOPIC = 64  # ntfy.sh max topic length


def _ntfy_topic(mqtt_topic: str) -> str:
    """Convert MQTT topic to ntfy-safe topic name (max 64 chars).

    Uses a short hash to keep names unique within the length limit.
    The original MQTT topic is passed via the Title header for reconstruction.
    """
    raw = "hcom-" + mqtt_topic.replace("/", "-")
    if len(raw) <= _NTFY_MAX_TOPIC:
        return raw
    # Hash to fit: prefix + short hash
    h = hashlib.sha256(mqtt_topic.encode()).hexdigest()[:16]
    # Use first ~40 chars of topic + hash suffix
    prefix = raw[:_NTFY_MAX_TOPIC - 17]  # 64 - 1(dash) - 16(hash) = 47
    return f"{prefix}-{h}"


@dataclass
class PublishResult:
    """Mimics paho MQTTMessageInfo."""
    _published: bool = False
    _event: threading.Event = field(default_factory=threading.Event)

    def wait_for_publish(self, timeout: float = 5.0) -> None:
        self._event.wait(timeout)

    def is_published(self) -> bool:
        return self._published

    @property
    def rc(self) -> int:
        return 0 if self._published else 1


@dataclass
class _FakeMsg:
    """Mimics paho MQTTMessage for on_message callback."""
    topic: str
    payload: bytes
    qos: int = 1
    retain: bool = False


class NtfyMqttClient:
    """Paho-mqtt-compatible client that uses ntfy.sh as transport."""

    def __init__(self, *args, **kwargs):
        self._connected = False
        self._subscriptions: list[str] = []  # MQTT topic patterns
        self._poll_threads: list[threading.Thread] = []
        self._stop_event = threading.Event()
        self._lock = threading.Lock()

        # Callbacks (same signature as paho)
        self.on_connect: Callable | None = None
        self.on_disconnect: Callable | None = None
        self.on_message: Callable | None = None

        # Retained messages cache (topic -> payload)
        self._retained: dict[str, bytes] = {}

    # ---- Config methods (no-ops for compatibility) ----
    def tls_set(self, *a, **kw): pass
    def username_pw_set(self, *a, **kw): pass
    def will_set(self, *a, **kw): pass
    def max_queued_messages_set(self, *a, **kw): pass
    def max_inflight_messages_set(self, *a, **kw): pass
    def reconnect_delay_set(self, *a, **kw): pass
    def proxy_set(self, *a, **kw): pass

    def is_connected(self) -> bool:
        return self._connected

    def connect(self, host: str, port: int = 1883, keepalive: int = 60,
                bind_address: str = "", bind_port: int = 0, **kw) -> int:
        """Verify ntfy.sh is reachable, then mark as connected."""
        try:
            req = urllib.request.Request(f"{NTFY_BASE}/v1/health",
                                        headers={"User-Agent": "hcom-ntfy"})
            resp = urllib.request.urlopen(req, timeout=10)
            if resp.status == 200:
                self._connected = True
            else:
                self._connected = False
        except Exception:
            # ntfy.sh health endpoint might not exist; try a simple GET
            try:
                req = urllib.request.Request(f"{NTFY_BASE}/hcom--probe/json?poll=1&since=1s",
                                            headers={"User-Agent": "hcom-ntfy"})
                urllib.request.urlopen(req, timeout=10)
                self._connected = True
            except Exception:
                self._connected = False

        # Fire on_connect callback
        if self.on_connect:
            rc = 0 if self._connected else 1
            try:
                self.on_connect(self, None, None, rc, None)
            except Exception:
                pass
        return 0

    def loop_start(self) -> None:
        """Start polling threads for subscribed topics."""
        # Polling is started per-subscription in subscribe()
        pass

    def loop_stop(self) -> None:
        """Stop all polling threads."""
        self._stop_event.set()
        for t in self._poll_threads:
            t.join(timeout=3)
        self._poll_threads.clear()

    def disconnect(self) -> None:
        self._connected = False
        self._stop_event.set()
        if self.on_disconnect:
            try:
                self.on_disconnect(self, None, None, 0, None)
            except Exception:
                pass

    def subscribe(self, topic: str, qos: int = 1) -> tuple[int, int]:
        """Subscribe to an MQTT topic pattern.

        For wildcard topics like 'relay_id/+', we subscribe to a
        specially-named ntfy topic that aggregates all sub-topics.
        """
        self._subscriptions.append(topic)

        if "+" in topic or "#" in topic:
            # Wildcard — subscribe to the parent prefix as a single ntfy channel
            # e.g. 'abc-123/+' -> we poll 'hcom--abc-123--WILDCARD'
            base = topic.replace("/+", "").replace("/#", "")
            ntfy_t = _ntfy_topic(base + "/_all")
        else:
            ntfy_t = _ntfy_topic(topic)

        # Start a long-poll thread for this ntfy topic
        t = threading.Thread(target=self._poll_loop, args=(ntfy_t, topic),
                             daemon=True, name=f"ntfy-poll-{ntfy_t}")
        t.start()
        self._poll_threads.append(t)
        return (0, 1)

    def publish(self, topic: str, payload: bytes | str | None = None,
                qos: int = 0, retain: bool = False) -> PublishResult:
        """Publish a message via HTTP POST to ntfy.sh."""
        result = PublishResult()

        if payload is None:
            payload = b""
        if isinstance(payload, str):
            payload = payload.encode()

        # Determine all ntfy topics to publish to
        ntfy_topics = [_ntfy_topic(topic)]

        # Also publish to the wildcard aggregation channel
        # e.g. topic 'relay_id/device_id' -> also post to 'hcom--relay_id--_all'
        parts = topic.rsplit("/", 1)
        if len(parts) == 2:
            ntfy_topics.append(_ntfy_topic(parts[0] + "/_all"))

        success = True
        for nt in ntfy_topics:
            try:
                url = f"{NTFY_BASE}/{nt}"
                # Encode the MQTT metadata in headers, raw payload in body
                headers = {
                    "User-Agent": "hcom-ntfy",
                    "Title": topic,  # Store original MQTT topic in title
                    "X-Priority": "3",
                }
                if retain:
                    headers["X-Tag"] = "retained"

                req = urllib.request.Request(url, data=payload, headers=headers,
                                            method="POST")
                resp = urllib.request.urlopen(req, timeout=10)
                if resp.status != 200:
                    success = False
            except Exception:
                success = False

        result._published = success
        result._event.set()
        return result

    def _poll_loop(self, ntfy_topic: str, mqtt_pattern: str) -> None:
        """Long-poll a ntfy topic and dispatch messages to on_message."""
        since = "now"  # Start from current time, don't replay history
        backoff = 1

        while not self._stop_event.is_set():
            try:
                url = f"{NTFY_BASE}/{ntfy_topic}/json?since={since}"
                req = urllib.request.Request(url, headers={"User-Agent": "hcom-ntfy"})
                # Use streaming — ntfy sends newline-delimited JSON
                resp = urllib.request.urlopen(req, timeout=90)

                backoff = 1  # Reset backoff on successful connect
                for line in resp:
                    if self._stop_event.is_set():
                        break
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        msg_data = json.loads(line)
                    except json.JSONDecodeError:
                        continue

                    if msg_data.get("event") != "message":
                        continue

                    # Extract original MQTT topic from title header
                    mqtt_topic = msg_data.get("title", "")
                    message_body = msg_data.get("message", "")

                    # The payload is in the message field (ntfy puts POST body there)
                    # But for binary/JSON data we posted raw bytes, ntfy may base64 it
                    # Actually ntfy treats POST body as the message text
                    payload = message_body.encode() if message_body else b""

                    # Check for raw attachment (binary payloads)
                    if "attachment" in msg_data and msg_data["attachment"].get("url"):
                        try:
                            att_req = urllib.request.Request(
                                msg_data["attachment"]["url"],
                                headers={"User-Agent": "hcom-ntfy"})
                            att_resp = urllib.request.urlopen(att_req, timeout=10)
                            payload = att_resp.read()
                        except Exception:
                            pass

                    if mqtt_topic and self.on_message:
                        fake_msg = _FakeMsg(
                            topic=mqtt_topic,
                            payload=payload,
                            qos=1,
                            retain="retained" in msg_data.get("tags", []),
                        )
                        try:
                            self.on_message(self, None, fake_msg)
                        except Exception:
                            pass

                    # Update since to this message's ID for reconnection
                    if "id" in msg_data:
                        since = msg_data["id"]

            except urllib.error.URLError:
                pass
            except Exception:
                pass

            # Backoff before reconnecting
            if not self._stop_event.is_set():
                self._stop_event.wait(min(backoff, 30))
                backoff = min(backoff * 2, 30)


def is_ntfy_reachable() -> bool:
    """Check if ntfy.sh is reachable (for fallback logic)."""
    try:
        req = urllib.request.Request(f"{NTFY_BASE}/hcom--probe/json?poll=1&since=1s",
                                    headers={"User-Agent": "hcom-ntfy"})
        resp = urllib.request.urlopen(req, timeout=5)
        return resp.status == 200
    except Exception:
        return False


def create_ntfy_client(**kwargs) -> NtfyMqttClient:
    """Factory function matching paho's mqtt.Client() signature."""
    return NtfyMqttClient(**kwargs)
