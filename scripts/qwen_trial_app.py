"""Isolated local app for the P4.6 browser rehearsal (fake provider only).

The launcher never accepts an existing application data directory. It creates a
fresh temporary directory (or an explicitly empty one under the system temp
root), refuses to touch existing accounts, binds to loopback only and installs a
process-wide loopback-only network guard so the rehearsal cannot reach external
AI providers.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.one_c_history_qwen_trial import _fake_response


class RehearsalSafetyError(RuntimeError):
    """A safe, non-secret reason why the browser rehearsal cannot start."""


def _real_data_roots() -> list[Path]:
    roots = []
    for variable in ("LOCALAPPDATA", "APPDATA"):
        value = os.environ.get(variable, "").strip()
        if value:
            roots.append(Path(value) / "Averon")
    roots.append(Path.home() / "Averon")
    return roots


def prepare_rehearsal_data_dir(path: Path | None = None) -> Path:
    """Create or validate a disposable data directory under the temp root."""
    temp_root = Path(tempfile.gettempdir()).resolve()
    if path is None:
        return Path(tempfile.mkdtemp(prefix="averon-p4-6-browser-"))
    candidate = Path(path).expanduser().resolve()
    try:
        candidate.relative_to(temp_root)
    except ValueError as exc:
        raise RehearsalSafetyError("rehearsal data dir must live under the system temp root") from exc
    for real_root in _real_data_roots():
        try:
            candidate.relative_to(real_root.resolve())
        except ValueError:
            continue
        raise RehearsalSafetyError("rehearsal data dir must not point at real application data")
    if candidate.exists():
        if not candidate.is_dir():
            raise RehearsalSafetyError("rehearsal data dir must be a directory")
        if any(candidate.iterdir()):
            raise RehearsalSafetyError("rehearsal data dir must be new or empty")
    else:
        candidate.mkdir(parents=True)
    if os.environ.get("AVERON_DATA_DIR", "").strip():
        raise RehearsalSafetyError("AVERON_DATA_DIR must not be preset for the rehearsal")
    return candidate


def validate_loopback_host(host: str) -> str:
    value = str(host).strip().casefold()
    if value not in {"127.0.0.1", "localhost", "::1"}:
        raise RehearsalSafetyError("the rehearsal must bind to a loopback address")
    return str(host).strip()


def prepare_admin(data_dir: Path, username: str, password: str) -> None:
    """Bootstrap an admin only in a brand-new store; never modify existing users."""
    from averon_import.services.account_auth import AccountRepository

    repository = AccountRepository(data_dir / "auth")
    if repository.list_users(limit=1, offset=0):
        raise RehearsalSafetyError("existing accounts are present; refusing to modify them")
    repository.bootstrap_admin(username, password)


def install_loopback_only_network(target: object | None = None) -> None:
    """Refuse every outbound request that is not aimed at the loopback interface."""
    target = target or urllib.request
    original = getattr(target, "urlopen", urllib.request.urlopen)
    if getattr(target, "_averon_rehearsal_guard", False):
        return

    def guarded(request, *args, **kwargs):
        url = request.full_url if hasattr(request, "full_url") else str(request)
        host = (urllib.parse.urlsplit(url).hostname or "").casefold()
        if host not in {"127.0.0.1", "localhost", "::1"}:
            raise RehearsalSafetyError("outbound network is disabled during the browser rehearsal")
        return original(request, *args, **kwargs)

    target.urlopen = guarded
    target._averon_rehearsal_guard = True


class BrowserRehearsalProvider:
    configured = True
    key = "fake-yandex"
    model = "fake-qwen-structural"

    def __init__(self) -> None:
        self.calls: list[str | None] = []

    def complete(self, messages: list[dict[str, str]], **_: object) -> str:
        case_id: str | None = None
        try:
            user_content = messages[1]["content"]
            payload = json.loads(user_content.split("\n", 1)[1])
            context = payload["context"]
            if context.get("sheet_max_column") == 10 and context.get("sheet_max_row") == 8:
                case_id = "B_grouped_reordered"
            elif context.get("sheet_max_column") == 2 and context.get("sheet_max_row") == 3:
                case_id = "C_ambiguous_summary"
        except Exception:
            case_id = None
        self.calls.append(case_id)
        return json.dumps(_fake_response(case_id, "") if case_id else {}, ensure_ascii=False)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--admin-user", default="trial-admin")
    args = parser.parse_args()

    try:
        host = validate_loopback_host(args.host)
        data_dir = prepare_rehearsal_data_dir(args.data_dir)
        password = os.environ.get("AVERON_TRIAL_ADMIN_PASSWORD", "").strip()
        if not password:
            raise RehearsalSafetyError("AVERON_TRIAL_ADMIN_PASSWORD is required")
        os.environ["AVERON_DATA_DIR"] = str(data_dir)
        os.environ["AVERON_AUTH_MODE"] = "session"
        for name in (
            "AVERON_YANDEX_AI_API_KEY", "AVERON_YANDEX_VISION_API_KEY",
            "AVERON_LEMANA_B2B_CLIENT_SECRET", "AVERON_ETM_IPRO_PASSWORD",
        ):
            os.environ.pop(name, None)
        prepare_admin(data_dir, args.admin_user, password)
        install_loopback_only_network()

        from averon_import import main as app_main

        provider = BrowserRehearsalProvider()
        app_main.one_c_history_service.structure_ai_enabled = True
        app_main.one_c_history_service.structure_ai_provider_factory = lambda: provider
    except RehearsalSafetyError as exc:
        print(json.dumps({"blocked": True, "reason": str(exc)}), flush=True)
        return 2

    print(json.dumps({
        "url": f"http://{host}:{args.port}",
        "data_dir": str(data_dir),
        "admin_user": args.admin_user,
        "provider": provider.model,
        "loopback_only": True,
        "real_provider_calls": False,
    }), flush=True)
    import uvicorn

    uvicorn.run(app_main.app, host=host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
