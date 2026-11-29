"""Hardware-free checks of measurement semantics, transport and statistics."""
import csv
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import types
from pathlib import Path
from unittest.mock import patch

from software.test.logger.analyze_latency import analyze, percentile, summarize, plots
from software.test.logger.analyze_latency import main as analyze_main
from software.test.logger.latency_logger import FIELDS, LatencyLogger
from software.test.program_entry.vision_input import VisionInput, VISION_DIR
from software.test.program_entry.control_dashboard import TrackingWorker, send_packet


class FakePort:
    def __init__(self):
        self.buffer = bytearray()
        self.writes = []
        self.lock = threading.Lock()

    @property
    def in_waiting(self):
        with self.lock:
            return len(self.buffer)

    def read(self, n):
        with self.lock:
            result = bytes(self.buffer[:n])
            del self.buffer[:n]
            return result

    def write(self, packet):
        self.writes.append(packet)
        return len(packet)

    def feed(self, packet):
        with self.lock:
            self.buffer.extend(packet)


class MeasurementTests(unittest.TestCase):
    def make_csv(self, path, entries):
        with path.open('w', newline='', encoding='utf-8') as stream:
            writer = csv.DictWriter(stream, fieldnames=FIELDS)
            writer.writeheader()
            for entry in entries:
                row = dict.fromkeys(FIELDS, '')
                row.update(pc_ns=1_000_000_000, details='{}')
                row.update(entry)
                if isinstance(row['details'], dict):
                    row['details'] = json.dumps(row['details'])
                writer.writerow(row)

    def test_rtt_and_firmware_durations_never_mix_clock_origins(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'run.csv'
            self.make_csv(path, [
                dict(event='C', seq='1', a='400', status='1', pc_ns=1_020_000_000),
                dict(event='command', seq='1', scenario='normal_tracking',
                     details=dict(write_end_ns=1_001_000_000)),
                dict(event='R', seq='1', motor_id='1', a='90000', b='800', status='0'),
                dict(event='R', seq='2', motor_id='1', a='999999', status='0'),
                dict(event='R', seq='1', motor_id='2', a='0', status='4'),
                dict(event='D', a='3'),
            ])
            samples, quality = analyze(path)
            values = {s['metric']: s['latency_ms'] for s in samples}
            self.assertEqual(values['Command ACK RTT'], 20)
            self.assertEqual(values['Arduino command handler'], .4)
            self.assertEqual(values['Command-to-feedback observation'], 90)
            self.assertEqual(quality['orphan_R'], 1)
            self.assertEqual(quality['response_status_4'], 1)
            self.assertEqual(quality['firmware_events_dropped'], 3)
            self.assertFalse(any('E2E' in k or 'End-to-End' in k for k in values))

    def test_shared_clock_required_and_frame_reuse_counted(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'run.csv'
            vision = dict(session='s', frame_id=1, received_ns=900_000_000,
                          stored_ns=901_000_000, selected_ns=999_000_000,
                          timing=dict(capture_begin_ns=1, frame_available_ns=2, result_ready_ns=3),
                          shared_clock=False)
            self.make_csv(path, [dict(event='vision', details=vision)] + [
                dict(event='command', seq=str(i), details=dict(vision=vision, write_end_ns=1_001_000_000))
                for i in (1, 2)])
            samples, quality = analyze(path)
            self.assertEqual(quality['reused_frame_commands'], 1)
            self.assertEqual(quality['missing_command_ack'], 2)
            self.assertNotIn('Frame available-to-write', {s['metric'] for s in samples})
            self.assertNotIn('Vision IPC and scheduling', {s['metric'] for s in samples})

    def test_statistics_and_rendering(self):
        self.assertEqual(percentile([1, 2, 3, 4, 5], .95), 4.8)
        samples = [dict(metric='Command-to-feedback observation', scenario='rest_to_motion',
                        motor_id='1', latency_ms=n, time_s=n, seq=n) for n in (1, 2, 3, 4, 5)]
        result = summarize(samples)[0]
        self.assertEqual(result['mean_ms'], 3)
        self.assertAlmostEqual(result['std_ms'], 1.5811388300841898)
        self.assertEqual(result['p99_ms'], 4.96)
        with tempfile.TemporaryDirectory() as tmp:
            plots(samples, Path(tmp))
            self.assertEqual(len(list(Path(tmp).glob('*.png'))), 4)

    def test_analyzer_cli_artifacts_and_quality(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'synthetic.csv'
            self.make_csv(path, [dict(event='command', seq='1', scenario='test',
                details=dict(write_end_ns=1_001_000_000))])
            path.with_suffix('.metadata.json').write_text(json.dumps(
                dict(commands_sent=2, pc_log_dropped=1, writer_error=None)))
            with patch.object(sys, 'argv', ['analyze_latency.py', str(path), '--output', str(path.with_suffix(''))]), contextlib.redirect_stdout(io.StringIO()):
                analyze_main()
            output = path.with_suffix('')
            quality = json.loads((output / 'quality.json').read_text())
            self.assertEqual(quality['command_records_missing'], 1)
            self.assertEqual(quality['pc_log_dropped'], 1)
            self.assertEqual(quality['missing_command_ack'], 1)
            self.assertTrue((output / 'summary.csv').exists())
            self.assertTrue((output / 'conditions.json').exists())
            self.assertTrue((output / 'feedback_distribution.png').exists())

    def test_fragmented_serial_and_csv_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            port = FakePort()
            logger = LatencyLogger(Path(tmp) / 'run.csv', port, {})
            try:
                logger.send('A,-32768,-32768,1', 'normal_tracking')
                self.assertEqual(port.writes[0], b'L,1,A,-32768,-32768,1\n')
                port.feed(b'LAT,C,1,0,')
                time.sleep(.01)
                port.feed(b'400,0,1\nLAT,H,0,0,1,0,0\n')
                deadline = time.monotonic() + 1
                while port.in_waiting and time.monotonic() < deadline:
                    time.sleep(.005)
            finally:
                logger.close()
            samples, quality = analyze(Path(tmp) / 'run.csv')
            self.assertEqual(quality['missing_command_ack'], 0)
            self.assertEqual(quality['firmware_handshakes'], 1)
            self.assertEqual(logger.dropped, 0)
            self.assertIsNone(logger.error)
            self.assertEqual(len(samples), 3)

    def test_sequence_exhaustion_and_packet_capacity(self):
        with tempfile.TemporaryDirectory() as tmp:
            logger = LatencyLogger(Path(tmp) / 'run.csv', FakePort(), {})
            try:
                logger.seq = 65534
                logger.send('A,-32768,-32768,1', 'test')
                self.assertLessEqual(len(logger.port.writes[-1].rstrip()), 31)
                with self.assertRaises(RuntimeError):
                    logger.send('I', 'test')
            finally:
                logger.close()

    def test_dashboard_traced_control_keeps_one_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            port = FakePort()
            logger = LatencyLogger(Path(tmp) / 'dashboard.csv', port, {})
            try:
                send_packet(port, 'P,x', logger, 'pc')
                self.assertEqual(port.writes, [b'L,1,P,x\n'])
            finally:
                logger.close()

    def test_dashboard_worker_links_capture_frame_and_avoids_fake_ipc(self):
        import numpy as np
        begin = time.perf_counter_ns()
        source = types.SimpleNamespace(
            read=lambda: np.zeros((720, 1280, 3), dtype=np.uint8),
            last_delivered_time=time.monotonic(), last_delivered_sequence=42,
            last_delivered_timing=dict(capture_begin_ns=begin, frame_available_ns=begin))
        events = []
        logger = types.SimpleNamespace(emit=lambda event, **data: events.append((event, data)))
        def process(frame):
            worker.stop.set()
            return []
        worker = TrackingWorker(source, lambda: types.SimpleNamespace(process=process),
                                lambda *a: None, (101, 134), logger)
        worker.set_auto(True)
        worker.run()
        meta = worker.result['latency']
        self.assertEqual(meta['frame_id'], 42)
        self.assertEqual(meta['transport'], 'in_process')
        self.assertTrue(meta['shared_clock'])
        self.assertLessEqual(meta['timing']['frame_available_ns'], meta['timing']['inference_begin_ns'])
        self.assertLessEqual(meta['timing']['inference_begin_ns'], meta['timing']['result_ready_ns'])
        self.assertEqual(events[0][0], 'vision')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'run.csv'
            self.make_csv(path, [dict(event='vision', details=meta)])
            samples, _ = analyze(path)
            names = {s['metric'] for s in samples}
            self.assertIn('Capture buffer wait', names)
            self.assertIn('Detection and target selection', names)
            self.assertNotIn('Vision IPC and scheduling', names)

    def test_vision_latest_metadata_and_timeout_are_atomic(self):
        vision = VisionInput()
        vision.process = type('Process', (), {'poll': lambda self: None})()
        vision.latest = (1, 2, 1)
        vision.metadata = {'frame_id': 9}
        with patch('software.test.program_entry.vision_input.time.monotonic', return_value=5):
            vision.updated_at = 4.5
            result, meta = vision.read(with_metadata=True)
            self.assertEqual(result, (1, 2, 1))
            self.assertEqual(meta['frame_id'], 9)
            meta['frame_id'] = 10
            self.assertEqual(vision.metadata['frame_id'], 9)
            vision.updated_at = 3
            self.assertIsNone(vision.read(with_metadata=True))

    @unittest.skipUnless('UAV_LATENCY' in (VISION_DIR / 'uav_tracker/app.py').read_text(encoding='utf-8'), 'Vision timestamp instrumentation is not applied')
    def test_external_vision_runtime_enabled_and_disabled_without_hardware(self):
        # Exercise the real output code with fake camera/model, including empty detections.
        app_path = VISION_DIR / 'uav_tracker/app.py'
        spec = importlib.util.spec_from_file_location('vision_probe.app', app_path)
        app = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(app)
        frame = types.SimpleNamespace(shape=(720, 1280, 3))
        camera = types.SimpleNamespace(read=lambda: frame, close=lambda: None,
            cap=types.SimpleNamespace(get=lambda key: 30, getBackendName=lambda: 'FAKE'))
        cv2 = types.SimpleNamespace(namedWindow=lambda *a: None, imshow=lambda *a: None,
            waitKey=lambda n: ord('q'), destroyAllWindows=lambda: None, WINDOW_NORMAL=0,
            CAP_PROP_FRAME_WIDTH=1, CAP_PROP_FRAME_HEIGHT=2, CAP_PROP_FPS=3)
        package = types.ModuleType('vision_probe')
        package.__path__ = []
        modules = {'vision_probe': package, 'cv2': cv2,
            'vision_probe.camera': types.SimpleNamespace(Camera=lambda *a: camera),
            'vision_probe.detector': types.SimpleNamespace(Detector=lambda *a: types.SimpleNamespace(process=lambda f: [])),
            'vision_probe.display': types.SimpleNamespace(draw=lambda *a: frame),
            'vision_probe.geometry': types.SimpleNamespace(pick_target=lambda *a: None, to_control_values=lambda *a: (0, 0)),
            'vision_probe.serial_link': types.SimpleNamespace(SerialLink=None, resolve_port=lambda p: None)}
        args = types.SimpleNamespace(serial=None, model='nonexistent-test-model', mode='track', tracker='test',
            conf=.5, imgsz=640, device='cpu', classes=None, camera=1, backend='dshow',
            width=1280, height=720, fps=30, baud=115200, print_every=1)
        for enabled in ('0', '1'):
            with self.subTest(enabled=enabled), patch.dict(sys.modules, modules), \
                 patch.dict(os.environ, UAV_LATENCY=enabled), patch.object(app, 'parse_args', return_value=args), \
                 patch('importlib.metadata.version', return_value='test'):
                stdout, stderr = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    result = app.main()
                self.assertEqual(result, 0, stderr.getvalue())
                rows = [json.loads(line) for line in stdout.getvalue().splitlines()]
                record = rows[-1]
                self.assertEqual(record['objects'], [])
                if enabled == '1':
                    self.assertEqual(rows[0]['event'], 'latency_config')
                    timing = record['timing']
                    self.assertLessEqual(timing['capture_begin_ns'], timing['frame_available_ns'])
                    self.assertLessEqual(timing['frame_available_ns'], timing['result_ready_ns'])
                else:
                    self.assertIsNone(record['timing'])


if __name__ == '__main__':
    unittest.main()
