"""The workspace end to end, with real tmux and a real relay (m-ws-e2e, #333).

One process runs the whole path of technical design 4.15: a state.db commit,
the contract relay (relay.run on a Unix socket), contract.follow, the
application of app.build with real tmux, and the server behind TLS on a
loopback port. A WebSocket client registers, connects, opens a real pane,
takes it and types into it. The tests check that each step works and measure
the commit-to-device latency (target p95 250ms), the terminal input round
trip and the idle CPU. The bounds asserted here are loose limits against a
broken path, not the targets; every test prints its measurement as one JSON
line starting with MEASURE, which `pytest -s` shows.

Two departures from the service, both decided on 2026-12-11:

- serve() binds only Tailscale addresses, so the test builds the listener
  itself on 127.0.0.1 with server.make_ssl_context, and a fake whois maps the
  loopback peer to an allowed device (Server(whois=...)).
- Input stays closed until SEED_INPUT_ACCEPTED has acceptance evidence on a
  real Claude screen, so the input test sets it for that test only.

The gate sandbox denies creating the tmux and relay sockets and binding a port
(measured 2026-12-11), so every test skips inside a sandbox, like
tests/gate/test_sandbox_real.py. The main agent runs this file outside the
sandbox after the sandboxed suite (CLAUDE.md, Sandboxed checks in the hub).
"""

import asyncio
import base64
import contextlib
import json
import os
import random
import resource
import shutil
import ssl
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from rota import relay, store
from rota.models import Effort, Grade, Lane, Task, TaskState
from rota.workspace import app, auth, contract, server, terminal
from rota.workspace import tmux as wtmux
from rota.workspace import websocket as ws
from rota.workspace.terminal import decode_frame
from sandbox_env import inside_sandbox
from test_server import HOST, NODE, SERVER_MESSAGES, FakeWhois, hello, write_allow
from test_websocket import KEY, client_frame

TARGET = "e2e"
SESSION = f"rota-{TARGET}"
LOOPBACK = "127.0.0.1"
ORIGIN = server.expected_origin(HOST, 8443)
STEP_TIMEOUT = 10.0
COMMITS = 20
KEYS = 30
IDLE_SECONDS = 10.0
# Loose limits against a broken path. The targets are lower (commit p95 250ms).
COMMIT_P95_LIMIT = 1.0
INPUT_P95_LIMIT = 1.0
IDLE_CPU_LIMIT = 0.25
OPENSSL = "/usr/bin/openssl"


def _skip_reason() -> str | None:
    if sys.platform != "darwin":
        return "the workspace runs only on macOS"
    if inside_sandbox():
        return "already inside a sandbox, where tmux and the relay cannot open sockets"
    if shutil.which("tmux") is None:
        return "tmux is not installed"
    return None


@pytest.fixture(autouse=True)
def outside_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    reason = _skip_reason()
    if reason is not None:
        pytest.skip(reason)
    # A test run from a tmux pane must not hand the pane's tmux to the server.
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)


def measure(name: str, **values: object) -> None:
    print("MEASURE " + json.dumps({"test": name, **values}, sort_keys=True))


def p95(samples: list[float]) -> float:
    return statistics.quantiles(samples, n=20, method="inclusive")[-1]


def summary(samples: list[float]) -> dict[str, float]:
    return {
        "n": len(samples),
        "p50_ms": round(statistics.median(samples) * 1000, 1),
        "p95_ms": round(p95(samples) * 1000, 1),
        "max_ms": round(max(samples) * 1000, 1),
    }


# --- the stack ------------------------------------------------------------------------


@pytest.fixture
def short_dir() -> Iterator[Path]:
    """A directory with a path short enough for Unix sockets (104 bytes on macOS)."""
    path = Path(tempfile.mkdtemp(prefix="rwe2e-", dir="/tmp")).resolve()
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def make_task(task_id: str) -> Task:
    at = "2026-12-11T00:00:00+00:00"
    return Task(
        id=task_id,
        target=TARGET,
        title=f"title {task_id}",
        grade=Grade.L2,
        lane=Lane.C,
        model="sonnet",
        effort=Effort.MEDIUM,
        state=TaskState.QUEUED,
        timeout_sec=300,
        created_at=at,
        updated_at=at,
    )


def make_cert(directory: Path) -> tuple[Path, Path]:
    cert, key = directory / "cert.pem", directory / "key.pem"
    subprocess.run(
        [
            OPENSSL,
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:prime256v1",
            "-nodes",
            "-days",
            "1",
            "-subj",
            f"/CN={HOST}",
            "-addext",
            f"subjectAltName=DNS:{HOST}",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return cert, key


def start_tmux(tmux: Path, socket: Path) -> None:
    """Start a tmux server with one pane running cat, outside the fixed commands."""
    subprocess.run(
        [
            str(tmux),
            "-f",
            "/dev/null",
            "-S",
            str(socket),
            "new-session",
            "-d",
            "-s",
            SESSION,
            "-n",
            "main",
            "-x",
            "80",
            "-y",
            "24",
            "/bin/cat",
        ],
        check=True,
        capture_output=True,
        timeout=10,
        env={k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")},
    )


def kill_tmux(tmux: Path, socket: Path) -> None:
    subprocess.run(
        [str(tmux), "-S", str(socket), "kill-server"],
        capture_output=True,
        timeout=10,
    )


def fake_roadmap(conn: object, target: str) -> dict[str, object]:
    return {"target": target}


@dataclass
class Device:
    """A WebSocket client over TLS that keeps every message it reads."""

    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    messages: list[dict[str, object]] = field(default_factory=list)
    frames: list[tuple[dict[str, object], bytes, float]] = field(default_factory=list)

    async def send_json(self, message: dict[str, object]) -> None:
        self.writer.write(client_frame(ws.Opcode.TEXT, json.dumps(message).encode()))
        await self.writer.drain()

    async def _frame(self) -> tuple[int, bytes]:
        b0, b1 = await self.reader.readexactly(2)
        assert b0 & 0x80, "server sent a fragment"
        assert b1 & 0x80 == 0, "server frame is masked"
        n = b1 & 0x7F
        if n == 126:
            n = int.from_bytes(await self.reader.readexactly(2), "big")
        elif n == 127:
            n = int.from_bytes(await self.reader.readexactly(8), "big")
        return b0 & 0x0F, await self.reader.readexactly(n)

    async def read_one(self) -> None:
        """Read one frame: keep a JSON message, or keep and acknowledge output."""
        opcode, payload = await self._frame()
        at = time.perf_counter()
        if opcode == ws.Opcode.TEXT:
            message = json.loads(payload.decode("utf-8"))
            SERVER_MESSAGES.validate(message)
            self.messages.append(message)
        elif opcode == ws.Opcode.BINARY:
            header, data = decode_frame(payload)
            self.frames.append((header, data, at))
            await self.send_json(
                {
                    "type": "term_ack",
                    "instance": header["instance"],
                    "out_gen": header["out_gen"],
                    "applied": int(header["offset"]) + len(data),  # type: ignore[call-overload]
                }
            )
        else:
            raise AssertionError(f"unexpected opcode {opcode}: {payload!r}")

    async def until(
        self, found: Callable[[], object], timeout: float = STEP_TIMEOUT
    ) -> object:
        """Read frames until found() returns something truthy, and return it."""
        async with asyncio.timeout(timeout):
            while True:
                value = found()
                if value:
                    return value
                await self.read_one()

    def message(
        self, kind: str, start: int = 0, **match: object
    ) -> dict[str, object] | None:
        for message in self.messages[start:]:
            if message["type"] == kind and all(
                message.get(k) == v for k, v in match.items()
            ):
                return message
        return None

    def output_since(self, start: int) -> bytes:
        return b"".join(data for _, data, _ in self.frames[start:])


@dataclass
class Stack:
    commit: Callable[[str], None]
    device: Device
    app: app.WorkspaceApp


@contextlib.asynccontextmanager
async def running(base: Path) -> AsyncIterator[Stack]:
    """Run the relay, follower, application and server; connect one device."""
    home = base / "home"
    home.mkdir()
    db_path = home / "state.db"
    writer = store.connect(db_path)
    holder = relay.open_readonly(db_path)
    relay_dir = base / "relay"
    relay_socket = relay_dir / relay.SOCKET_NAME
    tmux_path = Path(shutil.which("tmux") or "tmux").resolve()
    tmux_socket = base / "tmux.sock"
    state_dir = base / "ws"
    state_dir.mkdir(mode=0o700)
    allow = base / "devices.json"
    write_allow(allow, (NODE, "e2e", "input"))
    cert, key = make_cert(base)

    def commit(task_id: str) -> None:
        with store.transaction(writer):
            store.insert_task(writer, make_task(task_id))

    start_tmux(tmux_path, tmux_socket)
    wtmux.Tmux(tmux_path, tmux_socket).setup()

    relay_dir.mkdir(mode=0o700)
    watcher = relay.Watcher(
        holder,
        relay.Relay(relay.next_generation(relay_dir)),
        rota_home=home,
        targets=[TARGET],
        roadmap=fake_roadmap,
        versions=lambda: {"agents": {}},
        version_files=[home / "agents.json", home / "latest.json"],
    )
    relay_server = relay.RelayServer(watcher.relay)
    workspace_app, view = app.build(
        app.AppConfig(
            tmux=tmux_path,
            tmux_socket=tmux_socket,
            relay_socket=relay_socket,
            state_dir=state_dir,
        )
    )
    srv = server.Server(
        origin=ORIGIN,
        whois=FakeWhois({LOOPBACK: NODE}),
        allow_list=auth.AllowListFile(allow),
        app=workspace_app,
    )
    listener = await asyncio.start_server(
        srv.handle,
        host=LOOPBACK,
        port=0,
        ssl=server.make_ssl_context(cert, key),
    )
    port = listener.sockets[0].getsockname()[1]
    stop = asyncio.Event()
    tasks: list[asyncio.Task[None]] = []
    device: Device | None = None
    try:
        tasks.append(
            asyncio.create_task(relay.run(relay_dir, relay_server, watcher, stop=stop))
        )
        async with asyncio.timeout(STEP_TIMEOUT):
            while not relay_socket.exists():
                await asyncio.sleep(0.01)
        tasks.append(
            asyncio.create_task(
                contract.follow(
                    relay_socket, view, workspace_app.on_contract, stop=stop
                )
            )
        )
        tasks.append(asyncio.create_task(workspace_app.run(stop)))
        tasks.append(asyncio.create_task(listener.serve_forever()))

        client_context = ssl.create_default_context(cafile=str(cert))
        reader, stream = await asyncio.open_connection(
            LOOPBACK, port, ssl=client_context, server_hostname=HOST, limit=1 << 22
        )
        device = Device(reader, stream)
        request = "\r\n".join(
            [
                "GET /ws HTTP/1.1",
                f"Host: {HOST}:8443",
                "Upgrade: websocket",
                "Connection: Upgrade",
                f"Sec-WebSocket-Key: {KEY}",
                "Sec-WebSocket-Version: 13",
                f"Origin: {ORIGIN}",
            ]
        )
        stream.write((request + "\r\n\r\n").encode())
        response = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), STEP_TIMEOUT)
        assert response.startswith(b"HTTP/1.1 101 "), response
        stream.write(client_frame(ws.Opcode.TEXT, hello().encode()))
        await stream.drain()
        yield Stack(commit, device, workspace_app)
    finally:
        stop.set()
        if device is not None:
            device.writer.transport.abort()
        listener.close()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for client in list(srv.connections.values()):
            client.end()
        for opened in list(workspace_app._open.values()):
            opened.terminal.stop()
        kill_tmux(tmux_path, tmux_socket)
        holder.close()
        writer.close()


async def connected(stack: Stack) -> dict[str, object]:
    """Wait for welcome, the contract connection and the listed pane; return it."""
    device = stack.device
    await device.until(lambda: device.message("welcome"))

    def terminals() -> list[object]:
        listed = stack.app.terminals().get(TARGET, [])
        if not listed:
            return []
        for message in device.messages:
            if message["type"] == "event" and message.get("kind") == "terminals":
                return message["terminals"]  # type: ignore[return-value]
            if message["type"] == "snapshot" and message.get("terminals", {}).get(  # type: ignore[union-attr]
                TARGET
            ):
                return message["terminals"][TARGET]  # type: ignore[index]
        return []

    def contract_up() -> bool:
        for message in device.messages:
            if message["type"] == "contract_snapshot" and message["connected"]:
                return True
            if message["type"] == "contract" and any(
                change["kind"] == "connection" and change["data"]["connected"]  # type: ignore[index]
                for change in message["changes"]  # type: ignore[union-attr]
            ):
                return True
        return False

    await device.until(contract_up)
    listed = await device.until(terminals)
    assert isinstance(listed, list) and len(listed) == 1
    pane = listed[0]
    assert pane["target"] == TARGET and pane["label"] == "main"
    assert pane["dead"] is False
    return pane


def run(base: Path, scenario: Callable[[Stack], object]) -> None:
    async def main() -> None:
        async with running(base) as stack:
            await scenario(stack)  # type: ignore[misc]

    asyncio.run(main())


# --- tests ----------------------------------------------------------------------------


def test_a_commit_reaches_the_device(short_dir: Path) -> None:
    samples: list[float] = []

    async def scenario(stack: Stack) -> None:
        await connected(stack)
        device = stack.device
        rng = random.Random(29)
        for n in range(COMMITS):
            task_id = f"e2e-{n}"
            start = len(device.messages)
            # Spread the commits over the relay's 200ms poll.
            await asyncio.sleep(rng.uniform(0.05, 0.35))
            sent = time.perf_counter()
            stack.commit(task_id)

            def arrived(start: int = start, task_id: str = task_id) -> bool:
                for message in device.messages[start:]:
                    if message["type"] != "contract":
                        continue
                    for change in message["changes"]:  # type: ignore[union-attr]
                        data = change["data"]
                        if change["kind"] == "status" and isinstance(data, dict):
                            ids = {row["id"] for row in data["tasks"]}
                            if task_id in ids:
                                return True
                return False

            await device.until(arrived)
            samples.append(time.perf_counter() - sent)

    run(short_dir, scenario)
    measure("commit_to_device", target_p95_ms=250, **summary(samples))
    assert len(samples) == COMMITS
    assert p95(samples) < COMMIT_P95_LIMIT


def test_input_reaches_the_pane_and_its_echo_the_device(
    short_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(terminal, "SEED_INPUT_ACCEPTED", True)
    samples: list[float] = []

    async def scenario(stack: Stack) -> None:
        pane = await connected(stack)
        device = stack.device
        instance = pane["instance"]
        await device.send_json(
            {"type": "term_open", "panel_id": "p-1", "instance": instance}
        )
        opened = await device.until(
            lambda: device.message("term_opened", instance=instance)
        )
        assert opened["alive"] is True  # type: ignore[index]
        await device.send_json(
            {"type": "term_take", "instance": instance, "request_id": "r-1"}
        )

        def owner_gen() -> int | None:
            for message in reversed(device.messages):
                if (
                    message["type"] == "term_status"
                    and message["instance"] == instance
                    and message["owner"].get("holder") == "you"  # type: ignore[union-attr]
                    and message["input"]["open"]  # type: ignore[index]
                ):
                    return message["owner"]["owner_gen"]  # type: ignore[index]
            return None

        gen = await device.until(owner_gen)
        for seq in range(1, KEYS + 1):
            marker = f"k{seq:03d}z".encode()
            frames = len(device.frames)
            results = len(device.messages)
            sent = time.perf_counter()
            await device.send_json(
                {
                    "type": "term_input",
                    "instance": instance,
                    "owner_gen": gen,
                    "seq": seq,
                    "data": base64.b64encode(marker + b"\r").decode(),
                }
            )
            await device.until(lambda m=marker, f=frames: m in device.output_since(f))
            samples.append(time.perf_counter() - sent)
            result = await device.until(
                lambda r=results, s=seq: device.message("input_result", r, seq=s)
            )
            assert result["result"] == "applied"  # type: ignore[index]

    run(short_dir, scenario)
    measure("input_round_trip", **summary(samples))
    assert len(samples) == KEYS
    assert p95(samples) < INPUT_P95_LIMIT


def test_an_idle_workspace_uses_little_cpu(short_dir: Path) -> None:
    result: dict[str, float] = {}

    async def scenario(stack: Stack) -> None:
        await connected(stack)
        device = stack.device
        before = resource.getrusage(resource.RUSAGE_SELF)
        children = resource.getrusage(resource.RUSAGE_CHILDREN)
        wall = time.perf_counter()
        # Keep reading so that nothing queues while idle; nothing should arrive.
        with contextlib.suppress(TimeoutError):
            await device.until(lambda: False, timeout=IDLE_SECONDS)
        elapsed = time.perf_counter() - wall
        after = resource.getrusage(resource.RUSAGE_SELF)
        children_after = resource.getrusage(resource.RUSAGE_CHILDREN)
        own = (after.ru_utime - before.ru_utime) + (after.ru_stime - before.ru_stime)
        spawned = (children_after.ru_utime - children.ru_utime) + (
            children_after.ru_stime - children.ru_stime
        )
        result.update(
            seconds=round(elapsed, 2),
            process_cpu=round(own / elapsed, 4),
            children_cpu=round(spawned / elapsed, 4),
        )

    run(short_dir, scenario)
    measure("idle_cpu", **result)
    assert result["process_cpu"] + result["children_cpu"] < IDLE_CPU_LIMIT
