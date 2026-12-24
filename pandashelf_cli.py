#!/usr/bin/env python3
"""Master CLI entry point for pandashelf pipeline, ledger, and maintenance tools."""

import argparse
import os
import re
import sys
from typing import Any

from modules.config import find_config_path, load_config, resolve_libraries, resolve_paths

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[1;32m"
YELLOW = "\033[1;33m"
BLUE = "\033[1;34m"
MAGENTA = "\033[35m"
CYAN = "\033[1;36m"

USE_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")

_CORE_CONFIG_SECTIONS = frozenset(
    {
        "paths",
        "providers",
        "filters",
        "discover",
        "queue",
        "download",
        "package",
        "validation",
        "server",
        "client",
        "ui",
        "viewer",
        "keys",
    }
)


def _c(text: str, color: str) -> str:
    return f"{color}{text}{RESET}" if USE_COLOR else text


class ColorHelpFormatter(argparse.RawTextHelpFormatter):
    """Wide-aligned help formatter with post-layout ANSI syntax highlighting."""

    def __init__(self, prog: str) -> None:
        super().__init__(prog, max_help_position=48, width=120)

    def format_help(self) -> str:
        raw = super().format_help()
        if not USE_COLOR:
            return raw

        raw = raw.replace(
            "=== pandashelf CLI Toolsuite ===",
            _c("=== pandashelf CLI Toolsuite ===", CYAN),
        )
        raw = re.sub(
            r"^(usage:|options:|Available Commands:)",
            lambda m: _c(m.group(1), YELLOW),
            raw,
            flags=re.MULTILINE,
        )
        raw = re.sub(
            r"^(\s{4})([a-z0-9-]+)(\s{2,})",
            lambda m: f"{m.group(1)}{_c(m.group(2), GREEN)}{m.group(3)}",
            raw,
            flags=re.MULTILINE,
        )

        def _color_flag_line(match: re.Match[str]) -> str:
            indent, flags_part, gap = match.groups()
            colored = re.sub(
                r"(?:^|(?<=[\s,]))(--?[a-zA-Z0-9_-]+)",
                lambda fm: _c(fm.group(1), CYAN),
                flags_part,
            )
            colored = re.sub(
                r"(\{[a-z0-9_,-]+\}|\b[A-Z][A-Z0-9_]*\b)",
                lambda mm: _c(mm.group(1), MAGENTA),
                colored,
            )
            return f"{indent}{colored}{gap}"

        raw = re.sub(
            r"^(\s{2})(-[^\n]+?)(\s{2,}|\n)",
            _color_flag_line,
            raw,
            flags=re.MULTILINE,
        )
        return re.sub(
            r"(\(Defaults?[^)]+\))",
            lambda m: _c(m.group(1), YELLOW),
            raw,
        )


def _add_status_parser(subparsers) -> None:
    subparsers.add_parser(
        "status",
        help="Print a read-only health dashboard for databases, ledger, and pipeline queues",
        formatter_class=ColorHelpFormatter,
    )


def _add_ledger_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "ledger",
        help="Manage the immutable acquisition ledger (seed, verify, stats)",
        formatter_class=ColorHelpFormatter,
    )
    p.add_argument(
        "action",
        choices=["seed", "verify", "stats"],
        help="Action to perform on state/ledger.sqlite",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="With seed, re-inspect items already recorded in ledger.sqlite",
    )
    p.add_argument(
        "--no-fingerprint",
        action="store_true",
        help="With seed, skip computing new fingerprints (still reuses cached fingerprints from local_library.sqlite)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="With seed, report what would be recorded without writing ledger.sqlite",
    )


def _add_scan_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "scan",
        help="Headlessly scan configured libraries into local_library.sqlite and build series groups",
        formatter_class=ColorHelpFormatter,
    )
    p.add_argument(
        "--library",
        action="append",
        default=[],
        help="Limit scan to specific library slug(s) (repeatable; Default: all enabled)",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="Re-inspect and re-enrich all items regardless of mtime",
    )


def _add_user_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "user",
        help="Manage optional server user accounts and OPDS/API tokens",
        formatter_class=ColorHelpFormatter,
    )
    usub = p.add_subparsers(dest="user_action", required=True)

    p_list = usub.add_parser("list", help="List server users")
    p_list.add_argument("--show-tokens", action="store_true", help="Print full OPDS/API tokens")

    p_create = usub.add_parser("create", help="Create a new user account")
    p_create.add_argument("username", help="Username to create")
    p_create.add_argument(
        "--role", choices=("admin", "user"), default="admin", help="Account role (Default: admin)"
    )
    p_create.add_argument("--password", default=None, help="Password (omit to prompt securely)")

    p_pw = usub.add_parser("passwd", help="Reset a user's password and revoke sessions")
    p_pw.add_argument("username", help="Username to update")
    p_pw.add_argument("--password", default=None, help="New password (omit to prompt securely)")

    p_rot = usub.add_parser("rotate-token", help="Generate a new OPDS/API token for a user")
    p_rot.add_argument("username", help="Username to update")

    p_en = usub.add_parser("enable", help="Enable a disabled user")
    p_en.add_argument("username", help="Username to enable")

    p_dis = usub.add_parser("disable", help="Disable a user and revoke active sessions")
    p_dis.add_argument("username", help="Username to disable")


def _add_enrich_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "enrich",
        help="Opt-in metadata search & batch enrichment (RanobeDB, AniList, MangaDex, OpenLibrary, Google Books)",
        formatter_class=ColorHelpFormatter,
    )
    p.add_argument(
        "--library",
        required=True,
        help="Target library slug (must have external_providers configured in pandashelf.toml)",
    )
    p.add_argument(
        "--target",
        choices=("series", "items"),
        default="series",
        help="Enrich series records or individual items (Default: series)",
    )
    p.add_argument("--id", type=int, default=None, help="Enrich only a specific series/item ID")
    p.add_argument("--search", default="", help="Run an ad-hoc search query without writing to DB")
    p.add_argument("--isbn", default="", help="Optional ISBN for ad-hoc --search queries")
    p.add_argument(
        "--provider",
        action="append",
        default=[],
        help="Restrict to specific provider(s) allowed on this library (repeatable)",
    )
    p.add_argument(
        "--min-score",
        type=float,
        default=0.72,
        help="Minimum title similarity score (0.0-1.0) required for batch apply (Default: 0.72)",
    )
    p.add_argument("--limit", type=int, default=25, help="Max records to process (Default: 25)")
    p.add_argument("--max-results", type=int, default=6, help="Results per provider for --search")
    p.add_argument("--dry-run", action="store_true", help="Preview matches without writing to DB")
    p.add_argument("--force", action="store_true", help="Re-match already enriched/locked records")
    p.add_argument("--no-lock", action="store_true", help="Do not lock applied metadata fields")
    p.add_argument("--refresh", action="store_true", help="Bypass SQLite metadata cache")


def _add_pregen_thumbs_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "pregen-thumbs",
        help="Headlessly pre-generate missing cover thumbnails into .thumb_cache/",
        formatter_class=ColorHelpFormatter,
    )
    p.add_argument("--force", action="store_true", help="Regenerate existing cached thumbnails too")
    p.add_argument(
        "--workers",
        type=int,
        default=min(8, max(2, os.cpu_count() or 4)),
        help="Worker processes for thumbnail generation (Default: min(8, cpu_count))",
    )


def _add_torrents_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "torrents",
        help="Index local .torrent pools, deduplicate identical hashes, or fetch missing .torrents",
        formatter_class=ColorHelpFormatter,
    )
    p.add_argument("action", choices=["index", "dedup", "fetch"], help="Action to perform")
    p.add_argument("--workers", type=int, default=4, help="Parallel parser workers (Default: 4)")
    p.add_argument(
        "--execute",
        action="store_true",
        help="With dedup, actually delete duplicate files (Default: dry-run)",
    )
    p.add_argument(
        "--remove-invalid",
        action="store_true",
        help="With dedup --execute, also remove corrupt/unparseable .torrent files",
    )
    p.add_argument(
        "--method",
        choices=["http", "magnet"],
        default="http",
        help="With fetch, download via HTTP tracker URL or aria2c magnet metadata (Default: http)",
    )
    p.add_argument(
        "--tracker", default="ehtracker.org", help="Tracker domain (Default: ehtracker.org)"
    )
    p.add_argument(
        "--dest",
        default=None,
        help="Destination dir for fetch (Defaults to first torrent_dirs entry)",
    )
    p.add_argument(
        "--all-torrents",
        action="store_true",
        help="With fetch, ignore [filters] and fetch all missing",
    )
    p.add_argument(
        "--limit", type=int, default=0, help="Max torrents to fetch (Default: 0 = unlimited)"
    )
    p.add_argument(
        "--delay",
        type=float,
        default=0.5,
        help="Delay in seconds between HTTP fetches (Default: 0.5)",
    )
    p.add_argument(
        "--dry-run", action="store_true", help="With fetch, print count without downloading"
    )


def _add_queue_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "queue",
        help="Build ledger-aware download queue (including inline collisions) in state/pipeline.sqlite",
        formatter_class=ColorHelpFormatter,
    )
    p.add_argument(
        "--workers", type=int, default=4, help="Parallel .torrent parser workers (Default: 4)"
    )
    p.add_argument(
        "--no-reindex", action="store_true", help="Skip scanning torrent_dirs before building queue"
    )
    p.add_argument(
        "--resume-all",
        action="store_true",
        help="Keep all active .aria2 partials in queue even if filtered out by [filters]",
    )
    p.add_argument(
        "--skip-exact-size-dupes",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Skip collisions matching exact filename + byte size of an owned/queued item",
    )
    p.add_argument(
        "--reset",
        action="store_true",
        help="Clear previously stalled/downloading rows before writing fresh queue",
    )
    p.add_argument(
        "--dry-run", action="store_true", help="Print queue summary without writing pipeline.sqlite"
    )


def _add_download_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "download",
        help="Run managed local aria2c JSON-RPC downloader with live verification and promotion",
        formatter_class=ColorHelpFormatter,
    )
    p.add_argument("--max-concurrent", type=int, default=0, help="Override download.max_concurrent")
    p.add_argument("--rpc-port", type=int, default=0, help="Override download.rpc_port")
    p.add_argument(
        "--limit", type=int, default=0, help="Stop after queuing N items (Default: 0 = unlimited)"
    )
    p.add_argument(
        "--retry-stalled", action="store_true", help="Also retry previously stalled queue items"
    )


def _add_promote_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "promote",
        help="Verify finished downloads in Downloads/, move to Completed/ or Downloads_Mismatch/, and log to ledger",
        formatter_class=ColorHelpFormatter,
    )
    p.add_argument(
        "--no-fingerprint", action="store_true", help="Skip computing fingerprints during promote"
    )
    p.add_argument("--verbose", action="store_true", help="Print every promoted item")
    p.add_argument("--dry-run", action="store_true", help="Preview promotions without moving files")


def _add_cleanup_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "cleanup",
        help="Purge stale .aria2 partial downloads across Downloads/ and _collisions/ (dry-run by default)",
        formatter_class=ColorHelpFormatter,
    )
    p.add_argument(
        "--stalled-only",
        action="store_true",
        help="Only purge partials marked stalled in pipeline.sqlite",
    )
    p.add_argument(
        "--retire",
        action="store_true",
        help="Mark purged queue rows as 'skipped' instead of resetting to 'pending'",
    )
    p.add_argument(
        "--execute", action="store_true", help="Actually delete partials (Default: dry-run)"
    )


def _add_check_alive_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "check-alive",
        help="Resumably check no-torrent galleries via EH batch API and insert newly found torrents",
        formatter_class=ColorHelpFormatter,
    )
    p.add_argument(
        "--all-galleries",
        action="store_true",
        help="Check all no-torrent galleries regardless of [filters]",
    )
    p.add_argument("--recheck", action="store_true", help="Ignore prior checkpoints in api_checks")
    p.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Max galleries to check this run (Default: 0 = unlimited)",
    )
    p.add_argument(
        "--delay",
        type=float,
        default=1.5,
        help="Seconds between 25-gallery API batches (Default: 1.5)",
    )
    p.add_argument(
        "--export-alive",
        action="store_true",
        help="Export alive_no_torrent URLs to logs/alive_to_scrape.txt",
    )
    p.add_argument(
        "--dry-run", action="store_true", help="Count unchecked galleries without calling API"
    )


def _add_discover_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "discover",
        help="Resumably discover newer E-Hentai / ExHentai galleries into a separate mergeable DB",
        formatter_class=ColorHelpFormatter,
    )
    p.add_argument(
        "--query",
        action="append",
        default=[],
        help="Search query string (repeatable; Defaults to [discover].queries, or auto-derived from [filters])",
    )
    p.add_argument(
        "--from-filters",
        action="store_true",
        help="Auto-build queries from [filters] (and per-category overrides), ignoring [discover].queries",
    )
    p.add_argument(
        "--site",
        choices=["e-hentai", "exhentai"],
        default=None,
        help="Target site (Overrides [discover].site; Default: e-hentai)",
    )
    p.add_argument(
        "--out",
        default=None,
        help="Discovery SQLite DB path (Defaults to paths.discover_db)",
    )
    p.add_argument(
        "--max-pages",
        type=int,
        default=None,
        help="Max search pages per query this run (0 = unlimited; Default: 25)",
    )
    p.add_argument(
        "--delay",
        type=float,
        default=None,
        help="Base seconds between search pages (+ random jitter; Default: 5.0)",
    )
    p.add_argument(
        "--api-delay",
        type=float,
        default=None,
        help="Seconds between 25-gallery gdata API batches (Default: 2.0)",
    )
    p.add_argument(
        "--stop-after-known",
        type=int,
        default=None,
        help="Stop query after N consecutive GIDs already in eh_database.sqlite (0 = disabled; Default: 25)",
    )
    p.add_argument(
        "--until-gid",
        type=int,
        default=None,
        help="Hard lower-bound GID floor to stop backfill at (Default: 0 = disabled)",
    )
    p.add_argument(
        "--f-cats",
        type=int,
        default=None,
        help="Explicit E-Hentai f_cats exclusion bitmask (Overrides [filters].include_categories)",
    )
    p.add_argument(
        "--all-categories",
        action="store_true",
        help="Disable automatic f_cats bitmask derived from [filters].include_categories",
    )
    p.add_argument(
        "--only-torrents",
        action="store_true",
        help="Pass f_sto=on to only discover galleries that have torrents",
    )
    p.add_argument(
        "--from-top",
        action="store_true",
        help="Check newest uploads down to high-water mark without disturbing saved backfill cursor",
    )
    p.add_argument(
        "--ignore-known",
        action="store_true",
        help="Keep paging even across GIDs already in eh_database.sqlite (still honors --max-pages)",
    )
    p.add_argument(
        "--reset-cursor",
        action="store_true",
        help="Reset saved backfill cursor for the selected query(s)",
    )
    p.add_argument(
        "--no-gdata",
        action="store_true",
        help="Only collect (gid, token) candidates from search HTML; skip gdata API enrichment",
    )
    p.add_argument(
        "--gdata-only",
        action="store_true",
        help="Only run gdata API enrichment on already-collected candidates (no HTML search requests)",
    )
    p.add_argument(
        "--status",
        action="store_true",
        help="Show saved query cursors and discovery DB totals without making network requests",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Print resolved search URLs without making network requests",
    )


def _add_db_merge_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "db-merge",
        help="Merge external SQLite databases and/or MySQL .sql dumps into eh_database.sqlite",
        formatter_class=ColorHelpFormatter,
    )
    p.add_argument("--out", default=None, help="Output SQLite path (Defaults to paths.eh_db)")
    p.add_argument(
        "--base-db", default=None, help="Optional base SQLite file to copy before merging"
    )
    p.add_argument(
        "--sqlite", action="append", default=[], help="SQLite source file to merge (repeatable)"
    )
    p.add_argument(
        "--sql",
        action="append",
        default=[],
        help="MySQL .sql dump file to stream-merge (repeatable)",
    )
    p.add_argument(
        "--strip-personal",
        action="store_true",
        help="Drop gallery_personal table so the output DB is sanitized for sharing",
    )


def _add_package_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "package",
        help="Per-file atomic ComicInfo.xml + .cbz packager for Kavita compatibility",
        formatter_class=ColorHelpFormatter,
    )
    p.add_argument(
        "--only-types",
        default="",
        help="Comma-separated kinds to process: zip,archive,dir_flat,dir_multi (Default: all)",
    )
    p.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Max items to package this run (Default: 0 = unlimited)",
    )
    p.add_argument(
        "--force", action="store_true", help="Re-embed ComicInfo.xml even if already packaged"
    )
    p.add_argument(
        "--no-verify-crc", action="store_true", help="Skip full CRC testzip() verification"
    )
    p.add_argument(
        "--verbose", action="store_true", help="Print output path and size for each packaged item"
    )
    p.add_argument(
        "--dry-run", action="store_true", help="Preview items to package without modifying files"
    )


def _add_export_manifest_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "export-manifest",
        help="Export local_library.sqlite to portable files.sqlite, files.jsonl, or files.jsonl.gz",
        formatter_class=ColorHelpFormatter,
    )
    p.add_argument(
        "--format",
        choices=["sqlite", "jsonl", "jsonl.gz"],
        default="sqlite",
        help="Output manifest format (Default: sqlite)",
    )
    p.add_argument(
        "-o",
        "--out",
        default=None,
        help="Output file path (Defaults to config files_db / files_jsonl)",
    )
    p.add_argument(
        "--fresh", action="store_true", help="With sqlite format, recreate output DB from scratch"
    )


def _apply_toml_defaults(subparsers, config_data: dict[str, Any]) -> None:
    """Applies custom [defaults] and non-core per-command TOML tables without clobbering core sentinels."""
    global_defaults = config_data.get("defaults", {})
    if not isinstance(global_defaults, dict):
        global_defaults = {}

    for cmd_name, subparser in subparsers.choices.items():
        merged: dict[str, Any] = {}
        sections: list[Any] = [global_defaults]
        for key in (cmd_name, cmd_name.replace("-", "_")):
            if key not in _CORE_CONFIG_SECTIONS:
                sections.append(config_data.get(key, {}))
        for section in sections:
            if isinstance(section, dict):
                for k, v in section.items():
                    if not isinstance(v, dict):
                        merged[k.strip().replace("-", "_")] = v
        if not merged:
            continue
        for action in subparser._actions:
            if action.dest == "help" or action.dest not in merged:
                continue
            val = merged[action.dest]
            action.default = val
            if action.required and val not in (None, ""):
                action.required = False


def _generate_completion_script(shell: str, subparsers) -> str:
    commands = sorted(subparsers.choices.keys())
    cmd_str = " ".join(commands)
    branches = []
    for cmd_name, subparser in subparsers.choices.items():
        flags = sorted({opt for act in subparser._actions for opt in act.option_strings})
        branches.append(f'\t\t{cmd_name}) opts="{" ".join(flags)}" ;;')
    cases = "\n".join(branches)

    if shell == "zsh":
        return (
            "#compdef pandashelf_cli.py ./pandashelf_cli.py\n"
            "_pandashelf_cli() {\n"
            '\tlocal cur="${words[CURRENT]}"\n'
            "\tif (( CURRENT == 2 )); then\n"
            f"\t\tcompadd -- {cmd_str} --help --help-all --config --base --log-dir --completion\n"
            "\t\treturn\n"
            "\tfi\n"
            '\tlocal opts=""\n'
            '\tcase "${words[2]}" in\n'
            f"{cases}\n"
            "\tesac\n"
            '\tif [[ "$cur" == -* ]]; then compadd -- ${(z)opts}; else _files; fi\n'
            "}\n"
            "compdef _pandashelf_cli pandashelf_cli.py ./pandashelf_cli.py\n"
        )
    return (
        "_pandashelf_cli_complete() {\n"
        "\tlocal cur cmd opts\n"
        '\tcur="${COMP_WORDS[COMP_CWORD]}"\n'
        '\tcmd="${COMP_WORDS[1]}"\n'
        "\tif [[ ${COMP_CWORD} -eq 1 ]]; then\n"
        f'\t\tCOMPREPLY=( $(compgen -W "{cmd_str} --help --help-all --config --base --log-dir --completion" -- "${{cur}}") )\n'
        "\t\treturn 0\n"
        "\tfi\n"
        '\tcase "${cmd}" in\n'
        f"{cases}\n"
        "\tesac\n"
        '\tif [[ "${cur}" == -* ]]; then\n'
        '\t\tCOMPREPLY=( $(compgen -W "${opts}" -- "${cur}") )\n'
        "\telse\n"
        '\t\tCOMPREPLY=( $(compgen -f -- "${cur}") )\n'
        "\tfi\n"
        "}\n"
        "complete -o default -F _pandashelf_cli_complete pandashelf_cli.py ./pandashelf_cli.py\n"
    )


def _extract_explicit_config(argv: list[str]) -> str | None:
    for idx, tok in enumerate(argv):
        if tok in ("-c", "--config") and idx + 1 < len(argv):
            return argv[idx + 1]
        if tok.startswith(("--config=", "-c=")):
            return tok.split("=", 1)[1]
    return None


def setup_parser():
    parser = argparse.ArgumentParser(
        description="=== pandashelf CLI Toolsuite ===\nAcquisition, ledger, packaging, and maintenance tools.",
        formatter_class=ColorHelpFormatter,
    )
    parser.add_argument(
        "--help-all", action="store_true", help="Show full help for all commands and exit"
    )
    parser.add_argument(
        "-c",
        "--config",
        default=None,
        help="Path to TOML or JSON config file (Defaults to auto-discovered pandashelf.toml)",
    )
    parser.add_argument(
        "--base",
        default=None,
        help="Override paths.base_dir from config for this session",
    )
    parser.add_argument(
        "--log-dir",
        default=None,
        help="Override paths.logs_dir for report/log outputs",
    )
    parser.add_argument(
        "--completion",
        choices=["bash", "zsh"],
        help="Print shell tab-completion script for bash or zsh and exit",
    )

    subparsers = parser.add_subparsers(dest="command", title="Available Commands", metavar="")
    _add_status_parser(subparsers)
    _add_ledger_parser(subparsers)
    _add_torrents_parser(subparsers)
    _add_queue_parser(subparsers)
    _add_download_parser(subparsers)
    _add_promote_parser(subparsers)
    _add_cleanup_parser(subparsers)
    _add_check_alive_parser(subparsers)
    _add_discover_parser(subparsers)
    _add_db_merge_parser(subparsers)
    _add_package_parser(subparsers)
    _add_export_manifest_parser(subparsers)
    _add_scan_parser(subparsers)
    _add_user_parser(subparsers)
    _add_enrich_parser(subparsers)
    _add_pregen_thumbs_parser(subparsers)

    cfg_path = find_config_path(_extract_explicit_config(sys.argv[1:]))
    config_data = load_config(cfg_path)
    _apply_toml_defaults(subparsers, config_data)

    return parser, subparsers, cfg_path, config_data


def _dispatch(args: argparse.Namespace, config: dict[str, Any]) -> None:
    if args.log_dir:
        config.setdefault("paths", {})["logs_dir"] = args.log_dir
    paths = resolve_paths(config, base_override=args.base)

    if args.command == "status":
        from tools.status import run_status

        run_status(paths, config, args)
    elif args.command == "ledger":
        from tools.ledger import run_ledger

        run_ledger(paths, config, args)
    elif args.command == "torrents":
        from tools.torrents import run_torrents

        run_torrents(paths, config, args)
    elif args.command == "queue":
        from tools.queue import run_queue

        run_queue(paths, config, args)
    elif args.command == "download":
        from tools.download import run_download

        run_download(paths, config, args)
    elif args.command == "promote":
        from tools.promote import run_promote

        run_promote(paths, config, args)
    elif args.command == "cleanup":
        from tools.cleanup import run_cleanup

        run_cleanup(paths, config, args)
    elif args.command == "check-alive":
        from tools.check_alive import run_check_alive

        run_check_alive(paths, config, args)
    elif args.command == "discover":
        from tools.discover import run_discover

        run_discover(paths, config, args)
    elif args.command == "db-merge":
        from tools.db_merge import run_db_merge

        run_db_merge(paths, config, args)
    elif args.command == "package":
        from tools.package import run_package

        run_package(paths, config, args)
    elif args.command == "export-manifest":
        from tools.export_manifest import run_export_manifest

        run_export_manifest(paths, config, args)
    elif args.command == "scan":
        import time

        from modules.library_indexer import index_libraries

        t0 = time.monotonic()
        slugs = {s.strip().lower() for s in (args.library or []) if s.strip()} or None
        if slugs:
            known_slugs = {lib.slug for lib in resolve_libraries(config, paths)}
            unknown = sorted(slugs - known_slugs)
            if unknown:
                avail = ", ".join(sorted(known_slugs)) or "(none)"
                print(
                    f"[WARN] Unknown library slug(s): {', '.join(unknown)} (available: {avail})",
                    file=sys.stderr,
                )
        res = index_libraries(
            paths,
            config,
            force_full=args.force,
            library_slugs=slugs,
            progress_cb=lambda msg: print(f"[*] {msg}"),
        )
        print(f"[✓] {res.summary_line()} ({time.monotonic() - t0:.2f}s)")
    elif args.command == "user":
        from tools.user import run_user_cli

        run_user_cli(paths, args)
    elif args.command == "enrich":
        from tools.enrich import run_enrich_cli

        run_enrich_cli(paths, config, args)
    elif args.command == "pregen-thumbs":
        from modules.thumb_core import run_cli_pregen

        run_cli_pregen(
            paths,
            workers=args.workers,
            force=args.force,
            libraries=resolve_libraries(config, paths),
        )


def main() -> None:
    parser, subparsers, _cfg_path, config_data = setup_parser()

    if "--help-all" in sys.argv:
        parser.print_help()
        print(f"\n{_c('=' * 80, DIM)}")
        for name, sub in subparsers.choices.items():
            print(f"\n{_c(f'● Command: {name}', f'{BOLD}{BLUE}')}\n{_c('─' * 40, DIM)}")
            sub.print_help()
        sys.exit(0)

    args = parser.parse_args()

    if args.completion:
        print(_generate_completion_script(args.completion, subparsers))
        sys.exit(0)

    if not args.command:
        parser.print_help()
        sys.exit(1)

    try:
        _dispatch(args, config_data)
    except KeyboardInterrupt:
        print("\n[!] Interrupted.", file=sys.stderr)
        sys.exit(130)


if __name__ == "__main__":
    main()
