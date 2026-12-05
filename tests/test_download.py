import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tubetell import download


@pytest.mark.parametrize(
    "url",
    ["https://x.com/shirosignal/status/2111895887098139007", "https://vimeo.com/123", "http://twitter.com/a/status/1"],
)
def test_other_sites_are_downloaded(url):
    assert download.is_downloadable(url)


@pytest.mark.parametrize(
    "source",
    [
        "https://www.youtube.com/watch?v=vOVKnYoH1p4",
        "https://youtu.be/vOVKnYoH1p4",
        "https://m.youtube.com/shorts/vOVKnYoH1p4",
        "vOVKnYoH1p4",
        "gs://bucket/clip.mp4",
        "clip.mp4",
    ],
)
def test_youtube_gcs_and_files_are_not(source):
    assert not download.is_downloadable(source)


def test_cached_download_is_reused_without_yt_dlp(tmp_path, monkeypatch):
    monkeypatch.setattr(download.tempfile, "gettempdir", lambda: str(tmp_path))
    url = "https://x.com/a/status/1"
    d = download._cache_dir(url)
    (d / "video.mp4").write_bytes(b"x")
    (d / "video.info.json").write_text('{"description": "the post"}')
    _stub_tools(monkeypatch, ["h264"], [])
    monkeypatch.setattr(download.shutil, "which", lambda _: pytest.fail("must not download"))
    assert download.fetch(url) == (d / "video.mp4", "the post")


def test_partial_download_is_not_mistaken_for_the_video(tmp_path):
    (tmp_path / "video.mp4.part").write_bytes(b"x")
    (tmp_path / "video.info.json").write_text("{}")
    assert download._cached(tmp_path) is None


def _stub_tools(monkeypatch, codecs, calls, streams=None):
    """Stub yt-dlp, ffprobe and ffmpeg; `codecs[0]` is the video codec the file has next.

    `streams` overrides what ffprobe reports (list of stream dicts).
    """
    import json as _json
    import subprocess as sp

    monkeypatch.setattr(download.shutil, "which", lambda name: f"/usr/bin/{name}")

    def run(cmd, **kw):
        calls.append(cmd)
        tool = cmd[0]
        if tool == "yt-dlp":
            out = cmd[cmd.index("-o") + 1].replace("%(ext)s", "mp4")
            Path(out).write_bytes(b"downloaded")
        elif tool == "ffprobe":
            reported = streams if streams is not None else [
                {"codec_type": "video", "codec_name": codecs[0]},
                {"codec_type": "audio", "codec_name": "aac"},
            ]
            return sp.CompletedProcess(cmd, 0, _json.dumps({"streams": reported}), "")
        elif tool == "ffmpeg":
            Path(cmd[-1]).write_bytes(b"transcoded")
            codecs[0] = "h264"
        return sp.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(download.subprocess, "run", run)


def _tool_calls(calls, tool):
    return [c for c in calls if c[0] == tool]


def test_av1_download_is_transcoded_once_to_h264_and_cached(tmp_path, monkeypatch):
    monkeypatch.setattr(download.tempfile, "gettempdir", lambda: str(tmp_path))
    calls = []
    _stub_tools(monkeypatch, ["av1"], calls)
    url = "https://www.facebook.com/reel/1"
    path, _ = download.fetch(url)
    assert path.read_bytes() == b"transcoded"
    ffmpeg = _tool_calls(calls, "ffmpeg")
    assert len(ffmpeg) == 1
    assert "libx264" in ffmpeg[0]
    assert download.fetch(url)[0] == path
    assert len(_tool_calls(calls, "ffmpeg")) == 1
    assert len(_tool_calls(calls, "yt-dlp")) == 1


def test_transcode_caps_height_at_720_without_upscaling_or_squeezing_width(tmp_path, monkeypatch):
    monkeypatch.setattr(download.tempfile, "gettempdir", lambda: str(tmp_path))
    calls = []
    _stub_tools(monkeypatch, ["vp9"], calls)
    download.fetch("https://x.com/a/status/5")
    ffmpeg = _tool_calls(calls, "ffmpeg")[0]
    assert ffmpeg[ffmpeg.index("-vf") + 1] == "scale=-2:'min(720,trunc(ih/2)*2)'"


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg")
def test_real_transcode_of_an_odd_height_clip_evens_the_height(tmp_path):
    src = tmp_path / "video.mkv"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=640x361:duration=1:rate=10",
         "-c:v", "ffv1", str(src)],
        check=True,
    )
    out = download._ensure_h264(src)
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-of", "json",
         "-show_entries", "stream=codec_name,width,height", str(out)],
        capture_output=True, text=True, check=True,
    )
    stream = json.loads(probe.stdout)["streams"][0]
    assert (stream["codec_name"], stream["width"], stream["height"]) == ("h264", 638, 360)


def test_h264_download_is_passed_through_untouched(tmp_path, monkeypatch):
    monkeypatch.setattr(download.tempfile, "gettempdir", lambda: str(tmp_path))
    calls = []
    _stub_tools(monkeypatch, ["h264"], calls)
    path, _ = download.fetch("https://x.com/a/status/2")
    assert path.read_bytes() == b"downloaded"
    assert not _tool_calls(calls, "ffmpeg")


def test_audio_only_file_passes_through(tmp_path, monkeypatch):
    monkeypatch.setattr(download.tempfile, "gettempdir", lambda: str(tmp_path))
    calls = []
    _stub_tools(monkeypatch, ["h264"], calls, streams=[{"codec_type": "audio", "codec_name": "opus"}])
    path, _ = download.fetch("https://x.com/a/status/6")
    assert path.read_bytes() == b"downloaded"
    assert not _tool_calls(calls, "ffmpeg")


def test_cover_art_is_not_video_and_triggers_no_transcode(tmp_path, monkeypatch):
    monkeypatch.setattr(download.tempfile, "gettempdir", lambda: str(tmp_path))
    calls = []
    streams = [
        {"codec_type": "audio", "codec_name": "mp3"},
        {"codec_type": "video", "codec_name": "mjpeg", "disposition": {"attached_pic": 1}},
    ]
    _stub_tools(monkeypatch, ["h264"], calls, streams=streams)
    download.fetch("https://x.com/a/status/7")
    assert not _tool_calls(calls, "ffmpeg")
    probe = _tool_calls(calls, "ffprobe")[0]
    assert "attached_pic" in probe[probe.index("-show_entries") + 1]


def test_av1_file_cached_before_this_change_is_transcoded_on_the_cache_hit(tmp_path, monkeypatch):
    monkeypatch.setattr(download.tempfile, "gettempdir", lambda: str(tmp_path))
    url = "https://x.com/a/status/8"
    d = download._cache_dir(url)
    (d / "video.mp4").write_bytes(b"old av1")
    (d / "video.info.json").write_text('{"description": "the post"}')
    calls = []
    _stub_tools(monkeypatch, ["av1"], calls)
    path, text = download.fetch(url)
    assert path == d / "video.mp4"
    assert path.read_bytes() == b"transcoded"
    assert text == "the post"
    assert not _tool_calls(calls, "yt-dlp")
    assert len(_tool_calls(calls, "ffmpeg")) == 1
    assert not (d / "h264-tmp.mp4").exists()


def test_missing_ffprobe_raises_instead_of_passing_the_file_on(tmp_path, monkeypatch):
    monkeypatch.setattr(download.tempfile, "gettempdir", lambda: str(tmp_path))
    url = "https://x.com/a/status/9"
    (download._cache_dir(url) / "video.mp4").write_bytes(b"x")

    def run(cmd, **kw):
        raise FileNotFoundError(cmd[0])

    monkeypatch.setattr(download.subprocess, "run", run)
    with pytest.raises(download.TubetellError, match="ffprobe"):
        download.fetch(url)


def test_failing_ffprobe_raises_instead_of_passing_the_file_on(tmp_path, monkeypatch):
    import subprocess as sp
    monkeypatch.setattr(download.tempfile, "gettempdir", lambda: str(tmp_path))
    url = "https://x.com/a/status/10"
    (download._cache_dir(url) / "video.mp4").write_bytes(b"x")
    monkeypatch.setattr(
        download.subprocess, "run",
        lambda cmd, **kw: sp.CompletedProcess(cmd, 1, "", "moov atom not found"),
    )
    with pytest.raises(download.TubetellError, match="moov atom"):
        download.fetch(url)


def test_ytdlp_argv_prefers_h264_and_keeps_the_720p_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(download.tempfile, "gettempdir", lambda: str(tmp_path))
    calls = []
    _stub_tools(monkeypatch, ["h264"], calls)
    download.fetch("https://x.com/a/status/3")
    argv = _tool_calls(calls, "yt-dlp")[0]
    assert argv[argv.index("-S") + 1] == "res:720,vcodec:h264"
    assert "height<=720" in argv[argv.index("-f") + 1]


def test_failed_transcode_raises_naming_the_codec_and_keeps_the_original(tmp_path, monkeypatch):
    import subprocess as sp
    monkeypatch.setattr(download.tempfile, "gettempdir", lambda: str(tmp_path))
    calls = []
    _stub_tools(monkeypatch, ["av1"], calls)
    inner = download.subprocess.run
    monkeypatch.setattr(
        download.subprocess, "run",
        lambda cmd, **kw: sp.CompletedProcess(cmd, 1, "", "boom") if cmd[0] == "ffmpeg" else inner(cmd, **kw),
    )
    with pytest.raises(download.TubetellError, match="av1"):
        download.fetch("https://x.com/a/status/4")
    assert (download._cache_dir("https://x.com/a/status/4") / "video.mp4").read_bytes() == b"downloaded"
