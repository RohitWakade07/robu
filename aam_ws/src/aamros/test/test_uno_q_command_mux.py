import time
import unittest
from unittest.mock import Mock

from geometry_msgs.msg import Twist
from std_srvs.srv import SetBool, Trigger

from aamros.uno_q_command_mux import UnoQCommandMux


class UnoQCommandMuxTests(unittest.TestCase):
    def setUp(self):
        self.node = object.__new__(UnoQCommandMux)
        self.node.manual_allowed = self.node.nav_allowed = True
        self.node.source = 'nav'
        self.node.last = {source: (0.0, False) for source in ('manual', 'nav')}
        self.node.active = {}
        self.node.accept_after = 0.0
        self.node.forwarded_motion = False
        self.node.state = Mock()
        self.node.output = Mock()
        self.move = Twist()
        self.move.linear.x = 0.1

    def test_manual_input_does_not_interrupt_active_nav_goal(self):
        self.node.active['follow_waypoints'] = True
        self.node.receive('manual', self.move)
        self.node.output.publish.assert_not_called()
        result = self.node.select(SetBool.Request(data=True), SetBool.Response())
        self.assertFalse(result.success)
        self.node.receive('nav', self.move)
        self.node.output.publish.assert_called_once_with(self.move)

    def test_stop_disarms_both_sources(self):
        self.node.receive('nav', self.move)
        self.node.stop(Trigger.Request(), Trigger.Response())
        self.node.receive('nav', self.move)
        self.node.receive('manual', self.move)
        self.assertEqual(self.node.source, 'stopped')
        self.assertEqual(self.node.output.publish.call_count, 2)
        self.assertEqual(self.node.output.publish.call_args.args[0], Twist())

    def test_watchdog_stops_stale_motion(self):
        self.node.receive('nav', self.move)
        self.node.last['nav'] = time.monotonic() - 1, True
        self.node.watchdog()
        self.assertEqual(self.node.output.publish.call_args.args[0], Twist())
        self.assertFalse(self.node.forwarded_motion)
