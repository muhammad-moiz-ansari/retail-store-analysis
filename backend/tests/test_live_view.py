"""The browser-playable copy of a processed run."""

import pytest
from backend import app as app_module


def test_web_video_makes_a_browser_playable_copy_at_the_same_length(tmp_path):
    cv2, av, np = pytest.importorskip("cv2"), pytest.importorskip("av"), pytest.importorskip("numpy")
    output = tmp_path / "run.mp4"
    writer = cv2.VideoWriter(str(output), cv2.VideoWriter_fourcc(*"mp4v"), 10, (64, 48))
    for shade in range(30):
        writer.write(np.full((48, 64, 3), shade * 8, np.uint8))
    writer.release()
    copy = app_module.web_video(output)
    with av.open(str(copy)) as video:
        stream = video.streams.video[0]
        assert (stream.codec_context.name, stream.pix_fmt, stream.frames) == ("h264", "yuv420p", 30)
        assert abs(float(video.duration) / 1e6 - 3.0) < 0.2
    assert app_module.web_video(tmp_path / "missing.mp4") is None  # a failed copy never fails the run
    assert not (tmp_path / "missing.web.mp4").exists()
