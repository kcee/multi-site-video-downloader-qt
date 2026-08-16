from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path
from typing import Callable


def _safe_stream_time_base(stream):
    """PyAV 某些輸出串流會在 codec_context.time_base getter 直接拋例外。"""
    try:
        value = stream.time_base
        if value is not None:
            return value
    except Exception:
        pass
    try:
        context = getattr(stream, "codec_context", None)
        return getattr(context, "time_base", None) if context is not None else None
    except Exception:
        return None


def _write_concat_list(paths: list[Path], concat_path: Path) -> None:
    lines = []
    for path in paths:
        escaped = path.resolve().as_posix().replace("'", "'\\''")
        lines.append(f"file '{escaped}'")
    concat_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _mux_with_ffmpeg(
    executable: str,
    paths: list[Path],
    output_path: Path,
    checkpoint: Callable[[], None],
) -> None:
    concat_path = output_path.with_suffix(".concat.txt")
    error_path = output_path.with_suffix(".ffmpeg.log")
    _write_concat_list(paths, concat_path)
    process: subprocess.Popen | None = None
    try:
        with error_path.open("w", encoding="utf-8") as error_stream:
            process = subprocess.Popen(
                [
                    executable,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    str(concat_path),
                    "-map",
                    "0:v:0",
                    "-map",
                    "0:a?",
                    "-c",
                    "copy",
                    "-movflags",
                    "+faststart",
                    str(output_path),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=error_stream,
            )
            while process.poll() is None:
                checkpoint()
                time.sleep(0.2)
        if process.returncode != 0:
            details = ""
            try:
                details = error_path.read_text(
                    encoding="utf-8", errors="replace"
                )[-4000:].strip()
            except OSError:
                pass
            raise RuntimeError(
                f"FFmpeg 合併失敗（exit {process.returncode}）"
                + (f"：{details}" if details else "")
            )
    except BaseException:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        raise
    finally:
        try:
            concat_path.unlink(missing_ok=True)
        except OSError:
            pass
        if process is not None and process.returncode == 0:
            try:
                error_path.unlink(missing_ok=True)
            except OSError:
                pass


def _mux_with_pyav(
    paths: list[Path],
    output_path: Path,
    checkpoint: Callable[[], None],
) -> None:
    import av

    output = av.open(str(output_path), mode="w")
    out_video = None
    out_audio = None
    video_offset = 0
    audio_offset = 0

    def copy_packets(input_container, in_stream, out_stream, offset: int) -> int:
        first_pts = None
        maximum = offset
        for packet in input_container.demux(in_stream):
            checkpoint()
            if packet.pts is None:
                continue
            from_tb = in_stream.time_base
            to_tb = _safe_stream_time_base(out_stream)
            if from_tb is not None and to_tb is not None:
                packet.pts = int(packet.pts * from_tb / to_tb)
                if packet.dts is not None:
                    packet.dts = int(packet.dts * from_tb / to_tb)
                if packet.duration is not None:
                    packet.duration = int(packet.duration * from_tb / to_tb)
            if first_pts is None:
                first_pts = int(packet.pts)
            packet.pts = int(packet.pts) - first_pts + offset
            if packet.dts is not None:
                packet.dts = int(packet.dts) - first_pts + offset
            packet.stream = out_stream
            duration = int(packet.duration or 0)
            maximum = max(maximum, int(packet.pts) + duration)
            output.mux(packet)
        return maximum

    try:
        for path in paths:
            checkpoint()
            has_audio = False
            with av.open(str(path)) as source:
                video = next(
                    (stream for stream in source.streams if stream.type == "video"),
                    None,
                )
                audio = next(
                    (stream for stream in source.streams if stream.type == "audio"),
                    None,
                )
                has_audio = audio is not None
                if video is not None:
                    if out_video is None:
                        try:
                            out_video = output.add_stream_from_template(
                                video, opaque=True
                            )
                        except TypeError:
                            out_video = output.add_stream_from_template(video)
                    video_offset = copy_packets(
                        source, video, out_video, video_offset
                    )
                if audio is not None and out_audio is None:
                    try:
                        out_audio = output.add_stream_from_template(
                            audio, opaque=True
                        )
                    except TypeError:
                        out_audio = output.add_stream_from_template(audio)

            if has_audio and out_audio is not None:
                with av.open(str(path)) as audio_source:
                    audio = next(
                        (
                            stream
                            for stream in audio_source.streams
                            if stream.type == "audio"
                        ),
                        None,
                    )
                    if audio is not None:
                        audio_offset = copy_packets(
                            audio_source, audio, out_audio, audio_offset
                        )
    finally:
        output.close()


def mux_ts_to_mp4(
    paths: list[Path],
    output_path: Path,
    checkpoint: Callable[[], None],
    log: Callable[[str], None] | None = None,
) -> str:
    if not paths:
        raise RuntimeError("沒有可合併的影片分片")
    output_path.parent.mkdir(parents=True, exist_ok=True)

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        if log:
            log(f"使用 FFmpeg 合併 {len(paths)} 個分片")
        try:
            _mux_with_ffmpeg(ffmpeg, paths, output_path, checkpoint)
            return "FFmpeg"
        except Exception as ffmpeg_error:
            if log:
                log(f"FFmpeg 合併失敗，改用 PyAV：{ffmpeg_error}")
            try:
                output_path.unlink(missing_ok=True)
            except OSError:
                pass
            try:
                _mux_with_pyav(paths, output_path, checkpoint)
                return "PyAV"
            except Exception as pyav_error:
                raise RuntimeError(
                    f"FFmpeg 與 PyAV 均無法完成合併；"
                    f"FFmpeg：{ffmpeg_error}；PyAV：{pyav_error}"
                ) from pyav_error

    if log:
        log("系統找不到 FFmpeg，改用 PyAV 合併")
    _mux_with_pyav(paths, output_path, checkpoint)
    return "PyAV"
