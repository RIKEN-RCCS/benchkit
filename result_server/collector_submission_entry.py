"""Fixed Collector oneshot entry; normal Collector scheduling is separate."""

from pathlib import Path
import sys


def main():
    if len(sys.argv) != 1 or not sys.flags.isolated or not sys.dont_write_bytecode:
        return 2
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from collector.submission import run
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
