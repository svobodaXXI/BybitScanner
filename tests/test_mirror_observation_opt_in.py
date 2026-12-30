import unittest
from unittest.mock import patch

from mirror_scanner import ENV_FLAG, mirror_observation_enabled


class MirrorObservationOptInTests(unittest.TestCase):
    def test_only_explicit_one_enables_observation(self):
        for env, expected in (({}, False), ({ENV_FLAG: '0'}, False),
                              ({ENV_FLAG: '1'}, True), ({ENV_FLAG: ''}, False),
                              ({ENV_FLAG: 'invalid'}, False)):
            with self.subTest(env=env):
                self.assertEqual(mirror_observation_enabled(env), expected)
                with patch.dict('os.environ', env, clear=True):
                    self.assertEqual(mirror_observation_enabled(), expected)
