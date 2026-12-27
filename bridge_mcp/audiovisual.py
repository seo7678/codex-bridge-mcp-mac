"""Optional, local-only A/V derivation for the isolated attachment worker."""
import base64
import io
import math
import os
from pathlib import Path
import time

from .errors import LaneError


_EXTENSIONS = frozenset(
    "3gp aac aif aiff alac amr avi flac m4a m4b m4v mka mkv mov mp3 mp4 mpeg mpg "
    "oga ogg ogv opus wav wave weba webm wma wmv".split()
)
_VIDEO = frozenset("h264 hevc mpeg4 vp8 vp9 mjpeg rawvideo".split())
_AUDIO = frozenset(
    "aac alac flac mp3 mp3float opus vorbis pcm_u8 pcm_s16le pcm_s24le pcm_s32le "
    "pcm_f32le pcm_s16be pcm_s24be pcm_s32be".split()
)
_MAX_SECONDS = 180
_MAX_PIXELS = 2560 * 1440
_MAX_FRAMES = 5400
_MAX_IMAGES = 8
_RATE = 16000
_MODEL = "BRIDGE_MCP_WHISPER_MODEL"
_CODEC_OPTIONS = {
    "codec_whitelist": ",".join(sorted(_VIDEO | _AUDIO)), "threads": "1",
    "max_pixels": str(_MAX_PIXELS), "max_samples": "262144", "err_detect": "explode",
}


def is_media(mime_type: str, name: str) -> bool:
    mime = mime_type.partition(";")[0].strip().lower()
    return (mime.startswith(("audio/", "video/")) or mime in {
        "application/ogg", "application/mp4", "application/x-matroska",
    } or ("." in name and name.rsplit(".", 1)[1].lower() in _EXTENSIONS))


def _invalid() -> LaneError:
    return LaneError("invalid_media", "지원하지 않거나 손상된 오디오·동영상 형식, 코덱 또는 트랙입니다.")


def _limit() -> LaneError:
    return LaneError("media_limit", "오디오·동영상의 크기, 재생 시간, 해상도 또는 처리 한도를 초과했습니다.")


def _format(data: bytes) -> str:
    # Select a demuxer before probing, never from a caller-controlled path or URL.
    if data[4:8] == b"ftyp":
        return "mov"
    if data.startswith(b"\x1aE\xdf\xa3"):
        return "matroska"
    if data.startswith(b"RIFF") and data[8:12] in (b"WAVE", b"AVI "):
        return "wav" if data[8:12] == b"WAVE" else "avi"
    if data.startswith(b"FORM") and data[8:12] in (b"AIFF", b"AIFC"):
        return "aiff"
    for signature, fmt in ((b"OggS", "ogg"), (b"fLaC", "flac"), (b"ID3", "mp3")):
        if data.startswith(signature):
            return fmt
    if len(data) >= 2 and data[0] == 0xff and data[1] & 0xe0 == 0xe0:
        return "mp3" if data[1] & 6 else "aac"
    raise _invalid()


def _deny_io(url, flags, options):
    raise _invalid()


def _model_dir() -> Path:
    raw = os.environ.get(_MODEL, "")
    model = Path(raw)
    # Missing tokenizer.json otherwise makes faster-whisper try from_pretrained.
    if (not raw.startswith(("//", "\\\\")) and model.is_absolute() and model.is_dir()
            and all((model / f).is_file() for f in ("model.bin", "config.json", "tokenizer.json"))):
        return model
    raise LaneError("transcription_required", "오디오가 있어 로컬 음성 전사가 필요합니다. "
                    "BRIDGE_MCP_WHISPER_MODEL에 완전한 faster-whisper 모델 폴더의 절대 경로를 지정하세요.")


def _transcribe(model: Path, samples) -> list[tuple[float, str]]:
    # This worker is single-use. Disable hub access even for dependency fallbacks.
    os.environ.update(HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1", HF_HUB_DISABLE_IMPLICIT_TOKEN="1")
    try:
        from faster_whisper import WhisperModel

        recognizer = WhisperModel(str(model), device="cpu", compute_type="int8", cpu_threads=2,
                                  local_files_only=True, use_auth_token=False)
        segments, _ = recognizer.transcribe(samples, vad_filter=True, beam_size=1, temperature=0.0,
                                             condition_on_previous_text=False)
        transcript = []
        size = 0
        for index, segment in enumerate(segments):
            if index >= 512:
                raise _limit()
            text = segment.text.strip()
            if not text:
                continue
            size += len(text)
            if size > 64000:
                raise _limit()
            start, end = segment.start, segment.end
            if not (0 <= start < end and math.isfinite(end) and start < len(samples) / _RATE):
                raise ValueError
            end = min(end, len(samples) / _RATE)
            transcript.append((start, f"[음성 전사 {start:.3f}–{end:.3f}초] {text}"))
    except LaneError:
        raise
    except ImportError:
        raise LaneError("dependency_missing", "로컬 음성 전사에 필요한 faster-whisper 설치를 확인하세요.") from None
    except Exception:
        raise LaneError("transcription_failed", "로컬 음성 전사에 실패했습니다. 모델과 오디오를 확인하세요.") from None
    if not transcript:
        raise LaneError("transcription_failed", "오디오에서 전사할 수 있는 음성을 찾지 못했습니다.")
    return transcript


def _dimensions(frame) -> None:
    if (not 0 < frame.width <= 4096 or not 0 < frame.height <= 4096
            or frame.width * frame.height > _MAX_PIXELS):
        raise _limit()


class _Audio:
    """Place mono PCM on the source timeline, retaining initial offsets and gaps."""

    def __init__(self, av, origin: float):
        import numpy as np

        self.origin = origin
        self.resampler = av.AudioResampler(format="flt", layout="mono", rate=_RATE)
        self.pcm = np.zeros(_RATE * _MAX_SECONDS, dtype=np.float32)
        self.end = 0
        self.seconds = 0.0

    def add(self, frame) -> None:
        if frame is not None:
            if not 8000 <= frame.sample_rate <= 192000 or not 1 <= len(frame.layout.channels) <= 8:
                raise _invalid()
            self.seconds += frame.samples / frame.sample_rate
            if self.seconds > _MAX_SECONDS + 0.001:
                raise _limit()
        for chunk in self.resampler.resample(frame):
            start = round((chunk.time - self.origin) * _RATE)
            if abs(start - self.end) <= _RATE // 500:  # millisecond time bases
                start = self.end
            if start < self.end:
                raise _invalid()
            self.end = start + chunk.samples
            if self.end > len(self.pcm):
                raise _limit()
            self.pcm[start:self.end] = chunk.to_ndarray().reshape(-1)


def _decode(av, container, deadline: float):
    streams = container.streams
    if (not len(streams) or len(streams.video) > 1 or len(streams.audio) > 1
            or len(streams.video) + len(streams.audio) != len(streams)):
        raise _invalid()
    duration = (container.duration or 0) / av.time_base
    origin = (container.start_time or 0) / av.time_base
    if duration > _MAX_SECONDS:
        raise _limit()
    for stream in streams:
        codec = stream.codec_context
        if not codec or codec.name not in (_VIDEO if stream.type == "video" else _AUDIO):
            raise _invalid()
        if stream.type == "video":
            if stream.disposition & av.stream.Disposition.attached_pic:
                raise _invalid()
            _dimensions(codec)
            if stream.frames > _MAX_FRAMES:
                raise _limit()
        codec.options = _CODEC_OPTIONS.copy()
    model = _model_dir() if streams.audio else None
    audio = _Audio(av, origin) if model else None
    pictures = []
    total = frames = pixels = 0
    end = 0.0
    for count, packet in enumerate(container.demux()):
        if count >= 30000 or time.monotonic() > deadline:
            raise _limit()
        if packet.is_corrupt:
            raise _invalid()
        for frame in packet.decode():
            total += 1
            if total > 30000 or time.monotonic() > deadline:
                raise _limit()
            if frame.is_corrupt or frame.time is None:
                raise _invalid()
            if isinstance(frame, av.AudioFrame):
                audio.add(frame)
                continue
            _dimensions(frame)
            frames += 1
            pixels += frame.width * frame.height
            if frames > _MAX_FRAMES or pixels > 8_000_000_000:
                raise _limit()
            stamp = frame.time - origin
            if stamp < -0.001 or (pictures and stamp < pictures[-1][0]):
                raise _invalid()
            end = max(end, stamp + float(frame.duration * frame.time_base))
            if end > _MAX_SECONDS:
                raise _limit()
            pictures.append((max(stamp, 0.0), frame))
            if len(pictures) > _MAX_IMAGES:
                # Preserve both endpoints. Thin the densest interval by actual PTS, not FPS.
                del pictures[min(range(1, len(pictures) - 1),
                                 key=lambda i: pictures[i + 1][0] - pictures[i - 1][0])]
    if streams.video and not pictures:
        raise _invalid()
    if audio:
        audio.add(None)
        stream = streams.audio[0]
        if stream.duration is not None:
            # Some AAC decoders emit a full final block, including encoder padding.
            stop = float(((stream.start_time or 0) + stream.duration) * stream.time_base) - origin
            if abs(audio.end / _RATE - stop) > 0.5:
                raise _invalid()
            audio.end = min(audio.end, round(stop * _RATE))
        if audio.end <= 0:
            raise _invalid()
        end = max(end, audio.end / _RATE)
    if not duration:
        duration = end
    if duration <= 0 or abs(duration - end) > 0.5:
        raise _invalid()
    return duration, frames, pictures, model, audio


def _image(frame) -> dict:
    scale = min(1.0, 1024 / max(frame.width, frame.height))
    image = frame.to_image(width=max(1, round(frame.width * scale)), height=max(1, round(frame.height * scale)))
    if frame.rotation:
        image = image.rotate(frame.rotation, expand=True)
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=82)
    if out.tell() > 2 * 1024 * 1024:
        raise _limit()
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                        "data": base64.b64encode(out.getvalue()).decode("ascii")}}


def convert(data: bytes, mime_type: str, name: str) -> list[dict]:
    return derive(data, mime_type, name)[0]


def derive(data: bytes, mime_type: str, name: str) -> tuple[list[dict], str]:
    """Derive timestamped blocks and report the tracks actually processed."""
    if not isinstance(data, bytes) or not is_media(mime_type, name):
        raise _invalid()
    if len(data) > 32 * 1024 * 1024:
        raise _limit()
    fmt = _format(data)
    try:
        import av

        deadline = time.monotonic() + 30
        with av.open(io.BytesIO(data), mode="r", format=fmt, io_open=_deny_io, timeout=10,
                     options=_CODEC_OPTIONS, container_options={
                         "format_whitelist": fmt, "protocol_whitelist": "none", "enable_drefs": "0",
                         "use_absolute_path": "0", "max_streams": "8", "max_probe_packets": "256",
                     }) as container:
            duration, frames, pictures, model, audio = _decode(av, container, deadline)
        header = f"[로컬 변환 자료] 원본 길이 {duration:.3f}초."
        events = []
        if audio:
            header += " 오디오는 전체 소리가 아닌 자동 음성 전사입니다."
            events.extend(_transcribe(model, audio.pcm[:audio.end]))
        if pictures:
            header += f" 원본 동영상이 아닌 시간순 표본 이미지 {len(pictures)}장입니다(전체 {frames}프레임에서 추출)."
            events.extend(pictures)
        blocks = [{"type": "text", "text": header}]
        for stamp, value in sorted(events, key=lambda event: event[0]):
            if isinstance(value, str):
                blocks.append({"type": "text", "text": value})
            else:
                blocks.append({"type": "text", "text": f"[영상 표본 {stamp:.3f}초]"})
                blocks.append(_image(value))
        mode = "sampled_frames" if pictures else "transcript"
        if pictures and audio:
            mode = "sampled_frames+transcript"
        return blocks, mode
    except LaneError:
        raise
    except ImportError:
        raise LaneError("dependency_missing", "오디오·동영상 변환에 필요한 requirements-av.txt 설치를 확인하세요.") from None
    except Exception:
        raise _invalid() from None
