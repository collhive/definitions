# Windows file shares (SMB)

An example service: **list and read files on an SMB share as the employee**, in Python with `smbprotocol`.

- **Tools:** `list_folder(server, share, path)` (at most 500 entries, with a `truncated` flag) and `read_text_file(server, share, path)` (text, at most 64 KiB, with a `truncated` flag).
- **Auth:** a per-user static credential, scheme `basic`: each employee stores `username:password` (for a domain account, `user@REALM` or `DOMAIN\user` as the username) and the service signs in with NTLM. SMB encryption is required (`encrypt=True`; the server must speak SMB 3).
- **The file server's permissions are the boundary.** The service does no authorisation of its own: what an employee can list or read is exactly what the server allows that account. The `..` check on paths is defence in depth, not enforcement.
- **Allowlist:** `files.example.com:445`. The call runs under proxychains, which tunnels every TCP connection through the egress proxy; the proxy resolves the name, so nothing inside the sandbox does DNS. `server` is `host` or `host:port` (a host name or an IPv4 address; IPv6 literals are refused), and a non-standard port has to be in the allowlist too.
- **Packages:** `smbprotocol` (pip; pulls `pyspnego` and `cryptography`, which install from wheels).
- **Errors:** a logon refusal (wrong password, unknown user, disabled, locked out, expired or must change, account restriction, logon hours, workstation) raises `CredentialRejected`, so the platform never retries a stale password into an account lockout; "access denied", "not found" and a failed connection raise `ToolError` and reach the model as untrusted text.
- **Kerberos:** not included. NTLM is what the platform's own conformance test exercises.

## What `smbprotocol` does that you have to know

- **A failed connect is a `ValueError`** (`"Failed to connect to 'host:port': ..."`), not an `OSError`. The service maps exactly that message to "could not be reached"; any other `ValueError` is a bug and stays a crash.
- **A logon refusal is an `SMBOSError`** whose `ntstatus` is one of the logon statuses in `service.py`, not a `LogonFailure`. Match on `ntstatus`.
- **The session cache ignores the password.** `smbclient` keeps connections keyed by `server:port` and reuses a cached session for any call with the same username WITHOUT checking the password. In a process that serves several calls, a wrong password would succeed on the strength of an earlier right one (and a changed password would never be tried). CollHive starts a fresh process per call, but the service still calls `smbclient.reset_connection_cache()` in a `finally`, so it stays correct if it is ever run warm.
- **`DirEntry.stat()` does not take the connection arguments** and reconnects to port 445 with defaults; use `entry.smb_info` (the service reads the size from `smb_info.end_of_file`).

A test fixture of CollHive's own, run end to end against a Samba container by `backend/tests/integration/test_service_e2e_docker.py`.
