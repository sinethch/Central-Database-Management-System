"""Short-lived SSH tunnels for databases reachable from a registered host."""

import asyncio
import ipaddress
import json
from contextlib import asynccontextmanager
from urllib.parse import urlsplit, urlunsplit

from app.services.server_service import server_service


def _container_ip(client, hostname: str) -> str | None:
    """Resolve a Docker container name/network alias using read-only Docker inspect."""
    try:
        networks_json = server_service._exec(
            client,
            ["docker", "inspect", "--format", "{{json .NetworkSettings.Networks}}", hostname],
            timeout=10,
        )
        networks = json.loads(networks_json or "{}")
        for network in networks.values():
            if network.get("IPAddress"):
                return network["IPAddress"]
    except Exception:
        pass

    # The URL host can be a Compose network alias rather than the actual
    # container name. Inspect all running containers in one remote command so
    # health checks do not wait once per container.
    try:
        names = server_service._exec(client, ["docker", "ps", "--format", "{{.Names}}"], timeout=10).splitlines()
        if not names:
            return None
        output = server_service._exec(
            client,
            ["docker", "inspect", "--format", "{{.Name}}|{{json .NetworkSettings.Networks}}", *names],
            timeout=10,
        )
    except Exception:
        return None
    for line in output.splitlines():
        name, separator, networks_json = line.partition("|")
        if not separator:
            continue
        try:
            networks = json.loads(networks_json or "{}")
        except (TypeError, ValueError):
            continue
        for network in networks.values():
            aliases = network.get("Aliases") or []
            if name.lstrip("/") == hostname or hostname in aliases:
                address = network.get("IPAddress")
                if address:
                    return address
    return None


def _is_local_target(target: dict) -> bool:
    if target.get("access_scope") == "local":
        return True
    # Older local targets were saved before access_scope was added.
    url = urlsplit(target.get("connection_url", ""))
    return bool(
        target.get("server_id")
        and target.get("container_id")
        and url.hostname in {"127.0.0.1", "::1", "localhost"}
    )


def _uses_ssh_tunnel(target: dict) -> bool:
    return target.get("access_scope") == "tunnel" or _is_local_target(target)


def is_local_database_target(target: dict) -> bool:
    return _is_local_target(target)


@asynccontextmanager
async def database_url_through_ssh(target: dict):
    """Yield the URL, or forward its database port through the registered SSH host."""
    original_url = target.get("connection_url", "")
    if not _uses_ssh_tunnel(target):
        yield original_url
        return

    server_id = target.get("server_id")
    if not server_id:
        raise RuntimeError("This database has no registered SSH server for tunneling.")
    server_row = server_service.get(server_id)
    if not server_row:
        raise RuntimeError("The SSH server for this database is no longer registered.")

    parsed = urlsplit(original_url)
    remote_port = parsed.port
    if not parsed.hostname or not remote_port:
        raise RuntimeError("The database connection URL has no valid host and port for SSH tunneling.")
    remote_host = parsed.hostname or "127.0.0.1"

    client = await asyncio.to_thread(server_service.connect, server_row)
    local_server = None
    forward_failures: list[str] = []
    try:
        ipaddress.ip_address(remote_host)
        is_ip = True
    except ValueError:
        is_ip = False
    if not is_ip and "." not in remote_host:
        # Docker service names usually resolve only inside Docker networks, not
        # in the SSH host's resolver. Resolve a container name or network alias
        # to its current bridge IP using read-only Docker commands on that host.
        remote_host = await asyncio.to_thread(_container_ip, client, remote_host) or remote_host

    async def forward(local_reader: asyncio.StreamReader, local_writer: asyncio.StreamWriter):
        channel = None
        sent_to_remote = False
        received_from_remote = False
        try:
            transport = client.get_transport()
            if not transport or not transport.is_active():
                raise RuntimeError("The SSH connection closed before the database tunnel opened.")
            peer = local_writer.get_extra_info("peername") or ("127.0.0.1", 0)
            channel = await asyncio.to_thread(
                transport.open_channel,
                "direct-tcpip",
                (remote_host, remote_port),
                (peer[0], peer[1]),
                timeout=10,
            )
            if channel is None:
                raise RuntimeError("The SSH server refused the database tunnel.")

            async def send_to_remote():
                nonlocal sent_to_remote
                while data := await local_reader.read(65536):
                    await asyncio.to_thread(channel.sendall, data)
                    sent_to_remote = True
                try:
                    channel.shutdown_write()
                except Exception:
                    pass

            async def send_to_local():
                nonlocal received_from_remote
                while data := await asyncio.to_thread(channel.recv, 65536):
                    received_from_remote = True
                    local_writer.write(data)
                    await local_writer.drain()

            to_remote = asyncio.create_task(send_to_remote())
            to_local = asyncio.create_task(send_to_local())
            done, pending = await asyncio.wait((to_remote, to_local), return_when=asyncio.FIRST_COMPLETED)
            failed = any(task.cancelled() or task.exception() for task in done)
            if to_local in done and not received_from_remote and sent_to_remote:
                forward_failures.append(
                    f"SSH tunnel to {remote_host}:{remote_port} closed without a database response. "
                    "Check that the selected SSH server can reach the database container and port."
                )
            if to_local in done or failed:
                for task in pending:
                    task.cancel()
                channel.close()
            await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                if not task.cancelled():
                    task.exception()  # Retrieve any forwarding exception.
        except Exception as exc:
            # Keep client disconnects isolated, but report tunnel setup/forward
            # failures after the database client has had a chance to finish.
            forward_failures.append(f"SSH database tunnel failed: {exc}")
        finally:
            if channel:
                channel.close()
            local_writer.close()
            try:
                await local_writer.wait_closed()
            except Exception:
                pass

    try:
        local_server = await asyncio.start_server(forward, host="127.0.0.1", port=0)
        local_port = local_server.sockets[0].getsockname()[1]
        userinfo, separator, _hostport = parsed.netloc.rpartition("@")
        authority = f"{userinfo}@" if separator else ""
        tunneled_url = urlunsplit((parsed.scheme, f"{authority}127.0.0.1:{local_port}", parsed.path, parsed.query, parsed.fragment))
        yield tunneled_url
    finally:
        if local_server:
            local_server.close()
            await local_server.wait_closed()
        await asyncio.to_thread(client.close)
    if forward_failures:
        raise RuntimeError(forward_failures[0])
