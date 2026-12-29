"""Deterministic loader for the local versioned Recipe Catalog and component records."""

from __future__ import annotations

from importlib import resources
from pathlib import Path
from typing import Any

import yaml

from mosaic.stack.models import Recipe


def default_recipes_dir() -> Path:
    """Return the bundled or repository `recipes/models/` directory."""
    pkg_dir = Path(str(resources.files("mosaic.stack"))) / "_recipes" / "models"
    if pkg_dir.is_dir():
        return pkg_dir
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "recipes" / "models"
        if candidate.is_dir():
            return candidate
    return Path("recipes") / "models"


def _resolve_catalog_root(models_or_root: Path) -> Path:
    if (models_or_root / "models").is_dir():
        return models_or_root
    if models_or_root.name == "models" and models_or_root.parent.is_dir():
        return models_or_root.parent
    return models_or_root


def load_component_catalog(catalog_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    """Load framework/platform/library component YAML records adjacent to `models/`."""
    target = Path(catalog_dir) if catalog_dir is not None else default_recipes_dir()
    root = _resolve_catalog_root(target)
    components: dict[str, dict[str, Any]] = {"frameworks": {}, "platforms": {}, "libraries": {}}
    for section, id_key in (
        ("frameworks", "framework_id"),
        ("platforms", "platform_id"),
        ("libraries", "library_id"),
    ):
        sec_dir = root / section
        if not sec_dir.is_dir():
            continue
        for path in sorted(sec_dir.glob("*.yaml")):
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get(id_key):
                components[section][str(raw[id_key])] = raw
    return components


def load_recipes(catalog_dir: Path | None = None) -> list[Recipe]:
    """Load and validate all YAML recipe files deterministically sorted by `recipe_id`.

    Accepts either the `models/` directory or the catalog root containing `models/`.
    Raises FileNotFoundError if an explicit `catalog_dir` does not exist, and
    ValueError if duplicate `recipe_id` entries are present.
    """
    explicit = catalog_dir is not None
    raw_target = Path(catalog_dir) if explicit else default_recipes_dir()
    if not raw_target.is_dir():
        if explicit:
            raise FileNotFoundError(f"Recipe catalog directory not found: {raw_target}")
        return []

    target = (raw_target / "models") if (raw_target / "models").is_dir() else raw_target
    recipes: list[Recipe] = []
    seen_ids: dict[str, Path] = {}
    for path in sorted(target.glob("*.yaml")):
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"Recipe file '{path}' must contain a YAML mapping.")
        recipe = Recipe.model_validate(raw)
        if recipe.recipe_id in seen_ids:
            raise ValueError(
                f"Duplicate recipe_id '{recipe.recipe_id}' in '{seen_ids[recipe.recipe_id]}' and '{path}'."
            )
        seen_ids[recipe.recipe_id] = path
        recipes.append(recipe)
    return sorted(recipes, key=lambda r: r.recipe_id)
