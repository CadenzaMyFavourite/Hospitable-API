from __future__ import annotations

import logging
import re
from difflib import SequenceMatcher
from pathlib import Path
from typing import Optional

import pandas as pd


LOGGER = logging.getLogger(__name__)


class TeamMapping:
    def __init__(self, path: Optional[Path]) -> None:
        self.path = path
        self.by_name: dict[str, str] = {}
        if path:
            self._load(path)

    def team_for(self, property_name: object = None, property_id: object = None) -> Optional[str]:
        # Accepted for backward compatibility. Hospitable property UUIDs do not
        # match the workbook's internal listing IDs, so lookup is name-based.
        _ = property_id

        normalized_name = normalize_listing_name(property_name)
        if not normalized_name:
            return None

        team = self.by_name.get(normalized_name)
        if team:
            return team

        prefixless_name = remove_location_prefix(normalized_name)
        team = self.by_name.get(prefixless_name)
        if team:
            return team

        # Hospitable names sometimes include marketing suffixes, e.g.
        # "Mtl 404 Le Bijou | Free Parking", while the mapping file has the
        # shorter internal name. Match those conservative prefix variants.
        for mapped_name, mapped_team in self.by_name.items():
            prefixless_mapped_name = remove_location_prefix(mapped_name)
            if (
                normalized_name.startswith(mapped_name)
                or mapped_name.startswith(normalized_name)
                or prefixless_name.startswith(prefixless_mapped_name)
                or prefixless_mapped_name.startswith(prefixless_name)
            ):
                return mapped_team

        fuzzy_match = self._fuzzy_team_for(prefixless_name)
        if fuzzy_match:
            return fuzzy_match
        return None

    def _load(self, path: Path) -> None:
        if not path.exists():
            LOGGER.warning("Team mapping file does not exist: %s", path)
            return

        # The committed CSV is generated from the original workbook. XLSX is
        # still supported for one-off local overrides through TEAM_MAPPING_FILE.
        frame = pd.read_csv(path) if path.suffix.lower() == ".csv" else pd.read_excel(path)
        required_columns = {"Team", "Listing Internal Name"}
        missing = required_columns - set(frame.columns)
        if missing:
            LOGGER.warning("Team mapping file is missing columns: %s", sorted(missing))
            return

        for _, row in frame.iterrows():
            team = row.get("Team")
            if pd.isna(team) or str(team).strip() == "":
                continue
            team_value = str(team).strip()

            listing_name = row.get("Listing Internal Name")
            normalized_name = normalize_listing_name(listing_name)
            if normalized_name:
                self.by_name[normalized_name] = team_value
                self.by_name[remove_location_prefix(normalized_name)] = team_value

        LOGGER.info("Loaded %s team mapping rows from %s", len(self.by_name), path)

    def _fuzzy_team_for(self, normalized_name: str) -> Optional[str]:
        # Fuzzy fallback is intentionally gated by matching listing numbers so
        # similarly named buildings do not cross over between teams.
        query_numbers = set(re.findall(r"\d+", normalized_name))
        if not query_numbers:
            return None

        candidates: list[tuple[float, str]] = []
        for mapped_name, mapped_team in self.by_name.items():
            mapped_numbers = set(re.findall(r"\d+", mapped_name))
            if not query_numbers.issubset(mapped_numbers):
                continue
            score = SequenceMatcher(None, normalized_name, mapped_name).ratio()
            if score >= 0.58:
                candidates.append((score, mapped_team))

        if not candidates:
            return None

        candidates.sort(reverse=True)
        best_score, best_team = candidates[0]
        if len(candidates) == 1 or best_score - candidates[1][0] >= 0.08:
            return best_team
        return None


def normalize_listing_name(value: object) -> Optional[str]:
    if value is None or pd.isna(value):
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    text = text.split("|", 1)[0]
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def remove_location_prefix(normalized_name: str) -> str:
    prefixes = {
        "lonq",
        "mar",
        "mtl",
        "rhl",
        "tor",
        "usmyr",
        "van",
        "wat",
    }
    parts = normalized_name.split()
    if parts and parts[0] in prefixes:
        return " ".join(parts[1:])
    return normalized_name
