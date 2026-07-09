"""Repo identity + author identity helpers (Section 4.2).

Introduced by 1.2 with the remote-URL normalizer the mirror harvester needs to set
repo_id. Ticket 1.4 extends this module with the local:<root_commit> fallback, the
Loomwork shared-root guard, and author classification (Dan / collaborator / excluded).

repo_id rule: normalized remote URL, lowercased, as '<host>/<org>/<name>' with any
'.git' suffix, userinfo, and trailing slash stripped. The SAME remote must yield the SAME
repo_id from every harvester (mirror + ssh) so union-by-SHA collapses clones correctly.
"""

from __future__ import annotations

import re

_SCP_LIKE = re.compile(r"^(?P<user>[^@/]+@)?(?P<host>[^:/]+):(?P<path>.+)$")


def normalize_remote(url: str | None) -> str | None:
    """Normalize a git remote URL to '<host>/<org>/<name>' (lowercased), or None.

    Handles https://, ssh://, git://, and scp-like git@host:org/name.git forms; strips
    credentials, a trailing '.git', and trailing slashes.
    """
    if not url:
        return None
    u = url.strip()
    if not u or u.upper() == "NONE":
        return None

    host = ""
    path = ""
    if "://" in u:
        # scheme://[user[:pass]@]host[:port]/path
        rest = u.split("://", 1)[1]
        if "/" not in rest:
            return None
        netloc, path = rest.split("/", 1)
        netloc = netloc.rsplit("@", 1)[-1]      # drop userinfo
        host = netloc.split(":", 1)[0]           # drop :port
    else:
        m = _SCP_LIKE.match(u)
        if not m:
            return None
        host = m.group("host")
        path = m.group("path")

    host = host.strip().lower()
    path = path.strip().strip("/")
    if path.lower().endswith(".git"):
        path = path[: -len(".git")]
    path = path.strip("/").lower()
    if not host or not path:
        return None
    return f"{host}/{path}"


def repo_id_for(remote_url: str | None, root_commit: str | None) -> str | None:
    """Repo identity: the normalized remote URL, else 'local:<root_commit>'.

    Remote-first so a repo cloned on several machines (and its unpushed commits) collapses
    to ONE repo_id. The 'local:<root>' fallback is for repos with no remote. Ticket 1.4 adds
    the Loomwork shared-root guard (distinct local-only repos that share root e2bd729f696b
    must NOT collapse); until then this keys purely on the root.
    """
    norm = normalize_remote(remote_url)
    if norm:
        return norm
    if root_commit:
        return f"local:{root_commit}"
    return None


def canonical_name(remote_url: str | None, fallback: str | None = None) -> str | None:
    """The repo's short name: last path segment of the normalized remote (e.g. 'rejog-ios').

    Falls back to `fallback` (e.g. a directory basename) when there is no usable remote.
    """
    norm = normalize_remote(remote_url)
    if norm:
        return norm.rsplit("/", 1)[-1]
    if fallback:
        base = fallback.strip().replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        if base.lower().endswith(".git"):
            base = base[: -len(".git")]
        return base or None
    return None
