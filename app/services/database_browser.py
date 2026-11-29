"""Read-only table and row browsing for registered database targets."""
import json
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any
from urllib.parse import urlparse

import asyncpg
import pymongo
import pymysql
import redis

from app.services.database_registry import database_registry
from app.services.ssh_db_tunnel import database_url_through_ssh


class DatabaseBrowser:
    PAGE_MAX = 200
    TABLE_MAX = 500

    def _target(self, db_id: str) -> dict:
        target = next((item for item in database_registry._load() if item.get("id") == db_id), None)
        if not target:
            raise LookupError("Registered database not found.")
        return target

    @staticmethod
    def _engine(target: dict) -> str:
        engine = str(target.get("engine", "")).lower()
        return "postgres" if engine == "postgresql" else engine

    @staticmethod
    def _json_value(value: Any) -> Any:
        if isinstance(value, (datetime, date, time)):
            return value.isoformat()
        if isinstance(value, Decimal):
            return str(value)
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace")
        if value.__class__.__name__ == "ObjectId":
            return str(value)
        if isinstance(value, (dict, list)):
            return json.loads(json.dumps(value, default=str))
        return value

    async def list_tables(self, db_id: str) -> dict:
        target = self._target(db_id)
        engine, url = self._engine(target), target.get("connection_url", "")
        if engine == "postgres":
            async with database_url_through_ssh(target) as reachable_url:
                conn = await asyncpg.connect(dsn=reachable_url, timeout=6, server_settings={"default_transaction_read_only": "on", "statement_timeout": "15000"})
                try:
                    rows = await conn.fetch("""SELECT table_schema AS schema, table_name AS name
                        FROM information_schema.tables WHERE table_type = 'BASE TABLE'
                        AND table_schema NOT IN ('pg_catalog', 'information_schema')
                        ORDER BY table_schema, table_name LIMIT $1""", self.TABLE_MAX)
                    return {"engine": engine, "tables": [dict(row) for row in rows], "truncated": len(rows) == self.TABLE_MAX}
                finally:
                    await conn.close()
        if engine in ("mysql", "mariadb"):
            parsed = urlparse(url)
            conn = pymysql.connect(host=parsed.hostname or "localhost", port=parsed.port or 3306, user=parsed.username or "root", password=parsed.password or "", database=parsed.path.lstrip("/") or None, connect_timeout=5, read_timeout=10, write_timeout=10, autocommit=False)
            try:
                conn.begin(readonly=True)
                with conn.cursor() as cursor:
                    cursor.execute("SELECT TABLE_SCHEMA, TABLE_NAME FROM information_schema.tables WHERE TABLE_TYPE='BASE TABLE' AND TABLE_SCHEMA = COALESCE(%s, DATABASE()) ORDER BY TABLE_NAME LIMIT %s", (parsed.path.lstrip("/") or None, self.TABLE_MAX))
                    tables = [{"schema": schema, "name": name} for schema, name in cursor.fetchall()]
                conn.rollback()
                return {"engine": engine, "tables": tables, "truncated": len(tables) == self.TABLE_MAX}
            finally:
                conn.close()
        if engine == "mongodb":
            client = pymongo.MongoClient(url, serverSelectionTimeoutMS=5000, readPreference="secondaryPreferred")
            try:
                db_name = urlparse(url).path.lstrip("/").split("?")[0] or "admin"
                names = client[db_name].list_collection_names()[:self.TABLE_MAX]
                return {"engine": engine, "tables": [{"schema": db_name, "name": name} for name in names], "truncated": len(names) == self.TABLE_MAX}
            finally:
                client.close()
        if engine == "redis":
            raise NotImplementedError("Redis stores keys rather than tables; table browsing is not available for this target.")
        raise NotImplementedError(f"Browsing is not supported for '{engine}'.")

    async def read_rows(self, db_id: str, table: str, offset: int, limit: int) -> dict:
        target = self._target(db_id)
        engine, url = self._engine(target), target.get("connection_url", "")
        limit = min(limit, self.PAGE_MAX)
        if engine == "postgres":
            async with database_url_through_ssh(target) as reachable_url:
                conn = await asyncpg.connect(dsn=reachable_url, timeout=6, server_settings={"default_transaction_read_only": "on", "statement_timeout": "15000"})
                try:
                    async with conn.transaction(readonly=True):
                        exists = await conn.fetchval("""SELECT EXISTS(SELECT 1 FROM information_schema.tables WHERE table_type='BASE TABLE' AND table_schema=$1 AND table_name=$2 AND table_schema NOT IN ('pg_catalog','information_schema'))""", *self._split_table(table))
                        if not exists:
                            raise ValueError("Choose a table from the registered table list.")
                        schema, name = self._split_table(table)
                        quoted = f'"{schema.replace(chr(34), chr(34)*2)}"."{name.replace(chr(34), chr(34)*2)}"'
                        rows = await conn.fetch(f"SELECT * FROM {quoted} LIMIT $1 OFFSET $2", limit, offset)
                        columns = await self._postgres_columns(conn, schema, name)
                        primary_key = await self._postgres_primary_key(conn, schema, name)
                        result_rows = [
                            {column: self._json_value(row[index]) for index, column in enumerate(columns)}
                            for row in rows
                        ]
                        return {"columns": columns, "primary_key": primary_key, "rows": result_rows, "limit": limit, "offset": offset, "has_more": len(rows) == limit}
                finally:
                    await conn.close()
        if engine in ("mysql", "mariadb"):
            parsed = urlparse(url)
            default_schema = parsed.path.lstrip("/")
            schema, name = self._split_table(table)
            if schema != default_schema:
                raise ValueError("Choose a table from the selected database.")
            conn = pymysql.connect(host=parsed.hostname or "localhost", port=parsed.port or 3306, user=parsed.username or "root", password=parsed.password or "", database=default_schema or None, connect_timeout=5, read_timeout=10, write_timeout=10, autocommit=False)
            try:
                conn.begin(readonly=True)
                with conn.cursor() as cursor:
                    cursor.execute("SELECT EXISTS(SELECT 1 FROM information_schema.tables WHERE table_schema=%s AND table_name=%s AND table_type='BASE TABLE')", (schema, name))
                    if not cursor.fetchone()[0]:
                        raise ValueError("Choose a table from the registered table list.")
                    quoted = f"`{schema.replace('`', '``')}`.`{name.replace('`', '``')}`"
                    cursor.execute(f"SELECT * FROM {quoted} LIMIT %s OFFSET %s", (limit, offset))
                    columns = [item[0] for item in cursor.description]
                    rows = [{column: self._json_value(value) for column, value in zip(columns, row)} for row in cursor.fetchall()]
                    cursor.execute("SELECT COLUMN_NAME FROM information_schema.KEY_COLUMN_USAGE WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s AND CONSTRAINT_NAME='PRIMARY' ORDER BY ORDINAL_POSITION", (schema, name))
                    primary_key = [item[0] for item in cursor.fetchall()]
                conn.rollback()
                return {"columns": columns, "primary_key": primary_key, "rows": rows, "limit": limit, "offset": offset, "has_more": len(rows) == limit}
            finally:
                conn.rollback()
                conn.close()
        if engine == "mongodb":
            client = pymongo.MongoClient(url, serverSelectionTimeoutMS=5000, readPreference="secondaryPreferred")
            try:
                db_name = urlparse(url).path.lstrip("/").split("?")[0] or "admin"
                schema, name = self._split_table(table)
                if schema != db_name or name not in client[db_name].list_collection_names():
                    raise ValueError("Choose a collection from the registered collection list.")
                docs = list(client[db_name][name].find({}).skip(offset).limit(limit))
                columns = list(dict.fromkeys(key for doc in docs for key in doc.keys()))
                rows = [{key: self._json_value(value) for key, value in doc.items()} for doc in docs]
                return {"columns": columns, "primary_key": ["_id"], "rows": rows, "limit": limit, "offset": offset, "has_more": len(rows) == limit}
            finally:
                client.close()
        raise NotImplementedError(f"Row browsing is not supported for '{engine}'.")

    @staticmethod
    def _split_table(table: str) -> tuple[str, str]:
        parts = table.split(".", 1)
        if len(parts) != 2 or not all(parts):
            raise ValueError("Invalid table reference.")
        return parts[0], parts[1]

    @staticmethod
    async def _postgres_columns(conn, schema: str, name: str) -> list[str]:
        rows = await conn.fetch("SELECT column_name FROM information_schema.columns WHERE table_schema=$1 AND table_name=$2 ORDER BY ordinal_position", schema, name)
        return [row["column_name"] for row in rows]

    @staticmethod
    async def _postgres_primary_key(conn, schema: str, name: str) -> list[str]:
        rows = await conn.fetch("""SELECT kcu.column_name FROM information_schema.table_constraints tc
            JOIN information_schema.key_column_usage kcu ON tc.constraint_name=kcu.constraint_name
              AND tc.table_schema=kcu.table_schema AND tc.table_name=kcu.table_name
            WHERE tc.constraint_type='PRIMARY KEY' AND tc.table_schema=$1 AND tc.table_name=$2
            ORDER BY kcu.ordinal_position""", schema, name)
        return [row["column_name"] for row in rows]

    @staticmethod
    def _validate_edit(columns: list[str], primary_key: list[str], key: dict, changes: dict) -> None:
        if not primary_key:
            raise ValueError("This table has no primary key, so its rows cannot be edited safely.")
        if set(key) != set(primary_key):
            raise ValueError("The row key is invalid. Refresh the table and try again.")
        if any(column not in columns for column in changes):
            raise ValueError("Unknown column in update.")
        if any(column in primary_key for column in changes):
            raise ValueError("Primary key columns cannot be edited.")

    async def update_row(self, db_id: str, table: str, key: dict, changes: dict) -> dict:
        target = self._target(db_id)
        engine, url = self._engine(target), target.get("connection_url", "")
        if not isinstance(key, dict) or not key or not isinstance(changes, dict) or not changes:
            raise ValueError("Provide a row key and at least one changed field.")
        if engine == "postgres":
            async with database_url_through_ssh(target) as reachable_url:
                conn = await asyncpg.connect(dsn=reachable_url, timeout=6, server_settings={"statement_timeout": "15000"})
                try:
                    schema, name = self._split_table(table)
                    if not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM information_schema.tables WHERE table_type='BASE TABLE' AND table_schema=$1 AND table_name=$2 AND table_schema NOT IN ('pg_catalog','information_schema'))", schema, name):
                        raise ValueError("Choose a table from the registered table list.")
                    columns = await self._postgres_columns(conn, schema, name)
                    primary_key = await self._postgres_primary_key(conn, schema, name)
                    self._validate_edit(columns, primary_key, key, changes)
                    quoted_table = f'"{schema.replace(chr(34), chr(34)*2)}"."{name.replace(chr(34), chr(34)*2)}"'
                    type_name = quoted_table
                    assignments = []
                    for column in changes:
                        quoted_col = f'"{column.replace(chr(34), chr(34)*2)}"'
                        assignments.append(f"{quoted_col} = (jsonb_populate_record(NULL::{type_name}, $1::jsonb)).{quoted_col}")
                    predicates = []
                    for column in primary_key:
                        quoted_col = f'"{column.replace(chr(34), chr(34)*2)}"'
                        predicates.append(f'{quoted_col} IS NOT DISTINCT FROM (jsonb_populate_record(NULL::{type_name}, $2::jsonb)).{quoted_col}')
                    async with conn.transaction():
                        result = await conn.execute(f"UPDATE {quoted_table} SET {', '.join(assignments)} WHERE {' AND '.join(predicates)}", json.dumps(changes, default=str), json.dumps(key, default=str))
                    if result == "UPDATE 0":
                        raise LookupError("The row no longer exists. Refresh the table and try again.")
                    return {"updated": True}
                finally:
                    await conn.close()
        if engine in ("mysql", "mariadb"):
            parsed = urlparse(url)
            schema, name = self._split_table(table)
            if schema != parsed.path.lstrip("/"):
                raise ValueError("Choose a table from the selected database.")
            conn = pymysql.connect(host=parsed.hostname or "localhost", port=parsed.port or 3306, user=parsed.username or "root", password=parsed.password or "", database=schema or None, connect_timeout=5, read_timeout=10, write_timeout=10, autocommit=False)
            try:
                with conn.cursor() as cursor:
                    cursor.execute("SELECT COLUMN_NAME FROM information_schema.columns WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s", (schema, name))
                    columns = [row[0] for row in cursor.fetchall()]
                    cursor.execute("SELECT COLUMN_NAME FROM information_schema.KEY_COLUMN_USAGE WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s AND CONSTRAINT_NAME='PRIMARY' ORDER BY ORDINAL_POSITION", (schema, name))
                    primary_key = [row[0] for row in cursor.fetchall()]
                    self._validate_edit(columns, primary_key, key, changes)
                    quoted = f"`{schema.replace('`', '``')}`.`{name.replace('`', '``')}`"
                    assignments = [f"`{column.replace('`', '``')}`=%s" for column in changes]
                    predicates = [f"`{column.replace('`', '``')}` <=> %s" for column in primary_key]
                    cursor.execute(f"UPDATE {quoted} SET {', '.join(assignments)} WHERE {' AND '.join(predicates)}", tuple(changes.values()) + tuple(key[column] for column in primary_key))
                    if cursor.rowcount == 0:
                        conn.rollback()
                        raise LookupError("The row no longer exists or the values were unchanged. Refresh the table and try again.")
                conn.commit()
                return {"updated": True}
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        if engine == "mongodb":
            client = pymongo.MongoClient(url, serverSelectionTimeoutMS=5000)
            try:
                db_name = urlparse(url).path.lstrip("/").split("?")[0] or "admin"
                schema, name = self._split_table(table)
                if schema != db_name or name not in client[db_name].list_collection_names():
                    raise ValueError("Choose a collection from the registered collection list.")
                self._validate_edit(["_id", *changes.keys()], ["_id"], key, changes)
                if "_id" in changes:
                    raise ValueError("MongoDB document identifiers cannot be edited.")
                from bson import ObjectId
                mongo_key = key["_id"]
                if isinstance(mongo_key, str) and ObjectId.is_valid(mongo_key):
                    mongo_key = ObjectId(mongo_key)
                result = client[db_name][name].update_one({"_id": mongo_key}, {"$set": changes})
                if not result.matched_count:
                    raise LookupError("The document no longer exists. Refresh the collection and try again.")
                return {"updated": True}
            finally:
                client.close()
        raise NotImplementedError(f"Row editing is not supported for '{engine}'.")


database_browser = DatabaseBrowser()
