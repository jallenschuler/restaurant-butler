"""Restaurant catalogs (human-maintained lists of favorite restaurants).

Catalog files live under ``catalogs/*.yaml`` and provide stable IDs for
restaurants so quests/snipes can reference them like:

    - ref: rolf-and-daughters

This reduces copy/paste and keeps URLs consistent.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

CATALOGS_DIR = Path("catalogs")


@dataclass(frozen=True)
class CatalogRestaurant:
    catalog: str  # filename stem, e.g. "nashville"
    id: str
    name: str
    url: str
    default_seating_preference: str = ""


class CatalogRegistry:
    """In-memory registry of restaurants across all catalog files."""

    def __init__(self) -> None:
        self._by_id: dict[str, CatalogRestaurant] = {}
        self._by_catalog_id: dict[tuple[str, str], CatalogRestaurant] = {}

    @property
    def size(self) -> int:
        return len(self._by_id)

    def add(self, r: CatalogRestaurant, *, source: str) -> None:
        if r.id in self._by_id:
            existing = self._by_id[r.id]
            raise ValueError(
                "Duplicate catalog restaurant id "
                f"{r.id!r} in {source} (already defined in {existing.catalog})"
            )
        self._by_id[r.id] = r
        self._by_catalog_id[(r.catalog, r.id)] = r

    def resolve(self, ref: str) -> CatalogRestaurant:
        """Resolve a reference string to a catalog restaurant.

        Supported forms:
          - ``rolf-and-daughters`` (id unique across all catalogs)
          - ``nashville:rolf-and-daughters`` (explicit catalog)
          - ``nashville/rolf-and-daughters`` (explicit catalog)
        """
        ref = ref.strip()
        if not ref:
            raise ValueError("Empty restaurant ref")

        catalog: str | None = None
        rid = ref

        if ":" in ref:
            catalog, rid = ref.split(":", 1)
        elif "/" in ref:
            catalog, rid = ref.split("/", 1)

        if catalog:
            key = (catalog, rid)
            if key in self._by_catalog_id:
                return self._by_catalog_id[key]
            raise KeyError(f"Unknown restaurant ref {ref!r} (no entry {key!r})")

        if rid in self._by_id:
            return self._by_id[rid]

        raise KeyError(f"Unknown restaurant ref {ref!r}")


def load_catalogs(catalogs_dir: Path = CATALOGS_DIR) -> CatalogRegistry:
    """Load all catalog YAML files under *catalogs_dir* into a registry."""
    reg = CatalogRegistry()
    if not catalogs_dir.exists():
        logger.info("Catalogs directory not found: %s (no catalog refs will resolve)", catalogs_dir)
        return reg

    paths = sorted(catalogs_dir.glob("*.yaml")) + sorted(catalogs_dir.glob("*.yml"))
    for path in paths:
        try:
            with open(path) as f:
                raw = yaml.safe_load(f) or {}
        except Exception as e:
            raise ValueError(f"Failed to parse catalog file {path}: {e}") from e

        if not isinstance(raw, dict):
            raise ValueError(f"Catalog file must be a mapping: {path}")

        restaurants = raw.get("restaurants", [])
        if restaurants is None:
            restaurants = []
        if not isinstance(restaurants, list):
            raise ValueError(f"Catalog {path} field 'restaurants' must be a list")

        catalog_name = path.stem
        for entry in restaurants:
            if not isinstance(entry, dict):
                raise ValueError(f"Catalog {path} restaurant entry must be a mapping: {entry!r}")

            rid = (entry.get("id") or "").strip()
            name = (entry.get("name") or "").strip()
            url = (entry.get("url") or "").strip()
            default_seating = (entry.get("default_seating_preference") or "").strip()

            if not rid or not name or not url:
                raise ValueError(
                    f"Catalog {path} restaurant entries require id/name/url; got: {entry!r}"
                )

            reg.add(
                CatalogRestaurant(
                    catalog=catalog_name,
                    id=rid,
                    name=name,
                    url=url,
                    default_seating_preference=default_seating,
                ),
                source=str(path),
            )

    if reg.size:
        logger.info("Loaded %d catalog restaurant(s) from %s", reg.size, catalogs_dir)
    return reg


def merge_restaurant_ref(entry: dict, reg: CatalogRegistry) -> dict:
    """Merge a restaurant mapping that may contain a ``ref`` key.

    - If ``ref`` is present, pulls name/url (and default seating preference)
      from the catalog and applies any overrides from the entry.
    - Returns a new dict with ``ref`` removed.
    """
    if "ref" not in entry:
        return dict(entry)

    ref = entry.get("ref")
    if not isinstance(ref, str):
        raise ValueError(f"Restaurant ref must be a string, got: {ref!r}")

    base = reg.resolve(ref)

    merged: dict = {
        "name": base.name,
        "url": base.url,
    }
    if base.default_seating_preference:
        merged["seating_preference"] = base.default_seating_preference

    # Apply overrides from entry, excluding the ref itself
    for k, v in entry.items():
        if k == "ref":
            continue
        merged[k] = v

    return merged

