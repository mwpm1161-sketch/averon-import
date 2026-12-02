"""Independent synthetic scheduler process for hard-kill recovery tests only."""
import asyncio
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_protocol_stdout = sys.stdout
sys.stdout = sys.stderr  # Keep third-party import notices off the JSON pipe.

from averon_import.services.ai_first.document_resolver import TrustedDocumentResolver
from averon_import.services.ai_first.durable_dispatch import DispatchBinding, DurableDispatcher
from averon_import.services.ai_first.durable_execution_store import PrivateExecutionStore
from averon_import.services.ai_first.durable_job_store import DurableJobStore
from averon_import.services.ai_first.durable_qwen_adapter import DurableQwenVisionAdapter
from averon_import.services.ai_first.page_worker_pool import WorkerLimits
from averon_import.services.ai_first.qwen_vision_adapter import QwenVisionQuotaRegistry
from averon_import.services.ai_first.scheduler import BoundedFairScheduler
from averon_import.services.workspace import WorkspaceService
from averon_import.services.ocr.qwen_vision_client import QwenVisionClient, QwenVisionConfig, VisionLimits, _HttpsTransport
from test_ai_first_durable_dispatch import image
from test_ai_first_qwen_vision_adapter import _response

sys.stdout = _protocol_stdout


def stopped(stage):
    print(json.dumps({"stage": stage}), flush=True)
    sys.stdin.readline()


def denied(*_args, **_kwargs):
    raise AssertionError("live HTTP forbidden in synthetic scheduler worker")


async def main(payload):
    _HttpsTransport.post = denied
    root = Path(payload["root"])
    dispatcher = DurableDispatcher(root / "ledger", installation_id=payload["installation_id"],
        evidence_root=root / "evidence", enabled=True, job_managed=True,
        schema_version=2, maintenance_root=root / "control")
    store = DurableJobStore(dispatcher.ledger,
                            PrivateExecutionStore(root / "private-document-storage", payload["installation_id"]))
    resolver = TrustedDocumentResolver(store, WorkspaceService(root / "workspace"), tenant_id="tenant")

    class SyntheticTransport:
        def post(self, _url, **kwargs):
            with (root / "synthetic-post-count.txt").open("a", encoding="ascii") as stream:
                stream.write("POST\n")
                stream.flush()
            stopped("post")
            return _response(1)

    if payload["kill_at"] == "before_gate":
        original = dispatcher.ledger.commit_job_send_gate
        def gate(*args, **kwargs):
            stopped("before_gate")
            return original(*args, **kwargs)
        dispatcher.ledger.commit_job_send_gate = gate

    def factory(job):
        client = QwenVisionClient(QwenVisionConfig("https://provider.invalid/v1",
            "gpt://synthetic-project/qwen-test", "synthetic-b2-credential", "synthetic-project",
            limits=VisionLimits(max_output_tokens=100, max_pages=100, max_requests=100, dpi=72)),
            transport=SyntheticTransport(), dispatch_boundary=dispatcher)
        return DurableQwenVisionAdapter(client, dispatcher=dispatcher,
            dispatch_binding=DispatchBinding(job.run, job.binding, 1, (("quota", 1),), job.config.pricing),
            quota_registry=QwenVisionQuotaRegistry(), requests_per_minute=job.config.requests_per_minute,
            tokens_per_minute=job.config.tokens_per_minute, input_token_upper_bound=100,
            pricing_profile_id="synthetic-b2", user_context=job.execution.user_context)

    async def render(_path, page, _dpi, _config):
        return image(page)

    scheduler = BoundedFairScheduler(dispatcher, store, resolver, factory,
        limits=WorkerLimits(), offline_testing=True, renderer=render)
    try:
        await scheduler.run_until_idle()
    finally:
        await scheduler.shutdown()
        dispatcher.close()


if __name__ == "__main__":
    asyncio.run(main(json.loads(sys.stdin.readline())))
