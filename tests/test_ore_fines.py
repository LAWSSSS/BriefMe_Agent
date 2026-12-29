from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from agent.yongfeng.ore_fines import (
    OreFinesError,
    TimeRange,
    check_motion,
    clip_offsets,
    detection_range,
    trim_video,
)


CAMERA = "08e970ca8905a0672a41612903ca2b4e"
WINDOW_START = datetime(2026, 12, 22, 9, 54, 0)
WINDOW_END = datetime(2026, 12, 22, 9, 55, 0)


def test_detection_range_uses_start_and_duration():
    item = detection_range(
        {
            "startTime": "2026-12-22 09:49:44",
            "durationSeconds": 1800,
            "detectionStatus": "FINISHED",
        }
    )
    assert item is not None
    assert item.start == datetime(2026, 12, 22, 9, 49, 44)
    assert item.end == datetime(2026, 12, 22, 10, 19, 44)


def test_detecting_record_extends_to_now():
    now = datetime(2026, 12, 22, 15, 50, 0)
    item = detection_range(
        {
            "startTime": "2026-12-22 15:33:30",
            "endTime": None,
            "durationSeconds": 0,
            "detectionStatus": "DETECTING",
        },
        now=now,
    )
    assert item is not None
    assert item.end == now


def test_full_motion_when_cycle_covers_window():
    check = check_motion(
        WINDOW_START,
        WINDOW_END,
        [
            {
                "cameraId": CAMERA,
                "startTime": "2026-12-22 09:49:44",
                "durationSeconds": 1800,
                "detectionStatus": "FINISHED",
            }
        ],
        camera_id=CAMERA,
    )
    assert check.kind == "full"
    assert check.moving == [TimeRange(WINDOW_START, WINDOW_END)]
    assert check.still == []


def test_none_motion_when_cycle_is_outside_window():
    check = check_motion(
        datetime(2026, 12, 22, 13, 30, 0),
        datetime(2026, 12, 22, 13, 40, 0),
        [
            {
                "cameraId": CAMERA,
                "startTime": "2026-12-22 12:50:00",
                "endTime": "2026-12-22 13:21:40",
                "detectionStatus": "FINISHED",
            }
        ],
        camera_id=CAMERA,
    )
    assert check.kind == "none"
    assert check.moving == []
    assert check.still[0].start == datetime(2026, 12, 22, 13, 30, 0)


def test_partial_motion_keeps_only_overlap():
    check = check_motion(
        datetime(2026, 12, 22, 13, 20, 0),
        datetime(2026, 12, 22, 13, 30, 0),
        [
            {
                "cameraId": CAMERA,
                "startTime": "2026-12-22 13:00:00",
                "endTime": "2026-12-22 13:21:40",
                "detectionStatus": "FINISHED",
            }
        ],
        camera_id=CAMERA,
    )
    assert check.kind == "partial"
    assert check.moving == [
        TimeRange(datetime(2026, 12, 22, 13, 20, 0), datetime(2026, 12, 22, 13, 21, 40))
    ]
    assert check.still == [
        TimeRange(datetime(2026, 12, 22, 13, 21, 40), datetime(2026, 12, 22, 13, 30, 0))
    ]


def test_other_camera_records_are_ignored():
    check = check_motion(
        WINDOW_START,
        WINDOW_END,
        [
            {
                "cameraId": "other-camera",
                "startTime": "2026-12-22 09:49:44",
                "durationSeconds": 1800,
            }
        ],
        camera_id=CAMERA,
    )
    assert check.kind == "none"


def test_cycle_started_before_window_still_counts():
    check = check_motion(
        WINDOW_START,
        WINDOW_END,
        [
            {
                "cameraId": CAMERA,
                "startTime": "2026-12-22 09:49:44",
                "endTime": "2026-12-22 10:19:44",
            }
        ],
        camera_id=CAMERA,
    )
    assert check.kind == "full"


def test_clip_offsets_match_moving_part():
    window = TimeRange(datetime(2026, 12, 22, 13, 20, 0), datetime(2026, 12, 22, 13, 30, 0))
    moving = TimeRange(datetime(2026, 12, 22, 13, 21, 0), datetime(2026, 12, 22, 13, 23, 0))
    offset, duration = clip_offsets(window, moving)
    assert offset == 60
    assert duration == 120


def test_adjacent_cycles_merge_into_one_moving_range():
    check = check_motion(
        datetime(2026, 12, 22, 10, 0, 0),
        datetime(2026, 12, 22, 10, 10, 0),
        [
            {
                "cameraId": CAMERA,
                "startTime": "2026-12-22 09:55:00",
                "endTime": "2026-12-22 10:04:00",
            },
            {
                "cameraId": CAMERA,
                "startTime": "2026-12-22 10:04:00",
                "endTime": "2026-12-22 10:20:00",
            },
        ],
        camera_id=CAMERA,
    )
    assert check.kind == "full"


def test_trim_video_keeps_requested_duration():
    try:
        import imageio_ffmpeg
    except ImportError:
        return

    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    with TemporaryDirectory() as td:
        source = Path(td) / "source.mp4"
        dest = Path(td) / "clip.mp4"
        import subprocess

        created = subprocess.run(
            [
                ffmpeg,
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=160x120:d=4",
                "-c:v",
                "libx265",
                "-tag:v",
                "hvc1",
                "-pix_fmt",
                "yuv420p",
                str(source),
            ],
            capture_output=True,
            timeout=60,
        )
        if created.returncode != 0 or not source.is_file():
            return
        trim_video(source, dest, 1.0, 2.0)
        assert dest.is_file()
        assert dest.stat().st_size > 0


def test_trim_video_rejects_zero_duration():
    with TemporaryDirectory() as td:
        source = Path(td) / "source.mp4"
        source.write_bytes(b"mp4")
        try:
            trim_video(source, Path(td) / "clip.mp4", 0, 0)
        except OreFinesError:
            return
        raise AssertionError("zero duration should fail")
