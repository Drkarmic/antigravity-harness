"""Minimal dependency-free protobuf wire-format reader/writer.

Parses an arbitrary protobuf message into a list of (field_number, wire_type, value)
without a schema, and re-serialises it.  Length-delimited values are kept as raw
bytes; call :func:`as_msg` when you want to look inside one.
"""
import struct


def read_varint(b, i):
    shift = 0
    val = 0
    while True:
        if i >= len(b):
            raise ValueError('truncated varint')
        x = b[i]
        i += 1
        val |= (x & 0x7f) << shift
        if not x & 0x80:
            return val, i
        shift += 7
        if shift > 63:
            raise ValueError('varint too long')


def write_varint(v):
    if v < 0:
        v &= (1 << 64) - 1
    out = bytearray()
    while True:
        c = v & 0x7f
        v >>= 7
        out.append(c | (0x80 if v else 0))
        if not v:
            return bytes(out)


class Msg(list):
    """List of (field, wire, value)."""

    def get(self, field, default=None):
        for f, w, v in self:
            if f == field:
                return v
        return default

    def all(self, field):
        return [v for f, w, v in self if f == field]

    def set(self, field, value, wire=None):
        """Replace the first occurrence of `field` (or append)."""
        if wire is None:
            wire = 2 if isinstance(value, (bytes, bytearray, Msg)) else 0
        if isinstance(value, Msg):
            value = value.encode()
        for i, (f, w, v) in enumerate(self):
            if f == field:
                self[i] = (field, wire, value)
                return self
        self.append((field, wire, value))
        return self

    def remove(self, field):
        self[:] = [x for x in self if x[0] != field]
        return self

    def encode(self):
        out = bytearray()
        for f, w, v in self:
            out += write_varint(f << 3 | w)
            if w == 0:
                out += write_varint(int(v))
            elif w == 1:
                out += struct.pack('<Q', v if isinstance(v, (bytes, bytearray)) else int(v))
            elif w == 5:
                out += struct.pack('<I', v if isinstance(v, (bytes, bytearray)) else int(v))
            elif w == 2:
                if isinstance(v, str):
                    v = v.encode()
                out += write_varint(len(v)) + bytes(v)
            else:
                raise ValueError(f'unsupported wire type {w}')
        return bytes(out)


def parse(b):
    m = Msg()
    i = 0
    n = len(b)
    while i < n:
        key, i = read_varint(b, i)
        field, wire = key >> 3, key & 7
        if field == 0:
            raise ValueError('field 0')
        if wire == 0:
            v, i = read_varint(b, i)
        elif wire == 1:
            v = b[i:i + 8]
            i += 8
        elif wire == 5:
            v = b[i:i + 4]
            i += 4
        elif wire == 2:
            ln, i = read_varint(b, i)
            v = b[i:i + ln]
            i += ln
            if len(v) != ln:
                raise ValueError('truncated')
        else:
            raise ValueError(f'wire {wire}')
        m.append((field, wire, v))
    return m


def as_msg(value):
    """Return the value parsed as a message, or None if it does not round-trip."""
    if not isinstance(value, (bytes, bytearray)) or not value:
        return None
    try:
        m = parse(bytes(value))
        if m.encode() != bytes(value):
            return None
        return m
    except Exception:
        return None


def path(msg, *fields):
    cur = msg
    for f in fields:
        if not isinstance(cur, Msg):
            return None
        cur = cur.get(f)
    return cur


def dig(msg, *fields):
    """Like :func:`path`, but auto-parses every length-delimited hop as a message."""
    cur = msg
    for f in fields:
        if not isinstance(cur, Msg):
            return None
        v = cur.get(f)
        if isinstance(v, (bytes, bytearray)):
            v = as_msg(v)
        cur = v
    return cur


def text(value):
    try:
        return bytes(value).decode('utf-8')
    except Exception:
        return None
