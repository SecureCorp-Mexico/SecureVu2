"""Tests for dispatcher recording inserts and inter-process error resilience."""

import datetime
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from peewee_migrate import Router
from playhouse.sqlite_ext import SqliteExtDatabase

from securevu.comms import inter_process
from securevu.comms.dispatcher import Dispatcher
from securevu.comms.inter_process import InterProcessCommunicator, InterProcessRequestor
from securevu.const import INSERT_MANY_RECORDINGS, INSERT_PREVIEW
from securevu.models import Previews, Recordings
from securevu.test.const import TEST_DB, TEST_DB_CLEANUPS


def _build_dispatcher(cameras: dict[str, MagicMock]) -> Dispatcher:
    config = MagicMock()
    config.cameras = cameras
    config_updater = MagicMock()
    onvif = MagicMock()
    ptz_metrics: dict = {}
    communicators: list = []

    with (
        patch("securevu.comms.dispatcher.CameraActivityManager"),
        patch("securevu.comms.dispatcher.AudioActivityManager"),
    ):
        return Dispatcher(config, config_updater, onvif, ptz_metrics, communicators)


def _bind_test_models() -> SqliteExtDatabase:
    migrate_db = SqliteExtDatabase(TEST_DB)
    Router(migrate_db).run()
    migrate_db.close()
    db = SqliteExtDatabase(TEST_DB)
    db.bind([Recordings, Previews])
    return db


def _sample_recording(rec_id: str, path_suffix: str) -> dict:
    start = datetime.datetime(2026, 1, 1, 12, 0, 0)
    end = start + datetime.timedelta(seconds=10)
    return {
        Recordings.id.name: rec_id,
        Recordings.camera.name: "front_door",
        Recordings.path.name: f"/tmp/{path_suffix}",
        Recordings.start_time.name: start,
        Recordings.end_time.name: end,
        Recordings.duration.name: 10.0,
        Recordings.segment_size.name: 1.0,
    }


class TestDispatcherRecordingInserts(unittest.TestCase):
    """INSERT_MANY_RECORDINGS and INSERT_PREVIEW tolerate duplicate primary keys."""

    def setUp(self) -> None:
        for path in TEST_DB_CLEANUPS:
            try:
                os.remove(path)
            except OSError:
                pass
        self.db = _bind_test_models()
        self.dispatcher = _build_dispatcher({"front_door": MagicMock()})

    def tearDown(self) -> None:
        self.db.close()
        for path in TEST_DB_CLEANUPS:
            try:
                os.remove(path)
            except OSError:
                pass

    def test_insert_many_recordings_ignores_duplicate_id(self) -> None:
        row = _sample_recording("cam_20260101120000", "a.mp4")
        self.dispatcher._receive(INSERT_MANY_RECORDINGS, [row])
        self.dispatcher._receive(INSERT_MANY_RECORDINGS, [row])

        self.assertEqual(Recordings.select().count(), 1)

    def test_insert_many_recordings_continues_after_duplicate(self) -> None:
        first = _sample_recording("cam_20260101120000", "a.mp4")
        second = _sample_recording("cam_20260101120100", "b.mp4")
        self.dispatcher._receive(INSERT_MANY_RECORDINGS, [first])
        self.dispatcher._receive(INSERT_MANY_RECORDINGS, [first, second])

        self.assertEqual(Recordings.select().count(), 2)

    def test_insert_preview_ignores_duplicate_id(self) -> None:
        start = datetime.datetime(2026, 1, 1, 12, 0, 0)
        end = start + datetime.timedelta(seconds=5)
        payload = {
            Previews.id.name: "front_door_preview",
            Previews.camera.name: "front_door",
            Previews.path.name: "/tmp/preview.mp4",
            Previews.start_time.name: start,
            Previews.end_time.name: end,
            Previews.duration.name: 5.0,
        }
        self.dispatcher._receive(INSERT_PREVIEW, payload)
        self.dispatcher._receive(INSERT_PREVIEW, payload)

        self.assertEqual(Previews.select().count(), 1)

    def test_topic_handler_exception_does_not_escape_receive(self) -> None:
        with patch.object(
            Recordings,
            "insert_many",
            side_effect=RuntimeError("simulated db failure"),
        ):
            result = self.dispatcher._receive(
                INSERT_MANY_RECORDINGS, [_sample_recording("x", "x.mp4")]
            )

        self.assertIsNone(result)


class TestInterProcessDispatcherErrors(unittest.TestCase):
    """The ZMQ reader thread must survive dispatcher failures and reply to REQ peers."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.address = f"ipc://{os.path.join(self.tmp.name, 'comms')}"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_read_continues_after_dispatcher_exception(self) -> None:
        calls: list[str] = []

        def dispatcher(topic: str, _value) -> None:
            calls.append(topic)
            if topic == "boom":
                raise ValueError("handler failed")

        comm: InterProcessCommunicator | None = None
        requestor: InterProcessRequestor | None = None

        with patch.object(inter_process, "SOCKET_REP_REQ", self.address):
            comm = InterProcessCommunicator()
            comm.subscribe(dispatcher)
            requestor = InterProcessRequestor()

            first = requestor.send_data("boom", [])
            second = requestor.send_data("ok", [])

        self.assertEqual(first, [])
        self.assertEqual(second, [])
        self.assertEqual(calls, ["boom", "ok"])
        assert comm is not None
        assert requestor is not None
        self.assertTrue(comm.reader_thread.is_alive())
        requestor.stop()
        comm.stop()


if __name__ == "__main__":
    unittest.main()
