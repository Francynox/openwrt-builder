from __future__ import annotations

import argparse
import importlib.metadata
import json
import logging
import os
import shlex
import subprocess
import sys
from pathlib import Path

from pydantic import ValidationError
from rich.console import Console
from rich.logging import RichHandler

from openwrt_builder.config import BuildConfig
from openwrt_builder.host import HostBuilder
from openwrt_builder.internal import DEFAULT_MIRROR, BuildError

logger = logging.getLogger(__name__)


def _get_version() -> str:
    try:
        return importlib.metadata.version("openwrt-builder")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def _configure_logging(*, verbose: bool, quiet: bool, console: Console) -> None:
    level = logging.INFO
    if quiet:
        level = logging.WARNING
    elif verbose:
        level = logging.DEBUG

    handler = RichHandler(
        console=console,
        show_path=False,
        rich_tracebacks=verbose,
        markup=False,
    )
    logging.basicConfig(
        level=level,
        format="%(message)s",
        datefmt="[%X]",
        handlers=[handler],
        force=True,
    )


def _format_validation_error(err: ValidationError) -> str:
    lines = ["Configuration validation failed:"]
    for item in err.errors():
        loc = ".".join(str(part) for part in item["loc"]) or "config"
        lines.append(f"  - {loc}: {item['msg']}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    prog = os.path.basename(sys.argv[0])
    if prog == "__main__.py":
        prog = "python -m openwrt_builder"

    parser = argparse.ArgumentParser(prog=prog, description="OpenWrt Builder")
    parser.add_argument("--version", action="version", version=f"%(prog)s {_get_version()}")
    verbosity = parser.add_mutually_exclusive_group()
    verbosity.add_argument("--verbose", "-v", action="store_true", help="Enable debug logging")
    verbosity.add_argument("--quiet", "-q", action="store_true", help="Suppress info messages")
    parser.add_argument(
        "--workspace",
        "-w",
        help="Path to the project workspace root directory (defaults to current working directory)",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    build_cmd = subparsers.add_parser("build")
    build_cmd.add_argument("--config", required=True, help="Path to config YAML file")
    build_cmd.add_argument("--profile", help="Specific profile to build (default: all)")
    build_cmd.add_argument("--dry-run", action="store_true", help="Show execution plan without building")
    build_cmd.add_argument("--parallel", action="store_true", help="Build target profiles in parallel")
    build_cmd.add_argument(
        "--jobs",
        "-j",
        type=int,
        default=None,
        help="Maximum number of profiles to build in parallel (implies parallel when > 1)",
    )
    build_cmd.add_argument(
        "--no-verify", action="store_true", help="Skip SHA256 checksum verification of SDK downloads"
    )
    build_cmd.add_argument(
        "--mirror",
        default=None,
        help=f"OpenWrt HTTPS mirror base URL (overrides config 'mirror'; defaults to {DEFAULT_MIRROR})",
    )
    build_cmd.add_argument(
        "--no-cache",
        action="store_true",
        help="Disable persistent package download cache for this build",
    )

    check_cmd = subparsers.add_parser("check")
    check_cmd.add_argument("--config", required=True, help="Path to config YAML file")

    clean_cmd = subparsers.add_parser("clean")
    clean_cmd.add_argument("--output", action="store_true", help="Remove only firmware output directory (keep cache)")
    clean_cmd.add_argument(
        "--cache",
        action="store_true",
        help="Remove only build cache directory (SDK, packages, extra packages; keep output)",
    )
    clean_cmd.add_argument(
        "--pkg-cache",
        action="store_true",
        help="Remove only persistent package download cache (keep SDK cache and output)",
    )

    schema_cmd = subparsers.add_parser("schema", help="Export JSON Schema for YAML configuration files")
    schema_cmd.add_argument("--output", "-o", help="Write schema to file instead of stdout")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    console = Console()
    _configure_logging(verbose=args.verbose, quiet=args.quiet, console=console)

    if args.command == "schema":
        schema_json = json.dumps(BuildConfig.export_json_schema(), indent=2) + "\n"
        if args.output:
            out_path = Path(args.output)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(schema_json, encoding="utf-8")
            logger.info(f"JSON Schema written to {out_path}")
        else:
            sys.stdout.write(schema_json)
        return 0

    try:
        with HostBuilder(workspace_root=args.workspace, console=console) as builder:
            if args.command == "clean":
                builder.clean(output=args.output, cache=args.cache, pkg_cache=args.pkg_cache)
            elif args.command == "check":
                builder.check(args.config)
            elif args.command == "build":
                builder.build(
                    args.config,
                    args.profile,
                    dry_run=args.dry_run,
                    parallel=args.parallel,
                    verify=not args.no_verify,
                    jobs=args.jobs,
                    mirror=args.mirror,
                    use_cache=not args.no_cache,
                )
    except KeyboardInterrupt:
        logger.warning("Build interrupted by user")
        return 130
    except ValidationError as e:
        logger.error(_format_validation_error(e))
        return 1
    except BuildError as e:
        logger.error(str(e))
        return 1
    except subprocess.TimeoutExpired as e:
        logger.error(f"Host execution timed out during a subprocess task: {e}")
        return 1
    except subprocess.CalledProcessError as e:
        if e.cmd:
            cmd_str = shlex.join(e.cmd) if isinstance(e.cmd, (list, tuple)) else str(e.cmd)
            logger.error(f"Subprocess failure: Command '{cmd_str}' returned non-zero exit status {e.returncode}")
        else:
            logger.error(f"Subprocess failure: command returned non-zero exit status {e.returncode}")
        return 1
    except Exception as e:
        logger.error(f"Error: {e}", exc_info=args.verbose)
        return 1

    return 0
