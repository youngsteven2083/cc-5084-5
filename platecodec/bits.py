"""Bit-level writers/readers with explicit pending state.

Codes are packed MSB-first into bytes.  The integer code is Elias gamma:
gamma(x) for x >= 1 is ``k = floor(log2 x)`` zero bits followed by the
``k+1``-bit binary representation of x.  ``exp0(v)`` encodes ``v >= 0`` as
``gamma(v+1)`` so zero-valued counts/deltas are representable.  Signed
integers use zig-zag mapping then exp0.

``BitReader`` can be fed segment by segment with :meth:`feed`.  If a code
needs bits that have not arrived yet it raises :class:`NeedMoreBits`; the
bit position already consumed is retained, so after feeding more bytes the
same read can be retried and continues in the middle of the codeword.
"""

from __future__ import annotations


class CodecError(Exception):
    """Base class for codec failures."""


class NeedMoreBits(CodecError):
    """Raised when a codeword extends past the currently buffered bytes."""

    def __init__(self, needed: int = 1):
        super().__init__(f"need {needed} more bit(s)")
        self.needed = needed


class BitWriter:
    """Accumulates bits MSB-first; :meth:`bytes` pads the tail with zeros."""

    __slots__ = ("_buf", "_cur", "_nbits")

    def __init__(self) -> None:
        self._buf = bytearray()
        self._cur = 0
        self._nbits = 0  # bits already used in _cur (0..7)

    def bit(self, value: int) -> None:
        if value:
            self._cur |= 1 << (7 - self._nbits)
        self._nbits += 1
        if self._nbits == 8:
            self._buf.append(self._cur)
            self._cur = 0
            self._nbits = 0

    def write(self, value: int, n: int) -> None:
        if n < 0:
            raise ValueError("negative bit count")
        for i in range(n - 1, -1, -1):
            self.bit((value >> i) & 1)

    def gamma(self, x: int) -> None:
        """Write Elias gamma of positive integer x (x >= 1)."""
        if x < 1:
            raise ValueError("gamma requires x >= 1")
        k = x.bit_length() - 1
        for _ in range(k):
            self.bit(0)
        self.write(x, k + 1)

    def exp0(self, v: int) -> None:
        """Write non-negative v as gamma(v+1)."""
        if v < 0:
            raise ValueError("exp0 requires v >= 0")
        self.gamma(v + 1)

    @staticmethod
    def zigzag(v: int) -> int:
        return 2 * v if v >= 0 else -2 * v - 1

    def signed(self, v: int) -> None:
        """Write a signed integer via zig-zag + exp0."""
        self.exp0(self.zigzag(v))

    @property
    def bit_length(self) -> int:
        return len(self._buf) * 8 + self._nbits

    def byte_length(self) -> int:
        return (self.bit_length + 7) // 8

    def bytes(self) -> bytes:
        out = bytearray(self._buf)
        if self._nbits:
            out.append(self._cur)
        return bytes(out)


class BitReader:
    """MSB-first bit reader over a byte buffer.

    The buffer may grow with :meth:`feed`; ``pos`` is a global bit offset and
    survives :class:`NeedMoreBits`, which makes segmented codeword decoding
    resumable.
    """

    __slots__ = ("_data", "pos")

    def __init__(self, data: bytes | bytearray = b"") -> None:
        self._data = bytearray(data)
        self.pos = 0

    def feed(self, chunk: bytes | bytearray) -> None:
        self._data.extend(chunk)

    @property
    def total_bits(self) -> int:
        return len(self._data) * 8

    def bits_left(self) -> int:
        return self.total_bits - self.pos

    def read(self, n: int) -> int:
        if n < 0:
            raise CodecError("negative read length")
        if self.pos + n > self.total_bits:
            raise NeedMoreBits(self.pos + n - self.total_bits)
        value = 0
        for _ in range(n):
            byte = self._data[self.pos >> 3]
            value = (value << 1) | ((byte >> (7 - (self.pos & 7))) & 1)
            self.pos += 1
        return value

    def bit(self) -> int:
        return self.read(1)

    def gamma(self, max_zeros: int = 64) -> int:
        """Read Elias gamma of a positive integer."""
        zeros = 0
        while self.bit() == 0:
            zeros += 1
            if zeros > max_zeros:
                raise CodecError("gamma prefix too long (corrupt codeword)")
        if zeros == 0:
            return 1
        return (1 << zeros) | self.read(zeros)

    def exp0(self) -> int:
        """Read an exp0 value (non-negative)."""
        return self.gamma() - 1

    def signed(self) -> int:
        """Read a zig-zag signed integer."""
        z = self.exp0()
        if z & 1:
            return -(z // 2 + 1)
        return z // 2

    def require_zero_padding(self) -> None:
        """After a row code, all remaining (padding) bits must be zero."""
        while self.bits_left() > 0:
            if self.bit() != 0:
                raise CodecError("non-zero padding bits after row code")


class ResumableExpReader:
    """Codeword-level segmented reader for exp0/gamma streams.

    Unlike :class:`BitReader` exceptions, this state machine keeps the partial
    decode phase (zero-prefix count, accumulated payload) between calls.  Feed
    arbitrary byte segments and call :meth:`read_exp0`; it returns ``None``
    while the current codeword is incomplete and a value once it completes.
    The same reader then continues with the next codeword, so no bit is lost
    when a segment boundary falls inside a codeword.
    """

    __slots__ = ("_buf", "_bitpos", "_phase", "_zeros", "_payload", "_need")

    def __init__(self) -> None:
        self._buf = bytearray()
        self._bitpos = 0
        self._phase = "zeros"  # zeros -> payload -> (reset)
        self._zeros = 0
        self._payload = 0
        self._need = 0

    def feed(self, chunk: bytes | bytearray) -> None:
        self._buf.extend(chunk)

    def _read_bit(self) -> int | None:
        if self._bitpos >= len(self._buf) * 8:
            return None
        byte = self._buf[self._bitpos >> 3]
        bit = (byte >> (7 - (self._bitpos & 7))) & 1
        self._bitpos += 1
        return bit

    def _reset(self) -> None:
        self._phase = "zeros"
        self._zeros = 0
        self._payload = 0
        self._need = 0

    def read_exp0(self) -> int | None:
        """Decode one exp0 value; ``None`` means more input bytes are needed."""
        while True:
            if self._phase == "zeros":
                bit = self._read_bit()
                if bit is None:
                    return None
                if bit == 0:
                    self._zeros += 1
                    continue
                # terminating 1 of gamma(x): x starts at 1, k = zeros
                self._need = self._zeros
                self._payload = 1
                if self._need == 0:
                    self._reset()
                    return 0  # gamma(1) - 1
                self._phase = "payload"
                continue

            if self._phase == "payload":
                bit = self._read_bit()
                if bit is None:
                    return None
                self._payload = (self._payload << 1) | bit
                self._need -= 1
                if self._need == 0:
                    value = self._payload - 1  # gamma(x) -> exp0(v=x-1)
                    self._reset()
                    return value
                continue

            raise CodecError(f"bad reader phase {self._phase!r}")

    @property
    def pending(self) -> bool:
        """True if a codeword is partially decoded."""
        return self._phase != "zeros" or self._zeros > 0

