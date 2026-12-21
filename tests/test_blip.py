"""Standard-library regression tests for the BLIP CLI core and menu."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from blip_cli.crypto import (  # noqa: E402
    Identity,
    load_identity,
    new_identity,
    save_identity,
    sign,
    verify,
)
from blip_cli.net import (  # noqa: E402
    Discovery,
    TcpInboxServer,
    send_message_to_peer,
)


def _free_udp_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


class CryptoTests(unittest.TestCase):
    def test_rfc8032_vector(self) -> None:
        seed = bytes.fromhex(
            "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"
        )
        public = bytes.fromhex(
            "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
        )
        signature = sign(seed, b"")
        self.assertTrue(verify(public, b"", signature))

    def test_identity_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "identity.json"
            identity = new_identity(7, "7")
            save_identity(path, identity)
            loaded = load_identity(path)
            self.assertEqual(loaded, identity)


class TransportTests(unittest.TestCase):
    def test_message_delivery(self) -> None:
        sender = new_identity(1, "A")
        receiver = new_identity(2, "B")
        received = []
        done = threading.Event()

        def on_frame(frame, metadata):
            received.append((frame, metadata))
            done.set()

        with TcpInboxServer(receiver, port=0, on_frame=on_frame) as server:
            result = send_message_to_peer(
                sender, 2, "127.0.0.1", server.bound_port, "hello", logger=None
            )
            self.assertTrue(result.handshaked)
            self.assertTrue(done.wait(2.0))
            frame, metadata = received[0]
            self.assertEqual(frame["type"], "message")
            self.assertEqual(frame["from"], 1)
            self.assertEqual(frame["text"], "hello")
            self.assertTrue(metadata["authenticated"])

    def test_discovery_over_loopback(self) -> None:
        udp_port = _free_udp_port()
        sender = new_identity(1, "A")
        receiver = new_identity(2, "B")

        with TcpInboxServer(receiver, port=0) as server:
            discovery = Discovery(
                receiver,
                udp_port=udp_port,
                tcp_port=server.bound_port,
                primary_ip="127.0.0.1",
                targets=["127.0.0.1"],
                receive=True,
            )
            discovery.start()
            try:
                with Discovery(
                    sender,
                    udp_port=udp_port,
                    tcp_port=42072,
                    primary_ip="127.0.0.1",
                    targets=["127.0.0.1"],
                    receive=True,
                ) as scanner:
                    peer = scanner.wait_for_peer(2, timeout=4.0)
                    self.assertIsNotNone(peer)
                    assert peer is not None
                    self.assertEqual(peer.blip_id, 2)
                    self.assertEqual(peer.tcp_port, server.bound_port)
            finally:
                discovery.stop()


class MenuTests(unittest.TestCase):
    def test_identity_is_kept_between_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, XDG_CONFIG_HOME=tmp, PYTHONUNBUFFERED="1")
            first = subprocess.run(
                [sys.executable, "menu.py"],
                cwd=ROOT,
                env=env,
                input="5\n6\n",
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=20,
            )
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertIn("Первая настройка", first.stdout)

            second = subprocess.run(
                [sys.executable, "menu.py"],
                cwd=ROOT,
                env=env,
                input="6\n",
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=20,
            )
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertNotIn("Первая настройка", second.stdout)

            identity_path = Path(tmp) / "blip-cli" / "identity.json"
            data = json.loads(identity_path.read_text(encoding="utf-8"))
            self.assertEqual(data["blipId"], 5)


if __name__ == "__main__":
    unittest.main()
