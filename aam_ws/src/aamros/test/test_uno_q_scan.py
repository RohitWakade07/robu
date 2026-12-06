import math
import unittest

from aamros.uno_q_scan import scan_ranges


class ChassisFilterTests(unittest.TestCase):
    def setUp(self):
        self.mount = (0.20, 0.0, 0.0)
        self.footprint = (0.25, 0.25, 0.225, 0.01)

    def test_camera_ray_does_not_clear_space_behind_camera(self):
        # Positive screen Y is rearward. Include a farther return in the same bin.
        ranges = scan_ranges([(0.0, 0.13), (0.0, 1.0)], self.mount, self.footprint, 360)
        self.assertTrue(math.isnan(ranges[0]))

    def test_keeps_close_external_forward_and_rear_obstacles(self):
        ranges = scan_ranges([(0.0, -0.12), (0.0, 0.55)], self.mount, self.footprint, 360)
        self.assertAlmostEqual(ranges[180], 0.12)
        self.assertAlmostEqual(ranges[0], 0.55)

    def test_applies_lidar_mount_yaw_before_self_filtering(self):
        ranges = scan_ranges([(0.13, 0.0), (0.0, -0.32)],
                             (0.20, 0.0, -math.pi / 2), self.footprint, 360)
        self.assertTrue(math.isnan(ranges[90]))
        self.assertAlmostEqual(ranges[180], 0.32)
