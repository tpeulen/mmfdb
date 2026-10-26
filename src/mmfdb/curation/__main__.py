"""``python -m mmfdb.curation`` -- the curation pipeline CLI."""

import sys

from .cli import cli

if __name__ == "__main__":
    sys.exit(cli())
