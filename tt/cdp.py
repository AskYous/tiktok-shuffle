"""Tiny CDP client over a hand-rolled WebSocket (stdlib only).

Chrome's --remote-debugging-pipe needs fds the child keeps dropping, so we use
--remote-debugging-port plus the browser-level WebSocket endpoint instead.
"""
import base64
import json
import os
import socket
import struct
import subprocess
import time
import urllib.request

CHROME = os.environ.get("CHROME_BIN", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")


class WS:
    def __init__(self, url, timeout=30):
        assert url.startswith("ws://")
        host_port, path = url[5:].split("/", 1)
        host, port = host_port.split(":")
        self.sock = socket.create_connection((host, int(port)), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            f"GET /{path} HTTP/1.1\r\nHost: {host_port}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += self.sock.recv(4096)
        if b"101" not in buf.split(b"\r\n")[0]:
            raise RuntimeError("ws handshake failed: " + buf[:200].decode(errors="replace"))
        self.buf = buf.split(b"\r\n\r\n", 1)[1]

    def send(self, text):
        data = text.encode()
        header = bytearray([0x81])
        n = len(data)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        mask = os.urandom(4)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(bytes(header) + masked)

    def _read_exact(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise RuntimeError("ws closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv(self):
        while True:
            b1, b2 = self._read_exact(2)
            opcode = b1 & 0x0F
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._read_exact(8))[0]
            payload = self._read_exact(length) if length else b""
            if opcode == 0x1:
                return payload.decode()
            if opcode == 0x8:
                raise RuntimeError("ws close frame")
            # ignore ping/pong/continuation

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


class Browser:
    def __init__(self, profile_dir, port=9333, headless=False, extra_args=None):
        self.port = port
        args = [
            CHROME,
            f"--user-data-dir={profile_dir}",
            f"--remote-debugging-port={port}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-timer-throttling",
            "--disable-blink-features=AutomationControlled",
            f"--user-agent={os.environ.get('CHROME_UA', 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36')}",
        ]
        if headless:
            args.append("--headless=new")
        if os.environ.get("CHROME_NO_SANDBOX") == "1":
            args += ["--no-sandbox", "--disable-dev-shm-usage"]
        if extra_args:
            args += extra_args
        self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.ws = None
        self.next_id = 1
        self.events = []
        for _ in range(100):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=0.5) as r:
                    info = json.load(r)
                self.ws = WS(info["webSocketDebuggerUrl"])
                break
            except Exception:
                time.sleep(0.2)
        if not self.ws:
            raise RuntimeError("chrome devtools endpoint never came up")

    def call(self, method, params=None, session=None, timeout=180):
        self.next_id += 1
        mid = self.next_id
        msg = {"id": mid, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        self.ws.send(json.dumps(msg))
        end = time.time() + timeout
        while time.time() < end:
            raw = self.ws.recv()
            data = json.loads(raw)
            if data.get("id") != mid:
                self.events.append(data)
            if data.get("id") == mid:
                if "error" in data:
                    raise RuntimeError(str(data["error"])[:300])
                return data.get("result", {})
        raise TimeoutError(method)

    def new_tab(self, url="about:blank"):
        res = self.call("Target.createTarget", {"url": url})
        tid = res["targetId"]
        sess = self.call("Target.attachToTarget", {"targetId": tid, "flatten": True})["sessionId"]
        return tid, sess

    def eval(self, session, expression, await_promise=False, timeout=180):
        res = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "awaitPromise": await_promise,
                "returnByValue": True,
                "userGesture": True,
                "allowUnsafeEvalBlockedByCSP": True,
            },
            session=session,
            timeout=timeout,
        )
        if res.get("exceptionDetails"):
            ex = res["exceptionDetails"]
            raise RuntimeError((ex.get("text") or "js error") + " " + str(ex.get("exception", {}).get("description", ""))[:400])
        return res.get("result", {}).get("value")

    def close(self):
        try:
            self.call("Browser.close", timeout=5)
        except Exception:
            pass
        try:
            self.proc.terminate()
        except Exception:
            pass


if __name__ == "__main__":
    import sys
    prof = sys.argv[1]
    b = Browser(prof, headless="--headless" in sys.argv)
    tid, sess = b.new_tab("https://example.com")
    time.sleep(2)
    print("title:", b.eval(sess, "document.title"))
    b.close()
