"""Record vision/communication/motor latency from first drone detection, headlessly."""
import argparse
import hashlib
import logging
import math
from pathlib import Path
import sys
import threading
import time

from software.test.logger.latency_logger_v2 import LatencyLoggerV2
from software.test.logger.record_latency import LatestCamera


class DetectionPipeline:
    def __init__(self, source, detector, pick_target, logger, args, class_ids=(0,)):
        self.source, self.detector, self.pick_target = source, detector, pick_target
        self.logger, self.args = logger, args
        self.class_ids = frozenset(class_ids)
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.latest = None
        self.error = None
        self.thread = threading.Thread(target=self.run, name='latency-v2-inference', daemon=True)

    def run(self):
        previous, locked_id = 0, None
        try:
            while not self.stop.is_set():
                sample = self.source.read(previous)
                if sample is None:
                    if not self.stop.is_set():
                        raise RuntimeError('Camera stopped before recording completed')
                    return
                frame, previous, begin, available = sample
                inference_begin = time.perf_counter_ns()
                detections = [d for d in self.detector.process(frame) if d.class_id in self.class_ids]
                target = self.pick_target(detections, locked_id)
                height, width = frame.shape[:2]
                if (width, height) != (self.args.width, self.args.height):
                    raise RuntimeError('Actual camera resolution differs from calibration resolution')
                command = 'A,0,0,0'  # Preserve the existing AUTO target-lost behavior.
                if target is not None:
                    locked_id = target.track_id
                    point = target.coordinates(width, height)
                    dx = round(point['cx'] - (width / 2 + self.args.offset_x))
                    dy = round(-(point['cy'] - (height / 2 + self.args.offset_y)))
                    if not (-32768 <= dx <= 32767 and -32768 <= dy <= 32767):
                        raise ValueError('Calibrated coordinate outside int16 range')
                    command = f'A,{dx},{dy},1'
                result_ready = time.perf_counter_ns()
                with self.lock:
                    if self.stop.is_set():
                        return
                    if target is not None:
                        self.logger.start(result_ready, previous)
                    if self.logger.start_ns is None or result_ready >= self.logger.end_ns:
                        continue
                    metadata = dict(frame_id=previous, detected=target is not None,
                                    target_id=target.track_id if target is not None else None,
                                    target_class_id=target.class_id if target is not None else None,
                                    timing=dict(capture_begin_ns=begin, frame_available_ns=available,
                                                inference_begin_ns=inference_begin,
                                                result_ready_ns=result_ready))
                    self.logger.emit('vision', pc_ns=result_ready,
                                     scenario='normal_tracking' if target is not None else 'target_lost',
                                     details=metadata)
                    self.latest = command, metadata
        except Exception as exc:
            self.error = repr(exc)

    def select(self, now):
        with self.lock:
            if self.error or self.source.error:
                raise RuntimeError(self.error or self.source.error)
            if self.latest is None:
                return 'I', 'waiting_for_detection', None
            command, metadata = self.latest
            if now - metadata['timing']['frame_available_ns'] > self.args.stale_ms * 1e6:
                return 'I', 'vision_stale', None
            return command, 'normal_tracking' if metadata['detected'] else 'target_lost', metadata

    def close(self):
        with self.lock:
            self.stop.set()
        self.source.close()
        self.thread.join(timeout=2)


def positive(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError('Must be positive and finite')
    return number


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seconds', required=True, type=positive,
                        help='Recording duration from first drone detection (seconds)')
    parser.add_argument('--camera', type=int, default=1)
    parser.add_argument('--port', default='COM7')
    parser.add_argument('--model', type=Path, default=Path(__file__).resolve().parents[2] / 'vision/models/best.pt')
    parser.add_argument('--classes', type=int, nargs='+', help='Fixed class IDs for the entire run; default: quadcopter')
    parser.add_argument('--output-root', type=Path, default=Path(__file__).resolve().parent / '_logs')
    parser.add_argument('--detect-timeout', type=positive, help='Optional wait limit before first detection')
    parser.add_argument('--hz', type=positive, default=20)
    parser.add_argument('--stale-ms', type=positive, default=500)
    parser.add_argument('--width', type=int, default=1280)
    parser.add_argument('--height', type=int, default=720)
    parser.add_argument('--backend', choices=('dshow', 'msmf', 'auto'), default='dshow')
    parser.add_argument('--offset-x', type=float, default=101)
    parser.add_argument('--offset-y', type=float, default=134)
    parser.add_argument('--conf', type=float, default=.3)
    parser.add_argument('--device', default='cpu')
    parser.add_argument('--notes', default='')
    args = parser.parse_args(argv)
    if args.camera < 0 or min(args.width, args.height) < 1:
        parser.error('Invalid camera index or resolution')
    if not 0 <= args.conf <= 1 or not all(math.isfinite(x) for x in (args.offset_x, args.offset_y)):
        parser.error('Invalid confidence or calibration offset')
    if not 5 <= args.hz <= 50:
        parser.error('--hz must be between 5 and 50 (firmware watchdog: 300 ms)')
    if args.classes is not None and any(c < 0 for c in args.classes):
        parser.error('--classes must contain nonnegative class IDs')
    if args.seconds > 65535 / args.hz:
        parser.error('Duration exceeds 65535 traced commands; reduce --seconds or --hz')
    return args


def drone_classes(names, requested):
    names = dict(enumerate(names)) if isinstance(names, (list, tuple)) else names
    if requested is not None:
        if any(c not in names for c in requested):
            raise ValueError('--classes contains IDs absent from the model')
        return requested
    selected = [c for c, name in names.items() if str(name).strip().casefold() == 'quadcopter']
    if not selected:
        raise ValueError('Model has no quadcopter class; specify --classes ID [ID ...] explicitly')
    return selected


def record(args, logger, pipeline):
    period = round(1e9 / args.hz)
    deadline = waiting_since = time.perf_counter_ns()
    announced = False
    while True:
        now = time.perf_counter_ns()
        if logger.error:
            raise RuntimeError(logger.error)
        if pipeline.error or pipeline.source.error:
            raise RuntimeError(pipeline.error or pipeline.source.error)
        if logger.start_ns is not None:
            if not announced:
                print(f'RECORDING | {args.seconds:g}s | {logger.path.resolve()}', flush=True)
                announced = True
            if now >= logger.end_ns:
                logger.metadata['termination'] = 'duration_elapsed'
                return
            ack_reference = logger.last_ack_ns or logger.first_send_ns
            if ack_reference is not None and now - ack_reference > 1_000_000_000:
                raise RuntimeError('No command ACK for one second')
        elif args.detect_timeout is not None and now - waiting_since >= args.detect_timeout * 1e9:
            raise RuntimeError('Timed out waiting for first drone detection; no recording created')
        command, scenario, vision = pipeline.select(now)
        logger.send(command, scenario, vision)
        deadline += period
        after = time.perf_counter_ns()
        if after > deadline:
            missed = (after - deadline) // period + 1
            logger.emit('control_overrun', pc_ns=after, details=dict(skipped_ticks=missed))
            deadline += missed * period
        wake = min(deadline, logger.end_ns) if logger.end_ns is not None else deadline
        time.sleep(max(0, (wake - time.perf_counter_ns()) / 1e9))


def run(args):
    import serial
    from software.vision.uav_tracker.camera import Camera
    from software.vision.uav_tracker.detector import Detector
    from software.vision.uav_tracker.geometry import pick_target

    print('INITIALIZING | loading model and opening devices', flush=True)
    logging.getLogger('ultralytics').setLevel(logging.WARNING)
    detector = Detector(str(args.model), 'track', 'bytetrack.yaml', args.conf, 640, args.device, args.classes)
    classes = drone_classes(detector.model.names, args.classes)
    detector.options['classes'] = classes
    conditions = {k: str(v) if isinstance(v, Path) else v for k, v in vars(args).items()}
    conditions.update(controller='record_latency_v2.py', model_sha256=hashlib.sha256(args.model.read_bytes()).hexdigest(),
                      drone_classes=classes, class_selection='fixed_for_entire_run', model_names=detector.model.names)
    source = pipeline = camera = logger = None
    with serial.Serial(args.port, 115200, timeout=0, write_timeout=.2) as port:
        try:
            time.sleep(3)  # Arduino reset after opening serial.
            logger = LatencyLoggerV2(port, args.seconds, args.output_root, conditions)
            port.write(b'I\nL,1\nT,1\n')
            if not logger.ready.wait(3):
                raise RuntimeError(logger.error or 'No LAT handshake; upload the measurement firmware')
            camera = Camera(args.camera, args.backend, args.width, args.height, 30)
            source = LatestCamera(camera)
            pipeline = DetectionPipeline(source, detector, pick_target, logger, args, class_ids=classes)
            source.thread.start()
            pipeline.thread.start()
            print(f'WAITING | fixed classes={classes} | first matching detection starts recording | Ctrl+C to stop', flush=True)
            record(args, logger, pipeline)
        except KeyboardInterrupt:
            if logger:
                logger.metadata['termination'] = 'keyboard_interrupt'
        except Exception as exc:
            if logger:
                logger.metadata['termination'] = 'error'
                logger.metadata['termination_error'] = repr(exc)
            raise
        finally:
            if logger:
                logger.metadata['stop_requested_pc_ns'] = time.perf_counter_ns()
            try:
                port.write(b'STOP\nI\n')
            except (serial.SerialException, OSError):
                pass
            try:
                if pipeline:
                    pipeline.close()
                    logger.metadata.update(capture_thread_stopped=not source.thread.is_alive(),
                                           inference_thread_stopped=not pipeline.thread.is_alive())
                    if source.thread.is_alive() or pipeline.thread.is_alive():
                        logger.error = logger.error or 'Camera/inference thread did not stop'
                elif camera:
                    camera.close()
            finally:
                if logger:
                    try:
                        time.sleep(.2)  # Drain records for commands sent before the deadline.
                        port.write(b'T,0\nL,0\n')
                    except (serial.SerialException, OSError):
                        pass
                    finally:
                        logger.close()
    if logger.error:
        raise RuntimeError(logger.error)
    if logger.path is None:
        print('STOPPED | no drone detected; no recording created', flush=True)
    else:
        print(f'SAVED | {logger.path.resolve()} | pc_dropped={logger.dropped}'
              f' | firmware_dropped={logger.quality["firmware_events_dropped"]}'
              f' | missing_ack={logger.quality["missing_command_ack"]}', flush=True)


def main(argv=None):
    args = parse_args(argv)
    try:
        run(args)
    except KeyboardInterrupt:
        print('STOPPED | interrupted', flush=True)
    except Exception as exc:
        print(f'ERROR | {exc}', file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
