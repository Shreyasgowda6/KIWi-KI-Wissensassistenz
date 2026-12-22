"""Filter scraped THWS records down to what is useful for KIWi.

Reads records.jsonl from one or more scraper run folders, removes off-topic content,
de-duplicates across runs and writes a new folder with:
  records.jsonl        filtered records (input for JSON-based ingestion)
  records.csv          same records in the CSV layout read by ingest.py
  filter_report.json   how many records each rule removed, with example URLs

The raw scraper output is never modified.

Run:  python -m ingestion.filter_records data/raw/crawls/<run1> [data/raw/crawls/<run2> ...] [--out data/raw/crawls/filtered_x]
"""
import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from ingestion.scraper import ROOT, content_hash, export_csv, validate_record

# ---- Rules (edit here) ------------------------------------------------------------------
# Whole sites that are not student information (magazine, research institutes).
DROP_HOSTS = {"fokusorange.thws.de", "ki.thws.de", "robotik.thws.de", "wasserstofftechnik.thws.de"}
DROP_HOST_PATTERN = re.compile(r"^ttz-[a-z]+\.thws\.de$")  # technology transfer centres
# A record is dropped when any URL path segment matches one of these groups.
DROP_SEGMENTS = {
    "research": {"forschung", "research"},
    "news": {"news", "meldung", "meldungen", "news-presse", "presse", "aktuelles",
             "aktivitaeten", "pressearchiv", "news-archiv"},
    "events": {"veranstaltungen", "events", "termine"},
    "student_reports": {"erfahrungsberichte"},
    "legal_pages": {"impressum", "datenschutz", "imprint", "privacy-policy"},
    "search_pages": {"search", "suche"},
}
KEEP_LANGUAGES = {"de", "en", "unknown"}
# Timetables (vlplan/*2024ss.html etc.) older than this year are outdated.
TIMETABLE = re.compile(r"/vlplan/.*?(20\d\d)", re.I)
MIN_TIMETABLE_YEAR = datetime.now().year - 1
# ------------------------------------------------------------------------------------------


def drop_reason(record):
    """Return the name of the rule that removes this record, or None to keep it."""
    url = urlsplit(record["source_url"])
    host = url.hostname or ""
    if host in DROP_HOSTS or DROP_HOST_PATTERN.match(host):
        return f"site:{host}"
    if record.get("language", "unknown") not in KEEP_LANGUAGES:
        return f"language:{record['language']}"
    segments = {segment.lower() for segment in url.path.split("/") if segment}
    for rule, words in DROP_SEGMENTS.items():
        if segments & words:
            return rule
    match = TIMETABLE.search(url.path)
    if match and int(match.group(1)) < MIN_TIMETABLE_YEAR:
        return "old_timetable"
    return None


def iter_records(path):
    with path.open(encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            if line.strip():
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    print(f"Skipping invalid JSON: {path}:{number}", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("runs", nargs="+", type=Path, help="Scraper run folders (containing records.jsonl)")
    parser.add_argument("--out", type=Path, help="Output folder (default: data/raw/crawls/filtered_<timestamp>)")
    args = parser.parse_args()

    inputs = []
    for run in args.runs:
        path = run / "records.jsonl" if run.is_dir() else run
        if not path.exists():
            print(f"Not found: {path}", file=sys.stderr)
            return 1
        inputs.append(path)
    out = args.out or ROOT / "data" / "raw" / "crawls" / ("filtered_" + datetime.now().strftime("%Y-%m-%d_%H-%M-%S"))
    if out.exists() and any(out.iterdir()):
        print(f"Output folder is not empty: {out}", file=sys.stderr)
        return 1
    out.mkdir(parents=True, exist_ok=True)

    kept, seen_ids, seen_content = [], set(), set()
    removed, examples, total = Counter(), defaultdict(set), 0
    for path in inputs:
        for record in iter_records(path):
            total += 1
            reason = "invalid" if validate_record(record) else drop_reason(record)
            if reason is None:
                fingerprint = record.get("content_hash") or content_hash(record)
                if record["document_id"] in seen_ids or fingerprint in seen_content:
                    reason = "duplicate"
                else:
                    seen_ids.add(record["document_id"])
                    seen_content.add(fingerprint)
                    kept.append(record)
                    continue
            removed[reason] += 1
            if len(examples[reason]) < 5 and isinstance(record, dict):
                examples[reason].add(record.get("source_url", "?"))

    if not kept:
        print("No records left after filtering.", file=sys.stderr)
        return 1
    with (out / "records.jsonl").open("w", encoding="utf-8") as stream:
        for record in kept:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")
    export_csv(kept, out / "records.csv")
    report = {
        "inputs": [str(path) for path in inputs],
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "records_in": total,
        "records_kept": len(kept),
        "records_removed": sum(removed.values()),
        "removed_by_rule": dict(removed.most_common()),
        "examples": {rule: sorted(urls) for rule, urls in examples.items()},
        "kept_by_site": dict(Counter(urlsplit(r["source_url"]).hostname for r in kept).most_common()),
        "kept_by_language": dict(Counter(r["language"] for r in kept).most_common()),
    }
    (out / "filter_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"Read {total} records, kept {len(kept)}, removed {sum(removed.values())}.")
    for rule, count in removed.most_common():
        print(f"  {count:6}  {rule}")
    print(f"JSONL:  {out / 'records.jsonl'}\nCSV:    {out / 'records.csv'}\nReport: {out / 'filter_report.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
