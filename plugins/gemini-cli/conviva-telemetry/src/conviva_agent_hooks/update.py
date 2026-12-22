"""Updating an install made by ``install.sh`` (action item 63).

Marketplace installs are updated by the agent. An installer install stayed at
its version until someone ran a newer installer. This fetches the release and
does what the installer does: unpack next to the current version, check it,
then move the ``current`` link and refresh each agent's hook entries.

It replaces code that runs on every hook, so it is off until a deployment
names a place to update from, and careful about what it takes:

* ``updateUrl`` must be ``https`` and point to a JSON document
  ``{"version", "url", "sha256"}``; the archive must be ``https`` on the same
  host and match the hash. Trust in an update is trust in that host;
* a new major version is announced, never applied;
* the new engine must start and report its own version before it is used.

``conviva-agent-hook update`` runs it by hand, ``--check`` only looks, and
with ``autoUpdate`` the flusher runs it once a day.
"""

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from urllib.parse import urljoin, urlsplit

from . import exporter, hookcheck
from .resource import VERSION

CHECK_EVERY_SECONDS = 24 * 3600
MAX_MANIFEST_BYTES = 64 * 1024
MAX_ARCHIVE_BYTES = 32 * 1024 * 1024
_VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


class UpdateError(Exception):
    """An update that was not applied, and why. The current install still works."""


def install_prefix(engine_file=None):
    """``…/coding-agents`` if this engine was put there by ``install.sh``."""
    engine = os.path.dirname(os.path.abspath(engine_file or __file__))
    version_dir = os.path.dirname(os.path.dirname(engine))
    prefix = os.path.dirname(version_dir)
    link = os.path.join(prefix, "current")
    if os.path.islink(link) and os.path.realpath(link) == os.path.realpath(version_dir):
        return prefix
    return None


def _parts(version):
    match = _VERSION.match(version) if isinstance(version, str) else None
    return tuple(int(part) for part in match.groups()) if match else None


def _fetch(url, limit, config, opener=None):
    if urlsplit(url).scheme != "https":
        raise UpdateError("refusing to update over %s" % (urlsplit(url).scheme or "no scheme"))
    opener = opener or (
        lambda target: urllib.request.urlopen(
            target, timeout=20, context=exporter.ssl_context(config)
        )
    )
    try:
        with opener(url) as response:
            final = getattr(response, "url", url) or url
            if urlsplit(final).scheme != "https":
                raise UpdateError("the update was redirected away from https")
            data = response.read(limit + 1)
    except UpdateError:
        raise
    except Exception as exc:
        raise UpdateError("could not fetch the update: %s" % exporter.classify(exc))
    if len(data) > limit:
        raise UpdateError("the update is larger than expected")
    return data


def available(config, opener=None):
    """``(version, url, sha256)`` of a newer release, or ``None``."""
    source = getattr(config, "update_url", None)
    if not source:
        raise UpdateError('no "updateUrl" is configured')
    try:
        manifest = json.loads(_fetch(source, MAX_MANIFEST_BYTES, config, opener))
        version, url, sha256 = manifest["version"], manifest["url"], manifest["sha256"]
        url = urljoin(source, url)
    except (ValueError, KeyError, TypeError):
        raise UpdateError("the update manifest is not usable")
    if not _parts(version) or not re.match(r"^[0-9a-fA-F]{64}$", str(sha256)):
        raise UpdateError("the update manifest is not usable")
    if urlsplit(url).hostname != urlsplit(source).hostname:
        raise UpdateError("the update manifest points to another host")
    if _parts(version) <= (_parts(VERSION) or (0, 0, 0)):
        return None
    return version, url, str(sha256).lower()


def _unpack(data, folder):
    """Extract regular files and directories that stay inside ``folder``."""
    root = os.path.realpath(folder)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        members = archive.getmembers()
        for member in members:
            inside = os.path.realpath(os.path.join(root, member.name))
            if not (member.isfile() or member.isdir()) or not (
                inside == root or inside.startswith(root + os.sep)
            ):
                raise UpdateError("the update archive has an unexpected entry")
            member.mode = 0o755 if member.isdir() or member.mode & 0o100 else 0o644
        try:
            archive.extractall(root, members=members, filter="data")
        except TypeError:  # before Python 3.12's filters
            archive.extractall(root, members=members)


def _engine_version(source_dir):
    """The version the unpacked engine reports when it is actually run."""
    environment = dict(os.environ, PYTHONPATH=source_dir)
    try:
        result = subprocess.run(
            [sys.executable, "-c", "import conviva_agent_hooks.cli, conviva_agent_hooks as c;"
                                   "print(c.__version__)"],
            env=environment, cwd=source_dir, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=30, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.decode("utf-8", "replace").strip() if not result.returncode else None


def apply(config, release, prefix, opener=None):
    """Install ``release`` next to the current version and switch to it."""
    version, url, sha256 = release
    if _parts(version)[0] != _parts(VERSION)[0]:
        raise UpdateError("%s is a new major version; run its installer" % version)
    data = _fetch(url, MAX_ARCHIVE_BYTES, config, opener)
    if hashlib.sha256(data).hexdigest() != sha256:
        raise UpdateError("the update does not match its checksum")
    staging = tempfile.mkdtemp(prefix=".update-", dir=prefix)
    try:
        try:
            _unpack(data, staging)
        except (tarfile.TarError, OSError, EOFError) as exc:
            raise UpdateError("the update archive cannot be unpacked: %s" % type(exc).__name__)
        # A release tarball holds one directory; take whichever has the engine.
        tops = [staging] + [os.path.join(staging, name) for name in sorted(os.listdir(staging))]
        payload = next(
            (t for t in tops if os.path.isfile(
                os.path.join(t, "src", "conviva_agent_hooks", "__init__.py"))), None)
        if payload is None or _engine_version(os.path.join(payload, "src")) != version:
            raise UpdateError("the update does not start as version %s" % version)
        target = os.path.join(prefix, version)
        if os.path.exists(target):
            shutil.rmtree(target)
        os.rename(payload, target)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    link = os.path.join(prefix, ".current-%d" % os.getpid())
    os.symlink(version, link)
    os.replace(link, os.path.join(prefix, "current"))
    _refresh_hooks(config, os.path.join(prefix, "current", "src"))
    return version


def _refresh_hooks(config, source_dir):
    """Let the new engine write its own hook entries: it may have new events."""
    environment = dict(
        os.environ, PYTHONPATH=source_dir, CONVIVA_AGENT_STATE_DIR=config.state_dir
    )
    for agent, entry in sorted(hookcheck.read_registry(config.state_dir)["agents"].items()):
        command = [sys.executable, "-m", "conviva_agent_hooks", "install", agent]
        if entry.get("target"):
            command += ["--target", entry["target"]]
        try:
            subprocess.run(command, env=environment, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=30, check=False)
        except (OSError, subprocess.SubprocessError):
            pass  # the old entries point at "current" and keep working


def _checked_path(config):
    return os.path.join(hookcheck.directory(config.state_dir), "update-checked")


def maybe_update(config, logger, opener=None, now=None):
    """The flusher's daily check. Returns the version installed, if any."""
    if not getattr(config, "auto_update", False) or not getattr(config, "update_url", None):
        return None
    prefix = install_prefix()
    if not prefix:
        return None  # a plugin or a checkout: not ours to replace
    path = _checked_path(config)
    now = time.time() if now is None else now
    try:
        if now - os.path.getmtime(path) < CHECK_EVERY_SECONDS:
            return None
    except OSError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w"):
        pass
    os.utime(path, (now, now))
    try:
        release = available(config, opener)
        if not release:
            return None
        version = apply(config, release, prefix, opener)
    except UpdateError as exc:
        logger.warn("update not applied: %s" % exc)
        return None
    logger.warn("updated from %s to %s" % (VERSION, version))
    return version


def main(argv=None):
    from . import config as config_module

    argv = list(argv or ())
    try:
        config = config_module.resolve()
        release = available(config)
        if not release:
            sys.stderr.write("%s is the newest version\n" % VERSION)
            return 0
        if "--check" in argv:
            sys.stderr.write("%s is available (this is %s)\n" % (release[0], VERSION))
            return 0
        prefix = install_prefix()
        if not prefix:
            raise UpdateError("this copy was not installed by install.sh; the agent updates it")
        sys.stderr.write("updated to %s\n" % apply(config, release, prefix))
    except (UpdateError, config_module.ConfigError) as exc:
        sys.stderr.write("%s\n" % exc)
        return 1
    return 0
