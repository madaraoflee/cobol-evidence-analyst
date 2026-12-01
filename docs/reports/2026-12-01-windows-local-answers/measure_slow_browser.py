"""Run the same browser measurement with an explicitly slow, in-process model."""
import argparse
from pathlib import Path
import sys
import time
from unittest.mock import patch


def main():
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--delay-seconds", type=float, default=2)
    delay, remaining = parser.parse_known_args()
    if not 0 <= delay.delay_seconds <= 10:
        parser.error("Choose a synthetic reply delay between 0 and 10 seconds.")
    previous = Path(__file__).resolve().parents[1] / "2026-11-21-local-scale-deduction"
    sys.path.insert(0, str(previous))
    import browser_timing

    respond = browser_timing.replay.respond

    def slow_response(request, session):
        time.sleep(delay.delay_seconds)
        return respond(request, session)

    save = browser_timing.replay.save

    def record(result, path):
        save({**result, "synthetic_reply_delay_seconds": delay.delay_seconds}, path)

    with patch.object(sys, "argv", [sys.argv[0], *remaining]), \
            patch.object(browser_timing.replay, "respond", slow_response), \
            patch.object(browser_timing.replay, "save", record):
        browser_timing.main()


if __name__ == "__main__":
    main()
