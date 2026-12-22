"""Repository context for a session (telemetry matrix item 5).

No hook payload on any of the four agents reports the repo, branch or commit —
only the working directory. Everything here is therefore shelled out from
``git`` and cached in the session state, because paying four subprocess spawns
per tool call would be absurd.

Every call is bounded by a short timeout and swallows failure: the agent is
frequently run outside a repo, against a repo the ``git`` binary can't read, or
on a machine with no ``git`` at all, and none of those are worth a log line per
tool use.
"""

import os
import subprocess
import time

#: Git on a cold cache over a network filesystem is slow, and this runs on the
#: critical path of a hook. Better to lose the attribute than add a second.
#: Shared by all the commands: each on its own limit could add up to ten.
TIMEOUT_SECONDS = 2.0


def _run(args, cwd, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    try:
        completed = subprocess.run(
            args,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=remaining,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    value = completed.stdout.decode("utf-8", "replace").strip()
    return value or None


def _strip_credentials(url):
    """Drop ``user:token@`` from an HTTPS remote before it becomes an attribute.

    Cloning with a PAT embedded in the remote URL is common enough that this is
    a realistic way to leak one, and unlike free text it is trivially detectable
    here.
    """
    if not url or "@" not in url:
        return url
    for prefix in ("https://", "http://", "ssh://"):
        if url.startswith(prefix):
            rest = url[len(prefix) :]
            if "@" in rest:
                host_part = rest.split("@", 1)[1]
                return prefix + host_part
            return url
    return url


def collect(cwd=None):
    """Gather repo metadata for ``cwd``. Returns ``{}`` outside a repository."""
    cwd = cwd or os.getcwd()
    if not os.path.isdir(cwd):
        return {}

    deadline = time.monotonic() + TIMEOUT_SECONDS
    root = _run(["git", "rev-parse", "--show-toplevel"], cwd, deadline)
    if not root:
        return {}

    info = {"root": root, "name": os.path.basename(root)}

    branch = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd, deadline)
    # Detached HEAD reports the literal "HEAD", which is not a branch name.
    if branch and branch != "HEAD":
        info["branch"] = branch

    revision = _run(["git", "rev-parse", "HEAD"], cwd, deadline)
    if revision:
        info["revision"] = revision

    remote = _strip_credentials(_run(["git", "remote", "get-url", "origin"], cwd, deadline))
    if remote:
        info["remote"] = remote

    # Whether the tree was already dirty when the session began is the piece of
    # context that makes "the agent changed these files" interpretable.
    status = _run(["git", "status", "--porcelain"], cwd, deadline)
    if status is not None:
        info["dirty"] = bool(status)

    return info


def attributes(info):
    """Map collected metadata onto VCS semconv attribute names."""
    from . import semconv

    if not info:
        return {}
    mapped = {}
    if info.get("remote"):
        mapped[semconv.VCS_REPOSITORY_URL] = info["remote"]
    if info.get("branch"):
        mapped[semconv.VCS_REF_HEAD_NAME] = info["branch"]
    if info.get("revision"):
        mapped[semconv.VCS_REF_HEAD_REVISION] = info["revision"]
    if info.get("name"):
        mapped["vcs.repository.name"] = info["name"]
    if "dirty" in info:
        mapped["repo.dirty"] = bool(info["dirty"])
    return mapped
