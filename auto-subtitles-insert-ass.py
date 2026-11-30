# This script inserts subtitles into video files using the Advanced SubStation Alpha (ASS)
# method: matching .srt files are converted to styled .ass files (using the subtitles_style
# block in auto-subtitles-insert.yaml) and then either burned into the video or muxed in as
# a selectable subtitle track.
#
# Three optional (config-gated, off by default) behaviors are also supported, each learned from
# real runs:
#   * play_res      - stamp PlayResX/PlayResY into the .ass from the source video's real dimensions
#                     so FontSize is measured in actual pixels. Without it, libass assumes a 384x288
#                     script and scales up, which makes FontSize render huge on tall/portrait (e.g.
#                     1080x2400 phone) videos. Recommended FontSize is ~56-72 when this is enabled.
#   * append_image  - append a still image (poster/credits frame) as the last N seconds of the video,
#                     scaled and letterboxed to the source resolution, with silent audio.
#   * max_output_mb - cap the output file size with a two-pass encode at a computed bitrate. Pass 1
#                     uses a video-only filtergraph on purpose: ffmpeg treats an unconnected audio
#                     filter output as a fatal error, so the audio branch is omitted from pass 1.

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import yaml


def load_settings(config_path="auto-subtitles-insert.yaml"):
    config_file = Path(config_path)
    if not config_file.exists():
        raise FileNotFoundError(f"Settings file not found: {config_file}")
    with config_file.open("r", encoding="utf-8") as f:
        settings = yaml.safe_load(f)

    settings.setdefault("video_input_dir", "proccessing")
    settings.setdefault("subtitle_dir", settings["video_input_dir"])
    settings.setdefault("output_dir", str(Path(settings["video_input_dir"]) / "with_subtitles"))
    settings.setdefault("ffmpeg_path", "ffmpeg")
    settings.setdefault("burn_in", False)
    settings.setdefault("video_codec", "libx264")
    settings.setdefault("preset", "medium")
    settings.setdefault("crf", 18)
    settings.setdefault("subtitle_language", "eng")
    settings.setdefault("supported_extensions", [".mp4", ".mov", ".avi", ".mkv", ".webm", ".flv", ".wmv", ".mpg", ".mpeg", ".m4v"])
    settings.setdefault("subtitles_style", {})

    # Optional, backward-compatible extras (all default to "off" = previous behavior).
    settings.setdefault("play_res", False)            # False | "video" | [width, height]
    settings.setdefault("append_image", None)         # path to a still image, or None
    settings.setdefault("append_image_duration", 5)   # seconds the appended image is shown
    settings.setdefault("max_output_mb", None)        # cap output size via two-pass encode, or None
    settings.setdefault("audio_bitrate_kbps", 128)    # audio bitrate used when re-encoding audio
    settings.setdefault("size_safety_margin", 0.95)   # fraction of max_output_mb to actually target
    settings.setdefault("subtitle_rtl", "auto")       # "auto" detects Hebrew/Arabic; True/False forces it
    return settings


DEFAULT_STYLE = {
    "FontName": "Arial",
    "FontSize": "24",
    "PrimaryColour": "FFFFFF",
    "BackColour": "000000",
    "OutlineColour": "000000",
    "Outline": "1",
    "Shadow": "2",
    "Alignment": "2",
    "MarginV": "30",
}


def to_ass_color(hex_color, alpha="00"):
    hex_color = str(hex_color).lstrip("#").strip()
    hex_color = hex_color.zfill(6)
    rr, gg, bb = hex_color[0:2], hex_color[2:4], hex_color[4:6]
    return f"&H{alpha}{bb}{gg}{rr}"


def build_ass_style_line(style):
    merged = {**DEFAULT_STYLE, **style}
    # OutlineColour defaults to BackColour so there is always a dark outline behind light text;
    # using the primary colour here (as an earlier version did) makes a white outline on white text,
    # i.e. no visible outline.
    outline_colour = merged.get("OutlineColour") or merged["BackColour"]
    return (
        "Style: Default,"
        f"{merged['FontName']},{merged['FontSize']},"
        f"{to_ass_color(merged['PrimaryColour'])},{to_ass_color('FFFFFF')},"
        f"{to_ass_color(outline_colour)},{to_ass_color(merged['BackColour'])},"
        "0,0,0,0,100,100,0,0,1,"
        f"{merged['Outline']},{merged['Shadow']},{merged['Alignment']},10,10,{merged['MarginV']},1"
    )


SRT_TIME_RE = re.compile(r"(\d+):(\d{2}):(\d{2}),(\d{3})")


def srt_time_to_ass(time_str):
    match = SRT_TIME_RE.match(time_str.strip())
    if not match:
        raise ValueError(f"Unrecognized SRT timestamp: {time_str}")
    hours, minutes, seconds, millis = match.groups()
    centiseconds = int(millis) // 10
    return f"{int(hours)}:{minutes}:{seconds}.{centiseconds:02d}"


def parse_srt(subtitle_path):
    content = subtitle_path.read_text(encoding="utf-8-sig")
    blocks = re.split(r"\n\s*\n", content.strip())
    entries = []

    for block in blocks:
        lines = [line for line in block.splitlines() if line.strip() != ""]
        if len(lines) < 2:
            continue

        timing_line_index = 0
        if "-->" not in lines[0]:
            timing_line_index = 1
        if timing_line_index >= len(lines) or "-->" not in lines[timing_line_index]:
            continue

        start_str, end_str = [part.strip() for part in lines[timing_line_index].split("-->")]
        text_lines = lines[timing_line_index + 1:]
        if not text_lines:
            continue

        entries.append((srt_time_to_ass(start_str), srt_time_to_ass(end_str), "\\N".join(text_lines)))

    return entries


def escape_ass_text(text):
    return text.replace("{", "\\{").replace("}", "\\}")


# Bidirectional control characters. Wrapping each visual line in an explicit right-to-left embedding
# (RLE ... PDF) forces RTL layout regardless of libass's base paragraph direction, so neutral
# punctuation at the end of a Hebrew/Arabic sentence (?, !, .) sits on the left where it belongs
# instead of jumping to the start of the line.
_RLE = "‫"
_PDF = "‬"


def apply_rtl(text):
    # Wrap each hard-break (\N) segment separately so the embedding does not span line breaks.
    return "\\N".join(f"{_RLE}{segment}{_PDF}" for segment in text.split("\\N"))


# Characters from right-to-left scripts: Hebrew and Arabic (incl. their presentation forms).
_RTL_CHARS_RE = re.compile(
    "[֐-׿؀-ۿݐ-ݿࢠ-ࣿיִ-﷿ﹰ-﻿]"
)


def contains_rtl(text):
    return bool(_RTL_CHARS_RE.search(text))


def should_use_rtl(rtl_setting, entries):
    """Decide whether to RTL-wrap lines. rtl_setting is True/False to force it, or "auto"
    (the default) to turn it on automatically when the subtitles contain Hebrew/Arabic text."""
    if rtl_setting is True:
        return True
    if rtl_setting is False:
        return False
    # "auto" (or anything else): detect from the subtitle content.
    return any(contains_rtl(text) for _, _, text in entries)


def build_ass_file(subtitle_path, ass_path, style, play_res=None, rtl="auto"):
    entries = parse_srt(subtitle_path)
    use_rtl = should_use_rtl(rtl, entries)

    script_info = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
    ]
    # Stamping PlayResX/Y makes FontSize render in real pixels instead of being scaled up from
    # libass's default 384x288 script size (which is what makes fonts look huge on tall videos).
    if play_res:
        script_info.append(f"PlayResX: {int(play_res[0])}")
        script_info.append(f"PlayResY: {int(play_res[1])}")

    lines = script_info + [
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        build_ass_style_line(style),
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    for start, end, text in entries:
        rendered = escape_ass_text(text)
        if use_rtl:
            rendered = apply_rtl(rendered)
        lines.append(f"Dialogue: 0,{start},{end},Default,,0,0,0,,{rendered}")

    ass_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def escape_ffmpeg_filter_value(value):
    text = str(value)

    for char in "\\':":
        text = text.replace(char, f"\\{char}")

    for char in "\\'[],;":
        text = text.replace(char, f"\\{char}")

    return text


def build_ass_filter(ass_file):
    ass_path = ass_file.as_posix() if isinstance(ass_file, Path) else str(ass_file)
    return f"ass=filename={escape_ffmpeg_filter_value(ass_path)}"


def ffmpeg_has_filter(ffmpeg_path, filter_name):
    try:
        result = subprocess.run(
            [ffmpeg_path, "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            check=True,
        )
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"FFmpeg executable not found: {ffmpeg_path}") from exc
    except subprocess.CalledProcessError as exc:
        details = exc.stderr.strip() or exc.stdout.strip()
        raise RuntimeError(f"Could not inspect FFmpeg filters: {details}") from exc

    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == filter_name:
            return True

    return False


def validate_ffmpeg_capabilities(settings):
    if not settings["burn_in"]:
        if settings.get("append_image") or settings.get("max_output_mb"):
            print(
                "Note: append_image / max_output_mb only apply when burn_in is true; ignoring them "
                "for the selectable-subtitle-track (.mkv) output.",
                file=sys.stderr,
            )
        return

    ffmpeg_path = settings["ffmpeg_path"]
    if ffmpeg_has_filter(ffmpeg_path, "ass"):
        return

    raise RuntimeError(
        "burn_in is true, but this FFmpeg build does not include the 'ass' filter. "
        "Install/use an FFmpeg build configured with --enable-libass, or set burn_in: false "
        "in auto-subtitles-insert.yaml to add subtitles as a selectable subtitle track instead."
    )


def derive_ffprobe_path(ffmpeg_path):
    """ffprobe usually sits next to ffmpeg with the same decoration (path, .exe, etc.)."""
    path = Path(ffmpeg_path)
    probe_name = path.name.replace("ffmpeg", "ffprobe")
    if probe_name == path.name:  # a custom name that doesn't contain "ffmpeg"
        return "ffprobe"
    return str(path.with_name(probe_name))


def probe_media(ffprobe_path, video):
    cmd = [
        ffprobe_path,
        "-v", "error",
        "-show_entries", "stream=codec_type,width,height,r_frame_rate:format=duration",
        "-of", "json",
        str(video),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"ffprobe executable not found: {ffprobe_path}") from exc
    except subprocess.CalledProcessError as exc:
        details = exc.stderr.strip() or exc.stdout.strip()
        raise RuntimeError(f"ffprobe failed for {video}: {details}") from exc

    data = json.loads(result.stdout)
    info = {"width": None, "height": None, "fps": "30", "duration": None, "has_audio": False}
    for stream in data.get("streams", []):
        if stream.get("codec_type") == "video" and info["width"] is None:
            info["width"] = stream.get("width")
            info["height"] = stream.get("height")
            rate = stream.get("r_frame_rate", "30/1")
            info["fps"] = rate if rate and rate != "0/0" else "30"
        elif stream.get("codec_type") == "audio":
            info["has_audio"] = True

    duration = data.get("format", {}).get("duration")
    if duration is not None:
        info["duration"] = float(duration)
    return info


def resolve_play_res(settings, media):
    play_res = settings.get("play_res")
    if not play_res:
        return None
    if play_res == "video":
        if media.get("width") and media.get("height"):
            return (media["width"], media["height"])
        return None
    return (play_res[0], play_res[1])  # explicit [width, height]


def build_simple_burn_command(settings, input_video, ass_file, output_video):
    """Original single-pass burn-in: audio copied, subtitles rendered with the ass video filter."""
    return [
        settings["ffmpeg_path"], "-y",
        "-i", str(input_video),
        "-vf", build_ass_filter(ass_file),
        "-c:v", settings["video_codec"], "-preset", str(settings["preset"]), "-crf", str(settings["crf"]),
        "-c:a", "copy",
        str(output_video),
    ]


def build_track_command(settings, input_video, ass_file, output_video):
    """Embed subtitles as a selectable ASS track in a Matroska container (picture not re-rendered)."""
    return [
        settings["ffmpeg_path"], "-y",
        "-i", str(input_video),
        "-i", str(ass_file),
        "-c:v", settings["video_codec"], "-preset", str(settings["preset"]), "-crf", str(settings["crf"]),
        "-c:a", "copy",
        "-c:s", "ass",
        "-metadata:s:s:0", f"language={settings.get('subtitle_language', 'eng')}",
        str(output_video),
    ]


def build_append_filtergraph(ass_filter, width, height, fps, video_only):
    """Burn subtitles on the main video, then concat a letterboxed still-image segment.

    When video_only is True (two-pass pass 1) the audio branch is omitted, because ffmpeg aborts
    if a labelled filter output (e.g. [outa]) is left unconnected.
    """
    video = (
        f"[0:v]{ass_filter},setsar=1,fps={fps},format=yuv420p[v0];"
        f"[1:v]scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,fps={fps},format=yuv420p[v1];"
        f"[v0][v1]concat=n=2:v=1:a=0[outv]"
    )
    if video_only:
        return video
    audio = (
        ";[0:a]aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo[a0];"
        "[2:a]aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo[a2];"
        "[a0][a2]concat=n=2:v=0:a=1[outa]"
    )
    return video + audio


def build_burn_command(settings, input_video, ass_file, output_video, media,
                       pass_num=None, passlogfile=None, video_bitrate_kbps=None):
    """Burn-in command supporting an optional appended image and/or one pass of a two-pass encode.

    pass_num is None for a single CRF pass, or 1/2 for the passes of a size-capped encode.
    """
    append = settings.get("append_image")
    duration = settings.get("append_image_duration", 5)
    video_only = pass_num == 1
    ass_filter = build_ass_filter(ass_file)

    cmd = [settings["ffmpeg_path"], "-y", "-i", str(input_video)]

    if append:
        cmd += ["-loop", "1", "-t", str(duration), "-i", str(append)]
        if not video_only:
            cmd += ["-f", "lavfi", "-t", str(duration),
                    "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
        filtergraph = build_append_filtergraph(
            ass_filter, media["width"], media["height"], media["fps"], video_only
        )
        cmd += ["-filter_complex", filtergraph, "-map", "[outv]"]
        if not video_only:
            cmd += ["-map", "[outa]"]
    else:
        cmd += ["-filter_complex", f"[0:v]{ass_filter}[outv]", "-map", "[outv]"]
        if not video_only:
            cmd += ["-map", "0:a?"]

    cmd += ["-c:v", settings["video_codec"], "-preset", str(settings["preset"])]
    if pass_num is not None:
        cmd += ["-b:v", f"{video_bitrate_kbps}k", "-pass", str(pass_num), "-passlogfile", str(passlogfile)]
    else:
        cmd += ["-crf", str(settings["crf"])]

    if video_only:
        cmd += ["-an", "-f", "null", os.devnull]
        return cmd

    # Audio: re-encode when concatenating a silent tail or size-capping; otherwise copy.
    if append or pass_num is not None:
        cmd += ["-c:a", "aac", "-b:a", f"{settings['audio_bitrate_kbps']}k"]
    else:
        cmd += ["-c:a", "copy"]
    cmd += ["-movflags", "+faststart", str(output_video)]
    return cmd


def compute_video_bitrate_kbps(settings, media):
    max_mb = settings["max_output_mb"]
    total_seconds = media.get("duration")
    if total_seconds is None:
        raise RuntimeError("Could not determine video duration; cannot size-cap the output.")
    if settings.get("append_image"):
        total_seconds += settings.get("append_image_duration", 5)

    budget_bytes = max_mb * 1_000_000 * settings["size_safety_margin"]
    total_kbps = budget_bytes * 8 / total_seconds / 1000
    video_kbps = int(total_kbps - settings["audio_bitrate_kbps"])
    if video_kbps <= 0:
        raise RuntimeError(
            f"max_output_mb={max_mb} is too small for a {total_seconds:.0f}s video at "
            f"{settings['audio_bitrate_kbps']}kbps audio."
        )
    return video_kbps


def run_command(cmd):
    print("Running ffmpeg command:")
    print(" ".join(cmd))
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print(result.stderr, file=sys.stderr)
        raise RuntimeError(f"ffmpeg failed with exit code {result.returncode}")
    print(result.stdout)


def encode_video(settings, input_video, ass_file, output_video, media):
    if not settings["burn_in"]:
        run_command(build_track_command(settings, input_video, ass_file, output_video))
        return

    append = settings.get("append_image")
    max_mb = settings.get("max_output_mb")

    if not append and not max_mb:
        run_command(build_simple_burn_command(settings, input_video, ass_file, output_video))
        return

    if not max_mb:
        run_command(build_burn_command(settings, input_video, ass_file, output_video, media))
        return

    # Size-capped: two-pass at a computed bitrate. Pass 1 is video-only (see build_append_filtergraph).
    video_kbps = compute_video_bitrate_kbps(settings, media)
    passlogfile = Path(settings["output_dir"]) / f"{Path(input_video).stem}_ffpass"
    print(f"Targeting <= {max_mb} MB -> video bitrate {video_kbps} kbps "
          f"(audio {settings['audio_bitrate_kbps']} kbps).")
    try:
        run_command(build_burn_command(settings, input_video, ass_file, output_video, media,
                                       pass_num=1, passlogfile=passlogfile, video_bitrate_kbps=video_kbps))
        run_command(build_burn_command(settings, input_video, ass_file, output_video, media,
                                       pass_num=2, passlogfile=passlogfile, video_bitrate_kbps=video_kbps))
    finally:
        for leftover in Path(settings["output_dir"]).glob(f"{Path(input_video).stem}_ffpass*"):
            try:
                leftover.unlink()
            except OSError:
                pass


def find_video_files(settings):
    input_dir = Path(settings["video_input_dir"])
    if not input_dir.exists() or not input_dir.is_dir():
        raise FileNotFoundError(f"Video input directory not found: {input_dir}")

    return [
        child
        for child in sorted(input_dir.iterdir())
        if child.is_file() and child.suffix.lower() in settings["supported_extensions"]
    ]


def main():
    settings = load_settings()
    validate_ffmpeg_capabilities(settings)

    if settings.get("append_image"):
        append_path = Path(settings["append_image"])
        if not append_path.exists():
            raise FileNotFoundError(f"append_image not found: {append_path}")

    ffprobe_path = derive_ffprobe_path(settings["ffmpeg_path"])

    output_dir = Path(settings["output_dir"])
    output_dir.mkdir(parents=True, exist_ok=True)

    subtitle_dir = Path(settings["subtitle_dir"])
    if not subtitle_dir.exists() or not subtitle_dir.is_dir():
        raise FileNotFoundError(f"Subtitle directory not found: {subtitle_dir}")

    videos = find_video_files(settings)
    if not videos:
        print(f"No supported videos found in {settings['video_input_dir']}")
        return

    style = settings["subtitles_style"] or {}

    # Probing is only required for the optional extras (PlayRes / append / size-cap).
    needs_probe = bool(
        settings.get("play_res") or settings.get("append_image") or settings.get("max_output_mb")
    )

    for video_path in videos:
        subtitle_file = subtitle_dir / f"{video_path.stem}.srt"
        if not subtitle_file.exists():
            print(f"Skipping {video_path.name}: no matching subtitle file found at {subtitle_file}")
            continue

        media = probe_media(ffprobe_path, video_path) if needs_probe else {
            "width": None, "height": None, "fps": "30", "duration": None, "has_audio": True
        }
        play_res = resolve_play_res(settings, media)

        ass_file = output_dir / f"{video_path.stem}.ass"
        build_ass_file(subtitle_file, ass_file, style, play_res, settings["subtitle_rtl"])

        output_suffix = video_path.suffix if settings["burn_in"] else ".mkv"
        output_video = output_dir / f"{video_path.stem}_subtitled_ass{output_suffix}"
        encode_video(settings, video_path, ass_file, output_video, media)
        print(f"Wrote {output_video}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
