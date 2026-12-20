#!/usr/bin/env python3
"""Fetch reusable public-domain English texts for the manual book catalogue."""

from __future__ import annotations

import json
import re
import sys
from copy import deepcopy
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
from urllib.request import Request, urlopen

from lxml import html


ROOT = Path(__file__).resolve().parents[1]
TEXT_DIR = ROOT / "docs" / "assets" / "texts"
UA = "Mozilla/5.0 (compatible; TheSecretBooks/1.0; public-domain text indexing)"
RETRIES = 3
REFRESH_ALL = "--refresh" in sys.argv[1:]
REFRESH_SLUGS = {arg.removeprefix("--refresh-") for arg in sys.argv[1:] if arg.startswith("--refresh-")}


def refresh(slug: str) -> bool:
    return REFRESH_ALL or slug in REFRESH_SLUGS


def get(url: str) -> bytes:
    last_error: Exception | None = None
    for attempt in range(RETRIES):
        try:
            request = Request(url, headers={"User-Agent": UA})
            with urlopen(request, timeout=45) as response:
                return response.read()
        except (HTTPError, URLError, TimeoutError) as error:
            last_error = error
            if isinstance(error, HTTPError) and error.code == 404:
                raise
            time.sleep(0.6 * (attempt + 1))
    raise RuntimeError(f"could not fetch {url}: {last_error}")


def page(url: str):
    return html.fromstring(get(url))


def clean(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def text_with_breaks(node) -> str:
    parts = []

    def walk(element) -> None:
        if element.text:
            parts.append(element.text)
        for child in element:
            if isinstance(child.tag, str) and child.tag.lower() == "br":
                parts.append(" ")
            else:
                walk(child)
            if child.tail:
                parts.append(child.tail)

    walk(node)
    return clean("".join(parts))


def save(slug: str, sections: list[dict[str, object]]) -> None:
    sections = [
        {"heading": clean(str(section["heading"])), "paragraphs": [clean(str(p)) for p in section["paragraphs"] if clean(str(p))]}
        for section in sections
    ]
    sections = [section for section in sections if section["paragraphs"]]
    if not sections:
        raise RuntimeError(f"No readable text extracted for {slug}")
    target = TEXT_DIR / f"{slug}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and not refresh(slug):
        print(f"{slug}: already present (use --refresh to replace)")
        return
    target.write_text(json.dumps(sections, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    words = sum(len(paragraph.split()) for section in sections for paragraph in section["paragraphs"])
    print(f"{slug}: {len(sections)} sections, {words:,} words")


def chapter_numbers(url: str, route: str) -> list[int]:
    tree = page(url)
    numbers = set()
    pattern = re.compile(r"/bsb/" + re.escape(route) + r"/(\d+)/?$")
    for href in tree.xpath("//a/@href"):
        match = pattern.search(href)
        if match:
            numbers.add(int(match.group(1)))
    if numbers:
        return sorted(numbers)

    # Some source indexes expose only a chapter list to script-driven clients.
    found = []
    misses = 0
    for number in range(1, 400):
        try:
            data = get(f"https://www.biblicalrecord.com/bsb/{route}/{number}/")
            tree = html.fromstring(data)
            if tree.xpath("//article[@id='reader']//div[contains(@class,'text')]//span[contains(@class,'v')]"):
                found.append(number)
                misses = 0
            else:
                misses += 1
                if found and misses >= 2:
                    break
        except HTTPError as error:
            if error.code == 404 and found:
                break
            raise
    return found


def biblical_record_sections(route: str, heading_prefix: str = "") -> list[dict[str, object]]:
    index_url = f"https://www.biblicalrecord.com/bsb/{route}/"
    numbers = chapter_numbers(index_url, route)
    if not numbers:
        raise RuntimeError(f"No chapters found at {index_url}")

    def fetch_chapter(number: int) -> tuple[int, str, list[str]]:
        chapter_url = f"https://www.biblicalrecord.com/bsb/{route}/{number}/"
        tree = page(chapter_url)
        article = tree.xpath("//article[@id='reader']")
        if not article:
            raise RuntimeError(f"Missing reader article at {chapter_url}")
        article = article[0]
        verses = []
        for verse in article.xpath(".//div[contains(@class,'text')]//span[contains(@class,'v')]"):
            for verse_number in verse.xpath("./sup"):
                verse_number.drop_tree()
            text = text_with_breaks(verse)
            if text:
                verses.append(text)
        if not verses:
            raise RuntimeError(f"No verses at {chapter_url}")
        paragraphs = [" ".join(verses[start:start + 4]) for start in range(0, len(verses), 4)]
        heading = f"{heading_prefix}Chapter {number}" if heading_prefix else f"Chapter {number}"
        return number, heading, paragraphs

    chapters = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(fetch_chapter, number): number for number in numbers}
        for future in as_completed(futures):
            chapters.append(future.result())
    return [
        {"heading": heading, "paragraphs": paragraphs}
        for _, heading, paragraphs in sorted(chapters)
    ]


def wikisource_sections(urls: list[tuple[str, str]]) -> list[dict[str, object]]:
    output = []
    for label, url in urls:
        tree = page(url)
        containers = tree.xpath("//*[@id='mw-content-text']//div[contains(@class,'mw-parser-output')]")
        if not containers:
            raise RuntimeError(f"Wikisource content not found at {url}")
        container = containers[0]
        paragraphs = []
        stanzas = container.xpath(".//div[contains(@class,'ws-poem-stanza')]")
        for stanza in stanzas:
            stanza_copy = deepcopy(stanza)
            for verse_number in stanza_copy.xpath(".//span[contains(@class,'ws-poem-versenum')]"):
                verse_number.drop_tree()
            text = text_with_breaks(stanza_copy)
            if text:
                paragraphs.append(text)
        if not paragraphs:
            for node in container.xpath(".//p | .//dl"):
                text = text_with_breaks(node)
                if text and not text.lower().startswith("contents"):
                    paragraphs.append(text)
        if not paragraphs:
            paragraphs = [text_with_breaks(p) for p in container.xpath(".//p") if text_with_breaks(p)]
        output.append({"heading": label, "paragraphs": paragraphs})
    return output


def ose_sections() -> list[dict[str, object]]:
    tree = page("https://www.nuhra.net/nuhra-2021")
    candidates = tree.xpath("//div[contains(@class,'sqs-html-content')]")
    if not candidates:
        raise RuntimeError("Nuhra Odes body was not found")
    content = candidates[-1]
    def with_breaks(node) -> str:
        parts = []

        def walk(element) -> None:
            if element.text:
                parts.append(element.text)
            for child in element:
                if isinstance(child.tag, str) and child.tag.lower() == "br":
                    parts.append("\n")
                else:
                    walk(child)
                if child.tail:
                    parts.append(child.tail)

        walk(node)
        return "".join(parts)

    blocks = []
    for node in content.xpath(".//h1 | .//h2 | .//h3 | .//h4 | .//p"):
        blocks.extend((node.tag.lower(), clean(line)) for line in with_breaks(node).splitlines() if clean(line))

    sections = []
    heading = None
    variant = ""
    title = ""
    paragraphs = []
    for _, value in blocks:
        if re.match(r"^From the (Coptic|Syriac)$", value, re.I):
            variant = value.removeprefix("From the ")
            continue
        match = re.match(r"Ode\s+(\d+)\s*$", value, re.I)
        if match:
            if heading and paragraphs:
                sections.append({"heading": f"{heading} ({variant})" if variant else heading, "paragraphs": ([title] if title else []) + paragraphs})
            heading = f"Ode {match.group(1)}"
            title = ""
            paragraphs = []
            continue
        if heading and not title and not re.match(r"^\d+\s", value):
            title = value
        elif heading and not re.match(r"^(A hypothetical reconstruction|\(From Ode)", value, re.I):
            paragraphs.append(value)
    if heading and paragraphs:
        sections.append({"heading": f"{heading} ({variant})" if variant else heading, "paragraphs": ([title] if title else []) + paragraphs})
    if len(sections) < 40:
        raise RuntimeError(f"Only {len(sections)} Odes were parsed")
    return sections


def biblical_antiquities_sections() -> list[dict[str, object]]:
    index_url = "https://sacred.plzhalp.us/bib/bap/index.htm"
    tree = page(index_url)
    links = []
    for anchor in tree.xpath("//a[@href]"):
        href = anchor.get("href", "")
        if re.fullmatch(r"bap\d+\.htm", href, re.I):
            links.append((anchor.text_content(), urljoin(index_url, href)))
    sections = []
    for label, url in links:
        chapter = page(url)
        paragraphs = [text_with_breaks(p) for p in chapter.xpath("//body//p") if text_with_breaks(p)]
        paragraphs = [p for p in paragraphs if not p.lower().startswith(("copyright", "home", "contents"))]
        if paragraphs:
            heading = clean(label) or Path(url).stem
            sections.append({"heading": heading, "paragraphs": paragraphs})
    if len(sections) < 70:
        raise RuntimeError(f"Only {len(sections)} Biblical Antiquities sections were parsed")
    return sections


def main() -> None:
    routes = {
        "2-enoch": ["2-enoch"],
        "2-baruch": ["2-baruch"],
        "3-baruch": ["3-baruch"],
        "4-baruch": ["4-baruch"],
        "apocalypse-of-abraham": ["apocalypse-of-abraham"],
        "life-of-adam-and-eve": ["1-adam-and-eve"],
        "testament-of-abraham": ["testament-of-abraham"],
        "testament-of-job": ["testament-of-job"],
        "testament-of-moses": ["assumption-of-moses"],
        "acts-of-thomas": ["acts-of-thomas"],
        "acts-of-peter": ["acts-of-peter"],
        "didache": ["didache"],
        "psalm-151": ["psalm-151"],
        "joseph-and-aseneth": ["joseph-and-asenath"],
    }
    completed = 0
    for catalogue_slug, source_routes in routes.items():
        if (TEXT_DIR / f"{catalogue_slug}.json").exists() and not refresh(catalogue_slug):
            print(f"{catalogue_slug}: already present (use --refresh to replace)")
            completed += 1
            continue
        sections = []
        for route in source_routes:
            prefix = ""
            if catalogue_slug == "joseph-and-aseneth":
                prefix = ""
            sections.extend(biblical_record_sections(route, prefix))
        save(catalogue_slug, sections)
        completed += 1

    patri_names = ["Reuben", "Simeon", "Levi", "Judah", "Issachar", "Zebulun", "Dan", "Naphtali", "Gad", "Asher", "Joseph", "Benjamin"]
    patri_sections = []
    if not (TEXT_DIR / "testament-of-the-twelve-patriarchs.json").exists() or refresh("testament-of-the-twelve-patriarchs"):
        for name in patri_names:
            route = "testament-of-" + name.lower()
            patri_sections.extend(biblical_record_sections(route, f"Testament of {name} - "))
        save("testament-of-the-twelve-patriarchs", patri_sections)
    else:
        print("testament-of-the-twelve-patriarchs: already present (use --refresh to replace)")
    completed += 1

    mos_url = "https://en.wikisource.org/wiki/Ante-Nicene_Fathers/Volume_VIII/Apocrypha_of_the_New_Testament/Revelation_of_Moses"
    if not (TEXT_DIR / "apocalypse-of-moses.json").exists() or refresh("apocalypse-of-moses"):
        tree = page(mos_url)
        sections = tree.xpath("//*[@id='mw-content-text']//div[contains(@class,'mw-parser-output')]/section[1]")
        if not sections:
            raise RuntimeError("Revelation of Moses text section not found")
        paragraphs = [text_with_breaks(p) for p in sections[0].xpath(".//p") if text_with_breaks(p)]
        save("apocalypse-of-moses", [{"heading": "Revelation of Moses", "paragraphs": paragraphs}])
    else:
        print("apocalypse-of-moses: already present (use --refresh to replace)")
    completed += 1

    sibylline_urls = []
    sibylline_books = {1: "I", 2: "II", 3: "III", 4: "IV", 5: "V", 6: "VI", 7: "VII", 8: "VIII", 11: "XI", 12: "XII", 13: "XIII", 14: "XIV"}
    for number, roman in sibylline_books.items():
        sibylline_urls.append((f"Book {roman}", f"https://en.wikisource.org/wiki/The_Sibylline_Oracles_(Terry,_2nd_edition)/Book_{number}"))
    if not (TEXT_DIR / "sibylline-oracles.json").exists() or refresh("sibylline-oracles"):
        save("sibylline-oracles", wikisource_sections(sibylline_urls))
    else:
        print("sibylline-oracles: already present (use --refresh to replace)")
    completed += 1

    if not (TEXT_DIR / "odes-of-solomon.json").exists() or refresh("odes-of-solomon"):
        save("odes-of-solomon", ose_sections())
    else:
        print("odes-of-solomon: already present (use --refresh to replace)")
    completed += 1
    if not (TEXT_DIR / "biblical-antiquities.json").exists() or refresh("biblical-antiquities"):
        save("biblical-antiquities", biblical_antiquities_sections())
    else:
        print("biblical-antiquities: already present (use --refresh to replace)")
    completed += 1
    print(f"Fetched local English texts for {completed} books; external-only items were not downloaded.")


if __name__ == "__main__":
    main()
