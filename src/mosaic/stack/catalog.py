"""Deterministic loader for the local versioned Recipe Catalog."""

from __future__ import annotations

from importlib import resources
from pathlib import Path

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


def load_recipes(catalog_dir: Path | None = None) -> list[Recipe]:
    """Load and validate all YAML recipe files deterministically sorted by `recipe_id`.

    Raises FileNotFoundError if an explicit `catalog_dir` does not exist, and
    ValueError if duplicate `recipe_id` entries are present.
    """
    explicit = catalog_dir is not None
    target = Path(catalog_dir) if explicit else default_recipes_dir()
    if not target.is_dir():
        if explicit:
            raise FileNotFoundError(f"Recipe catalog directory not found: {target}")
        return []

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
