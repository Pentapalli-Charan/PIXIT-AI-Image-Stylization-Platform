import unittest
import numpy as np
from fastapi.testclient import TestClient
from main import app
from services.image_service import ImageService, _STYLE_HANDLERS

class TestPIXITBackend(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_health_endpoint(self):
        response = self.client.get("/health/")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data.get("status"), "healthy")

    def test_api_docs_accessible(self):
        response = self.client.get("/docs")
        self.assertEqual(response.status_code, 200)


class TestImageFilters(unittest.TestCase):
    def test_all_styles_produce_valid_output(self):
        img = np.full((128, 128, 3), 120, dtype=np.uint8)
        img[32:96, 32:96] = [80, 160, 220]
        settings = {"intensity": 0.6, "contrast": 1.0, "brightness": 0}

        for style in list(_STYLE_HANDLERS.keys()) + ["background_removal"]:
            out = ImageService.apply_filter(img.copy(), style, False, None, settings)
            self.assertEqual(out.dtype, np.uint8, f"{style} returned wrong dtype")
            if style == "upscale":
                self.assertEqual(out.shape, (256, 256, 3))
            elif style == "background_removal":
                self.assertEqual(out.shape, (128, 128, 4))
            else:
                self.assertEqual(out.shape, (128, 128, 3))

if __name__ == "__main__":
    unittest.main()
