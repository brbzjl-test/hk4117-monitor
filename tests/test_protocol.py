import struct
import unittest

from hk4117.protocol import (
    CameraError,
    SENSOR_HEIGHT,
    SENSOR_WIDTH,
    parse_radiometric_payload,
    parse_stream_temperature_frame,
    stream_temperature_frame_length,
)


def payload(width=3, height=2, temperatures=(10.0, 11.0, 12.0, 13.0, 14.0, 15.0)):
    jpeg = b"\xff\xd8test\xff\xd9"
    header = bytes((1,)) + struct.pack("<IIII", len(jpeg), width, height, width * height * 4) + bytes(10)
    return header + jpeg + struct.pack(f"<{len(temperatures)}f", *temperatures)


def frmi_payload():
    count = SENSOR_WIDTH * SENSOR_HEIGHT
    temperatures = [20.0 + index / count * 10.0 for index in range(count)]
    header_size = 132
    matrix_size = count * 4
    result = bytearray(header_size + 4 + matrix_size)
    result[0:4] = b"FRMI"
    struct.pack_into("<I", result, 4, header_size)
    struct.pack_into("<I", result, 8, 6)
    struct.pack_into("<I", result, 12, matrix_size + 4)
    rt = 16
    struct.pack_into("<I", result, rt + 28, SENSOR_WIDTH)
    struct.pack_into("<I", result, rt + 32, SENSOR_HEIGHT)
    struct.pack_into("<I", result, rt + 48, 0)
    struct.pack_into("<I", result, rt + 52, 1)
    struct.pack_into(f"<{count}f", result, header_size + 4, *temperatures)
    return bytes(result)


class RadiometricPayloadTest(unittest.TestCase):
    def test_decodes_factory_celsius_matrix(self):
        frame = parse_radiometric_payload(payload(), captured_at=123.0)
        self.assertEqual((frame.width, frame.height), (3, 2))
        self.assertEqual(frame.temperature_at(1, 1), 14.0)
        self.assertEqual(frame.stats()["max"], 15.0)
        self.assertEqual(frame.stats()["min_x"], 0)

    def test_rejects_wrong_temperature_size(self):
        data = bytearray(payload())
        struct.pack_into("<I", data, 13, 3)
        with self.assertRaises(CameraError):
            parse_radiometric_payload(bytes(data))

    def test_rejects_truncated_payload(self):
        with self.assertRaises(CameraError):
            parse_radiometric_payload(payload()[:-4])

    def test_decodes_high_speed_frmi_temperature_stream(self):
        stream_payload = frmi_payload()
        frame = parse_stream_temperature_frame(stream_payload, captured_at=456.0)
        self.assertIsNotNone(frame)
        self.assertEqual((frame.width, frame.height), (SENSOR_WIDTH, SENSOR_HEIGHT))
        self.assertAlmostEqual(frame.temperatures[0], 20.0, places=4)
        self.assertAlmostEqual(frame.temperatures[-1], 30.0, places=2)
        self.assertEqual(frame.captured_at, 456.0)
        self.assertEqual(stream_temperature_frame_length(stream_payload), len(stream_payload))

    def test_uses_stream_size_when_firmware_mode_field_is_wrong(self):
        stream_payload = bytearray(frmi_payload())
        struct.pack_into("<I", stream_payload, 16 + 48, 99)
        frame = parse_stream_temperature_frame(bytes(stream_payload))
        self.assertIsNotNone(frame)
        self.assertAlmostEqual(frame.temperatures[0], 20.0, places=4)

    def test_ignores_non_frmi_video(self):
        self.assertIsNone(parse_stream_temperature_frame(b"\xff\xd8jpeg\xff\xd9"))


if __name__ == "__main__":
    unittest.main()
