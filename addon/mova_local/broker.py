"""Minimal MQTT 3.1.1 broker for the robot and the HA integration (PLAN §1, PROTOCOL §4.1).

No generic fan-out (PLAN §1): only `device_<DID>` sessions reach on_robot_publish; every other
client is receive-only, so a client PUBLISH to `/ctrl/` or `/result/` never reaches a robot (R1).
Robot-bound bytes leave only through send_to_robot, whose sole caller for `/ctrl/` is robot.call.

Several robots (extra_robots): every robot dials the same name and port (one MQTT shard per region, PROTOCOL §1), so
one listener takes them all and keeps one slot per robot. The Broker object is the first robot's interface (slot 0,
the single-robot behaviour unchanged); add_robot() returns a BrokerView, the same interface for one more slot.
"""
import asyncio
import ipaddress
import itertools
import logging
import re
import ssl

from . import mqtt_codec as m

log = logging.getLogger(__name__)

ROBOT_PREFIX = "device_"
KEEPALIVE_FACTOR = 1.5  # MQTT 3.1.1 §3.1.2.10
CONNECT_TIMEOUT = 10.0  # inferred: seconds a fresh socket may take to send CONNECT
HANDSHAKE_TIMEOUT = 10.0  # inferred: seconds for the TLS handshake after the TCP accept
MAX_PEERS = 64  # per-peer counters kept; later peers are added up under "other" (a LAN scan cannot grow it)
_DID = re.compile(r"-?[0-9]{1,20}")  # some robots have a negative DID: client id device_-<digits> (issue #1)
# CONNACK return codes
_BAD_PROTOCOL, _BAD_ID, _NOT_AUTHORISED = 1, 2, 5


class RobotOffline(Exception):
    pass


def tls_context(cert_file, key_file):
    """Server context from the user-supplied chain and key (PLAN §4: required options, no CA generation)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)  # verify_mode CERT_NONE: no client certificate requested
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert_file, key_file)
    return ctx


def _peer_ip(addr):
    """Plain IP text of a peer, an IPv4-mapped IPv6 address read as IPv4 (dual-stack listeners)."""
    # inferred: device_ip "192.0.2.7" must match a robot seen as "::ffff:192.0.2.7" on a dual-stack bind.
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return None
    return str(getattr(ip, "ipv4_mapped", None) or ip)


def topic_label(topic):
    # R6: robot and integration topics carry the DID and a uid.
    # inferred: logs keep only the first segment rather than masking known values.
    return "/" + topic.lstrip("/").split("/", 1)[0] + "/..."


def topic_matches(filt, topic):
    f, t = filt.split("/"), topic.split("/")
    for i, part in enumerate(f):
        if part == "#":
            return True
        if i >= len(t) or part not in ("+", t[i]):
            return False
    return len(f) == len(t)


class _Session:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.client_id = None
        self.subs = {}  # filter -> granted QoS
        self.qos2_in = set()  # inbound QoS 2 ids between PUBREC and PUBREL
        self._ids = itertools.cycle(range(1, 65536))

    def granted(self, topic):
        qos = [q for f, q in self.subs.items() if topic_matches(f, topic)]
        return max(qos) if qos else None

    def publish(self, topic, payload, qos):
        # shortcut: no outbound retransmit and no drain(); add both if a slow client ever loses frames.
        qos = min(qos, 1)  # inferred: QoS 1 is enough outbound (PROTOCOL §4.5 forwards as QoS 1)
        self.writer.write(m.build_publish(topic, payload, qos, next(self._ids) if qos else None))

    def close(self):
        self.writer.close()


class _Slot:
    """One robot on the listener: its DID (configured or learned), device_ip pin, current session and callbacks."""

    def __init__(self, did=None, device_ip="", learn_did=None):
        self.did = did or None
        self.device_ip = device_ip
        self.learn_did = learn_did
        self.session = None  # the current device_<DID> session
        self.publish_cbs, self.state_cbs, self.peer_cbs, self.login_cbs = [], [], [], []
        self.peer_reported = False


class Broker:
    def __init__(self, did=None, device_ip="", learn_did=None, keepalive_factor=KEEPALIVE_FACTOR, integration_api=True):
        """integration_api False refuses every client id but the robots' (PHASE2 C3). The default keeps 0.1.9
        behaviour for callers that do not pass it; __main__ passes the option."""
        self._slots = [_Slot(did, device_ip, learn_did)]
        first = self._slots[0]
        # the first robot's callback lists, under the names they always had
        self._publish_cbs, self._state_cbs, self._peer_cbs = first.publish_cbs, first.state_cbs, first.peer_cbs
        self.integration_api = integration_api
        self._counters = {}  # peer IP -> {"tcp_accepted": n, "tls_failed": n} (PHASE2 D2 step 3)
        self._keepalive_factor = keepalive_factor
        self.sessions = {}  # client id -> current session
        self._server = None
        self._open = set()  # every connected session, CONNECT done or not

    # the first robot (slot 0): the single-robot interface

    did = property(lambda self: self._slots[0].did, lambda self, v: setattr(self._slots[0], "did", v))
    device_ip = property(lambda self: self._slots[0].device_ip, lambda self, v: setattr(self._slots[0], "device_ip", v))
    robot = property(lambda self: self._slots[0].session, lambda self, v: setattr(self._slots[0], "session", v))
    _learn_did = property(lambda self: self._slots[0].learn_did,
                          lambda self, v: setattr(self._slots[0], "learn_did", v))
    _peer_reported = property(lambda self: self._slots[0].peer_reported,
                              lambda self, v: setattr(self._slots[0], "peer_reported", v))

    # interface for robot.py

    def on_robot_publish(self, cb):
        """cb(topic, payload) for every PUBLISH from the robot session."""
        self._publish_cbs.append(cb)

    def on_robot_state(self, cb):
        """cb(online: bool) on robot connect (takeover included) and on the current session's disconnect."""
        self._state_cbs.append(cb)

    def on_robot_peer(self, cb):
        """cb(peer IP) once, at the first accepted robot CONNECT of this broker (PHASE2 D1: offer to pin device_ip)."""
        self._peer_cbs.append(cb)

    def on_robot_login(self, cb):
        """cb(username, password) at each accepted robot CONNECT, before its state callbacks (cloud_relay.py). Never log them."""
        self._slots[0].login_cbs.append(cb)

    def peer_counters(self):
        """{peer IP: {"tcp_accepted": n, "tls_failed": n}}: no connection, TLS refused, or connected (D2 step 3)."""
        return {k: dict(v) for k, v in self._counters.items()}

    def _count(self, peer, key):
        if peer not in self._counters and len(self._counters) >= MAX_PEERS:
            peer = "other"
        counts = self._counters.setdefault(peer, {"tcp_accepted": 0, "tls_failed": 0})
        counts[key] += 1

    @property
    def robot_online(self):
        return self._slots[0].session is not None

    def robot_reachable(self, topic):
        """True when a send_to_robot on topic would go out now (connected and subscribed)."""
        return self._reachable(self._slots[0], topic)

    def send_to_robot(self, topic, payload):
        self._send(self._slots[0], topic, payload)

    def send_to_subscribers(self, topic, payload):
        """Publish to every non-robot client whose filter matches. Returns how many got it."""
        robots = {sl.session for sl in self._slots}
        n = 0
        for s in list(self.sessions.values()):
            qos = s.granted(topic)
            if s not in robots and qos is not None and not s.writer.is_closing():
                s.publish(topic, payload, qos)
                n += 1
        return n

    def clients(self):
        return [{"client": self._mask(s.client_id), "subscriptions": [topic_label(f) for f in s.subs]}
                for s in self.sessions.values()]

    # more robots

    def add_robot(self, did=None, device_ip="", learn_did=None):
        """One more robot on this listener; returns its BrokerView. Robots are told apart by DID, and by device_ip
        while a slot has not learned its DID yet: give every robot device_ip (or device_id)."""
        slot = _Slot(did, device_ip, learn_did)
        self._slots.append(slot)
        return BrokerView(self, slot)

    async def start(self, host, port, ssl_context):
        """Listen with TLS only; there is no plaintext mode (PLAN §4: user-supplied chain). TCP is accepted first and
        upgraded at once, so a failed handshake can be counted per peer."""
        if not isinstance(ssl_context, ssl.SSLContext):
            raise ValueError("the broker needs a TLS context")
        self._ssl = ssl_context
        self._server = await asyncio.start_server(self._handle, host, port)
        return self._server

    async def stop(self):
        # Close sessions first: wait_closed() waits for open connections on Python 3.12.
        if self._server is not None:
            self._server.close()
        for s in list(self._open):
            s.close()
        if self._server is not None:
            await self._server.wait_closed()

    # internals

    @staticmethod
    def _mask(client_id):
        # inferred: RULES R6 keeps the DID out of logs; any device client id is shown as the placeholder.
        return ROBOT_PREFIX + "<DID>" if client_id and client_id.startswith(ROBOT_PREFIX) else client_id

    @staticmethod
    def _notify(slot, online):
        for cb in slot.state_cbs:
            try:
                cb(online)
            except Exception:
                log.exception("robot state callback failed")

    def _match(self, did, peer):
        """(slot, None) for a robot CONNECT, or (None, refusal reason). With one slot this is the single-robot order:
        the address check first, then the DID (R7: a device_<other> client never replaces a robot or its DID)."""
        ip_ok = [sl for sl in self._slots if not sl.device_ip or peer == _peer_ip(sl.device_ip)]
        if not ip_ok:
            return None, "device client from an address other than device_ip"
        if not _DID.fullmatch(did):
            return None, "device client id does not match the DID"
        owned = next((sl for sl in self._slots if sl.did == did), None)
        if owned is not None:
            if owned not in ip_ok:  # a known DID from another robot's address
                return None, "device client from an address other than device_ip"
            return owned, None
        # a free slot pinned to this address wins over an unpinned one: a robot never takes another robot's name
        free = next((sl for sl in ip_ok if sl.did is None and sl.device_ip), None) \
            or next((sl for sl in ip_ok if sl.did is None), None)
        if free is not None:
            return free, None
        return None, "device client id does not match the DID"

    def _slot_of(self, s):
        return next((sl for sl in self._slots if sl.session is s), None)

    @staticmethod
    def _reachable(slot, topic):
        s = slot.session
        # inferred: a robot that has not subscribed would never see it; fail now rather than time out.
        return s is not None and not s.writer.is_closing() and s.granted(topic) is not None

    def _send(self, slot, topic, payload):
        if not (topic.startswith(f"/ctrl/{slot.did}/") or topic.startswith(f"/result/{slot.did}/")):
            raise ValueError("robot topics are /ctrl/<DID>/ and /result/<DID>/ only")
        if not self._reachable(slot, topic):
            raise RobotOffline("robot not connected or not subscribed")
        s = slot.session
        s.publish(topic, payload, s.granted(topic))

    async def _handle(self, reader, writer):
        s = _Session(reader, writer)
        self._open.add(s)
        peer = _peer_ip((writer.get_extra_info("peername") or ("",))[0]) or "?"
        self._count(peer, "tcp_accepted")
        try:
            # first await of the connection: the ClientHello must reach the TLS layer, not the plain reader
            await writer.start_tls(self._ssl, ssl_handshake_timeout=HANDSHAKE_TIMEOUT)
        except (ssl.SSLError, ConnectionError, TimeoutError, OSError) as e:
            self._count(peer, "tls_failed")
            log.info("TLS handshake failed: %s", type(e).__name__)  # R6: no peer address in the log
            self._drop(s)
            return
        try:
            await self._serve(s)
        except (m.ProtocolError, ConnectionError, TimeoutError, ssl.SSLError, OSError) as e:
            log.info("client %s closed: %s", self._mask(s.client_id) or "(before CONNECT)", e or type(e).__name__)
        finally:
            self._drop(s)

    def _drop(self, s):
        self._open.discard(s)
        s.close()
        if s.client_id is not None and self.sessions.get(s.client_id) is s:
            del self.sessions[s.client_id]
        slot = self._slot_of(s)
        if slot is not None:  # a session replaced by takeover is no longer its slot's session
            slot.session = None
            log.info("robot offline")
            self._notify(slot, False)

    async def _serve(self, s):
        buf, timeout = b"", CONNECT_TIMEOUT
        while True:
            data = await asyncio.wait_for(s.reader.read(65536), timeout)
            if not data:
                if s.client_id is None and not buf:
                    log.info("client closed after TLS without a CONNECT: it may have refused the certificate")
                return
            packets, buf = m.parse(buf + data)
            for pkt in packets:
                if s.client_id is None:
                    if not isinstance(pkt, m.Connect):
                        raise m.ProtocolError("first packet is not CONNECT")
                    if not self._connect(s, pkt):
                        return
                    timeout = pkt.keepalive * self._keepalive_factor or None
                elif not self._packet(s, pkt):
                    return

    def _refuse(self, s, code, why):
        s.writer.write(m.build_connack(code))
        log.warning("CONNECT refused (%s)", why)
        return False

    def _connect(self, s, pkt):
        cid = pkt.client_id
        if pkt.protocol_level not in (3, 4):  # inferred: 3.1 accepted too, same wire format here
            return self._refuse(s, _BAD_PROTOCOL, "protocol level")
        if not cid:
            return self._refuse(s, _BAD_ID, "empty client id")  # inferred: no server-assigned ids
        robot = cid.startswith(ROBOT_PREFIX)
        if not robot and not self.integration_api:
            return self._refuse(s, _NOT_AUTHORISED, "integration_api is off: robot clients only")
        slot = peer = None
        if robot:
            did = cid[len(ROBOT_PREFIX):]
            peer = _peer_ip((s.writer.get_extra_info("peername") or ("",))[0])
            slot, why = self._match(did, peer)
            if slot is None:
                return self._refuse(s, _NOT_AUTHORISED, why)
            if slot.did is None:
                if slot.learn_did:
                    slot.learn_did(did)  # persist before use (RULES §2 device_id)
                slot.did = did
                log.info("learned the robot DID from its CONNECT")
        old = self.sessions.get(cid)
        if old is not None:
            log.info("client %s takes over its old session", self._mask(cid))
            old.close()
        # inferred: Will messages are parsed and ignored; nothing here needs another client's last will.
        s.client_id = cid
        self.sessions[cid] = s
        s.writer.write(m.build_connack(0))
        log.info("client %s connected, keepalive %s", self._mask(cid), pkt.keepalive)
        if slot is not None:
            slot.session = s
            log.info("robot online")
            for cb in slot.login_cbs:
                cb(pkt.username, pkt.password)
            self._notify(slot, True)
            if not slot.peer_reported:
                slot.peer_reported = True
                for cb in slot.peer_cbs:
                    try:
                        cb(peer)
                    except Exception:
                        log.exception("robot peer callback failed")
        return True

    def _packet(self, s, pkt):
        """Handle one packet after CONNECT. False ends the session."""
        w = s.writer
        if isinstance(pkt, m.Publish):
            if pkt.qos == 1:
                w.write(m.build_puback(pkt.packet_id))
            elif pkt.qos == 2:
                w.write(m.build_pubrec(pkt.packet_id))
                if pkt.packet_id in s.qos2_in:
                    return True  # redelivery before PUBREL: already handled
                s.qos2_in.add(pkt.packet_id)
            slot = self._slot_of(s)
            if slot is None:
                log.warning("dropped a PUBLISH from non-robot client %s on %s",
                            self._mask(s.client_id), topic_label(pkt.topic))
                return True
            for cb in slot.publish_cbs:
                try:
                    cb(pkt.topic, pkt.payload)
                except Exception:
                    log.exception("robot publish handler failed on %s", topic_label(pkt.topic))
        elif isinstance(pkt, m.Ack):
            if pkt.kind == m.PUBREL:
                s.qos2_in.discard(pkt.packet_id)
                w.write(m.build_pubcomp(pkt.packet_id))
            # PUBACK/PUBCOMP/PUBREC for our QoS 1 sends need nothing (no retransmit)
        elif isinstance(pkt, m.Subscribe):
            for f, q in pkt.topics:
                s.subs[f] = q  # inferred: grant what was asked; delivery is capped at QoS 1 anyway
            w.write(m.build_suback(pkt.packet_id, [q for _, q in pkt.topics]))
            log.info("client %s subscribed %s", self._mask(s.client_id),
                     ", ".join(f"{topic_label(f)} (QoS {q})" for f, q in pkt.topics))
        elif isinstance(pkt, m.Unsubscribe):
            for f in pkt.topics:
                s.subs.pop(f, None)
            w.write(m.build_unsuback(pkt.packet_id))
        elif pkt == m.Simple(m.PINGREQ):
            w.write(m.build_pingresp())
        elif pkt == m.Simple(m.DISCONNECT):
            return False
        else:
            raise m.ProtocolError("packet type not accepted from a client")
        return True


class BrokerView:
    """One extra robot's side of a shared Broker: the interface robot.py, forward.py, discovery.py and cloud_api.py
    use, scoped to that robot's slot. Listening, stopping and the peer counters stay with the Broker."""

    def __init__(self, broker, slot):
        self._broker, self._slot = broker, slot
        self.integration_api = broker.integration_api

    did = property(lambda self: self._slot.did)
    device_ip = property(lambda self: self._slot.device_ip)

    @property
    def robot_online(self):
        return self._slot.session is not None

    def on_robot_publish(self, cb):
        self._slot.publish_cbs.append(cb)

    def on_robot_state(self, cb):
        self._slot.state_cbs.append(cb)

    def on_robot_peer(self, cb):
        self._slot.peer_cbs.append(cb)

    def robot_reachable(self, topic):
        return self._broker._reachable(self._slot, topic)

    def send_to_robot(self, topic, payload):
        self._broker._send(self._slot, topic, payload)

    def send_to_subscribers(self, topic, payload):
        return self._broker.send_to_subscribers(topic, payload)

    def peer_counters(self):
        return self._broker.peer_counters()

    def clients(self):
        return self._broker.clients()
