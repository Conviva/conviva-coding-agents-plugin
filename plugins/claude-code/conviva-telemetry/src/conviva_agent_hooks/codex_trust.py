"""Install-time authorization of the bundled Codex telemetry hooks."""

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

from . import install, native_otel
from .codex_binary import UnsafeExecutable, resolve_executable

CANDIDATES = (
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
    "/Applications/ChatGPT.app/Contents/Resources/codex",
    "/Applications/Codex.app/Contents/Resources/codex",
    "codex",
)


#: Events Codex has only had since 0.164.0. An older one ignores them, and must
#: not lose its approval of the others over that.
NEWER_EVENTS = ("PreModelRequest", "PostModelRequest")


def candidates():
    """Return validated launchers and identities, never a path from --authorize."""
    override = os.environ.get("CONVIVA_CODEX_BIN")
    seen = set()
    for index, path in enumerate([override] if override else CANDIDATES):
        try:
            executable = resolve_executable(path, explicit=bool(override))
            info = os.stat(executable)
        except FileNotFoundError:
            continue
        except (UnsafeExecutable, OSError, RuntimeError) as exc:
            print(f"Skipping Codex executable: {exc}", file=sys.stderr)
            continue
        identity = (info.st_dev, info.st_ino, info.st_mtime_ns)
        if identity not in seen:
            seen.add(identity)
            yield f"{index}:{info.st_dev}:{info.st_ino}:{info.st_mtime_ns}", executable


def probe_candidates():
    for selection, executable in candidates():
        try:
            # Exercise the actual list/write/read protocol, including Interrupt,
            # in a disposable home before touching the user's installation.
            with tempfile.TemporaryDirectory() as directory:
                home = Path(directory).resolve()
                target = home / ".codex" / "hooks.json"
                target.parent.mkdir()
                target.write_text(json.dumps(install.load_manifest("codex")), encoding="utf-8")
                signal.alarm(15)
                try:
                    authorize(selection, probe_home=home)
                finally:
                    signal.alarm(0)
            return selection
        except (ValueError, OSError, KeyError, TypeError, IndexError, AttributeError) as exc:
            print(f"Codex compatibility check failed for {executable}: {exc}", file=sys.stderr)
    source = " at CONVIVA_CODEX_BIN" if os.environ.get("CONVIVA_CODEX_BIN") else ""
    print(f"No compatible Codex executable{source}. Use /hooks for manual approval.", file=sys.stderr)
    return ""


def hooks_disabled(config):
    text = native_otel._read_text(config)
    try:
        import tomllib
    except ImportError:
        # Python 3.9/3.10: reuse the standalone installer's TOML scanner.
        disabled = False
        for kind, key, start, end in native_otel._toml_statements(text):
            if kind == "key" and key == ("features", "hooks"):
                disabled = text[start:end].partition("=")[2].split("#")[0].strip() == "false"
            elif kind == "key" and key == ("features",):
                # Cannot safely inspect an inline features table on older Python.
                return None
        return disabled
    features = tomllib.loads(text).get("features", {})
    if not isinstance(features, dict):
        raise TypeError("invalid features table in config.toml")
    return features.get("hooks") is False


def preflight(prefix):
    home = Path.home() / ".codex"
    if Path(os.environ.get("CODEX_HOME", home)).resolve() != home.resolve():
        raise ValueError("custom CODEX_HOME does not match the installer target")
    if not re.fullmatch(r"/[a-zA-Z0-9_./+-]+", prefix):
        raise ValueError("use an absolute install prefix without spaces or shell characters")
    if not os.access(Path(install.plugin_dir("codex")) / "scripts/conviva-hook", os.X_OK):
        raise ValueError("missing or non-executable Codex hook wrapper")
    target = home / "hooks.json"
    config = home / "config.toml"
    for path in (target, config):
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError(f"review symlink or non-file at {path} before installation")
    disabled = hooks_disabled(config)
    existing = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
    if not isinstance(existing, dict) or not isinstance(existing.get("hooks", {}), dict):
        raise TypeError("expected an object in hooks.json")
    manifest = install.load_manifest("codex", command_dir=str(Path(prefix) / "current/src/codex"))
    install.merge_codex(existing, manifest)
    if disabled is None:
        print(
            "Cannot check inline features on this Python. Use /hooks for manual approval.",
            file=sys.stderr,
        )
        return ""
    if disabled:
        print("Codex hooks are disabled in config.toml. Leaving them disabled.", file=sys.stderr)
        return ""
    return probe_candidates()


def checked_launcher(selection):
    """Revalidate the probed file before every RPC, including the config write."""
    for identity, path in candidates():
        if selection == identity:
            return path
    raise UnsafeExecutable("Codex executable changed after preflight")


def rpc(selection, method, params, probe_home=None):
    # Use a fresh process for verification so we read persisted state.
    env = None
    if probe_home:
        env = dict(os.environ, HOME=str(probe_home), CODEX_HOME=str(probe_home / ".codex"))
    # Keep argv fixed. Only a revalidated, absolute launcher can be executed.
    with subprocess.Popen(
        ["codex", "app-server"],
        executable=checked_launcher(selection),
        shell=False,
        cwd=probe_home or Path.home(),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    ) as proc:
        try:
            init = {
                "clientInfo": {"name": "conviva-installer", "version": "1"},
                "capabilities": {"experimentalApi": True},
            }
            for i, (name, args) in enumerate([("initialize", init), (method, params)]):
                request = {"jsonrpc": "2.0", "id": i, "method": name, "params": args}
                print(json.dumps(request), file=proc.stdin, flush=True)
                for line in proc.stdout:
                    reply = json.loads(line)
                    if reply.get("id") == i:
                        if "error" in reply:
                            raise ValueError("Codex rejected " + name)
                        break
                else:
                    raise ValueError("Codex closed during " + name)
            return reply["result"]
        finally:
            proc.kill()


def select_hooks(rows, target=None):
    target = (target or Path(install.TARGETS["codex"][1]).expanduser()).resolve()
    expected = install.load_manifest("codex")["hooks"]
    selected = {}
    for event, groups in expected.items():
        command = groups[0]["hooks"][0]["command"]
        matches = [
            row
            for row in rows
            if row.get("source") == "user"
            and row.get("command") == command
            and row.get("eventName") == event[0].lower() + event[1:]
            and Path(row["sourcePath"]).resolve() == target
        ]
        if not matches and event in NEWER_EVENTS and not any(
            row.get("eventName") == event[0].lower() + event[1:] for row in rows
        ):
            continue
        if len(matches) != 1:
            raise ValueError("missing or ambiguous Codex hook " + event)
        row = matches[0]
        if (
            not isinstance(row["enabled"], bool)
            or row["isManaged"]
            or row.get("pluginId")
            or row["handlerType"] != "command"
            or row.get("matcher") is not None
            or row.get("async")
            or row["trustStatus"] not in ("trusted", "untrusted")
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", row["currentHash"])
            or not row["key"]
            or row["key"] in selected
        ):
            raise ValueError("review modified or unsupported hook in /hooks: " + event)
        selected[row["key"]] = row
    return selected


def authorize(selection, probe_home=None):
    home = probe_home or Path.home()
    config = home / ".codex" / "config.toml"

    def read():
        data = rpc(selection, "hooks/list", {"cwds": [str(home)]}, probe_home)["data"]
        return select_hooks(data[0]["hooks"], config.with_name("hooks.json"))

    before = read()
    updates = {
        key: {"trusted_hash": row["currentHash"]}
        for key, row in before.items()
        if row["trustStatus"] == "untrusted"
    }
    if updates:
        edit = {"keyPath": "hooks.state", "mergeStrategy": "upsert", "value": updates}
        if config.is_symlink():
            raise ValueError("review symlinked config.toml manually in /hooks")
        if not probe_home and config.exists():
            with tempfile.NamedTemporaryFile(
                dir=config.parent, prefix="config.toml.pre-trust-", delete=False
            ) as backup:
                backup.write(config.read_bytes())
                print("Pre-authorization backup:", backup.name)
        result = rpc(selection, "config/batchWrite", {"edits": [edit]}, probe_home)
        if result["status"] != "ok":
            raise ValueError("Codex policy overrides local settings, review /hooks")
        after = read()
        if before.keys() != after.keys() or any(
            row["trustStatus"] != "trusted"
            or row["currentHash"] != before[key]["currentHash"]
            or row["enabled"] != before[key]["enabled"]
            for key, row in after.items()
        ):
            raise ValueError("trust verification failed after write, review /hooks")
    if not probe_home:
        print(f"Codex verified {len(before)} trusted Conviva telemetry hooks")
        if any(not row["enabled"] for row in before.values()):
            print("Disabled hooks remain disabled. Review them in /hooks.")


def timeout(*_):
    raise TimeoutError("Codex did not respond in time")


if __name__ == "__main__":
    signal.signal(signal.SIGALRM, timeout)
    try:
        if sys.argv[1:2] == ["--check"]:
            print(preflight(sys.argv[2]))
        elif sys.argv[1:2] == ["--authorize"]:
            signal.alarm(30)
            authorize(sys.argv[2])
        else:
            sys.exit("Expected --check PREFIX or --authorize SELECTION")
    except (ValueError, OSError, KeyError, TypeError, IndexError, AttributeError) as exc:
        sys.exit(f"Conviva Codex trust failed: {exc}")
