"""Prompt 13 authenticated HTTP route and webhook ingress contracts."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from app.core.config import AppEnv
from app.main import create_app
from app.modules.payments.service import webhook_signature
from pydantic import SecretStr

from tests.integration.jobs_support import app_settings, client_for, headers
from tests.integration.requests_support import make_worker, reference_data

pytestmark = pytest.mark.integration


async def test_payout_routes_are_private_masked_and_idempotent(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Any,
    frozen_clock: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    refs = await reference_data(sessionmaker)
    worker, auth_session = await make_worker(sessionmaker, now=frozen_clock.now(), refs=refs)
    settings = app_settings(test_settings)
    app = create_app(settings, clock=frozen_clock)
    async with app.router.lifespan_context(app), client_for(app) as client:
        auth = headers(settings, worker, auth_session, frozen_clock)
        started = await client.post(
            "/api/v1/me/payout-account",
            json={"payout_type": "upi", "masked_identifier": "****23"},
            headers={**auth, "Idempotency-Key": "payout-start-0001"},
        )
        assert started.status_code == 202, started.text
        assert started.json()["status"] == "pending"
        assert started.json()["masked_identifier"] == "****23"
        replay = await client.post(
            "/api/v1/me/payout-account",
            json={"payout_type": "upi", "masked_identifier": "****23"},
            headers={**auth, "Idempotency-Key": "payout-start-0001"},
        )
        assert replay.json() == started.json()
        account = await client.get("/api/v1/me/payout-account", headers=auth)
        assert account.status_code == 200 and account.json()["status"] == "pending"
        assert account.headers["cache-control"] == "no-store"
        payments = await client.get("/api/v1/me/payments", headers=auth)
        assert payments.status_code == 200 and payments.json() == {"items": []}
        sensitive_marker = "BANK-RAW-DO-NOT-LEAK-8271"
        raw = await client.post(
            "/api/v1/me/payout-account",
            json={"payout_type": "upi", "masked_identifier": sensitive_marker},
            headers={**auth, "Idempotency-Key": "payout-start-0002"},
        )
        assert raw.status_code == 422
        assert sensitive_marker not in raw.text
        assert sensitive_marker not in caplog.text


async def test_mock_webhook_route_authenticates_exact_body_and_is_not_production_api(
    sessionmaker: Any,
    truncate_tables: None,
    test_settings: Any,
    frozen_clock: Any,
    caplog: pytest.LogCaptureFixture,
    ci_test_phase_marker: Callable[[str], None],
) -> None:
    mark = ci_test_phase_marker
    secret = SecretStr("mock-webhook-route-secret")
    settings = app_settings(
        test_settings.model_copy(update={"app_env": AppEnv.TEST, "payment_webhook_secret": secret})
    )
    app = create_app(settings, clock=frozen_clock)
    body = b'{"event_id":"api-event-1","event_type":"status.pending"}'
    timestamp = str(int(frozen_clock.now().timestamp()))
    signature = webhook_signature(
        secret.get_secret_value(), timestamp=timestamp, environment="test", body=body
    )
    mark("before_test_app_lifespan_enter")
    async with app.router.lifespan_context(app):
        mark("test_app_lifespan_entered")
        mark("before_test_httpx_client_enter")
        async with client_for(app) as client:
            mark("test_httpx_client_entered")
            mark("before_valid_webhook_request")
            result = await client.post(
                "/api/v1/webhooks/payments/mock",
                content=body,
                headers={
                    "X-Mokama-Timestamp": timestamp,
                    "X-Mokama-Signature": signature,
                    "Content-Type": "application/json",
                },
            )
            mark("valid_webhook_response_received")
            assert result.status_code == 202, result.text
            assert result.json() == {"accepted": True, "duplicate": False}
            sensitive_marker = "WEBHOOK-BANK-RAW-DO-NOT-LEAK-9127"
            sensitive_body = (
                '{"event_id":"api-event-private","event_type":"status.pending",'
                f'"bank_account":"{sensitive_marker}"}}'
            ).encode()
            sensitive_signature = webhook_signature(
                secret.get_secret_value(),
                timestamp=timestamp,
                environment="test",
                body=sensitive_body,
            )
            caplog.clear()
            mark("before_sensitive_webhook_request")
            rejected = await client.post(
                "/api/v1/webhooks/payments/mock",
                content=sensitive_body,
                headers={
                    "X-Mokama-Timestamp": timestamp,
                    "X-Mokama-Signature": sensitive_signature,
                    "Content-Type": "application/json",
                },
            )
            mark("sensitive_webhook_response_received")
            assert rejected.status_code == 422
            assert sensitive_marker not in rejected.text
            assert sensitive_signature not in rejected.text
            assert sensitive_marker not in caplog.text
            assert sensitive_signature not in caplog.text
            assert secret.get_secret_value() not in caplog.text
        mark("test_httpx_client_exited")
    mark("test_app_lifespan_exited")

    prod_settings = settings.model_copy(update={"app_env": AppEnv.PROD})
    prod_app = create_app(prod_settings, clock=frozen_clock)
    mark("before_production_app_lifespan_enter")
    async with prod_app.router.lifespan_context(prod_app):
        mark("production_app_lifespan_entered")
        mark("before_production_httpx_client_enter")
        async with client_for(prod_app) as prod_client:
            mark("production_httpx_client_entered")
            mark("before_production_webhook_request")
            hidden = await prod_client.post(
                "/api/v1/webhooks/payments/mock",
                content=body,
                headers={
                    "X-Mokama-Timestamp": timestamp,
                    "X-Mokama-Signature": signature,
                    "Content-Type": "application/json",
                },
            )
            mark("production_webhook_response_received")
            assert hidden.status_code == 404
        mark("production_httpx_client_exited")
    mark("production_app_lifespan_exited")
