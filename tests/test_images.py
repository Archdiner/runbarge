import json
import unittest

from barge.akash import registry
from barge.akash.transport import Response
from barge.kernel import images
from barge.kernel.images import ImageInfo, ImageRef, parse_ref


def Resp(status, body=None, headers=None):
    return Response(status, json.dumps(body or {}).encode(), headers or {})


class Fn:
    def __init__(self, get):
        self.get = get

    def send(self, method, url, *, timeout, headers=None, json_body=None, data=None):
        return self.get(url, headers=headers, timeout=timeout)


class ParseTest(unittest.TestCase):
    def test_refs(self):
        cases = {
            "python:3.12-slim": ("registry-1.docker.io", "library/python", "3.12-slim"),
            "vllm/vllm-openai:v0.35.0": ("registry-1.docker.io", "vllm/vllm-openai", "v0.35.0"),
            "ghcr.io/astral-sh/uv": ("ghcr.io", "astral-sh/uv", "latest"),
            "localhost:5000/x/y:1": ("localhost:5000", "x/y", "1"),
            "nvcr.io/nvidia/pytorch:24.01-py3": ("nvcr.io", "nvidia/pytorch", "24.01-py3"),
        }
        for image, want in cases.items():
            ref = parse_ref(image)
            self.assertEqual(want, (ref.registry, ref.repo, ref.tag), image)


class EstimateTest(unittest.TestCase):
    def test_small_images_keep_the_default_timeout(self):
        self.assertEqual(20.0, images.start_timeout_min(20, 40_000_000))

    def test_ten_gigabytes_get_room_to_download(self):
        self.assertGreaterEqual(images.start_timeout_min(20, 10_000_000_000), 35)

    def test_small_images_are_shown_in_megabytes(self):
        info = ImageInfo(ImageRef("r", "a/b", "1"), 29_000_000, "")
        self.assertIn("29 MB", images.preflight_note(info, 0.05, 10))

    def test_note_names_size_time_cost_and_non_root_user(self):
        info = ImageInfo(ImageRef("r", "a/b", "1"), 10_000_000_000, "1000")
        note = images.preflight_note(info, 0.6, 37)
        self.assertIn("10.0 GB", note)
        self.assertIn("21 min", note)
        self.assertIn("$0.21", note)
        self.assertIn("runs as user 1000", note)


class InspectTest(unittest.TestCase):
    def test_follows_the_token_challenge_and_picks_amd64(self):
        calls = []
        challenge = 'Bearer realm="https://auth/token",service="reg",scope="repository:a/b:pull"'

        def get(url, headers=None, params=None, timeout=None):
            calls.append(url)
            auth = (headers or {}).get("Authorization")
            if url.split("?")[0] == "https://auth/token":
                return Resp(200, {"token": "t"})
            if url.endswith("/manifests/1"):
                if not auth:
                    return Resp(401, headers={"WWW-Authenticate": challenge})
                return Resp(
                    200,
                    {
                        "manifests": [
                            {"digest": "arm", "platform": {"architecture": "arm64"}},
                            {"digest": "amd", "platform": {"architecture": "amd64"}},
                        ]
                    },
                )
            if url.endswith("/manifests/amd"):
                return Resp(200, {"layers": [{"size": 5}, {"size": 7}], "config": {"digest": "c"}})
            if url.endswith("/blobs/c"):
                return Resp(200, {"config": {"User": "vllm"}})
            return Resp(404)

        info = registry.inspect(Fn(get), "reg.io/a/b:1")
        self.assertEqual(12, info.size_bytes)
        self.assertEqual("vllm", info.user)
        self.assertNotIn("https://reg.io/v2/a/b/manifests/arm", calls)

    def test_unreachable_registry_returns_none(self):
        def get(url, **_):
            return Resp(500)

        self.assertIsNone(registry.inspect(Fn(get), "reg.io/a/b:1"))


if __name__ == "__main__":
    unittest.main()
