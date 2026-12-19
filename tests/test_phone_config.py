"""Phone pairing policy checks without a network or actual credentials."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridge"))
from start_xiaohe_phone import config

FIXTURE = {"XIAOHE_PHONE_BIND": "192.168.0.1", "XIAOHE_PHONE_DEVICE": "192.168.0.2", "XIAOHE_PHONE_TOKEN": "0"*64}


class PhonePairing(unittest.TestCase):
    def test_one_private_peer_with_separate_port(self):
        bind, peer, port, _ = config(FIXTURE)
        self.assertEqual((bind,peer,port),("192.168.0.1","192.168.0.2",18879))

    def test_reject_range_public_ip_and_legacy_secrets(self):
        for override in ({"XIAOHE_PHONE_BIND":"0.0.0.0"}, {"XIAOHE_PHONE_DEVICE":"8.8.8.8"},
                         {"XIAOHE_PHONE_DEVICE":"192.168.0.0/24"}, {"XIAOHE_PHONE_DEVICE":"192.168.0.1"},
                         {"LX04_TOKEN":"0"*64}, {"XIAOHE_PHONE_PORT":"18878"}, {"XIAOHE_PHONE_TOKEN":"bad"}):
            with self.subTest(override=override), self.assertRaises(ValueError):
                config(FIXTURE | override)


if __name__ == "__main__":
    unittest.main()
