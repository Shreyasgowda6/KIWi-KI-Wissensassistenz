import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ingestion import scraper as runner
from ingestion.scraper import ThwsSpider, export_csv, extract_records, load_records, validate_record


HTML = '''<html lang="en-GB"><head><title>Example degree</title></head><body><main>
<div class="inner-col-align"><h4>Facts <span>and</span> figures</h4>
<p><strong>Degree:</strong> MSc</p><div><p><b>Duration:</b> 3 semesters</p></div>
<h4>Contact</h4><p><b>Email:</b>contact@example.org</p></div>
<dl><dt class="tx-irfaq-dynheader">How to apply?</dt><dd>Use the portal.</dd></dl>
</main></body></html>'''


class ScrapingTests(unittest.TestCase):
    def test_launcher_validates_and_exports_into_run_folder(self):
        def fake_crawl(output, log):
            output.write_text("\n".join(json.dumps(r) for r in
                              extract_records(HTML, "https://www.thws.de/example/")), encoding="utf-8")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            urls = root / "urls.txt"
            urls.write_text("https://www.thws.de/example/\n", encoding="utf-8")
            with patch.object(runner, "ROOT", root), patch.object(runner, "URLS", urls), \
                    patch("sys.argv", ["scraper"]), \
                    patch.object(runner, "run_crawl", side_effect=fake_crawl), \
                    patch("builtins.print"):
                self.assertEqual(runner.main(), 0)
            outputs = list((root / "data" / "raw" / "crawls").glob("*/records.csv"))
            self.assertEqual(len(outputs), 1)
            self.assertIn("Use the portal.", outputs[0].read_text(encoding="utf-8"))

    def test_programme_and_faq(self):
        records = extract_records(HTML, "https://www.thws.de/degree-a/#facts")
        self.assertEqual(len(records), 2)
        programme = next(r for r in records if r["record_type"] == "programme")
        self.assertEqual(programme["programme_details"], {"Degree": "MSc", "Duration": "3 semesters"})
        self.assertEqual(programme["language"], "en")
        self.assertTrue(all(not validate_record(r) for r in records))

    def test_ids_separate_programmes_and_ignore_fragments(self):
        def identity(url):
            return extract_records(HTML, url)[0]["document_id"]
        self.assertNotEqual(identity("https://www.thws.de/a/"), identity("https://www.thws.de/b/"))
        self.assertEqual(identity("https://www.thws.de/a/"), identity("https://www.thws.de/a/#x"))

    def test_missing_main(self):
        self.assertEqual(extract_records("<html></html>", "https://www.thws.de/"), [])

    def test_bad_types_report_errors(self):
        for value in (None, [], 1, {"record_type": "programme", "programme_details": None},
                      {"record_type": "programme", "programme_details": {"Duration": 3}}):
            self.assertTrue(validate_record(value))

    def test_subdomain_seeds_and_scoped_discovery(self):
        spider = ThwsSpider(urls="https://fiw.thws.de/en/studies/,https://international.thws.de/en/", follow="true")
        self.assertTrue(spider.should_follow("https://fiw.thws.de/en/studies/contacts/"))
        self.assertTrue(spider.should_follow("https://international.thws.de/en/admissions/"))
        for url in ("https://fiw.thws.de/en/studies-other/", "https://www.thws.de/unrelated/",
                    "https://fiw.thws.de/en/studies/file.pdf", "https://fiw.thws.de/en/studies/?search=x",
                    "https://fiw.thws.de.evil.example/en/studies/", "http://fiw.thws.de/en/studies/"):
            with self.subTest(url=url):
                self.assertFalse(spider.should_follow(url))

    def test_invalid_seeds_and_seed_file(self):
        for url in ("https://evil.example/", "https://thws.de.evil.example/", "https://user:pass@thws.de/",
                    "https://thws.de:123/", "https://thws.de/?q=x"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                ThwsSpider(urls=url)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "urls.txt"
            path.write_text("# seeds\nhttps://fiw.thws.de/en/\n\n", encoding="utf-8")
            self.assertEqual(ThwsSpider(urls_file=str(path)).start_urls, ["https://fiw.thws.de/en/"])
            path.write_text("", encoding="utf-8")
            with self.assertRaises(ValueError):
                ThwsSpider(urls_file=str(path))

    def test_general_page_fallback_and_hidden_content(self):
        html = '''<html lang="de"><a id="content"></a><div role="main"><h1>Student services</h1>
        <nav>Navigation should be excluded.</nav><p hidden>Hidden content.</p>
        <p>Contact student services for questions about registration, examinations,
        and support during your studies at the university.</p></div></html>'''
        records = extract_records(html, "https://fiw.thws.de/services/")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["record_type"], "page")
        self.assertEqual(records[0]["page_title"], "Student services")
        self.assertNotIn("Hidden", records[0]["content"])
        self.assertNotIn("Navigation", records[0]["content"])
        self.assertFalse(validate_record(records[0]))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "page.csv"
            export_csv(records, path)
            self.assertIn("Contact student services", path.read_text(encoding="utf-8"))

    def test_details_faq_and_missing_answer(self):
        html = '''<main><h1>FAQ</h1><details><summary>How to apply?</summary>
        <p>Use the application portal.</p></details><dl>
        <dt class="tx-irfaq-dynheader">Unanswered</dt>
        <dt class="tx-irfaq-dynheader">Answered</dt><dd>Yes.</dd></dl></main>'''
        records = extract_records(html, "https://www.thws.de/faq/")
        self.assertEqual({r["question"] for r in records}, {"How to apply?", "Answered"})

    def test_validation_and_csv(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "records.jsonl"
            records = extract_records(HTML, "https://www.thws.de/a/")
            path.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")
            loaded = load_records(path)
            output = Path(directory) / "records.csv"
            export_csv(loaded, output)
            import csv
            with output.open(encoding="utf-8", newline="") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(len(rows), 2)
            self.assertIn("Degree: MSc", rows[1]["answer"])
            path.write_text(json.dumps(records[0]) + "\n" + json.dumps(records[0]), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Duplicate"):
                load_records(path)
            path.write_text("", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "No valid records"):
                load_records(path)


if __name__ == "__main__":
    unittest.main()

