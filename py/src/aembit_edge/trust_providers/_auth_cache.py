# Copyright 2024-present Aembit, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Internal auth cache key helper for token-based Trust Providers."""

from __future__ import annotations

import hashlib


def build_auth_cache_key(token: str, prefix: str) -> str:
    """Build a scoped SHA-256 cache key for a resolved identity token."""
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return f"{prefix}:{digest}"
