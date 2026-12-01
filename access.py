"""Phone access: opt-in LAN access with a pairing code.

Off by default: the dashboard only listens on 127.0.0.1. When turned on (and
the dashboard restarted) it also listens on the home network, and:
  * this PC (127.0.0.1) never needs a code;
  * any other device must be on a private network address and pair once with
    a 6-digit code shown on this PC (valid 5 minutes, 5 tries), which gives
    it a long random login cookie; paired devices can be removed in Settings;
  * the Host header must be this PC's own IP or localhost (no DNS names, so
    DNS rebinding can't reach it), and other websites stay blocked by the
    Origin / Sec-Fetch-Site checks;
  * managing access (codes, devices, the on/off switch) is only possible
    from this PC.
Traffic on the home network is plain HTTP.
"""
import hashlib
import ipaddress
import secrets
import socket
import threading
import time

COOKIE = "pshd_session"
CODE_TTL = 300
CODE_TRIES = 5


def _private(addr):
    try:
        a = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return a.is_private and not a.is_unspecified


def local_ips():
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    return sorted(ip for ip in ips if _private(ip) and not ipaddress.ip_address(ip).is_loopback)


class Access:
    def __init__(self, port, sessions_path, read_json, write_json):
        self.port = port
        self.path = sessions_path
        self.read_json, self.write_json = read_json, write_json
        self.lock = threading.Lock()
        self.code = None            # {"code", "expires", "tries"}
        self.bound_lan = False      # set by main() when listening on all interfaces
        self._ips = (0, [])

    # ---------------------------------------------------------- addresses
    def ips(self):
        t, ips = self._ips
        if time.time() - t > 30:                 # adapters can change (Wi-Fi, VPN)
            ips = local_ips()
            self._ips = (time.time(), ips)
        return ips

    def host_ok(self, host):
        if host in (f"127.0.0.1:{self.port}", f"localhost:{self.port}"):
            return True
        if not self.bound_lan:
            return False
        h, _, p = host.rpartition(":")
        return p == str(self.port) and h in self.ips()

    def urls(self):
        return [f"http://{ip}:{self.port}" for ip in self.ips()]

    @staticmethod
    def is_local(remote):
        return remote in ("127.0.0.1", "::1")

    @staticmethod
    def remote_allowed(remote):
        return _private(remote)

    # ---------------------------------------------------------- pairing
    def new_code(self):
        with self.lock:
            self.code = {"code": f"{secrets.randbelow(1_000_000):06d}", "expires": time.time() + CODE_TTL, "tries": 0}
            return dict(self.code)

    def current_code(self):
        with self.lock:
            c = self.code
            if c and time.time() < c["expires"] and c["tries"] < CODE_TRIES:
                return dict(c)
            return None

    def pair(self, code, name):
        with self.lock:
            c = self.code
            if not c or time.time() >= c["expires"] or c["tries"] >= CODE_TRIES:
                self.code = None
                return None, "no pairing code is active. Make a new one in Settings on the PC."
            if not secrets.compare_digest(str(code).strip(), c["code"]):
                c["tries"] += 1
                left = CODE_TRIES - c["tries"]
                if left <= 0:
                    self.code = None
                    return None, "too many wrong codes. Make a new one in Settings on the PC."
                return None, f"wrong code ({left} tr{'ies' if left != 1 else 'y'} left)"
            self.code = None                       # one code, one device
            token = secrets.token_urlsafe(32)
            sessions = self._load()
            sessions.append({"id": secrets.token_hex(4), "hash": self._hash(token), "name": str(name)[:80],
                             "created": time.strftime("%Y-%m-%dT%H:%M:%S"), "last": time.strftime("%Y-%m-%dT%H:%M:%S")})
            self.write_json(self.path, sessions)
            return token, None

    # ---------------------------------------------------------- sessions
    @staticmethod
    def _hash(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def _load(self):
        d = self.read_json(self.path, [], expect=list)
        return [s for s in d if isinstance(s, dict) and "hash" in s]

    def valid(self, token):
        if not token:
            return False
        h = self._hash(token)
        with self.lock:
            sessions = self._load()
            for s in sessions:
                if secrets.compare_digest(s["hash"], h):
                    now = time.strftime("%Y-%m-%dT%H:%M:%S")
                    if s.get("last", "")[:16] != now[:16]:          # note use, at most once a minute
                        s["last"] = now
                        self.write_json(self.path, sessions)
                    return True
        return False

    def devices(self):
        return [{k: s.get(k) for k in ("id", "name", "created", "last")} for s in self._load()]

    def remove(self, sid):
        with self.lock:
            sessions = [s for s in self._load() if s.get("id") != sid]
            self.write_json(self.path, sessions)


PAIR_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Pair with PS Homebrew Dashboard</title>
<style>body{margin:0;font:16px system-ui,sans-serif;background:#0b0f17;color:#e6edf6;display:flex;min-height:100vh;
align-items:center;justify-content:center;padding:16px;box-sizing:border-box}
.c{background:#121826;border:1px solid #1f2a3c;border-radius:14px;padding:24px;max-width:360px;width:100%}
h1{font-size:19px;margin:0 0 6px}p{color:#8aa0bd;font-size:14px}
input{width:100%;box-sizing:border-box;font-size:28px;letter-spacing:8px;text-align:center;padding:10px;border-radius:10px;
border:1px solid #1f2a3c;background:#0e1420;color:#e6edf6;margin:8px 0}
button{width:100%;padding:12px;border:0;border-radius:10px;background:#1f6feb;color:#fff;font-size:16px;font-weight:600}
#m{color:#f85149;min-height:20px;font-size:14px}</style></head><body><div class="c">
<h1>Pair this device</h1><p>On the PC, open the dashboard → Settings → Phone access, press <b>New pairing code</b>,
and type the 6 digits here.</p>
<input id="code" inputmode="numeric" autocomplete="one-time-code" maxlength="6" placeholder="000000" autofocus>
<button id="go">Pair</button><div id="m"></div></div>
<script>
async function pair(){
  const r = await fetch("/api/pair", {method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({code: document.getElementById("code").value, name: navigator.userAgent})});
  const j = await r.json().catch(() => ({error: "server error"}));
  if(j.ok) location.href = "/"; else document.getElementById("m").textContent = j.error;
}
document.getElementById("go").onclick = pair;
document.getElementById("code").addEventListener("keydown", e => { if(e.key === "Enter") pair(); });
</script></body></html>"""
