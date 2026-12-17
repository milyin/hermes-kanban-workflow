"""Argument parsers shared by the workflow launcher and its commands."""

import argparse
import os
from pathlib import Path

from profile_names import profile_name


AGENTS = ("codex", "copilot")
APPROVE = "--approve-command"
INSTALL_MODES = {
    "init": "Initialize or reinstall an isolated Hermes Kanban deployment.",
    "update": "Run the installed deployment's enabled maintenance.",
    "check": "Check the installed runtime, project binding, and board.",
    "uninstall": "Remove managed launchers and disable dispatch while retaining deployment data.",
}


def add_upgrade_options(parser):
    parser.add_argument(APPROVE, metavar="COMMAND",
                        help="authorize one exact declared command for this deployment")


def install_parser(mode=None):
    prog = f"./workflow install {mode}" if mode else "./workflow install"
    description = INSTALL_MODES.get(mode, "Configure an isolated Hermes Kanban deployment.")
    parser = argparse.ArgumentParser(prog=prog, description=description, allow_abbrev=False)
    if mode is None:
        parser.add_argument("mode", choices=INSTALL_MODES, nargs="?", default="init",
                            help="initialize or reinstall (default), run maintenance, check readiness, or uninstall")
    if mode in (None, "init"):
        parser.add_argument("--workflow-repo", help="GitHub project workflow repository, or empty for local Git")
        parser.add_argument("--workflow-branch", help="project workflow starting branch (default: main)")
        parser.add_argument("--enable-field-service-upstream", action="store_true", default=None,
                            help="enable publication of shareable workflow edits")
        parser.add_argument("--enable-field-service-downstream", action="store_true", default=None,
                            help="enable installation of upstream workflow updates")
        parser.add_argument("--copilot-worker", type=profile_name, action="append", default=[],
                            help="enable Copilot with its default model for this named profile (repeatable)")
        parser.add_argument("--worker-model", action="append", nargs=2, metavar=("PROFILE", "MODEL"), default=[],
                            help="set a named worker model (empty inherits)")
        parser.add_argument("--worker-effort", action="append", nargs=2, metavar=("PROFILE", "EFFORT"), default=[],
                            help="set a named worker effort or Fusion tier (empty clears)")
        parser.add_argument("--non-interactive", action="store_true", help="use defaults for new settings")
    if mode in (None, "init", "update"):
        parser.add_argument("--verbose", action="store_true", default=os.environ.get("HERMES_INSTALL_VERBOSE") == "1",
                            help="show sanitized transfer and installation diagnostics")
    if mode in (None, "update"):
        add_upgrade_options(parser)
    return parser


def parse_install_args(parser, argv):
    if len(argv) == 2 and argv[0] in INSTALL_MODES and argv[1] in ("-h", "--help"):
        install_parser(argv[0]).parse_args(argv[1:])
    return parser.parse_args(argv)


def setup_parser():
    parser = argparse.ArgumentParser(prog="./workflow setup", allow_abbrev=False,
                                     description="Configure named workers, project cron, and the gateway service.")
    parser.add_argument("--deployment-root", type=Path, default=Path.cwd(), help=argparse.SUPPRESS)
    actions = parser.add_subparsers(dest="action", required=True)
    worker = actions.add_parser("worker", help="show or change a profile's named worker")
    worker.add_argument("profile", type=profile_name, help="Hermes profile whose worker preset to configure")
    worker.add_argument("--agent", choices=AGENTS, help="CLI that runs card work for this profile")
    worker.add_argument("--check", action="store_true", help="preflight the selected Copilot worker without saving")
    modes = worker.add_mutually_exclusive_group()
    modes.add_argument("--host-mode", dest="host_mode", action="store_true", default=None,
                       help="opt this Copilot worker into host-user execution")
    modes.add_argument("--sandboxed", dest="host_mode", action="store_false",
                       help="require the native Copilot sandbox for this worker")
    models = worker.add_mutually_exclusive_group()
    models.add_argument("--model", help="set the worker model override")
    models.add_argument("--default-model", action="store_true", help="clear the worker model override")
    models.add_argument("--choose", action="store_true", help="choose the model and effort interactively")
    efforts = worker.add_mutually_exclusive_group()
    efforts.add_argument("--effort", help="request a reasoning level or a Fusion routing tier")
    efforts.add_argument("--default-effort", action="store_true", help="clear the worker effort override")
    cron = actions.add_parser("cron", help="show or edit the project cron YAML")
    cron.add_argument("operation", choices=("show", "edit"), help="print or edit the effective project schedule")
    service = actions.add_parser("service", help="control the project gateway and check native cron readiness")
    service.add_argument("operation", choices=("enable", "disable", "restart", "status", "run"),
                         help="manage the project gateway service or run it in the foreground")
    return parser


def update_parser(default_root=None):
    parser = argparse.ArgumentParser(prog="./workflow update",
                                     description="Run enabled workflow maintenance.", allow_abbrev=False)
    parser.add_argument("--deployment-root", "--root", default=default_root, type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--reconcile-from", type=Path, metavar="CHECKOUT",
                        help="verify and install the committed tree from a separate reconciliation checkout")
    add_upgrade_options(parser)
    return parser
