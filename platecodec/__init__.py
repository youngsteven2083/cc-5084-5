"""BPL1 binary plate codec core.

A self-contained black/white plate compressor using intra-line run lengths
and edge-change prediction against the previous reference row.
"""

from .plate import Plate
from .codec import (
    EncodeOptions,
    EncodeResult,
    RowInfo,
    encode_plate,
    decode_bytes,
    StreamDecoder,
    BPLDecodeError,
    FormatError,
    BlockCRCError,
    WidthOverflowError,
    NeedMoreData,
    MODE_RLE,
    MODE_EDGE,
    MODE_RAW,
    MODE_NAMES,
    SYNC,
    MAGIC,
    FORMAT_VERSION,
    FRAME_HEADER_SIZE,
    ROW_HEADER_SIZE,
)

__all__ = [
    "Plate",
    "EncodeOptions",
    "EncodeResult",
    "RowInfo",
    "encode_plate",
    "decode_bytes",
    "StreamDecoder",
    "BPLDecodeError",
    "FormatError",
    "BlockCRCError",
    "WidthOverflowError",
    "NeedMoreData",
    "MODE_RLE",
    "MODE_EDGE",
    "MODE_RAW",
    "MODE_NAMES",
    "SYNC",
    "MAGIC",
    "FORMAT_VERSION",
    "FRAME_HEADER_SIZE",
    "ROW_HEADER_SIZE",
]

__version__ = "1.0.0"
