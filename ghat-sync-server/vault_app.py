"""Ghat protocol v1: encrypted bytes only, conditional atomic replacement."""
from __future__ import annotations
import base64, collections, contextlib, datetime, hashlib, hmac, json, os
import pathlib, re, shutil, tempfile, threading, time

MAX_BYTES = 128 * 1024 * 1024
MAGIC = b"GHATBKP2"

class VaultStore:
    def __init__(self, folder: pathlib.Path, history_count=4):
        self.folder = folder.resolve()
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.current = self.folder / "office-vault.bin"
        self.history = self.folder / "history"
        self.history.mkdir(exist_ok=True, mode=0o700)
        self.history_count = history_count
        self._thread_lock = threading.RLock()
        self.devices_file = self.folder / "devices.json"
        self.devices = json.loads(self.devices_file.read_text()) if self.devices_file.exists() else {}
        self._device_flushed = time.monotonic()
        with tempfile.TemporaryFile(dir=self.folder) as probe:
            probe.write(b"ready"); probe.flush(); os.fsync(probe.fileno())

    @contextlib.contextmanager
    def locked(self):
        with self._thread_lock:
            # Gunicorn is configured for one worker; flock also protects future workers.
            with (self.folder / ".vault.lock").open("a+b") as lock:
                if os.name == "posix":
                    import fcntl
                    fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    if os.name == "posix":
                        fcntl.flock(lock, fcntl.LOCK_UN)

    @staticmethod
    def tag(file):
        digest = hashlib.sha256()
        for chunk in iter(lambda: file.read(65536), b""):
            digest.update(chunk)
        file.seek(0)
        return '"' + digest.hexdigest() + '"'

    def current_tag(self):
        if not self.current.exists(): return None
        with self.current.open("rb") as file: return self.tag(file)

    def open_current(self):
        with self.locked():
            if not self.current.exists(): return None, None, 0
            file = self.current.open("rb")
            return file, self.tag(file), os.fstat(file.fileno()).st_size

    def replace(self, stream, length, expected, create):
        with self.locked():
            current = self.current_tag()
            if create and current is not None or not create and current != expected:
                return 412, current
        fd, name = tempfile.mkstemp(prefix=".incoming-", dir=self.folder)
        try:
            with os.fdopen(fd, "wb") as target:
                remaining = length; head = bytearray()
                while remaining:
                    chunk = stream.read(min(65536, remaining))
                    if not chunk: return 400, None
                    head.extend(chunk[:max(0, 8-len(head))])
                    if len(head) >= 8 and bytes(head) != MAGIC: return 400, None
                    target.write(chunk); remaining -= len(chunk)
                target.flush(); os.fsync(target.fileno())
            with self.locked():
                current = self.current_tag()
                if create and current is not None or not create and current != expected:
                    return 412, current
                if self.current.exists():
                    archive = self.history / (datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%f") + ".ghatbackup")
                    shutil.copyfile(self.current, archive)
                    with archive.open("r+b") as previous: os.fsync(previous.fileno())
                os.replace(name, self.current)
                if os.name == "posix":
                    folder_fd = os.open(self.folder, os.O_RDONLY)
                    try: os.fsync(folder_fd)
                    finally: os.close(folder_fd)
                for old in sorted(self.history.glob("*.ghatbackup"), reverse=True)[self.history_count:]: old.unlink()
                return 200, self.current_tag()
        finally:
            if os.path.exists(name): os.unlink(name)

    def seen(self, opaque_id, method, tag):
        if not re.fullmatch(r"[a-f0-9]{32}", opaque_id or ""): return
        with self._thread_lock:
            self.devices[opaque_id] = {"lastSeenUtc": datetime.datetime.now(datetime.timezone.utc).isoformat(), "operation": method, "etag": tag}
            if time.monotonic() - self._device_flushed >= 30:
                fd, name = tempfile.mkstemp(prefix=".devices-", dir=self.folder)
                try:
                    with os.fdopen(fd, "w") as out: json.dump(self.devices, out); out.flush(); os.fsync(out.fileno())
                    os.replace(name, self.devices_file)
                finally:
                    if os.path.exists(name): os.unlink(name)
                self._device_flushed = time.monotonic()

class VaultApplication:
    def __init__(self, store, credential_hash, probe_store=None):
        if not re.fullmatch(r"[a-f0-9]{64}", credential_hash): raise ValueError("Invalid transport credential verifier")
        self.store, self.credential_hash = store, credential_hash
        self.probe_store = probe_store
        self.failures = collections.deque(); self._failure_lock = threading.Lock()

    def authorized(self, environ):
        header = environ.get("HTTP_AUTHORIZATION", "")
        try:
            scheme, token = header.split(" ", 1)
            raw = base64.b64decode(token, validate=True) if scheme.lower() == "basic" else b""
        except (ValueError, TypeError): raw = b""
        return b":" in raw and hmac.compare_digest(hashlib.sha256(raw).hexdigest(), self.credential_hash)

    def __call__(self, environ, start_response):
        def reply(status, body=b"", tag=None, extra=()):
            headers = [("X-Ghat-Vault", "1"), ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"), ("Content-Length", str(len(body)))]
            if not any(key.lower() == "content-type" for key, _ in extra):
                headers.append(("Content-Type", "application/octet-stream"))
            if tag: headers.append(("ETag", tag))
            headers.extend(extra)
            start_response({200:"200 OK",304:"304 Not Modified",400:"400 Bad Request",401:"401 Unauthorized",404:"404 Not Found",405:"405 Method Not Allowed",412:"412 Precondition Failed",413:"413 Content Too Large",428:"428 Precondition Required",429:"429 Too Many Requests",500:"500 Internal Server Error"}[status], headers)
            return [body] if body else []
        path, method = environ.get("PATH_INFO", ""), environ.get("REQUEST_METHOD", "GET")
        if path == "/healthz" and method == "GET":
            return reply(200, b'{"status":"ok","protocol":1}', extra=[("Content-Type", "application/json")])
        if path not in ("/vault", "/devices", "/probe"): return reply(404)
        if not self.authorized(environ):
            with self._failure_lock:
                now = time.monotonic()
                while self.failures and self.failures[0] < now-60: self.failures.popleft()
                limited = len(self.failures) >= 60
                if not limited: self.failures.append(now)
            return reply(429 if limited else 401, extra=[("Retry-After", "60")] if limited else [])
        if path == "/devices":
            if method != "GET": return reply(405)
            with self.store._thread_lock: data = json.dumps(self.store.devices).encode()
            return reply(200, data, extra=[("Content-Type", "application/json")])
        store = self.probe_store if path == "/probe" else self.store
        if store is None: return reply(404)
        opaque_id = environ.get("HTTP_X_GHAT_DEVICE", "")
        if method == "GET":
            file, tag, length = store.open_current()
            if file is None: return reply(404)
            if path == "/vault": store.seen(opaque_id, method, tag)
            if environ.get("HTTP_IF_NONE_MATCH") == tag:
                file.close(); return reply(304, tag=tag)
            start_response("200 OK", [("Content-Type", "application/octet-stream"), ("Content-Length", str(length)), ("X-Ghat-Vault", "1"), ("ETag", tag), ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff")])
            def chunks():
                try:
                    for chunk in iter(lambda: file.read(65536), b""): yield chunk
                finally: file.close()
            return chunks()
        if method != "PUT": return reply(405)
        try: length = int(environ.get("CONTENT_LENGTH", "-1"))
        except (ValueError, TypeError): length = -1
        if not 88 <= length <= (1024 * 1024 if path == "/probe" else MAX_BYTES): return reply(413)
        create = environ.get("HTTP_IF_NONE_MATCH") == "*"
        expected = environ.get("HTTP_IF_MATCH")
        if not create and not expected: return reply(428)
        status, tag = store.replace(environ["wsgi.input"], length, expected, create)
        if status == 200 and path == "/vault": store.seen(opaque_id, method, tag)
        return reply(status, tag=tag)

def create_application():
    folder = os.environ.get("GHAT_DATA_DIR", "")
    if not folder or not pathlib.Path(folder).is_absolute(): raise RuntimeError("GHAT_DATA_DIR must be an absolute persistent data directory")
    return VaultApplication(VaultStore(pathlib.Path(folder)), os.environ.get("GHAT_VAULT_CREDENTIAL_SHA256", ""), VaultStore(pathlib.Path(folder) / "probe", history_count=1))
