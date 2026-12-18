#!/usr/bin/env python3
"""Import explicitly selected exports, assemble Quarto pages, verify publication."""
import argparse
from datetime import datetime, timezone
import hashlib
from html import escape
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import shutil
import subprocess
from urllib.parse import quote, unquote, urljoin, urlsplit
from urllib.error import HTTPError
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
FORMATS = {"publish.html": "Слайды", "publish-pauses.html": "По шагам", "publish.pdf": "PDF", "paper.pdf": "Листок упражнений"}
KINDS = {"practices", "lectures"}


def catalog():
    data = json.loads((ROOT / "materials.json").read_text())
    if data["schema_version"] != 1:
        raise ValueError("Unsupported catalog version")
    if not re.fullmatch(r"\d{4}", data["year"]):
        raise ValueError("Invalid publication year")
    for course in ("fp1", "fp2"):
        if not re.fullmatch(r"https://drive\.google\.com/drive/folders/[\w-]+", data["recording_folders"][course]):
            raise ValueError(f"Invalid recording folder for {course}")
    seen = set()
    for lesson in data["lessons"]:
        key = (lesson["course"], lesson["id"])
        if key in seen or lesson["course"] not in {"fp1", "fp2"} or lesson["kind"] not in KINDS or not re.fullmatch(r"[pl]\d{2}", lesson["id"]):
            raise ValueError(f"Invalid or duplicate lesson: {key}")
        seen.add(key)
        if not lesson["formats"] or set(lesson["formats"]) - FORMATS.keys():
            raise ValueError(f"Invalid publication formats: {key}")
        recordings = lesson.get("recordings", [])
        if bool(recordings) == bool(lesson.get("recording_note")):
            raise ValueError(f"Provide either recordings or an availability note for {key}")
        for video in recordings:
            if not video["label"] or not re.fullmatch(r"https://drive\.google\.com/file/d/[\w-]+/view(?:\?t=\d+)?", video["url"]):
                raise ValueError(f"Invalid recording for {key}")
        if lesson["course"] == "fp1" and lesson["kind"] == "practices":
            lecture = lesson["lecture"]
            if not lecture["title"] or not re.fullmatch(r"https://cs-uni\.ru/images/[\w/]+\.pdf", lecture["url"]):
                raise ValueError(f"Invalid lecture for {key}")
            if not re.fullmatch(r"https://www\.youtube\.com/watch\?v=[\w-]{11}&list=[\w-]+", lecture["recording"]):
                raise ValueError(f"Invalid lecture recording for {key}")
    for item in data["notes"]:
        for filename in item.get("files", [item.get("file")]):
            if not filename or Path(filename).name != filename or not filename.endswith(".pdf"):
                raise ValueError(f"Invalid document export: {filename}")
    for item in data["homework"]:
        if not item["url"].startswith("https://github.com/fpcourse-students/"):
            raise ValueError("Homework must link to a student repository")
    homework_keys = {(item["course"], item["id"]) for item in data["homework"]}
    if len(homework_keys) != len(data["homework"]):
        raise ValueError("Duplicate homework within a course")
    for lesson in data["lessons"]:
        if lesson.get("homework") and (lesson["course"], lesson["homework"]) not in homework_keys:
            raise ValueError(f'Homework missing for {lesson["course"]}/{lesson["id"]}')
    return data


def exports(data):
    for lesson in data["lessons"]:
        for fmt in lesson["formats"]:
            relative = Path(lesson_path(lesson, data["year"])) / f'{lesson["id"]}-{fmt}'
            yield "slides", Path("out") / lesson["course"] / lesson["id"] / f'{lesson["id"]}-{fmt}', relative
    for item in data["notes"]:
        yield "docs", Path(item["file"]), Path(data["year"]) / "fp2/notes" / item["file"]


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def preserve_browser_navigation(path):
    html = path.read_text()
    snippet = (ROOT / "assets/browser-navigation.html").read_text()
    if 'id="fp-browser-navigation"' in html:
        if html.index('id="fp-browser-navigation"') > html.rfind("Reveal.initialize({"):
            return False
        # Reveal's embedded speaker-view template also contains a closing body tag.
        # Repair an earlier insertion into that template before touching the document.
        if snippet not in html:
            raise ValueError(f"Unexpected existing navigation script: {path}")
        html = html.replace(snippet + "\n", "", 1)
    if "</body>" not in html or "Reveal.initialize(" not in html:
        raise ValueError(f"Not a Reveal slide export: {path}")
    at = html.rfind("</body>")
    path.write_text(html[:at] + snippet + "\n" + html[at:])
    return True


def fix_navigation(data):
    provenance = integrity(data)
    count = 0
    for relative, record in provenance["files"].items():
        path = ROOT / "materials" / relative
        if path.suffix == ".html" and preserve_browser_navigation(path):
            record["sha256"] = sha(path)
            record["bytes"] = path.stat().st_size
            transformations = record.setdefault("transformations", [])
            if "preserve-browser-navigation" not in transformations:
                transformations.append("preserve-browser-navigation")
            count += 1
    provenance["navigation_updated_at"] = datetime.now(timezone.utc).isoformat()
    (ROOT / "publication.json").write_text(json.dumps(provenance, ensure_ascii=False, indent=2) + "\n")
    print(f"Updated browser navigation in {count} slide exports")


def source_revision(path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()
    # Identify the working source version without publishing private source contents.
    digest = hashlib.sha256()
    files = subprocess.check_output(["git", "-C", str(path), "ls-files", "--cached", "--others", "--exclude-standard", "-z"]).decode().split("\0")
    for name in sorted(set(filter(None, files))):
        source = path / name
        if source.is_file():
            digest.update(name.encode() + b"\0" + bytes.fromhex(sha(source)))
    return {"revision": git("rev-parse", "HEAD"), "working_tree_sha256": digest.hexdigest(), "working_tree_modified": bool(git("status", "--porcelain"))}


def import_materials(data, slides, docs, course=None, lesson=None, notes_only=False):
    sources = {"slides": slides.resolve(), "docs": docs.resolve()}
    lessons = [] if notes_only else [x for x in data["lessons"] if (course is None or x["course"] == course) and (lesson is None or x["id"] == lesson)]
    if not lessons and not notes_only:
        raise ValueError("No matching lessons in the publication catalog")
    decks = " ".join(f'{x["course"]}/{x["id"]}' for x in lessons)
    papers = " ".join(f'{x["course"]}/{x["id"]}' for x in lessons if "paper.pdf" in x["formats"])
    if lessons:
        subprocess.run(["make", "-C", str(slides), "public", f"PUBLIC_DECKS={decks}", f"PAPER_DECKS={papers}"], check=True)
    versions = {name: {"repository": data["sources"][name], **source_revision(path)} for name, path in sources.items()}
    previous = json.loads((ROOT / "publication.json").read_text()) if course or lesson or notes_only else None
    pending = ROOT / "out/import"
    if pending.exists():
        shutil.rmtree(pending)
    pending.mkdir(parents=True)
    records = {}
    for source, original, relative in exports(data):
        if (notes_only and source != "docs") or (course and relative.parts[1] != course) or (lesson and relative.parts[3] != lesson):
            record = previous["files"][str(relative)].copy()
            path = ROOT / "materials" / relative
            if not path.is_file() or sha(path) != record["sha256"] or path.stat().st_size != record["bytes"]:
                raise ValueError(f"Existing publication export differs: {relative}")
            destination = pending / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, destination)
            record.setdefault("source_version", previous["sources"][source])
            records[str(relative)] = record
            continue
        path = sources[source] / original
        if not path.is_file():
            raise FileNotFoundError(f"Missing export: {path}")
        if path.suffix == ".pdf" and not path.read_bytes().startswith(b"%PDF-"):
            raise ValueError(f"Invalid PDF: {path}")
        if path.suffix == ".html":
            html = path.read_text()
            if "<!-- katex-inlined -->" not in html or re.search(r'<aside\b[^>]*class="[^"]*\bnotes\b', html):
                raise ValueError(f"Export lacks inline math or contains speaker notes: {path}")
        destination = pending / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, destination)
        patched = destination.suffix == ".html" and preserve_browser_navigation(destination)
        records[str(relative)] = {"source": source, "export": str(original), "sha256": sha(destination), "bytes": destination.stat().st_size, "source_version": versions[source]}
        if patched:
            records[str(relative)]["transformations"] = ["preserve-browser-navigation"]
    provenance = {
        "imported_at": datetime.now(timezone.utc).isoformat(),
        "sources": versions,
        "files": records,
    }
    target = ROOT / "materials"
    if target.exists():
        shutil.rmtree(target)
    shutil.move(str(pending), target)
    (ROOT / "publication.json").write_text(json.dumps(provenance, ensure_ascii=False, indent=2) + "\n")
    print(f"Imported {len(records)} selected exports")


def sync_catalog(data):
    """Relocate/restrict existing exports without rebuilding their source checkouts."""
    provenance = json.loads((ROOT / "publication.json").read_text())
    previous = {}
    for relative, record in provenance["files"].items():
        path = ROOT / "materials" / relative
        if not path.is_file() or sha(path) != record["sha256"]:
            raise ValueError(f"Existing publication export differs: {relative}")
        previous[(record["source"], record["export"])] = (path, record)
    pending = ROOT / "out/catalog-sync"
    if pending.exists():
        shutil.rmtree(pending)
    pending.mkdir(parents=True)
    records = {}
    for source, original, relative in exports(data):
        key = (source, str(original))
        if key not in previous:
            raise ValueError(f"New export requires make import: {original}")
        path, record = previous[key]
        destination = pending / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, destination)
        records[str(relative)] = record
    shutil.rmtree(ROOT / "materials")
    shutil.move(str(pending), ROOT / "materials")
    provenance["files"] = records
    provenance["catalog_updated_at"] = datetime.now(timezone.utc).isoformat()
    (ROOT / "publication.json").write_text(json.dumps(provenance, ensure_ascii=False, indent=2) + "\n")
    print(f"Synchronized catalog: {len(records)} selected exports")


def lesson_path(lesson, year):
    return f'{year}/{lesson["course"]}/{lesson["kind"]}/{lesson["id"]}'


def link(url, label, kind=""):
    classes = "no-external" + (f" {kind}" if kind else "")
    return f'<a class="{classes}" href="{escape(url)}">{escape(label)}</a>'


def resource_group(heading, items, notes=""):
    rows = "\n".join(f"<li>{item}</li>" for item in items)
    return f'<div class="resource-group"><h3>{heading}</h3>\n<ul>\n{rows}\n</ul>{notes}</div>'


def topic_section(lesson, homework):
    key = lesson["id"]
    number = int(key[1:])
    groups = []
    if lecture := lesson.get("lecture"):
        items = [link(lecture["url"], f'{lecture["title"]} (PDF)', "lecture-link")]
        items.append(link(lecture["recording"], "Запись лекции (YouTube, 2022)", "lecture-recording"))
        for field, label in [("code", "Код со слайдов (.hs)"), ("text", "Текст лекции (PDF)")]:
            if field in lecture:
                items.append(link(lecture[field], label))
        groups.append(resource_group("Лекция", items))

    prefix = f'{lesson["kind"]}/{key}/{key}-'
    slides = []
    for fmt in lesson["formats"]:
        if fmt != "paper.pdf":
            kind = "lecture-link" if not lecture and fmt == "publish.html" else ""
            slides.append(link(prefix + fmt, FORMATS[fmt], kind))
    items = ['<span class="formats">' + " · ".join(slides) + "</span>"]
    items.extend(link(video["url"], video["label"], "recording-link") for video in lesson.get("recordings", []))
    if "paper.pdf" in lesson["formats"]:
        items.append(link(prefix + "paper.pdf", FORMATS["paper.pdf"]))
    if homework:
        items.append(link(homework["url"], "Домашнее задание", "homework-link"))
    note = lesson.get("recording_note")
    notes = f'<p class="topic-note">{escape(note)}</p>' if note else ""
    groups.append(resource_group("Практика" if lecture else "Лекция", items, notes))
    return (f'## Тема {number}. {lesson["title"]} {{#{key} .course-topic}}\n\n'
            f'{lesson["description"]}\n\n'
            '```{=html}\n'
            f'<div class="topic-resources">{" ".join(groups)}</div>\n'
            '<a class="to-topics no-external" href="#topics">↑ К темам</a>\n'
            '```')


def write_redirect(project, year, lesson):
    # Preserve links shared before topics were moved onto the course page.
    target = project / lesson_path(lesson, year) / "index.html"
    href = "../../#" + lesson["id"]
    title = escape(lesson["title"])
    target.write_text(f'<!doctype html><html lang="ru"><meta charset="utf-8">'
                      f'<meta http-equiv="refresh" content="0;url={href}">'
                      f'<title>{title}</title><a href="{href}">{title}</a></html>\n')


def fp1_services(year):
    return {"Вики курса": "https://cs-uni.ru/index.php?title=" + quote(f"ФП_5SE_осень_{year}"),
            "Узнать свои баллы": "https://students.carrotcake.ru/"}


def integrity(data):
    expected = {str(relative) for _, _, relative in exports(data)}
    actual = {str(p.relative_to(ROOT / "materials")) for p in (ROOT / "materials").rglob("*") if p.is_file()}
    provenance = json.loads((ROOT / "publication.json").read_text())
    if expected != actual or set(provenance["files"]) != expected:
        raise ValueError(f"Publication/catalog mismatch: missing={expected - actual}, unexpected={actual - expected}")
    for relative, record in provenance["files"].items():
        path = ROOT / "materials" / relative
        if sha(path) != record["sha256"] or path.stat().st_size != record["bytes"]:
            raise ValueError(f"Export changed without import: {relative}")
    return provenance


def prepare(data):
    integrity(data)
    project = ROOT / "out/project"
    rendered = ROOT / "out/site"
    if rendered.exists():
        shutil.rmtree(rendered)
    if project.exists():
        shutil.rmtree(project)
    shutil.copytree(ROOT / "pages", project)
    for name in ["_quarto.yml", "theme.scss", "favicon.svg", "publication.json"]:
        shutil.copyfile(ROOT / name, project / name)
    shutil.copytree(ROOT / "materials", project, dirs_exist_ok=True)
    homework = {(item["course"], item["id"]): item for item in data["homework"]}
    year = data["year"]
    for course in ("fp1", "fp2"):
        lessons = [lesson for lesson in data["lessons"] if lesson["course"] == course]
        resources = fp1_services(year) if course == "fp1" else {}
        resources["Все записи"] = data["recording_folders"][course]
        if course == "fp1":
            resources["Вопросы к экзамену (PDF)"] = "https://cs-uni.ru/images/7/74/QExamITMO2026.pdf"
        else:
            for note in data["notes"]:
                resources[note["title"] + " (PDF)"] = "notes/" + note["file"]
        services = "".join(f'<li>{link(url, name)}</li>' for name, url in resources.items())
        contents = "".join(f'<li>{link("#" + lesson["id"], lesson["title"])}</li>' for lesson in lessons)
        blocks = [f'---\ntitle: "ФП {course[-1]} · осень {year}"\ntoc-title: Темы\ntoc-depth: 2\n---',
                  '```{=html}\n'
                  f'<ul class="course-services">{services}</ul>\n'
                  f'<details id="topics"><summary>Темы курса</summary><ol>{contents}</ol></details>\n'
                  '```']
        if course == "fp1":
            blocks.append("Лекции читает Денис Николаевич Москвин.")
        for lesson in lessons:
            write_redirect(project, year, lesson)
            blocks.append(topic_section(lesson, homework.get((course, lesson.get("homework")))))
        (project / year / course / "index.qmd").write_text("\n\n".join(blocks) + "\n")
    print(f"Prepared {len(list(project.rglob('*.qmd')))} pages")


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.ids = set()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if attrs.get("id"):
            self.ids.add(attrs["id"])
        for attribute in ["href", "src"]:
            if attrs.get(attribute):
                self.links.append(attrs[attribute])


def check(data):
    integrity(data)
    site = ROOT / "out/site"
    if not (site / "index.html").is_file():
        raise ValueError("Build the site first")
    expected = {str(relative) for _, _, relative in exports(data)}
    html_pages = [p for p in site.rglob("*.html") if str(p.relative_to(site)) not in expected]
    parsed = {}
    for path in html_pages:
        parser = Links()
        parser.feed(path.read_text())
        parsed[path.resolve()] = parser
    errors = []
    for path, page in parsed.items():
        for link in page.links:
            url = urlsplit(link)
            if url.scheme or url.netloc or link.startswith("javascript:"):
                continue
            if not url.path:
                destination = path
            else:
                destination = (site / unquote(url.path.lstrip("/")) if url.path.startswith("/") else path.parent / unquote(url.path)).resolve()
                if destination.is_dir():
                    destination /= "index.html"
            if not destination.is_relative_to(site.resolve()) or not destination.is_file():
                errors.append(f"{path.relative_to(site)}: missing {link}")
            elif url.fragment and destination in parsed and unquote(url.fragment) not in parsed[destination].ids:
                errors.append(f"{path.relative_to(site)}: missing anchor {link}")
    actual = {str(p.relative_to(site)) for p in (site / data["year"]).rglob("*") if p.is_file() and p.suffix in {".html", ".pdf"} and p.name != "index.html"}
    if actual != expected:
        errors.append("Deployment contains missing or unexpected teaching exports")
    for relative in expected:
        published = site / relative
        if published.is_file() and sha(published) != sha(ROOT / "materials" / relative):
            errors.append(f"Deployment export differs: {relative}")
        if published.suffix == ".html":
            html = published.read_text()
            marker = 'id="fp-browser-navigation"'
            if marker not in html or html.index(marker) < html.rfind("Reveal.initialize({"):
                errors.append(f"Slide export lacks a correctly placed browser navigation fix: {relative}")
    if not (site / "search.json").is_file():
        errors.append("Search index missing")
    if any((site / path).exists() for path in ["archive", "materials", "fp1", "fp2", "2025"]):
        errors.append("Obsolete course-first or archive paths remain in deployment")
    if errors:
        raise ValueError("\n".join(errors))
    print(f"Verified {len(html_pages)} pages, all local links/anchors, search index, and {len(expected)} export checksums")


def check_live(data):
    provenance = integrity(data)
    base = "https://fpcourse-materials.github.io/"
    pages = {"": "Функциональное программирование"}
    fp1 = f'{data["year"]}/fp1/'
    services = {unquote(url) for url in fp1_services(data["year"]).values()}
    required = {f'{data["year"]}/{course}/': {url} for course, url in data["recording_folders"].items()}
    required[fp1].update(services)
    forbidden = {"": services, f'{data["year"]}/fp2/': services.copy(), fp1: set()}
    homework = {(item["course"], item["id"]): item["url"] for item in data["homework"]}
    for lesson in data["lessons"]:
        course = f'{data["year"]}/{lesson["course"]}/'
        path = lesson_path(lesson, data["year"]) + "/"
        pages[course] = f'ФП {lesson["course"][-1]}'
        pages[path] = lesson["title"]
        anchor = base + course + "#" + lesson["id"]
        required[path] = {anchor}
        required[course].add(anchor)
        required[course].update(base + path + lesson["id"] + "-" + fmt for fmt in lesson["formats"])
        required[course].update(video["url"] for video in lesson.get("recordings", []))
        if lesson.get("homework"):
            required[course].add(homework[lesson["course"], lesson["homework"]])
        lecture = lesson.get("lecture", {})
        required[course].update(lecture[k] for k in ("url", "recording", "code", "text") if k in lecture)
    for path, expected in pages.items():
        with urlopen(base + path, timeout=30) as response:
            body = response.read().decode()
            if response.status != 200 or expected not in body:
                raise ValueError(f"Unexpected deployed page: {path}")
            page = Links()
            page.feed(body)
            links = {unquote(urljoin(base + path, link)) for link in page.links}
            missing = required.get(path, set()) - links
            if missing:
                raise ValueError(f"Missing deployed links on /{path}: {missing}")
            if unexpected := forbidden.get(path, set()) & links:
                raise ValueError(f"Unexpected deployed links on /{path}: {unexpected}")
    with urlopen(base + "search.json", timeout=30) as response:
        index = json.load(response)
        for lesson in data["lessons"]:
            target = f'{data["year"]}/{lesson["course"]}/index.html#{lesson["id"]}'
            if not any(item["href"] == target and lesson["title"] in item.get("section", "") for item in index):
                raise ValueError(f'Deployed search index lacks {lesson["id"]}')
    with urlopen(base + "publication.json", timeout=30) as response:
        if json.load(response)["files"] != provenance["files"]:
            raise ValueError("Deployed publication list differs from the selected catalog")
    samples = [relative for relative in provenance["files"] if relative.endswith(("publish.html", "paper.pdf"))][:2]
    samples += [relative for relative in provenance["files"] if "/fp2/lectures/" in relative and relative.endswith(("publish.html", "publish.pdf"))]
    samples += [relative for relative in provenance["files"] if "/notes/" in relative]
    latest_practice = [lesson for lesson in data["lessons"] if lesson["course"] == "fp1" and lesson["kind"] == "practices"][-1]
    samples += [relative for relative in provenance["files"] if relative.startswith(lesson_path(latest_practice, data["year"]) + "/")]
    for relative in samples:
        with urlopen(base + relative, timeout=30) as response:
            if hashlib.sha256(response.read()).hexdigest() != provenance["files"][relative]["sha256"]:
                raise ValueError(f"Deployed file differs: {relative}")
    selected = {lesson_path(lesson, data["year"]) for lesson in data["lessons"]} | set(provenance["files"])
    for removed in ["archive/", "materials/fp2/2026/notes/fp2.pdf", "materials/archive/fp1/2025/mse2025-fp1-slides-01-handout.pdf", "fp1/2026/practices/p05/", "fp2/2026/lectures/l03/", f'{fp1}sessions/s01/', f'{fp1}sessions/s01/s01-publish.html', f'{fp1}sessions/s01/s01-publish.pdf', f'{data["year"]}/fp2/notes/fp2.pdf', f'{data["year"]}/fp2/notes/fp2-ch1-3.1.4.pdf']:
        if removed.rstrip("/") in selected:
            continue
        try:
            with urlopen(base + removed, timeout=30):
                raise ValueError(f"Removed material is still published: {removed}")
        except HTTPError as error:
            if error.code != 404:
                raise
    print("Live pages, course services, lecture and recording links, search, selected downloads and removed-material 404s verified")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["import", "fix-navigation", "sync-catalog", "prepare", "check", "live"])
    parser.add_argument("--slides", type=Path)
    parser.add_argument("--docs", type=Path)
    parser.add_argument("--course", choices=["fp1", "fp2"], help="Rebuild this course and retain other courses' existing exports")
    parser.add_argument("--lesson", help="Rebuild one lesson and retain the other exports; requires --course")
    parser.add_argument("--notes-only", action="store_true", help="Import only the selected notes and retain existing slide exports")
    args = parser.parse_args()
    data = catalog()
    if args.command == "import":
        if not args.slides or not args.docs:
            parser.error("import requires --slides and --docs")
        if args.lesson and not args.course:
            parser.error("--lesson requires --course")
        if args.notes_only and (args.course or args.lesson):
            parser.error("--notes-only cannot be combined with --course or --lesson")
        import_materials(data, args.slides, args.docs, args.course, args.lesson, args.notes_only)
    elif args.command == "fix-navigation":
        fix_navigation(data)
    elif args.command == "sync-catalog":
        sync_catalog(data)
    elif args.command == "prepare":
        prepare(data)
    elif args.command == "check":
        check(data)
    else:
        check_live(data)


if __name__ == "__main__":
    main()
