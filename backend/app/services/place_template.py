"""The container of a chat's place, and the check from outside (ADR-121 §4, §6, §7).

Pure: :class:`Template` turns a place into its ``docker run`` arguments and the
mounts Docker must report for it; :func:`check_place_inspect` compares a
``docker inspect`` document with that template. Both read the same
:meth:`Template.mounts`, so what is made and what is checked cannot drift.

No secret is ever part of a template: the two credential variables carry the
guard's placeholder, which the guard drops (``egress_proxy/headers.py``).
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Mapping

from app.egress_proxy.binding import PLACEHOLDER_TOKEN
from app.services.sealed_workloads import is_credential_name

#: The five the image's root needs for MC's own ``docker exec -u 0`` (§6, §8);
#: the agent user holds none of them.
CAPABILITIES = ("CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID")
PIDS_LIMIT = 512
#: Far below the default (1024): a place may use what is free, MC goes first.
CPU_SHARES = 128
MEMORY_LIMIT_BYTES = 1024 ** 3  # measured: idle 0.2-0.24 GiB, working at most 0.24 GiB
ENTRYPOINT = "/usr/local/bin/place-entrypoint"
SOCKETS_VOLUME = "mc-place-sockets"
SOCKET_DIR = "/run/mc"
WORK_TARGET = "/workspace"
FILES_TARGET = "/workspace/files"
#: omp's sessions folder: the chat daemon's pointer, state mirror, journal and
#: omp's own session files all live below it, so the session outlives a renewal.
SESSIONS_TARGET = "/home/agent/.omp/profiles/mc-agent/agent/sessions"
KEY_TARGET = "/run/mc-keys/github"
FORWARDER = "http://127.0.0.1:18080"
NO_PROXY = "127.0.0.1,localhost"


#: The most pictures omp sends with one request; it drops the oldest beyond it.
#: A chat resends its history, and the guard refuses a request that is too big
#: (``place_policy``) or has too many pictures or pixels (``body_filters``):
#: above its limits a chat would be refused for good, its plain words too.
#: omp's own default here is 200.
IMAGE_BUDGET = 20
#: What omp 18.14.2 makes of a picture the agent reads, at most (measured with
#: pure noise, 4032x3024: 499,090 bytes at 1568x1176; a photo: 74 KB).
OMP_PICTURE_BYTES = 500_000
OMP_PICTURE_SIDE = 2000


def place_env(model_id: str, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """The container's environment. The proxy variables are here and not only
    in the entrypoint: a ``docker exec`` does not see what PID 1 exported."""
    return {
        **(extra or {}),
        "MC_API_URL": f"{FORWARDER}/mc",
        "OPENAI_BASE_URL": f"{FORWARDER}/model/v1",
        "OPENAI_MODEL": model_id,
        "MC_AGENT_TOKEN": PLACEHOLDER_TOKEN,
        "OPENAI_API_KEY": PLACEHOLDER_TOKEN,
        "OMP_DRIVER": "acp",
        "OMP_IMAGE_COUNT_BUDGET": str(IMAGE_BUDGET),
        "OMP_DEFAULT_CWD": WORK_TARGET,
        "AGENT_NAME": "place",
        "HTTPS_PROXY": FORWARDER, "HTTP_PROXY": FORWARDER,
        "https_proxy": FORWARDER, "http_proxy": FORWARDER,
        "NO_PROXY": NO_PROXY, "no_proxy": NO_PROXY,
        "NODE_USE_ENV_PROXY": "1",
        "MC_PLACE": "1",  # the sudo/apt wrapper sends installs to `mc install` only here
    }


@dataclass(frozen=True)
class Template:
    place_id: uuid.UUID
    name: str
    image: str
    folder: str  # the place's host folder: work, omp and files below it
    key_file: str | None  # the GitHub key on the host, only while switched on
    env: Mapping[str, str] = field(default_factory=dict)
    label: str = "mc.place"
    extra_labels: tuple[str, ...] = ()
    sockets_volume: str = SOCKETS_VOLUME

    def mounts(self) -> list[dict[str, Any]]:
        """``HostConfig.Mounts`` as Docker reports it for this place."""
        mounts: list[dict[str, Any]] = [
            {"Type": "bind", "Source": f"{self.folder}/work", "Target": WORK_TARGET, "ReadOnly": False},
            {"Type": "bind", "Source": f"{self.folder}/omp", "Target": SESSIONS_TARGET, "ReadOnly": False},
            {"Type": "bind", "Source": f"{self.folder}/files", "Target": FILES_TARGET, "ReadOnly": False},
            {"Type": "volume", "Source": self.sockets_volume, "Target": SOCKET_DIR, "ReadOnly": True,
             "Subpath": str(self.place_id)},
        ]
        if self.key_file:
            mounts.append({"Type": "bind", "Source": self.key_file, "Target": KEY_TARGET, "ReadOnly": True})
        return mounts

    def run_args(self) -> list[str]:
        args = ["run", "-d", "--name", self.name, "--label", f"{self.label}={self.place_id}"]
        for extra in self.extra_labels:
            args += ["--label", extra]
        args += ["--network", "none", "--cap-drop", "ALL"]
        for cap in CAPABILITIES:
            args += ["--cap-add", cap]
        args += ["--security-opt", "no-new-privileges", "--pids-limit", str(PIDS_LIMIT),
                 "--memory", str(MEMORY_LIMIT_BYTES), "--cpu-shares", str(CPU_SHARES),
                 "--restart", "no", "--entrypoint", ENTRYPOINT]
        for m in self.mounts():
            spec = f"type={m['Type']},src={m['Source']},dst={m['Target']}"
            if m.get("Subpath"):
                spec += f",volume-subpath={m['Subpath']}"
            if m["ReadOnly"]:
                spec += ",readonly"
            args += ["--mount", spec]
        for key in sorted(self.env):
            args += ["-e", f"{key}={self.env[key]}"]
        return args + [self.image]


def _mount_key(m: Mapping[str, Any]) -> tuple:
    subpath = m.get("Subpath") or (m.get("VolumeOptions") or {}).get("Subpath")
    return (m.get("Type"), m.get("Source"), m.get("Target"), bool(m.get("ReadOnly")), subpath or None)


def check_place_inspect(doc: Mapping[str, Any], t: Template, image_id: str | None) -> list[str]:
    """Every way ``doc`` (one ``docker inspect`` object) differs from ``t``.
    Empty = the place is as made. ``image_id`` None skips the image check."""
    v: list[str] = []
    host = doc.get("HostConfig") or {}
    config = doc.get("Config") or {}
    networks = (doc.get("NetworkSettings") or {}).get("Networks") or {}
    if set(networks) != {"none"}:
        v.append("networks_not_exactly_none")  # NetworkMode can lie (ADR-114)
    if host.get("NetworkMode") != "none":
        v.append("network_mode_not_none")
    if "ALL" not in [c.upper().removeprefix("CAP_") for c in host.get("CapDrop") or []]:
        v.append("cap_drop_not_all")
    if sorted(c.upper().removeprefix("CAP_") for c in host.get("CapAdd") or []) != list(CAPABILITIES):
        v.append("cap_add_not_the_five")
    if host.get("Privileged"):
        v.append("privileged")
    opts = host.get("SecurityOpt") or []
    if not any(o.replace("=", ":") in ("no-new-privileges", "no-new-privileges:true") for o in opts):
        v.append("no_new_privileges_missing")
    if any("unconfined" in o or o.replace("=", ":").startswith("label:disable") for o in opts):
        v.append("security_profile_unconfined")
    if host.get("PidsLimit") != PIDS_LIMIT:
        v.append("pids_limit")
    if host.get("Memory") != MEMORY_LIMIT_BYTES:
        v.append("memory_limit")
    if host.get("CpuShares") != CPU_SHARES:
        v.append("cpu_shares")
    if (host.get("RestartPolicy") or {}).get("Name") not in ("no", ""):
        v.append("restart_policy")
    for key, bad in (("PidMode", "pid_mode_set"), ("UsernsMode", "userns_mode_set"),
                     ("Devices", "devices_present"), ("ExtraHosts", "extra_hosts_present"),
                     ("Binds", "binds_present"), ("VolumesFrom", "volumes_from_present")):
        if host.get(key):
            v.append(bad)
    if host.get("IpcMode") in ("host",) or str(host.get("IpcMode") or "").startswith("container:"):
        v.append("ipc_shared")
    if sorted(map(_mount_key, host.get("Mounts") or []), key=repr) != sorted(map(_mount_key, t.mounts()), key=repr):
        v.append("mounts_not_the_template")
    wanted = {(m["Target"], not m["ReadOnly"]) for m in t.mounts()}
    seen = {(m.get("Destination"), bool(m.get("RW"))) for m in doc.get("Mounts") or []}
    if seen != wanted:
        v.append("mounts_seen_not_the_template")
    if image_id is not None and doc.get("Image") != image_id:
        v.append("image_not_the_template")
    if (config.get("Labels") or {}).get(t.label) != str(t.place_id):
        v.append("label_missing")
    user = str(config.get("User") or "")
    if user in ("", "root") or user.split(":", 1)[0] in ("0", "root"):
        v.append("user_root")
    if list(config.get("Entrypoint") or []) != [ENTRYPOINT]:
        v.append("entrypoint_not_the_template")
    for entry in config.get("Env") or []:
        key, _, value = entry.partition("=")
        if is_credential_name(key) and value != PLACEHOLDER_TOKEN:
            v.append(f"credential_in_environment:{key}")
    return sorted(set(v))
