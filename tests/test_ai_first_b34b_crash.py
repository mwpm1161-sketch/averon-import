"""OS hard-kill of the actual B3.4b owner/worker, not a replayed mock state."""
import asyncio
import json
from pathlib import Path
import subprocess
import sys

import pytest

from averon_import.services.ai_first.durable_dispatch import DurableDispatcher
from b32_test_support import receive
from test_ai_first_b34a_final_closure import closure_offline_mode
from test_ai_first_b34b_scheduler import build, rows

pytestmark = pytest.mark.usefixtures("closure_offline_mode")


@pytest.mark.parametrize("kill_at", ["before_gate", "post"])
def test_hard_killed_scheduler_recovers_without_another_post(build, kill_at):
    case = build(pages=1, workers=1)
    asyncio.run(case.scheduler.shutdown())
    case.scheduler.dispatcher.close()
    worker = Path(__file__).with_name("ai_first_b34b_scheduler_worker.py")
    process = subprocess.Popen([sys.executable, str(worker)], cwd=worker.parents[1],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", bufsize=1)
    try:
        process.stdin.write(json.dumps({"root": str(case.root), "installation_id": case.installation_id,
                                       "kill_at": kill_at}) + "\n")
        process.stdin.flush()
        assert receive(process, timeout=20)["stage"] == kill_at
        assert rows(case, "attempts")[0]["state"] == "intent"
        process.kill()
        process.wait(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        for stream in (process.stdin, process.stdout, process.stderr):
            stream.close()
    recovered = DurableDispatcher(case.root / "ledger", installation_id=case.installation_id,
        evidence_root=case.root / "evidence", enabled=True, job_managed=True,
        schema_version=2, maintenance_root=case.control)
    try:
        assert rows(case, "attempts")[0]["state"] == ("not_sent" if kill_at == "before_gate" else "unknown")
        if kill_at == "post":
            assert not recovered.startup["admission_open"]
        assert all(row["state"] != "claimed" for row in rows(case, "durable_job_pages"))
    finally:
        recovered.close()
        recovered.ledger.close()
    next_scheduler = case.open_scheduler()
    asyncio.run(next_scheduler.run_until_idle())
    assert case.transport.calls == []
    counter = case.root / "synthetic-post-count.txt"
    assert (counter.read_text().splitlines() if counter.exists() else []) == (["POST"] if kill_at == "post" else [])
