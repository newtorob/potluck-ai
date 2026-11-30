"""Privacy-invariant tests for the WireGuard mesh coordinator schemas.

Enforces that mesh enrollment, heartbeat, and signaling payloads stay strictly at
the network layer — never carrying prompt content, model responses, or user chat
payloads through the coordinator.
"""
from __future__ import annotations

from coordinator.schemas.mesh import (
    EnrolledPeer,
    EnrollRequest,
    HeartbeatRequest,
    SignalEndpointUpdate,
    SignalRosterUpdate,
)

_FORBIDDEN_CONTENT_FIELDS = (
    "prompt",
    "messages",
    "content",
    "response",
    "completion",
    "tokens",
    "conversation",
    "memory",
)


def test_mesh_schemas_carry_no_inference_content_fields() -> None:
    for model_cls in (
        EnrollRequest,
        EnrolledPeer,
        HeartbeatRequest,
        SignalEndpointUpdate,
        SignalRosterUpdate,
    ):
        fields = [name.lower() for name in model_cls.model_fields.keys()]
        leaks = [f for f in fields if any(bad in f for bad in _FORBIDDEN_CONTENT_FIELDS)]
        assert not leaks, f"{model_cls.__name__} gained inference-content fields: {leaks}"


def test_enroll_request_has_no_member_identity_field() -> None:
    """Enrollment authenticates via the one-time pairing token, not a raw member_id."""
    fields = {name.lower() for name in EnrollRequest.model_fields.keys()}
    assert "member_id" not in fields
    assert "email" not in fields
    assert "user_id" not in fields
