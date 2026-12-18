"""ConfigStore — unified persistence for params/secrets with spill-to-disk.

Small values (< 1 MB) stay inline in JSON.
Large values (>= 1 MB) are written to sidecar files with a $ref pointer in JSON.

Sidecar naming: {json_stem}__{sanitized_key}.dat (params) or .dat.enc (secrets).
"""

import json
import logging
import re
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Set

try:
    import fcntl  # POSIX advisory file locking (Linux/macOS)
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

from core.config_value import ConfigValue

logger = logging.getLogger(__name__)

_SIDECAR_MARKER = "$type"
_SIDECAR_TYPE = "spilled"


def _sanitize_key(key: str) -> str:
    """Sanitize a key name for use in sidecar filenames."""
    return re.sub(r'[^a-zA-Z0-9_]', '_', key)


def _sidecar_path(json_path: Path, key: str, encrypted: bool = False) -> Path:
    """Build sidecar file path for a given JSON file and key."""
    stem = json_path.stem
    ext = ".dat.enc" if encrypted else ".dat"
    return json_path.parent / f"{stem}__{_sanitize_key(key)}{ext}"


class ConfigStore:
    """Unified persistence for params/secrets with spill-to-disk."""

    # (path, kind) -> (mtime_ns, values). Every ${...} resolution loads the
    # params/secrets stores; without this each expression in a chain re-read
    # AND re-decrypted the files from disk. A stat per load revalidates; a
    # save invalidates explicitly. Bounded: config files are few (global +
    # per-user + per-conv), but clear defensively past 256 entries.
    # mtime alone cannot tell two writes in the same coarse filesystem tick
    # apart, so a load that read the file before a concurrent save could
    # re-cache stale content under the new mtime. Each save bumps the path's
    # generation, and a load only caches when no save happened since its stat.
    _cache: Dict[tuple, tuple] = {}
    _cache_gen: Dict[str, int] = {}
    _cache_lock = threading.Lock()

    @staticmethod
    def _cache_get(path: Path, kind: str):
        key = (str(path), kind)
        with ConfigStore._cache_lock:
            gen = ConfigStore._cache_gen.get(str(path), 0)
            try:
                mtime_ns = path.stat().st_mtime_ns
            except OSError:
                return None, None
            entry = ConfigStore._cache.get(key)
            if entry is not None and entry[0] == mtime_ns:
                # Shallow copy: callers mutate the mapping (e.g.
                # atomic_increment_param) before saving it back.
                return dict(entry[1]), mtime_ns
        return None, (mtime_ns, gen)

    @staticmethod
    def _cache_put(path: Path, kind: str, stamp, values) -> None:
        if stamp is None:
            return
        mtime_ns, gen = stamp
        with ConfigStore._cache_lock:
            if ConfigStore._cache_gen.get(str(path), 0) != gen:
                return  # saved since this load's stat: content may be stale
            if len(ConfigStore._cache) > 256:
                ConfigStore._cache.clear()
            ConfigStore._cache[(str(path), kind)] = (mtime_ns, dict(values))

    @staticmethod
    def _cache_invalidate(path: Path) -> None:
        with ConfigStore._cache_lock:
            ConfigStore._cache_gen[str(path)] = ConfigStore._cache_gen.get(str(path), 0) + 1
            ConfigStore._cache.pop((str(path), "params"), None)
            ConfigStore._cache.pop((str(path), "secrets"), None)

    @staticmethod
    def load_params(path: Path) -> Dict[str, ConfigValue]:
        """Load JSON, resolve $ref sidecars into ConfigValue objects."""
        if not path.exists():
            return {}
        cached, stamp = ConfigStore._cache_get(path, "params")
        if cached is not None:
            return cached
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            logger.warning(f"Failed to load params from {path}: {e}")
            return {}

        result = {}
        for key, value in raw.items():
            if isinstance(value, dict) and value.get(_SIDECAR_MARKER) == _SIDECAR_TYPE:
                ref_file = path.parent / value["$ref"]
                if ref_file.exists():
                    data = ref_file.read_bytes()
                    result[key] = ConfigValue(data=data)
                else:
                    logger.warning(f"Sidecar file missing for key '{key}': {ref_file}")
                    result[key] = ConfigValue(value="")
            else:
                result[key] = ConfigValue(value=str(value))
        ConfigStore._cache_put(path, "params", stamp, result)
        return result

    @staticmethod
    def save_params(path: Path, data: Dict[str, ConfigValue]) -> None:
        """Save JSON, spill large values to sidecar files, cleanup orphans."""
        path.parent.mkdir(parents=True, exist_ok=True)
        json_data = {}
        valid_sidecars: Set[str] = set()

        for key, cv in data.items():
            if cv.is_large:
                sidecar = _sidecar_path(path, key, encrypted=False)
                sidecar.write_bytes(cv.as_bytes())
                valid_sidecars.add(sidecar.name)
                json_data[key] = {
                    "$ref": sidecar.name,
                    "size": cv.size,
                    _SIDECAR_MARKER: _SIDECAR_TYPE,
                }
            else:
                json_data[key] = str(cv)

        path.write_text(
            json.dumps(json_data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        ConfigStore._cache_invalidate(path)
        ConfigStore._cleanup_sidecars(path, valid_sidecars)

    @staticmethod
    @contextmanager
    def _write_lock(path: Path):
        """Exclusive advisory lock on a sidecar ``.lock`` file for a
        read-modify-write of ``path``. Process- and thread-safe on POSIX
        (each open() is its own lock holder); without ``fcntl`` it degrades
        to no lock."""
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.with_name(path.name + ".lock")
        with open(lock_path, "w") as lock_f:
            if fcntl is not None:
                fcntl.flock(lock_f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(lock_f, fcntl.LOCK_UN)

    @staticmethod
    def set_param(path: Path, key: str, value: Any) -> None:
        """Set one param without losing a concurrent writer's keys: the
        load-modify-save runs under the file's write lock."""
        with ConfigStore._write_lock(path):
            data = ConfigStore.load_params(path)
            data[key] = ConfigValue(value=value)
            ConfigStore.save_params(path, data)

    @staticmethod
    def atomic_increment_param(path: Path, key: str, delta: float,
                               default: float = 0.0) -> float:
        """Atomically read-add-write a numeric param; return the new value.

        The whole read-modify-write runs under the file's write lock, so
        concurrent writers (e.g. an executeScript task with
        ``max_instances`` > 1 incrementing a shared budget counter) cannot
        lose updates.
        """
        with ConfigStore._write_lock(path):
            data = ConfigStore.load_params(path)
            try:
                current = float(str(data[key])) if key in data else float(default)
            except (TypeError, ValueError):
                current = float(default)
            new_value = current + float(delta)
            data[key] = ConfigValue(value=str(new_value))
            ConfigStore.save_params(path, data)
            return new_value

    @staticmethod
    def load_secrets(path: Path) -> Dict[str, ConfigValue]:
        """Load JSON, decrypt, resolve $ref sidecars."""
        if not path.exists():
            return {}
        cached, stamp = ConfigStore._cache_get(path, "secrets")
        if cached is not None:
            return cached
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            logger.warning(f"Failed to load secrets from {path}: {e}")
            return {}

        from core.secrets import get_secrets_manager
        sm = get_secrets_manager()

        result = {}
        for key, value in raw.items():
            from core.secret_entries import is_external_secret_raw
            if is_external_secret_raw(value):
                # External entries are materialized by SecretResolver, which
                # applies scope/agent authorization before decrypting locators.
                continue
            if isinstance(value, dict) and value.get(_SIDECAR_MARKER) == _SIDECAR_TYPE:
                ref_file = path.parent / value["$ref"]
                if ref_file.exists():
                    encrypted_bytes = ref_file.read_bytes()
                    try:
                        decrypted = sm.decrypt_bytes(encrypted_bytes)
                        result[key] = ConfigValue(data=decrypted)
                    except Exception as e:
                        logger.warning(f"Failed to decrypt sidecar for key '{key}': {e}")
                        result[key] = ConfigValue(value="")
                else:
                    logger.warning(f"Sidecar file missing for key '{key}': {ref_file}")
                    result[key] = ConfigValue(value="")
            else:
                # Inline encrypted string
                if not isinstance(value, str):
                    logger.warning(
                        "Invalid secret entry '%s': expected encrypted string or sidecar ref",
                        key)
                    result[key] = ConfigValue(value="")
                    continue
                encrypted = value
                try:
                    decrypted = sm.decrypt(encrypted)
                except Exception as e:
                    # Fail loud: a corrupted / wrong-key payload must NOT
                    # be returned as ciphertext to the caller — a
                    # provider would then see `enc:v2:...` as if it were
                    # the API key. Map the entry to an empty string so
                    # downstream code visibly fails on missing creds
                    # rather than silently using a useless secret.
                    logger.warning(
                        "Failed to decrypt secret '%s': %s — dropping value",
                        key, e)
                    decrypted = ""
                result[key] = ConfigValue(value=decrypted)
        ConfigStore._cache_put(path, "secrets", stamp, result)
        return result

    @staticmethod
    def decode_secret_entry(path: Path, key: str, value: Any) -> ConfigValue:
        """Decrypt one local entry without touching sibling secrets."""
        from core.secret_entries import is_external_secret_raw
        from core.secrets import get_secrets_manager

        if is_external_secret_raw(value):
            raise ValueError("external secret entries require SecretResolver")
        sm = get_secrets_manager()
        if isinstance(value, dict) and value.get(_SIDECAR_MARKER) == _SIDECAR_TYPE:
            ref_name = value.get("$ref")
            if not isinstance(ref_name, str) or not ref_name:
                raise ValueError(f"invalid sidecar reference for secret '{key}'")
            ref_file = path.parent / ref_name
            if not ref_file.exists():
                raise ValueError(f"sidecar file missing for secret '{key}'")
            return ConfigValue(data=sm.decrypt_bytes(ref_file.read_bytes()))
        if not isinstance(value, str):
            raise ValueError(f"invalid local secret entry '{key}'")
        return ConfigValue(value=sm.decrypt(value))

    @staticmethod
    def save_secrets(path: Path, data: Dict[str, ConfigValue]) -> None:
        """Save local values while preserving typed external references.

        External entries must be removed with delete_secret_entry or replaced
        with an explicit upsert. This prevents legacy read-modify-write callers
        from silently deleting references they cannot materialize.
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        from core.secrets import get_secrets_manager
        from core.secret_entries import is_external_secret_raw
        sm = get_secrets_manager()

        json_data = {
            key: value
            for key, value in ConfigStore.load_secrets_raw(path).items()
            if is_external_secret_raw(value)
        }
        valid_sidecars: Set[str] = set()

        for key, cv in data.items():
            if cv.is_large:
                sidecar = _sidecar_path(path, key, encrypted=True)
                encrypted_bytes = sm.encrypt_bytes(cv.as_bytes())
                sidecar.write_bytes(encrypted_bytes)
                valid_sidecars.add(sidecar.name)
                json_data[key] = {
                    "$ref": sidecar.name,
                    "size": cv.size,
                    _SIDECAR_MARKER: _SIDECAR_TYPE,
                }
            else:
                json_data[key] = sm.encrypt(cv.as_str())

        path.write_text(
            json.dumps(json_data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        ConfigStore._cache_invalidate(path)
        ConfigStore._cleanup_sidecars(path, valid_sidecars, encrypted=True)

    @staticmethod
    def load_secrets_raw(path: Path) -> Dict[str, Any]:
        """Load raw (encrypted) secret values as strings, for GUI display.

        Returns the encrypted strings as-is (no decryption).
        Large values get a special marker dict instead.
        """
        if not path.exists():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        return raw

    @staticmethod
    def save_secrets_raw(path: Path, data: Dict[str, Any]) -> None:
        """Save raw encrypted secret values for GUI display/edit flows."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        ConfigStore._cache_invalidate(path)

    @staticmethod
    def _referenced_secret_sidecars(data: Dict[str, Any]) -> Set[str]:
        return {
            str(value["$ref"])
            for value in data.values()
            if (isinstance(value, dict)
                and value.get(_SIDECAR_MARKER) == _SIDECAR_TYPE
                and isinstance(value.get("$ref"), str))
        }

    @staticmethod
    def upsert_local_secret(path: Path, key: str, value: ConfigValue) -> None:
        """Store one local secret while preserving external sibling entries."""
        if not key:
            raise ValueError("secret key is required")
        if not isinstance(value, ConfigValue):
            raise TypeError("value must be ConfigValue")
        from core.secrets import get_secrets_manager

        path.parent.mkdir(parents=True, exist_ok=True)
        data = ConfigStore.load_secrets_raw(path)
        sm = get_secrets_manager()
        if value.is_large:
            sidecar = _sidecar_path(path, key, encrypted=True)
            sidecar.write_bytes(sm.encrypt_bytes(value.as_bytes()))
            data[key] = {
                "$ref": sidecar.name,
                "size": value.size,
                _SIDECAR_MARKER: _SIDECAR_TYPE,
            }
        else:
            data[key] = sm.encrypt(value.as_str())
        ConfigStore.save_secrets_raw(path, data)
        ConfigStore._cleanup_sidecars(
            path, ConfigStore._referenced_secret_sidecars(data),
            encrypted=True)

    @staticmethod
    def upsert_external_secret(path: Path, key: str, provider_service: str,
                               locator: Dict[str, Any]) -> None:
        """Store one external reference while preserving local siblings."""
        if not key:
            raise ValueError("secret key is required")
        from core.secret_entries import encode_external_secret_ref

        data = ConfigStore.load_secrets_raw(path)
        data[key] = encode_external_secret_ref(provider_service, locator)
        ConfigStore.save_secrets_raw(path, data)
        ConfigStore._cleanup_sidecars(
            path, ConfigStore._referenced_secret_sidecars(data),
            encrypted=True)

    @staticmethod
    def delete_secret_entry(path: Path, key: str) -> bool:
        """Delete one local or external entry without rewriting other values."""
        data = ConfigStore.load_secrets_raw(path)
        existed = key in data
        data.pop(key, None)
        ConfigStore.save_secrets_raw(path, data)
        ConfigStore._cleanup_sidecars(
            path, ConfigStore._referenced_secret_sidecars(data),
            encrypted=True)
        return existed

    @staticmethod
    def _cleanup_sidecars(path: Path, valid_names: Set[str],
                          encrypted: bool = False) -> int:
        """Remove orphaned sidecar files for the given JSON file."""
        stem = path.stem
        prefix = f"{stem}__"
        ext = ".dat.enc" if encrypted else ".dat"
        cleaned = 0
        try:
            for f in path.parent.iterdir():
                if (f.name.startswith(prefix) and f.name.endswith(ext)
                        and f.name not in valid_names):
                    f.unlink()
                    cleaned += 1
                    logger.debug(f"Cleaned orphan sidecar: {f.name}")
        except Exception as e:
            logger.warning(f"Error cleaning sidecars: {e}")
        return cleaned
