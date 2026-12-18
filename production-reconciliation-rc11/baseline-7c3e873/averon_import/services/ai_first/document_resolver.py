"""Internal job resolver. No request/session or production-route composition."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass

from .coordination_contracts import Binding, CoordinationError, fingerprint, identifier
from .durable_job_contracts import _verified_document_context
from .durable_execution_store import _open_readonly
from .private_acl import PrivateAclError, _reject_reparse, verify_private_path
from .pdf_render_worker import inspect_source_async
from ..workspace import validate_document_id


@dataclass(frozen=True)
class ResolvedJob:
    actor: object
    execution: object
    run: object
    config: object
    binding: Binding


class TrustedDocumentResolver:
    """Server composition binds a tenant and workspace, never a caller path.

    Source hashes/page counts are cached only for an unchanged file identity,
    size, mtime and ctime. ACL bytes are reread for every resolution.
    """
    def __init__(self, store, workspace, *, tenant_id=None, tenant_ids=(), is_admin=None):
        allowed = set(tenant_ids)
        if tenant_id is not None:
            allowed.add(tenant_id)
        if not allowed or len(allowed) > 256:
            raise CoordinationError("document_authorization_mismatch")
        for value in allowed:
            identifier(value)
        self.store, self.workspace, self.allowed_tenants = store, workspace, frozenset(allowed)
        self.is_admin = is_admin or (lambda _tenant, _owner: False)
        self._verified = OrderedDict()
        self.full_inspections = 0

    def _job(self, job_id):
        def read(connection):
            row = connection.execute(
                "SELECT j.*,d.generation AS current_generation,d.active_run_id,s.binding_json"
                " FROM durable_jobs j JOIN documents d USING(tenant_id,document_id)"
                " JOIN durable_job_snapshots s USING(snapshot_id) WHERE j.job_id=?",
                (job_id,)).fetchone()
            if row is None:
                raise CoordinationError("durable_job_not_found")
            return dict(row)
        return self.store._read(read)

    def source_signature(self, actor):
        path = actor.source_path
        try:
            for parent in (path, *path.parents):
                _reject_reparse(parent)
            verify_private_path(path, directory=False)
            info = path.stat()
            if (path.resolve(strict=True) != path.absolute() or not path.is_file()
                    or (info.st_size, info.st_mtime_ns)
                    != (actor.source_size_bytes, actor.source_mtime_ns)):
                raise CoordinationError("document_source_changed")
            return (str(path), info.st_dev, info.st_ino, info.st_size,
                    info.st_mtime_ns, info.st_ctime_ns)
        except (OSError, ValueError, PrivateAclError):
            raise CoordinationError("document_source_unverified") from None

    async def load_job(self, *, job_id):
        import json
        row = self._job(job_id)
        if row["tenant_id"] not in self.allowed_tenants:
            raise CoordinationError("document_authorization_mismatch")
        if (row["generation"] != row["current_generation"]
                or row["run_id"] != row["active_run_id"]):
            raise CoordinationError("document_generation_changed")
        try:
            validate_document_id(row["document_id"])
            workspace = self.workspace.get(row["document_id"])
            for path in (workspace.root, workspace.root / "ai_first"):
                _reject_reparse(path)
            access_path = workspace.root / "ai_first" / "access.json"
            verify_private_path(access_path, directory=False)
            with _open_readonly(access_path) as stream:
                raw = stream.read(16_385)
            if len(raw) > 16_384:
                raise ValueError
            access = json.loads(raw)
            if type(access) is not dict:
                raise ValueError
            reviewers = access.get("legacy_reviewer_ids", [])
            if (type(access) is not dict or access.get("version") != 1
                    or type(reviewers) is not list or any(type(item) is not str for item in reviewers)):
                raise ValueError
            if (row["owner_id"] not in (access.get("owner_id"), *reviewers)
                    and not self.is_admin(row["tenant_id"], row["owner_id"])):
                raise CoordinationError("document_authorization_mismatch")
            execution = self.store.execution_store.read(job_id, row["execution_id"],
                row["execution_digest"], row["execution_bytes"])
            if (execution.tenant_id, execution.document_id, execution.generation, execution.run_id) != (
                    row["tenant_id"], row["document_id"], row["generation"], row["run_id"]):
                raise CoordinationError("execution_input_mismatch")
            actor = _verified_document_context(tenant_id=row["tenant_id"], owner_id=row["owner_id"],
                document_id=row["document_id"], generation=row["generation"],
                source_digest=execution.source_sha256, source_size_bytes=execution.source_size_bytes,
                source_mtime_ns=execution.source_mtime_ns, page_count=execution.page_count,
                source_path=workspace.pdf_path.absolute(), authorization_digest=fingerprint({
                    "tenant": row["tenant_id"], "owner": row["owner_id"], "document": row["document_id"],
                    "generation": row["generation"], "source": execution.source_sha256,
                    "size": execution.source_size_bytes, "mtime": execution.source_mtime_ns,
                    "pages": execution.page_count, "access": fingerprint(access)}))
            signature = self.source_signature(actor)
            if signature not in self._verified:
                digest, pages = await inspect_source_async(actor.source_path)
                self.full_inspections += 1
                if (signature != self.source_signature(actor)
                        or (digest, pages) != (actor.source_digest, actor.page_count)):
                    raise CoordinationError("document_source_changed")
                self._verified[signature] = True
                while len(self._verified) > 256:
                    self._verified.popitem(last=False)
            else:
                self._verified.move_to_end(signature)
            run, config = self.store.load_financial_snapshot(actor, job_id).materialize()
            if (run.run_id, run.source_digest, run.generation) != (
                    execution.run_id, execution.source_sha256, execution.generation):
                raise CoordinationError("execution_input_mismatch")
            binding_value = json.loads(row["binding_json"])
            binding_value["quota_scope_ids"] = tuple(binding_value["quota_scope_ids"])
            binding = Binding(**binding_value)
            if fingerprint({"document_id": actor.document_id,
                    "pages": [{"page_number": p.page_number, "crop": p.crop} for p in execution.pages],
                    "user_context": execution.user_context}) != row["request_digest"]:
                raise CoordinationError("execution_input_mismatch")
            return ResolvedJob(actor, execution, run, config, binding)
        except CoordinationError:
            raise
        except (OSError, ValueError, TypeError, KeyError, PrivateAclError):
            raise CoordinationError("document_source_unverified") from None

    async def resolve_job(self, *, job_id):
        return (await self.load_job(job_id=job_id)).actor

    async def resolve_claimed(self, *, claim):
        job = await self.load_job(job_id=claim.job_id)
        if (claim.tenant_id, claim.owner_id, claim.document_id, claim.generation, claim.run_id) != (
                job.actor.tenant_id, job.actor.owner_id, job.actor.document_id,
                job.actor.generation, job.run.run_id):
            raise CoordinationError("document_authorization_mismatch")
        def verify(connection):
            page = connection.execute("SELECT * FROM durable_job_pages WHERE job_id=? AND page_number=?",
                                     (claim.job_id, claim.page_number)).fetchone()
            if page is None or (page["candidate_attempt_id"], page["claim_seq"], page["owner_epoch"]) != (
                    claim.candidate_attempt_id, claim.claim_seq, claim.owner_epoch):
                raise CoordinationError("job_dispatch_claim_stale")
        self.store._read(verify)
        return job.actor
