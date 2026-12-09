"""Resolving a continued session id reads the index cache once, not once per lookup."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib"))
from cockpit import config  # noqa: E402

class Canonical(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "index.json")
        patcher = mock.patch.object(config, "CACHE", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        config._alias = (None, {})
        self.addCleanup(setattr, config, "_alias", (None, {}))

    def write(self, alias):
        with open(self.path, "w") as f:
            json.dump({"_alias": alias, "padding": "x" * len(json.dumps(alias))}, f)

    def test_follows_the_chain_to_the_newest_id(self):
        self.write({"a": "b", "b": "c"})
        self.assertEqual(config.canonical("a"), "c")
        self.assertEqual(config.canonical("z"), "z")

    def test_repeated_lookups_parse_the_cache_once(self):
        self.write({"a": "b"})
        with mock.patch.object(config, "load_json", wraps=config.load_json) as load:
            for _ in range(50):
                config.canonical("a")
        self.assertEqual(load.call_count, 1)

    def test_a_rewritten_cache_is_read_again(self):
        self.write({"a": "b"})
        self.assertEqual(config.canonical("a"), "b")
        self.write({"a": "b", "b": "c", "c": "d"})
        os.utime(self.path, ns=(os.stat(self.path).st_atime_ns, os.stat(self.path).st_mtime_ns + 1_000_000))
        self.assertEqual(config.canonical("a"), "d")

    def test_no_cache_file_leaves_the_id_alone(self):
        self.assertEqual(config.canonical("a"), "a")

if __name__ == "__main__":
    unittest.main()
