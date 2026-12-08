import io
import unittest

from PIL import Image

from hk4117.protocol import RadiometricFrame
from hk4117.region import MeasurementRegion
from hk4117.render import frame_csv, palette, render_png


class RenderTest(unittest.TestCase):
    def setUp(self):
        self.frame = RadiometricFrame(2, 2, (20.0, 21.0, 22.0, 23.0), b"", 1.0)

    def test_palette_endpoints(self):
        self.assertEqual(palette(0), (8, 5, 30))
        self.assertEqual(palette(1), (255, 246, 164))

    def test_png_dimensions(self):
        import io
        image = Image.open(io.BytesIO(render_png(self.frame, scale=4)))
        self.assertEqual(image.size, (8, 8))

    def test_csv_is_full_precision_grid(self):
        self.assertEqual(frame_csv(self.frame), b"20.000,21.000\n22.000,23.000\n")

    def test_roi_colors_ignore_outside_extremes_and_background_is_gray(self):
        region = MeasurementRegion(.25, .25, .75, .75)
        crops = []
        for outside in (10.0, 100.0, 1000.0):
            values = tuple(25 + (x - 30) * 10 / 59
                           if 30 <= x < 90 and 40 <= y < 120 else outside
                           for y in range(160) for x in range(120))
            frame = RadiometricFrame(120, 160, values, b"", 1.0)
            with Image.open(io.BytesIO(render_png(frame, region=region))) as image:
                crops.append(image.crop((120, 160, 360, 480)).tobytes())
                # Away from the border and annotations, use the ROI's full palette.
                self.assertEqual(image.getpixel((240, 320)), palette(30 / 59))
                red, green, blue = image.getpixel((20, 320))
                self.assertEqual(red, green)
                self.assertEqual(green, blue)
            with Image.open(io.BytesIO(render_png(frame))) as image:
                red, green, blue = image.getpixel((20, 320))
                self.assertNotEqual((red, green, blue), (red, red, red))
        self.assertEqual(crops[0], crops[1])
        self.assertEqual(crops[1], crops[2])

    def test_uniform_roi_renders_without_division_by_zero(self):
        frame = RadiometricFrame(120, 160, (30.0,) * 19200, b"", 1.0)
        with Image.open(io.BytesIO(render_png(frame, region=MeasurementRegion(.25, .25, .75, .75)))) as image:
            self.assertEqual(image.size, (480, 640))


if __name__ == "__main__":
    unittest.main()
