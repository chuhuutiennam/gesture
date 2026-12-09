import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import cv2
import grpc
import numpy as np

from test_gesture_core import hand
from workers.gesture.src import metrics, server
from workers.gesture.src.config import AppConfig
from workers.gesture.src.contract import pb
from workers.gesture.src.server import ReactionState, Worker, jpeg_dimensions


class Aborted(grpc.RpcError):
    def __init__(self, code, message):
        self.status, self.message = code, message


class Context:
    def is_active(self):
        return True

    def abort(self, code, message):
        raise Aborted(code, message)


def native_result(observation):
    return SimpleNamespace(
        hand_landmarks=[] if observation is None else [[SimpleNamespace(x=x, y=y, z=z) for x, y, z in observation.landmarks]],
        gestures=[] if observation is None else [[SimpleNamespace(category_name=observation.gesture, score=observation.score)]],
        handedness=[] if observation is None else [[SimpleNamespace(category_name=observation.handedness, score=1)]],
    )


class FakeTask:
    def __init__(self, callback, deliver=True, broken=(), crowded=(), failing=()):
        self.callback, self.deliver, self.closed = callback, deliver, False
        self.broken, self.crowded, self.failing, self.submitted = set(broken), set(crowded), set(failing), []

    def recognize_async(self, image, timestamp):
        self.submitted.append(timestamp)
        if timestamp in self.failing:  # MediaPipe rejects the call itself: a stream-level failure
            raise ValueError('graph rejected input')
        if timestamp in self.broken:  # malformed native result: a hand without its 21 landmarks
            self.callback(SimpleNamespace(hand_landmarks=[[]], gestures=[], handedness=[]), image, timestamp)
        elif timestamp in self.crowded:  # two hands, more than a max_hands=1 stream allows
            two = native_result(hand())
            for field in ('hand_landmarks', 'gestures', 'handedness'):
                getattr(two, field).extend(getattr(native_result(hand(0.7)), field))
            self.callback(two, image, timestamp)
        elif self.deliver:
            self.callback(native_result(hand() if timestamp < 300 else None), image, timestamp)

    def close(self):
        self.closed = True


def config_request():
    return pb.VideoRequest(session_id="s", stream_id="v", config=pb.VideoConfig(
        ai_service="gesture_recognition", input_format="jpeg", media_epoch="source1", max_hands=4, inference_fps=15))


def frame_request(index, timestamp):
    ok, encoded = cv2.imencode('.jpg', np.zeros((4, 8, 3), np.uint8))
    assert ok
    return pb.VideoRequest(session_id="s", stream_id="v", frame=pb.VideoFrame(
        frame_id=index, timestamp_ms=timestamp, rtp_timestamp=9000 + timestamp * 90,
        extended_rtp_timestamp=9000 + timestamp * 90, original_width=160, original_height=80,
        width=8, height=4, encoding="jpeg", image_data=encoded.tobytes()))


def corrupt_frame_request(index, timestamp):
    request = frame_request(index, timestamp)
    request.frame.image_data = b'not JPEG'
    return request


def exif_rotated_frame_request(index, timestamp):
    """A JPEG whose SOF says 8x4 but whose EXIF orientation=6 makes cv2 decode it as 4x8."""
    request = frame_request(index, timestamp)
    tiff = b'II*\x00\x08\x00\x00\x00' + b'\x01\x00' + b'\x12\x01\x03\x00\x01\x00\x00\x00\x06\x00\x00\x00' + b'\x00\x00\x00\x00'
    payload = b'Exif\x00\x00' + tiff
    data = request.frame.image_data
    request.frame.image_data = data[:2] + b'\xff\xe1' + (len(payload) + 2).to_bytes(2, 'big') + payload + data[2:]
    return request


def run(worker, requests):
    """Collect responses until the stream ends or aborts."""
    output = []
    try:
        for response in worker.Segment(iter(requests), Context()):
            output.append(response)
    except Aborted as error:
        return output, error
    return output, None


class GestureServerTests(unittest.TestCase):
    def worker(self, deliver=True, factory=None, broken=(), frame_errors=None, crowded=(), failing=()):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        cfg = AppConfig()
        cfg.gesture.enabled = True
        cfg.gesture.model = Path(directory.name) / 'model.task'
        cfg.gesture.model.write_bytes(b'fake')
        cfg.gesture.max_concurrent_recognizers = 1
        cfg.gesture.result_timeout_secs = 0.05
        if frame_errors is not None:
            cfg.gesture.max_consecutive_frame_errors = frame_errors
        tasks = []
        def create(_config, _bytes, callback):
            task = FakeTask(callback, deliver, broken, crowded, failing)
            tasks.append(task)
            return task
        return Worker(cfg, factory or create), tasks

    def test_frame_identity_hold_reaction_and_clear(self):
        worker, tasks = self.worker()
        requests = [config_request()] + [frame_request(i + 1, ts) for i, ts in enumerate((0, 100, 200, 300))]
        requests.append(pb.VideoRequest(session_id='s', stream_id='v', is_eos=True))
        output = list(worker.Segment(iter(requests), Context()))
        self.assertEqual(len(output), 4)
        for index, response in enumerate(output):
            self.assertEqual(response.WhichOneof('result'), 'gesture')
            self.assertEqual((response.session_id, response.stream_id, response.ai_service), ('s', 'v', 'gesture_recognition'))
            self.assertEqual(response.seq, index + 1)
            self.assertEqual(response.gesture.frame_id, index + 1)
            self.assertEqual(response.gesture.original_width, 160)
            self.assertEqual(response.gesture.media_epoch, 'source1')
            self.assertEqual(response.gesture.rtp_timestamp, 9000 + index * 9000)
        self.assertTrue(output[2].gesture.hands[0].HasField('active_reaction'))
        self.assertEqual(output[2].gesture.hands[0].active_reaction.gesture, 'Thumb_Up')
        self.assertEqual(len(output[3].gesture.hands), 0)
        self.assertTrue(tasks[0].closed)

    def test_reject_invalid_config_and_frames(self):
        for field, value in [('ai_service', 'segmentation'), ('input_format', 'RGB24'), ('max_hands', 0), ('media_epoch', '')]:
            with self.subTest(field=field):
                worker, tasks = self.worker()
                request = config_request()
                setattr(request.config, field, value)
                with self.assertRaises(Aborted) as error:
                    list(worker.Segment(iter([request]), Context()))
                self.assertEqual(error.exception.status, grpc.StatusCode.INVALID_ARGUMENT)
                self.assertFalse(tasks)
        # Stream-level contract errors still abort; a bad image is a per-frame error (see below).
        for change in ('identity', 'timestamp'):
            with self.subTest(frame=change):
                worker, tasks = self.worker()
                frame = frame_request(1, 0)
                if change == 'identity': frame.stream_id = 'other'
                if change == 'timestamp': frame.frame.timestamp_ms = -1
                with self.assertRaises(Aborted) as error:
                    list(worker.Segment(iter([config_request(), frame]), Context()))
                self.assertEqual(error.exception.status, grpc.StatusCode.INVALID_ARGUMENT)
                self.assertTrue(tasks[0].closed)

    def test_bad_frames_get_error_results_and_stream_continues(self):
        worker, tasks = self.worker()
        wrong_size = frame_request(3, 200)
        wrong_size.frame.width = 9  # header says 8 pixels wide
        requests = [config_request(), frame_request(1, 0), corrupt_frame_request(2, 100), wrong_size, frame_request(4, 300)]
        errors = metrics.GESTURE_FRAMES.labels(status='error')._value.get()
        output, error = run(worker, requests)
        self.assertIsNone(error)
        self.assertEqual([r.gesture.status for r in output], ['ok', 'error', 'error', 'ok'])
        self.assertEqual([r.seq for r in output], [1, 2, 3, 4])
        for index, response in enumerate(output):
            g = response.gesture
            self.assertEqual((response.session_id, response.stream_id, response.ai_service), ('s', 'v', 'gesture_recognition'))
            self.assertEqual((g.frame_id, g.timestamp_ms, g.rtp_timestamp, g.extended_rtp_timestamp),
                             (index + 1, index * 100, 9000 + index * 9000, 9000 + index * 9000))
            self.assertEqual((g.original_width, g.original_height, g.media_epoch, g.recognizer_epoch),
                             (160, 80, 'source1', output[0].gesture.recognizer_epoch))
        self.assertEqual(len({r.gesture.response_id for r in output}), 4)
        self.assertEqual([len(r.gesture.hands) for r in output[1:3]], [0, 0])
        self.assertEqual(tasks[0].submitted, [0, 300])  # bad images never reach MediaPipe
        self.assertEqual(metrics.GESTURE_FRAMES.labels(status='error')._value.get() - errors, 2)
        self.assertTrue(tasks[0].closed)

    def test_mediapipe_result_error_is_a_frame_error(self):
        worker, tasks = self.worker(broken={100})
        output, error = run(worker, [config_request(), frame_request(1, 0), frame_request(2, 100), frame_request(3, 200)])
        self.assertIsNone(error)
        self.assertEqual([r.gesture.status for r in output], ['ok', 'error', 'ok'])
        self.assertEqual(tasks[0].submitted, [0, 100, 200])
        self.assertEqual(len(output[2].gesture.hands), 1)

    def test_consecutive_frame_errors_beyond_limit_abort(self):
        worker, tasks = self.worker(frame_errors=2)
        output, error = run(worker, [config_request()] + [corrupt_frame_request(i + 1, i * 100) for i in range(4)])
        self.assertEqual([r.gesture.status for r in output], ['error', 'error'])
        self.assertEqual(error.status, grpc.StatusCode.INVALID_ARGUMENT)
        self.assertTrue(tasks[0].closed)
        # An ok frame ends the run of errors.
        worker, _ = self.worker(frame_errors=1)
        output, error = run(worker, [config_request(), corrupt_frame_request(1, 0), frame_request(2, 100),
                                     corrupt_frame_request(3, 200), frame_request(4, 300)])
        self.assertIsNone(error)
        self.assertEqual([r.gesture.status for r in output], ['error', 'ok', 'error', 'ok'])

    def test_frame_error_limit_zero_aborts_like_before(self):
        for name, broken, frame, code in (
                ('bad image', (), corrupt_frame_request(1, 0), grpc.StatusCode.INVALID_ARGUMENT),
                ('bad result', {0}, frame_request(1, 0), grpc.StatusCode.INTERNAL)):
            with self.subTest(name):
                worker, tasks = self.worker(broken=broken, frame_errors=0)
                output, error = run(worker, [config_request(), frame])
                self.assertEqual(output, [])
                self.assertEqual(error.status, code)
                self.assertTrue(tasks[0].closed)

    def test_unusable_decode_and_too_many_hands_are_frame_errors(self):
        worker, tasks = self.worker(crowded={200})
        config = config_request()
        config.config.max_hands = 1
        output, error = run(worker, [config, frame_request(1, 0), exif_rotated_frame_request(2, 100),
                                     frame_request(3, 200), frame_request(4, 250)])
        self.assertIsNone(error)
        self.assertEqual([r.gesture.status for r in output], ['ok', 'error', 'error', 'ok'])
        self.assertEqual(tasks[0].submitted, [0, 200, 250])  # the rotated image never reaches MediaPipe

    def test_frame_errors_skip_tracker_and_eos_on_error_frame_ends_stream(self):
        worker, tasks = self.worker()
        tracked = []
        real_process = server.GestureEngine.process
        def spy(engine, observations, timestamp_ms, *args):
            tracked.append(timestamp_ms)
            return real_process(engine, observations, timestamp_ms, *args)
        last = corrupt_frame_request(4, 300)
        last.is_eos = True
        with mock.patch.object(server.GestureEngine, 'process', spy):
            output, error = run(worker, [config_request(), frame_request(1, 0), corrupt_frame_request(2, 100),
                                         frame_request(3, 200), last, frame_request(5, 400)])
        self.assertIsNone(error)
        self.assertEqual([r.gesture.status for r in output], ['ok', 'error', 'ok', 'error'])
        self.assertEqual(tracked, [0, 200])
        self.assertTrue(tasks[0].closed)
        self.assertTrue(worker.slots.acquire(blocking=False))
        worker.slots.release()

    def test_recognize_async_failure_still_aborts_stream(self):
        worker, tasks = self.worker(failing={100})
        output, error = run(worker, [config_request(), frame_request(1, 0), frame_request(2, 100), frame_request(3, 200)])
        self.assertEqual([r.gesture.status for r in output], ['ok'])
        self.assertEqual(error.status, grpc.StatusCode.INVALID_ARGUMENT)
        self.assertTrue(tasks[0].closed)

    def test_frame_error_logs_first_as_warning_with_cause(self):
        worker, _ = self.worker(broken={0})
        with self.assertLogs(server.logger, level='DEBUG') as logs:
            output, error = run(worker, [config_request(), frame_request(1, 0), corrupt_frame_request(2, 100)])
        self.assertIsNone(error)
        errors = [r for r in logs.records if r.getMessage().startswith('frame_error ')]
        self.assertEqual([r.levelname for r in errors], ['WARNING', 'DEBUG'])
        self.assertIn('expected 21 hand landmarks', errors[0].getMessage())  # the MediaPipe cause, not only our summary
        self.assertIn('image_data must be JPEG', errors[1].getMessage())
        closed = [r.getMessage() for r in logs.records if r.getMessage().startswith('stream_closed ')]
        self.assertEqual(len(closed), 1)
        self.assertIn('outcome=complete frames=0 error_frames=2', closed[0])

    def test_capacity_and_generator_cancellation_release_slot(self):
        worker, tasks = self.worker()
        stream = worker.Segment(iter([config_request(), frame_request(1, 0)]), Context())
        next(stream)
        with self.assertRaises(Aborted) as error:
            list(worker.Segment(iter([config_request()]), Context()))
        self.assertEqual(error.exception.status, grpc.StatusCode.RESOURCE_EXHAUSTED)
        stream.close()
        self.assertTrue(tasks[0].closed)
        self.assertEqual(len(list(worker.Segment(iter([config_request(), frame_request(1, 0)]), Context()))), 1)

    def test_timeout_and_startup_failure_release_slot(self):
        worker, tasks = self.worker(deliver=False)
        with self.assertRaises(Aborted) as error:
            list(worker.Segment(iter([config_request(), frame_request(1, 0)]), Context()))
        self.assertEqual(error.exception.status, grpc.StatusCode.DEADLINE_EXCEEDED)
        self.assertTrue(tasks[0].closed)
        self.assertTrue(worker.slots.acquire(blocking=False))
        worker.slots.release()
        def failed(*_):
            raise RuntimeError('model unavailable')
        worker, _ = self.worker(factory=failed)
        with self.assertRaises(Aborted) as error:
            list(worker.Segment(iter([config_request(), frame_request(1, 0)]), Context()))
        self.assertEqual(error.exception.status, grpc.StatusCode.INTERNAL)
        self.assertTrue(worker.slots.acquire(blocking=False))
        worker.slots.release()

    def test_new_rpc_has_new_epoch(self):
        worker, _ = self.worker()
        def run():
            return list(worker.Segment(iter([config_request(), frame_request(1, 0)]), Context()))[0].gesture
        first, second = run(), run()
        self.assertNotEqual(first.recognizer_epoch, second.recognizer_epoch)
        self.assertNotEqual(first.response_id, second.response_id)

    def test_wave_reaction_priority_expiry_and_hand_disappearance(self):
        cfg = AppConfig()
        state = ReactionState(cfg.gesture, cfg.overlay)
        tracked = SimpleNamespace(track_id=1, stable_gesture='Thumb_Up', gesture='Thumb_Up', score=0.9)
        frame = SimpleNamespace(timestamp_ms=0, hands=[tracked])
        static = state.update(frame, [])[1]
        wave = SimpleNamespace(track_id=1, kind='dynamic', event_id='wave1', gesture='Wave', emoji_key='wave', duration_ms=500)
        frame.timestamp_ms = 100
        self.assertEqual(state.update(frame, [wave])[1]['gesture'], 'Wave')
        frame.timestamp_ms = 200
        self.assertEqual(state.update(frame, [])[1]['gesture'], 'Wave')
        frame.timestamp_ms = 600
        renewed = state.update(frame, [])[1]
        self.assertEqual(renewed['gesture'], 'Thumb_Up')
        self.assertNotEqual(renewed['event_id'], static['event_id'])
        frame.hands = []
        self.assertEqual(state.update(frame, []), {})

    def test_jpeg_header_dimensions(self):
        frame = frame_request(1, 0).frame
        self.assertEqual(jpeg_dimensions(frame.image_data), (8, 4))
        with self.assertRaises(ValueError):
            jpeg_dimensions(b'\xff\xd8\xff\xc0\x00\x11')
