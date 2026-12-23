#!/usr/bin/env python3
"""Entry point for the pandashelf tag-based gallery browser and reader."""

import argparse
import os
import sys

from modules.config import find_config_path, load_config, resolve_libraries, resolve_paths
from modules.thumb_core import run_cli_pregen


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Native Qt 6 Tag Browser & Reader for gallery archives."
    )
    parser.add_argument(
        "-c",
        "--config",
        default=None,
        help="Path to TOML or JSON config file (auto-discovers pandashelf.toml / pandashelf.json)",
    )
    parser.add_argument(
        "--base",
        default=None,
        help="Override paths.base_dir from config for this session",
    )
    parser.add_argument(
        "--pregen-thumbs",
        action="store_true",
        help="Headlessly pre-generate missing cover thumbnails and exit",
    )
    parser.add_argument(
        "--force-thumbs",
        action="store_true",
        help="With --pregen-thumbs, regenerate existing thumbnails too",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=min(8, max(2, os.cpu_count() or 4)),
        help="Worker processes for --pregen-thumbs",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    config_path = find_config_path(args.config)
    config = load_config(config_path)
    paths = resolve_paths(config, base_override=args.base)

    if args.pregen_thumbs:
        run_cli_pregen(
            paths,
            workers=args.workers,
            force=args.force_thumbs,
            libraries=resolve_libraries(config, paths),
        )
        return

    from modules.main_window import MainWindow
    from modules.qt_compat import QtWidgets

    app = QtWidgets.QApplication(sys.argv)
    app.setApplicationName("pandashelf")
    win = MainWindow(config_path=config_path, config=config, base_override=args.base)
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
