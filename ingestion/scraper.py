"""THWS scraping pipeline. Run: python -m ingestion.scraper  (see --help for options)"""
import argparse
import csv
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import scrapy
from bs4 import BeautifulSoup
from scrapy.crawler import CrawlerProcess
from scrapy.spidermiddlewares.httperror import HttpError


ROOT = Path(__file__).resolve().parent.parent
URLS = Path(__file__).resolve().with_name("scraper_urls.txt")
DEFAULT_DEPTH = 2
DEFAULT_MAX_PAGES = 100
_CONTACT = os.getenv("KIWI_SCRAPER_CONTACT", "").strip()  # e.g. a project URL or contact address
SETTINGS = {
    "BOT_NAME": "thws_scraper",
    "USER_AGENT": "KIWi-THWS-Research-Scraper/0.2" + (f" (+{_CONTACT})" if _CONTACT else ""),
    "ROBOTSTXT_OBEY": True,
    "CONCURRENT_REQUESTS": 8,             # parallel across THWS subdomains ...
    "CONCURRENT_REQUESTS_PER_DOMAIN": 1,  # ... but never more than one at a time per host
    "DOWNLOAD_DELAY": 1,
    "AUTOTHROTTLE_ENABLED": True,
    "AUTOTHROTTLE_TARGET_CONCURRENCY": 1.0,
    "AUTOTHROTTLE_MAX_DELAY": 30,
    "COOKIES_ENABLED": False,
    "TELNETCONSOLE_ENABLED": False,
    "REMOTE_CONTROL_ENABLED": False,
    "DEPTH_LIMIT": DEFAULT_DEPTH,
    "CLOSESPIDER_PAGECOUNT": DEFAULT_MAX_PAGES,
    # Breadth-first: when the page limit is hit, the shallow (most central) pages are already done.
    "DEPTH_PRIORITY": 1,
    "SCHEDULER_DISK_QUEUE": "scrapy.squeues.PickleFifoDiskQueue",
    "SCHEDULER_MEMORY_QUEUE": "scrapy.squeues.FifoMemoryQueue",
    "DOWNLOAD_TIMEOUT": 30,
    "RETRY_TIMES": 2,
    "FEED_EXPORT_ENCODING": "utf-8",
    "LOG_LEVEL": "INFO",
}

HEADING = re.compile(r"^h[1-6]$")
HEADING_TAGS = ["h1", "h2", "h3", "h4", "h5", "h6"]
BLOCK_TAGS = HEADING_TAGS + ["p", "li", "tr", "dt", "dd", "blockquote", "pre", "figcaption", "caption"]
# A block nested in one of these is already covered by its ancestor's text.
CONTAINER_TAGS = ["p", "li", "tr", "dt", "dd", "blockquote", "pre", "figcaption", "caption"]
STRIP_SELECTOR = ("script, style, noscript, template, nav, footer, form, iframe, [hidden], "
                  "header[role=banner], [role=navigation], .sr-only, .visually-hidden")
FACT_HEADINGS = {"daten & fakten", "zahlen & fakten", "facts & figures", "key facts",
                 "auf einen blick", "at a glance"}
BOILERPLATE_HEADINGS = ("newsletter", "quicklinks", "studiengangdatenbank", "social media",
                        "teilen", "share this")
MIN_SECTION_CHARS = 40     # shorter sections are merged into the next one
MAX_SECTION_CHARS = 1400   # longer sections are split so each record fits one ingest chunk
SKIP_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp", ".zip", ".mp4", ".mp3",
                   ".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ics", ".vcf")
# Archives with thousands of old press/news pages: slow to crawl, no value for the assistant.
SKIP_PATHS = re.compile(r"/(?:pressearchiv|press-archive|news-?archiv|newsarchive)(?:/|$)", re.I)
MIN_PAGE_CHARS = 200      # pages yielding less text are listed in empty_pages.csv
# Typical mount points of JavaScript apps (React, Vue, Angular, Alpine) that fill in content later.
JS_APP_SELECTOR = "#app, #root, [data-reactroot], [ng-app], [ng-version], [v-cloak], [x-data]"
SOFT_404_PATH =re.compile(r"/(?:404|error|not-found|seite-nicht-gefunden)(?:\.html?)?/?$", re.I)
INVISIBLE = dict.fromkeys(map(ord, "­​‌‍﻿"), None)


def normalized_url(url):
    """Canonical form used for IDs and de-duplication: no fragment, trailing slash on directories."""
    parts = urlsplit(url)
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    path = re.sub(r"/index\.(?:html?|php)$", "/", path)
    if not path.endswith("/") and "." not in path.rsplit("/", 1)[-1]:
        path += "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, parts.query, ""))


def clean_text(value):
    value = value.translate(INVISIBLE)
    value = re.sub(r"\s+", " ", value)
    value = re.sub(r"\s+([,.;:!?)\]])", r"\1", value)  # "Würzburg , CAIRO" -> "Würzburg, CAIRO"
    value = re.sub(r"([(\[])\s+", r"\1", value)
    return value.strip()


def text(node):
    return clean_text(node.get_text(" ", strip=True))


def block_text(node):
    if node.name == "tr":
        cells = [text(cell) for cell in node.find_all(["th", "td"])]
        return " | ".join(cell for cell in cells if cell) or text(node)
    return text(node)


def normalized_heading(value):
    value = re.sub(r"\s*(?:&|\+|\bund\b|\band\b)\s*", " & ", value.casefold())
    return re.sub(r"\s+", " ", value).strip().rstrip(":")


def content_hash(record):
    payload = {key: record.get(key) for key in ("record_type", "question", "answer", "content",
                                                 "programme_details")}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def is_pdf(url):
    return urlsplit(url).path.lower().endswith(".pdf")


def _content_root(soup):
    main = soup.find("main") or soup.select_one("[role=main]") or soup.select_one(
        "div#content, section#content, article#content")
    if main is not None:
        return main
    body = soup.body
    if body is None:
        return None
    for node in body.select("header, aside, [role=complementary], [role=banner]"):
        node.decompose()
    return body


def _sections(main, page_title):
    """Split the remaining main content into (heading path, [text blocks]) by h1-h6."""
    # Accordion toggles that are not headings act as headings for the panel below them.
    for toggle in main.select("[data-toggle=collapse], [data-bs-toggle=collapse]"):
        if not HEADING.match(toggle.name) and not toggle.find_parent(HEADING_TAGS + CONTAINER_TAGS):
            toggle.name = "h6"
    raw, stack, path, blocks = [], {}, "", []
    for node in main.find_all(BLOCK_TAGS):
        if node.find_parent(CONTAINER_TAGS):
            continue
        if HEADING.match(node.name):
            heading = text(node)
            if not heading:
                continue
            raw.append((path, blocks))
            level = int(node.name[1])
            stack = {lvl: value for lvl, value in stack.items() if lvl < level}
            stack[level] = heading
            path, blocks = " > ".join(stack[lvl] for lvl in sorted(stack)), []
        else:
            value = block_text(node)
            if value:
                blocks.append(value)
    raw.append((path, blocks))

    sections, carry = [], []
    for path, blocks in raw:
        if any(normalized_heading(part).startswith(BOILERPLATE_HEADINGS) for part in path.split(" > ")):
            continue
        blocks = carry + blocks
        if sum(len(block) for block in blocks) < MIN_SECTION_CHARS:
            # Too short to stand alone (e.g. one contact line): keep it with the next section.
            carry = ([path.rsplit(" > ", 1)[-1]] if path and blocks and not carry else []) + blocks
            continue
        carry = []
        sections.append((path or page_title, blocks))
    if carry and sections:
        sections[-1][1].extend(carry)
    elif carry and sum(len(block) for block in carry) >= MIN_SECTION_CHARS:
        sections.append((page_title, carry))

    parts = []
    for path, blocks in sections:
        current = []
        for block in blocks:
            if current and sum(len(b) + 1 for b in current) + len(block) > MAX_SECTION_CHARS:
                parts.append((path, current))
                current = []
            current.append(block)
        if current:
            parts.append((path, current))
    return parts


def extract_records(html, url):
    soup = BeautifulSoup(html, "html.parser")
    main = _content_root(soup)
    if main is None:
        return []
    for node in main.select(STRIP_SELECTOR):
        node.decompose()
    for node in main.select("[aria-hidden=true]"):
        # Collapsed accordion/tab panels hold real content; only drop decorative hidden nodes.
        if not {"collapse", "tab-pane"} & set(node.get("class") or []):
            node.decompose()
    url = normalized_url(url)
    language = str((soup.find("html") or {}).get("lang", "unknown")).lower().split("-")[0].split("_")[0]
    # "Studies :: Technical University of ..." -> "Studies"
    title = re.split(r"\s*::\s*", clean_text(soup.title.get_text(" ")))[0].strip() if soup.title else ""
    if not title:
        h1 = main.find("h1")
        title = (text(h1) if h1 else "") or urlsplit(url).path.strip("/") or urlsplit(url).hostname
    verified = datetime.now(timezone.utc).date().isoformat()

    def record(kind, key, content):
        identity = f"{url}|{language}|{kind}|{key}"
        result = dict(document_id="thws_" + hashlib.sha256(identity.encode()).hexdigest()[:24],
                      record_type=kind, page_title=title, language=language,
                      source_url=url, source_last_verified=verified, **content)
        result["content_hash"] = content_hash(result)
        return result

    def heading_before(node):
        heading = node.find_previous(HEADING_TAGS)
        return text(heading) if heading else "FAQ"

    records = []
    for question in main.select("dt.tx-irfaq-dynheader"):
        answer = question.find_next_sibling()
        if answer and answer.name == "dd" and text(question) and text(answer):
            records.append(record("faq", text(question), {"question": text(question),
                                                          "answer": text(answer),
                                                          "section": heading_before(question)}))
            question.decompose()
            answer.decompose()
    for detail in main.select("details"):
        summary = detail.find("summary", recursive=False)
        if summary:
            section = heading_before(detail)
            question_text = text(summary)
            summary.extract()
            answer_text = text(detail)
            if question_text and answer_text:
                records.append(record("faq", question_text, {"question": question_text,
                                                             "answer": answer_text,
                                                             "section": section}))
            detail.decompose()

    for heading in main.find_all(HEADING):
        if normalized_heading(text(heading)) not in FACT_HEADINGS:
            continue
        container = heading.find_parent("div", class_="inner-col-align") or heading.parent
        details, used = {}, []
        for paragraph in container.find_all("p"):
            # Do not include neighbouring sections within the same container.
            if paragraph.find_previous(HEADING) is not heading:
                continue
            label = paragraph.find(["b", "strong"])
            if label is None:
                continue
            key = text(label).rstrip(":").strip()
            label.extract()
            value = text(paragraph).lstrip(": ")
            if key and value:
                details[key] = " | ".join(filter(None, [details.get(key), value]))
                used.append(paragraph)
        if details:
            records.append(record("programme", "facts", {"programme_details": details,
                                                         "section": text(heading)}))
            for paragraph in used:
                paragraph.decompose()
            break

    # Everything not captured above (descriptions, accordions, requirements, contacts, ...).
    occurrences = {}
    for path, blocks in _sections(main, title):
        occurrences[path] = occurrences.get(path, 0) + 1
        records.append(record("page", f"{path}|{occurrences[path]}",
                              {"section": path, "content": "\n".join(blocks)}))
    return records


def validate_record(record):
    if not isinstance(record, dict):
        return ["Record must be an object"]
    errors = []
    for field in ("document_id", "record_type", "page_title", "language", "source_url", "source_last_verified"):
        if not isinstance(record.get(field), str) or not record[field].strip():
            errors.append(f"Missing or invalid {field}")
    for field in ("section", "content_hash"):
        if field in record and not isinstance(record[field], str):
            errors.append(f"Invalid {field}")
    if record.get("record_type") == "programme":
        details = record.get("programme_details")
        if not isinstance(details, dict) or not details:
            errors.append("programme_details must be a nonempty object")
        elif any(not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip()
                 for k, v in details.items()):
            errors.append("Programme fields must contain nonempty strings")
    elif record.get("record_type") == "page":
        if not isinstance(record.get("content"), str) or not record["content"].strip():
            errors.append("Missing or invalid content")
    elif record.get("record_type") == "faq":
        for field in ("question", "answer"):
            if not isinstance(record.get(field), str) or not record[field].strip():
                errors.append(f"Missing or invalid {field}")
    else:
        errors.append("Unknown record_type")
    return errors


def load_records(path):
    records, errors, seen = [], [], set()
    with Path(path).open(encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                errors.append(f"Line {number}: Invalid JSON")
                continue
            problems = validate_record(record)
            if not problems:
                if record["document_id"] in seen:
                    problems.append("Duplicate document_id")
                seen.add(record["document_id"])
            errors.extend(f"Line {number}: {problem}" for problem in problems)
            if not problems:
                records.append(record)
    if not records:
        errors.append("No valid records found")
    if errors:
        raise ValueError("\n".join(errors))
    return records


def export_csv(records, path):
    """Write records in the column layout read by ingest.py (plus a few provenance columns)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = ["record_id", "question", "answer", "topic", "section", "source_id",
              "source_url", "source_last_verified", "language", "record_type", "content_hash"]
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for record in records:
            kind, title = record["record_type"], record["page_title"]
            section = record.get("section") or kind
            if kind == "faq":
                question, answer = record["question"], record["answer"]
            elif kind == "programme":
                question = f"{title}: {section}"
                answer = "\n".join(f"{key}: {value}" for key, value in record["programme_details"].items())
            else:
                question, answer = section.rsplit(" > ", 1)[-1], record["content"]
            writer.writerow(dict(record_id=record["document_id"], question=question, answer=answer,
                                 topic=title, section=section,
                                 source_id=urlsplit(record["source_url"]).hostname or "thws.de",
                                 source_url=record["source_url"],
                                 source_last_verified=record["source_last_verified"],
                                 language=record["language"], record_type=kind,
                                 content_hash=record.get("content_hash") or content_hash(record)))


def _write_csv(path, header, rows):
    with Path(path).open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(header)
        writer.writerows(rows)


class ThwsSpider(scrapy.Spider):
    name = "thws"
    allowed_domains = ["thws.de"]
    start_urls = [
        "https://www.thws.de/studium-an-der-thws/bewerbung-immatrikulation-pruefungen-praktikum/studiengaenge/artificial-intelligence/",
    ]

    def __init__(self, urls=None, urls_file=None, follow="false", pdf_links_file=None,
                 failed_urls_file=None, empty_pages_file=None, max_pages_per_site=0, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Per-host budget, so one large site (www) cannot use up the whole crawl.
        self.max_pages_per_site = int(max_pages_per_site or 0)
        self.per_site = {}
        self.queued = set()
        self.empty_pages = []
        self.empty_pages_file = empty_pages_file
        if follow.lower() not in {"true", "false"}:
            raise ValueError("follow must be true or false")
        self.seen = set()
        self.content_seen = set()
        self.pdf_links = {}
        self.failed = []
        self.pdf_links_file = pdf_links_file
        self.failed_urls_file = failed_urls_file
        self.follow_links = follow.lower() == "true"
        if urls:
            self.start_urls = [url.strip() for url in urls.split(",") if url.strip()]
        if urls_file:
            file_urls = [line.strip() for line in Path(urls_file).read_text(encoding="utf-8-sig").splitlines()
                         if line.strip() and not line.lstrip().startswith("#")]
            self.start_urls = (self.start_urls if urls else []) + file_urls
        if not self.start_urls:
            raise ValueError("At least one seed URL is required")
        for url in self.start_urls:
            if not self.is_thws_url(url) or urlsplit(url).query:
                raise ValueError("Seed URLs must use HTTPS on thws.de or a THWS subdomain, without queries")
        self.scopes = [(urlsplit(url).hostname, urlsplit(url).path.rstrip("/"))
                       for url in self.start_urls]

    @staticmethod
    def is_thws_url(url):
        try:
            parsed = urlsplit(url)
            host = parsed.hostname or ""
            return (parsed.scheme == "https" and (host == "thws.de" or host.endswith(".thws.de"))
                    and not parsed.username and not parsed.password and parsed.port in (None, 443))
        except ValueError:
            return False

    def should_follow(self, url):
        if not self.is_thws_url(url):
            return False
        parsed = urlsplit(url)
        if parsed.query or is_pdf(url) or parsed.path.lower().endswith(SKIP_EXTENSIONS):
            return False
        if SKIP_PATHS.search(parsed.path):
            return False
        return any(parsed.hostname == host and
                   (not path or parsed.path.rstrip("/") == path or parsed.path.startswith(path + "/"))
                   for host, path in self.scopes)

    async def start(self):
        for url in self.start_urls:
            url = normalized_url(url)
            if url not in self.queued:
                self.queued.add(url)
                host = urlsplit(url).hostname
                self.per_site[host] = self.per_site.get(host, 0) + 1
            yield scrapy.Request(url, callback=self.parse, errback=self.on_error)

    def on_error(self, failure):
        request = failure.request
        if failure.check(HttpError):
            reason = f"HTTP {failure.value.response.status}"
        else:
            reason = f"{type(failure.value).__name__}: {failure.value}"[:300]
        self.failed.append((request.url, reason, request.meta.get("depth", 0)))
        self.crawler.stats.inc_value("thws/failed_requests")
        self.logger.warning("Request failed (%s): %s", reason, request.url)

    def parse(self, response):
        if not self.is_thws_url(response.url):
            self.logger.warning("Skipping response outside THWS: %s", response.url)
            return
        if not isinstance(response, scrapy.http.HtmlResponse):
            return
        # THWS answers missing pages with a redirect to /404.html (HTTP 200): a "soft 404".
        title = clean_text(response.css("title::text").get() or "")
        if SOFT_404_PATH.search(urlsplit(response.url).path) or re.match(r"404\b", title):
            requested = (response.meta.get("redirect_urls") or [response.url])[0]
            self.failed.append((requested, "soft 404 (redirected to error page)", response.meta.get("depth", 0)))
            self.crawler.stats.inc_value("thws/failed_requests")
            self.logger.warning("Page not found (soft 404): %s", requested)
            return
        records = extract_records(response.text, response.url)
        last_modified = response.headers.get("Last-Modified")
        emitted = 0
        for record in records:
            errors = validate_record(record)
            if errors:
                self.logger.warning("Invalid record at %s: %s", response.url, errors)
                continue
            if record["document_id"] in self.seen:
                continue
            if record["content_hash"] in self.content_seen:
                # Same text already stored from another page (contact boxes, teasers, ...).
                self.crawler.stats.inc_value("thws/duplicate_content_skipped")
                continue
            self.seen.add(record["document_id"])
            self.content_seen.add(record["content_hash"])
            if last_modified:
                record["http_last_modified"] = last_modified.decode("latin-1")
            emitted += 1
            yield record
        self.crawler.stats.inc_value("thws/records_extracted", emitted)
        if not records:
            self.crawler.stats.inc_value("thws/pages_without_records")
            self.logger.warning("No supported main content found: %s", response.url)
        extracted = sum(len(r.get("content") or r.get("answer") or str(r.get("programme_details") or ""))
                        for r in records)
        if extracted < MIN_PAGE_CHARS:
            scripts = len(response.css("script"))
            app_root = bool(response.css(JS_APP_SELECTOR))
            noscript = bool(response.css("noscript"))
            # Script count alone is no signal: every THWS page ships ~40 script tags.
            media = len(response.css("main img, main video, main iframe, [role=main] img"))
            if app_root:
                hint = "likely JavaScript-rendered: try scrapy-playwright"
            elif media:
                hint = "mostly images/video/link tiles: probably nothing to scrape"
            else:
                hint = "little or no text: open the page and check (layout, selectors or JavaScript)"
            self.empty_pages.append((response.url, extracted, scripts, "yes" if app_root else "no",
                                     "yes" if noscript else "no", hint))
            self.crawler.stats.inc_value("thws/empty_pages")
            self.logger.warning("Little or no content (%s chars, %s): %s", extracted, hint, response.url)

        for link in response.css("a[href]"):
            url = response.urljoin(link.attrib["href"])
            if is_pdf(url) and self.is_thws_url(url):
                # Listed for review instead of downloaded (most sit under robots-disallowed paths).
                label = clean_text(" ".join(link.css("::text").getall()))
                self.pdf_links.setdefault(normalized_url(url), (label, response.url))
            elif self.follow_links and self.should_follow(url):
                # Links anywhere on the page (incl. the section sidebar) are followed,
                # but only inside the seed sections, so header/footer links stay out of scope.
                url = normalized_url(url)
                if url in self.queued:
                    continue
                host = urlsplit(url).hostname
                if self.max_pages_per_site and self.per_site.get(host, 0) >= self.max_pages_per_site:
                    self.crawler.stats.inc_value(f"thws/site_limit_reached/{host}")
                    continue
                self.queued.add(url)
                self.per_site[host] = self.per_site.get(host, 0) + 1
                yield response.follow(url, callback=self.parse, errback=self.on_error)

    def closed(self, reason):
        if self.pdf_links_file:
            _write_csv(self.pdf_links_file, ["pdf_url", "link_text", "found_on"],
                       [(url, label, page) for url, (label, page) in sorted(self.pdf_links.items())])
        if self.failed_urls_file:
            _write_csv(self.failed_urls_file, ["url", "reason", "depth"], self.failed)
        if self.empty_pages_file:
            _write_csv(self.empty_pages_file, ["url", "extracted_chars", "script_tags", "js_app_root",
                                               "has_noscript", "hint"], self.empty_pages)


def _run_options(output):
    defaults = {"urls_file": str(URLS), "follow": True, "depth": DEFAULT_DEPTH,
                "max_pages": DEFAULT_MAX_PAGES, "max_pages_per_site": 0, "cache": False}
    manifest = Path(output) / "run.json"
    if manifest.exists():
        defaults.update(json.loads(manifest.read_text(encoding="utf-8")).get("options", {}))
    return defaults


def run_crawl(jsonl, log):
    """Run Scrapy directly; options come from the run.json written next to ``jsonl``.

    Returns the crawl stats. Per-page failures do not abort the run; they are listed in
    failed_urls.csv and reported by main().
    """
    output = Path(jsonl).parent
    options = _run_options(output)
    settings = {**SETTINGS, "LOG_FILE": str(log),
                "DEPTH_LIMIT": int(options["depth"]),
                "CLOSESPIDER_PAGECOUNT": int(options["max_pages"]),
                "FEEDS": {str(jsonl): {"format": "jsonlines", "overwrite": True}}}
    if options["cache"]:
        # Re-runs while tuning extraction are served locally instead of hitting THWS again.
        settings.update({"HTTPCACHE_ENABLED": True, "HTTPCACHE_EXPIRATION_SECS": 24 * 3600,
                         "HTTPCACHE_DIR": str(ROOT / "data" / "raw" / "crawls" / ".httpcache"),
                         "HTTPCACHE_IGNORE_HTTP_CODES": [429, 500, 502, 503, 504]})
    process = CrawlerProcess(settings)
    crawler = process.create_crawler(ThwsSpider)
    failures = []
    deferred = process.crawl(crawler, urls_file=options["urls_file"],
                             follow="true" if options["follow"] else "false",
                             max_pages_per_site=options["max_pages_per_site"],
                             pdf_links_file=str(output / "pdf_links.csv"),
                             failed_urls_file=str(output / "failed_urls.csv"),
                             empty_pages_file=str(output / "empty_pages.csv"))
    deferred.addErrback(lambda failure: failures.append(str(failure)))
    process.start()
    if failures:
        raise ValueError("Crawl failed: " + "; ".join(failures))
    stats = crawler.stats.get_stats()
    if not stats.get("finish_reason"):
        raise ValueError("Crawl did not start; see crawl.log")
    return stats


def compare_with_previous(output, records):
    """Diff this run against the latest earlier run with the same seeds (for incremental updates)."""
    manifest = json.loads((output / "run.json").read_text(encoding="utf-8"))
    previous = None
    for folder in sorted(output.parent.iterdir(), reverse=True):
        if folder == output or not (folder / "records.jsonl").exists() or not (folder / "run.json").exists():
            continue
        try:
            if json.loads((folder / "run.json").read_text(encoding="utf-8")).get("seeds") == manifest["seeds"]:
                previous = folder
                break
        except (OSError, ValueError):
            continue
    if previous is None:
        return None
    previous_reason = json.loads((previous / "run.json").read_text(encoding="utf-8")).get("finish_reason")
    # A crawl cut off by the page limit visits a different subset of pages each time, so
    # missing records only mean "removed from the website" when both crawls were complete.
    complete = manifest.get("finish_reason") == "finished" and previous_reason == "finished"
    old = {}
    with (previous / "records.jsonl").open(encoding="utf-8") as stream:
        for line in stream:
            try:
                record = json.loads(line)
                old[record["document_id"]] = (record.get("content_hash") or content_hash(record),
                                              record.get("source_url"))
            except (ValueError, KeyError, TypeError):
                continue
    new = {r["document_id"]: (r.get("content_hash") or content_hash(r), r["source_url"]) for r in records}
    changes = {
        "compared_with": previous.name,
        "added": sorted(doc for doc in new if doc not in old),
        "changed": sorted(doc for doc in new if doc in old and old[doc][0] != new[doc][0]),
        "removed": sorted(doc for doc in old if doc not in new) if complete else [],
        "removed_checked": complete,
    }
    changes["pages_affected"] = sorted({(new.get(doc) or old.get(doc))[1] or "" for key in
                                        ("added", "changed", "removed") for doc in changes[key]})
    (output / "changes.json").write_text(json.dumps(changes, indent=2, ensure_ascii=False), encoding="utf-8")
    return changes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Check setup without downloading pages")
    parser.add_argument("--urls-file", type=Path, help="Seed URL file (default: scraper_urls.txt)")
    parser.add_argument("--depth", type=int, default=DEFAULT_DEPTH, help="Link depth from each seed")
    parser.add_argument("--max-pages", type=int, default=DEFAULT_MAX_PAGES,
                        help="Approximate page limit (0 = unlimited)")
    parser.add_argument("--max-pages-per-site", type=int, default=0,
                        help="Page limit for each host, e.g. www.thws.de (0 = unlimited)")
    parser.add_argument("--no-follow", action="store_true", help="Only scrape the seed URLs")
    parser.add_argument("--cache", action="store_true", help="Cache responses for 24h (for development)")
    parser.add_argument("--out", type=Path, help="Output root folder (default: data/raw/crawls/)")
    args = parser.parse_args()
    if args.depth < 0 or args.max_pages < 0 or args.max_pages_per_site < 0:
        print("Setup error: --depth and page limits must be >= 0", file=sys.stderr)
        return 1
    urls_file = (args.urls_file or URLS).resolve()
    out_root = args.out or ROOT / "data" / "raw" / "crawls"
    try:
        spider = ThwsSpider(urls_file=str(urls_file), follow="false" if args.no_follow else "true")
    except (OSError, ValueError) as error:
        print(f"Setup error: {error}", file=sys.stderr)
        return 1
    if args.check:
        print(f"Ready: {len(spider.start_urls)} starting URLs in {urls_file}")
        print(f"Output folder: {out_root}")
        return 0

    run_name = datetime.now().strftime("%Y-%m-%d_%H-%M-%S") + "_" + uuid4().hex[:6]
    output = out_root / run_name
    jsonl, csv_path, log = (output / name for name in ("records.jsonl", "records.csv", "crawl.log"))
    options = {"urls_file": str(urls_file), "follow": not args.no_follow, "depth": args.depth,
               "max_pages": args.max_pages, "max_pages_per_site": args.max_pages_per_site,
               "cache": args.cache}
    scope = "and their section links" if options["follow"] else "(no link following)"
    print(f"Scraping {len(spider.start_urls)} starting URLs {scope}.", flush=True)
    print(f"Progress log: {log}", flush=True)
    per_site = f", {args.max_pages_per_site} per site" if args.max_pages_per_site else ""
    print(f"Limits: depth {args.depth}, approximately {args.max_pages or 'unlimited'} pages{per_site}. "
          "Press Ctrl+C to stop.", flush=True)
    try:
        output.mkdir(parents=True)
        (output / "run.json").write_text(json.dumps(
            {"started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
             "seeds": spider.start_urls, "options": options}, indent=2), encoding="utf-8")
        stats = run_crawl(jsonl, log) or {}
        manifest = json.loads((output / "run.json").read_text(encoding="utf-8"))
        manifest.update(finish_reason=stats.get("finish_reason"),
                        finished_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        pages=stats.get("response_received_count"),
                        failed_requests=stats.get("thws/failed_requests", 0))
        (output / "run.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        records = load_records(jsonl)
        export_csv(records, csv_path)
        changes = compare_with_previous(output, records)
    except KeyboardInterrupt:
        print(f"Stopped. Partial output, if any, is in {output}", file=sys.stderr)
        return 130
    except (OSError, ValueError) as error:
        print(f"Could not complete export: {error}\nSee {log}", file=sys.stderr)
        return 1

    print(f"Saved {len(records)} validated records.")
    print(f"JSONL: {jsonl}\nCSV:   {csv_path}\nLog:   {log}")
    if (output / "pdf_links.csv").exists():
        print(f"PDFs:  {output / 'pdf_links.csv'} (linked documents, not downloaded)")
    if changes:
        removed = (f"{len(changes['removed'])} removed" if changes["removed_checked"]
                   else "removals not checked (a crawl hit the page limit)")
        print(f"Changes since {changes['compared_with']}: {len(changes['added'])} added, "
              f"{len(changes['changed'])} changed, {removed} (details in {output / 'changes.json'})")
    reason = stats.get("finish_reason", "finished")
    failed = stats.get("thws/failed_requests", 0)
    if failed:
        print(f"Warning: {failed} requests failed; see {output / 'failed_urls.csv'}", file=sys.stderr)
    empty = stats.get("thws/empty_pages", 0)
    if empty:
        print(f"Warning: {empty} pages had little or no text (possibly JavaScript); "
              f"see {output / 'empty_pages.csv'}", file=sys.stderr)
    if reason == "closespider_pagecount":
        print("Note: page limit reached; raise --max-pages for full coverage.", file=sys.stderr)
    elif reason != "finished":
        print(f"Warning: crawl ended early ({reason}); output is partial.", file=sys.stderr)
        return 130 if reason == "shutdown" else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
