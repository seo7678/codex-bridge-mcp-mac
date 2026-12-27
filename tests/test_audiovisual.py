"""Offline adapter contracts. All media are synthetic and stay in memory."""
import base64
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import wave

from bridge_mcp import audiovisual as media
from bridge_mcp.errors import LaneError


def _wav():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        out.writeframes(bytes(64000))
    return buf.getvalue()


def _video(audio=False, codec="mpeg4"):
    import av

    buf = io.BytesIO()
    with av.open(buf, "w", format="mp4" if codec == "mpeg4" else "matroska") as out:
        video = out.add_stream(codec, rate=10)
        video.width, video.height, video.pix_fmt = 128, 96, "yuv420p"
        if audio:
            sound = out.add_stream("aac", rate=48000)
            sound.layout = "mono"
        for i in range(20):
            frame = av.VideoFrame(128, 96, "rgb24")
            frame.planes[0].update(bytes([i * 12]) * frame.planes[0].buffer_size)
            frame.pts = i
            out.mux(video.encode(frame))
            if audio:
                chunk = av.AudioFrame(format="s16", layout="mono", samples=4800)
                chunk.sample_rate = 48000
                chunk.pts = i * 4800
                chunk.planes[0].update(bytes(chunk.planes[0].buffer_size))
                out.mux(sound.encode(chunk))
        out.mux(video.encode(None))
        if audio:
            out.mux(sound.encode(None))
    return buf.getvalue()


class MediaRoutingTests(unittest.TestCase):
    def test_mime_and_name(self):
        for mime, name in [("Video/MP4; codecs=avc1", "x"), (" audio/unknown ", "x"),
                           ("application/ogg", "x"), ("application/octet-stream", "a.M4A"),
                           ("", "a.webm"), ("", "a.WAV")]:
            self.assertTrue(media.is_media(mime, name))
        for name in ("mp4", "a.mp4.txt", "a.jpeg", ""):
            self.assertFalse(media.is_media("image/jpeg", name))

    def test_paths_urls_playlists_and_text_never_reach_a_demuxer(self):
        fake = Mock()
        with patch.dict(sys.modules, {"av": fake}):
            for payload in (b"", b"file:///secret.mp4", b"https://invalid.example/clip.mp4",
                            b"#EXTM3U\n#EXTINF:1\nfile:secret\n", b"ffconcat version 1.0\nfile secret"):
                with self.assertRaises(LaneError) as raised:
                    media.convert(payload, "video/mp4", "movie.mp4")
                self.assertEqual(raised.exception.code, "invalid_media")
            fake.open.assert_not_called()

    def test_pyav_is_optional_and_errors_are_public(self):
        with patch.dict(sys.modules, {"av": None}), self.assertRaises(LaneError) as raised:
            media.convert(_wav(), "audio/wav", "secret.wav")
        self.assertEqual(raised.exception.code, "dependency_missing")
        self.assertNotIn("secret", raised.exception.message)


@unittest.skipUnless(importlib.util.find_spec("av"), "PyAV is optional")
class MediaDecodeTests(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow is optional")
    def test_real_video_yields_ordered_labeled_jpeg_samples_including_endpoints(self):
        import av
        from PIL import Image

        data = _video()
        with patch.object(av, "open", wraps=av.open) as opened:
            blocks = media.convert(data, "application/octet-stream", "never-read.mp4")
        self.assertIsInstance(opened.call_args.args[0], io.BytesIO)
        opts = opened.call_args.kwargs
        self.assertEqual(opts["format"], "mov")
        self.assertEqual(opts["container_options"]["protocol_whitelist"], "none")
        with self.assertRaises(LaneError):
            opts["io_open"]("file:sidecar", 1, {})
        self.assertNotIn("never-read", json.dumps(blocks))
        self.assertEqual(blocks[0]["type"], "text")
        for label in ("원본 길이 2.000초", "원본 동영상이 아닌", "표본", "20프레임"):
            self.assertIn(label, blocks[0]["text"])
        self.assertNotIn("전사", blocks[0]["text"])
        times, values = [], []
        for marker, image in zip(blocks[1::2], blocks[2::2], strict=True):
            self.assertEqual(marker["type"], "text")
            times.append(float(marker["text"].removeprefix("[영상 표본 ").removesuffix("초]")))
            self.assertEqual(set(image), {"type", "source"})
            self.assertEqual(image["type"], "image")
            source = image["source"]
            self.assertEqual(set(source), {"type", "media_type", "data"})
            self.assertEqual((source["type"], source["media_type"]), ("base64", "image/jpeg"))
            with Image.open(io.BytesIO(base64.b64decode(source["data"], validate=True))) as jpeg:
                self.assertEqual((jpeg.format, jpeg.size), ("JPEG", (128, 96)))
                values.append(jpeg.getpixel((60, 40))[0])
        self.assertEqual(len(times), 8)
        self.assertEqual((times[0], times[-1]), (0, 1.9))
        self.assertEqual(times, sorted(set(times)))
        self.assertEqual(values, sorted(set(values)))
        self.assertGreater(values[-1] - values[0], 200)

    def test_any_audio_requires_local_model_even_with_video(self):
        for data, name in ((_wav(), "sound.wav"), (_video(audio=True), "mixed.mp4")):
            for setting in ("", "small", "https://invalid.example/model", str(Path(__file__).parent.resolve())):
                with self.subTest(name=name, setting=setting), patch.dict(os.environ, {
                        "BRIDGE_MCP_WHISPER_MODEL": setting}), self.assertRaises(LaneError) as raised:
                    media.convert(data, "", name)
                self.assertEqual(raised.exception.code, "transcription_required")
                self.assertIn("BRIDGE_MCP_WHISPER_MODEL", raised.exception.message)

    @unittest.skipUnless(importlib.util.find_spec("numpy"), "NumPy is optional")
    def test_empty_or_interrupted_transcript_rejects_entire_media(self):
        import numpy as np  # load the extension before patch.dict snapshots sys.modules

        def interrupted():
            yield SimpleNamespace(start=0.0, end=0.6, text="partial")
            raise RuntimeError("secret")

        for data, segments in ((_wav(), iter(())), (_video(audio=True), interrupted())):
            engine = Mock()
            engine.WhisperModel.return_value.transcribe.return_value = segments, None
            model = Path(__file__).parent.resolve()
            with patch.dict(sys.modules, {"faster_whisper": engine}), patch.dict(os.environ), \
                    patch.object(media, "_model_dir", return_value=model), self.assertRaises(LaneError) as raised:
                media.convert(data, "audio/wav", "test.wav")
            self.assertEqual(raised.exception.code, "transcription_failed")
            self.assertNotIn("secret", raised.exception.message)
            self.assertTrue(engine.WhisperModel.call_args.kwargs["local_files_only"])
            self.assertFalse(engine.WhisperModel.call_args.kwargs["use_auth_token"])
            call = engine.WhisperModel.return_value.transcribe.call_args
            self.assertTrue(call.kwargs["vad_filter"])
            self.assertEqual(call.args[0].shape, (32000,))
            self.assertEqual(call.args[0].dtype, np.float32)

    @unittest.skipUnless(importlib.util.find_spec("numpy"), "NumPy is optional")
    def test_mode_distinguishes_sampled_picture_from_transcribed_audio(self):
        with patch.object(media, "_model_dir", return_value=Path(__file__).parent), \
                patch.object(media, "_transcribe", return_value=[(0.1, "test speech")]):
            for stream, name, mode in ((_wav(), "a.wav", "transcript"),
                                       (_video(), "v.mp4", "sampled_frames"),
                                       (_video(audio=True), "av.mp4", "sampled_frames+transcript")):
                blocks, kind = media.derive(stream, "", name)
                self.assertEqual(kind, mode)
                self.assertEqual(any(b["type"] == "image" for b in blocks), "sampled_frames" in mode)
                self.assertEqual(any(b.get("text") == "test speech" for b in blocks), "transcript" in mode)

    def test_unsupported_codec_and_corruption_do_not_return_partial_output(self):
        for data in (_video(codec="ffv1"), _video()[:40], b"RIFF0000WAVEsecret"):
            with self.assertRaises(LaneError) as raised:
                media.convert(data, "video/mp4", "secret.mp4")
            self.assertEqual(raised.exception.code, "invalid_media")
            self.assertNotIn("secret", raised.exception.message)

    def test_limits_reject_rather_than_truncate(self):
        data = _video()
        for field, cap in (("_MAX_SECONDS", 1), ("_MAX_FRAMES", 10), ("_MAX_PIXELS", 1024)):
            with patch.object(media, field, cap), self.assertRaises(LaneError) as raised:
                media.convert(data, "video/mp4", "clip.mp4")
            self.assertEqual(raised.exception.code, "media_limit")
