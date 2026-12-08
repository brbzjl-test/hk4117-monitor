"""Direct USB protocol for the HIK TB-4117-3/S (2bdf:0101).

This is an independent Python implementation of the public HCUSB/UVC protocol
description credited in THIRD_PARTY.md.  The camera performs the radiometric
calibration and returns a float32 Celsius value for every sensor pixel.
"""

from __future__ import annotations

import math
import struct
import threading
import time
from dataclasses import dataclass
from typing import Optional

from .region import MeasurementRegion


VID = 0x2BDF
PID = 0x0101
IF_CONTROL = 0
IF_STREAM = 1
EP_VIDEO_IN = 0x81
XU_UNIT_ID = 10

SET_CUR = 0x01
GET_CUR = 0x81
GET_LEN = 0x85
CLASS_INTERFACE_OUT = 0x21
CLASS_INTERFACE_IN = 0xA1
TIMEOUT_MS = 2_000
SENSOR_WIDTH = 120
SENSOR_HEIGHT = 160
FRMI_HEADER_SIZE = 132
FRMI_MAGICS = (
    b"FRMI",
    b"IMRF",
    bytes((0x73, 0x77, 0x82, 0x70)),
    bytes((0x70, 0x82, 0x77, 0x73)),
)


class CameraError(RuntimeError):
    """Readable camera/protocol failure."""


@dataclass(frozen=True)
class RadiometricFrame:
    width: int
    height: int
    temperatures: tuple[float, ...]
    jpeg: bytes
    captured_at: float

    def temperature_at(self, x: int, y: int) -> float:
        if not (0 <= x < self.width and 0 <= y < self.height):
            raise IndexError(f"pixel ({x}, {y}) is outside {self.width}x{self.height}")
        return self.temperatures[y * self.width + x]

    def stats(self, region: Optional[MeasurementRegion] = None) -> dict:
        x0, y0, x1, y1 = region.bounds(self.width, self.height) if region else (0, 0, self.width, self.height)
        valid = [
            (i, value)
            for y in range(y0, y1)
            for i in range(y * self.width + x0, y * self.width + x1)
            for value in (self.temperatures[i],)
            if math.isfinite(value) and -273.15 <= value <= 2_000.0
        ]
        if not valid:
            raise CameraError("temperature matrix contains no valid values")
        min_i, min_t = min(valid, key=lambda item: item[1])
        max_i, max_t = max(valid, key=lambda item: item[1])
        center_x, center_y = (x0 + x1) // 2, (y0 + y1) // 2
        return {
            "min": min_t,
            "min_x": min_i % self.width,
            "min_y": min_i // self.width,
            "max": max_t,
            "max_x": max_i % self.width,
            "max_y": max_i // self.width,
            "center": self.temperature_at(center_x, center_y),
            "center_x": center_x,
            "center_y": center_y,
            "mean": sum(value for _, value in valid) / len(valid),
        }


def parse_radiometric_payload(payload: bytes, captured_at: Optional[float] = None) -> RadiometricFrame:
    """Validate and decode a command-2046 payload."""
    if len(payload) < 27:
        raise CameraError(f"2046 response is too short ({len(payload)} bytes)")
    jpeg_len, width, height, temp_bytes = struct.unpack_from("<IIII", payload, 1)
    if not (1 <= width <= 2_048 and 1 <= height <= 2_048):
        raise CameraError(f"invalid radiometric dimensions {width}x{height}")
    expected = width * height * 4
    if temp_bytes != expected:
        raise CameraError(f"temperature block is {temp_bytes} bytes, expected {expected}")
    jpeg_start = 27
    jpeg_end = jpeg_start + jpeg_len
    temp_end = jpeg_end + temp_bytes
    if temp_end > len(payload):
        raise CameraError(f"truncated 2046 response ({len(payload)} < {temp_end})")
    temperatures = struct.unpack_from(f"<{width * height}f", payload, jpeg_end)
    if not all(math.isfinite(value) for value in temperatures):
        raise CameraError("temperature matrix contains NaN or infinity")
    return RadiometricFrame(
        width=width,
        height=height,
        temperatures=temperatures,
        jpeg=payload[jpeg_start:jpeg_end],
        captured_at=time.time() if captured_at is None else captured_at,
    )


def parse_stream_temperature_frame(
    payload: bytes, captured_at: Optional[float] = None
) -> Optional[RadiometricFrame]:
    """Decode a high-rate ``FRMI`` temperature frame, or return ``None``.

    Newer TB-4117 firmware can stream the factory-calibrated matrix instead of
    MJPEG after thermal-stream coding type 2 is selected.  Mode 0 carries f32
    Celsius; mode 1 carries uint16 values with camera-provided scale/offset.
    """
    candidates = []
    for magic in FRMI_MAGICS:
        position = payload.find(magic)
        if position >= 0:
            candidates.append(position)
    for start in sorted(set(candidates)):
        if start + 16 > len(payload):
            continue
        header_size = struct.unpack_from("<I", payload, start + 4)[0]
        if not 16 <= header_size <= 65_536:
            continue
        data_size = struct.unpack_from("<I", payload, start + 12)[0]
        rt_start = start + 16
        if rt_start + 64 > len(payload):
            continue
        width = struct.unpack_from("<I", payload, rt_start + 28)[0]
        height = struct.unpack_from("<I", payload, rt_start + 32)[0]
        pixel_count = SENSOR_WIDTH * SENSOR_HEIGHT
        # Firmware variants do not always fill TmDataMode consistently. The
        # declared payload size is unambiguous for this sensor and is also how
        # the public UVC protocol distinguishes f32 from scaled uint16 data.
        if data_size in (pixel_count * 4, pixel_count * 4 + 4):
            mode = 0
        elif data_size in (pixel_count * 2, pixel_count * 2 + 4):
            mode = 1
        else:
            mode = struct.unpack_from("<I", payload, rt_start + 48)[0]
            if mode not in (0, 1):
                continue
        scale = max(1, struct.unpack_from("<I", payload, rt_start + 52)[0])
        offset = struct.unpack_from("<I", payload, rt_start + 56)[0]
        matrix_bytes = pixel_count * (2 if mode == 1 else 4)
        data_start = start + header_size + (4 if data_size == matrix_bytes + 4 else 0)
        if data_start + matrix_bytes > len(payload):
            continue

        if mode == 0:
            values = list(struct.unpack_from(f"<{pixel_count}f", payload, data_start))
            finite_values = [value for value in values if math.isfinite(value)]
            if finite_values and 150.0 < sum(finite_values) / len(finite_values) < 500.0:
                values = [value - 273.15 for value in values]
            holes = sum(value == 0.0 for value in values)
            if 0 < holes <= pixel_count // 100:
                first = next((value for value in values if value != 0.0 and math.isfinite(value)), 0.0)
                previous = first
                for index, value in enumerate(values):
                    if value == 0.0:
                        values[index] = previous
                    else:
                        previous = value
        else:
            raw = struct.unpack_from(f"<{pixel_count}H", payload, data_start)
            values = [value / scale + offset for value in raw]
            if sum(values) / len(values) > 150.0:
                values = [value - 273.15 for value in values]

        bad = sum(not math.isfinite(value) or value < -60.0 or value > 1_000.0 for value in values)
        if bad * 100 > pixel_count:
            continue
        if (width, height) == (SENSOR_HEIGHT, SENSOR_WIDTH):
            values = [
                values[(SENSOR_WIDTH - 1 - x) * SENSOR_HEIGHT + y]
                for y in range(SENSOR_HEIGHT)
                for x in range(SENSOR_WIDTH)
            ]
        return RadiometricFrame(
            width=SENSOR_WIDTH,
            height=SENSOR_HEIGHT,
            temperatures=tuple(values),
            jpeg=b"",
            captured_at=time.time() if captured_at is None else captured_at,
        )
    return None


def stream_temperature_frame_length(payload: bytes) -> Optional[int]:
    """Return the complete FRMI frame length declared by its header.

    Some 4117 firmware does not set the UVC EOF bit for thermal frames. The
    FRMI header still contains reliable header/data lengths, so it can delimit
    a frame without waiting for EOF or a frame-id transition.
    """
    for magic in FRMI_MAGICS:
        start = payload.find(magic)
        if start < 0 or start + 16 > len(payload):
            continue
        header_size = struct.unpack_from("<I", payload, start + 4)[0]
        data_size = struct.unpack_from("<I", payload, start + 12)[0]
        total = start + header_size + data_size
        if 16 <= header_size <= 65_536 and 0 < data_size <= 8 * 1024 * 1024:
            if total <= 8 * 1024 * 1024:
                return total
    return None


class HK4117:
    """Claim, stream, and read factory-calibrated temperatures from a 4117."""

    def __init__(self) -> None:
        self._device = None
        self._usb = None
        self._usb_util = None
        self._stop = threading.Event()
        self._stream_ready = threading.Event()
        self._pump_thread: Optional[threading.Thread] = None
        self._transfer_lock = threading.RLock()
        self._original_compensation: Optional[bytes] = None
        self._original_stream_parameter: Optional[bytes] = None
        self._temperature_stream_active = False
        self._temperature_condition = threading.Condition()
        self._temperature_frame: Optional[RadiometricFrame] = None
        self._temperature_sequence = 0
        self._frame_buffer = bytearray()
        self._frame_fid: Optional[int] = None
        self._bulk_read_size = 65_536
        self._max_stream_frame = 0
        self.streaming_jpeg: bytes = b""
        self.stream_diagnostic = "尚未尝试高速流"

    @property
    def connected(self) -> bool:
        return self._device is not None

    @property
    def temperature_stream_active(self) -> bool:
        return self._temperature_stream_active

    def open(self) -> None:
        try:
            import libusb_package
            import usb.core
            import usb.util
        except ImportError as exc:
            raise CameraError("missing USB dependencies; run run.command to install them") from exc

        backend = libusb_package.get_libusb1_backend()
        device = usb.core.find(idVendor=VID, idProduct=PID, backend=backend)
        if device is None:
            raise CameraError("HK4117 not found (expected USB device 2bdf:0101)")

        self._usb = usb.core
        self._usb_util = usb.util
        self._device = device
        claimed = []
        try:
            for interface in (IF_CONTROL, IF_STREAM):
                try:
                    if device.is_kernel_driver_active(interface):
                        device.detach_kernel_driver(interface)
                except (NotImplementedError, usb.core.USBError):
                    pass
                usb.util.claim_interface(device, interface)
                claimed.append(interface)
        except usb.core.USBError as exc:
            for interface in reversed(claimed):
                try:
                    usb.util.release_interface(device, interface)
                except usb.core.USBError:
                    pass
            self._device = None
            if getattr(exc, "errno", None) == 13:
                raise CameraError(
                    "macOS denied direct USB access. Close camera apps and start with run.command "
                    "so the system can request administrator authorization."
                ) from exc
            raise CameraError(f"cannot claim HK4117 USB interfaces: {exc}") from exc

    def start(self) -> None:
        if self._device is None:
            self.open()
        self._commit_default_stream()

        self._stop.clear()
        self._stream_ready.clear()
        self._pump_thread = threading.Thread(target=self._pump_stream, name="hk4117-stream", daemon=True)
        self._pump_thread.start()
        if not self._stream_ready.wait(5.0):
            raise CameraError("camera stream did not start within 5 seconds")
        self._version_probe()

    def _commit_default_stream(self) -> None:
        probe = bytearray(26)
        probe[2] = 2  # MJPEG format
        probe[3] = 2  # 240x320 frame profile
        struct.pack_into("<I", probe, 4, 333_333)
        self._control_out(SET_CUR, 0x0100, IF_STREAM, probe)
        current = self._control_in(GET_CUR, 0x0100, IF_STREAM, 26)
        self._control_out(SET_CUR, 0x0200, IF_STREAM, current)
        if len(current) >= 26:
            self._max_stream_frame = struct.unpack_from("<I", current, 18)[0]
            max_payload = struct.unpack_from("<I", current, 22)[0]
            self._bulk_read_size = min(1 << 20, max(65_536, max_payload + 512))

    def close(self) -> None:
        if self._original_stream_parameter is not None and self._device is not None:
            try:
                self.disable_temperature_stream()
            except Exception:
                pass
        if self._original_compensation is not None and self._device is not None:
            try:
                self.restore_body_compensation(self._original_compensation)
            except Exception:
                pass
            self._original_compensation = None
        self._stop.set()
        if self._pump_thread is not None:
            self._pump_thread.join(timeout=3.0)
            self._pump_thread = None
        if self._device is not None and self._usb_util is not None:
            for interface in (IF_STREAM, IF_CONTROL):
                try:
                    self._usb_util.release_interface(self._device, interface)
                except Exception:
                    pass
            self._usb_util.dispose_resources(self._device)
        self._device = None

    def __enter__(self) -> "HK4117":
        self.open()
        self.start()
        return self

    def __exit__(self, *_args) -> None:
        self.close()

    def _control_out(self, request: int, value: int, index: int, data: bytes) -> None:
        with self._transfer_lock:
            self._device.ctrl_transfer(
                CLASS_INTERFACE_OUT, request, value, index, data, timeout=TIMEOUT_MS
            )

    def _control_in(self, request: int, value: int, index: int, length: int) -> bytes:
        with self._transfer_lock:
            return bytes(
                self._device.ctrl_transfer(
                    CLASS_INTERFACE_IN, request, value, index, length, timeout=TIMEOUT_MS
                )
            )

    @staticmethod
    def _xu_index() -> int:
        return XU_UNIT_ID << 8 | IF_CONTROL

    def _xu_get_len(self, selector: int) -> int:
        data = self._control_in(GET_LEN, selector << 8, self._xu_index(), 4)
        # UVC defines GET_LEN as uint16.  Some TB-4117 firmware pads it to a
        # uint32, while firmware 4.09 returns the standard two-byte value.
        if len(data) == 2:
            return struct.unpack("<H", data)[0]
        if len(data) == 4:
            return struct.unpack("<I", data)[0]
        raise CameraError(
            f"selector {selector} returned an invalid {len(data)}-byte length response"
        )

    def _xu_get(self, selector: int, length: int) -> bytes:
        return self._control_in(GET_CUR, selector << 8, self._xu_index(), length)

    def _xu_set(self, selector: int, data: bytes) -> None:
        self._control_out(SET_CUR, selector << 8, self._xu_index(), data)

    def _version_probe(self) -> None:
        length = self._xu_get_len(4)
        version = self._xu_get(4, length)
        if version != b"2.0\0":
            raise CameraError(f"unsupported HK4117 protocol version {version!r}")

    def _select_command(self, group: int, subcommand: int) -> None:
        self._xu_set(5, bytes((group, subcommand)))

    def _simple_get(self, group: int, subcommand: int) -> bytes:
        self._select_command(group, subcommand)
        length = self._xu_get_len(group)
        if not 0 < length <= 65_536:
            raise CameraError(f"invalid response length {length} for command {group}/{subcommand}")
        return self._xu_get(group, length)

    def _simple_set(self, group: int, subcommand: int, payload: bytes) -> None:
        self._select_command(group, subcommand)
        self._xu_set(group, payload)

    def _double_get(self, group: int, subcommand: int, request: bytes) -> bytes:
        self._select_command(group, subcommand)
        self._xu_set(group, request)
        # Radiometric capture is asynchronous on firmware 4.09.  While the
        # shutter/temperature calculation is in progress, GET_LEN may expose
        # a short status response before the five-byte DoubleGet header.
        deadline = time.monotonic() + 6.0
        last_head = b""
        last_length = 0
        total = 0
        while time.monotonic() < deadline:
            last_length = self._xu_get_len(group)
            if last_length >= 5:
                last_head = self._xu_get(group, min(last_length, 512))
                if len(last_head) >= 5 and last_head[0] == 0x01:
                    total = struct.unpack_from("<I", last_head, 1)[0]
                    if 0 < total <= 8 * 1024 * 1024:
                        break
            time.sleep(0.05)
        else:
            raise CameraError(
                f"camera did not finish command {group}/{subcommand} within 6 seconds "
                f"(GET_LEN={last_length}, header={last_head.hex() or 'empty'})"
            )
        output = bytearray()
        while len(output) < total:
            chunk = self._xu_get(group, 512)
            if not chunk:
                raise CameraError(f"truncated response ({len(output)} of {total} bytes)")
            output.extend(chunk[5:] if len(chunk) > 5 and chunk[0] == 0x02 else chunk)
        return bytes(output[:total])

    def capture_radiometric(self) -> RadiometricFrame:
        request = bytearray(13)
        request[0] = 1
        struct.pack_into("<H", request, 8, time.localtime().tm_year)
        return parse_radiometric_payload(self._double_get(3, 9, request))

    def body_compensation(self) -> bytes:
        return self._simple_get(3, 8)

    def set_body_compensation(self, enabled: bool) -> None:
        current = bytearray(self.body_compensation())
        if len(current) < 2:
            raise CameraError("invalid body-compensation response")
        if self._original_compensation is None:
            self._original_compensation = bytes(current)
        current[0] = 1
        current[1] = int(enabled)
        self._select_command(3, 8)
        self._xu_set(3, current)

    def restore_body_compensation(self, value: bytes) -> None:
        self._select_command(3, 8)
        self._xu_set(3, value)

    def thermometry_settings(self) -> dict:
        raw = self._simple_get(3, 1)
        result = {"raw_length": len(raw)}
        if len(raw) >= 20:
            emissivity_raw = struct.unpack_from("<I", raw, 16)[0]
            result["emissivity"] = emissivity_raw / 100.0
        if len(raw) >= 25:
            result["distance_cm"] = struct.unpack_from("<I", raw, 21)[0]
        return result

    def enable_temperature_stream(self, timeout: float = 3.5) -> bool:
        """Try coding type 2 and require at least two calibrated frames/s."""
        original = self._simple_get(3, 5)
        if len(original) < 2:
            raise CameraError(f"2038 stream parameter is only {len(original)} bytes")
        if self._original_stream_parameter is None:
            self._original_stream_parameter = bytes(original)
        changed = bytearray(original)
        changed[0] = 1
        changed[1] = 2
        with self._temperature_condition:
            baseline = self._temperature_sequence
            self._temperature_frame = None
        try:
            self._simple_set(3, 5, changed)
            try:
                readback = self._simple_get(3, 5)
                self.stream_diagnostic = (
                    f"2038={original[:8].hex()}，设置后={readback[:8].hex()}"
                )
            except Exception as exc:
                self.stream_diagnostic = f"2039 已发送，但读回失败：{exc}"
            self._commit_default_stream()
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                with self._temperature_condition:
                    count = self._temperature_sequence - baseline
                    if count >= 6:
                        self._temperature_stream_active = True
                        return True
                    self._temperature_condition.wait(timeout=min(0.25, deadline - time.monotonic()))
            self.disable_temperature_stream()
            return False
        except Exception:
            try:
                self.disable_temperature_stream()
            except Exception:
                pass
            raise

    def disable_temperature_stream(self) -> None:
        original = self._original_stream_parameter
        self._temperature_stream_active = False
        if original is None or self._device is None:
            return
        restored = bytearray(original)
        restored[0] = 1
        self._simple_set(3, 5, restored)
        self._commit_default_stream()
        self._original_stream_parameter = None

    def wait_temperature_frame(
        self, after_sequence: int = 0, timeout: float = 2.0
    ) -> Optional[tuple[int, RadiometricFrame]]:
        deadline = time.monotonic() + timeout
        with self._temperature_condition:
            while self._temperature_sequence <= after_sequence:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._temperature_condition.wait(remaining)
            if self._temperature_frame is None:
                return None
            return self._temperature_sequence, self._temperature_frame

    def _pump_stream(self) -> None:
        while not self._stop.is_set() and self._device is not None:
            try:
                packet = bytes(self._device.read(EP_VIDEO_IN, self._bulk_read_size, timeout=1_000))
            except Exception as exc:
                if self._usb is not None and isinstance(exc, self._usb.USBTimeoutError):
                    continue
                break
            if len(packet) < 2:
                continue
            header_length = packet[0]
            if not 2 <= header_length <= len(packet):
                continue
            self._stream_ready.set()
            flags = packet[1]
            fid = flags & 1
            data = packet[header_length:]
            starts_jpeg = data.startswith(b"\xff\xd8")
            starts_frmi = any(data.startswith(magic) for magic in FRMI_MAGICS)
            if self._frame_buffer and (
                (self._frame_fid is not None and fid != self._frame_fid)
                or (starts_jpeg and self._frame_buffer.startswith(b"\xff\xd8"))
                or (
                    starts_frmi
                    and any(self._frame_buffer.startswith(magic) for magic in FRMI_MAGICS)
                )
            ):
                self._finish_stream_frame()
            self._frame_fid = fid
            self._frame_buffer.extend(data)
            if len(self._frame_buffer) > 8 << 20:
                self._frame_buffer.clear()
                continue
            jpeg_end = self._frame_buffer.endswith(b"\xff\xd9")
            frmi_length = stream_temperature_frame_length(self._frame_buffer)
            if frmi_length is not None and len(self._frame_buffer) >= frmi_length:
                self._finish_stream_frame(frame_length=frmi_length)
            elif flags & 2 or jpeg_end:
                self._finish_stream_frame()

    def _finish_stream_frame(self, frame_length: Optional[int] = None) -> None:
        if not self._frame_buffer:
            return
        if frame_length is None:
            payload = bytes(self._frame_buffer)
            self._frame_buffer.clear()
        else:
            payload = bytes(self._frame_buffer[:frame_length])
            del self._frame_buffer[:frame_length]
        if payload.startswith(b"\xff\xd8") and payload.endswith(b"\xff\xd9"):
            self.streaming_jpeg = payload
            if self._temperature_sequence == 0:
                self.stream_diagnostic = f"设置后仍收到 MJPEG（{len(payload)} 字节）"
            return
        frame = parse_stream_temperature_frame(payload)
        if frame is None:
            self.stream_diagnostic = (
                f"收到未识别的原始帧（{len(payload)} 字节，开头 {payload[:12].hex()}）"
            )
            return
        self.stream_diagnostic = f"已识别 FRMI 温度帧（{len(payload)} 字节）"
        with self._temperature_condition:
            self._temperature_frame = frame
            self._temperature_sequence += 1
            self._temperature_condition.notify_all()
