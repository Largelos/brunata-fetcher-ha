"""Tests for the README, which exists in English and German."""

from __future__ import annotations

from pathlib import Path
import re
from typing import NamedTuple

from homeassistant.core import HomeAssistant
import pytest

from .common import MockConfigEntry
from .fake_portal import FakePortal

ROOT = Path(__file__).parents[1]
FILES = {"en": "README.md", "de": "README.de.md"}
# Complete addresses, because the Marketplace only shows the README.md
REPO_FILES = "https://github.com/MtheK/brunata-fetcher-ha/blob/main/"
IMAGES = "https://raw.githubusercontent.com/MtheK/brunata-fetcher-ha/main/"

CODE = re.compile(r"^```(\w*)\n(.*?)^```$", re.MULTILINE | re.DOTALL)
HEADING = re.compile(r"^(#+) (.+)$", re.MULTILINE)
IMAGE = re.compile(r'(?:!\[[^\]]*\]\(|<img src=")([^)"]+)')
LINK = re.compile(r"(?<!!)\[(?:!\[[^\]]*\]\([^)]*\)|[^\]])*\]\(([^)]+)\)")


class Section(NamedTuple):
    """What has to be the same in all languages."""

    level: int
    links: list[str]
    images: list[str]
    code: list[str]
    columns: list[int]
    items: int


def _anchor(heading: str) -> str:
    """Return the anchor that GitHub creates for a heading."""
    return re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")


def _read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def _anchors(text: str) -> list[str]:
    return [_anchor(title) for _, title in HEADING.findall(CODE.sub("", text))]


def _sections(name: str) -> list[Section]:
    """Return the sections, with the position of the heading for internal links."""
    text = _read(name)
    anchors = _anchors(text)
    parts = re.split(r"^(?=#+ )", CODE.sub(r"<code \1>", text), flags=re.MULTILINE)
    assert not parts[0]
    sections = []
    for part in parts[1:]:
        links = [
            f"section {anchors.index(link[1:])}" if link.startswith("#") else link
            for link in LINK.findall(part)
            if link not in {f"{REPO_FILES}{file}" for file in FILES.values()}
        ]
        sections.append(
            Section(
                level=len(part) - len(part.lstrip("#")),
                # The order in a sentence can differ
                links=sorted(links),
                images=IMAGE.findall(part),
                code=re.findall(r"^<code (\w*)>$", part, re.MULTILINE),
                columns=[
                    line.count("|") for line in part.splitlines() if line[:1] == "|"
                ],
                items=len(re.findall(r"^ *(?:-|\d+\.) ", part, re.MULTILINE)),
            )
        )
    return sections


def test_same_structure() -> None:
    """Sections, links, images, tables, lists and examples are in both languages."""
    english, german = (_sections(name) for name in FILES.values())
    titles = HEADING.findall(CODE.sub("", _read(FILES["en"])))
    assert len(english) == len(german) == len(titles)
    for (_, title), expected, section in zip(titles, english, german, strict=True):
        assert section == expected, title


@pytest.mark.parametrize("name", FILES.values())
def test_links(name: str) -> None:
    """Links to sections, files and images of the repository work."""
    text = _read(name)
    anchors = _anchors(text)
    assert len(set(anchors)) == len(anchors)
    links = LINK.findall(text)
    assert links
    for link in links:
        if link.startswith("#"):
            assert link[1:] in anchors
        elif link.startswith(REPO_FILES):
            assert (ROOT / link.removeprefix(REPO_FILES)).is_file(), link
        elif "://" not in link:
            assert (ROOT / link).is_file(), link
    images = [image for image in IMAGE.findall(text) if image.startswith(IMAGES)]
    assert {image.removeprefix(IMAGES) for image in images} == {
        path.relative_to(ROOT).as_posix() for path in (ROOT / "docs/images").iterdir()
    }


def test_language_switch() -> None:
    """Each README links to the other one right below the title."""
    for language, name in FILES.items():
        labels = [
            f"**{label}**" if key == language else f"[{label}]({REPO_FILES}{file})"
            for (key, file), label in zip(
                FILES.items(), ("English", "Deutsch"), strict=True
            )
        ]
        assert _read(name).splitlines()[2] == " | ".join(labels)


@pytest.mark.parametrize(("language", "name"), FILES.items())
async def test_example_entities(
    hass: HomeAssistant,
    portal: FakePortal,
    entry: MockConfigEntry,
    language: str,
    name: str,
) -> None:
    """The entities of the examples exist, their ids depend on the language."""
    hass.config.language = language
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    entity_ids = {
        entity_id
        for _, code in CODE.findall(_read(name))
        for entity_id in re.findall(r"\bsensor\.\w+", code)
    }
    assert len(entity_ids) == 3
    for entity_id in entity_ids:
        assert hass.states.get(entity_id), entity_id
