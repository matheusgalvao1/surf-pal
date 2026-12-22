"""Settings and saved surf spots.

Everything is environment driven so the server can run from any directory:

* ``SURF_PAL_PROVIDER``  - forecast provider: ``stormglass`` (default) or ``openmeteo``.
* ``STORMGLASS_API_KEY`` - required when the provider is Stormglass.
* ``SURF_PAL_TIMEZONE``  - default IANA timezone for tool output (default ``UTC``).
* ``SURF_PAL_UNITS``     - default unit system: ``metric``, ``imperial`` or ``surf``.
* ``SURF_PAL_SOURCE``    - default model selection (provider-specific; ``all`` by default).
* ``SURF_PAL_SPOTS_FILE``- path to a JSON file of named spots (legacy, no profile).
* ``SURF_PAL_PROFILES_DIR`` - root directory for per-profile spot storage; a
  ``profile_id`` stores its spots at ``<root>/<profile_id>/spots.json``.
* ``SURF_PAL_ALLOW_REFRESH`` - set ``0`` to ignore ``refresh=true`` and use
  normal cache lookup (default ``1``).
* ``SURF_PAL_DAILY_CALL_BUDGET`` - persistent daily outbound quota-unit budget
  for Open-Meteo including retries (default ``9000``; ``0`` disables).
* ``SURF_PAL_CACHE_TTL`` - seconds to reuse identical API responses.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_SOURCE = "all"
DEFAULT_PROVIDER = "stormglass"
DEFAULT_TIMEZONE = "UTC"
DEFAULT_UNITS = "metric"
DEFAULT_DAILY_CALL_BUDGET = 9000
DEFAULT_IDEAL_HEIGHT_M = (0.8, 2.5)
DEFAULT_IDEAL_PERIOD_S = (8.0, 14.0)


def _project_root() -> Path:
    """Best-effort project root for a src/ layout, falling back to cwd."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").is_file():
            return parent
    return Path.cwd()


def load_dotenv() -> None:
    """Load ``.env`` from the cwd or the project root without overriding real env vars."""
    for candidate in (Path.cwd() / ".env", _project_root() / ".env"):
        if not candidate.is_file():
            continue
        for line in candidate.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            if key.startswith("export "):
                key = key.removeprefix("export ").strip()
            value = value.strip().strip('"').strip("'")
            os.environ.setdefault(key, value)
        return


def get_setting(name: str, default: str) -> str:
    value = os.environ.get(name, "").strip()
    return value or default


def get_default_timezone() -> str:
    return get_setting("SURF_PAL_TIMEZONE", DEFAULT_TIMEZONE)


def get_default_units() -> str:
    return get_setting("SURF_PAL_UNITS", DEFAULT_UNITS).lower()


def get_default_source() -> str:
    return get_setting("SURF_PAL_SOURCE", DEFAULT_SOURCE)


def get_provider_name() -> str:
    return get_setting("SURF_PAL_PROVIDER", DEFAULT_PROVIDER).lower()


def get_default_spot(profile_id: str | None = None) -> str | None:
    """Spot used when a tool is called without coordinates.

    With no profile id, ``SURF_PAL_DEFAULT_SPOT`` wins, then the ``default``
    field of the legacy spot file. A profile only uses its own file default:
    the global environment variable and other profiles never leak into it.
    """
    if profile_id is not None:
        return file_default_spot(spots_path(profile_id))
    env = os.environ.get("SURF_PAL_DEFAULT_SPOT", "").strip()
    if env:
        return env
    return file_default_spot()


def geocoder_url() -> str:
    """Nominatim-compatible geocoder base URL (keyless by default)."""
    return get_setting("SURF_PAL_GEOCODER_URL", "https://nominatim.openstreetmap.org").rstrip("/")


def contact_email() -> str | None:
    """Optional contact appended to the OSM User-Agent, as their policy asks."""
    value = os.environ.get("SURF_PAL_CONTACT_EMAIL", "").strip()
    return value or None


def geocoder_disabled() -> bool:
    """True when name resolution should stay offline."""
    raw = os.environ.get("SURF_PAL_DISABLE_GEOCODER", "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


_PROFILE_ID = re.compile(r"^[0-9]{1,20}$")


def validate_profile_id(profile_id: str) -> str:
    """Validate an internal profile id (Telegram user ids are numeric).

    Only digits are accepted so the id can never traverse outside the profiles
    root or collide with another profile's directory.
    """
    value = str(profile_id).strip()
    if not _PROFILE_ID.fullmatch(value):
        raise ValueError("Invalid profile_id: expected 1-20 digits (a numeric Telegram user id).")
    return value


def profiles_root() -> Path | None:
    """Root directory for profile-scoped spot storage, if configured."""
    raw = os.environ.get("SURF_PAL_PROFILES_DIR", "").strip()
    return Path(raw).expanduser() if raw else None


def allow_refresh() -> bool:
    """False when hosts disable model/user-triggered ``refresh=true``."""
    raw = os.environ.get("SURF_PAL_ALLOW_REFRESH", "").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def get_daily_call_budget() -> int:
    """Persistent UTC-day Open-Meteo outbound budget; 0 disables."""
    raw = get_setting("SURF_PAL_DAILY_CALL_BUDGET", str(DEFAULT_DAILY_CALL_BUDGET))
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_DAILY_CALL_BUDGET


def spots_path(profile_id: str | None = None) -> Path:
    """Where the spot file lives.

    With a ``profile_id``: ``<SURF_PAL_PROFILES_DIR>/<profile_id>/spots.json``.
    Without one: legacy order ``SURF_PAL_SPOTS_FILE``,
    ``~/.config/surf-pal/spots.json``, then ``./spots.json``.
    """
    if profile_id is not None:
        root = profiles_root()
        if root is None:
            raise ValueError(
                "SURF_PAL_PROFILES_DIR is not set; cannot use profile_id for spot storage."
            )
        return root / validate_profile_id(profile_id) / "spots.json"
    explicit = os.environ.get("SURF_PAL_SPOTS_FILE", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    user_config = Path.home() / ".config" / "surf-pal" / "spots.json"
    if user_config.is_file():
        return user_config
    return Path.cwd() / "spots.json"


@dataclass(frozen=True)
class Spot:
    """A surf break the agent can refer to by name."""

    name: str
    lat: float
    lng: float
    aliases: tuple[str, ...] = ()
    facing_degrees: float | None = None
    offshore_wind_from: float | None = None
    ideal_swell_height_m: tuple[float, float] = DEFAULT_IDEAL_HEIGHT_M
    ideal_swell_period_s: tuple[float, float] = DEFAULT_IDEAL_PERIOD_S
    notes: str = ""

    @property
    def offshore_from(self) -> float | None:
        """Direction an offshore wind blows from.

        Uses the explicit setting when present, otherwise the inverse of the
        direction the break faces (a break facing east gets offshore wind from west).
        """
        if self.offshore_wind_from is not None:
            return self.offshore_wind_from
        if self.facing_degrees is not None:
            return (self.facing_degrees + 180.0) % 360.0
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "aliases": list(self.aliases),
            "lat": self.lat,
            "lng": self.lng,
            "facing_degrees": self.facing_degrees,
            "offshore_wind_from": self.offshore_from,
            "ideal_swell_height_m": list(self.ideal_swell_height_m),
            "ideal_swell_period_s": list(self.ideal_swell_period_s),
            "notes": self.notes,
        }


def _as_pair(value: Any, fallback: tuple[float, float]) -> tuple[float, float]:
    """Accept ``[low, high]`` or ``{"min": x, "max": y}``."""
    if isinstance(value, dict):
        low, high = value.get("min"), value.get("max")
    elif isinstance(value, (list, tuple)) and len(value) == 2:
        low, high = value
    else:
        return fallback
    try:
        low_f, high_f = float(low), float(high)
    except (TypeError, ValueError):
        return fallback
    return (low_f, high_f) if low_f < high_f else (high_f, low_f)


SPOT_KEYS = frozenset(
    {
        "name",
        "lat",
        "lng",
        "aliases",
        "facing_degrees",
        "offshore_wind_from",
        "ideal_swell_height_m",
        "ideal_swell_period_s",
        "notes",
    }
)


def _spot_from_mapping(name: str, raw: dict[str, Any]) -> Spot:
    unknown = sorted(set(raw) - SPOT_KEYS)
    if unknown:
        raise ValueError(f"spots.json: spot '{name}' has unknown keys: {', '.join(unknown)}")
    if "lat" not in raw or "lng" not in raw:
        raise ValueError(f"spots.json: spot '{name}' needs 'lat' and 'lng'")
    aliases = raw.get("aliases") or ()
    if isinstance(aliases, str):
        aliases = (aliases,)
    return Spot(
        name=str(raw.get("name") or name),
        lat=float(raw["lat"]),
        lng=float(raw["lng"]),
        aliases=tuple(str(a).lower() for a in aliases),
        facing_degrees=raw.get("facing_degrees"),
        offshore_wind_from=raw.get("offshore_wind_from"),
        ideal_swell_height_m=_as_pair(raw.get("ideal_swell_height_m"), DEFAULT_IDEAL_HEIGHT_M),
        ideal_swell_period_s=_as_pair(raw.get("ideal_swell_period_s"), DEFAULT_IDEAL_PERIOD_S),
        notes=str(raw.get("notes") or ""),
    )


def load_spots(path: Path | None = None) -> dict[str, Spot]:
    """Load saved spots, keyed by lower-case name *and* alias.

    A missing file is not an error: the agent simply works with lat/lng.
    """
    path = path or spots_path()
    spots: dict[str, Spot] = {}
    for key, value in _entries(spots_document(path)).items():
        if not isinstance(value, dict):
            raise ValueError(f"{path}: spot '{key}' must be an object")
        spot = _spot_from_mapping(str(key).lower(), value)
        spots[str(key).lower()] = spot
        for alias in spot.aliases:
            spots[alias] = spot
    return spots


_SLUG = re.compile(r"[^a-z0-9]+")


def slugify(text: str) -> str:
    """Turn a display name into a file key: 'Praia do Rosa' -> 'praia-do-rosa'."""
    return _SLUG.sub("-", text.strip().lower()).strip("-") or "spot"


def spots_document(path: Path | None = None) -> dict[str, Any]:
    """Read the raw spot document (``{"spots": {...}, "default": "..."}``)."""
    path = path or spots_path()
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: invalid JSON ({exc.msg} at line {exc.lineno})") from exc
    except OSError as exc:
        raise ValueError(f"{path}: could not read ({exc})") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: expected an object at the top level")
    return raw


def _entries(document: dict[str, Any]) -> dict[str, Any]:
    """The ``spots`` mapping, tolerating older files that are a bare mapping."""
    entries = document.get("spots")
    if isinstance(entries, dict):
        return entries
    return {key: value for key, value in document.items() if isinstance(value, dict)}


def file_default_spot(path: Path | None = None) -> str | None:
    value = spots_document(path).get("default")
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip().lower()


def _write_document(document: dict[str, Any], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        tmp.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        raise ValueError(f"Could not write {path}: {exc}") from exc
    return path


def save_spot_to_file(
    spot: Spot,
    key: str,
    *,
    make_default: bool = False,
    path: Path | None = None,
) -> Path:
    """Create or update a spot in the file, optionally making it the default."""
    path = path or spots_path()
    document = dict(spots_document(path))
    entries = dict(_entries(document))
    record: dict[str, Any] = {
        "name": spot.name,
        "lat": spot.lat,
        "lng": spot.lng,
        "aliases": list(spot.aliases),
        "facing_degrees": spot.facing_degrees,
        "offshore_wind_from": spot.offshore_wind_from,
        "ideal_swell_height_m": list(spot.ideal_swell_height_m),
        "ideal_swell_period_s": list(spot.ideal_swell_period_s),
        "notes": spot.notes,
    }
    entries[key] = {
        field: value
        for field, value in record.items()
        if value not in (None, [], "") or field in {"name", "lat", "lng"}
    }
    document["spots"] = entries
    if make_default:
        document["default"] = key
    return _write_document(document, path)


def set_file_default(key: str, path: Path | None = None) -> Path:
    path = path or spots_path()
    document = dict(spots_document(path))
    entries = _entries(document)
    if key not in entries:
        known = ", ".join(sorted(entries)) or "none"
        raise ValueError(f"Unknown spot '{key}'. Saved spots: {known}.")
    document["spots"] = entries
    document["default"] = key
    return _write_document(document, path)


def resolve_spot_key(name: str, path: Path | None = None) -> tuple[str, Spot]:
    """Find the file key (and spot) for a name or alias."""
    path = path or spots_path()
    target = name.strip().lower()
    spots = load_spots(path)
    spot = spots.get(target)
    if spot is None:
        known = sorted({item.name for item in spots.values()}) or "none"
        raise ValueError(
            f"Unknown spot '{name}'. Saved spots: {known}. Use list_spots to see them."
        )
    for key, raw in _entries(spots_document(path)).items():
        aliases = raw.get("aliases") or []
        if isinstance(aliases, str):
            aliases = [aliases]
        if str(key).lower() == target or target in {str(a).lower() for a in aliases}:
            return str(key).lower(), spot
    return slugify(spot.name), spot
