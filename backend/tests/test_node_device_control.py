"""Device control — desired state, actual-state report and traffic light (contract 2026-09-01).

Model for structure and fixtures: tests/test_nodes_api.py (pairing → token →
heartbeat). Only RFC 5737 placeholders and made-up names, as there — the repo
is public.

The tests are built so that they CAN fail: the
backwards-compatibility test compares the heartbeat response exactly (an
additional `desired_state: null` would turn it red), and the
traffic-light tests check each colour individually against a state that may only yield
that one colour.
"""
import uuid
from datetime import timedelta

import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.host import Host
from app.services import device_state as ds
from app.utils import utcnow
from tests.conftest import test_engine


def _telemetry(**overrides) -> dict:
    body = {"ts": utcnow().isoformat(), "cpu_pct": 9.0, "gpu_temp_c": 61}
    body.update(overrides)
    return body


def _device_state(**overrides) -> dict:
    body = {
        "gpu_mode": "eco",
        "gpu_clock_mhz": 1989,
        "gpu_power_w": 32.5,
        "gpu_temp_c": 74,
        "min_free_kbytes": 5242880,
        "oom_guard": "active",
        "latency_tune": True,
        "mtu": {"iface": "eth0", "value": 9000},
        "applied_at": utcnow().isoformat(),
    }
    body.update(overrides)
    return body


_FULL_DESIRED = {
    "gpu_mode": "eco",
    "min_free_kbytes": 5242880,
    "oom_guard": True,
    "latency_tune": True,
    "mtu": 9000,
}


async def _pair(client, auth_client, hostname: str = "gx10") -> tuple[str, str]:
    """Pairing-Code → node_token (identisch zu test_nodes_api._paired_token)."""
    minted = (await auth_client.post("/api/v1/nodes/pairing-codes", json={})).json()
    paired = (
        await client.post(
            "/api/v1/nodes/pair",
            json={"code": minted["code"], "hostname": hostname, "agent_version": "0.2.0"},
        )
    ).json()
    return paired["node_token"], paired["host_id"]


async def _heartbeat(client, token: str, **extra):
    return await client.post(
        "/api/v1/nodes/heartbeat",
        headers={"Authorization": f"Bearer {token}"},
        json={"telemetry": _telemetry(), **extra},
    )


# ── Backwards compatibility: old agent without device_state ──────────────────


@pytest.mark.asyncio
async def test_heartbeat_without_device_state_answer_unchanged(client, auth_client):
    """An old agent sends no device_state and must NOT see a new field in
    the response — otherwise its strict response parser breaks."""
    token, host_id = await _pair(client, auth_client)

    resp = await _heartbeat(client, token)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"ok": True, "heartbeat_interval_s": 15, "commands": []}

    state = (await auth_client.get(f"/api/v1/nodes/{host_id}/device-state")).json()
    assert state["device_state"] is None


@pytest.mark.asyncio
async def test_heartbeat_without_device_state_keeps_previous(client, auth_client):
    """A heartbeat without device_state must not delete the last reported actual
    state — the same rule as for the inventory."""
    token, host_id = await _pair(client, auth_client)
    assert (await _heartbeat(client, token, device_state=_device_state())).status_code == 200

    await _age_last_seen(host_id)
    assert (await _heartbeat(client, token)).status_code == 200

    state = (await auth_client.get(f"/api/v1/nodes/{host_id}/device-state")).json()
    assert state["device_state"]["gpu_mode"] == "eco"


async def _age_last_seen(host_id: str, seconds: int = 30) -> None:
    """Bypass the rate guard (5 s) without sleeping — the same means as
    test_nodes_api for the stale case: turn the row directly."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        host = await s.get(Host, uuid.UUID(host_id))
        host.agent_last_seen_at = utcnow() - timedelta(seconds=seconds)
        s.add(host)
        await s.commit()


# ── Accept the actual state ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_heartbeat_with_device_state_is_stored(client, auth_client):
    token, host_id = await _pair(client, auth_client)

    resp = await _heartbeat(client, token, device_state=_device_state())
    assert resp.status_code == 200, resp.text

    state = (await auth_client.get(f"/api/v1/nodes/{host_id}/device-state")).json()
    assert state["device_state"]["gpu_mode"] == "eco"
    assert state["device_state"]["mtu"] == {"iface": "eth0", "value": 9000}
    assert state["device_state_updated_at"] is not None
    # last_error was null → exclude_none drops it, instead of storing it as a hard
    # null (otherwise the traffic light could read it as an error).
    assert "last_error" not in state["device_state"]


# ── Set the desired state → ends up in the next heartbeat response ───────────


@pytest.mark.asyncio
async def test_desired_state_appears_in_next_heartbeat(client, auth_client):
    token, host_id = await _pair(client, auth_client)

    put = await auth_client.put(f"/api/v1/nodes/{host_id}/device-state", json={"gpu_mode": "eco+", "mtu": 9000})
    assert put.status_code == 200, put.text
    assert put.json()["desired_state"] == {"gpu_mode": "eco+", "mtu": 9000}

    resp = await _heartbeat(client, token)
    assert resp.status_code == 200, resp.text
    assert resp.json()["desired_state"] == {"gpu_mode": "eco+", "mtu": 9000}


@pytest.mark.asyncio
async def test_empty_body_clears_desired_state(client, auth_client):
    token, host_id = await _pair(client, auth_client)
    await auth_client.put(f"/api/v1/nodes/{host_id}/device-state", json={"gpu_mode": "eco"})

    cleared = await auth_client.put(f"/api/v1/nodes/{host_id}/device-state", json={})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["desired_state"] is None

    # No desired state → the field drops out of the response again entirely.
    assert "desired_state" not in (await _heartbeat(client, token)).json()


@pytest.mark.asyncio
async def test_desired_state_slug_lookup(auth_client, client):
    _token, host_id = await _pair(client, auth_client, hostname="beta-box")
    resp = await auth_client.put("/api/v1/nodes/beta-box/device-state", json={"gpu_mode": "normal"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["host_id"] == host_id


@pytest.mark.asyncio
async def test_desired_state_unknown_host_404(auth_client):
    resp = await auth_client.put("/api/v1/nodes/does-not-exist/device-state", json={"gpu_mode": "eco"})
    assert resp.status_code == 404


# ── Strenge Validierung — fail-closed ────────────────────────────────────────


@pytest.mark.parametrize(
    "body",
    [
        {"gpu_mode": "turbo"},          # not in the fixed list
        {"gpu_mode": "unknown"},        # allowed in the ACTUAL state, never as a COMMAND
        {"gpu_mode": "eco; reboot"},    # shell suffix
        {"min_free_kbytes": 999_999_999},  # far above the plausibility limit
        {"min_free_kbytes": 1},
        {"min_free_kbytes": 67_108_864},  # old 64 GB cap — too much since review M5
        {"min_free_kbytes": 16_777_217},  # 1 KB above the new 16 GB cap
        {"mtu": 70},
        {"mtu": 100_000},
        {"mtu": 1280},                    # altes IPv6-Minimum — seit Review M5 zu tief
        {"mtu": 1499},
        {"nvidia_smi_args": "-i 0"},    # unknown field → never pass through
    ],
)
@pytest.mark.asyncio
async def test_invalid_desired_state_422(client, auth_client, body):
    _token, host_id = await _pair(client, auth_client)
    resp = await auth_client.put(f"/api/v1/nodes/{host_id}/device-state", json=body)
    assert resp.status_code == 422, resp.text

    # Sabotage probe: none of it may have been stored.
    state = (await auth_client.get(f"/api/v1/nodes/{host_id}/device-state")).json()
    assert state["desired_state"] is None


@pytest.mark.asyncio
async def test_all_valid_gpu_modes_accepted(client, auth_client):
    _token, host_id = await _pair(client, auth_client)
    for mode in ds.GPU_MODES:
        resp = await auth_client.put(f"/api/v1/nodes/{host_id}/device-state", json={"gpu_mode": mode})
        assert resp.status_code == 200, f"{mode}: {resp.text}"
        assert resp.json()["desired_state"]["gpu_mode"] == mode


@pytest.mark.asyncio
async def test_set_desired_state_forbidden_for_viewer(client):
    """Remote control is close to root — admin only, like every host write access."""
    from app.auth import create_access_token
    from app.models.user import User

    uid = uuid.uuid4()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(User(id=uid, email=f"viewer-{uid.hex[:8]}@mc.local", name="Viewer", role="viewer", is_active=True))
        await s.commit()
    token = create_access_token(str(uid), "viewer")

    resp = await client.put(
        f"/api/v1/nodes/{uuid.uuid4()}/device-state",
        headers={"Authorization": f"Bearer {token}"},
        json={"gpu_mode": "eco"},
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_set_desired_state_unauthenticated_401(client):
    resp = await client.put(f"/api/v1/nodes/{uuid.uuid4()}/device-state", json={"gpu_mode": "eco"})
    assert resp.status_code in (401, 403)


# ── Traffic light — the four cases, pure function ────────────────────────────


def test_ampel_gruen_ist_deckt_soll_und_frisch():
    result = ds.compute_status(
        is_agent_host=True,
        desired=_FULL_DESIRED,
        current=_device_state(),
        reported_at=utcnow(),
    )
    assert result["status"] == ds.STATUS_GREEN
    assert result["diff"] == []


def test_ampel_gelb_wenn_ist_vom_soll_abweicht():
    result = ds.compute_status(
        is_agent_host=True,
        desired=_FULL_DESIRED,
        current=_device_state(gpu_mode="boost"),
        reported_at=utcnow(),
    )
    assert result["status"] == ds.STATUS_YELLOW
    assert result["diff"] == ["gpu_mode"]


def test_ampel_gelb_wenn_meldung_veraltet():
    result = ds.compute_status(
        is_agent_host=True,
        desired=_FULL_DESIRED,
        current=_device_state(),
        reported_at=utcnow() - timedelta(seconds=ds.STALE_AFTER_S + 1),
    )
    assert result["status"] == ds.STATUS_YELLOW
    assert result["reason"] == "stale"


def test_ampel_rot_bei_last_error():
    result = ds.compute_status(
        is_agent_host=True,
        desired=_FULL_DESIRED,
        current=_device_state(last_error="nvidia-smi -lgc failed: permission denied"),
        reported_at=utcnow(),
    )
    assert result["status"] == ds.STATUS_RED
    assert "permission denied" in result["last_error"]


def test_ampel_rot_wenn_nie_gehaertet():
    result = ds.compute_status(
        is_agent_host=True, desired=_FULL_DESIRED, current=None, reported_at=None
    )
    assert result["status"] == ds.STATUS_RED
    assert result["reason"] == "no_device_state"


def test_ampel_grau_ohne_node_agent():
    result = ds.compute_status(
        is_agent_host=False, desired=None, current=None, reported_at=None
    )
    assert result["status"] == ds.STATUS_GREY
    assert result["reason"] == "no_agent"


# ── Desired/actual comparison in detail ─────────────────────────────────────────────


def test_diff_ignoriert_felder_ohne_meinung():
    """No field = no opinion: an actual state in boost mode is green as long as
    nobody has specified a GPU mode."""
    assert ds.desired_state_diff({"mtu": 9000}, _device_state(gpu_mode="boost")) == []


def test_diff_oom_guard_aus_akzeptiert_inactive_und_missing():
    for ist in ("inactive", "missing"):
        assert ds.desired_state_diff({"oom_guard": False}, {"oom_guard": ist}) == []
    assert ds.desired_state_diff({"oom_guard": False}, {"oom_guard": "active"}) == ["oom_guard"]
    assert ds.desired_state_diff({"oom_guard": True}, {"oom_guard": "missing"}) == ["oom_guard"]


def test_diff_mtu_vergleicht_gegen_den_wert_nicht_das_dict():
    assert ds.desired_state_diff({"mtu": 9000}, {"mtu": {"iface": "eth0", "value": 9000}}) == []
    assert ds.desired_state_diff({"mtu": 9000}, {"mtu": {"iface": "eth0", "value": 1500}}) == ["mtu"]


def test_diff_fehlendes_ist_feld_zaehlt_als_abweichung():
    assert ds.desired_state_diff({"gpu_mode": "eco"}, {}) == ["gpu_mode"]


# ── Traffic light via the endpoint (end to end) ──────────────────────────────


@pytest.mark.asyncio
async def test_device_state_endpoint_status_flips_red_to_green(client, auth_client):
    token, host_id = await _pair(client, auth_client)

    # Freshly paired, never hardened → red.
    first = (await auth_client.get(f"/api/v1/nodes/{host_id}/device-state")).json()
    assert first["status"] == ds.STATUS_RED and first["reason"] == "no_device_state"

    await auth_client.put(f"/api/v1/nodes/{host_id}/device-state", json={"gpu_mode": "eco"})

    # Desired state set, actual state still reports boost → yellow.
    await _heartbeat(client, token, device_state=_device_state(gpu_mode="boost"))
    yellow = (await auth_client.get(f"/api/v1/nodes/{host_id}/device-state")).json()
    assert yellow["status"] == ds.STATUS_YELLOW and yellow["diff"] == ["gpu_mode"]

    # Agent caught up → green.
    await _age_last_seen(host_id)
    await _heartbeat(client, token, device_state=_device_state(gpu_mode="eco"))
    green = (await auth_client.get(f"/api/v1/nodes/{host_id}/device-state")).json()
    assert green["status"] == ds.STATUS_GREEN, green


@pytest.mark.asyncio
async def test_device_state_endpoint_grey_for_host_without_agent(auth_client, async_session):
    """A host created via SSH without pairing has nothing to control."""
    host = Host(slug="ssh-only-box", display_name="SSH Only", kind="ssh")
    async_session.add(host)
    await async_session.commit()

    resp = await auth_client.get(f"/api/v1/nodes/{host.id}/device-state")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == ds.STATUS_GREY and data["has_agent"] is False


# ── List endpoint for the devices page ───────────────────────────────────────


@pytest.mark.asyncio
async def test_devices_list_returns_paired_hosts_with_ampel(client, auth_client, async_session):
    token, host_id = await _pair(client, auth_client, hostname="gx10-liste")
    await _heartbeat(client, token, device_state=_device_state())

    # A never-paired SSH host must NOT show up in the list — otherwise
    # a cloud setup without a GPU box sees a row of grey tiles.
    async_session.add(Host(slug="ssh-nicht-in-liste", display_name="SSH", kind="ssh"))
    await async_session.commit()

    resp = await auth_client.get("/api/v1/nodes/devices")
    assert resp.status_code == 200, resp.text
    rows = resp.json()
    slugs = [r["slug"] for r in rows]
    assert "ssh-nicht-in-liste" not in slugs
    row = next(r for r in rows if r["host_id"] == host_id)
    assert row["has_agent"] is True
    assert row["device_state"]["gpu_mode"] == "eco"
    assert row["status"] in (ds.STATUS_GREEN, ds.STATUS_YELLOW, ds.STATUS_RED)


@pytest.mark.asyncio
async def test_devices_route_not_shadowed_by_host_id(auth_client):
    """/devices must come before /{host_id}/device-state — otherwise this would
    be a 404 'Host devices not found'."""
    resp = await auth_client.get("/api/v1/nodes/devices")
    assert resp.status_code == 200
    assert isinstance(resp.json(), list)


@pytest.mark.asyncio
async def test_device_state_carries_display_name(client, auth_client):
    """The UI should not have to link the tile heading against a second
    source — otherwise list and tile drift apart."""
    minted = (await auth_client.post("/api/v1/nodes/pairing-codes", json={"display_name_hint": "a real box workshop"})).json()
    paired = (
        await client.post("/api/v1/nodes/pair", json={"code": minted["code"], "hostname": "gx10-anzeige"})
    ).json()

    row = (await auth_client.get(f"/api/v1/nodes/{paired['host_id']}/device-state")).json()
    assert row["display_name"] == "a real box workshop"
    assert row["slug"] == "gx10-anzeige"


# ── Review hardening 2026-09-02: M4 (stale before pending), M5 (limits), M8
#    (empty device_state does not overwrite) ────────────────────────────────


@pytest.mark.parametrize("body", [
    {"min_free_kbytes": 65_536}, {"min_free_kbytes": 16_777_216},
    {"mtu": 1500}, {"mtu": 9000},
])
@pytest.mark.asyncio
async def test_boundary_values_of_the_new_limits_are_accepted(client, auth_client, body):
    """Review M5: the edges of the new limits are valid — otherwise they would be
    drawn too tight by one, and nobody would see it."""
    _token, host_id = await _pair(client, auth_client)
    resp = await auth_client.put(f"/api/v1/nodes/{host_id}/device-state", json=body)
    assert resp.status_code == 200, resp.text
    assert resp.json()["desired_state"] == body


def test_limits_are_what_the_review_asked_for():
    assert ds.MIN_FREE_KBYTES_RANGE == (65_536, 16_777_216)
    assert ds.MTU_RANGE == (1_500, 9_000)


def test_ampel_stale_schlaegt_pending():
    """Review M4: agent silent for minutes AND desired state deviating — previously this was called
    "pending" (it is working on it), which was a lie. Now "stale", the
    deviation still stays visible in the diff."""
    result = ds.compute_status(
        is_agent_host=True,
        desired=_FULL_DESIRED,
        current=_device_state(gpu_mode="boost"),
        reported_at=utcnow() - timedelta(minutes=10),
    )
    assert result["status"] == ds.STATUS_YELLOW
    assert result["reason"] == "stale"
    assert result["diff"] == ["gpu_mode"]


def test_ampel_pending_wenn_frisch_und_abweichend():
    """Control sample for M4: fresh report + deviation stays "pending"."""
    result = ds.compute_status(
        is_agent_host=True,
        desired=_FULL_DESIRED,
        current=_device_state(gpu_mode="boost"),
        reported_at=utcnow(),
    )
    assert result["reason"] == "pending"


def test_ampel_stale_ohne_zeitstempel_trotz_abweichung():
    result = ds.compute_status(
        is_agent_host=True, desired=_FULL_DESIRED,
        current=_device_state(gpu_mode="boost"), reported_at=None,
    )
    assert result["reason"] == "stale"


@pytest.mark.asyncio
async def test_empty_device_state_does_not_overwrite_a_good_one(client, auth_client):
    """Review M8: `device_state: {}` (or only null fields) carries no
    information and must not delete the last good actual state — otherwise
    the traffic light jumps to red "never hardened", although only one report was empty."""
    token, host_id = await _pair(client, auth_client)
    assert (await _heartbeat(client, token, device_state=_device_state())).status_code == 200
    before = (await auth_client.get(f"/api/v1/nodes/{host_id}/device-state")).json()

    await _age_last_seen(host_id)
    assert (await _heartbeat(client, token, device_state={})).status_code == 200
    await _age_last_seen(host_id)
    assert (await _heartbeat(client, token, device_state={"gpu_mode": None, "mtu": None})).status_code == 200

    after = (await auth_client.get(f"/api/v1/nodes/{host_id}/device-state")).json()
    assert after["device_state"] == before["device_state"]
    assert after["device_state"]["gpu_mode"] == "eco"
    assert after["device_state_updated_at"] == before["device_state_updated_at"]


@pytest.mark.asyncio
async def test_partial_device_state_still_overwrites(client, auth_client):
    """Control sample for M8: an actual state with even ONE real field is a
    report and replaces the old one (no field = no opinion applies per
    report, not as a merge)."""
    token, host_id = await _pair(client, auth_client)
    assert (await _heartbeat(client, token, device_state=_device_state())).status_code == 200
    await _age_last_seen(host_id)
    assert (await _heartbeat(client, token, device_state={"gpu_mode": "boost"})).status_code == 200
    after = (await auth_client.get(f"/api/v1/nodes/{host_id}/device-state")).json()
    assert after["device_state"] == {"gpu_mode": "boost"}
