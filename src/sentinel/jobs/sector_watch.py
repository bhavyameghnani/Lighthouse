"""The 'Sector watch' part of the morning brief: news on what the funds hold."""

import asyncio
import logging
from collections import defaultdict

from sentinel import sectors, store
from sentinel.config import Settings
from sentinel.governance import GovernanceError
from sentinel.jobs.alert import Line, Source, verify, write

log = logging.getLogger(__name__)
MAX_SECTORS, MAX_LINES, MAX_STORIES = 3, 2, 4
OTHER = "Other companies in your funds"
Section = tuple[str, list[Line]]


def _group(settings: Settings, known: sectors.Exposure, targets: list[str]) -> str:
    """The sector a story belongs to. For a company story, that is the company's own sector."""
    for target in targets:
        if target.startswith(sectors.SECTOR):
            return target.removeprefix(sectors.SECTOR)
    for target in targets:
        if name := sectors.company_sector(settings, known, target.removeprefix(sectors.COMPANY)):
            return name
    return OTHER


def choose(settings: Settings, items: list[dict[str, str]]) -> dict[str, list[dict[str, str]]]:
    """The largest sectors that have news, each with its newest stories."""
    known = sectors.exposure(settings)
    targets = store.triaged_targets(settings, [x["url"] for x in items])
    groups: dict[str, list[dict[str, str]]] = defaultdict(list)
    for item in items:
        groups[_group(settings, known, targets.get(item["url"], []))].append(item)
    largest = sorted(groups, key=lambda name: -known.sectors.get(name, 0))[:MAX_SECTORS]
    return {name: groups[name][:MAX_STORIES] for name in largest}


def heading(name: str, share: float | None) -> str:
    return name if share is None else f"{name} · {share:.0f}% of your portfolio"


def held_by(known: sectors.Exposure, targets: list[str]) -> str:
    """The fund with the largest share of the company, and how many others hold it."""
    for target in targets:
        funds = known.companies.get(target.removeprefix(sectors.COMPANY), {})
        if target.startswith(sectors.COMPANY) and funds:
            top = max(funds, key=lambda name: funds[name])
            more = f" and {len(funds) - 1} more" if len(funds) > 1 else ""
            return f" (held by {top}{more})"
    return ""


async def _lines(settings: Settings, name: str, sources: list[Source]) -> list[Line]:
    """Verified lines for one sector. A failure here must not cost the other sectors theirs."""
    task = (
        f"Write the '{name}' note of a morning brief: at most {MAX_LINES} lines of at most 25 "
        "words. Each line reports one development. When several sources report the same event, "
        "write one line that lists all of them. Skip opinion, stock tips, promotions, history "
        "and anything that does not affect business, rules or demand. If no source has real "
        "news, return no lines. Set 'question' to null."
    )
    try:
        draft = await write(settings, "morning_brief", task, sources)
        checked = await verify(settings, draft, sources) if draft.lines else None
    except GovernanceError:
        raise
    except Exception as error:
        log.warning("no note for %s (%s)", name, type(error).__name__)
        return []
    return checked.lines[:MAX_LINES] if checked else []


async def build(
    settings: Settings, chosen: dict[str, list[dict[str, str]]]
) -> tuple[list[Section], list[Source]]:
    """Verified lines under headings that code writes. Sectors with nothing to say are left out."""
    sources: dict[str, list[Source]] = {}
    count = 0
    for name, items in chosen.items():
        sources[name] = []
        for item in items:
            count += 1
            sources[name].append(Source(id=f"sector{count}", text=item["text"], url=item["url"]))
    written = await asyncio.gather(*(_lines(settings, n, s) for n, s in sources.items()))
    known = sectors.exposure(settings)
    every = [s for group in sources.values() for s in group]
    targets = store.triaged_targets(settings, [s.url for s in every])
    about = {s.id: targets.get(s.url, []) for s in every}
    sections = []
    for name, lines in zip(sources, written, strict=True):
        for line in lines:
            line.text += held_by(known, [t for i in line.source_ids for t in about.get(i, [])])
        if lines:
            sections.append((heading(name, known.sectors.get(name)), lines))
    return sections, every
