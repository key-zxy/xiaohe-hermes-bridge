"""Hermes plugin registration only. Importing or registering never starts the bridge."""

_COMMAND = "xiaohe-bridge"


def _invoke_cli(args):
    # Hermes loads a directory plugin as hermes_plugins.<slug>, not on sys.path.
    # Import here so discovery, gateway boot and all help commands remain inert.
    from .bridge.entry import main

    config = args.xiaohe_bridge_config
    # Preserve spaces and unusual filenames without treating the path as more CLI options.
    argv = [args.xiaohe_bridge_action, "--config", config]
    if config.startswith("-"):
        argv = [args.xiaohe_bridge_action, "--config=" + config]
    if getattr(args, "xiaohe_bridge_check_credentials", False):
        argv.append("--check-credentials")
    status = main(argv)
    if status:
        raise SystemExit(status)


def _setup_cli(parser):
    commands = parser.add_subparsers(dest="xiaohe_bridge_action", required=True)
    for name, help_text in (
        ("run", "Start the configured voice bridge in the foreground"),
        ("doctor", "Check the bridge configuration without starting it"),
        ("mcp", "Serve paired device controls over MCP stdio"),
    ):
        command = commands.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
        command.add_argument(
            "--config", required=True, dest="xiaohe_bridge_config", metavar="PATH",
            help="Path to this bridge instance's configuration file",
        )
        if name == "doctor":
            command.add_argument(
                "--check-credentials", dest="xiaohe_bridge_check_credentials", action="store_true",
                help="Also verify local credential presence and format; no network request",
            )
    parser.set_defaults(func=_invoke_cli)


def register(ctx):
    ctx.register_cli_command(
        name=_COMMAND,
        help="Run, check or expose the Xiaohe bridge on demand",
        setup_fn=_setup_cli,
        handler_fn=_invoke_cli,
    )
