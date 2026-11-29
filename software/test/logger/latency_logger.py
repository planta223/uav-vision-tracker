"""Optional bounded, asynchronous latency recording. No physical E2E inference."""
import csv
import hashlib
import json
import platform
import queue
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path


FIELDS = ('event', 'pc_ns', 'seq', 'scenario', 'motor_id', 'a', 'b', 'status', 'details')


class LatencyLogger:
    def __init__(self, path, port, conditions):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.stream = self.path.open('x', newline='', encoding='utf-8')
        self.queue = queue.Queue(8192)
        self.dropped = 0
        self.error = None
        self.seq = 0
        self.port = port
        self.stop = threading.Event()
        self.ready = threading.Event()
        self.last_ack_ns = None
        self.metadata = dict(conditions, python=sys.version, platform=platform.platform(),
                             run_id=uuid.uuid4().hex,
                             clock=vars(time.get_clock_info('perf_counter')),
                             physical_e2e_measured=False,
                             response_definition='CAN call return to first qualifying RPM RX; not motion onset',
                             rpm_threshold=2, stationary_threshold=1, baseline_max_age_ms=200,
                             response_timeout_ms=1000, poll_slot_ms=25, same_kind_poll_ms=100)
        try:
            self.metadata['git_revision'] = subprocess.check_output(
                ['git', 'rev-parse', 'HEAD'], text=True, stderr=subprocess.DEVNULL).strip()
            self.metadata['git_status'] = subprocess.check_output(
                ['git', 'status', '--short'], text=True).strip()
        except (OSError, subprocess.CalledProcessError):
            pass
        # Keep source identity for dirty worktrees and the separately located Vision app.
        project_root = Path(__file__).resolve().parents[3]
        source_root = project_root / 'firmware' / 'motor_control'
        vision_root = Path(conditions.get('vision_dir', '.'))
        paths = list((source_root / 'Core').rglob('*.cpp')) + list((source_root / 'Core').rglob('*.h'))
        paths += list((project_root / 'software' / 'test').rglob('*.py')) + [source_root / 'platformio.ini']
        paths += list((vision_root / 'uav_tracker').glob('*.py'))
        self.metadata['source_sha256'] = {
            str(p.resolve()): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths if p.is_file()}
        self.writer = threading.Thread(target=self._write, daemon=True)
        self.reader = threading.Thread(target=self._receive, daemon=True)
        self.writer.start()
        self.reader.start()

    def emit(self, event, *, pc_ns=None, seq='', scenario='', motor_id='', a='', b='', status='', **details):
        row = (event, pc_ns if pc_ns is not None else time.perf_counter_ns(), seq,
               scenario, motor_id, a, b, status, json.dumps(details, separators=(',', ':')))
        try:
            self.queue.put_nowait(row)
        except queue.Full:
            self.dropped += 1

    def _write(self):
        try:
            writer = csv.writer(self.stream)
            writer.writerow(FIELDS)
            last = time.monotonic()
            while True:
                row = self.queue.get()
                if row is None:
                    break
                writer.writerow(row)
                if time.monotonic() - last >= 1:
                    self.stream.flush()
                    last = time.monotonic()
        except Exception as exc:
            self.error = repr(exc)
            print(f'Latency CSV writer failed: {exc}', file=sys.stderr)
        finally:
            self.stream.close()

    def _receive(self):
        buffer = bytearray()
        try:
            while not self.stop.wait(0.001):
                buffer.extend(self.port.read(min(self.port.in_waiting, 4096)))
                while b'\n' in buffer:
                    raw, _, rest = buffer.partition(b'\n')
                    buffer[:] = rest
                    now = time.perf_counter_ns()
                    text = raw.decode('ascii', errors='replace').strip()
                    parts = text.split(',')
                    if len(parts) == 7 and parts[0] == 'LAT':
                        try:
                            seq, axis, a, b, status = map(int, parts[2:])
                        except ValueError:
                            self.emit('invalid_rx', raw=text)
                            continue
                        self.emit(parts[1], pc_ns=now, seq=seq, motor_id=axis, a=a, b=b, status=status)
                        if parts[1] == 'H' and a == 1:
                            self.ready.set()
                        elif parts[1] == 'C':
                            self.last_ack_ns = now
                    else:
                        self.emit('serial_log', pc_ns=now, raw=text)
                if len(buffer) > 8192:
                    self.emit('rx_overflow', a=len(buffer))
                    buffer.clear()
        except Exception as exc:
            self.emit('rx_error', error=repr(exc))
            self.metadata['rx_error'] = repr(exc)

    def send(self, command, scenario, vision=None):
        # Never reuse an ID within a run. At 20 Hz this covers ~54 minutes.
        if self.seq == 65535:
            raise RuntimeError('Latency sequence exhausted; start a new recording')
        self.seq += 1
        packet = f'L,{self.seq},{command}\n'.encode('ascii')
        if len(packet.rstrip(b'\n')) > 31:
            raise ValueError('Instrumented command exceeds firmware line capacity')
        begin = time.perf_counter_ns()
        try:
            written = self.port.write(packet)
            if written != len(packet):
                raise OSError('Partial serial write')
        except Exception as exc:
            self.emit('write_failed', seq=self.seq, scenario=scenario, command=command, error=repr(exc))
            raise
        end = time.perf_counter_ns()
        self.emit('command', pc_ns=begin, seq=self.seq, scenario=scenario,
                  command=command, write_end_ns=end, vision=vision)

    def close(self):
        self.stop.set()
        self.reader.join()
        if self.writer.is_alive():
            while self.writer.is_alive():
                try:
                    self.queue.put(None, timeout=0.1)
                    break
                except queue.Full:
                    continue
        self.writer.join()
        self.metadata.update(pc_log_dropped=self.dropped, writer_error=self.error,
                             commands_sent=self.seq)
        self.path.with_suffix('.metadata.json').write_text(
            json.dumps(self.metadata, indent=2), encoding='utf-8')
        print(f'Latency CSV: {self.path} (dropped={self.dropped}, error={self.error})')
