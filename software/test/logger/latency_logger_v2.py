"""First-detection-gated, asynchronous CSV logger; standard library only."""
import csv
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import platform
import queue
import threading
import time
import uuid


RAW_FIELDS = ('event', 'pc_ns', 'seq', 'scenario', 'motor_id', 'a', 'b', 'status', 'details')
SAMPLE_FIELDS = ('seq', 'frame_id', 'motor_id', 'scenario', 'clock', 'timestamp_unit',
                 'start_timestamp', 'end_timestamp', 'latency_ms', 'status', 'details')
UINT32_MASK = (1 << 32) - 1


def motor_sample(feedback, response, command_end):
    """Back-calculate CAN completion from MCU feedback RX and its measured interval.

    PC receipt timestamps cannot be converted to MCU timestamps without clock sync.
    Reject incomplete/inconsistent traces instead of supplying estimated endpoints.
    """
    elapsed_us = response['a']
    if (response['status'] != 0 or not 0 <= elapsed_us <= 1_000_000 or
            not 0 <= response['b'] <= elapsed_us or
            feedback['seq'] != response['seq'] or feedback['motor_id'] != response['motor_id'] or
            abs(feedback['status']) < 2 or feedback['b'] != response['b']):
        raise ValueError('Invalid qualifying feedback/response pair')
    end_us = feedback['a']
    start_us = (end_us - elapsed_us) & UINT32_MASK
    if not 0 <= end_us <= UINT32_MASK or start_us != command_end:
        raise ValueError('Feedback back-calculation does not match CAN completion')
    return dict(clock='mcu_micros_u32', timestamp_unit='us', start_timestamp=start_us,
                end_timestamp=end_us, latency_ms=elapsed_us / 1000, status='observed',
                details=dict(method='start=(F.a-R.a) modulo 2^32; verified against A.a',
                             feedback_report_pc_ns=feedback['pc_ns'],
                             response_report_pc_ns=response['pc_ns'],
                             query_to_rx_us=response['b']))


class LatencyLoggerV2:
    def __init__(self, port, seconds, output_root, conditions=None, *, queue_size=8192):
        self.port, self.seconds = port, seconds
        self.output_root = Path(output_root)
        self.path = None
        self.owns_directory = False
        self.start_ns = self.end_ns = None
        self.seq = 0
        self.last_ack_ns = self.first_send_ns = None
        self.error = None
        self.ready = threading.Event()
        self.stop = threading.Event()
        self.gate = threading.Lock()
        self.queue = queue.Queue(queue_size)
        self.dropped = 0
        self.quality = Counter()
        self.startup_quality = Counter()
        self.censored_axes = set()
        self.metadata = dict(conditions or {}, schema_version=2, run_id=uuid.uuid4().hex,
                             seconds=seconds, python=platform.python_version(),
                             clock=vars(time.get_clock_info('perf_counter')),
                             video_recording=False, preview=False,
                             trigger='first selected drone detection, including cold inference',
                             vision_definition='frame available to detection/target result ready',
                             communication_definition='serial write entry to complete C ACK on PC (RTT)',
                             motor_definition='successful CAN call return to qualifying RPM RX, MCU clock',
                             physical_motion_onset_measured=False,
                             pc_mcu_clock_synchronized=False)
        self.writer = threading.Thread(target=self._write, name='latency-v2-csv', daemon=True)
        self.reader = threading.Thread(target=self._receive, name='latency-v2-rx', daemon=True)
        self.writer.start()
        self.reader.start()

    def start(self, pc_ns, frame_id):
        with self.gate:
            if self.start_ns is not None:
                return False
            stamp = datetime.now(timezone(timedelta(hours=9))).strftime('%Y%m%d_%H%M%S')
            self.path = self.output_root / stamp
            self.start_ns = pc_ns
            self.end_ns = pc_ns + round(self.seconds * 1e9)
            self.metadata.update(start_pc_ns=pc_ns, end_pc_ns=self.end_ns,
                                 started_at_kst=datetime.now(timezone(timedelta(hours=9))).isoformat(),
                                 trigger_frame_id=frame_id)
            self._enqueue(dict(event='measurement_start', pc_ns=pc_ns, details=dict(frame_id=frame_id)))
            return True

    def _enqueue(self, row):
        try:
            self.queue.put_nowait(row)
        except queue.Full:
            self.dropped += 1

    def emit(self, event, *, pc_ns=None, **data):
        now = time.perf_counter_ns() if pc_ns is None else pc_ns
        with self.gate:
            if self.start_ns is None or now < self.start_ns:
                return False
            # Late serial records are retained for in-window commands during drain.
            if event == 'vision' and now >= self.end_ns:
                return False
            self._enqueue(dict(event=event, pc_ns=now, **data))
            return True

    def send(self, command, scenario, vision=None):
        if not (command == 'I' or command.startswith('A,')):
            raise ValueError('V2 accepts only existing tracking/idle commands')
        now = time.perf_counter_ns()
        if self.start_ns is None:
            packet = b'I\n'
            if self.port.write(packet) != len(packet):
                raise OSError('Partial serial write')
            return False
        if now >= self.end_ns:
            return False
        if self.seq == 65535:
            raise RuntimeError('Command sequence exhausted; start a new recording')
        self.seq += 1
        packet = f'L,{self.seq},{command}\n'.encode('ascii')
        if len(packet.rstrip(b'\n')) > 31:
            raise ValueError('Instrumented command exceeds firmware buffer')
        if self.first_send_ns is None:
            self.first_send_ns = now
        if self.port.write(packet) != len(packet):
            raise OSError('Partial serial write')
        self.emit('command', pc_ns=now, seq=self.seq, scenario=scenario,
                  details=dict(command=command, write_end_ns=time.perf_counter_ns(), vision=vision))
        return True

    def _receive(self):
        buffer = bytearray()
        try:
            while not self.stop.wait(.001):
                buffer.extend(self.port.read(min(self.port.in_waiting, 4096)))
                while b'\n' in buffer:
                    raw, _, rest = buffer.partition(b'\n')
                    buffer[:] = rest
                    now = time.perf_counter_ns()
                    text = raw.decode('ascii', errors='replace').strip()
                    parts = text.split(',')
                    if len(parts) != 7 or parts[0] != 'LAT':
                        self.emit('serial_log', pc_ns=now, details=dict(raw=text))
                        continue
                    try:
                        seq, axis, a, b, status = map(int, parts[2:])
                    except ValueError:
                        self.emit('invalid_rx', pc_ns=now, details=dict(raw=text))
                        continue
                    event = parts[1]
                    if self.start_ns is None:
                        self.startup_quality['events_' + event] += 1
                        if event == 'D':
                            self.startup_quality['firmware_events_dropped'] += a
                    if event == 'Q':
                        self.censored_axes.add(axis)
                    if event == 'H':
                        if a != 1 or self.ready.is_set():
                            raise RuntimeError('Unsupported LAT version or MCU restarted')
                        self.metadata['firmware_protocol'] = a
                        self.ready.set()
                    elif event == 'C':
                        self.last_ack_ns = now
                    self.emit(event, pc_ns=now, seq=seq, motor_id=axis, a=a, b=b, status=status)
                if len(buffer) > 8192:
                    self.emit('rx_overflow', details=dict(bytes=len(buffer)))
                    buffer.clear()
        except Exception as exc:
            self.error = f'Serial RX: {exc!r}'

    def _write(self):
        streams, writers = {}, {}
        commands, acknowledgements, candidates, feedback, contexts = {}, {}, {}, {}, {}
        acknowledged, outcomes = set(), set()
        last_flush = time.monotonic()

        def sample(group, row, **values):
            base = dict(seq=row.get('seq', ''), motor_id=row.get('motor_id', ''),
                        scenario=row.get('scenario', ''), frame_id='')
            base.update(values)
            base['details'] = json.dumps(base.get('details', {}), separators=(',', ':'))
            writers[group].writerow(base)

        def communication(seq):
            if seq not in commands or seq not in acknowledgements:
                return
            command, ack = commands.pop(seq), acknowledgements.pop(seq)
            acknowledged.add(seq)
            interval = ack['pc_ns'] - command['pc_ns']
            if interval < 0:
                self.quality['negative_ack_interval'] += 1
                return
            vision = command['details'].get('vision') or {}
            sample('communication', command, frame_id=vision.get('frame_id', ''),
                   clock='pc_perf_counter', timestamp_unit='ns', start_timestamp=command['pc_ns'],
                   end_timestamp=ack['pc_ns'], latency_ms=interval / 1e6, status=ack['status'],
                   details=dict(metric='ack_rtt', handler_us=ack['a'],
                                write_api_ms=(command['details']['write_end_ns'] - command['pc_ns']) / 1e6))

        try:
            while True:
                try:
                    row = self.queue.get(timeout=.2)
                except queue.Empty:
                    if streams and time.monotonic() - last_flush >= 1:
                        for stream in streams.values():
                            stream.flush()
                        last_flush = time.monotonic()
                    continue
                if row is None:
                    break
                if not streams:
                    # Only the writer performs disk I/O, after the trigger event.
                    self.path.mkdir(parents=True, exist_ok=False)
                    self.owns_directory = True
                    (self.path / 'README.md').write_text(
                        '# Latency logger v2\n\n'
                        'First-drone-detection-triggered vision, communication and motor latency.\n'
                        'No video or preview. Definitions and quality are in metadata.json.\n'
                        'Blank motor latency means no valid qualifying feedback measurement.\n', encoding='utf-8')
                    for group in ('events', 'vision', 'communication', 'motor'):
                        stream = (self.path / (group + '.csv')).open('x', newline='', encoding='utf-8')
                        streams[group] = stream
                        fields = RAW_FIELDS if group == 'events' else SAMPLE_FIELDS
                        writers[group] = csv.DictWriter(stream, fields)
                        writers[group].writeheader()
                event, seq = row['event'], row.get('seq', '')
                axis = row.get('motor_id', '')
                details = row.get('details', {})
                raw = {k: row.get(k, '') for k in RAW_FIELDS}
                raw['details'] = json.dumps(dict(details, phase='recording' if row['pc_ns'] < self.end_ns else 'drain'),
                                            separators=(',', ':'))
                writers['events'].writerow(raw)
                self.quality['events_' + event] += 1
                if event == 'vision':
                    timing = details['timing']
                    sample('vision', row, frame_id=details['frame_id'], clock='pc_perf_counter',
                           timestamp_unit='ns', start_timestamp=timing['frame_available_ns'],
                           end_timestamp=timing['result_ready_ns'],
                           latency_ms=(timing['result_ready_ns'] - timing['frame_available_ns']) / 1e6,
                           status='detected' if details['detected'] else 'target_lost', details=details)
                elif event == 'command':
                    commands[seq] = row
                    vision = details.get('vision') or {}
                    contexts[seq] = dict(frame_id=vision.get('frame_id', ''), scenario=row['scenario'])
                    communication(seq)  # ACK may arrive before write() returns.
                elif event == 'C':
                    if seq in acknowledged:
                        self.quality['duplicate_ack'] += 1
                    else:
                        acknowledgements[seq] = row
                        communication(seq)
                elif event == 'A':
                    candidates[seq, axis] = row
                elif event == 'F' and seq:
                    feedback[seq, axis] = row
                elif event == 'R':
                    key = seq, axis
                    if key in outcomes:
                        self.quality['duplicate_response'] += 1
                        continue
                    outcomes.add(key)
                    candidate, received = candidates.pop(key, None), feedback.pop(key, None)
                    self.quality[f'response_status_{row["status"]}'] += 1
                    if row['status'] == 0:
                        try:
                            values = motor_sample(received, row, candidate['a']) if candidate and received else None
                            if values is None:
                                raise ValueError('Missing candidate or feedback')
                            sample('motor', row, **contexts.get(seq, {}), **values)
                        except ValueError:
                            self.quality['incomplete_motor_trace'] += 1
                            sample('motor', row, status='incomplete_trace')
                    else:
                        sample('motor', row, status=f'firmware_status_{row["status"]}')
                elif event == 'D':
                    self.quality['firmware_events_dropped'] += row['a']
                if time.monotonic() - last_flush >= 1:
                    for stream in streams.values():
                        stream.flush()
                    last_flush = time.monotonic()
        except Exception as exc:
            self.error = f'CSV writer: {exc!r}'
        finally:
            for stream in streams.values():
                stream.close()
            self.quality['missing_command_ack'] = len(commands)
            self.quality['orphan_command_ack'] = len(acknowledgements)
            self.quality['response_candidates_without_outcome'] = len(candidates)

    def close(self):
        self.stop.set()
        self.reader.join(timeout=2)
        if self.reader.is_alive():
            self.error = self.error or 'Serial RX thread did not stop'
        while self.writer.is_alive():
            try:
                self.queue.put(None, timeout=.1)
                break
            except queue.Full:
                pass
        self.writer.join()
        self.metadata.update(commands_sent=self.seq, pc_log_dropped=self.dropped,
                             error=self.error, quality=dict(self.quality),
                             startup_quality=dict(self.startup_quality),
                             feedback_axes_censored=sorted(self.censored_axes))
        if self.owns_directory:
            (self.path / 'metadata.json').write_text(json.dumps(self.metadata, indent=2), encoding='utf-8')
