"""Create a local Teams text archive and offline search page."""

import argparse
import logging
import os
import sys

from .collect import export


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--import-history",
        action="store_true",
        help="Also initialize shared Teams history for a new profile",
    )
    args = parser.parse_args()
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    try:
        directory = export(import_history=args.import_history)
    except Exception as exc:
        # Provider errors may contain tenant details or sensitive links.
        print(
            f"Archive failed ({type(exc).__name__}). Check the profile, login, and history state.",
            file=sys.stderr,
        )
        return 1
    print(
        "Private Teams archive created under the profile's teams directory:",
        directory.name,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
