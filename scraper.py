"""THWS scraping pipeline. Run: python scraper.py"""
import argparse
import csv
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import scrapy
from bs4 import BeautifulSoup
from scrapy.crawler import CrawlerProcess


ROOT = Path(__file__).resolve().parent
URLS = ROOT / "scraper_urls.txt"
SETTINGS = {
    "BOT_NAME": "thws_scraper",
    "USER_AGENT": "KIWi-THWS-Research-Scraper/0.1",
    "ROBOTSTXT_OBEY": True,
    "CONCURRENT_REQUESTS_PER_DOMAIN": 1,
    "DOWNLOAD_DELAY": 1,
    "AUTOTHROTTLE_ENABLED": True,
    "AUTOTHROTTLE_TARGET_CONCURRENCY": 1.0,
    "COOKIES_ENABLED": False,
    "TELNETCONSOLE_ENABLED": False,
    "REMOTE_CONTROL_ENABLED": False,
    "DEPTH_LIMIT": 2,
    "CLOSESPIDER_PAGECOUNT": 100,
    "DOWNLOAD_TIMEOUT": 30,
    "RETRY_TIMES": 2,
    "FEED_EXPORT_ENCODING": "utf-8",
    "LOG_LEVEL": "INFO",
}


def normalized_url(url):
    parts = urlsplit(url)
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path or "/", parts.query, ""))


def text(node):
    return re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip()


def extract_records(html, url):
    soup = BeautifulSoup(html, "html.parser")
    main = soup.find("main") or soup.select_one("[role=main]") or soup.select_one("div#content, section#content, article#content")
    if main is None:
        return []
    for node in main.select("script, style, nav, header, footer, form, [hidden], [aria-hidden=true]"):
        node.decompose()
    url = normalized_url(url)
    language = str((soup.find("html") or {}).get("lang", "unknown")).lower().split("-")[0].split("_")[0]
    title_node = soup.title or main.find("h1")
    title = text(title_node) if title_node else urlsplit(url).path.strip("/") or urlsplit(url).hostname
    # Keep the unmodified body for the generic fallback: facts extraction removes labels.
    body = BeautifulSoup(str(main), "html.parser")
    verified = datetime.now(timezone.utc).date().isoformat()

    def record(kind, key, content):
        identity = f"{url}|{language}|{kind}|{key}"
        return dict(document_id="thws_" + hashlib.sha256(identity.encode()).hexdigest()[:24],
                    record_type=kind, page_title=title, language=language,
                    source_url=url, source_last_verified=verified, **content)

    records = []
    for question in main.select("dt.tx-irfaq-dynheader"):
        answer = question.find_next_sibling()
        if answer and answer.name == "dd" and text(question) and text(answer):
            records.append(record("faq", text(question),
                                  {"question": text(question), "answer": text(answer)}))
    for detail in main.select("details"):
        summary = detail.find("summary", recursive=False)
        if summary:
            question_text = text(summary)
            summary.extract()
            answer_text = text(detail)
            if question_text and answer_text:
                records.append(record("faq", question_text,
                                      {"question": question_text, "answer": answer_text}))

    for heading in main.find_all(re.compile(r"^h[1-6]$")):
        if text(heading).casefold() not in {"daten & fakten", "facts and figures"}:
            continue
        container = heading.find_parent("div", class_="inner-col-align")
        if container is None:
            continue
        details = {}
        for paragraph in container.find_all("p"):
            # Do not include neighbouring sections within the same container.
            previous = paragraph.find_previous(re.compile(r"^h[1-6]$"))
            if previous is not heading:
                continue
            label = paragraph.find(["b", "strong"])
            if label is None:
                continue
            key = text(label).rstrip(":").strip()
            label.extract()
            value = text(paragraph).lstrip(": ")
            if key and value:
                details[key] = " | ".join(filter(None, [details.get(key), value]))
        if details:
            records.append(record("programme", "facts", {"programme_details": details}))
            break
    if not records:
        # Select textual blocks instead of the whole body to avoid navigation/link lists.
        blocks = [text(node) for node in body.select("h1, h2, h3, h4, h5, h6, p, li, tr")
                  if not node.find_parent(["li", "tr"])]
        content = "\n".join(block for block in blocks if block)
        if len(content) >= 80:
            records.append(record("page", "main", {"content": content}))
    return records


def validate_record(record):
    if not isinstance(record, dict):
        return ["Record must be an object"]
    errors = []
    for field in ("document_id", "record_type", "page_title", "language", "source_url", "source_last_verified"):
        if not isinstance(record.get(field), str) or not record[field].strip():
            errors.append(f"Missing or invalid {field}")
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
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = ["record_id", "question", "answer", "topic", "section", "source_id",
              "source_url", "source_last_verified"]
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for record in records:
            answer = record.get("answer") or record.get("content") or "\n".join(
                f"{key}: {value}" for key, value in record["programme_details"].items())
            writer.writerow(dict(record_id=record["document_id"],
                                 question=record.get("question", record["page_title"]),
                                 answer=answer, topic=record["page_title"],
                                 section=record["record_type"], source_id=record["document_id"],
                                 source_url=record["source_url"],
                                 source_last_verified=record["source_last_verified"]))



class ThwsSpider(scrapy.Spider):
    name = "thws"
    allowed_domains = ["thws.de"]
    start_urls = [
        "https://www.thws.de/studium-an-der-thws/bewerbung-immatrikulation-pruefungen-praktikum/studiengaenge/artificial-intelligence/",
    ]

    def __init__(self, urls=None, urls_file=None, follow="false", *args, **kwargs):
        super().__init__(*args, **kwargs)
        if follow.lower() not in {"true", "false"}:
            raise ValueError("follow must be true or false")
        self.seen = set()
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
        if parsed.query or parsed.path.lower().endswith(
                (".pdf", ".jpg", ".jpeg", ".png", ".zip", ".svg", ".mp4", ".docx", ".xlsx")):
            return False
        return any(parsed.hostname == host and
                   (not path or parsed.path.rstrip("/") == path or parsed.path.startswith(path + "/"))
                   for host, path in self.scopes)

    def parse(self, response):
        if not self.is_thws_url(response.url):
            self.logger.warning("Skipping response outside THWS: %s", response.url)
            return
        if not isinstance(response, scrapy.http.HtmlResponse):
            return
        records = extract_records(response.text, response.url)
        for record in records:
            errors = validate_record(record)
            if errors:
                self.logger.warning("Invalid record at %s: %s", response.url, errors)
                continue
            if record["document_id"] not in self.seen:
                self.seen.add(record["document_id"])
                yield record
        self.crawler.stats.inc_value("thws/records_extracted", len(records))
        if not records:
            self.crawler.stats.inc_value("thws/pages_without_records")
            self.logger.warning("No supported main content found: %s", response.url)
        if self.follow_links:
            for href in response.css("main a::attr(href), [role=main] a::attr(href), #content a::attr(href)").getall():
                url = response.urljoin(href)
                if self.should_follow(url):
                    yield response.follow(url, callback=self.parse)


def run_crawl(jsonl, log):
    """Run Scrapy directly; no project config or subprocess launcher required."""
    settings = {**SETTINGS, "LOG_FILE": str(log),
                "FEEDS": {str(jsonl): {"format": "jsonlines", "overwrite": True}}}
    process = CrawlerProcess(settings)
    crawler = process.create_crawler(ThwsSpider)
    failures = []
    deferred = process.crawl(crawler, urls_file=str(URLS), follow="true")
    deferred.addErrback(lambda failure: failures.append(str(failure)))
    process.start()
    if failures:
        raise ValueError("Crawl failed: " + "; ".join(failures))
    stats = crawler.stats.get_stats()
    if stats.get("finish_reason") not in {"finished", "closespider_pagecount"}:
        raise ValueError(f"Crawl did not finish normally: {stats.get('finish_reason', 'startup failure')}")
    if stats.get("log_count/ERROR", 0):
        raise ValueError("Crawl encountered errors; review crawl.log and partial JSONL before using the data")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Check setup without downloading pages")
    args = parser.parse_args()
    try:
        spider = ThwsSpider(urls_file=str(URLS), follow="true")
    except (OSError, ValueError) as error:
        print(f"Setup error: {error}", file=sys.stderr)
        return 1
    if args.check:
        print(f"Ready: {len(spider.start_urls)} starting URLs in {URLS}")
        print(f"Output folder: {ROOT / 'scraped'}")
        return 0

    run_name = datetime.now().strftime("%Y-%m-%d_%H-%M-%S") + "_" + uuid4().hex[:6]
    output = ROOT / "scraped" / run_name
    jsonl, csv_path, log = (output / name for name in ("records.jsonl", "records.csv", "crawl.log"))
    print(f"Scraping {len(spider.start_urls)} starting URLs and their section links.", flush=True)
    print(f"Progress log: {log}", flush=True)
    print("Limits: depth 2, approximately 100 pages. Press Ctrl+C to stop.", flush=True)
    try:
        output.mkdir(parents=True)
        run_crawl(jsonl, log)
        records = load_records(jsonl)
        export_csv(records, csv_path)
    except KeyboardInterrupt:
        print(f"Stopped. Partial output, if any, is in {output}", file=sys.stderr)
        return 130
    except (OSError, ValueError) as error:
        print(f"Could not complete export: {error}\nSee {log}", file=sys.stderr)
        return 1
    print(f"Saved {len(records)} validated records.")
    print(f"JSONL: {jsonl}\nCSV:   {csv_path}\nLog:   {log}")
    print("Check crawl.log for skipped pages, request errors, and crawl-limit status.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
