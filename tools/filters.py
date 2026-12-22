"""Config-driven gallery filter engine with per-category overrides and AND/OR tag rules."""

import contextlib
from typing import Any

from modules.config import TAG_COLS
from modules.utils import parse_tag_col


def _norm_str_set(raw: Any) -> set[str]:
    if not raw:
        return set()
    items = [raw] if isinstance(raw, str) else list(raw)
    return {str(x).strip().lower() for x in items if str(x).strip()}


def _norm_int_set(raw: Any) -> set[int]:
    out: set[int] = set()
    if not raw:
        return out
    items = [raw] if isinstance(raw, (int, str)) else list(raw)
    for x in items:
        with contextlib.suppress(TypeError, ValueError):
            out.add(int(x))
    return out


def _norm_exclude_all_groups(raw: Any) -> list[set[str]]:
    """
    Normalizes exclude_all_tags into a list of AND-groups:
      - ["a", "b"]             -> [{"a", "b"}]
      - [["a", "b"], ["c", "d"]] -> [{"a", "b"}, {"c", "d"}]
    """
    if not raw:
        return []
    if isinstance(raw, str):
        s = raw.strip().lower()
        return [{s}] if s else []
    items = list(raw)
    if not items:
        return []
    if any(isinstance(el, (list, tuple, set)) for el in items):
        groups: list[set[str]] = []
        for el in items:
            grp = _norm_str_set(el)
            if grp:
                groups.append(grp)
        return groups
    single = _norm_str_set(items)
    return [single] if single else []


def _norm_lang_set(raw: Any) -> set[str]:
    out: set[str] = set()
    for token in _norm_str_set(raw):
        out.add(token if token.startswith("language:") else f"language:{token}")
    return out


def _expand_gallery_tags(tags: set[str]) -> set[str]:
    """Includes both exact ns:val and bare val so bare filter rules match any namespace."""
    expanded = set(tags)
    for t in tags:
        if ":" in t:
            _, val = t.split(":", 1)
            if val:
                expanded.add(val)
    return expanded


def collect_gallery_tags(gdict: dict[str, Any], rel_tags: set[str] | None = None) -> set[str]:
    """Merges relational gid_tid tags with legacy gallery text columns into lowercase ns:val strings."""
    out: set[str] = set(rel_tags or ())
    for col in TAG_COLS:
        raw = gdict.get(col)
        if raw:
            for ns, val in parse_tag_col(col, raw):
                out.add(f"{ns}:{val}")
    return out


class GalleryFilter:
    """Evaluates galleries against global [filters] and [filters.categories.<Cat>] overrides."""

    _RULE_KEYS = (
        "required_any_tags",
        "required_all_tags",
        "exclude_any_tags",
        "exclude_all_tags",
        "exclude_gids",
        "require_any_language",
        "allow_expunged",
        "allow_removed",
    )

    def __init__(self, filter_cfg: dict[str, Any] | None = None):
        cfg = dict(filter_cfg or {})
        raw_inc = cfg.get("include_categories") or []
        self.include_categories: set[str] = {
            str(c).strip().lower() for c in raw_inc if str(c).strip()
        }
        self._global_raw = cfg
        self._global_rules = self._compile_rules(cfg)
        self._cat_rules: dict[str, dict[str, Any]] = {}

        raw_cats = cfg.get("categories")
        if isinstance(raw_cats, dict):
            for cat_name, overrides in raw_cats.items():
                if not isinstance(overrides, dict):
                    continue
                merged = dict(cfg)
                for k, v in overrides.items():
                    if k == "exclude_tags" and "exclude_any_tags" not in overrides:
                        merged["exclude_any_tags"] = v
                    else:
                        merged[k] = v
                self._cat_rules[str(cat_name).strip().lower()] = self._compile_rules(merged)

    def _compile_rules(self, raw: dict[str, Any]) -> dict[str, Any]:
        return {
            "required_any_tags": _norm_str_set(raw.get("required_any_tags")),
            "required_all_tags": _norm_str_set(raw.get("required_all_tags")),
            "exclude_any_tags": _norm_str_set(raw.get("exclude_any_tags", raw.get("exclude_tags"))),
            "exclude_all_groups": _norm_exclude_all_groups(raw.get("exclude_all_tags")),
            "exclude_gids": _norm_int_set(raw.get("exclude_gids")),
            "require_any_language": _norm_lang_set(raw.get("require_any_language")),
            "allow_expunged": bool(raw.get("allow_expunged", False)),
            "allow_removed": bool(raw.get("allow_removed", False)),
        }

    def evaluate(self, gdict: dict[str, Any], tags: set[str]) -> tuple[bool, str]:
        """Returns (passed, reason)."""
        gid = int(gdict["gid"])
        cat = str(gdict.get("category") or "").strip()

        cat_low = cat.lower()
        if self.include_categories and cat_low not in self.include_categories:
            return False, f"excluded_category:{cat or '(none)'}"

        rules = self._cat_rules.get(cat_low, self._global_rules)

        if gid in rules["exclude_gids"]:
            return False, "excluded_gid"
        if not rules["allow_expunged"] and gdict.get("expunged"):
            return False, "gallery_expunged"
        if not rules["allow_removed"] and gdict.get("removed"):
            return False, "gallery_removed"

        expanded = _expand_gallery_tags(tags)

        if rules["exclude_any_tags"] and (expanded & rules["exclude_any_tags"]):
            return False, "excluded_any_tag"

        for grp in rules["exclude_all_groups"]:
            if grp.issubset(expanded):
                return False, "excluded_all_tags"

        if rules["required_any_tags"] and not (expanded & rules["required_any_tags"]):
            return False, "missing_required_any_tag"

        if rules["required_all_tags"] and not rules["required_all_tags"].issubset(expanded):
            return False, "missing_required_all_tags"

        if rules["require_any_language"]:
            lang_tags = {t for t in tags if t.startswith("language:")}
            if not (lang_tags & rules["require_any_language"]):
                return False, f"lang_fail:{cat or 'global'}"

        return True, "ok"
