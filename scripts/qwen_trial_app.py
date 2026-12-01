"""Isolated local app for the P4.6 browser rehearsal (fake provider only).

This is a test harness, not a production entry point: it points the app at a
temporary data directory, enables the structural AI flag, and answers every
structural request with the frozen fake candidate for the matching document.

Point --data-dir at a disposable directory only: the launcher resets the
throwaway admin account at every start.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.one_c_history_qwen_trial import _fake_response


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
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--admin-user", default="trial-admin")
    args = parser.parse_args()

    data_dir = args.data_dir.resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    os.environ["AVERON_DATA_DIR"] = str(data_dir)
    # Session auth (local login) instead of the production trusted-proxy mode.
    os.environ["AVERON_AUTH_MODE"] = "session"
    # Keep the rehearsal deterministic and offline.
    for name in (
        "AVERON_YANDEX_AI_API_KEY", "AVERON_YANDEX_VISION_API_KEY",
        "AVERON_LEMANA_B2B_CLIENT_SECRET", "AVERON_ETM_IPRO_PASSWORD",
    ):
        os.environ.pop(name, None)

    from averon_import.services.account_auth import AccountRepository

    admin_password = os.environ.get("AVERON_TRIAL_ADMIN_PASSWORD", "").strip()
    if not admin_password:
        raise SystemExit("AVERON_TRIAL_ADMIN_PASSWORD is required for the isolated rehearsal")
    AccountRepository(data_dir / "auth").bootstrap_admin(
        args.admin_user, admin_password, replace_existing=True,
    )

    from averon_import import main as app_main

    provider = BrowserRehearsalProvider()
    app_main.one_c_history_service.structure_ai_enabled = True
    app_main.one_c_history_service.structure_ai_provider_factory = lambda: provider

    print(json.dumps({
        "url": f"http://{args.host}:{args.port}",
        "data_dir": str(data_dir),
        "admin_user": args.admin_user,
        "provider": provider.model,
    }), flush=True)
    import uvicorn

    uvicorn.run(app_main.app, host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
