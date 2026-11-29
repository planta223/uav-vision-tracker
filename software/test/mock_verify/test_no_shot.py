"""Regression checks for removal of the auxiliary output feature."""
import inspect
from pathlib import Path
import unittest

from software.test.logger.latency_logger import LatencyLogger
from software.test.program_entry.control_dashboard import send_packet


class NoShotTests(unittest.TestCase):
    def test_packet_contains_only_control_command(self):
        class Port:
            def write(self, data):
                self.data = data
                return len(data)
        port = Port()
        send_packet(port, 'I')
        self.assertEqual(port.data, b'I\n')
        self.assertNotIn('shot', inspect.signature(send_packet).parameters)
        self.assertNotIn('shot', inspect.signature(LatencyLogger.send).parameters)

    def test_firmware_has_no_auxiliary_output_handler(self):
        root = Path(__file__).resolve().parents[3]
        firmware = root / 'firmware/motor_control/Core'
        self.assertFalse((firmware / 'Src/shot_motor.cpp').exists())
        self.assertFalse((firmware / 'Inc/shot_motor.h').exists())
        main = (firmware / 'Src/main.cpp').read_text(encoding='utf-8')
        self.assertNotIn('shot_motor', main)
        self.assertNotIn('strcmp(data, "X")', main)
        config = (firmware / 'Inc/config.h').read_text(encoding='utf-8')
        self.assertNotIn('SHOT_MOTOR_', config)


if __name__ == '__main__':
    unittest.main()
