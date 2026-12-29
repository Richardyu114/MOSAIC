"""Deterministic loader for the local versioned Recipe Catalog."""

from __future__ import annotations

from pathlib import Path

import yaml

from mosaic.stack.models import Recipe


def default_recipes_dir() -> Path:
    """Return the repository `recipes/models/` directory if present."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "recipes" / "models"
        if candidate.is_dir():
            return candidate
    return Path("recipes") / "models"


def load_recipes(catalog_dir: Path | None = None) -> list[Recipe]:
    """Load and validate all YAML recipe files deterministically sorted by `recipe_id`."""
    target = Path(catalog_dir) if catalog_dir is not None else default_recipes_dir()
    if not target.is_dir():
        return []

    recipes: list[Recipe] = []
    for path in sorted(target.glob("*.yaml")):
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            continue
        recipes.append(Recipe.model_validate(raw))
    return sorted(recipes, key=lambda r: r.recipe_id)
