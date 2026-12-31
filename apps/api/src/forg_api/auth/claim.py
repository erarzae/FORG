"""Gives records made before FORG had accounts to one account. Local use only.

    python -m forg_api.auth.claim list
    python -m forg_api.auth.claim assign <github-user-id>

Until then no one can see those records through the API.
"""

import argparse
from collections.abc import Sequence

from forg_api.core.config import get_settings
from forg_api.storage.audit_repository import AuditRepository
from forg_api.storage.database import Database, connection_scope
from forg_api.storage.user_repository import UserRepository

TABLES = {"tasks": "description", "repositories": "display_name"}


def main(arguments: Sequence[str] | None = None, database: Database | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m forg_api.auth.claim")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    commands.add_parser("assign").add_argument("github_user_id")
    options = parser.parse_args(arguments)
    database = database or Database(get_settings().database_path)

    if options.command == "list":
        with connection_scope(database) as connection:
            for table, label in TABLES.items():
                for row in connection.execute(
                    f"SELECT id, {label} AS label FROM {table} WHERE owner_user_id IS NULL"
                ):
                    print(f"{table}  {row['id']}  {row['label'][:70]}")
        return 0

    user = UserRepository(database).by_github_id(options.github_user_id)
    if user is None or user.access_granted_at is None:
        print("That GitHub user has no access to FORG yet. They must sign in first.")
        return 1
    with connection_scope(database) as connection:
        connection.execute("BEGIN IMMEDIATE")
        counts = {
            table: connection.execute(
                f"UPDATE {table} SET owner_user_id = ? WHERE owner_user_id IS NULL",
                (user.id,),
            ).rowcount
            for table in TABLES
        }
        AuditRepository.write(
            connection, "admin", "legacy.assigned", target=user.id, **counts
        )
    print(f"Assigned {counts['tasks']} tasks and {counts['repositories']} repositories.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
