import os
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

# Before anything of FORG is imported: starting the application migrates its database and
# recovers executions, which a test must never do to the one that is configured in .env.
_DATA = TemporaryDirectory()
os.environ["FORG_DATABASE_PATH"] = str(Path(_DATA.name) / "forg.db")
os.environ["FORG_REPOSITORY_STORAGE_ROOT"] = str(Path(_DATA.name) / "snapshots")
os.environ["FORG_CODING_ON_CONNECTED_REPOSITORIES"] = "false"

import pytest
from fastapi import FastAPI

from forg_api.auth.accounts import AccountService
from forg_api.auth.dependencies import (
    get_account_service,
    require_identity,
    require_member,
)
from forg_api.core.config import Settings
from forg_api.main import app
from forg_api.storage.database import Database
from forg_api.storage.user_repository import User

# Synthetic repositories have tests of their own, which are not FORG's.
collect_ignore = ["fixtures"]

UNLIMITED = {
    name: 1_000_000
    for name in Settings.model_fields
    if name.startswith(("limit_", "max_active_", "max_concurrent_"))
}


def sign_in(target: FastAPI) -> None:
    """Sign in an administrator who works with records that have no owner, without limits.

    For tests of everything except accounts; test_accounts.py uses the real checks.
    """
    user = User.model_construct(
        id=None,
        workos_user_id="user_test",
        github_user_id="1",
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    # Consent has tests of its own in test_isolation.py.
    # Deleted together with the application.
    folder = target.state.accounts_folder = TemporaryDirectory()
    database = Database(str(Path(folder.name) / "accounts.db"))
    database.initialize()
    accounts = AccountService(Settings(_env_file=None, admin_github_ids="1", **UNLIMITED), database)
    accounts.consents.require = lambda user_id: None  # type: ignore[method-assign]
    target.dependency_overrides |= {
        require_identity: lambda: user,
        require_member: lambda: user,
        get_account_service: lambda: accounts,
    }


@pytest.fixture(autouse=True)
def signed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app, "dependency_overrides", dict(app.dependency_overrides))
    sign_in(app)
