# Copyright 2024-present Aembit, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Public GCP Identity Token Trust Provider surface."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import ClassVar

from ..errors import TrustProviderError
from ._auth_cache import build_auth_cache_key
from .base import CollectedTrustProviderIdentity, TrustProviderKind

DEFAULT_PROVIDER_ID = "gcp-identity-token"


@dataclass(slots=True)
class GcpIdentityTokenTrustProvider:
    """Built-in GCP Identity Token Trust Provider.

    This provider collects the `client.gcp.identityToken` payload content
    for `/edge/v1/auth` requests.
    """

    identity_token: str | Callable[[], str]
    id: str = DEFAULT_PROVIDER_ID

    kind: ClassVar[TrustProviderKind] = "gcp_identity_token"

    def __post_init__(self) -> None:
        """Normalize the public provider id after dataclass construction."""
        normalized_id = self.id.strip() if self.id else ""
        self.id = normalized_id or DEFAULT_PROVIDER_ID

    def get_identity_single_flight_key(self) -> str | None:
        """Only static token strings are safe to de-duplicate."""
        return f"{self.kind}:{self.id}" if isinstance(self.identity_token, str) else None

    def collect_identity(self) -> CollectedTrustProviderIdentity:
        """Collect the GCP identity token for `/edge/v1/auth`."""
        if callable(self.identity_token):
            try:
                token = self.identity_token()
            except Exception as e:
                raise TrustProviderError(
                    f"GCP Identity Token Trust Provider failed to resolve token from source: {e}",
                    retryable=False,
                ) from e
        else:
            token = self.identity_token

        token_clean = token.strip() if token else ""
        if not token_clean:
            raise TrustProviderError(
                "GCP Identity Token Trust Provider requires a non-empty identity token",
                retryable=False,
            )

        return CollectedTrustProviderIdentity(
            client={"gcp": {"identityToken": token_clean}},
            auth_cache_key=build_auth_cache_key(token_clean, "gcp"),
        )
