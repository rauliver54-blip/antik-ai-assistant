"""One-time, guarded transfer of Antik Assistant data from Render Postgres to Railway Postgres.

Required environment variables:
  SOURCE_DATABASE_URL  Render external Postgres URL
  DATABASE_URL         Railway Postgres URL

This script refuses to run if any destination table already contains rows.
"""
import os
from sqlalchemy import create_engine, MetaData, select, insert, func, text

TABLES_IN_FK_ORDER = ("folders", "contacts", "messages", "meetings", "user_states")
SEQUENCE_COLUMNS = {
    "contacts": "id",
    "folders": "id",
    "meetings": "id",
    "messages": "id",
    "user_states": "owner_id",
}


def normalize_url(url: str) -> str:
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql+psycopg://", 1)
    if url.startswith("postgresql://") and "+psycopg" not in url:
        return url.replace("postgresql://", "postgresql+psycopg://", 1)
    return url


def main() -> None:
    source_url = os.getenv("SOURCE_DATABASE_URL", "").strip()
    target_url = os.getenv("DATABASE_URL", "").strip()
    if not source_url or not target_url:
        raise SystemExit("SOURCE_DATABASE_URL and DATABASE_URL must both be set")
    if source_url == target_url:
        raise SystemExit("Source and destination URLs must be different")

    source = create_engine(normalize_url(source_url), pool_pre_ping=True)
    target = create_engine(normalize_url(target_url), pool_pre_ping=True)

    try:
        source_meta = MetaData()
        target_meta = MetaData()
        source_meta.reflect(bind=source, schema="public")
        target_meta.reflect(bind=target, schema="public")

        missing_source = [name for name in TABLES_IN_FK_ORDER if name not in source_meta.tables.get(f"public.{name}", {})]
        # SQLAlchemy stores reflected schema-qualified tables under "public.<name>".
        missing_source = [name for name in TABLES_IN_FK_ORDER if f"public.{name}" not in source_meta.tables]
        missing_target = [name for name in TABLES_IN_FK_ORDER if f"public.{name}" not in target_meta.tables]
        if missing_source or missing_target:
            raise SystemExit(f"Required tables missing. Source: {missing_source}; destination: {missing_target}")

        source_tables = {name: source_meta.tables[f"public.{name}"] for name in TABLES_IN_FK_ORDER}
        target_tables = {name: target_meta.tables[f"public.{name}"] for name in TABLES_IN_FK_ORDER}

        with target.connect() as conn:
            nonempty = []
            for name, table in target_tables.items():
                count = conn.execute(select(func.count()).select_from(table)).scalar_one()
                if count:
                    nonempty.append(f"{name}={count}")
            if nonempty:
                raise SystemExit("Destination is not empty; refusing to overwrite: " + ", ".join(nonempty))

        copied = {}
        with source.connect() as src, target.begin() as dst:
            for name in TABLES_IN_FK_ORDER:
                source_table = source_tables[name]
                target_table = target_tables[name]
                rows = [dict(row) for row in src.execute(select(source_table)).mappings()]
                if rows:
                    source_columns = set(source_table.columns.keys())
                    target_columns = set(target_table.columns.keys())
                    if source_columns != target_columns:
                        raise SystemExit(
                            f"Schema mismatch in {name}: source={sorted(source_columns)}, "
                            f"destination={sorted(target_columns)}"
                        )
                    dst.execute(insert(target_table), rows)
                copied[name] = len(rows)

            # Preserve future auto-generated IDs after explicit primary-key inserts.
            for name, column in SEQUENCE_COLUMNS.items():
                table = target_tables[name]
                if column not in table.columns:
                    continue
                seq = dst.execute(
                    text("SELECT pg_get_serial_sequence(:table_name, :column_name)"),
                    {"table_name": f"public.{name}", "column_name": column},
                ).scalar_one_or_none()
                if seq:
                    max_id = dst.execute(select(func.max(table.c[column]))).scalar_one()
                    dst.execute(
                        text("SELECT setval(CAST(:sequence_name AS regclass), :last_value, :is_called)"),
                        {
                            "sequence_name": seq,
                            "last_value": max_id if max_id is not None else 1,
                            "is_called": max_id is not None,
                        },
                    )

        print("MIGRATION_SUCCESS")
        for name in TABLES_IN_FK_ORDER:
            print(f"{name}: {copied[name]}")
        print(f"TOTAL_ROWS: {sum(copied.values())}")
    finally:
        source.dispose()
        target.dispose()


if __name__ == "__main__":
    main()
