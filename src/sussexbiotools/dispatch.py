# Copied from the sussexbiotools platform at commit 4a4072f. Do not edit.
"""Sending a run to another machine.

The web app runs on cubeb and does no heavy work itself. A tool that needs a
GPU or a program cubeb lacks is run on a compute host (rowan to begin with):
cubeb copies the run folder to the host's scratch, starts ``sussexbiotools
execute`` there as a detached process, polls it over SSH, and copies the
outputs back. The run folder and its manifest remain the single history, on
cubeb.

Everything a remote run needs goes in one self-contained folder: inputs taken
from earlier runs (``@run`` references) are materialised into ``inputs/`` and
the pushed manifest is rewritten to point at them, so the compute host needs no
other run folders.

The SSH/rsync calls go through a small :class:`Transport` so the dispatch and
poll logic can be unit-tested with a fake that operates on a local directory,
with no real remote.
"""

from __future__ import annotations

import hmac
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import runs
from .registry import ToolSpec

# The server-side secret that gates expensive (GPU) tools. It lives in the
# root-only settings file, is loaded into the web app's environment, and is
# scrubbed from any tool's environment (see runs.run_env). Dispatch, not tool
# code, checks it.
GPU_PASSWORD_ENV = "SUSSEXBIOTOOLS_GPU_PASSWORD"

LOCAL = "local"


class DispatchError(RuntimeError):
    """A run could not be sent to, or collected from, a compute host."""


@dataclass(frozen=True)
class Host:
    """A compute host. ``ssh is None`` marks the implicit local host."""

    name: str
    ssh: str | None = None
    scratch: str = ""
    cpus: int = 1
    gpus: tuple[int, ...] = ()
    programs: tuple[str, ...] = ()

    @property
    def is_local(self) -> bool:
        return self.ssh is None


def hosts_path() -> Path:
    """`hosts.toml`: the ``SUSSEXBIOTOOLS_HOSTS`` override, else the repo root."""
    env = os.environ.get("SUSSEXBIOTOOLS_HOSTS")
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[2] / "hosts.toml"


def load_hosts(path: Path | None = None) -> dict[str, Host]:
    """Read the host table. The local host is always present, listed or not."""
    hosts: dict[str, Host] = {LOCAL: Host(LOCAL)}
    path = path or hosts_path()
    if path.is_file():
        data = tomllib.loads(path.read_text())
        for name, cfg in (data.get("hosts") or {}).items():
            hosts[name] = Host(
                name=name,
                ssh=cfg.get("ssh") if name != LOCAL else None,
                scratch=cfg.get("scratch", ""),
                cpus=int(cfg.get("cpus", 1)),
                gpus=tuple(cfg.get("gpus", ())),
                programs=tuple(cfg.get("programs", ())),
            )
    return hosts


# --------------------------------------------------------------------------
# which hosts can run a tool
# --------------------------------------------------------------------------


def host_meets(host: Host, spec: ToolSpec) -> tuple[bool, str]:
    """Does ``host`` satisfy the tool's hard needs (GPUs, programs)?

    CPUs are a hint, not a gate (there is no queue). The local host declares no
    GPUs or programs, so GPU/program tools fall through to a compute host.
    """
    if spec.gpus > len(host.gpus):
        return False, f"needs {spec.gpus} GPU(s), {host.name} has {len(host.gpus)}"
    missing = [p for p in spec.programs if p not in host.programs]
    if missing:
        return False, f"{host.name} lacks program(s): {', '.join(missing)}"
    return True, ""


def hosts_for(spec: ToolSpec, hosts: dict[str, Host] | None = None) -> list[str]:
    """Names of the hosts that can run the tool, the local host first."""
    hosts = hosts or load_hosts()
    ok = [n for n, h in hosts.items() if host_meets(h, spec)[0]]
    ok.sort(key=lambda n: (n != LOCAL, n))
    return ok


def default_host(spec: ToolSpec, hosts: dict[str, Host] | None = None) -> str:
    """The tool's preferred host if it qualifies, else the first that does."""
    hosts = hosts or load_hosts()
    want = spec.host or LOCAL
    if want in hosts and host_meets(hosts[want], spec)[0]:
        return want
    ok = hosts_for(spec, hosts)
    return ok[0] if ok else LOCAL


# --------------------------------------------------------------------------
# the password gate
# --------------------------------------------------------------------------


def check_password(spec: ToolSpec, password: str | None) -> None:
    """Refuse a gated tool unless the supplied password matches the server secret.

    Raises before anything is copied or started. The password is never stored
    in the manifest or passed to the tool.
    """
    if not spec.gated:
        return
    secret = os.environ.get(GPU_PASSWORD_ENV)
    if not secret:
        raise DispatchError(
            f"{spec.id} needs a password, but the server has no {GPU_PASSWORD_ENV} set"
        )
    if not password or not hmac.compare_digest(password, secret):
        raise DispatchError("wrong or missing password for this tool")


# --------------------------------------------------------------------------
# transport: the SSH/rsync calls, behind an interface a test can fake
# --------------------------------------------------------------------------


class Transport:
    """How dispatch reaches a compute host. Overridden by a fake in tests."""

    def __init__(self, host: Host):
        self.host = host

    def _remote(self, run_id: str) -> str:
        return str(Path(self.host.scratch) / run_id)

    def version(self) -> str:
        """The code version installed on the host (its git commit)."""
        out = self._ssh(["sussexbiotools", "version"])
        return out.strip()

    def push(self, staged: Path, run_id: str) -> None:
        """Copy a self-contained run folder to the host's scratch."""
        self._ssh(["mkdir", "-p", self.host.scratch])
        self._rsync(f"{staged}/", f"{self.host.ssh}:{self._remote(run_id)}/")

    def start(self, run_id: str) -> int:
        """Start ``sussexbiotools execute`` detached on the host; return its PID."""
        remote = self._remote(run_id)
        cmd = (
            f"cd {shlex.quote(remote)} && "
            f"SUSSEXBIOTOOLS_RUNS={shlex.quote(self.host.scratch)} "
            f"setsid sussexbiotools execute {shlex.quote(run_id)} "
            f">> log.txt 2>&1 < /dev/null & echo $!"
        )
        return int(self._ssh(["bash", "-lc", cmd]).strip())

    def alive(self, pid: int) -> bool:
        try:
            self._ssh(["kill", "-0", str(pid)])
            return True
        except DispatchError:
            return False

    def collect(self, run_id: str, folder: Path) -> None:
        """Copy the finished run folder back over the local one."""
        self._rsync(f"{self.host.ssh}:{self._remote(run_id)}/", f"{folder}/")

    def clean(self, run_id: str) -> None:
        self._ssh(["rm", "-rf", self._remote(run_id)])

    # -- the actual commands ------------------------------------------------
    def _ssh(self, argv: list[str]) -> str:
        proc = subprocess.run(["ssh", self.host.ssh, *argv], capture_output=True, text=True)
        if proc.returncode != 0:
            raise DispatchError(f"ssh {self.host.name}: {proc.stderr.strip()}")
        return proc.stdout

    def _rsync(self, src: str, dst: str) -> None:
        proc = subprocess.run(["rsync", "-a", "--delete", src, dst], capture_output=True, text=True)
        if proc.returncode != 0:
            raise DispatchError(f"rsync to/from {self.host.name}: {proc.stderr.strip()}")


# --------------------------------------------------------------------------
# dispatch and poll
# --------------------------------------------------------------------------


def _stage_for_remote(run_id: str, staging: Path) -> None:
    """Build a self-contained copy of the run folder for a compute host.

    Every input (including ``@run`` references to earlier runs) is copied into
    ``inputs/`` and the manifest is rewritten to point at the local copy, so the
    host needs no other run folders. The manifest status is left ``queued`` so
    the remote ``execute`` accepts it; the real (local) manifest tracks dispatch.
    """
    folder = runs.runs_dir() / run_id
    shutil.copytree(folder, staging, dirs_exist_ok=True)
    (staging / "outputs").mkdir(exist_ok=True)
    m = json.loads((staging / runs.MANIFEST).read_text())
    for name, entry in m["inputs"].items():
        src = runs.input_path(run_id, entry)
        dest_rel = f"inputs/{Path(entry['file']).name}"
        dest = staging / dest_rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if src.resolve() != dest.resolve():
            shutil.copy2(src, dest)
        m["inputs"][name] = {**entry, "from_run": None, "file": dest_rel}
    m["status"] = "queued"
    (staging / runs.MANIFEST).write_text(json.dumps(m, indent=2) + "\n")


def start(
    run_id: str,
    host_name: str | None = None,
    password: str | None = None,
    transport: Transport | None = None,
) -> str:
    """Start a queued run on the chosen host (its default if unnamed).

    Local host: run in place (the existing detached process). Remote host:
    dispatch over SSH. Returns the host name the run went to. This is the single
    entry point the CLI and web use to start a run.
    """
    spec = runs.get_tool(runs.read_manifest(run_id)["tool"])
    hosts = load_hosts()
    name = host_name or default_host(spec, hosts)
    host = hosts.get(name)
    if host is None:
        raise DispatchError(f"no such host {name!r}; known: {', '.join(sorted(hosts))}")
    ok, why = host_meets(host, spec)
    if not ok:
        raise DispatchError(f"{spec.id} cannot run on {name}: {why}")
    if host.is_local:
        check_password(spec, password)
        runs.launch(run_id)
    else:
        dispatch(run_id, host, password=password, transport=transport)
    return name


def dispatch(
    run_id: str,
    host: Host,
    password: str | None = None,
    transport: Transport | None = None,
) -> None:
    """Send a queued run to a compute host and record it as ``dispatched``.

    Refuses unless the host runs the same code version (a mismatch would run the
    tool's code against a different contract). Collecting the result is poll()'s
    job.
    """
    spec = runs.get_tool(runs.read_manifest(run_id)["tool"])
    check_password(spec, password)
    tr = transport or Transport(host)

    want = runs.code_version()
    if want == "unknown" or want.endswith("-dirty"):
        raise DispatchError(f"refusing to dispatch at code version {want!r}: commit first")
    have = tr.version()
    if have != want:
        raise DispatchError(
            f"{host.name} runs code version {have!r}, this cubeb is {want!r}; "
            "update the host to the same commit before dispatching"
        )

    # Stage in a temp dir OUTSIDE the runs tree: staging inside the run folder
    # would make copytree recurse into its own destination.
    staging = Path(tempfile.mkdtemp(prefix=f"sbt-stage-{run_id}-"))
    try:
        _stage_for_remote(run_id, staging)
        tr.push(staging, run_id)
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    pid = tr.start(run_id)
    m = runs.read_manifest(run_id)
    m.update(
        status="dispatched",
        host=host.name,
        started=runs.now(),
        remote={"scratch": host.scratch, "pid": pid},
        pid=None,  # pid is on the host, not this machine; kept under "remote"
    )
    runs.write_manifest(m)


def poll(run_id: str, transport: Transport | None = None) -> dict[str, Any]:
    """Check a dispatched run; collect it when the remote process has ended.

    Returns the (possibly updated) manifest. Safe to call repeatedly.
    """
    m = runs.read_manifest(run_id)
    if m["status"] != "dispatched" or not m.get("remote"):
        return m
    hosts = load_hosts()
    host = hosts.get(m["host"])
    if host is None:
        return m
    tr = transport or Transport(host)
    if tr.alive(m["remote"]["pid"]):
        return m

    # The process has gone: copy the finished folder back. The remote manifest
    # carries the real outcome (succeeded/failed, outputs) written by execute().
    folder = runs.runs_dir() / run_id
    tr.collect(run_id, folder)
    final = runs.read_manifest(run_id)
    if final["status"] in ("succeeded", "failed"):
        for out in final.get("outputs", {}).values():
            path = folder / "outputs" / out["file"]
            if path.is_file():
                path.chmod(0o444)
    else:
        final.update(
            status="failed",
            error="the remote process ended without finishing (killed, or the host restarted)",
            finished=runs.now(),
        )
        runs.write_manifest(final)
    try:
        tr.clean(run_id)
    except DispatchError:
        pass  # scratch left behind is harmless; do not fail the run over it
    return final


def poll_active(transport: Transport | None = None) -> list[str]:
    """Poll every dispatched run; return the ids that reached a terminal state."""
    done = []
    for m in runs.list_runs():
        if m["status"] == "dispatched":
            after = poll(m["id"], transport=transport)
            if after["status"] in ("succeeded", "failed"):
                done.append(m["id"])
    return done
