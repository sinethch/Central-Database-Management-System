import json
import uuid
import re
import time
from pathlib import Path
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional
from urllib.parse import urlparse, parse_qsl

from app.config import settings
from app.crypto_utils import decrypt_persisted_secret, encrypt_persisted_secret
from app.models.database_registry import DatabaseInstance

DATABASES_FILE = Path(settings.BACKUP_STORAGE_DIR) / "registered_databases.json"


def mask_url(url: str) -> str:
    """Masks database passwords in connection URLs for secure display."""
    try:
        # Match :password@ pattern
        return re.sub(r":([^@/]+)@", ":****@", url)
    except Exception:
        return url


def _connection_identity(url: str) -> tuple:
    """Canonicalize URL components for duplicate detection without exposing secrets."""
    parsed = urlparse((url or "").strip())
    scheme = parsed.scheme.lower()
    if scheme == "postgres":
        scheme = "postgresql"
    try:
        port = parsed.port
    except ValueError:
        port = None
    default_ports = {"postgresql": 5432, "mongodb": 27017, "redis": 6379, "mysql": 3306}
    return (
        scheme,
        parsed.username or "",
        parsed.password or "",
        (parsed.hostname or "").lower(),
        port or default_ports.get(scheme),
        parsed.path.rstrip("/"),
        tuple(sorted(parse_qsl(parsed.query, keep_blank_values=True))),
    )


class DatabaseRegistryService:
    def __init__(self):
        self._ensure_storage()

    def _ensure_storage(self) -> None:
        settings.get_backup_path()
        if not DATABASES_FILE.exists():
            # Seed with primary TARGET_DATABASE_URL from environment
            primary_db = {
                "id": "db-primary",
                "name": "Primary PostgreSQL (Production)",
                "engine": "postgres",
                "connection_url": settings.TARGET_DATABASE_URL,
                "read_only_verified": False,
                "status": "online",
                "latency_ms": 1.2,
                "version": "PostgreSQL 16",
                "created_at": datetime.now(timezone.utc).isoformat()
            }
            with open(DATABASES_FILE, "w", encoding="utf-8") as f:
                json.dump([primary_db], f, indent=2)

    def _load(self) -> List[Dict[str, Any]]:
        self._ensure_storage()
        try:
            with open(DATABASES_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if not isinstance(data, list):
                    return []
                for item in data:
                    saved_url = item.get("connection_url", "")
                    if saved_url.startswith("enc:v1:"):
                        item["connection_url"] = decrypt_persisted_secret(saved_url)
                    # Connectivity checks do not establish that the account is
                    # read-only, so never expose an unverified record as verified.
                    item["read_only_verified"] = False
                    if item.get("id") == "db-primary":
                        if item.get("connection_url") != settings.TARGET_DATABASE_URL:
                            item["connection_url"] = settings.TARGET_DATABASE_URL
                return data
        except RuntimeError:
            raise
        except Exception:
            raise RuntimeError("Could not read the registered database file. Fix or restore its JSON before continuing.")

    def _save(self, items: List[Dict[str, Any]]) -> None:
        self._ensure_storage()
        temp_path = DATABASES_FILE.with_suffix(".tmp")
        with open(temp_path, "w", encoding="utf-8") as f:
            persisted = []
            for row in items:
                saved = dict(row)
                if saved.get("connection_url"):
                    saved["connection_url"] = encrypt_persisted_secret(saved["connection_url"])
                persisted.append(saved)
            json.dump(persisted, f, indent=2)
        temp_path.replace(DATABASES_FILE)

    def list_databases(self) -> List[DatabaseInstance]:
        raw = self._load()
        results = []
        for r in raw:
            item = dict(r)
            # Mask the connection url before returning to client
            item["connection_url"] = mask_url(item["connection_url"])
            results.append(DatabaseInstance(**item))
        return results

    async def add_database(self, name: str, engine: str, connection_url: str, verify: bool = True, server_id: Optional[str] = None, container_id: Optional[str] = None, read_only_verified: bool = False, access_scope: Optional[str] = None) -> DatabaseInstance:
        engine = engine.lower()
        if engine == "postgresql":
            engine = "postgres"
        if engine not in ["postgres", "mongodb", "mysql", "redis"]:
            raise ValueError(f"Unsupported database engine '{engine}'. Supported engines: postgres, mongodb, mysql, redis.")

        name = (name or "").strip()
        connection_url = (connection_url or "").strip()
        if not name:
            raise ValueError("A database label is required.")
        if not connection_url:
            raise ValueError("A connection URL is required.")
        if access_scope == "local":
            if not server_id:
                raise ValueError("Choose the registered server that hosts this local database.")
            if urlparse(connection_url).hostname not in {"localhost", "127.0.0.1", "::1"}:
                raise ValueError("For a local server database, use a loopback host such as 127.0.0.1 in the connection URL.")
        elif access_scope == "tunnel" and not server_id:
            raise ValueError("Choose the registered SSH server that can reach this database host.")

        requested_identity = _connection_identity(connection_url)
        for existing in self._load():
            if _connection_identity(existing.get("connection_url", "")) == requested_identity:
                existing_name = existing.get("name") or existing.get("id") or "another target"
                raise ValueError(f"This database URL is already added as '{existing_name}'.")

        db_id = f"db-{str(uuid.uuid4())[:8]}"
        created_at = datetime.now(timezone.utc).isoformat()

        # Real, non-invasive connectivity test against the provided URL.
        status = "online"
        latency: Optional[float] = None
        version = f"{engine.title()} Server"
        last_error: Optional[str] = None
        if verify:
            if access_scope in {"local", "tunnel"} and server_id:
                from app.services.ssh_db_tunnel import database_url_through_ssh
                try:
                    async with database_url_through_ssh({
                        "connection_url": connection_url,
                        "server_id": server_id,
                        "container_id": container_id,
                        "access_scope": access_scope,
                    }) as reachable_url:
                        result = await self.verify_connection(engine, reachable_url)
                except Exception as exc:
                    result = {"connected": False, "error": str(exc), "latency_ms": None, "version": None}
            else:
                result = await self.verify_connection(engine, connection_url)
            status = "online" if result.get("connected") else "offline"
            latency = result.get("latency_ms")
            version = result.get("version") or version
            last_error = result.get("error")

        new_entry = {
            "id": db_id,
            "name": name,
            "engine": engine,
            "connection_url": connection_url,
            "read_only_verified": read_only_verified,
            "server_id": server_id,
            "container_id": container_id,
            "access_scope": access_scope,
            "status": status,
            "latency_ms": latency,
            "version": version,
            "last_error": last_error,
            "last_checked_at": created_at,
            "created_at": created_at,
        }

        records = self._load()
        records.append(new_entry)
        self._save(records)

        # Return masked version
        res_entry = dict(new_entry)
        res_entry["connection_url"] = mask_url(connection_url)
        return DatabaseInstance(**res_entry)

    async def refresh_local_unreachable_targets(self) -> None:
        """Retry legacy local-only targets through SSH so old offline labels can recover."""
        from app.services.ssh_db_tunnel import database_url_through_ssh, is_local_database_target

        records = self._load()
        changed = False
        for row in records:
            if row.get("status") == "online" or not is_local_database_target(row):
                continue
            try:
                async with database_url_through_ssh(row) as reachable_url:
                    result = await self.verify_connection(row.get("engine", "postgres"), reachable_url)
            except Exception as exc:
                result = {"connected": False, "error": str(exc), "latency_ms": None, "version": None}
            row["status"] = "online" if result.get("connected") else "offline"
            row["latency_ms"] = result.get("latency_ms")
            row["version"] = result.get("version") or row.get("version")
            row["last_error"] = result.get("error")
            row["last_checked_at"] = datetime.now(timezone.utc).isoformat()
            changed = True
        if changed:
            self._save(records)

    def rename_database(self, db_id: str, name: str) -> DatabaseInstance:
        name = (name or "").strip()
        if not name:
            raise ValueError("A target display name is required.")
        if len(name) > 120:
            raise ValueError("Target display names must be 120 characters or fewer.")

        records = self._load()
        target = next((record for record in records if record.get("id") == db_id), None)
        if target is None:
            raise LookupError(f"Database '{db_id}' not found.")
        target["name"] = name
        self._save(records)

        result = dict(target)
        result["connection_url"] = mask_url(result.get("connection_url", ""))
        return DatabaseInstance(**result)

    async def verify_connection(self, engine: str, connection_url: str) -> Dict[str, Any]:
        """Attempts a short, read-only connection to the target and reports the result."""
        engine = (engine or "").lower()
        if engine == "postgresql":
            engine = "postgres"
        start = time.perf_counter()

        def elapsed() -> float:
            return round((time.perf_counter() - start) * 1000, 2)

        try:
            if engine == "postgres":
                import asyncpg
                conn = await asyncpg.connect(dsn=connection_url, timeout=6)
                try:
                    raw = await conn.fetchval("SELECT version();")
                finally:
                    await conn.close()
                return {"connected": True, "latency_ms": elapsed(),
                        "version": (raw or "PostgreSQL").split(" on ")[0].strip(), "error": None}

            if engine == "mongodb":
                import pymongo
                client = pymongo.MongoClient(connection_url, serverSelectionTimeoutMS=5000)
                try:
                    info = client.server_info()
                finally:
                    client.close()
                return {"connected": True, "latency_ms": elapsed(),
                        "version": f"MongoDB {info.get('version', '')}".strip(), "error": None}

            if engine == "mysql":
                import pymysql
                parsed = urlparse(connection_url)
                conn = pymysql.connect(
                    host=parsed.hostname or "localhost",
                    port=parsed.port or 3306,
                    user=parsed.username or "root",
                    password=parsed.password or "",
                    database=(parsed.path.lstrip("/") or None),
                    connect_timeout=5,
                )
                try:
                    with conn.cursor() as cursor:
                        cursor.execute("SELECT VERSION();")
                        row = cursor.fetchone()
                finally:
                    conn.close()
                return {"connected": True, "latency_ms": elapsed(),
                        "version": f"MySQL {row[0] if row else ''}".strip(), "error": None}

            if engine == "redis":
                import redis
                client = redis.from_url(connection_url, socket_timeout=5)
                try:
                    info = client.info()
                finally:
                    client.close()
                return {"connected": True, "latency_ms": elapsed(),
                        "version": f"Redis {info.get('redis_version', '')}".strip(), "error": None}

            return {"connected": False, "latency_ms": None, "version": None,
                    "error": f"Unsupported engine '{engine}'."}
        except Exception as e:
            return {"connected": False, "latency_ms": None, "version": None,
                    "error": str(e) or e.__class__.__name__}

    def remove_database(self, db_id: str) -> bool:
        records = self._load()
        filtered = [r for r in records if r["id"] != db_id]
        if len(filtered) != len(records):
            self._save(filtered)
            return True
        return False

    def remove_container_registration(self, server_id: str, container_id: str) -> bool:
        records = self._load()
        filtered = [r for r in records if not (r.get("server_id") == server_id and r.get("container_id") == container_id)]
        if len(filtered) != len(records):
            self._save(filtered)
            return True
        return False


database_registry = DatabaseRegistryService()
