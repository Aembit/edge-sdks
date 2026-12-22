# Copyright 2024-present Aembit, Inc.
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import MappingProxyType
from typing import cast

import pytest

from aembit_edge import EdgeClient, EdgeClientConfig
from aembit_edge.credentials import CredentialServerRef, GetCredentialInput, GetCredentialOptions
from aembit_edge.errors import AuthError, CredentialError, TrustProviderError
from aembit_edge.internal.protocol import EdgeApi, EdgeHttpTransport, RawHttpResponse
from aembit_edge.internal.protocol.http_transport import HttpSender
from aembit_edge.internal.trust_providers import AwsRoleSignedRequestData
from aembit_edge.retry import RetryPolicy
from aembit_edge.trust_providers import (
    AwsRoleTrustProvider,
    CollectedTrustProviderIdentity,
    GcpIdentityTokenTrustProvider,
    GitHubTrustProvider,
    GitLabTrustProvider,
    KubernetesServiceAccountTrustProvider,
    OidcIdTokenTrustProvider,
    TerraformTrustProvider,
    TrustProvider,
)


class HarnessEdgeClient(EdgeClient):
    def set_api_for_test(self, api: EdgeApi) -> None:
        self._api = api

    def set_now_ms_for_test(self, now_ms: Callable[[], int]) -> None:
        self._now_ms = now_ms


class StubTrustProvider:
    id = "stub-provider"
    kind = "aws_role"

    def __init__(self, identity: CollectedTrustProviderIdentity | Exception) -> None:
        self._identity = identity
        self.calls = 0

    def collect_identity(self) -> CollectedTrustProviderIdentity:
        self.calls += 1
        if isinstance(self._identity, Exception):
            raise self._identity
        return self._identity


class InvalidTrustProvider:
    id = "invalid-provider"
    kind = "aws_role"

    def collect_identity(self) -> object:
        return {"client": {"aws": {"region": "us-east-1"}}}


class InvalidAuthCacheKeyTrustProvider:
    id = "invalid-auth-cache-key"
    kind = "aws_role"

    def collect_identity(self) -> CollectedTrustProviderIdentity:
        return CollectedTrustProviderIdentity(
            client={"aws": {"region": "us-east-1"}},
            auth_cache_key=object(),  # type: ignore[arg-type]
        )


class MappingProxyTrustProvider:
    id = "mapping-proxy-provider"
    kind = "aws_role"

    def collect_identity(self) -> CollectedTrustProviderIdentity:
        return CollectedTrustProviderIdentity(
            client=MappingProxyType({"aws": MappingProxyType({"region": "us-east-1"})})
        )


class InvalidClientPayloadTrustProvider:
    id = "invalid-client-payload"
    kind = "aws_role"

    def collect_identity(self) -> CollectedTrustProviderIdentity:
        return CollectedTrustProviderIdentity(
            client=MappingProxyType({1: "invalid"})  # type: ignore[dict-item]
        )


class SenderStub:
    def __init__(self, responses: list[RawHttpResponse | Exception]) -> None:
        self._responses = responses
        self.calls: list[dict[str, object]] = []

    def __call__(
        self,
        *,
        url: str,
        method: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout_ms: int | None,
    ) -> RawHttpResponse:
        self.calls.append(
            {
                "url": url,
                "method": method,
                "headers": headers,
                "body": None if body is None else json.loads(body.decode("utf-8")),
                "timeout_ms": timeout_ms,
            }
        )
        response = self._responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class BlockingAuthSender:
    def __init__(self) -> None:
        self.auth_started = threading.Event()
        self.release_auth = threading.Event()
        self.lock = threading.Lock()
        self.auth_calls = 0
        self.credential_calls = 0

    def __call__(
        self,
        *,
        url: str,
        method: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout_ms: int | None,
    ) -> RawHttpResponse:
        del method, headers, body, timeout_ms

        if url.endswith("/edge/v1/auth"):
            with self.lock:
                self.auth_calls += 1
            self.auth_started.set()
            self.release_auth.wait(timeout=1)
            return RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"accessToken": "token-1", "expiresIn": 120}),
            )

        with self.lock:
            self.credential_calls += 1
            credential_calls = self.credential_calls

        return RawHttpResponse(
            status=200,
            headers={},
            body=json.dumps({"data": {"token": f"value-{credential_calls}"}}),
        )


class BlockingIdentityTrustProvider:
    id = "blocking-provider"
    kind = "aws_role"

    def __init__(self) -> None:
        self.identity_started = threading.Event()
        self.release_identity = threading.Event()
        self.lock = threading.Lock()
        self.calls = 0

    def collect_identity(self) -> CollectedTrustProviderIdentity:
        with self.lock:
            self.calls += 1
        self.identity_started.set()
        self.release_identity.wait(timeout=1)
        return CollectedTrustProviderIdentity(client={"aws": {"region": "us-east-1"}})

    def get_identity_single_flight_key(self) -> str:
        return "blocking-provider"


class DynamicIdentityTrustProvider:
    id = "dynamic-provider"
    kind = "oidc_id_token"

    def __init__(self) -> None:
        self.identity_started = threading.Event()
        self.release_identity = threading.Event()
        self.lock = threading.Lock()
        self.calls = 0

    def collect_identity(self) -> CollectedTrustProviderIdentity:
        with self.lock:
            self.calls += 1
            call_number = self.calls
        self.identity_started.set()
        self.release_identity.wait(timeout=1)
        return CollectedTrustProviderIdentity(
            client={"oidc": {"token": f"token-{call_number}"}},
            auth_cache_key=f"cache-{call_number}",
        )


class BlankSingleFlightKeyTrustProvider(DynamicIdentityTrustProvider):
    id = "blank-key-provider"

    def get_identity_single_flight_key(self) -> str:
        return ""


class BlockingAwsRoleTrustProvider(AwsRoleTrustProvider):
    """AWS Role provider test double that blocks during signing."""

    def __init__(self) -> None:
        """Set up blocking coordination so concurrent tests can control signing."""

        self.identity_started = threading.Event()
        self.release_identity = threading.Event()
        self.lock = threading.Lock()
        self.calls = 0
        super().__init__(
            region="us-east-1",
            signer=self._sign,
        )

    def _sign(self, *, region: str) -> AwsRoleSignedRequestData:
        """Block until released, then return a deterministic signed payload."""

        with self.lock:
            self.calls += 1
        self.identity_started.set()
        self.release_identity.wait(timeout=1)
        return AwsRoleSignedRequestData(
            headers={
                "host": f"sts.{region}.amazonaws.com",
                "authorization": "AWS4-HMAC-SHA256 Credential=AKID/...",
                "x-amz-date": "20260312T101530Z",
            },
            region=region,
        )


def build_client(
    *,
    sender: HttpSender,
    provider: TrustProvider | None = None,
) -> HarnessEdgeClient:
    trust_provider = provider or StubTrustProvider(
        CollectedTrustProviderIdentity(client={"aws": {"region": "us-east-1"}})
    )
    client = HarnessEdgeClient(
        EdgeClientConfig(
            base_url="https://tenant.aembit.io",
            client_id="edge-sdk-client-id",
            trust_provider=trust_provider,
        )
    )
    client.set_api_for_test(
        EdgeApi(
            transport=EdgeHttpTransport(
                base_url="https://tenant.aembit.io",
                sender=sender,
                retry=RetryPolicy(base_delay_ms=0, max_delay_ms=0, max_attempts=3),
                sleep=lambda _seconds: None,
            ),
            resource_set=client.config.resource_set,
        )
    )
    client.set_now_ms_for_test(lambda: 1_000_000)
    return client


def test_authenticate_returns_session_without_raw_token() -> None:
    sender = SenderStub(
        [
            RawHttpResponse(
                status=200,
                headers={"x-request-id": "req-1"},
                body=json.dumps({"accessToken": "token-1", "expiresIn": 120}),
            )
        ]
    )
    client = build_client(sender=sender)

    session = client.authenticate()

    assert session.trust_provider_id == "stub-provider"
    assert session.expires_at == "1970-01-01T00:18:40.000Z"
    assert not hasattr(session, "access_token")


def test_authenticate_merges_additional_client_workload_details_additively() -> None:
    sender = SenderStub(
        [
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"accessToken": "token-1", "expiresIn": 120}),
            )
        ]
    )
    client = HarnessEdgeClient(
        EdgeClientConfig(
            base_url="https://tenant.aembit.io",
            client_id="edge-sdk-client-id",
            trust_provider=StubTrustProvider(
                CollectedTrustProviderIdentity(
                    client={"aws": {"region": "us-east-1", "role": None}}
                )
            ),
            client_workload_details={
                "aws": {"region": "us-west-2", "accountId": "123"},
                "sourceIp": "127.0.0.1",
            },
        )
    )
    client.set_api_for_test(
        EdgeApi(
            transport=EdgeHttpTransport(
                base_url="https://tenant.aembit.io",
                sender=sender,
                sleep=lambda _seconds: None,
            ),
            resource_set=client.config.resource_set,
        )
    )
    client.set_now_ms_for_test(lambda: 1_000_000)

    client.authenticate()

    assert sender.calls[0]["body"] == {
        "clientId": "edge-sdk-client-id",
        "client": {
            "aws": {"region": "us-east-1", "role": None, "accountId": "123"},
            "sourceIp": "127.0.0.1",
        },
    }


def test_get_credential_auto_authenticates_and_defaults_transport_protocol() -> None:
    sender = SenderStub(
        [
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"accessToken": "token-1", "expiresIn": 120}),
            ),
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps(
                    {
                        "credentialType": "ApiKey",
                        "expiresAt": None,
                        "data": {"token": "value"},
                    }
                ),
            ),
        ]
    )
    client = build_client(sender=sender)

    result = client.get_credential(
        GetCredentialInput(server=CredentialServerRef(host="db.internal", port=443))
    )

    assert result.credential_type == "ApiKey"
    assert result.data == {"token": "value"}
    assert sender.calls[1]["headers"] == {
        "Authorization": "Bearer token-1",
        "Content-Type": "application/json",
    }
    assert sender.calls[1]["body"] == {
        "client": {"aws": {"region": "us-east-1"}},
        "server": {"host": "db.internal", "port": 443, "transportProtocol": "TCP"},
    }


def test_get_credential_forwards_connection_metadata_and_cert_signing_request() -> None:
    sender = SenderStub(
        [
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"accessToken": "token-1", "expiresIn": 120}),
            ),
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps(
                    {
                        "credentialType": "X509Svid",
                        "expiresAt": None,
                        "data": {"certificate": "pem-cert"},
                    }
                ),
            ),
        ]
    )
    client = build_client(sender=sender)

    result = client.get_credential(
        GetCredentialInput(
            server=CredentialServerRef(host="db.internal", port=443),
            connection_metadata={"accountName": "snowflake_user"},
            cert_signing_request="-----BEGIN CERTIFICATE REQUEST-----...",
        )
    )

    assert result.credential_type == "X509Svid"
    assert result.data == {"certificate": "pem-cert"}
    assert sender.calls[1]["body"] == {
        "client": {"aws": {"region": "us-east-1"}},
        "server": {"host": "db.internal", "port": 443, "transportProtocol": "TCP"},
        "connectionMetadata": {"accountName": "snowflake_user"},
        "certSigningRequest": "-----BEGIN CERTIFICATE REQUEST-----...",
    }


def test_get_credential_forwards_connection_metadata_access_key_id_for_aws_sts() -> None:
    sender = SenderStub(
        [
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"accessToken": "token-1", "expiresIn": 3600}),
            ),
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps(
                    {
                        "credentialType": "AwsStsFederation",
                        "expiresAt": "2026-09-15T18:00:00Z",
                        "data": {
                            "awsAccessKeyId": "ASIAEXAMPLEKEYID123",
                            "awsSecretAccessKey": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
                            "awsSessionToken": "AQoDYXdzEJr1...EXAMPLE",
                        },
                    }
                ),
            ),
        ]
    )
    client = build_client(sender=sender)

    result = client.get_credential(
        GetCredentialInput(
            server=CredentialServerRef(host="sts.amazonaws.com", port=443),
            credential_type="AwsStsFederation",
            connection_metadata={"accessKeyId": "AKIADUMMY12345EXAMPLE"},
        )
    )

    assert result.credential_type == "AwsStsFederation"
    assert result.expires_at == "2026-09-15T18:00:00Z"
    assert result.data == {
        "awsAccessKeyId": "ASIAEXAMPLEKEYID123",
        "awsSecretAccessKey": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        "awsSessionToken": "AQoDYXdzEJr1...EXAMPLE",
    }
    assert sender.calls[1]["body"] == {
        "client": {"aws": {"region": "us-east-1"}},
        "server": {"host": "sts.amazonaws.com", "port": 443, "transportProtocol": "TCP"},
        "credentialType": "AwsStsFederation",
        "connectionMetadata": {"accessKeyId": "AKIADUMMY12345EXAMPLE"},
    }


def test_get_credential_reuses_cached_token() -> None:
    sender = SenderStub(
        [
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"accessToken": "token-1", "expiresIn": 120}),
            ),
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"data": {"token": "first"}}),
            ),
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"data": {"token": "second"}}),
            ),
        ]
    )
    client = build_client(sender=sender)

    first = client.get_credential(
        GetCredentialInput(server=CredentialServerRef(host="db.internal", port=443))
    )
    second = client.get_credential(
        GetCredentialInput(server=CredentialServerRef(host="db.internal", port=443))
    )

    assert first.data == {"token": "first"}
    assert second.data == {"token": "second"}
    assert len(sender.calls) == 3


def test_get_credential_refreshes_expired_token_using_skew() -> None:
    sender = SenderStub(
        [
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"accessToken": "token-1", "expiresIn": 30}),
            ),
            RawHttpResponse(status=200, headers={}, body=json.dumps({"data": {"token": "first"}})),
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"accessToken": "token-2", "expiresIn": 30}),
            ),
            RawHttpResponse(status=200, headers={}, body=json.dumps({"data": {"token": "second"}})),
        ]
    )
    client = build_client(sender=sender)
    times = iter([1_000_000, 1_000_000, 1_029_500, 1_029_500, 1_029_500, 1_029_500])
    client.set_now_ms_for_test(lambda: next(times))

    client.get_credential(
        GetCredentialInput(server=CredentialServerRef(host="db.internal", port=443))
    )
    client.get_credential(
        GetCredentialInput(server=CredentialServerRef(host="db.internal", port=443))
    )

    assert sender.calls[0]["body"] == {
        "clientId": "edge-sdk-client-id",
        "client": {"aws": {"region": "us-east-1"}},
    }
    assert sender.calls[2]["body"] == {
        "clientId": "edge-sdk-client-id",
        "client": {"aws": {"region": "us-east-1"}},
    }


def test_authenticate_sends_aws_role_signed_payload() -> None:
    """Authenticate should send the signed AWS Role payload unchanged."""

    sender = SenderStub(
        [
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"accessToken": "token-1", "expiresIn": 120}),
            )
        ]
    )
    provider = AwsRoleTrustProvider(region="us-east-1", signer=_aws_role_signer_with_date)
    client = build_client(sender=sender, provider=provider)

    client.authenticate()

    assert sender.calls[0]["body"] == {
        "clientId": "edge-sdk-client-id",
        "client": {
            "aws": {
                "stsGetCallerIdentity": {
                    "headers": {
                        "host": "sts.us-east-1.amazonaws.com",
                        "authorization": "AWS4-HMAC-SHA256 Credential=AKID/...",
                        "x-amz-date": "20260312T101530Z",
                    },
                    "region": "us-east-1",
                }
            }
        },
    }


def test_get_credential_reuses_cached_token_for_stable_aws_role_identity() -> None:
    """Stable AWS Role identity should allow auth token reuse."""

    sender = SenderStub(
        [
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"accessToken": "token-1", "expiresIn": 120}),
            ),
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"data": {"token": "first"}}),
            ),
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"data": {"token": "second"}}),
            ),
        ]
    )
    provider = AwsRoleTrustProvider(region="us-east-1", signer=_aws_role_minimal_signer)
    client = build_client(sender=sender, provider=provider)

    first = client.get_credential(
        GetCredentialInput(server=CredentialServerRef(host="db.internal", port=443))
    )
    second = client.get_credential(
        GetCredentialInput(server=CredentialServerRef(host="db.internal", port=443))
    )

    assert first.data == {"token": "first"}
    assert second.data == {"token": "second"}
    assert len(sender.calls) == 3
    assert sender.calls[0]["body"] == {
        "clientId": "edge-sdk-client-id",
        "client": {
            "aws": {
                "stsGetCallerIdentity": {
                    "headers": {"host": "sts.us-east-1.amazonaws.com"},
                    "region": "us-east-1",
                }
            }
        },
    }


def test_get_credential_refreshes_expired_aws_role_token_using_same_auth_payload() -> None:
    """Expired AWS Role tokens should refresh with the same auth payload."""

    sender = SenderStub(
        [
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"accessToken": "token-1", "expiresIn": 30}),
            ),
            RawHttpResponse(status=200, headers={}, body=json.dumps({"data": {"token": "first"}})),
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"accessToken": "token-2", "expiresIn": 30}),
            ),
            RawHttpResponse(status=200, headers={}, body=json.dumps({"data": {"token": "second"}})),
        ]
    )
    provider = AwsRoleTrustProvider(region="us-east-1", signer=_aws_role_signer_with_auth)
    client = build_client(sender=sender, provider=provider)
    times = iter([1_000_000, 1_000_000, 1_029_500, 1_029_500, 1_029_500, 1_029_500])
    client.set_now_ms_for_test(lambda: next(times))

    client.get_credential(
        GetCredentialInput(server=CredentialServerRef(host="db.internal", port=443))
    )
    client.get_credential(
        GetCredentialInput(server=CredentialServerRef(host="db.internal", port=443))
    )

    expected_auth_body = {
        "clientId": "edge-sdk-client-id",
        "client": {
            "aws": {
                "stsGetCallerIdentity": {
                    "headers": {
                        "host": "sts.us-east-1.amazonaws.com",
                        "authorization": "AWS4-HMAC-SHA256 Credential=AKID/...",
                    },
                    "region": "us-east-1",
                }
            }
        },
    }
    assert sender.calls[0]["body"] == expected_auth_body
    assert sender.calls[2]["body"] == expected_auth_body


def test_authenticate_raises_auth_error_for_malformed_auth_payload() -> None:
    sender = SenderStub(
        [RawHttpResponse(status=200, headers={}, body=json.dumps({"expiresIn": 120}))]
    )
    client = build_client(sender=sender)

    with pytest.raises(AuthError):
        client.authenticate()


def test_get_credential_raises_credential_error_for_malformed_payload() -> None:
    sender = SenderStub(
        [
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"accessToken": "token-1", "expiresIn": 120}),
            ),
            RawHttpResponse(status=200, headers={}, body=json.dumps({"data": None})),
        ]
    )
    client = build_client(sender=sender)

    with pytest.raises(CredentialError):
        client.get_credential(
            GetCredentialInput(server=CredentialServerRef(host="db.internal", port=443))
        )


def test_transport_retries_retryable_auth_failures() -> None:
    sender = SenderStub(
        [
            RawHttpResponse(status=500, headers={}, body=json.dumps({"message": "fail", "id": 1})),
            RawHttpResponse(status=500, headers={}, body=json.dumps({"message": "fail", "id": 1})),
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"accessToken": "token-1", "expiresIn": 120}),
            ),
        ]
    )
    client = build_client(sender=sender)

    session = client.authenticate()

    assert session.trust_provider_id == "stub-provider"
    assert len(sender.calls) == 3


def test_get_credential_deduplicates_concurrent_auth_refreshes() -> None:
    sender = BlockingAuthSender()
    client = build_client(sender=sender)
    results: list[str] = []
    errors: list[Exception] = []

    def run_request() -> None:
        try:
            result = client.get_credential(
                GetCredentialInput(server=CredentialServerRef(host="db.internal", port=443))
            )
            results.append(str(result.data["token"]))
        except Exception as error:  # pragma: no cover - defensive
            errors.append(error)

    first = threading.Thread(target=run_request)
    second = threading.Thread(target=run_request)

    first.start()
    assert sender.auth_started.wait(timeout=1)
    second.start()
    time.sleep(0.05)
    sender.release_auth.set()
    first.join(timeout=1)
    second.join(timeout=1)

    assert not errors
    assert sender.auth_calls == 1
    assert sender.credential_calls == 2
    assert sorted(results) == ["value-1", "value-2"]


def test_get_credential_deduplicates_concurrent_identity_collection() -> None:
    sender = BlockingAuthSender()
    provider = BlockingIdentityTrustProvider()
    client = build_client(sender=sender, provider=provider)
    results: list[str] = []
    errors: list[Exception] = []

    def run_request() -> None:
        try:
            result = client.get_credential(
                GetCredentialInput(server=CredentialServerRef(host="db.internal", port=443))
            )
            results.append(str(result.data["token"]))
        except Exception as error:  # pragma: no cover - defensive
            errors.append(error)

    first = threading.Thread(target=run_request)
    second = threading.Thread(target=run_request)

    first.start()
    assert provider.identity_started.wait(timeout=1)
    second.start()
    time.sleep(0.05)
    provider.release_identity.set()
    assert sender.auth_started.wait(timeout=1)
    sender.release_auth.set()
    first.join(timeout=1)
    second.join(timeout=1)

    assert not errors
    assert provider.calls == 1
    assert sender.auth_calls == 1
    assert sender.credential_calls == 2
    assert sorted(results) == ["value-1", "value-2"]


def test_get_credential_deduplicates_concurrent_aws_role_identity_collection() -> None:
    """Concurrent AWS Role requests should share one identity collection."""

    sender = BlockingAuthSender()
    provider = BlockingAwsRoleTrustProvider()
    client = build_client(sender=sender, provider=provider)
    results: list[str] = []
    errors: list[Exception] = []

    def run_request() -> None:
        try:
            result = client.get_credential(
                GetCredentialInput(server=CredentialServerRef(host="db.internal", port=443))
            )
            results.append(str(result.data["token"]))
        except Exception as error:  # pragma: no cover - defensive
            errors.append(error)

    first = threading.Thread(target=run_request)
    second = threading.Thread(target=run_request)

    first.start()
    assert provider.identity_started.wait(timeout=1)
    second.start()
    time.sleep(0.05)
    provider.release_identity.set()
    assert sender.auth_started.wait(timeout=1)
    sender.release_auth.set()
    first.join(timeout=1)
    second.join(timeout=1)

    assert not errors
    assert provider.calls == 1
    assert sender.auth_calls == 1
    assert sender.credential_calls == 2
    assert sorted(results) == ["value-1", "value-2"]


def test_authenticate_does_not_deduplicate_dynamic_identity_collection() -> None:
    sender = SenderStub(
        [
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"accessToken": "token-1", "expiresIn": 120}),
            ),
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"accessToken": "token-2", "expiresIn": 120}),
            ),
        ]
    )
    provider = DynamicIdentityTrustProvider()
    client = HarnessEdgeClient(
        EdgeClientConfig(
            base_url="https://tenant.aembit.io",
            client_id="edge-sdk-client-id",
            trust_provider=provider,
        )
    )
    client.set_api_for_test(
        EdgeApi(
            transport=EdgeHttpTransport(
                base_url="https://tenant.aembit.io",
                sender=sender,
                sleep=lambda _seconds: None,
            ),
            resource_set=client.config.resource_set,
        )
    )
    client.set_now_ms_for_test(lambda: 1_000_000)
    errors: list[Exception] = []

    def run_auth() -> None:
        try:
            client.authenticate()
        except Exception as error:  # pragma: no cover - defensive
            errors.append(error)

    first = threading.Thread(target=run_auth)
    second = threading.Thread(target=run_auth)

    first.start()
    assert provider.identity_started.wait(timeout=1)
    second.start()
    time.sleep(0.05)
    provider.release_identity.set()
    first.join(timeout=1)
    second.join(timeout=1)

    assert not errors
    assert provider.calls == 2
    request_bodies = [call["body"] for call in sender.calls]
    assert {json.dumps(body, sort_keys=True) for body in request_bodies} == {
        json.dumps(
            {
                "clientId": "edge-sdk-client-id",
                "client": {"oidc": {"token": "token-1"}},
            },
            sort_keys=True,
        ),
        json.dumps(
            {
                "clientId": "edge-sdk-client-id",
                "client": {"oidc": {"token": "token-2"}},
            },
            sort_keys=True,
        ),
    }


def test_authenticate_does_not_deduplicate_blank_identity_single_flight_key() -> None:
    sender = SenderStub(
        [
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"accessToken": "token-1", "expiresIn": 120}),
            ),
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"accessToken": "token-2", "expiresIn": 120}),
            ),
        ]
    )
    provider = BlankSingleFlightKeyTrustProvider()
    client = HarnessEdgeClient(
        EdgeClientConfig(
            base_url="https://tenant.aembit.io",
            client_id="edge-sdk-client-id",
            trust_provider=provider,
        )
    )
    client.set_api_for_test(
        EdgeApi(
            transport=EdgeHttpTransport(
                base_url="https://tenant.aembit.io",
                sender=sender,
                sleep=lambda _seconds: None,
            ),
            resource_set=client.config.resource_set,
        )
    )
    client.set_now_ms_for_test(lambda: 1_000_000)
    errors: list[Exception] = []

    def run_auth() -> None:
        try:
            client.authenticate()
        except Exception as error:  # pragma: no cover - defensive
            errors.append(error)

    first = threading.Thread(target=run_auth)
    second = threading.Thread(target=run_auth)

    first.start()
    assert provider.identity_started.wait(timeout=1)
    second.start()
    time.sleep(0.05)
    provider.release_identity.set()
    first.join(timeout=1)
    second.join(timeout=1)

    assert not errors
    assert provider.calls == 2
    request_bodies = [call["body"] for call in sender.calls]
    assert {json.dumps(body, sort_keys=True) for body in request_bodies} == {
        json.dumps(
            {
                "clientId": "edge-sdk-client-id",
                "client": {"oidc": {"token": "token-1"}},
            },
            sort_keys=True,
        ),
        json.dumps(
            {
                "clientId": "edge-sdk-client-id",
                "client": {"oidc": {"token": "token-2"}},
            },
            sort_keys=True,
        ),
    }


def test_get_credential_deduplicates_equivalent_retry_configs() -> None:
    sender = BlockingAuthSender()
    client = build_client(sender=sender)
    results: list[str] = []
    errors: list[Exception] = []

    def run_request(options: GetCredentialOptions | None = None) -> None:
        try:
            result = client.get_credential(
                GetCredentialInput(server=CredentialServerRef(host="db.internal", port=443)),
                options,
            )
            results.append(str(result.data["token"]))
        except Exception as error:  # pragma: no cover - defensive
            errors.append(error)

    first = threading.Thread(target=run_request)
    second = threading.Thread(
        target=run_request,
        args=(GetCredentialOptions(retry=RetryPolicy(max_attempts=3)),),
    )

    first.start()
    assert sender.auth_started.wait(timeout=1)
    second.start()
    time.sleep(0.05)
    sender.release_auth.set()
    first.join(timeout=1)
    second.join(timeout=1)

    assert not errors
    assert sender.auth_calls == 1
    assert sender.credential_calls == 2
    assert sorted(results) == ["value-1", "value-2"]


def test_get_credential_deduplicates_equivalent_disabled_retry_configs() -> None:
    sender = BlockingAuthSender()
    client = build_client(sender=sender)
    results: list[str] = []
    errors: list[Exception] = []

    def run_request(options: GetCredentialOptions) -> None:
        try:
            result = client.get_credential(
                GetCredentialInput(server=CredentialServerRef(host="db.internal", port=443)),
                options,
            )
            results.append(str(result.data["token"]))
        except Exception as error:  # pragma: no cover - defensive
            errors.append(error)

    first = threading.Thread(
        target=run_request,
        args=(GetCredentialOptions(retry=RetryPolicy(enabled=False, max_attempts=2)),),
    )
    second = threading.Thread(
        target=run_request,
        args=(GetCredentialOptions(retry=RetryPolicy(enabled=False, max_attempts=5)),),
    )

    first.start()
    assert sender.auth_started.wait(timeout=1)
    second.start()
    time.sleep(0.05)
    sender.release_auth.set()
    first.join(timeout=1)
    second.join(timeout=1)

    assert not errors
    assert sender.auth_calls == 1
    assert sender.credential_calls == 2
    assert sorted(results) == ["value-1", "value-2"]


def test_trust_provider_errors_are_wrapped() -> None:
    sender = SenderStub([])
    client = build_client(sender=sender, provider=StubTrustProvider(RuntimeError("boom")))

    with pytest.raises(TrustProviderError):
        client.authenticate()


def test_invalid_trust_provider_output_is_wrapped() -> None:
    client = HarnessEdgeClient(
        EdgeClientConfig(
            base_url="https://tenant.aembit.io",
            client_id="edge-sdk-client-id",
            trust_provider=InvalidTrustProvider(),  # type: ignore[arg-type]
        )
    )

    with pytest.raises(TrustProviderError):
        client.authenticate()


def test_invalid_trust_provider_auth_cache_key_is_wrapped() -> None:
    client = HarnessEdgeClient(
        EdgeClientConfig(
            base_url="https://tenant.aembit.io",
            client_id="edge-sdk-client-id",
            trust_provider=InvalidAuthCacheKeyTrustProvider(),
        )
    )

    with pytest.raises(TrustProviderError):
        client.authenticate()


def test_mapping_proxy_trust_provider_payload_is_normalized() -> None:
    sender = SenderStub(
        [
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"accessToken": "token-1", "expiresIn": 120}),
            )
        ]
    )
    client = HarnessEdgeClient(
        EdgeClientConfig(
            base_url="https://tenant.aembit.io",
            client_id="edge-sdk-client-id",
            trust_provider=MappingProxyTrustProvider(),
        )
    )
    client.set_api_for_test(
        EdgeApi(
            transport=EdgeHttpTransport(
                base_url="https://tenant.aembit.io",
                sender=sender,
                sleep=lambda _seconds: None,
            ),
            resource_set=client.config.resource_set,
        )
    )
    client.set_now_ms_for_test(lambda: 1_000_000)

    client.authenticate()

    assert sender.calls[0]["body"] == {
        "clientId": "edge-sdk-client-id",
        "client": {"aws": {"region": "us-east-1"}},
    }


def test_invalid_trust_provider_client_payload_is_wrapped() -> None:
    client = HarnessEdgeClient(
        EdgeClientConfig(
            base_url="https://tenant.aembit.io",
            client_id="edge-sdk-client-id",
            trust_provider=InvalidClientPayloadTrustProvider(),
        )
    )

    with pytest.raises(TrustProviderError):
        client.authenticate()


def test_authenticate_rejects_invalid_retry_config_type() -> None:
    client = HarnessEdgeClient(
        EdgeClientConfig(
            base_url="https://tenant.aembit.io",
            client_id="edge-sdk-client-id",
            trust_provider=StubTrustProvider(
                CollectedTrustProviderIdentity(client={"aws": {"region": "us-east-1"}})
            ),
            retry={"max_attempts": 3},  # type: ignore[arg-type]
        )
    )

    with pytest.raises(CredentialError):
        client.authenticate()


def test_get_credential_rejects_invalid_retry_option_type() -> None:
    client = HarnessEdgeClient(
        EdgeClientConfig(
            base_url="https://tenant.aembit.io",
            client_id="edge-sdk-client-id",
            trust_provider=StubTrustProvider(
                CollectedTrustProviderIdentity(client={"aws": {"region": "us-east-1"}})
            ),
        )
    )

    with pytest.raises(CredentialError):
        client.get_credential(
            GetCredentialInput(server=CredentialServerRef(host="db.internal", port=443)),
            GetCredentialOptions(retry={"max_attempts": 3}),  # type: ignore[arg-type]
        )


def test_authenticate_rejects_invalid_retry_status_codes() -> None:
    client = HarnessEdgeClient(
        EdgeClientConfig(
            base_url="https://tenant.aembit.io",
            client_id="edge-sdk-client-id",
            trust_provider=StubTrustProvider(
                CollectedTrustProviderIdentity(client={"aws": {"region": "us-east-1"}})
            ),
            retry=RetryPolicy(retry_on_status_codes=("oops",)),  # type: ignore[arg-type]
        )
    )

    with pytest.raises(CredentialError):
        client.authenticate()


def test_get_credential_rejects_invalid_retry_status_codes() -> None:
    client = HarnessEdgeClient(
        EdgeClientConfig(
            base_url="https://tenant.aembit.io",
            client_id="edge-sdk-client-id",
            trust_provider=StubTrustProvider(
                CollectedTrustProviderIdentity(client={"aws": {"region": "us-east-1"}})
            ),
        )
    )

    with pytest.raises(CredentialError):
        client.get_credential(
            GetCredentialInput(server=CredentialServerRef(host="db.internal", port=443)),
            GetCredentialOptions(
                retry=RetryPolicy(retry_on_status_codes=("oops",))  # type: ignore[arg-type]
            ),
        )


def test_authenticate_rejects_invalid_client_workload_details() -> None:
    client = HarnessEdgeClient(
        EdgeClientConfig(
            base_url="https://tenant.aembit.io",
            client_id="edge-sdk-client-id",
            trust_provider=StubTrustProvider(
                CollectedTrustProviderIdentity(client={"aws": {"region": "us-east-1"}})
            ),
            client_workload_details="invalid",  # type: ignore[arg-type]
        )
    )

    with pytest.raises(CredentialError):
        client.authenticate()


def _build_dynamic_token_provider(
    provider_kind: str,
    getter: Callable[[], str],
) -> TrustProvider:
    # Concrete token providers declare `kind` as ClassVar, while TrustProvider uses @property.
    if provider_kind == "oidc":
        return cast(TrustProvider, OidcIdTokenTrustProvider(identity_token=getter))
    if provider_kind == "github":
        return cast(TrustProvider, GitHubTrustProvider(identity_token=getter))
    if provider_kind == "gitlab":
        return cast(TrustProvider, GitLabTrustProvider(identity_token=getter))
    if provider_kind == "terraform":
        return cast(TrustProvider, TerraformTrustProvider(identity_token=getter))
    if provider_kind == "gcp":
        return cast(TrustProvider, GcpIdentityTokenTrustProvider(identity_token=getter))
    if provider_kind == "k8s":
        return cast(TrustProvider, KubernetesServiceAccountTrustProvider(token=getter))
    raise AssertionError(f"Unexpected provider kind: {provider_kind}")


@pytest.mark.parametrize(
    "provider_kind",
    ["oidc", "github", "gitlab", "terraform", "gcp", "k8s"],
)
def test_get_credential_reauthenticates_immediately_when_dynamic_token_rotates(
    provider_kind: str,
) -> None:
    tokens = iter(["identity-token-1", "identity-token-2"])
    provider = _build_dynamic_token_provider(provider_kind, lambda: next(tokens))
    sender = SenderStub(
        [
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"accessToken": "edge-token-1", "expiresIn": 3600}),
            ),
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"data": {"apiKey": "cred-1"}}),
            ),
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"accessToken": "edge-token-2", "expiresIn": 3600}),
            ),
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"data": {"apiKey": "cred-2"}}),
            ),
        ]
    )
    client = build_client(sender=sender, provider=provider)
    request = GetCredentialInput(server=CredentialServerRef(host="db.internal", port=443))

    first = client.get_credential(request)
    second = client.get_credential(request)

    assert first.data == {"apiKey": "cred-1"}
    assert second.data == {"apiKey": "cred-2"}
    assert [call["url"] for call in sender.calls] == [
        "https://tenant.aembit.io/edge/v1/auth",
        "https://tenant.aembit.io/edge/v1/credentials",
        "https://tenant.aembit.io/edge/v1/auth",
        "https://tenant.aembit.io/edge/v1/credentials",
    ]
    assert sender.calls[1]["headers"] == {
        "Authorization": "Bearer edge-token-1",
        "Content-Type": "application/json",
    }
    assert sender.calls[3]["headers"] == {
        "Authorization": "Bearer edge-token-2",
        "Content-Type": "application/json",
    }


@pytest.mark.parametrize(
    "provider_kind",
    ["oidc", "github", "gitlab", "terraform", "gcp", "k8s"],
)
def test_get_credential_reuses_cached_token_when_dynamic_token_is_unchanged(
    provider_kind: str,
) -> None:
    tokens = iter(["stable-identity-token", "  stable-identity-token\n"])
    provider = _build_dynamic_token_provider(provider_kind, lambda: next(tokens))
    sender = SenderStub(
        [
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"accessToken": "edge-token-1", "expiresIn": 3600}),
            ),
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"data": {"apiKey": "cred-1"}}),
            ),
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"data": {"apiKey": "cred-2"}}),
            ),
        ]
    )
    client = build_client(sender=sender, provider=provider)
    request = GetCredentialInput(server=CredentialServerRef(host="db.internal", port=443))

    first = client.get_credential(request)
    second = client.get_credential(request)

    assert first.data == {"apiKey": "cred-1"}
    assert second.data == {"apiKey": "cred-2"}
    assert [call["url"] for call in sender.calls] == [
        "https://tenant.aembit.io/edge/v1/auth",
        "https://tenant.aembit.io/edge/v1/credentials",
        "https://tenant.aembit.io/edge/v1/credentials",
    ]
    assert sender.calls[1]["headers"] == {
        "Authorization": "Bearer edge-token-1",
        "Content-Type": "application/json",
    }
    assert sender.calls[2]["headers"] == {
        "Authorization": "Bearer edge-token-1",
        "Content-Type": "application/json",
    }


def test_get_credential_reauthenticates_when_k8s_token_file_rotates(tmp_path: Path) -> None:
    token_file = tmp_path / "token"
    token_file.write_text("k8s-file-token-1\n", encoding="utf-8")
    provider = cast(
        TrustProvider,
        KubernetesServiceAccountTrustProvider(token_path=str(token_file)),
    )
    sender = SenderStub(
        [
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"accessToken": "edge-token-1", "expiresIn": 3600}),
            ),
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"data": {"apiKey": "cred-1"}}),
            ),
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"data": {"apiKey": "cred-2"}}),
            ),
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"accessToken": "edge-token-2", "expiresIn": 3600}),
            ),
            RawHttpResponse(
                status=200,
                headers={},
                body=json.dumps({"data": {"apiKey": "cred-3"}}),
            ),
        ]
    )
    client = build_client(sender=sender, provider=provider)
    request = GetCredentialInput(server=CredentialServerRef(host="db.internal", port=443))

    first = client.get_credential(request)
    second = client.get_credential(request)

    token_file.write_text("k8s-file-token-2\n", encoding="utf-8")
    third = client.get_credential(request)

    assert first.data == {"apiKey": "cred-1"}
    assert second.data == {"apiKey": "cred-2"}
    assert third.data == {"apiKey": "cred-3"}
    assert [call["url"] for call in sender.calls] == [
        "https://tenant.aembit.io/edge/v1/auth",
        "https://tenant.aembit.io/edge/v1/credentials",
        "https://tenant.aembit.io/edge/v1/credentials",
        "https://tenant.aembit.io/edge/v1/auth",
        "https://tenant.aembit.io/edge/v1/credentials",
    ]
    assert sender.calls[1]["headers"] == {
        "Authorization": "Bearer edge-token-1",
        "Content-Type": "application/json",
    }
    assert sender.calls[2]["headers"] == {
        "Authorization": "Bearer edge-token-1",
        "Content-Type": "application/json",
    }
    assert sender.calls[4]["headers"] == {
        "Authorization": "Bearer edge-token-2",
        "Content-Type": "application/json",
    }


def _aws_role_minimal_signer(*, region: str) -> AwsRoleSignedRequestData:
    """Return the smallest signed payload needed for client tests."""

    return AwsRoleSignedRequestData(
        headers={"host": f"sts.{region}.amazonaws.com"},
        region=region,
    )


def _aws_role_signer_with_auth(*, region: str) -> AwsRoleSignedRequestData:
    """Return a signed payload that includes an authorization header."""

    return AwsRoleSignedRequestData(
        headers={
            "host": f"sts.{region}.amazonaws.com",
            "authorization": "AWS4-HMAC-SHA256 Credential=AKID/...",
        },
        region=region,
    )


def _aws_role_signer_with_date(*, region: str) -> AwsRoleSignedRequestData:
    """Return a signed payload that includes auth and signing timestamp headers."""

    return AwsRoleSignedRequestData(
        headers={
            "host": f"sts.{region}.amazonaws.com",
            "authorization": "AWS4-HMAC-SHA256 Credential=AKID/...",
            "x-amz-date": "20260312T101530Z",
        },
        region=region,
    )
