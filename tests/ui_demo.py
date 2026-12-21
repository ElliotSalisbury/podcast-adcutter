"""Run the web UI against the fake Audiobookshelf from e2e_mock_abs.py, with
episodes actually cut, to try the UI without touching a real library.

  PODCASTS_DIR=<copy of test episodes> python tests/ui_demo.py [port]
"""
from __future__ import annotations

import sys
import tempfile
import threading
from http.server import HTTPServer

sys.path.insert(0, __import__("os").path.dirname(__file__))
import e2e_mock_abs as mock  # noqa: E402

from app.config import Config  # noqa: E402
from app.main import RingLog, Runner  # noqa: E402
from app.web import create_app  # noqa: E402
import logging  # noqa: E402


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8096
    ring = RingLog()
    ring.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger().addHandler(ring)

    srv = HTTPServer(("127.0.0.1", 0), mock.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    mock_url = f"http://127.0.0.1:{srv.server_port}"
    # DEMO_UNCONFIGURED=1 starts with no address or key, to try the Settings tab
    # (the fake server accepts the key "test-token").
    unset = __import__("os").getenv("DEMO_UNCONFIGURED") == "1"
    print(f"fake Audiobookshelf at {mock_url}, API key: test-token", flush=True)
    cfg = Config(abs_url="" if unset else mock_url, abs_token="" if unset else "test-token",
                 abs_path_prefix="/abs-podcasts", local_path_prefix=mock.PODCASTS,
                 dry_run=False, data_dir=tempfile.mkdtemp(), poll_interval_seconds=3600,
                 ad_action=__import__("os").getenv("AD_ACTION", "cut"))
    runner = Runner(cfg)
    threading.Thread(target=runner.run_forever, daemon=True).start()
    create_app(runner, ring).run(host=__import__("os").getenv("DEMO_HOST", "127.0.0.1"), port=port, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
