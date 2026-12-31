"""Local evaluation commands and the shared parser registry."""

import argparse
import json
import sys
from importlib import import_module

from phai_eval.sdk.harness_version import package_version


def add_global_options(parser, *, suppress):
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS if suppress else False,
        help="print machine-readable JSON, including errors",
    )


def command(sub, name, summary, *, options=add_global_options, **kwargs):
    kwargs.setdefault("description", summary)
    parser = sub.add_parser(name, help=summary, **kwargs)
    options(parser, suppress=True)
    return parser


def build_parser(description, version, registrations, *, options=add_global_options):
    root = argparse.ArgumentParser(prog="phai", description=description)
    root.add_argument("--version", action="version", version=f"phai {version}")
    options(root, suppress=False)
    sub = root.add_subparsers(dest="command", required=True, metavar="COMMAND")
    command(sub, "help", "Show this help, or the command list with --json", options=options)
    for register in registrations:
        register(sub)
    root.set_defaults(root_parser=root, command_names=list(sub.choices), handler=dispatch_local)
    return root


def resolve_handler(target):
    module, name = target.split(":")
    return getattr(import_module(module), name)


def run_help(args):
    if args.json:
        names = [name for name in args.command_names if name != "help"]
        print(json.dumps({"schema_version": 1, "commands": names}))
    else:
        args.root_parser.print_help()
    return 0


def add_env_file_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--env-file",
        metavar="PATH",
        help="credential file (default: ~/.config/phai/keys.env; shell values take precedence)",
    )


def add_set_option(parser: argparse.ArgumentParser) -> None:
    """Add repeatable configuration overrides to a command."""
    parser.add_argument(
        "--set",
        action="append",
        default=[],
        metavar="PATH=VALUE",
        help="override a dotted configuration path with a JSON value or plain string",
    )


def evaluation_options(p, name, *, published=False):
    if name in {"run", "self-check"}:
        p.add_argument("--output-dir", help="local run directory (default: run ID under runs)")
        p.add_argument("--concurrency", type=int, help="override local execution.parallel_trials")
    if name == "self-check":
        p.add_argument(
            "address",
            help="published recipe address or local .phai" if published else ".phai to check",
        )
        p.add_argument(
            "--tasks",
            nargs="+",
            help="exact task IDs or @FILE (JSON array or one ID per line)",
        )
        p.add_argument(
            "--mode",
            choices=("reference", "empty", "both"),
            default="both",
            help="answer modes to submit (default: both)",
        )
    else:
        p.add_argument("file", help=".phai to run" if name == "run" else ".phai to check")
    add_set_option(p)
    add_env_file_option(p)
    p.add_argument("--local", action="store_true", help="use local files and execution")


def view_options(p, name, *, local=False):
    p.add_argument("run_id", help="local run directory" if local else "Run ID")
    if name == "results":
        p.add_argument("--output", help="also save the results JSON to this file")


LOCAL_HANDLERS = {
    "init": "phai_eval.cli.local:initialize",
    "validate": "phai_eval.cli.validate:validate",
    "run": "phai_eval.cli.local:execute",
    "self-check": "phai_eval.cli.local:execute",
    "status": "phai_eval.cli.local:read_run",
    "results": "phai_eval.cli.local:read_run",
}


def register_local(sub):
    p = command(sub, "init", "Write a starter .phai and example task")
    p.add_argument("file", nargs="?", default="experiment.phai", help=".phai to create")
    p.add_argument("--kind", choices=["harbor"], default="harbor")
    for name, summary in (
        ("validate", "Check a .phai and local inputs"),
        ("run", "Run a .phai locally"),
        ("self-check", "Check tasks with reference and empty answers"),
    ):
        evaluation_options(command(sub, name, summary), name)
    for name in ("status", "results"):
        view_options(
            command(sub, name, f"Read {name} from a local run directory"), name, local=True
        )


def parser():
    return build_parser(
        "Evaluate Harbor tasks or native packages locally.", package_version(), (register_local,)
    )


def dispatch_local(args, session=None):
    try:
        if args.command == "help":
            return run_help(args)
        return resolve_handler(LOCAL_HANDLERS[args.command])(args)
    except (OSError, ValueError, RuntimeError) as error:
        print(json.dumps({"error": str(error)}) if args.json else f"phai: {error}", file=sys.stderr)
        return 2


def main(argv=None):
    return dispatch_local(parser().parse_args(argv))
