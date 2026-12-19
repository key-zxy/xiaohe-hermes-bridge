"""Test Hermes native package loading without an installed gateway or credentials."""
import argparse
import contextlib
import importlib.util
import io
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class FakeContext:
    def __init__(self):
        self.commands = []

    def register_cli_command(self, *, name, help, setup_fn, handler_fn):
        self.commands.append((name, help, setup_fn, handler_fn))

    # No tool/hook/background API: accidental non-CLI registration fails the test.


def load_hermes_plugin(name="hermes_plugins.xiaohe_hermes_bridge_test"):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def install_fake_entry(plugin, main):
    package_name = plugin.__package__ + ".bridge"
    parent = types.ModuleType(package_name)
    parent.__path__ = []
    sys.modules[package_name] = parent
    entry = types.ModuleType(package_name + ".entry")
    entry.main = main
    sys.modules[entry.__name__] = entry


def native_parser(plugin):
    ctx = FakeContext()
    plugin.register(ctx)
    if len(ctx.commands) != 1:
        raise AssertionError("The bridge must register exactly one native CLI command")
    name, help_text, setup, invoke = ctx.commands[0]
    parser = argparse.ArgumentParser(prog="hermes")
    command = parser.add_subparsers(dest="hermes_action", required=True).add_parser(name, help=help_text)
    setup(command)
    command.set_defaults(func=invoke)  # Hermes attaches handler_fn to the parser.
    return parser


class PluginTest(unittest.TestCase):
    def setUp(self):
        self.original_modules = set(sys.modules)
        self.addCleanup(self.clear_plugin_modules)

    def clear_plugin_modules(self):
        for name in set(sys.modules) - self.original_modules:
            if name.startswith("hermes_plugins.xiaohe_hermes_bridge_test"):
                del sys.modules[name]

    def test_manifest_matches_repo(self):
        manifest = (ROOT / "plugin.yaml").read_text(encoding="utf-8")
        self.assertIn("name: xiaohe-hermes-bridge", manifest)
        self.assertIn("provides_tools: []", manifest)
        self.assertIn("provides_hooks: []", manifest)
        self.assertNotIn("requires_env:", manifest)

    def test_discovery_setup_and_help_are_inert(self):
        with (
            patch("socket.socket", side_effect=AssertionError("discovery opened a socket")),
            patch("subprocess.Popen", side_effect=AssertionError("discovery spawned a process")),
            patch("os.system", side_effect=AssertionError("discovery invoked a shell")),
            patch("threading.Thread.start", side_effect=AssertionError("discovery started a thread")),
        ):
            plugin = load_hermes_plugin()
            parser = native_parser(plugin)
            for args in (
                ["xiaohe-bridge", "--help"],
                ["xiaohe-bridge", "run", "--help"],
                ["xiaohe-bridge", "doctor", "--help"],
                ["xiaohe-bridge", "mcp", "--help"],
            ):
                with self.subTest(args=args), contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaises(SystemExit) as result:
                        parser.parse_args(args)
                    self.assertEqual(result.exception.code, 0)
            self.assertNotIn(plugin.__package__ + ".bridge", sys.modules)
            self.assertNotIn(plugin.__package__ + ".bridge.entry", sys.modules)

    def test_explicit_cli_dispatch_and_stdout(self):
        plugin = load_hermes_plugin()
        parser = native_parser(plugin)
        args_seen = []
        path = "test data/a; literally a file.json"
        install_fake_entry(plugin, args_seen.append)
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            for subcommand in ("run", "doctor", "mcp"):
                ns = parser.parse_args(["xiaohe-bridge", subcommand, "--config", path])
                ns.func(ns)
            ns = parser.parse_args(["xiaohe-bridge", "doctor", "--config", path, "--check-credentials"])
            ns.func(ns)
            ns = parser.parse_args(["xiaohe-bridge", "doctor", "--config=-scratch.json"])
            ns.func(ns)
        self.assertEqual(args_seen, [
            ["run", "--config", path],
            ["doctor", "--config", path],
            ["mcp", "--config", path],
            ["doctor", "--config", path, "--check-credentials"],
            ["doctor", "--config=-scratch.json"],
        ])
        self.assertEqual(stdout.getvalue(), "", "MCP stdio cannot contain startup banners")

    def test_paths_are_explicit_and_flags_scoped(self):
        parser = native_parser(load_hermes_plugin())
        for args in (
            ["xiaohe-bridge"],
            ["xiaohe-bridge", "run"],
            ["xiaohe-bridge", "doctor"],
            ["xiaohe-bridge", "mcp"],
            ["xiaohe-bridge", "run", "--conf=cfg.json"],
            ["xiaohe-bridge", "run", "--config=cfg.json", "--check-credentials"],
        ):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as result:
                    parser.parse_args(args)
                self.assertEqual(result.exception.code, 2)

    def test_profiles_do_not_share_bridge_entry_module(self):
        # New Hermes loaders use different qualified package roots for separate profiles.
        seen = []
        for suffix in ("__home_one", "__home_two"):
            plugin = load_hermes_plugin("hermes_plugins.xiaohe_hermes_bridge_test" + suffix)
            install_fake_entry(plugin, lambda argv, tag=suffix: seen.append((tag, argv)))
            args = native_parser(plugin).parse_args(["xiaohe-bridge", "doctor", "--config", suffix + ".json"])
            args.func(args)
        self.assertEqual(seen, [
            ("__home_one", ["doctor", "--config", "__home_one.json"]),
            ("__home_two", ["doctor", "--config", "__home_two.json"]),
        ])

    def test_nonzero_entry_status_is_shell_status(self):
        plugin = load_hermes_plugin()
        install_fake_entry(plugin, lambda argv: 4)
        args = native_parser(plugin).parse_args(["xiaohe-bridge", "doctor", "--config", "bad.json"])
        with self.assertRaises(SystemExit) as result:
            args.func(args)
        self.assertEqual(result.exception.code, 4)


if __name__ == "__main__":
    unittest.main()
