"""The connection to the NOMA hub.

The hub connects to *us*: we broadcast our IPv4 to UDP 5987 and it dials back on TCP 8080. It talks to
whichever controller announced itself last, so if the NOMA app grabs it we lose the socket and announce
again. All writes go through one queue with a small gap between them, so the hub (and the BLE link
behind it) is never flooded.
"""
import asyncio
import logging
import socket
import time

from . import protocol as P

log = logging.getLogger("noma.link")


class HubLink:
    def __init__(self, hub_ip, listen_port=8080, announce_to=("255.255.255.255", 5987),
                 announce_ip=None, send_gap=0.15, on_connect=None, on_message=None, on_change=None):
        self.hub_ip = hub_ip
        self.listen_port = listen_port
        self.announce_to = announce_to
        self.announce_ip = announce_ip
        self.send_gap = send_gap
        self.on_connect = on_connect      # async callback, run after the handshake
        self.on_message = on_message      # callback for messages nobody was waiting for
        self.on_change = on_change        # callback when connected / paused / version changes
        self.reader = self.writer = None
        self.connected = False
        self.paused = False
        self.version = None
        self.hub_mac = None
        self.since = None
        self.strings = []                 # [(mac, online)] from the last ble?
        self._waiters = []                # [(predicate, future)]
        self._wlock = asyncio.Lock()
        self._rlock = asyncio.Lock()     # one request waiting for an answer at a time: the hub drops a read
                                         # that arrives while it's still busy with a timer write
        self._last_send = 0.0
        self._session = None
        self._have_conn = asyncio.Event()

    # ---------- public ----------

    async def run(self):
        server = await asyncio.start_server(self._accept, host="0.0.0.0", port=self.listen_port,
                                            reuse_address=True)
        log.info("listening for the hub on TCP %d", self.listen_port)
        async with server:
            await asyncio.gather(self._announce_loop(), self._keepalive_loop())

    def set_paused(self, paused):
        self.paused = paused
        if paused:
            self._drop("paused for the NOMA app")
        self._changed()

    async def request(self, data, predicate, timeout=3.0):
        """Send bytes and wait for the first message that matches predicate."""
        async with self._rlock:
            fut = asyncio.get_running_loop().create_future()
            entry = (predicate, fut)
            self._waiters.append(entry)
            try:
                await self.send(data)
                return await asyncio.wait_for(fut, timeout)
            except asyncio.TimeoutError:
                return None
            finally:
                if entry in self._waiters:
                    self._waiters.remove(entry)

    async def send(self, data):
        if not self.connected:
            raise ConnectionError("hub not connected")
        async with self._wlock:
            wait = self._last_send + self.send_gap - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            if not self.connected:
                raise ConnectionError("hub not connected")
            self.writer.write(data)
            await self.writer.drain()
            self._last_send = time.monotonic()

    async def ble(self):
        m = await self.request(P.BLE, lambda m: m.kind == "ble")
        if m:
            self.strings = m.strings
        return m

    async def read_state(self, mac):
        m = await self.request(P.send_light([mac], P.query_state()),
                               lambda m: m.kind == "data" and m.mac == mac and m.payload[:1] == bytes([P.OP_STATE]))
        return P.parse_state(m.payload) if m else None

    async def timers(self):
        m = await self.request(P.TIMERS, lambda m: m.kind == "timers")
        return m.timers if m else None

    # ---------- connection ----------

    def _my_ip(self):
        if self.announce_ip:
            return self.announce_ip
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((self.hub_ip, 9))
            return s.getsockname()[0]
        finally:
            s.close()

    async def _announce_loop(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.setblocking(False)
        backoff = 1.5
        while True:
            if self.connected or self.paused:
                backoff = 1.5
                await asyncio.sleep(0.5)
                continue
            try:
                sock.sendto(socket.inet_aton(self._my_ip()), self.announce_to)
            except OSError as e:
                log.warning("announce failed: %s", e)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 1.2, 5.0)

    async def _accept(self, reader, writer):
        peer = writer.get_extra_info("peername")[0]
        if peer != self.hub_ip or self.paused:
            log.warning("refusing connection from %s", peer)
            writer.close()
            return
        if self._session:
            self._drop("hub reconnected")
        self.reader, self.writer = reader, writer
        self.connected, self.since = True, time.time()
        session = self._session = object()
        log.info("hub connected from %s", peer)
        parser = P.StreamParser()
        handshake = asyncio.create_task(self._handshake(session))
        try:
            while True:
                data = await reader.read(4096)
                if not data:
                    break
                for m in parser.feed(data):
                    self._dispatch(m)
                junk = parser.take_skipped()
                if junk:
                    log.debug("skipped %d unknown bytes: %s", len(junk), junk[:40].hex())
        except (ConnectionError, OSError) as e:
            log.info("hub socket error: %s", e)
        finally:
            handshake.cancel()
            if self._session is session:
                self._drop("hub closed the connection")

    async def _handshake(self, session):
        try:
            await self.ble()
            v = await self.request(P.VERSION, lambda m: m.kind == "version")
            if v:
                self.version = v.version
            await self.send(P.sync_time(time.time()))
            self._changed()
            if self.on_connect and self._session is session:
                await self.on_connect()
        except ConnectionError:
            pass
        except Exception:
            log.exception("handshake failed")

    def _drop(self, why):
        if self.writer:
            try:
                self.writer.close()
            except Exception:
                pass
        was = self.connected
        self.reader = self.writer = None
        self.connected = False
        self._session = None
        for _, fut in self._waiters:
            if not fut.done():
                fut.set_result(None)
        if was:
            log.info("hub disconnected: %s", why)
            self._changed()

    async def _keepalive_loop(self):
        misses = 0
        while True:
            await asyncio.sleep(5)
            if not self.connected:
                misses = 0
                continue
            before = [s for s in self.strings]
            m = await self.ble() if self.connected else None
            if m is None:
                misses += 1
                if misses >= 3:
                    self._drop("no answer to ble? for 15 s")
                    misses = 0
            else:
                misses = 0
                if m.strings != before:
                    self._changed()

    def _dispatch(self, m):
        if m.kind == "hello":
            self.hub_mac = m.mac
        for entry in list(self._waiters):
            pred, fut = entry
            if not fut.done() and pred(m):
                fut.set_result(m)
                self._waiters.remove(entry)
                return
        if self.on_message:
            self.on_message(m)

    def _changed(self):
        if self.on_change:
            self.on_change()

    def status(self):
        return {"connected": self.connected, "paused": self.paused, "firmware": self.version,
                "hub_mac": self.hub_mac, "since": self.since}
