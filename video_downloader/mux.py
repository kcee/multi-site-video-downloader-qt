from __future__ import annotations

from pathlib import Path
from typing import Callable


def mux_ts_to_mp4(
    paths: list[Path],
    output_path: Path,
    checkpoint: Callable[[], None],
) -> None:
    import av

    if not paths:
        raise RuntimeError("沒有可合併的影片分片")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output = av.open(str(output_path), mode="w")
    out_video = None
    out_audio = None
    video_offset = 0
    audio_offset = 0

    def stream_time_base(stream):
        return stream.time_base or getattr(stream.codec_context, "time_base", None)

    def copy_packets(input_container, in_stream, out_stream, offset: int) -> int:
        first_pts = None
        maximum = offset
        for packet in input_container.demux(in_stream):
            checkpoint()
            if packet.pts is None:
                continue
            from_tb = in_stream.time_base
            to_tb = stream_time_base(out_stream)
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
                video = next((s for s in source.streams if s.type == "video"), None)
                audio = next((s for s in source.streams if s.type == "audio"), None)
                has_audio = audio is not None
                if video is not None:
                    if out_video is None:
                        try:
                            out_video = output.add_stream_from_template(video, opaque=True)
                        except TypeError:
                            out_video = output.add_stream_from_template(video)
                    video_offset = copy_packets(source, video, out_video, video_offset)
                if audio is not None and out_audio is None:
                    try:
                        out_audio = output.add_stream_from_template(audio, opaque=True)
                    except TypeError:
                        out_audio = output.add_stream_from_template(audio)

            if has_audio and out_audio is not None:
                with av.open(str(path)) as audio_source:
                    audio = next(
                        (s for s in audio_source.streams if s.type == "audio"), None
                    )
                    if audio is not None:
                        audio_offset = copy_packets(
                            audio_source, audio, out_audio, audio_offset
                        )
    finally:
        output.close()
