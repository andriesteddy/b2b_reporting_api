"""Management CLI (brief Section 5 bootstrap: no magic seed rows in migrations).

Run locally against Cloud SQL or as a Cloud Run job:

    python -m app.cli create-admin someone@mediahuis.be
    python -m app.cli create-key someone@mediahuis.be --label "team-x"
    python -m app.cli create-endpoint --file endpoint.json
    python -m app.cli publish my-endpoint
    python -m app.cli grant <key_id> my-endpoint
    python -m app.cli pruning-check my-endpoint
"""
from __future__ import annotations

import argparse
import json
import sys

from sqlalchemy import select

from app.config import get_settings
from app.db import get_engine, get_session_factory
from app.models import Base, Endpoint


def _executor():
    from app.query.executor import GoogleBigQueryExecutor

    settings = get_settings()
    return GoogleBigQueryExecutor(project=settings.gcp_project or None, location=settings.region)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="analytics-api")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", help="Create all tables (dev only; prod uses Alembic)")

    p = sub.add_parser("create-admin", help="Bootstrap the first admin user")
    p.add_argument("email")
    p.add_argument("--name", default=None)

    p = sub.add_parser("create-user")
    p.add_argument("email")
    p.add_argument("--name", default=None)

    p = sub.add_parser("create-key")
    p.add_argument("email")
    p.add_argument("--label", default=None)
    p.add_argument("--env", default="live", choices=["live", "test"])
    p.add_argument("--expires-days", type=int, default=None)

    p = sub.add_parser("revoke-key")
    p.add_argument("key_id")

    p = sub.add_parser("grant")
    p.add_argument("key_id")
    p.add_argument("endpoint_slug")
    p.add_argument("--mandatory-filters", default=None, help="JSON list of {column,operator,value}")
    p.add_argument("--bytes-ceiling", type=int, default=None)

    p = sub.add_parser("create-endpoint")
    p.add_argument("--file", required=True, help="JSON endpoint spec")

    p = sub.add_parser("update-endpoint")
    p.add_argument("slug")
    p.add_argument("--file", required=True)

    for status_cmd in ("publish", "archive"):
        p = sub.add_parser(status_cmd)
        p.add_argument("slug")

    p = sub.add_parser("pruning-check")
    p.add_argument("slug")

    args = parser.parse_args(argv)
    settings = get_settings()
    db = get_session_factory()()

    from app.auth import service as auth_service
    from app import endpoints_admin, source_checks

    try:
        if args.command == "init-db":
            Base.metadata.create_all(get_engine())
            print("Tables created.")
        elif args.command == "create-admin":
            user = auth_service.create_user(db, args.email, args.name, role="admin")
            print(f"Admin user #{user.id} {user.email} created.")
        elif args.command == "create-user":
            user = auth_service.create_user(db, args.email, args.name, role="user")
            print(f"User #{user.id} {user.email} created.")
        elif args.command == "create-key":
            key, full_key = auth_service.create_api_key(
                db, settings, args.email, label=args.label, env=args.env,
                expires_days=args.expires_days,
            )
            print(f"Key id: {key.key_id}")
            print(f"Full key (shown ONCE, store it now): {full_key}")
        elif args.command == "revoke-key":
            auth_service.revoke_api_key(db, args.key_id)
            print(f"Key {args.key_id} revoked.")
        elif args.command == "grant":
            filters = json.loads(args.mandatory_filters) if args.mandatory_filters else None
            auth_service.grant_endpoint(
                db, args.key_id, args.endpoint_slug,
                mandatory_filters=filters, bytes_ceiling_override=args.bytes_ceiling,
            )
            print(f"Granted {args.endpoint_slug} to key {args.key_id}.")
        elif args.command == "create-endpoint":
            with open(args.file) as fh:
                spec = json.load(fh)
            endpoint = endpoints_admin.create_endpoint(db, spec)
            print(f"Endpoint #{endpoint.id} {endpoint.slug!r} created (draft).")
        elif args.command == "update-endpoint":
            with open(args.file) as fh:
                spec = json.load(fh)
            endpoints_admin.update_endpoint(db, args.slug, spec)
            print(f"Endpoint {args.slug!r} updated.")
        elif args.command in ("publish", "archive"):
            status = "published" if args.command == "publish" else "archived"
            endpoint = db.scalar(select(Endpoint).where(Endpoint.slug == args.slug))
            if endpoint is None:
                print(f"No endpoint {args.slug!r}.", file=sys.stderr)
                return 1
            if status == "published" and not endpoint.no_date_column:
                result = source_checks.run_pruning_check(db, endpoint, _executor())
                if result and result.warning:
                    gb = result.bytes_unfiltered / 1024**3
                    print(
                        f"WARNING: date filter does not appear to prune this view — "
                        f"every call will scan ~{gb:.1f} GB."
                    )
            endpoints_admin.set_endpoint_status(db, args.slug, status)
            print(f"Endpoint {args.slug!r} -> {status}.")
        elif args.command == "pruning-check":
            endpoint = db.scalar(select(Endpoint).where(Endpoint.slug == args.slug))
            if endpoint is None:
                print(f"No endpoint {args.slug!r}.", file=sys.stderr)
                return 1
            result = source_checks.run_pruning_check(db, endpoint, _executor())
            if result is None:
                print("Endpoint has no date column; pruning check not applicable.")
            else:
                print(
                    f"filtered={result.bytes_filtered} unfiltered={result.bytes_unfiltered} "
                    f"warning={result.warning}"
                )
        return 0
    except (ValueError, json.JSONDecodeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
