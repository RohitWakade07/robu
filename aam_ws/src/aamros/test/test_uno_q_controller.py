"""Regression checks for PID saturation and controller stop behaviour."""
import unittest
from unittest.mock import Mock

from aamros.uno_q_controller import PID, UnoQController


class ControllerTests(unittest.TestCase):
    def test_pid_saturation_does_not_wind_up(self):
        pid = PID(1.0, 1.0, 0.0, 0.2)
        for _ in range(100):
            self.assertEqual(pid.step(1.0, 0.1), 0.2)
        self.assertEqual(pid.integral, 0.0)
        self.assertLess(pid.step(-0.1, 0.1), 0.0)
        pid.reset()
        self.assertEqual(pid.step(0.0, 0.1), 0.0)

    def controller(self):
        node = object.__new__(UnoQController)
        node.p = dict(feedback_timeout=0.35, command_timeout=0.3,
                      encoder_heading_weight=0.1, wheel_separation=0.42,
                      max_wheel_command=0.2, left_feedforward=1.0,
                      right_feedforward=1.0, left_encoder_enabled=True,
                      max_heading_error=0.21, require_scan=False)
        node.previous_control = 9.95
        node.ticks_at = node.imu_at = node.command_at = 10.0
        node.bias = 0.0
        node.active = True
        node.fault = False
        node.target = (0.1, 0.0)
        node.reference = node.encoder_heading = 0.0
        node.gyro_heading = 0.1
        node.last_motion = [10.0, 10.0]
        node.velocities = (0.1, 0.1)
        node.speed_pids = [PID(0.5, 0.2, 0.0, 0.1) for _ in range(2)]
        node.heading_pid = PID(1.5, 0.05, 0.2, 0.3)
        node.send = Mock()
        node.report = Mock()
        return node

    def test_left_heading_error_commands_right_correction(self):
        node = self.controller()
        node.control(10.0)
        v, w = node.send.call_args.args
        self.assertGreater(v, 0)
        self.assertLess(w, 0)

    def test_stale_feedback_stops_and_latches_fault(self):
        node = self.controller()
        node.imu_at = 9.0
        node.control(10.0)
        node.send.assert_called_with(0.0, 0.0)
        self.assertTrue(node.fault)

    def test_stale_scan_stops_navigation(self):
        node = self.controller()
        node.p['require_scan'] = True
        node.scan_at = 9.0
        node.control(10.0)
        node.send.assert_called_with(0.0, 0.0)
        self.assertTrue(node.fault)

    def test_expired_command_stops(self):
        node = self.controller()
        node.command_at = 9.0
        node.control(10.0)
        node.send.assert_called_with(0.0, 0.0)
        self.assertFalse(node.active)

    def test_stalled_encoder_stops(self):
        node = self.controller()
        node.last_motion[0] = 9.0
        node.control(10.0)
        node.send.assert_called_with(0.0, 0.0)
        self.assertTrue(node.fault)

    def test_single_encoder_uses_imu_to_adjust_left_motor(self):
        node = self.controller()
        node.p['left_encoder_enabled'] = False
        node.last_motion[0] = 9.0
        node.velocities = (0.0, 0.1)
        node.control(10.0)
        v, w = node.send.call_args.args
        self.assertFalse(node.fault)
        self.assertLess(w, 0)
        self.assertAlmostEqual(v + w * 0.21, 0.1)

    def test_single_encoder_heading_limit_stops(self):
        node = self.controller()
        node.p['left_encoder_enabled'] = False
        node.gyro_heading = 0.3
        node.control(10.0)
        node.send.assert_called_with(0.0, 0.0)
        self.assertTrue(node.fault)


if __name__ == '__main__':
    unittest.main()
