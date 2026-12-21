import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from research.simulator_v2.passive_flow_replay import PassiveFlowReplay
from research.simulator_v2.simulation_flow_driver import SimulationFlowDriver


class SimulationFlowDriverOwnerGateTests(unittest.TestCase):
    def test_records_fail_closed_owner_outcome(self):
        driver = object.__new__(SimulationFlowDriver)
        driver.notifications = []
        driver.owner_outcomes = []
        driver._owner_gate = lambda record, epoch: False
        record = object()

        self.assertFalse(driver._notify(record, 7))
        self.assertEqual(driver.notifications, [((record, 7), {})])
        self.assertEqual(driver.owner_outcomes, [False])

    def test_rejects_non_simulation_account_before_observer_setup(self):
        with self.assertRaisesRegex(ValueError, "isolated SIMULATION"):
            SimulationFlowDriver(
                SimpleNamespace(), "unused.sqlite3",
                select_candidate_ids=lambda: (),
                box_capture_path="unused",
                simulation_account=SimpleNamespace(value="paper"),
            )


class PassiveFlowReplayTests(unittest.TestCase):
    def test_exclusive_boundary_retains_event_and_driver(self):
        events = [
            SimpleNamespace(available_ms=ms, tick=ms * 10)
            for ms in (999, 1000, 1059, 1060, 1120)
        ]
        driver = Mock()
        driver.publish.side_effect = lambda event: event.available_ms
        robot = Mock()
        robot.current_candidate_id = "candidate"
        robot.virtual_clock_ms.return_value = 1000
        robot.create_passive_flow_driver.return_value = driver
        replay = PassiveFlowReplay(events, end_ms=1120)
        with patch("research.simulator_v2.passive_flow_replay.CausalIngress") as ingress:
            replay.begin(robot, SimpleNamespace(symbol="AXISUSDT"))
            replay.advance_before(1060)
            self.assertEqual(replay.decisions, [1000, 1059])
            self.assertEqual(replay.processed, 3)
            ingress.return_value.publish.assert_called_once_with(events[0])
            driver.rest.observe.assert_called_once_with(events[0])
            replay.advance_before(1060)
            self.assertEqual(replay.processed, 3)
            replay.advance_before(1120)
            self.assertEqual(replay.decisions, [1000, 1059, 1060])
            self.assertEqual(replay.processed, 4)
            replay.advance_before(1121)
            self.assertEqual(replay.decisions, [1000, 1059, 1060, 1120])
            self.assertEqual(replay.processed, 5)
            robot.create_passive_flow_driver.assert_called_once()
            replay.close()
            replay.close()
            driver.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
