"""Windows file shares (SMB), read as the employee who asks (Python).

Each employee stores their own `username:password` under Connected
Integrations; the platform sends it in on stdin for every call, and the
service signs in to the file server with NTLM as that employee, so the
server's own permissions decide what they see. The connection goes through the
sandbox's proxy (the call runs under proxychains), so the server must be in
the service's network allowlist.
"""

import re

import smbclient
from collhive import CredentialRejected, ToolError, tool
from smbprotocol.exceptions import SMBException, SMBOSError

CONNECT_TIMEOUT_SECONDS = 15
MAX_READ_BYTES = 64 * 1024
MAX_LIST_ENTRIES = 500

# Logon refusals: the account or its password is not accepted (wrong, unknown,
# disabled, locked out, expired, must change, restricted, outside logon hours).
_LOGON_STATUSES = {
    0xC000006D,  # LOGON_FAILURE
    0xC000006A,  # WRONG_PASSWORD
    0xC0000064,  # NO_SUCH_USER
    0xC0000072,  # ACCOUNT_DISABLED
    0xC0000234,  # ACCOUNT_LOCKED_OUT
    0xC0000071,  # PASSWORD_EXPIRED
    0xC0000224,  # PASSWORD_MUST_CHANGE
    0xC0000193,  # ACCOUNT_EXPIRED
    0xC000006E,  # ACCOUNT_RESTRICTION
    0xC000006F,  # INVALID_LOGON_HOURS
    0xC0000070,  # INVALID_WORKSTATION
}
_ACCESS_DENIED = 0xC0000022
_NOT_FOUND = {0xC0000034, 0xC000003A}  # OBJECT_NAME_NOT_FOUND, OBJECT_PATH_NOT_FOUND

_HOSTNAME = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")


class _ConnectFailed(Exception):
    """smbprotocol could not open the TCP connection."""


def _parse_server(server: str) -> tuple[str, int]:
    """`host` or `host:port` (a host name or an IPv4 address; IPv6 literals are refused)."""
    host, sep, port_text = server.strip().partition(":")
    if not _HOSTNAME.fullmatch(host):
        raise ToolError("The server must be a host name or IPv4 address, as 'host' or 'host:port'.")
    if not sep:
        return host, 445
    if not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
        raise ToolError("The server's port must be a number from 1 to 65535.")
    return host, int(port_text)


def _unc(host: str, share: str, path: str) -> str:
    # The server's own permissions are the boundary; refusing '..' here is only
    # defence in depth, since SMB does not resolve it relative to the share anyway.
    if not share or any(c in share for c in "\\/"):
        raise ToolError("The share name may not be empty or contain a slash.")
    parts = [part for part in path.replace("/", "\\").split("\\") if part]
    if ".." in parts:
        raise ToolError("The path may not contain '..'.")
    return "\\\\" + host + "\\" + share + ("\\" + "\\".join(parts) if parts else "")


def _translate(error: Exception):
    if isinstance(error, _ConnectFailed):
        return ToolError(f"The file server could not be reached: {error.__cause__}")
    status = getattr(error, "ntstatus", None)
    if status in _LOGON_STATUSES:
        return CredentialRejected("The file server refused the stored username and password.")
    if status == _ACCESS_DENIED:
        return ToolError("Access is denied: you do not have permission for that share or path.")
    if status in _NOT_FOUND:
        return ToolError("There is no such share, folder or file.")
    return ToolError(f"The file server could not do that: {error}")


def _kwargs(context, port: int) -> dict:
    username, password = context.credential.basic()
    return {
        "username": username,
        "password": password,
        "port": port,
        "connection_timeout": CONNECT_TIMEOUT_SECONDS,
        "encrypt": True,
    }


def _run(operation):
    """Run *operation*, mapping smbprotocol's failures to the service's errors.

    smbprotocol quirks this depends on:
    - a failed TCP connection is a bare `ValueError("Failed to connect to ...")`;
    - a logon refusal is an `SMBOSError` whose `ntstatus` is one of the logon
      statuses above, not a `LogonFailure`;
    - connections are cached by `server:port` and a cached session is reused for
      any call with the same username WITHOUT checking the password, so the cache
      is always reset afterwards: a stale or wrong password must be tried against
      the server every time, never satisfied by an earlier call's session.
    """
    try:
        try:
            return operation()
        except ValueError as error:
            if str(error).startswith("Failed to connect to"):
                raise _ConnectFailed() from error
            raise
    except (SMBException, SMBOSError, OSError, _ConnectFailed) as error:
        raise _translate(error) from error
    finally:
        smbclient.reset_connection_cache()


@tool(read_only=True)
def list_folder(context, server: str, share: str, path: str = ""):
    """List a folder on a file share (at most 500 entries).

    Args:
        server: The file server, as "host" or "host:port".
        share: The share's name.
        path: The folder inside the share; empty for its top.
    """
    host, port = _parse_server(server)
    unc = _unc(host, share, path)

    def operation():
        entries = sorted(smbclient.scandir(unc, **_kwargs(context, port)), key=lambda e: e.name)
        return {
            "entries": [
                {"name": e.name, "is_dir": e.is_dir(), "size": e.smb_info.end_of_file}
                for e in entries[:MAX_LIST_ENTRIES]
            ],
            "truncated": len(entries) > MAX_LIST_ENTRIES,
        }

    return _run(operation)


@tool(read_only=True)
def read_text_file(context, server: str, share: str, path: str):
    """Read a text file on a file share (at most 64 KiB).

    Args:
        server: The file server, as "host" or "host:port".
        share: The share's name.
        path: The file inside the share.
    """
    host, port = _parse_server(server)
    unc = _unc(host, share, path)

    def operation():
        with smbclient.open_file(unc, mode="rb", **_kwargs(context, port)) as handle:
            return handle.read(MAX_READ_BYTES + 1)

    data = _run(operation)
    return {
        "path": path,
        "truncated": len(data) > MAX_READ_BYTES,
        "text": data[:MAX_READ_BYTES].decode("utf-8", errors="replace"),
    }
