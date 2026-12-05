"""Scenario 22 — encrypted notification CRUD and real MQTT→HTTP delivery."""

from __future__ import annotations

import base64
import json
import os
import threading
import time
import uuid

import requests
from util.constant import E2EOtherDefinitions as config
from util.report import VerificationResult

from verifier import context as common_api
from verifier.context import BaseVerifier, FlowgentE2EProject, VerificationContext

API = config.K8S_APISERVER_URL
NAMESPACE = config.NAMESPACE_ID
MOCK_NOTIFICATION_NAMESPACE = config.MOCK_NOTIFICATION_NAMESPACE
EMQX = config.EMQX_HOST
EMQX_PORT = config.EMQX_PORT
CHANNEL_NAME = "security-autonomy-alerts"
RECEIVER = "mock-notification"


class E2ES22NotifierVerifier(BaseVerifier):
    """Class-owned operations for s22 notifier."""

    @staticmethod
    def _result_listener(topic, on_message):
        try:
            import paho.mqtt.client as mqtt
        except ImportError as exc:
            raise AssertionError(
                "paho-mqtt is required for real notification E2E"
            ) from exc

        subscribed = threading.Event()
        subscription_mid = None

        def on_connect(client, _userdata, _flags, reason_code, _properties):
            nonlocal subscription_mid
            if reason_code == 0:
                _, subscription_mid = client.subscribe(topic, qos=1)

        def on_subscribe(_client, _userdata, mid, reason_codes, _properties):
            if mid == subscription_mid and len(reason_codes) == 1 and not any(
                getattr(code, "is_failure", False) for code in reason_codes
            ):
                subscribed.set()

        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        client.on_message = on_message
        client.on_connect = on_connect
        client.on_subscribe = on_subscribe
        client.connect(EMQX, EMQX_PORT, 10)
        client.loop_start()
        if not subscribed.wait(10):
            client.loop_stop()
            client.disconnect()
            raise AssertionError("Notifier result subscription was not acknowledged")
        return client

    @staticmethod
    def _decode_delivery(payload):
        value = json.loads(payload.decode())
        encoded = value.get("payload") if isinstance(value, dict) else None
        if encoded:
            value = json.loads(base64.b64decode(encoded).decode())
        return value

    @staticmethod
    def _receiver_receipts():
        from util.kubernetes import E2EKubernetesDeployer

        with requests.Session() as session:
            session.trust_env = False
            if os.getenv("FLOWGENT_E2E_DEPLOYER") == "docker":
                response = session.get("http://127.0.0.1:21081/receipts", timeout=10)
            else:
                with E2EKubernetesDeployer.port_forward(
                    MOCK_NOTIFICATION_NAMESPACE, f"service/{RECEIVER}", 8080
                ) as port:
                    response = session.get(
                        f"http://127.0.0.1:{port}/receipts", timeout=10
                    )
            response.raise_for_status()
            return response.json()

    @staticmethod
    def _verify_scenario():
        print("\n" + "=" * 60)
        print("  Scenario 22: Encrypted Notifier — Real Delivery")
        print("=" * 60)

        session = common_api.FlowgentE2EProject.session()
        channels_response = session.get(
            f"{API}/api/v1/{NAMESPACE}/notifications/channels",
            timeout=10,
        )
        channels_response.raise_for_status()
        channels = channels_response.json().get("items", [])
        matches = [item for item in channels if item.get("name") == CHANNEL_NAME]
        if len(matches) != 1:
            raise AssertionError(
                f"expected one UI-provisioned {CHANNEL_NAME}, got {len(matches)}"
            )
        channel = matches[0]
        channel_id = channel.get("id")
        configured = set(channel.get("configured_secret_fields") or [])
        if configured != {"url", "headers"}:
            raise AssertionError(
                f"configured secret fields mismatch: {sorted(configured)}"
            )
        public_json = json.dumps(channel)
        token = os.getenv("FLOWGENT_E2E_NOTIFICATION_TOKEN", "")
        receiver_url = os.getenv("FLOWGENT_E2E_NOTIFICATION_URL", "")
        if token and token in public_json:
            raise AssertionError("notification token leaked through management API")
        if receiver_url and receiver_url in public_json:
            raise AssertionError("notification URL leaked through management API")
        print("  ✓ UI-provisioned channel is write-only/redacted")

        conn = FlowgentE2EProject.pg_connect()
        if conn is None:
            raise AssertionError(
                "PostgreSQL connection is required for ciphertext verification"
            )
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT config::text FROM nfy_channel WHERE id=%s", (channel_id,)
                )
                row = cursor.fetchone()
            if not row:
                raise AssertionError("notification DB row not found")
            stored = row[0]
            if token and token in stored:
                raise AssertionError("notification token stored in plaintext")
            if receiver_url and receiver_url in stored:
                raise AssertionError("notification URL stored in plaintext")
            if (
                "ciphertext" not in stored
                or "__flowgent_sealed_secrets_v1" not in stored
            ):
                raise AssertionError(
                    "notification DB config has no versioned ciphertext envelope"
                )
        finally:
            conn.close()
        print("  ✓ DB contains a versioned authenticated ciphertext envelope")

        delivery_id = str(uuid.uuid4())
        result_topic = f"flowgent/v1/{NAMESPACE}/agent-graphs/notification-test/graph-runs/{delivery_id}/notify/result"
        received = []

        def on_message(_client, _userdata, message):
            try:
                received.append(
                    E2ES22NotifierVerifier._decode_delivery(message.payload)
                )
            except (
                Exception
            ) as exc:  # keep a diagnostic without printing payload/secrets
                received.append({"status": "DECODE_FAILED", "error": str(exc)})

        mqtt_client = E2ES22NotifierVerifier._result_listener(result_topic, on_message)
        try:
            response = session.post(
                f"{API}/api/v1/{NAMESPACE}/notifications/test",
                json={
                    "channel_id": channel_id,
                    "delivery_id": delivery_id,
                    "title": "Security autonomy fixer E2E",
                    "message": "authenticated notification delivery",
                },
                timeout=10,
            )
            if response.status_code != 202:
                raise AssertionError(
                    f"notification test returned {response.status_code}: {response.text[:160]}"
                )
            deadline = time.time() + 20
            while time.time() < deadline and not received:
                time.sleep(0.2)
        finally:
            mqtt_client.loop_stop()
            mqtt_client.disconnect()

        if not received:
            raise AssertionError("no Notifier delivery result received over MQTT")
        result = received[-1]
        if (
            result.get("delivery_id") != delivery_id
            or result.get("channel_id") != channel_id
        ):
            raise AssertionError("delivery result correlation mismatch")
        if result.get("status") != "DELIVERED":
            raise AssertionError(
                f"real notification delivery failed: {result.get('error', 'unknown')}"
            )
        print("  ✓ Notifier decrypted the DB secret and emitted DELIVERED")

        receipts = E2ES22NotifierVerifier._receiver_receipts()
        if int(receipts.get("authorized_count", 0)) < 1:
            raise AssertionError(
                "authenticated webhook receiver has no accepted delivery"
            )
        print("  ✓ Authenticated HTTP receiver accepted the real webhook")
        print("\n  ✓ All encrypted Notifier checks passed")

    scenario_id = "22"
    title = "Notifier — Multi-Channel Delivery"

    def verifier(self, context: VerificationContext) -> VerificationResult:
        return self.execute(
            lambda: self.step(
                "verify redaction, ciphertext, MQTT, and webhook delivery",
                self._verify_delivery,
            )
        )

    @staticmethod
    def _verify_delivery() -> None:
        E2ES22NotifierVerifier._verify_scenario()

    def deploy(self, context: VerificationContext) -> None:
        """Use the topology prepared by the runner; no scenario reset is needed."""

    def init(self, context: VerificationContext) -> None:
        """Retain initialization ordering inside the existing scenario steps."""
