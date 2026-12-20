"""Single-household voice session arbitration for Xiaohe clients.

The coordinator is deliberately transport-agnostic.  The device wire adapter
registers devices and forwards the resulting events to each client; Hermes voice
session ownership stays in the bridge, so a wake-up can never create two replies.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional
from uuid import uuid4


OTHER_DEVICE_RESPONDED = "OTHER_DEVICE_RESPONDED"
LEASE_GRANTED = "LEASE_GRANTED"
LEASE_REJECTED = "LEASE_REJECTED"
SESSION_ENDED = "SESSION_ENDED"


@dataclass
class Device:
    device_id: str
    name: str = ""
    room: str = ""
    priority: int = 0
    capabilities: frozenset[str] = frozenset()
    last_seen: float = 0.0


@dataclass
class Lease:
    device_id: str
    session_id: str
    wake_id: str
    expires_at: float


@dataclass
class CoordinationEvent:
    kind: str
    device_id: str
    session_id: Optional[str] = None
    owner_device_id: Optional[str] = None
    reason: str = ""
    payload: Dict[str, Any] = field(default_factory=dict)


class MultiDeviceCoordinator:
    """Elect one responding device while sharing one Hermes session.

    ``now`` is injectable to make lease and failover behavior deterministic in
    tests.  A device must heartbeat before it can win a lease.  A live owner is
    never displaced by a later wake candidate; failover only happens once its
    heartbeat/lease has expired.
    """

    def __init__(self, *, lease_seconds: float = 8.0,
                 heartbeat_timeout: float = 5.0,
                 now: Optional[Callable[[], float]] = None) -> None:
        self.lease_seconds = float(lease_seconds)
        self.heartbeat_timeout = float(heartbeat_timeout)
        self._now = now
        self.devices: Dict[str, Device] = {}
        self.lease: Optional[Lease] = None
        self.session_id: Optional[str] = None
        self._events: Dict[str, List[CoordinationEvent]] = {}

    def _time(self) -> float:
        if self._now:
            return float(self._now())
        import time
        return time.monotonic()

    def register(self, device_id: str, *, name: str = "", room: str = "",
                 priority: int = 0, capabilities: Optional[List[str]] = None) -> Device:
        if not device_id or not device_id.strip():
            raise ValueError("device_id is required")
        d = self.devices.get(device_id)
        if d is None:
            d = Device(device_id=device_id, name=name, room=room,
                       priority=int(priority),
                       capabilities=frozenset(capabilities or ()))
            self.devices[device_id] = d
            self._events.setdefault(device_id, [])
        else:
            d.name, d.room, d.priority = name or d.name, room or d.room, int(priority)
            if capabilities is not None:
                d.capabilities = frozenset(capabilities)
        self.heartbeat(device_id)
        return d

    def heartbeat(self, device_id: str) -> None:
        if device_id not in self.devices:
            raise KeyError(device_id)
        self.devices[device_id].last_seen = self._time()
        if self.lease and self.lease.device_id == device_id:
            self.lease.expires_at = self._time() + self.lease_seconds

    def _online(self, d: Device, now: float) -> bool:
        return now - d.last_seen <= self.heartbeat_timeout

    def _owner_alive(self, now: float) -> bool:
        return bool(self.lease and self.lease.device_id in self.devices and
                    self._online(self.devices[self.lease.device_id], now) and
                    self.lease.expires_at > now)

    def _broadcast(self, event: CoordinationEvent) -> None:
        for device_id in self.devices:
            if device_id != event.device_id:
                self._events.setdefault(device_id, []).append(event)

    def _new_session(self) -> str:
        self.session_id = "xhs_" + uuid4().hex
        return self.session_id

    def wake_candidate(self, device_id: str, *, wake_id: str,
                       confidence: float = 0.0, distance: Optional[float] = None) -> CoordinationEvent:
        """Return the winner event or an ``OTHER_DEVICE_RESPONDED`` event.

        The first candidate wins.  If a stale lease is present, it is released
        and a new candidate starts the same household session only when the
        old session has not been explicitly ended.
        """
        if device_id not in self.devices:
            raise KeyError(device_id)
        now = self._time()
        if not self._online(self.devices[device_id], now):
            return CoordinationEvent(LEASE_REJECTED, device_id, self.session_id,
                                     reason="device_offline")
        if self._owner_alive(now):
            event = CoordinationEvent(OTHER_DEVICE_RESPONDED, device_id,
                                      self.lease.session_id, self.lease.device_id,
                                      reason="another_device_owns_lease")
            self._events.setdefault(device_id, []).append(event)
            return event
        # A dead owner may be replaced, but the session context is retained.
        if self.lease is not None:
            self.lease = None
        session = self.session_id or self._new_session()
        self.lease = Lease(device_id, session, wake_id, now + self.lease_seconds)
        event = CoordinationEvent(LEASE_GRANTED, device_id, session, device_id,
                                  payload={"confidence": float(confidence),
                                           "distance": distance,
                                           "lease_expires_at": self.lease.expires_at})
        self._broadcast(event)
        return event

    def end_conversation(self, *, source_device_id: Optional[str] = None,
                         reason: str = "user_requested") -> List[CoordinationEvent]:
        session = self.session_id
        events: List[CoordinationEvent] = []
        for device_id in self.devices:
            event = CoordinationEvent(SESSION_ENDED, device_id, session,
                                      source_device_id, reason=reason)
            self._events.setdefault(device_id, []).append(event)
            events.append(event)
        self.lease = None
        self.session_id = None
        return events

    def drain_events(self, device_id: str) -> List[CoordinationEvent]:
        events = list(self._events.get(device_id, ()))
        self._events[device_id] = []
        return events

    def state(self, device_id: str) -> Dict[str, Any]:
        if device_id not in self.devices:
            raise KeyError(device_id)
        now = self._time()
        owner = self.lease.device_id if self._owner_alive(now) else None
        return {"device_id": device_id, "session_id": self.session_id,
                "owner_device_id": owner,
                "is_owner": owner == device_id,
                "other_device_responding": owner is not None and owner != device_id,
                "online": self._online(self.devices[device_id], now)}
