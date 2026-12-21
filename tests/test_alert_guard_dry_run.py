from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "logs").mkdir()
        fake_runner = tmp / "logs" / "run_scheduled_pipeline.sh"
        fake_runner.write_text("#!/usr/bin/env bash\necho 'CIRCUIT_BREAKER:daily_dd=-3.1%'\nexit 2\n", encoding="utf-8")
        fake_runner.chmod(0o755)

        guard_copy = tmp / "logs" / "alert_guard.sh"
        src = (ROOT / "logs" / "alert_guard.sh").read_text(encoding="utf-8")
        src = src.replace("/app/logs/run_scheduled_pipeline.sh", str(fake_runner))
        guard_copy.write_text(src, encoding="utf-8")
        guard_copy.chmod(0o755)

        env = os.environ.copy()
        env.pop("DISCORD_WEBHOOK_URL", None)
        env.pop("TELEGRAM_BOT_TOKEN", None)
        proc = subprocess.run(["bash", str(guard_copy)], cwd=tmp, env=env, capture_output=True, text=True)
        assert proc.returncode == 2, proc
        alerts_log = (tmp / "logs" / "alerts.log").read_text(encoding="utf-8")
        assert "pipeline_exit_code=2" in alerts_log
        assert "risk_or_pit_guard_triggered" in alerts_log
        print("PASS: alert_guard captures exit code and circuit-breaker alert")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
