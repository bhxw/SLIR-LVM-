"""Expert scenario template library (Chinese titles/descriptions + parameter schemas).

Public API (FROZEN, see spec/compiler_api_contract.md):

    list_templates() -> list[dict]
    get_template(template_id: int | str) -> dict
    match_templates(query_zh: str, top_k: int = 3) -> list[dict]
    build_template_slir(template_id: int | str, params: dict) -> str
    template_to_ast(template_id: int | str, params: dict) -> dict
"""
from __future__ import annotations

from compiler.templates.catalog import (
    build_template_slir,
    get_template,
    list_templates,
    match_templates,
    template_to_ast,
    validate_params,
)

__all__ = [
    "list_templates",
    "get_template",
    "match_templates",
    "build_template_slir",
    "template_to_ast",
    "validate_params",
]
