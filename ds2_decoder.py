"""
DS2 Decoder Module — Core codec implementation
================================================
Decodes DS2 (Olympus DSS Pro) audio files to raw PCM, then encodes to MP3.

The DS2 codec was reverse-engineered from Olympus's DssDecoder.dll by
the hirparak/dss-codec project (MIT license). This implementation is
a clean-room Python/NumPy port with full type hints and documentation.

DS2 supports two modes:
  SP (Standard Play): 12000 Hz, mono, 14 reflection coefficients, 328-bit frames
  QP (Quality Play):  16000 Hz, mono, 16 reflection coefficients, 448-bit frames

Both use a CELP (Code-Excited Linear Prediction) architecture with:
  - Normalized lattice synthesis filter (NOT standard LPC)
  - Combinatorial codebook for sparse pulse excitation
  - Adaptive pitch excitation with gain
  - Quantized reflection coefficient codebooks extracted from DLL

Dependencies: numpy, lameenc, mutagen
"""

import io
import math
import os
import secrets
import stat
import struct
import sys
import wave
from array import array
from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

# =============================================================================
# DS2 Format Constants
# =============================================================================

# --- File structure ---
DS2_MAGIC = b'\x03ds2'
DS2_HEADER_SIZE = 0x600  # 1536 bytes
DS2_BLOCK_SIZE = 512     # Each audio data block
DS2_BLOCK_HEADER_SIZE = 6  # Per-block header bytes

# Upper bound on decoded audio length. Frame counts come from untrusted block
# headers, so this bounds decode work even when the payload is large enough.
MAX_AUDIO_SECONDS = 12 * 3600

# Files are read into memory, so their size is bounded too. 12 hours of QP audio, the
# larger mode, take about 153 MB.
MAX_FILE_BYTES = 256 * 1024 * 1024

# Called after each decoded frame with (frames done, total frames, int16 samples).
FrameProgress = Callable[[int, int, np.ndarray], None]

# Samples are clipped to 16 bits. Valid audio stays near that range, so anything this
# far beyond it means the synthesis filter has diverged on corrupt data.
_DIVERGENCE_LIMIT = 1e7

# --- SP Mode (Standard Play) constants ---
SP_SAMPLE_RATE = 12000
SP_NUM_COEFFS = 14       # Number of reflection coefficients
SP_NUM_SUBFRAMES = 4     # Subframes per frame
SP_SUBFRAME_SIZE = 72    # Samples per subframe
SP_SAMPLES_PER_FRAME = SP_NUM_SUBFRAMES * SP_SUBFRAME_SIZE  # 288
SP_FRAME_BITS = 328      # Total bits per compressed frame
SP_MIN_PITCH = 36
SP_MAX_PITCH = 186
SP_PITCH_RANGE = SP_MAX_PITCH - SP_MIN_PITCH + 1  # 151
SP_PITCH_DELTA_RANGE = 48
SP_EXCITATION_PULSES = 7
# Bit allocation for reflection coefficient indices
SP_REFL_BIT_ALLOC = [5, 5, 4, 4, 4, 4, 4, 4, 3, 3, 3, 3, 3, 3]  # sum=52
SP_PITCH_GAIN_BITS = 5
SP_GAIN_BITS = 6
SP_PULSE_BITS = 3
SP_COMBINED_PITCH_BITS = math.ceil(math.log2(
    SP_PITCH_RANGE * (SP_PITCH_DELTA_RANGE ** (SP_NUM_SUBFRAMES - 1))
))  # = 24
DSS_SP_PACKET_SIZE = 42  # Bytes per demuxed SP packet

# --- QP Mode (Quality Play) constants ---
QP_SAMPLE_RATE = 16000
QP_NUM_COEFFS = 16
QP_NUM_SUBFRAMES = 4
QP_SUBFRAME_SIZE = 64
QP_SAMPLES_PER_FRAME = QP_NUM_SUBFRAMES * QP_SUBFRAME_SIZE  # 256
QP_FRAME_BITS = 448
QP_MIN_PITCH = 45
QP_MAX_PITCH = 300
QP_PITCH_RANGE = QP_MAX_PITCH - QP_MIN_PITCH + 1  # 256
QP_PITCH_DELTA_RANGE = 256
QP_EXCITATION_PULSES = 11
QP_REFL_BIT_ALLOC = [7, 7, 6, 6, 5, 5, 5, 5, 5, 4, 4, 4, 4, 3, 3, 3]  # sum=76
QP_PITCH_GAIN_BITS = 6
QP_GAIN_BITS = 6
QP_PULSE_BITS = 3
QP_PITCH_BITS_PER_SUBFRAME = 8
QP_DEEMPHASIS = 0.1

# =============================================================================
# Quantization Tables (extracted from DssDecoder.dll via Ghidra)
# =============================================================================

# SP Pitch prediction gain (5-bit, 32 entries)
SP_PITCH_GAIN_TABLE: List[float] = [
    0.049805, 0.112793, 0.175781, 0.238281, 0.301270, 0.364258, 0.427246, 0.490234,
    0.553223, 0.615723, 0.678711, 0.741699, 0.804688, 0.867676, 0.930176, 0.993164,
    1.056152, 1.119141, 1.182129, 1.245117, 1.307617, 1.370605, 1.433594, 1.496582,
    1.559570, 1.622559, 1.685059, 1.748047, 1.811035, 1.874023, 1.937012, 2.000000,
]

# SP Excitation gain (6-bit, 64 entries)
SP_EXCITATION_GAIN_TABLE: List[float] = [
       0,    4,    8,   13,   17,   22,   26,   31,   35,   40,
      44,   48,   53,   58,   63,   69,   76,   83,   91,   99,
     109,  119,  130,  142,  155,  170,  185,  203,  222,  242,
     265,  290,  317,  346,  378,  414,  452,  494,  540,  591,
     646,  706,  771,  843,  922, 1007, 1101, 1204, 1316, 1438,
    1572, 1719, 1879, 2053, 2244, 2453, 2682, 2931, 3204, 3502,
    3828, 4184, 4574, 5000,
]

# SP/QP shared pulse amplitude table (3-bit, 8 entries)
PULSE_AMP_TABLE: List[float] = [
    -0.951599, -0.679718, -0.407837, -0.135956,
     0.135956,  0.407837,  0.679718,  0.951599,
]

# QP Pitch prediction gain (6-bit, 64 entries)
QP_PITCH_GAIN_TABLE: List[float] = [
    0.004913, 0.056367, 0.102669, 0.145092, 0.184286, 0.220170, 0.252640, 0.281841,
    0.308202, 0.332237, 0.354531, 0.375491, 0.395460, 0.414675, 0.433337, 0.451622,
    0.469648, 0.487486, 0.505255, 0.523016, 0.540824, 0.558764, 0.576890, 0.595276,
    0.613963, 0.632917, 0.652245, 0.671900, 0.691902, 0.712322, 0.733015, 0.753909,
    0.774967, 0.796116, 0.817233, 0.838156, 0.858900, 0.879346, 0.899405, 0.919040,
    0.938366, 0.957462, 0.976668, 0.996526, 1.017693, 1.041066, 1.066882, 1.095219,
    1.126158, 1.159959, 1.196753, 1.236515, 1.279487, 1.325996, 1.376201, 1.429902,
    1.487140, 1.548301, 1.613491, 1.682657, 1.755914, 1.833605, 1.914886, 1.999406,
]

# QP Excitation gain (6-bit, 64 entries)
QP_EXCITATION_GAIN_TABLE: List[float] = [
      3.928,   7.069,  10.993,  16.465,  23.856,  32.753,  42.893,  54.076,
     66.160,  79.016,  92.493, 106.558, 121.106, 136.128, 151.663, 167.700,
    184.251, 201.424, 219.212, 237.740, 257.014, 277.134, 298.164, 320.054,
    342.913, 366.849, 391.851, 418.102, 445.564, 474.334, 504.476, 536.280,
    569.771, 604.926, 642.050, 681.112, 722.397, 766.071, 812.234, 861.189,
    913.161, 968.356, 1027.220, 1089.687, 1156.595, 1228.228, 1305.279, 1387.811,
    1476.597, 1572.636, 1675.856, 1789.017, 1911.832, 2045.863, 2194.195, 2360.133,
    2545.084, 2752.592, 2991.921, 3271.340, 3603.855, 4004.808, 4476.587, 4970.296,
]

# QP Pulse amplitude table (3-bit, 8 entries) — asymmetric, differs from SP
QP_PULSE_AMP_TABLE: List[float] = [
    -0.921705, -0.628998, -0.397315, -0.140886,
     0.206959,  0.433678,  0.652927,  0.931249,
]


# =============================================================================
# DS2 Header Parser
# =============================================================================

@dataclass
class DS2Header:
    """Parsed DS2 file header metadata."""
    magic: bytes
    device_model: str
    file_id: int
    creation_timestamp: str
    modification_timestamp: str
    duration_str: str
    duration_seconds: int
    serial_number: str
    author: str
    work_type: str
    memo: str
    codec_mode: int  # 0=SP, 6=QP
    sample_rate: int
    total_frames: int
    audio_data_offset: int = DS2_HEADER_SIZE
    audio_data_size: int = 0

    @property
    def creation_datetime(self) -> str:
        """Creation time as YYYY-MM-DD HH:MM:SS, or '' if the recorder left it unset."""
        ts = self.creation_timestamp
        if len(ts) != 12 or not (ts.isascii() and ts.isdigit()):
            return ''
        try:
            return str(datetime(2000 + int(ts[:2]), *(int(ts[i:i + 2]) for i in range(2, 12, 2))))
        except ValueError:
            return ''


def parse_ds2_header(data: bytes) -> DS2Header:
    """
    Parse the 1536-byte DS2 file header.

    Header layout (based on binary analysis):
      0x0000: 03 64 73 32   — Magic bytes (\\x03ds2)
      0x0004: 02 00 03 00   — Version/sub-version
      0x0008: 03 00 00 00   — Unknown
      0x000C: Device model   — Null-terminated string (e.g., "DPM 6000")
      0x001C: File ID        — 2-byte LE (e.g., 5018)
      0x0026: Creation TS    — 12 ASCII digits YYMMDDHHMMSS
      0x0032: Modification TS — 12 ASCII digits YYMMDDHHMMSS
      0x003E: Duration       — 6 ASCII digits HHMMSS
      0x0200: Second header section
      0x0202: 2-byte LE      — Related to sample rate (6000 for device)
      0x0204: Serial number  — 12 ASCII bytes
      0x0210: Codec info byte
      0x0212: 4-byte LE      — Total duration in ms (approx)
      0x0240: Author         — Null-terminated, 32-byte slot
      0x025E: Device ID      — Null-terminated, 32-byte slot
      0x027C: Work type      — Null-terminated, 32-byte slot
      0x029A: Memo           — Null-terminated, 32-byte slot
      0x0600: Audio data starts
    """
    if len(data) < DS2_HEADER_SIZE:
        raise ValueError(f"File too small for DS2 header: {len(data)} bytes")

    magic = data[:4]
    if magic != DS2_MAGIC:
        raise ValueError(f"Invalid DS2 magic: {magic.hex()} (expected 03647332)")

    def read_null_str(offset: int, max_len: int) -> str:
        """Read a null-terminated string from offset."""
        end = data.index(0, offset, offset + max_len) if 0 in data[offset:offset + max_len] else offset + max_len
        return data[offset:end].strip(b'\x00\xff').decode('ascii', errors='replace')

    device_model = read_null_str(0x0C, 16)
    file_id = struct.unpack_from('<H', data, 0x1C)[0]
    creation_ts = data[0x26:0x32].decode('ascii', errors='replace')
    modification_ts = data[0x32:0x3E].decode('ascii', errors='replace')
    duration_str = data[0x3E:0x44].decode('ascii', errors='replace')

    # Parse duration HHMMSS
    try:
        hh, mm, ss = int(duration_str[0:2]), int(duration_str[2:4]), int(duration_str[4:6])
        duration_secs = hh * 3600 + mm * 60 + ss
    except (ValueError, IndexError):
        duration_secs = 0

    serial = data[0x204:0x210].decode('ascii', errors='replace')
    author = read_null_str(0x240, 30)
    work_type = read_null_str(0x27C, 30)
    memo = read_null_str(0x29A, 30)

    # Detect codec mode from first audio block header byte 4
    codec_mode = data[DS2_HEADER_SIZE + 4] if len(data) > DS2_HEADER_SIZE + 5 else 0
    sample_rate = QP_SAMPLE_RATE if codec_mode >= 6 else SP_SAMPLE_RATE

    # Count total frames from all block headers
    num_blocks = (len(data) - DS2_HEADER_SIZE) // DS2_BLOCK_SIZE
    total_frames = 0
    for bi in range(num_blocks):
        block_offset = DS2_HEADER_SIZE + bi * DS2_BLOCK_SIZE
        if block_offset + 3 <= len(data):
            total_frames += data[block_offset + 2]

    audio_data_size = len(data) - DS2_HEADER_SIZE

    return DS2Header(
        magic=magic,
        device_model=device_model,
        file_id=file_id,
        creation_timestamp=creation_ts,
        modification_timestamp=modification_ts,
        duration_str=duration_str,
        duration_seconds=duration_secs,
        serial_number=serial,
        author=author,
        work_type=work_type,
        memo=memo,
        codec_mode=codec_mode,
        sample_rate=sample_rate,
        total_frames=total_frames,
        audio_data_size=audio_data_size,
    )


# =============================================================================
# Bitstream Reader
# =============================================================================

class BitstreamReader:
    """
    MSB-first bitstream reader for 16-bit little-endian words.

    This matches the DssDecoder.dll function FUN_10017460:
    - Read 16-bit words in little-endian byte order
    - Within each word, consume bits from MSB (bit 15) to LSB (bit 0)
    - Fields span word boundaries seamlessly

    Both SP and QP codecs use this same bitstream reader.
    """

    def __init__(self, data: bytes) -> None:
        # An odd trailing byte cannot form a word and is ignored.
        self._words = array('H', data[:len(data) & ~1])
        if sys.byteorder == 'big':
            self._words.byteswap()
        self._next_word = 0
        self._pending = 0        # Loaded bits that have not been returned yet
        self._pending_count = 0

    def read_bits(self, n: int) -> int:
        """
        Read n bits from the bitstream, MSB first.

        Returns an integer with the read bits right-aligned. Bits past the end
        of the data read as zero.
        """
        if n <= 0:
            return 0

        pending = self._pending
        count = self._pending_count
        while count < n:
            index = self._next_word
            word = self._words[index] if index < len(self._words) else 0
            self._next_word = index + 1
            pending = (pending << 16) | word
            count += 16

        count -= n
        self._pending = pending & ((1 << count) - 1)
        self._pending_count = count
        return pending >> count


# =============================================================================
# DS2 Demuxer
# =============================================================================

def _sp_packet_bytes(total_frames: int, first_swap: int) -> int:
    """Payload bytes the SP demuxer consumes for total_frames packets.

    Swap frames take 40 bytes and no-swap frames take 42, alternating from first_swap.
    """
    swap_frames = (total_frames + 1) // 2 if first_swap else total_frames // 2
    return ((DSS_SP_PACKET_SIZE - 2) * swap_frames
            + DSS_SP_PACKET_SIZE * (total_frames - swap_frames))


def _sp_frames_supported(available_bytes: int, first_swap: int) -> int:
    # A trailing partial frame counts, because the decoder zero-fills it.
    pairs, rest = divmod(available_bytes, 2 * DSS_SP_PACKET_SIZE - 2)
    first_size = DSS_SP_PACKET_SIZE - 2 if first_swap else DSS_SP_PACKET_SIZE
    return 2 * pairs + (rest > 0) + (rest > first_size)


def _qp_frames_supported(available_bytes: int) -> int:
    # A trailing partial frame counts, because the reader zero-fills it.
    return math.ceil(available_bytes / (QP_FRAME_BITS // 8))


def _warn_clamped_frames(declared: int, usable: int) -> None:
    if usable < declared:
        print(f"  Warning: DS2 header declares {declared} frames but the payload holds "
              f"{usable}; decoding {usable} frames")


def _check_duration_cap(total_frames: int, sample_rate: int,
                        samples_per_frame: int) -> None:
    if total_frames * samples_per_frame > MAX_AUDIO_SECONDS * sample_rate:
        raise ValueError(f"DS2 audio exceeds the {MAX_AUDIO_SECONDS}-second decode limit")


def demux_ds2(data: bytes) -> Tuple[Any, int, str]:
    """
    Read DS2 file and extract audio frame data.

    SP mode (codec byte 0-1): Uses byte-swap alternation demuxing.
      Returns list of 42-byte packets, one per frame.

    QP mode (codec byte 6-7): Continuous bitstream.
      Returns single bytes object containing concatenated 506-byte payloads.

    Returns:
        (frame_data, total_frames, mode_str)
        - mode_str is 'sp' or 'qp'
    """
    if data[:4] != DS2_MAGIC:
        raise ValueError(f"Not a DS2 file (magic: {data[:4].hex()})")

    num_blocks = (len(data) - DS2_HEADER_SIZE) // DS2_BLOCK_SIZE
    if num_blocks <= 0:
        raise ValueError("DS2 file has no audio data blocks")

    trailing = (len(data) - DS2_HEADER_SIZE) % DS2_BLOCK_SIZE
    if trailing:
        print(f"  Warning: DS2 file ends inside a block; ignoring the last {trailing} bytes")

    # Detect format from first block header byte 4
    format_type = data[DS2_HEADER_SIZE + 4]

    # Count total frames from all block headers (byte 2 of each block)
    total_frames = 0
    for bi in range(num_blocks):
        total_frames += data[DS2_HEADER_SIZE + bi * DS2_BLOCK_SIZE + 2]

    # Frame counts are untrusted. The duration cap rejects outright; the per-segment
    # and SP totals below are clamped to what the payload can hold.
    if format_type >= 6:
        _check_duration_cap(total_frames, QP_SAMPLE_RATE, QP_SAMPLES_PER_FRAME)
    else:
        _check_duration_cap(total_frames, SP_SAMPLE_RATE, SP_SAMPLES_PER_FRAME)

    if format_type >= 6:
        # QP mode: continuous bitstream, segmented by recording pauses
        segments = []
        current_stream = bytearray()
        current_frames = 0
        prev_byte1 = -1
        
        for bi in range(num_blocks):
            bstart = DS2_HEADER_SIZE + bi * DS2_BLOCK_SIZE
            b1 = data[bstart + 1]
            b2 = data[bstart + 2]
            
            # A new cycle starts with byte1 = 0x03. If the previous block wasn't
            # the natural end of a cycle (0x04), a pause/edit occurred.
            if current_stream and b1 == 0x03 and prev_byte1 != 0x04:
                segments.append((bytes(current_stream), current_frames))
                current_stream = bytearray()
                current_frames = 0
                
            current_stream.extend(data[bstart + DS2_BLOCK_HEADER_SIZE : bstart + DS2_BLOCK_SIZE])
            current_frames += b2
            prev_byte1 = b1
            
        if current_stream:
            segments.append((bytes(current_stream), current_frames))
            
        usable_segments = []
        usable_total = 0
        for stream, seg_frames in segments:
            usable = min(seg_frames, _qp_frames_supported(len(stream)))
            usable_segments.append((stream, usable))
            usable_total += usable
        _warn_clamped_frames(total_frames, usable_total)

        return usable_segments, usable_total, 'qp'
    else:
        # SP mode: byte-swap alternation demuxing
        
        stream = bytearray()
        for bi in range(num_blocks):
            bstart = DS2_HEADER_SIZE + bi * DS2_BLOCK_SIZE
            stream.extend(data[bstart + DS2_BLOCK_HEADER_SIZE : bstart + DS2_BLOCK_SIZE])
            
        # Initialize swap state from bit 7 of first block's byte0
        swap = (data[DS2_HEADER_SIZE] >> 7) & 1
        usable_frames = min(total_frames, _sp_frames_supported(len(stream), swap))
        _warn_clamped_frames(total_frames, usable_frames)
        total_frames = usable_frames
        swap_byte = 0
        pos = 0
        frame_packets: List[bytes] = []

        for fi in range(total_frames):
            pkt = bytearray(DSS_SP_PACKET_SIZE + 1)

            if swap:
                # Swap frame: read 40 bytes into pkt[3..43],
                # then shift even-indexed bytes
                read_size = 40
                end = min(pos + read_size, len(stream))
                # Clamp: a negative length would shrink pkt and crash the shift below
                n = max(0, end - pos)
                pkt[3:3 + n] = stream[pos:pos + n]
                pos += read_size

                # Shift even-indexed bytes: pkt[i] = pkt[i+4] for i in 0,2,4,...,40
                for i in range(0, DSS_SP_PACKET_SIZE - 2, 2):
                    pkt[i] = pkt[i + 4]
                pkt[DSS_SP_PACKET_SIZE] = 0
                pkt[1] = swap_byte
            else:
                # No-swap frame: read 42 bytes directly
                read_size = DSS_SP_PACKET_SIZE
                end = min(pos + read_size, len(stream))
                n = max(0, end - pos)
                pkt[:n] = stream[pos:pos + n]
                pos += read_size
                swap_byte = pkt[DSS_SP_PACKET_SIZE - 2]

            # Zero out byte at position 40 before decoding
            pkt[DSS_SP_PACKET_SIZE - 2] = 0
            swap ^= 1
            frame_packets.append(bytes(pkt[:DSS_SP_PACKET_SIZE]))

        return frame_packets, total_frames, 'sp'


# =============================================================================
# Codec Algorithms
# =============================================================================

@lru_cache(maxsize=None)
def load_codebook(path: str, num_coeffs: int) -> List[List[float]]:
    """
    Load per-coefficient reflection codebook vectors from .npz file.

    Each codebook[i] is a list of f64 values. The index read from
    the bitstream selects one entry as the dequantized reflection coefficient.

    The result is cached and shared, so a batch reads each file once. Do not modify it.
    """
    with np.load(path) as data:
        codebook = [data[f'coeff_{i}'].astype(np.float64).tolist() for i in range(num_coeffs)]

    # SP coeff_13 fix: the DLL only has 4 entries but we need 8 (3-bit index)
    # Use the FFmpeg DSS SP row 13 table as fallback
    if num_coeffs == 14 and len(codebook[13]) < 8:
        ffmpeg_row13 = [-11239, -7220, -4040, -1406, 971, 3321, 6006, 9697]
        codebook[13] = [value / 32768 for value in ffmpeg_row13]

    return codebook


def dequantize_reflection_coeffs(indices: Sequence[int], codebook: List[List[float]],
                                 num_coeffs: int) -> List[float]:
    """Look up reflection coefficients from codebook indices."""
    return [codebook[i][min(indices[i], len(codebook[i]) - 1)]
            for i in range(num_coeffs)]


def lattice_synthesis(excitation: Sequence[float], coeffs: Sequence[float],
                      state: Sequence[float]) -> Tuple[List[float], List[float]]:
    """
    Normalized lattice synthesis filter.

    Matches DssDecoder.dll FUN_10019d40. This is NOT a standard LPC filter —
    it operates directly on reflection coefficients using a lattice structure.

    The lattice filter processes the excitation signal through P stages,
    where P is the number of reflection coefficients. Each stage applies:
      acc = acc - state[k] * coeffs[k]
      state[k+1] = coeffs[k] * acc + state[k]

    This is the reference version. The decoder runs the unrolled versions below, which
    must do the same operations in the same order to give bit-identical output.

    Args:
        excitation: Input excitation signal (subframe_size samples)
        coeffs: Reflection coefficients (P values)
        state: Filter state (P values, not modified)

    Returns:
        (output, new_state): Filtered output samples and updated state
    """
    last = len(coeffs) - 1
    last_coeff = coeffs[last]
    stages = [(k, coeffs[k]) for k in range(last - 1, -1, -1)]
    temp = list(state)
    output = []

    for sample in excitation:
        # Start with excitation minus last stage contribution
        acc = sample - temp[last] * last_coeff
        # Process lattice stages from P-2 down to 0
        for k, coeff in stages:
            value = temp[k]
            acc -= value * coeff
            temp[k + 1] = coeff * acc + value
        temp[0] = acc
        output.append(acc)

    return output, temp


# The filter is the hot loop of the decoder. Every sample depends on the previous one, so
# it cannot be vectorized. Writing the stages out with one local variable per coefficient
# and state value avoids list indexing and cuts decoding time by a quarter to a third.

def _lattice_synthesis_14(excitation: Sequence[float], coeffs: Sequence[float],
                          state: Sequence[float]) -> Tuple[List[float], List[float]]:
    """lattice_synthesis for exactly 14 stages, with the inner loop written out."""
    (c0, c1, c2, c3, c4, c5, c6,
     c7, c8, c9, c10, c11, c12, c13) = coeffs
    (s0, s1, s2, s3, s4, s5, s6,
     s7, s8, s9, s10, s11, s12, s13) = state
    output = []

    for sample in excitation:
        acc = sample - s13 * c13
        acc -= s12 * c12
        s13 = c12 * acc + s12
        acc -= s11 * c11
        s12 = c11 * acc + s11
        acc -= s10 * c10
        s11 = c10 * acc + s10
        acc -= s9 * c9
        s10 = c9 * acc + s9
        acc -= s8 * c8
        s9 = c8 * acc + s8
        acc -= s7 * c7
        s8 = c7 * acc + s7
        acc -= s6 * c6
        s7 = c6 * acc + s6
        acc -= s5 * c5
        s6 = c5 * acc + s5
        acc -= s4 * c4
        s5 = c4 * acc + s4
        acc -= s3 * c3
        s4 = c3 * acc + s3
        acc -= s2 * c2
        s3 = c2 * acc + s2
        acc -= s1 * c1
        s2 = c1 * acc + s1
        acc -= s0 * c0
        s1 = c0 * acc + s0
        s0 = acc
        output.append(acc)

    return output, [s0, s1, s2, s3, s4, s5, s6,
                    s7, s8, s9, s10, s11, s12, s13]


def _lattice_synthesis_16(excitation: Sequence[float], coeffs: Sequence[float],
                          state: Sequence[float]) -> Tuple[List[float], List[float]]:
    """lattice_synthesis for exactly 16 stages, with the inner loop written out."""
    (c0, c1, c2, c3, c4, c5, c6, c7,
     c8, c9, c10, c11, c12, c13, c14, c15) = coeffs
    (s0, s1, s2, s3, s4, s5, s6, s7,
     s8, s9, s10, s11, s12, s13, s14, s15) = state
    output = []

    for sample in excitation:
        acc = sample - s15 * c15
        acc -= s14 * c14
        s15 = c14 * acc + s14
        acc -= s13 * c13
        s14 = c13 * acc + s13
        acc -= s12 * c12
        s13 = c12 * acc + s12
        acc -= s11 * c11
        s12 = c11 * acc + s11
        acc -= s10 * c10
        s11 = c10 * acc + s10
        acc -= s9 * c9
        s10 = c9 * acc + s9
        acc -= s8 * c8
        s9 = c8 * acc + s8
        acc -= s7 * c7
        s8 = c7 * acc + s7
        acc -= s6 * c6
        s7 = c6 * acc + s6
        acc -= s5 * c5
        s6 = c5 * acc + s5
        acc -= s4 * c4
        s5 = c4 * acc + s4
        acc -= s3 * c3
        s4 = c3 * acc + s3
        acc -= s2 * c2
        s3 = c2 * acc + s2
        acc -= s1 * c1
        s2 = c1 * acc + s1
        acc -= s0 * c0
        s1 = c0 * acc + s0
        s0 = acc
        output.append(acc)

    return output, [s0, s1, s2, s3, s4, s5, s6, s7,
                    s8, s9, s10, s11, s12, s13, s14, s15]


_UNROLLED_LATTICE = {
    SP_NUM_COEFFS: _lattice_synthesis_14,
    QP_NUM_COEFFS: _lattice_synthesis_16,
}


def decode_combined_pitch(combined: int, pitch_range: int, min_pitch: int,
                          delta_range: int, num_subframes: int) -> List[int]:
    """
    Decode SP combined pitch value into per-subframe pitch lags.

    The 24-bit combined pitch encodes 4 subframe pitch lags using a
    mixed-radix number system: first subframe is absolute, rest are deltas.

    Decoding:
      p0_idx = combined % pitch_range  → pitch[0] = p0_idx + min_pitch
      For each subsequent subframe:
        delta = (combined // ...) % delta_range
        base = max(min_pitch, prev - half_delta)  [clamped to valid range]
        pitch[i] = base + delta
    """
    p0_idx = combined % pitch_range
    remaining = combined // pitch_range

    deltas = []
    for i in range(num_subframes - 2):
        deltas.append(remaining % delta_range)
        remaining //= delta_range
    deltas.append(min(remaining, delta_range - 1))

    pitches = [p0_idx + min_pitch]
    for delta_idx in deltas:
        prev = pitches[-1]
        half_delta = delta_range // 2 - 1
        upper_limit = min_pitch + pitch_range - 1 - half_delta
        if prev > upper_limit:
            base = upper_limit - half_delta
        else:
            base = max(min_pitch, prev - half_delta)
        pitches.append(base + delta_idx)

    return pitches


@lru_cache(maxsize=None)
def _binomial_column(n: int, i: int) -> Tuple[int, ...]:
    return tuple(math.comb(v, i) for v in range(n))


def decode_combinatorial_index(index: int, n: int, k: int) -> List[int]:
    """
    Decode a combinatorial number system index to k positions from {0..n-1}.

    The combinatorial number system represents a k-subset of {0..n-1} as
    a unique integer. This function reverses that encoding.

    Positions are returned in DESCENDING order (do NOT sort!) — this matches
    the DLL's behavior and affects the pulse excitation pattern.
    """
    positions = []
    remaining = index
    for i in range(k, 0, -1):
        # Largest v with C(v, i) <= remaining
        column = _binomial_column(n, i)
        v = bisect_right(column, remaining) - 1
        positions.append(v)
        remaining -= column[v]
    return positions


# =============================================================================
# DS2 Decoder Class
# =============================================================================

class DS2Decoder:
    """
    Complete DS2 audio decoder supporting both SP and QP modes.

    Usage:
        decoder = DS2Decoder()
        samples, header = decoder.decode_file('recording.DS2')
        # samples is a numpy int16 array at decoder.sample_rate
    """

    def __init__(self, mode: str = 'sp', codebook_dir: Optional[str] = None,
                 progress: Optional[FrameProgress] = None) -> None:
        """
        Initialize decoder for given mode.

        Args:
            mode: 'sp' for Standard Play (12kHz) or 'qp' for Quality Play (16kHz)
            codebook_dir: Directory containing ds2_lsp_codebook.npz and
                          ds2_qp_codebook.npz files. Defaults to script directory.
            progress: Optional callback invoked after each decoded frame
        """
        if codebook_dir is None:
            codebook_dir = os.path.dirname(os.path.abspath(__file__))
        self.codebook_dir = codebook_dir
        self.progress = progress
        self._set_mode(mode)

    def _set_mode(self, mode: str) -> None:
        self.mode = mode
        codebook_dir = self.codebook_dir

        if mode == 'sp':
            self.sample_rate = SP_SAMPLE_RATE
            self.num_coeffs = SP_NUM_COEFFS
            self.num_subframes = SP_NUM_SUBFRAMES
            self.subframe_size = SP_SUBFRAME_SIZE
            self.samples_per_frame = SP_SAMPLES_PER_FRAME
            self.min_pitch = SP_MIN_PITCH
            self.max_pitch = SP_MAX_PITCH
            self.pitch_range = SP_PITCH_RANGE
            self.pitch_delta_range = SP_PITCH_DELTA_RANGE
            self.excitation_pulses = SP_EXCITATION_PULSES
            self.refl_bit_alloc = SP_REFL_BIT_ALLOC
            self.pitch_gain_bits = SP_PITCH_GAIN_BITS
            self.gain_bits = SP_GAIN_BITS
            self.pulse_bits = SP_PULSE_BITS
            self.combined_pitch_bits = SP_COMBINED_PITCH_BITS
            self.pitch_gain_table = SP_PITCH_GAIN_TABLE
            self.excitation_gain_table = SP_EXCITATION_GAIN_TABLE
            self.pulse_amp_table = PULSE_AMP_TABLE
            self.frame_bits = SP_FRAME_BITS
            self.codebook = load_codebook(
                os.path.join(codebook_dir, 'ds2_lsp_codebook.npz'),
                SP_NUM_COEFFS
            )
        else:
            self.sample_rate = QP_SAMPLE_RATE
            self.num_coeffs = QP_NUM_COEFFS
            self.num_subframes = QP_NUM_SUBFRAMES
            self.subframe_size = QP_SUBFRAME_SIZE
            self.samples_per_frame = QP_SAMPLES_PER_FRAME
            self.min_pitch = QP_MIN_PITCH
            self.max_pitch = QP_MAX_PITCH
            self.pitch_range = QP_PITCH_RANGE
            self.pitch_delta_range = QP_PITCH_DELTA_RANGE
            self.excitation_pulses = QP_EXCITATION_PULSES
            self.refl_bit_alloc = QP_REFL_BIT_ALLOC
            self.pitch_gain_bits = QP_PITCH_GAIN_BITS
            self.gain_bits = QP_GAIN_BITS
            self.pulse_bits = QP_PULSE_BITS
            self.pitch_gain_table = QP_PITCH_GAIN_TABLE
            self.excitation_gain_table = QP_EXCITATION_GAIN_TABLE
            self.pulse_amp_table = QP_PULSE_AMP_TABLE
            self.frame_bits = QP_FRAME_BITS
            self.codebook = load_codebook(
                os.path.join(codebook_dir, 'ds2_qp_codebook.npz'),
                QP_NUM_COEFFS
            )

        self.codebook_index_bits = math.ceil(math.log2(
            math.comb(self.subframe_size, self.excitation_pulses)
        ))
        self.reset()

    def reset(self) -> None:
        """Reset the state that persists across frames."""
        self.lattice_state = [0.0] * self.num_coeffs
        self.pitch_memory = [0.0] * (self.max_pitch + self.subframe_size)

    def decode_file(self, ds2_path: str) -> Tuple[np.ndarray, DS2Header]:
        """
        Decode a DS2 file to PCM samples.

        Returns:
            (samples, header): int16 numpy array and parsed header
        """
        with open(ds2_path, 'rb') as f:
            size = os.fstat(f.fileno()).st_size
            if size > MAX_FILE_BYTES:
                raise ValueError(f"DS2 file is larger than the {MAX_FILE_BYTES}-byte limit")
            data = f.read(size)

        header = parse_ds2_header(data)
        frame_data, total_frames, detected_mode = demux_ds2(data)
        del data  # The payload was copied out; a long recording should not be held twice

        # Switch mode if file doesn't match. demux_ds2 does not depend on the decoder
        # state, so its result is reused rather than demuxing (and warning) again.
        if detected_mode != self.mode:
            self._set_mode(detected_mode)

        self.reset()

        if self.mode == 'qp':
            samples = self._decode_qp_frames(frame_data, total_frames)
        else:
            samples = self._decode_sp_frames(frame_data, total_frames)

        return samples, header

    def _read_subframe(self, reader: BitstreamReader) -> Tuple[int, int, int, List[int]]:
        """Read (pitch gain index, codebook index, gain index, pulses) for one subframe."""
        return (
            reader.read_bits(self.pitch_gain_bits),
            reader.read_bits(self.codebook_index_bits),
            reader.read_bits(self.gain_bits),
            [reader.read_bits(self.pulse_bits) for _ in range(self.excitation_pulses)],
        )

    def _store_frame(self, out: np.ndarray, frame_index: int, total_frames: int,
                     samples: Sequence[float]) -> None:
        """Convert one frame to int16 in place and report progress."""
        start = frame_index * self.samples_per_frame
        frame_out = out[start:start + self.samples_per_frame]
        # astype truncates toward zero, matching the DLL's cvttsd2si instruction
        frame_out[:] = np.clip(np.array(samples, dtype=np.float64),
                               -32768, 32767).astype(np.int16)
        if self.progress is not None:
            self.progress(frame_index + 1, total_frames, frame_out)

    def _decode_sp_frames(self, frame_packets: List[bytes],
                          total_frames: int) -> np.ndarray:
        """Decode SP frames from byte-swap demuxed packets."""
        # Preallocated once; frames are written in place. Failed frames stay silent.
        out = np.empty(total_frames * self.samples_per_frame, dtype=np.int16)

        for fi in range(total_frames):
            try:
                reader = BitstreamReader(frame_packets[fi])
                refl_indices = [reader.read_bits(b) for b in self.refl_bit_alloc]
                subframes = [self._read_subframe(reader) for _ in range(self.num_subframes)]

                # The combined pitch (24 bits) sits at the end of the frame
                combined_pitch = reader.read_bits(self.combined_pitch_bits)
                pitches = decode_combined_pitch(
                    combined_pitch, self.pitch_range, self.min_pitch,
                    self.pitch_delta_range, self.num_subframes
                )
                samples = self._synthesize_frame(refl_indices, subframes, pitches)
            except Exception:
                samples = [0.0] * self.samples_per_frame
                self.reset()
            self._store_frame(out, fi, total_frames, samples)

        return out

    def _decode_qp_frames(self, segments: List[Tuple[bytes, int]], total_frames: int) -> np.ndarray:
        """Decode QP frames from continuous bitstream segments."""
        # Preallocated once from the clamped per-segment counts; frames are written in place.
        out = np.empty(total_frames * self.samples_per_frame, dtype=np.int16)
        frame_index = 0
        previous = 0.0  # De-emphasis state, carried across segments

        for stream, seg_frames in segments:
            reader = BitstreamReader(stream)
            # Reset codec state for each segment (e.g. after a recording pause)
            self.reset()

            for _ in range(seg_frames):
                try:
                    refl_indices = [reader.read_bits(b) for b in self.refl_bit_alloc]
                    subframes = []
                    pitches = []
                    for _ in range(self.num_subframes):
                        pitches.append(
                            reader.read_bits(QP_PITCH_BITS_PER_SUBFRAME) + self.min_pitch)
                        subframes.append(self._read_subframe(reader))
                    samples = self._synthesize_frame(refl_indices, subframes, pitches)
                except Exception:
                    samples = [0.0] * self.samples_per_frame
                    self.reset()
                    previous = 0.0

                # De-emphasis filter: y[n] = x[n] + 0.1*y[n-1]
                for i, sample in enumerate(samples):
                    previous = sample + QP_DEEMPHASIS * previous
                    samples[i] = previous

                self._store_frame(out, frame_index, total_frames, samples)
                frame_index += 1

        return out

    def _synthesize_frame(self, refl_indices: List[int],
                          subframes: List[Tuple[int, int, int, List[int]]],
                          pitches: List[int]) -> List[float]:
        """
        Synthesize one speech frame from decoded parameters.

        For each subframe:
          1. Build adaptive excitation from pitch memory
          2. Build fixed (sparse pulse) excitation from combinatorial codebook
          3. Combine: excitation = pitch_gain * adaptive + fixed
          4. Filter through lattice synthesis filter
          5. Update pitch memory with excitation
        """
        coeffs = dequantize_reflection_coeffs(
            refl_indices, self.codebook, self.num_coeffs
        )
        size = self.subframe_size
        synthesize = _UNROLLED_LATTICE[self.num_coeffs]

        frame: List[float] = []
        for (pitch_gain_idx, cb_index, gain_idx, pulses), pitch in zip(subframes, pitches):
            # --- Adaptive excitation (pitch prediction) ---
            memory = self.pitch_memory
            start = len(memory) - pitch
            if pitch < size:
                # Pitch shorter than subframe: repeat the last pitch period
                adaptive = (memory[start:] * (size // pitch + 1))[:size]
            else:
                adaptive = memory[start:start + size]

            pitch_gain = self.pitch_gain_table[pitch_gain_idx]
            excitation = [pitch_gain * value for value in adaptive]

            # --- Fixed excitation (sparse pulse codebook) ---
            # Pulses are summed first: an out-of-range index can repeat a position,
            # and adding them one by one to the excitation would round differently.
            gain = float(self.excitation_gain_table[gain_idx])
            fixed: Dict[int, float] = {}
            for pos, pulse in zip(
                    decode_combinatorial_index(cb_index, size, self.excitation_pulses), pulses):
                fixed[pos] = fixed.get(pos, 0.0) + self.pulse_amp_table[pulse] * gain
            for pos, amplitude in fixed.items():
                excitation[pos] += amplitude

            # --- Lattice synthesis filter ---
            output, self.lattice_state = synthesize(
                excitation, coeffs, self.lattice_state
            )

            # --- Update pitch memory ---
            self.pitch_memory = memory[size:] + excitation

            frame += output

        # Corrupt parameters can make the filter diverge. Without this check the bad
        # state would silence or distort every later frame. NaN fails the test as well.
        if not (max(frame) < _DIVERGENCE_LIMIT and min(frame) > -_DIVERGENCE_LIMIT
                and all(map(math.isfinite, frame))):
            raise ValueError("synthesis filter diverged")
        return frame


# =============================================================================
# Output Files
# =============================================================================

_TEMP_CREATE_ATTEMPTS = 5
_WAV_CHUNK_SAMPLES = 1 << 16


def _create_temp_beside(final_path: str) -> Tuple[int, str]:
    """Create a new temp file in final_path's directory and return (fd, path).

    O_EXCL means an existing file or symlink at the random name is never opened.
    The mode is 0o666, so the OS applies the process umask as it does for any new file.
    If the output already exists the temp file is private until it gets that file's mode,
    so a recording that was private is never readable by others while it is rewritten.
    """
    mode = 0o666 if _existing_output_mode(final_path) is None else 0o600
    directory = os.path.dirname(os.path.abspath(final_path))
    # The output name is left out of the temp name so a long output name cannot
    # push it past the filesystem's name length limit.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0)
    for _ in range(_TEMP_CREATE_ATTEMPTS):
        tmp_path = os.path.join(directory, f'.ds2-{secrets.token_hex(8)}.tmp')
        try:
            return os.open(tmp_path, flags, mode), tmp_path
        except FileExistsError:
            continue
    raise FileExistsError(f"could not create a unique temporary file in {directory}")


def _remove_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def check_output_folder(directory: str) -> None:
    """Raise OSError if no file can be created in directory, before any work is done."""
    fd, path = _create_temp_beside(os.path.join(directory, 'probe'))
    os.close(fd)
    _remove_quietly(path)


def _existing_output_mode(final_path: str) -> Optional[int]:
    """Mode of the existing regular file at final_path, or None if there is none.

    A symlink is not followed, so the mode of its target is never copied.
    """
    try:
        st = os.lstat(final_path)
    except FileNotFoundError:
        return None
    if stat.S_ISREG(st.st_mode):
        return stat.S_IMODE(st.st_mode)
    return None


def _apply_output_mode(tmp_path: str, final_path: str) -> None:
    # Only an existing regular file needs its mode restored. A new file keeps the
    # umask default from creation. Windows only honours the read-only bit, so skip it.
    if os.name == 'nt':
        return
    mode = _existing_output_mode(final_path)
    if mode is not None:
        os.chmod(tmp_path, mode)


def write_wav(wav_path: str, samples: np.ndarray, sample_rate: int) -> None:
    """
    Write mono int16 samples to a WAV file.

    Writes to a temp file and renames it into place, so an existing symlink at
    wav_path is replaced rather than written through.
    """
    fd, tmp_path = _create_temp_beside(wav_path)
    try:
        with os.fdopen(fd, 'wb') as f:
            with wave.open(f, 'wb') as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(sample_rate)
                # In chunks, so a long recording is not copied in memory a second time
                for start in range(0, len(samples), _WAV_CHUNK_SAMPLES):
                    w.writeframes(samples[start:start + _WAV_CHUNK_SAMPLES].tobytes())
        _apply_output_mode(tmp_path, wav_path)
        os.replace(tmp_path, wav_path)
    except BaseException:
        _remove_quietly(tmp_path)
        raise


# =============================================================================
# MP3 Encoding
# =============================================================================

# Bitrates (kbps) that MPEG-1 Layer III defines for the 44.1 kHz output.
MP3_BITRATES = (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)

# lameenc sizes its output buffer as 1.25 bytes per input sample plus 7200. Upsampling
# to 44.1 kHz can produce more than that, so one large encode() call fails (12 kHz input
# at 128 kbps breaks after about 7 seconds). Small chunks stay inside the fixed part.
_MP3_CHUNK_SAMPLES = 2048


def _id3_tag_bytes(metadata: Dict[str, str]) -> bytes:
    """Build an ID3v2 tag from optional 'title', 'artist' and 'date' values."""
    from mutagen.id3 import ID3, TDRC, TIT2, TPE1

    tags = ID3()
    for key, frame in (('title', TIT2), ('artist', TPE1), ('date', TDRC)):
        if metadata.get(key):
            tags.add(frame(encoding=3, text=[metadata[key]]))
    buffer = io.BytesIO()
    tags.save(buffer)
    return buffer.getvalue()


def encode_pcm_to_mp3(pcm_samples: np.ndarray, sample_rate: int,
                      output_path: str, bitrate: int = 128,
                      metadata: Optional[Dict[str, str]] = None,
                      progress: Optional[Callable[[int, int], None]] = None) -> None:
    """
    Encode PCM samples to MP3 using lameenc.
    Uses 44.1kHz output for maximum compatibility.

    Args:
        pcm_samples: int16 numpy array
        sample_rate: Input sample rate in Hz (12000 or 16000)
        output_path: Path for output MP3 file
        bitrate: MP3 bitrate in kbps, one of MP3_BITRATES (default 128)
        metadata: Optional dict with 'title', 'artist', 'date' keys
        progress: Optional callback invoked with (samples done, total samples)
    """
    if bitrate not in MP3_BITRATES:
        raise ValueError(f"Unsupported MP3 bitrate: {bitrate} kbps")

    import lameenc

    encoder = lameenc.Encoder()
    encoder.set_bit_rate(bitrate)
    encoder.set_in_sample_rate(sample_rate)
    # Force 44.1kHz output for universal compatibility (resampling handled by LAME)
    encoder.set_out_sample_rate(44100)
    encoder.set_channels(1)
    encoder.set_quality(2)  # 2 = high quality

    # Tags go in front of the audio in the temp file, so a tagging problem can never
    # damage audio that is already written. The temp file is then renamed into place,
    # so a symlink at output_path is replaced rather than followed.
    tags = _id3_tag_bytes(metadata) if metadata else b''
    total = len(pcm_samples)
    fd, tmp_path = _create_temp_beside(output_path)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(tags)
            # At least one call is needed even for empty audio: flush() fails without it.
            for start in range(0, max(total, 1), _MP3_CHUNK_SAMPLES):
                chunk = pcm_samples[start:start + _MP3_CHUNK_SAMPLES]
                f.write(encoder.encode(chunk.tobytes()))
                if progress is not None:
                    progress(start + len(chunk), total)
            f.write(encoder.flush())
        _apply_output_mode(tmp_path, output_path)
        os.replace(tmp_path, output_path)
    except BaseException:
        _remove_quietly(tmp_path)
        raise
