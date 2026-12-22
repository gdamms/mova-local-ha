"""Pure MQTT 3.1.1 packet parse/build for the robot broker. No I/O.

Lenient on one point only: a CONNECT with Will QoS/retain bits set while the Will flag is
clear is accepted and those bits are ignored (PROTOCOL §4.1). CONNECT passwords are read
and dropped at parse time (R6); no packet keeps raw bytes.
"""
from dataclasses import dataclass

CONNECT, CONNACK, PUBLISH, PUBACK, PUBREC, PUBREL, PUBCOMP = 1, 2, 3, 4, 5, 6, 7
SUBSCRIBE, SUBACK, UNSUBSCRIBE, UNSUBACK, PINGREQ, PINGRESP, DISCONNECT = 8, 9, 10, 11, 12, 13, 14
# Room for a live map frame inside a JSON push. shortcut: fixed cap, raise it if real frames exceed it.
MAX_PACKET = 2 * 1024 * 1024
_MAX_VARINT = 268_435_455
# Fixed-header flag nibble each type must carry (PUBLISH is free-form).
_FLAGS = {CONNECT: 0, CONNACK: 0, PUBACK: 0, PUBREC: 0, PUBREL: 2, PUBCOMP: 0,
          SUBSCRIBE: 2, SUBACK: 0, UNSUBSCRIBE: 2, UNSUBACK: 0, PINGREQ: 0, PINGRESP: 0, DISCONNECT: 0}


class ProtocolError(ValueError):
    pass


class Secret:
    """A password: printing, logging or comparing it never shows it (R6)."""
    __slots__ = ("reveal",)

    def __init__(self, value: bytes):
        self.reveal = lambda: value

    def __repr__(self):
        return "***"

    def __eq__(self, other):
        return isinstance(other, Secret)

    __hash__ = None


@dataclass(frozen=True)
class Connect:
    client_id: str
    username: str | None = None
    keepalive: int = 0
    clean_session: bool = True
    will_topic: str | None = None
    will_message: bytes | None = None
    will_qos: int = 0
    will_retain: bool = False
    protocol_name: str = "MQTT"
    protocol_level: int = 4
    has_password: bool = False
    password: "Secret | None" = None  # for the cloud relay only (cloud_relay.py)


@dataclass(frozen=True)
class Connack:
    session_present: bool
    return_code: int


@dataclass(frozen=True)
class Publish:
    topic: str
    payload: bytes
    qos: int = 0
    retain: bool = False
    dup: bool = False
    packet_id: int | None = None


@dataclass(frozen=True)
class Ack:
    """PUBACK, PUBREC, PUBREL, PUBCOMP or UNSUBACK."""
    kind: int
    packet_id: int


@dataclass(frozen=True)
class Subscribe:
    packet_id: int
    topics: tuple  # ((filter, qos), ...)


@dataclass(frozen=True)
class Unsubscribe:
    packet_id: int
    topics: tuple  # (filter, ...)


@dataclass(frozen=True)
class Suback:
    packet_id: int
    return_codes: tuple


@dataclass(frozen=True)
class Simple:
    """PINGREQ, PINGRESP or DISCONNECT."""
    kind: int


class _Reader:
    def __init__(self, body):
        self.body, self.pos = body, 0

    def take(self, n):
        if self.pos + n > len(self.body):
            raise ProtocolError("packet shorter than its fields")
        out = self.body[self.pos:self.pos + n]
        self.pos += n
        return out

    def u8(self):
        return self.take(1)[0]

    def u16(self):
        return int.from_bytes(self.take(2), "big")

    def binary(self):
        return self.take(self.u16())

    def text(self):
        try:
            value = self.binary().decode("utf-8")
        except UnicodeDecodeError:
            raise ProtocolError("invalid UTF-8 string") from None
        if "\x00" in value:
            raise ProtocolError("NUL in string")
        return value

    def rest(self):
        out = self.body[self.pos:]
        self.pos = len(self.body)
        return out

    def end(self):
        if self.pos != len(self.body):
            raise ProtocolError("trailing bytes in packet")


def _packet_id(r):
    pid = r.u16()
    if pid == 0:
        raise ProtocolError("packet id 0")
    return pid


def _connect(r):
    name, level, flags = r.text(), r.u8(), r.u8()
    if flags & 0x01:
        raise ProtocolError("reserved connect flag set")
    keepalive = r.u16()
    client_id = r.text()
    will_topic = will_message = None
    will_qos, will_retain = 0, False
    if flags & 0x04:  # Will bits count only with the Will flag set (lenient, PROTOCOL §4.1)
        will_qos, will_retain = (flags >> 3) & 3, bool(flags & 0x20)
        if will_qos == 3:
            raise ProtocolError("will QoS 3")
        will_topic, will_message = r.text(), bytes(r.binary())
    if flags & 0x40 and not flags & 0x80:
        raise ProtocolError("password without username")
    username = r.text() if flags & 0x80 else None
    password = Secret(bytes(r.binary())) if flags & 0x40 else None
    r.end()
    return Connect(client_id, username, keepalive, bool(flags & 0x02), will_topic, will_message,
                   will_qos, will_retain, name, level, bool(flags & 0x40), password)


def _publish(flags, r):
    qos = (flags >> 1) & 3
    if qos == 3:
        raise ProtocolError("PUBLISH QoS 3")
    topic = r.text()
    if not topic or "+" in topic or "#" in topic:
        raise ProtocolError("invalid PUBLISH topic")
    pid = _packet_id(r) if qos else None
    return Publish(topic, bytes(r.rest()), qos, bool(flags & 1), bool(flags & 8), pid)


def _subscribe(r):
    pid = _packet_id(r)
    topics = []
    while r.pos < len(r.body):
        topic, qos = r.text(), r.u8()
        if not topic or qos > 2:
            raise ProtocolError("invalid subscription")
        topics.append((topic, qos))
    if not topics:
        raise ProtocolError("SUBSCRIBE without filters")
    return Subscribe(pid, tuple(topics))


def _unsubscribe(r):
    pid = _packet_id(r)
    topics = []
    while r.pos < len(r.body):
        topic = r.text()
        if not topic:
            raise ProtocolError("empty topic filter")
        topics.append(topic)
    if not topics:
        raise ProtocolError("UNSUBSCRIBE without filters")
    return Unsubscribe(pid, tuple(topics))


def _decode(kind, flags, body):
    if kind != PUBLISH and _FLAGS.get(kind) != flags:
        raise ProtocolError("unknown packet type or bad fixed-header flags")
    r = _Reader(body)
    if kind == CONNECT:
        return _connect(r)
    if kind == PUBLISH:
        return _publish(flags, r)
    if kind == SUBSCRIBE:
        return _subscribe(r)
    if kind == UNSUBSCRIBE:
        return _unsubscribe(r)
    if kind == CONNACK:
        ack, rc = r.u8(), r.u8()
        if ack & 0xFE:
            raise ProtocolError("bad CONNACK flags")
        pkt = Connack(bool(ack & 1), rc)
    elif kind == SUBACK:
        pkt = Suback(_packet_id(r), tuple(r.rest()))
    elif kind in (PUBACK, PUBREC, PUBREL, PUBCOMP, UNSUBACK):
        pkt = Ack(kind, _packet_id(r))
    else:
        pkt = Simple(kind)
    r.end()
    return pkt


def parse(buf, max_size=MAX_PACKET):
    """Parse every complete packet in buf. Returns (packets, leftover bytes).

    Raises ProtocolError on malformed input, or on a declared size above max_size as soon
    as the length is known (before the body arrives).
    """
    buf = bytes(buf)
    packets, pos = [], 0
    while len(buf) - pos >= 2:
        length, mult, i = 0, 1, pos + 1
        while True:
            if i - pos > 4:
                raise ProtocolError("remaining length longer than 4 bytes")
            if i >= len(buf):
                return packets, buf[pos:]
            byte = buf[i]
            length += (byte & 0x7F) * mult
            mult *= 128
            i += 1
            if not byte & 0x80:
                break
        if length > max_size:
            raise ProtocolError("packet exceeds the size cap")
        if len(buf) - i < length:
            break
        packets.append(_decode(buf[pos] >> 4, buf[pos] & 0x0F, buf[i:i + length]))
        pos = i + length
    return packets, buf[pos:]


def _varint(n):
    if not 0 <= n <= _MAX_VARINT:
        raise ProtocolError("packet too large to encode")
    out = bytearray()
    while True:
        n, digit = divmod(n, 128)
        out.append(digit | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _str(value):
    raw = value.encode("utf-8")
    if len(raw) > 0xFFFF:
        raise ProtocolError("string too long")
    return len(raw).to_bytes(2, "big") + raw


def _packet(first, body=b""):
    return bytes([first]) + _varint(len(body)) + body


def build_connect(client_id, username=None, password=None, keepalive=60, clean_session=True,
                  will_topic=None, will_message=b"", will_retain=False):
    """CONNECT; a will (QoS 0) is added when will_topic is given."""
    flags = (0x02 if clean_session else 0) | (0x80 if username is not None else 0) | (0x40 if password is not None else 0)
    if will_topic is not None:
        flags |= 0x04 | (0x20 if will_retain else 0)
    body = _str("MQTT") + bytes([4, flags]) + keepalive.to_bytes(2, "big") + _str(client_id)
    if will_topic is not None:
        body += _str(will_topic) + len(will_message).to_bytes(2, "big") + bytes(will_message)
    if username is not None:
        body += _str(username)
    if password is not None:
        body += _str(password)
    return _packet(CONNECT << 4, body)


def build_connack(return_code=0, session_present=False):
    return _packet(CONNACK << 4, bytes([int(session_present), return_code]))


def build_publish(topic, payload, qos=0, packet_id=None, retain=False, dup=False):
    if qos not in (0, 1, 2) or bool(qos) != (packet_id is not None):
        raise ProtocolError("QoS and packet id do not match")
    body = _str(topic) + (packet_id.to_bytes(2, "big") if qos else b"") + bytes(payload)
    return _packet(PUBLISH << 4 | (8 if dup else 0) | qos << 1 | int(retain), body)


def _ack(kind, packet_id):
    return _packet(kind << 4 | _FLAGS[kind], packet_id.to_bytes(2, "big"))


def build_puback(packet_id):
    return _ack(PUBACK, packet_id)


def build_pubrec(packet_id):
    return _ack(PUBREC, packet_id)


def build_pubrel(packet_id):
    return _ack(PUBREL, packet_id)


def build_pubcomp(packet_id):
    return _ack(PUBCOMP, packet_id)


def build_subscribe(packet_id, topics):
    body = packet_id.to_bytes(2, "big") + b"".join(_str(t) + bytes([q]) for t, q in topics)
    return _packet(SUBSCRIBE << 4 | 2, body)


def build_suback(packet_id, return_codes):
    return _packet(SUBACK << 4, packet_id.to_bytes(2, "big") + bytes(return_codes))


def build_unsubscribe(packet_id, topics):
    return _packet(UNSUBSCRIBE << 4 | 2, packet_id.to_bytes(2, "big") + b"".join(_str(t) for t in topics))


def build_unsuback(packet_id):
    return _ack(UNSUBACK, packet_id)


def build_pingreq():
    return _packet(PINGREQ << 4)


def build_pingresp():
    return _packet(PINGRESP << 4)


def build_disconnect():
    return _packet(DISCONNECT << 4)
