"""tests/speed.py: speed limits stretch with machine load and niceness, capped so real slowdowns fail."""
import unittest
from unittest import mock

import speed


def at(load, nice, cpus=8):
    return (mock.patch.object(speed.os, "getloadavg", return_value=(load, 0, 0)),
            mock.patch.object(speed.os, "nice", return_value=nice),
            mock.patch.object(speed.os, "cpu_count", return_value=cpus))


class Slack(unittest.TestCase):
    def slack(self, load, nice):
        a, b, c = at(load, nice)
        with a, b, c:
            return speed.slack()

    def test_idle_and_unniced_is_the_plain_limit(self):
        self.assertEqual(self.slack(2.0, 0), 1.0)

    def test_niced_and_loaded_stretch_and_are_capped(self):
        self.assertEqual(self.slack(2.0, 5), 1.5)
        self.assertEqual(self.slack(16.0, 0), 2.0)
        self.assertEqual(self.slack(40.0, 15), speed.MAX_SLACK)

    def test_a_gate_red_from_load_alone_now_passes_and_a_tenfold_slowdown_still_fails(self):
        a, b, c = at(40.0, 5)
        with a, b, c:
            speed.assert_fast(self, 1.14, 1.0)
            with self.assertRaises(AssertionError):
                speed.assert_fast(self, 10.0, 1.0)

    def test_best_of_keeps_the_fastest_run(self):
        ticks = iter([0.0, 5.0, 5.0, 5.2, 6.0, 9.0])
        with mock.patch.object(speed.time, "perf_counter", side_effect=lambda: next(ticks)):
            self.assertAlmostEqual(speed.best_of(lambda: None), 0.2)


if __name__ == "__main__":
    unittest.main()
