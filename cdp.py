"""Tiny CDP helper: pick a page target by URL substring, evaluate JS, listen to events."""
import json, time, queue, threading, urllib.request
from websockets.sync.client import connect


def targets():
    return json.load(urllib.request.urlopen("http://127.0.0.1:9222/json", timeout=5))


def page(substr):
    for t in targets():
        if t.get("type") == "page" and substr in (t.get("url") or ""):
            return t
    raise SystemExit(f"no page target matching {substr!r}")


class Client:
    def __init__(self, ws_url, max_size=64 * 1024 * 1024):
        self.ws = connect(ws_url, max_size=max_size)
        self.q = queue.Queue()
        self.events = []
        self.nid = 0
        self.lock = threading.Lock()
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        while True:
            try:
                m = json.loads(self.ws.recv(timeout=600))
            except Exception:
                return
            if "id" in m:
                self.q.put(m)
            else:
                self.events.append(m)

    def call(self, method, params=None, timeout=30):
        with self.lock:
            self.nid += 1
            mid = self.nid
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        end = time.time() + timeout
        while time.time() < end:
            try:
                m = self.q.get(timeout=0.2)
            except queue.Empty:
                continue
            if m.get("id") == mid:
                return m
        raise TimeoutError(method)

    def ev(self, expr, timeout=30):
        r = self.call("Runtime.evaluate", {"expression": expr, "returnByValue": True,
                                          "awaitPromise": True, "userGesture": True}, timeout)
        res = r.get("result", {})
        if res.get("exceptionDetails"):
            raise RuntimeError(json.dumps(res["exceptionDetails"], ensure_ascii=False)[:2000])
        return res.get("result", {}).get("value")

    def drain(self):
        out, self.events = self.events, []
        return out

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


def connect_page(substr):
    t = page(substr)
    c = Client(t["webSocketDebuggerUrl"])
    c.call("Runtime.enable")
    return c, t
