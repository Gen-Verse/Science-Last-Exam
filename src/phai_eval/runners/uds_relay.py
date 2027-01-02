"""Trial-private Unix-domain socket relay plumbing for network-isolated containers.

Why: tasks whose ``main`` service runs with ``network_mode: none`` or solely on
``internal: true`` Compose networks have no route to Docker's default bridge
gateway, so in-container agents cannot reach the host TCP ``ModelRelay``.
Binding the per-trial ``ModelRelay`` onto a host-private Unix-domain socket and
bind-mounting its directory read-only into ``main`` lets an in-container
loopback-to-UDS bridge expose ``http://127.0.0.1:<port>`` with zero TCP routes
added and zero relaxation of container network isolation.
"""

from __future__ import annotations

import os
import shlex
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from phai_eval.relay.server import LOOPBACK

UDS_CONTAINER_DIR = str(PurePosixPath("/", "run", "phai-eval"))
UDS_SOCKET_NAME = "model.sock"
UDS_CONTAINER_SOCKET = f"{UDS_CONTAINER_DIR}/{UDS_SOCKET_NAME}"
UDS_BRIDGE_URL = "http://127.0.0.1:47891"
UDS_BRIDGE_PORT = urlsplit(UDS_BRIDGE_URL).port

# Pure Python stdlib TCP-loopback -> Unix-domain socket stream bridge.
# Runs with ``python3 -B -u -c`` so read-only, cap_drop=ALL, non-root containers
# need zero rootfs writes, zero extra packages, and stream SSE unbuffered.
BRIDGE_SCRIPT = """
import asyncio, signal, socket, sys

port, sock_path = int(sys.argv[1]), sys.argv[2]

async def pipe(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
    except OSError:
        pass

async def handle(client_reader, client_writer):
    sock = client_writer.get_extra_info("socket")
    if sock is not None:
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
    try:
        uds_reader, uds_writer = await asyncio.open_unix_connection(sock_path)
    except OSError:
        client_writer.close()
        return
    try:
        await asyncio.gather(pipe(client_reader, uds_writer), pipe(uds_reader, client_writer))
    finally:
        uds_writer.close()
        client_writer.close()

async def main():
    server = await asyncio.start_server(handle, "{LOOPBACK}", port)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    async with server:
        await stop.wait()

asyncio.run(main())
""".strip().format(LOOPBACK=LOOPBACK)


@dataclass(frozen=True)
class UdsRelayDir:
    """Host-private 0700 parent shielding a 0711 mount dir for one trial socket.

    Keeping ``parent`` at 0700 blocks other host users while ``mount_dir``
    (0711) and ``model.sock`` (0666) remain connectable via a read-only bind
    mount from any non-root UID inside the single trial's ``main`` container.
    """

    parent: Path
    mount_dir: Path
    socket_path: Path

    @classmethod
    def create(cls) -> UdsRelayDir:
        # Darwin's sun_path is smaller than Linux's. A user-selected TMPDIR
        # can exhaust either buffer before the socket filename is appended.
        prefix = "phai-mr-"
        parent = Path(tempfile.mkdtemp(prefix=prefix))
        if len(os.fsencode(parent / "s" / UDS_SOCKET_NAME)) >= 104:
            parent.rmdir()
            parent = Path(tempfile.mkdtemp(prefix=prefix, dir="/tmp"))
        mount_dir = parent / "s"
        try:
            parent.chmod(0o700)
            mount_dir.mkdir(mode=0o711)
            mount_dir.chmod(0o711)
        except BaseException:
            shutil.rmtree(parent, ignore_errors=True)
            raise
        return cls(parent=parent, mount_dir=mount_dir, socket_path=mount_dir / UDS_SOCKET_NAME)

    def cleanup(self) -> None:
        shutil.rmtree(self.parent, ignore_errors=True)


def bridge_start_command(port: int = UDS_BRIDGE_PORT, sock_path: str = UDS_CONTAINER_SOCKET) -> str:
    """POSIX sh command starting the loopback->UDS bridge and waiting for readiness."""
    script = shlex.quote(BRIDGE_SCRIPT)
    sock = shlex.quote(sock_path)
    probe = shlex.quote(
        "import socket, sys, time\n"
        "deadline = time.monotonic() + 5.0\n"
        "while time.monotonic() < deadline:\n"
        "    try:\n"
        "        s = socket.create_connection((sys.argv[2], int(sys.argv[1])), 0.5)\n"
        "        s.close()\n"
        "        sys.exit(0)\n"
        "    except OSError:\n"
        "        time.sleep(0.05)\n"
        "sys.exit(1)\n"
    )
    null = str(PurePosixPath("/", "dev", "null"))
    return (
        f"if command -v python3 >{null} 2>&1; then "
        f"(python3 -B -u -c {script} {int(port)} {sock} <{null} >{null} 2>&1 &); "
        f"python3 -B -c {probe} {int(port)} {LOOPBACK}; "
        f"elif command -v socat >{null} 2>&1; then "
        f"(socat TCP-LISTEN:{int(port)},bind={LOOPBACK},reuseaddr,fork "
        f"UNIX-CONNECT:{sock} <{null} >{null} 2>&1 &); "
        "sleep 0.2; "
        "else echo 'isolated model relay requires python3 or socat in main' >&2; exit 127; fi"
    )


async def start_container_bridge(
    environment, port: int = UDS_BRIDGE_PORT, sock_path: str = UDS_CONTAINER_SOCKET
) -> None:
    """Start the in-container loopback->UDS forwarder on ``main`` and verify readiness."""
    command = "sh -ec " + shlex.quote(bridge_start_command(port, sock_path))
    result = await environment.exec(command=command, timeout_sec=15)
    if result.return_code:
        raise RuntimeError("isolated_model_relay_bridge_failed")
