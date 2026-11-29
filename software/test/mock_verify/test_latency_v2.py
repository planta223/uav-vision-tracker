"""Synthetic v2 lifecycle/timestamp tests; these are not hardware measurements."""
import csv
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import threading
import types
import unittest
from unittest.mock import patch

from software.test.logger.latency_logger_v2 import LatencyLoggerV2, motor_sample
from software.test.logger.record_latency_v2 import DetectionPipeline, drone_classes, parse_args, record


class Port:
    in_waiting = 0

    def __init__(self):
        self.packets = []

    def read(self, size):
        return b''

    def write(self, packet):
        self.packets.append(packet)
        return len(packet)


class Clock:
    def __init__(self):
        self.ns = 1_000_000_000

    def now(self):
        return self.ns

    def sleep(self, seconds):
        self.ns += round(seconds * 1e9)


def rows(path, name):
    with (path / (name + '.csv')).open(newline='', encoding='utf-8') as stream:
        return list(csv.DictReader(stream))


class V2Tests(unittest.TestCase):
    def test_no_file_or_traced_commands_before_detection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'recordings'
            port = Port()
            logger = LatencyLoggerV2(port, 1, root)
            logger.emit('vision', details={})
            logger.send('A,1,2,1', 'normal_tracking')
            logger.close()
            self.assertFalse(root.exists())
            self.assertEqual(port.packets, [b'I\n'])

    def test_first_detection_is_recorded_and_loss_keeps_recording(self):
        args = parse_args(['--seconds', '1'])
        clock = Clock()
        target = types.SimpleNamespace(track_id=7, class_id=0, coordinates=lambda w, h: dict(cx=751, cy=484))
        frame = types.SimpleNamespace(shape=(720, 1280, 3))
        detections = iter([[], [target], [], [target]])
        samples = iter(range(1, 5))
        source = types.SimpleNamespace(error=None)
        with tempfile.TemporaryDirectory() as directory:
            logger = LatencyLoggerV2(Port(), 1, directory)
            pipeline = DetectionPipeline(source, types.SimpleNamespace(process=lambda frame: next(detections)),
                                         lambda ds, locked: ds[0] if ds else None, logger, args)

            def read(previous):
                number = next(samples, None)
                if number is None:
                    pipeline.stop.set()
                    return None
                clock.ns += 10_000_000
                return frame, number, clock.ns - 3_000_000, clock.ns - 2_000_000

            source.read = read
            with patch('software.test.logger.record_latency_v2.time.perf_counter_ns', clock.now):
                pipeline.run()
            started = logger.start_ns
            logger.close()
            self.assertIsNone(pipeline.error)
            self.assertEqual(logger.metadata['trigger_frame_id'], 2)
            self.assertEqual(logger.end_ns - started, 1_000_000_000)
            vision = rows(logger.path, 'vision')
            self.assertEqual([v['frame_id'] for v in vision], ['2', '3', '4'])
            self.assertEqual([v['status'] for v in vision], ['detected', 'target_lost', 'detected'])
            self.assertEqual(pipeline.latest[0], 'A,10,10,1')
            self.assertEqual(pipeline.select(clock.ns + 600_000_000)[:2], ('I', 'vision_stale'))
            self.assertEqual(logger.quality['events_measurement_start'], 1)

    def test_other_class_cannot_trigger_or_replace_fixed_quadcopter_class(self):
        args = parse_args(['--seconds', '1'])
        clock = Clock()
        target = types.SimpleNamespace(track_id=7, class_id=0,
                                       coordinates=lambda w, h: dict(cx=751, cy=484))
        other = types.SimpleNamespace(track_id=8, class_id=1,
                                      coordinates=lambda w, h: dict(cx=100, cy=100))
        frame = types.SimpleNamespace(shape=(720, 1280, 3))
        detections = iter([[other], [target, other], [other], [target]])
        samples = iter(range(1, 5))
        source = types.SimpleNamespace(error=None)
        with tempfile.TemporaryDirectory() as directory:
            logger = LatencyLoggerV2(Port(), 1, directory)
            pipeline = DetectionPipeline(source, types.SimpleNamespace(process=lambda frame: next(detections)),
                                         lambda ds, locked: ds[0] if ds else None, logger, args)

            def read(previous):
                number = next(samples, None)
                if number is None:
                    pipeline.stop.set()
                    return None
                clock.ns += 10_000_000
                return frame, number, clock.ns - 3_000_000, clock.ns - 2_000_000

            source.read = read
            with patch('software.test.logger.record_latency_v2.time.perf_counter_ns', clock.now):
                pipeline.run()
            logger.close()
            self.assertIsNone(pipeline.error)
            self.assertEqual(logger.metadata['trigger_frame_id'], 2)
            vision = rows(logger.path, 'vision')
            self.assertEqual([v['status'] for v in vision], ['detected', 'target_lost', 'detected'])
            self.assertEqual([json.loads(v['details'])['target_class_id'] for v in vision], [0, None, 0])
            self.assertEqual(pipeline.class_ids, frozenset({0}))
            self.assertEqual(logger.quality['events_measurement_start'], 1)

    def test_fixed_deadline_includes_detection_wait_but_does_not_reset_on_loss(self):
        clock = Clock()
        args = parse_args(['--seconds', '.175'])
        with tempfile.TemporaryDirectory() as directory:
            logger = LatencyLoggerV2(Port(), args.seconds, directory)
            pipeline = types.SimpleNamespace(error=None, source=types.SimpleNamespace(error=None))

            def select(now):
                if now >= 1_100_000_000 and logger.start_ns is None:
                    logger.start(now, 1)
                logger.last_ack_ns = now
                return ('A,1,2,1', 'normal_tracking', None) if now == logger.start_ns else ('A,0,0,0', 'target_lost', None)

            pipeline.select = select
            with patch('software.test.logger.record_latency_v2.time.perf_counter_ns', clock.now), \
                    patch('software.test.logger.record_latency_v2.time.sleep', clock.sleep):
                record(args, logger, pipeline)
            logger.close()
            self.assertEqual(clock.ns, 1_275_000_000)
            commands = rows(logger.path, 'events')
            commands = [r for r in commands if r['event'] == 'command']
            self.assertEqual(len(commands), 4)
            self.assertTrue(all(int(c['pc_ns']) < logger.end_ns for c in commands))
            self.assertEqual(commands[-1]['scenario'], 'target_lost')
            self.assertEqual(logger.metadata['termination'], 'duration_elapsed')

    def test_detection_timeout_creates_no_recording(self):
        clock = Clock()
        args = parse_args(['--seconds', '1', '--detect-timeout', '.1'])
        pipeline = types.SimpleNamespace(error=None, source=types.SimpleNamespace(error=None),
                                         select=lambda now: ('I', 'waiting_for_detection', None))
        with tempfile.TemporaryDirectory() as directory:
            logger = LatencyLoggerV2(Port(), 1, Path(directory) / 'recordings')
            with patch('software.test.logger.record_latency_v2.time.perf_counter_ns', clock.now), \
                    patch('software.test.logger.record_latency_v2.time.sleep', clock.sleep):
                with self.assertRaisesRegex(RuntimeError, 'first drone detection'):
                    record(args, logger, pipeline)
            logger.close()
            self.assertIsNone(logger.path)

    def test_motor_back_calculation_handles_wrap_and_rejects_bad_pair(self):
        feedback = dict(seq=3, motor_id=1, a=20, b=10, status=-3, pc_ns=900_000_000)
        response = dict(seq=3, motor_id=1, a=40, b=10, status=0, pc_ns=999_000_000)
        sample = motor_sample(feedback, response, (1 << 32) - 20)
        self.assertEqual(sample['start_timestamp'], (1 << 32) - 20)
        self.assertEqual(sample['end_timestamp'], 20)
        self.assertEqual(sample['latency_ms'], .04)
        # Delayed PC report delivery does not alter the MCU latency.
        feedback['pc_ns'] += 100_000_000
        self.assertEqual(motor_sample(feedback, response, (1 << 32) - 20)['latency_ms'], .04)
        with self.assertRaises(ValueError):
            motor_sample(feedback, response, 123)
        with self.assertRaises(ValueError):
            motor_sample(feedback, dict(response, status=4), (1 << 32) - 20)

    def test_three_csvs_ack_race_and_invalid_motor_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            logger = LatencyLoggerV2(Port(), 1, directory)
            logger.start(1_000, 4)
            # A fast reader can enqueue C before the main thread enqueues command.
            logger.emit('C', pc_ns=4_000_000, seq=1, motor_id=0, a=20, b=0, status=1)
            logger.emit('command', pc_ns=2_000, seq=1, scenario='normal_tracking',
                        details=dict(command='A,2,3,1', write_end_ns=3_000, vision=dict(frame_id=4)))
            logger.emit('A', pc_ns=4_001_000, seq=1, motor_id=1, a=100, b=200, status=0)
            logger.emit('F', pc_ns=5_000_000, seq=1, motor_id=1, a=250, b=50, status=3)
            logger.emit('R', pc_ns=6_000_000, seq=1, motor_id=1, a=150, b=50, status=0)
            logger.emit('R', pc_ns=6_001_000, seq=2, motor_id=1, a=0, b=0, status=4)
            logger.emit('R', pc_ns=6_002_000, seq=3, motor_id=1, a=100, b=0, status=0)
            logger.emit('vision', pc_ns=logger.end_ns, details={})  # Exact deadline is excluded.
            logger.close()
            self.assertIsNone(logger.error)
            self.assertEqual(rows(logger.path, 'vision'), [])
            comm = rows(logger.path, 'communication')
            self.assertEqual(len(comm), 1)
            self.assertEqual(float(comm[0]['latency_ms']), 3.998)
            motor = rows(logger.path, 'motor')
            self.assertEqual([r['status'] for r in motor], ['observed', 'firmware_status_4', 'incomplete_trace'])
            self.assertEqual([r['latency_ms'] for r in motor], ['0.15', '', ''])
            self.assertEqual(motor[0]['frame_id'], '4')
            metadata = json.loads((logger.path / 'metadata.json').read_text())
            self.assertFalse(metadata['video_recording'])
            self.assertEqual(metadata['quality']['incomplete_motor_trace'], 1)

    def test_existing_run_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            logger = LatencyLoggerV2(Port(), 1, directory)
            # Block writer setup until an existing output directory has been supplied.
            logger.path = Path(directory) / 'existing'
            logger.path.mkdir()
            metadata = logger.path / 'metadata.json'
            metadata.write_text('keep', encoding='utf-8')
            logger.start_ns, logger.end_ns = 1, 100
            logger.emit('measurement_start', pc_ns=1)
            logger.close()
            self.assertIn('CSV writer', logger.error)
            self.assertEqual(metadata.read_text(), 'keep')

    def test_fragmented_serial_handshake_feedback_and_startup_health(self):
        class FragmentedPort(Port):
            def __init__(self):
                super().__init__()
                self.fragments = []
                self.lock = threading.Lock()

            @property
            def in_waiting(self):
                with self.lock:
                    return len(self.fragments[0]) if self.fragments else 0

            def read(self, size):
                with self.lock:
                    return self.fragments.pop(0) if size and self.fragments else b''

            def feed(self, *fragments):
                with self.lock:
                    self.fragments.extend(fragments)

        with tempfile.TemporaryDirectory() as directory:
            port = FragmentedPort()
            logger = LatencyLoggerV2(port, 1, directory)
            port.feed(b'LAT,Q,0,2,0,0,6\nLAT,H,', b'0,0,1,0,0\n')
            try:
                self.assertTrue(logger.ready.wait(1))
                logger.start(1, 1)
                port.feed(b'LAT,C,1,0,30,0,1\nLAT,A,1,1,100,0,0\nLAT,F,1,1,',
                          b'250,50,3\nLAT,R,1,1,150,50,0\n')
                # Wait for this known record, without polling sleeps.
                received = threading.Event()
                original_emit = logger.emit

                def observed_emit(event, **data):
                    value = original_emit(event, **data)
                    if event == 'D':
                        received.set()
                    return value

                logger.emit = observed_emit
                port.feed(b'LAT,D,0,0,2,0,0\n')
                self.assertTrue(received.wait(1))
            finally:
                logger.close()
            self.assertIsNone(logger.error)
            self.assertIsNotNone(logger.last_ack_ns)
            self.assertEqual(logger.metadata['startup_quality']['events_Q'], 1)
            self.assertEqual(logger.metadata['feedback_axes_censored'], [2])
            self.assertEqual(rows(logger.path, 'motor')[0]['latency_ms'], '0.15')
            self.assertEqual(logger.quality['firmware_events_dropped'], 2)

    def test_ack_loss_and_writer_failure_abort(self):
        clock = Clock()
        args = parse_args(['--seconds', '2'])
        pipeline = types.SimpleNamespace(error=None, source=types.SimpleNamespace(error=None),
                                         select=lambda now: ('I', 'vision_stale', None))
        with tempfile.TemporaryDirectory() as directory:
            logger = LatencyLoggerV2(Port(), 2, directory)
            logger.start(clock.now(), 1)
            try:
                with patch('software.test.logger.record_latency_v2.time.perf_counter_ns', clock.now), \
                        patch('software.test.logger.record_latency_v2.time.sleep', clock.sleep), redirect_stdout(io.StringIO()):
                    with self.assertRaisesRegex(RuntimeError, 'ACK'):
                        record(args, logger, pipeline)
                    logger.error = 'CSV writer: disk full'
                    with self.assertRaisesRegex(RuntimeError, 'disk full'):
                        record(args, logger, pipeline)
            finally:
                logger.close()

    def test_class_filter_and_cli_validation(self):
        self.assertEqual(drone_classes({0: 'person', 1: 'Quadcopter'}, None), [1])
        self.assertEqual(drone_classes({0: 'quadcopter', 1: 'fixed-wing'}, None), [0])
        self.assertEqual(drone_classes({0: 'custom'}, [0]), [0])
        with self.assertRaises(ValueError):
            drone_classes({0: 'person'}, None)
        with self.assertRaises(ValueError):
            drone_classes({0: 'fixed-wing'}, None)
        for arguments in ([], ['--seconds', 'nan'], ['--seconds', '0'],
                          ['--seconds', '60', '--hz', '1'], ['--seconds', '4000']):
            with self.subTest(arguments=arguments), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                parse_args(arguments)


if __name__ == '__main__':
    unittest.main()
