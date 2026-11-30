"""Invoice rendering, input validation, atomic numbering and the Streamlit workflow."""

import io
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from unittest.mock import patch

from google.api_core.exceptions import AlreadyExists, ServiceUnavailable
from pypdf import PdfReader
from streamlit.testing.v1 import AppTest

from modules import invoice


def pdf_text(document: bytes) -> str:
    # The riel sign is drawn in a separate font, which pypdf extracts as its own line.
    return PdfReader(io.BytesIO(document)).pages[0].extract_text().replace("\u17db\n", "\u17db")


class Registry:
    def __init__(self):
        self.rows = {}
        self.lock = threading.Lock()

    def collection(self, name):
        assert name == invoice.NUMBER_COLLECTION
        return self

    def document(self, code):
        registry = self

        class Document:
            def create(self, record, **kwargs):
                with registry.lock:
                    if code in registry.rows:
                        raise AlreadyExists("Code already reserved")
                    registry.rows[code] = record.copy()

        return Document()


class InvoiceTests(unittest.TestCase):
    def test_pdf_replaces_all_requested_fields_and_keeps_customer(self):
        for append_date in (False, True):
            with self.subTest(append_date=append_date):
                result = invoice.render_invoice_pdf("A1B2C", date(2026, 11, 17), append_date)
                pdf = PdfReader(io.BytesIO(result))
                source = PdfReader(invoice.TEMPLATE_PATH)
                self.assertEqual(len(pdf.pages), 1)
                self.assertEqual(pdf.pages[0].mediabox, source.pages[0].mediabox)
                text = pdf.pages[0].extract_text()
                self.assertIn(invoice.CUSTOMER, text)
                self.assertIn(invoice.DEFAULT_DESCRIPTION, text)
                self.assertIn("17 November 2026", text)
                self.assertEqual(text.count("$85.00 SGD"), 3)
                self.assertIn("A1B2C-20261117" if append_date else "A1B2C\n", text)
                self.assertNotIn("$400.00", text)
                self.assertNotIn("50% Deposit", text)
                # Original embedded artwork and payment details are kept byte-for-byte.
                self.assertEqual(pdf.pages[0]["/Resources"]["/XObject"]["/I0"].get_data(),
                                 source.pages[0]["/Resources"]["/XObject"]["/I0"].get_data())

    def test_pdf_uses_custom_description_and_amount(self):
        result = invoice.render_invoice_pdf("A1B2C", date(2026, 11, 17), description="  Website\n retainer – December  ",
                                            amount_minor=123450)
        text = PdfReader(io.BytesIO(result)).pages[0].extract_text()
        self.assertIn("Website retainer – December", text)
        self.assertNotIn(invoice.DEFAULT_DESCRIPTION, text)
        self.assertEqual(text.count("$1,234.50 SGD"), 3)
        self.assertNotIn("$85.00", text)

    def test_long_description_shrinks_to_fit_and_largest_amount_fits(self):
        long_text = "CrisisRadar with Browserbase Pro - Oyoshi - Monthly retainer and support"
        self.assertLess(invoice.description_font_size(long_text), 14)
        self.assertEqual(invoice.description_font_size(invoice.DEFAULT_DESCRIPTION), 14)
        result = invoice.render_invoice_pdf("A1B2C", date(2026, 11, 17), description=long_text,
                                            amount_minor=invoice.CURRENCIES["SGD"].max_minor)
        text = PdfReader(io.BytesIO(result)).pages[0].extract_text()
        self.assertIn(long_text, text)
        self.assertEqual(text.count("$999,999.99 SGD"), 3)

    def test_invalid_description_and_amount_are_rejected(self):
        for description in ["", "   ", None, 12, "x" * (invoice.MAX_DESCRIPTION_LENGTH + 1),
                            "W" * invoice.MAX_DESCRIPTION_LENGTH, "Logo design ✓", "Logo 中文",
                            "Tab\x00control"]:
            with self.subTest(description=description), self.assertRaises(ValueError):
                invoice.normalize_description(description)
        for amount in [0, -100, invoice.CURRENCIES["SGD"].max_minor + 1, 85.0, "8500", None, True]:
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                invoice.validate_amount(amount)
        for amount, currency in [(0, "KHR"), (invoice.CURRENCIES["KHR"].max_minor + 1, "KHR"),
                                 (8500, "EUR"), (8500, None), (8500, "sgd")]:
            with self.subTest(amount=amount, currency=currency), self.assertRaises(ValueError):
                invoice.validate_amount(amount, currency)
        self.assertEqual(invoice.format_amount(1), "$0.01 SGD")
        self.assertEqual(invoice.format_amount(100000), "$1,000.00 SGD")
        self.assertEqual(invoice.format_amount(100000, "USD"), "$1,000.00 USD")
        self.assertEqual(invoice.format_amount(350000, "KHR"), "\u17db350,000 KHR")
        self.assertEqual(invoice.format_amount(1, "KHR"), "\u17db1 KHR")

    def test_riel_and_us_dollar_amounts_are_printed(self):
        for currency, minor, printed in [("KHR", 350000, "\u17db350,000 KHR"),
                                         ("KHR", invoice.CURRENCIES["KHR"].max_minor, "\u17db999,999,999 KHR"),
                                         ("USD", 6500, "$65.00 USD")]:
            with self.subTest(currency=currency, minor=minor):
                result = invoice.render_invoice_pdf("A1B2C", date(2026, 11, 17), amount_minor=minor,
                                                    currency=currency)
                pdf = PdfReader(io.BytesIO(result))
                text = pdf_text(result)
                self.assertEqual(text.count(printed), 3)
                self.assertNotIn("SGD", text)
                fonts = {str(font["/BaseFont"]) for font in pdf.pages[0]["/Resources"]["/Font"].values()}
                self.assertEqual(any("NotoSansKhmer" in font for font in fonts), currency == "KHR")
        # Every currency's widest amount fits the 97pt subtotal and total boxes.
        for code, spec in invoice.CURRENCIES.items():
            with self.subTest(code=code):
                self.assertLess(invoice._amount_width(spec.max_minor, code, bold=True), 90)

    def test_invalid_inputs_never_reserve_a_number(self):
        registry = Registry()
        with patch.object(invoice, "render_invoice_pdf") as render:
            for kwargs in ({"description": " "}, {"amount_minor": 0}, {"currency": "EUR"},
                           {"currency": "KHR", "amount_minor": 1_000_000_000}):
                with self.subTest(**kwargs), self.assertRaises(ValueError):
                    invoice.create_invoice(registry, "a@example.com", date.today(), **kwargs)
        render.assert_not_called()
        self.assertFalse(registry.rows)

    def test_custom_description_and_amount_are_recorded(self):
        registry = Registry()
        result = invoice.create_invoice(registry, "a@example.com", date(2026, 11, 17),
                                        description=" Setup  fee ", amount_minor=20000)
        record = registry.rows[result["code"]]
        self.assertEqual(record["description"], "Setup fee")
        self.assertEqual(record["amount_minor"], 20000)
        self.assertEqual(record["currency"], "SGD")
        riel = invoice.create_invoice(registry, "a@example.com", date(2026, 11, 17),
                                      amount_minor=350000, currency="KHR")
        self.assertEqual(registry.rows[riel["code"]]["currency"], "KHR")
        self.assertEqual(registry.rows[riel["code"]]["amount_minor"], 350000)
        self.assertEqual(PdfReader(io.BytesIO(result["pdf"])).pages[0].extract_text().count("$200.00 SGD"), 3)

    def test_invalid_number_date_and_suffix_are_rejected(self):
        for code, day, append in [("ABCDE1", date.today(), False), ("ZZZZZ", date.today(), False),
                                  ("abcde", date.today(), False), ("A1B2C", "2026-11-17", False),
                                  ("A1B2C", None, False), ("A1B2C", date.today(), "custom")]:
            with self.subTest(code=code, day=day, append=append), self.assertRaises(ValueError):
                invoice.invoice_number(code, day, append)

    def test_collision_retries_across_users_and_date_suffixes(self):
        registry = Registry()
        with patch.object(invoice.secrets, "token_hex", side_effect=["abcde0", "abcde9", "000011"]), \
             patch.object(invoice, "render_invoice_pdf", return_value=b"pdf"):
            first = invoice.create_invoice(registry, "first@example.com", date(2026, 11, 17))
            second = invoice.create_invoice(registry, "second@example.com", date(2026, 12, 1), True)
        self.assertEqual(first["number"], "ABCDE")
        self.assertEqual(second["number"], "00001-20261201")
        self.assertEqual(len(registry.rows), 2)
        self.assertEqual(registry.rows["ABCDE"]["number"], "ABCDE")
        self.assertNotEqual(first["owner"], second["owner"])
        self.assertEqual(second["amount_minor"], 8500)
        self.assertNotIn("pdf", registry.rows["00001"])

    def test_concurrent_generations_reserve_distinct_codes(self):
        registry = Registry()
        barrier = threading.Barrier(2)
        local = threading.local()
        tokens = iter(["000011", "000022"])
        lock = threading.Lock()

        def candidate(_):
            if not getattr(local, "attempted", False):
                local.attempted = True
                barrier.wait(timeout=5)
                return "abcde0"
            with lock:
                return next(tokens)

        with patch.object(invoice.secrets, "token_hex", side_effect=candidate), \
             patch.object(invoice, "render_invoice_pdf", return_value=b"pdf"), \
             ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda email: invoice.create_invoice(registry, email, date.today()),
                                    ["a@example.com", "b@example.com"]))
        self.assertEqual(len({result["code"] for result in results}), 2)
        self.assertEqual(len(registry.rows), 2)

    def test_repeated_collisions_fail_without_overwriting_existing_invoice(self):
        registry = Registry()
        registry.rows["ABCDE"] = {"existing": True}
        with patch.object(invoice.secrets, "token_hex", return_value="abcde0"), \
             patch.object(invoice, "render_invoice_pdf", return_value=b"pdf"), \
             self.assertRaisesRegex(RuntimeError, "unique invoice number"):
            invoice.create_invoice(registry, "a@example.com", date.today())
        self.assertEqual(registry.rows, {"ABCDE": {"existing": True}})

    def test_storage_and_render_failures_do_not_return_an_invoice(self):
        registry = Registry()
        with patch.object(invoice, "render_invoice_pdf", side_effect=ValueError("Bad template")), \
             self.assertRaises(ValueError):
            invoice.create_invoice(registry, "a@example.com", date.today())
        self.assertFalse(registry.rows)
        with patch.object(registry, "collection", side_effect=ServiceUnavailable("Offline")), \
             patch.object(invoice, "render_invoice_pdf", return_value=b"pdf") as render, \
             self.assertRaises(ServiceUnavailable):
            invoice.create_invoice(registry, "a@example.com", date.today())
        render.assert_called_once()


class InvoiceUITests(unittest.TestCase):
    script = "from modules.invoice_ui import render_invoice_workspace\nrender_invoice_workspace('editor@example.com')"

    def setUp(self):
        self.registry = Registry()
        for patcher in (
            patch("modules.database.init_db", return_value=self.registry),
            patch.object(invoice, "current_invoice_date", return_value=date(2026, 11, 17)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def app(self):
        app = AppTest.from_string(self.script).run()
        self.assertFalse(list(app.exception))
        return app

    def test_defaults_and_loading_does_not_reserve_code(self):
        app = self.app()
        self.assertEqual(app.date_input(key="invoice_date").value, date(2026, 11, 17))
        self.assertEqual(len(app.date_input), 1)
        self.assertEqual(app.text_input(key="invoice_description").value, invoice.DEFAULT_DESCRIPTION)
        self.assertEqual(app.number_input(key="invoice_amount_SGD").value, 85.0)
        self.assertFalse(app.checkbox(key="invoice_append_date").value)
        self.assertEqual(app.metric[0].value, "$85.00")
        self.assertFalse(self.registry.rows)

    def test_generate_download_rerun_change_date_and_new_invoice(self):
        app = self.app()
        app.date_input(key="invoice_date").set_value(date(2026, 12, 3)).run()
        app.checkbox(key="invoice_append_date").check().run()
        app.button(key="invoice_generate").click().run()
        self.assertFalse(list(app.exception))
        result = app.session_state["invoice_result"]
        self.assertTrue(result["number"].endswith("-20261203"))
        self.assertEqual(len(app.get("download_button")), 1)
        self.assertTrue(result["pdf"].startswith(b"%PDF"))
        self.assertNotIn("invoice_generate", [button.key for button in app.button])
        app.run()
        self.assertEqual(len(self.registry.rows), 1)
        self.assertEqual(app.session_state["invoice_result"]["number"], result["number"])
        # An outdated download is removed as soon as either input changes.
        app.date_input(key="invoice_date").set_value(date(2026, 12, 4)).run()
        self.assertEqual(len(app.get("download_button")), 0)
        app.button(key="invoice_generate").click().run()
        self.assertEqual(len(self.registry.rows), 2)
        app.button(key="invoice_new").click().run()
        self.assertFalse(list(app.exception))
        self.assertEqual(app.date_input(key="invoice_date").value, date(2026, 11, 17))
        self.assertFalse(app.checkbox(key="invoice_append_date").value)
        self.assertEqual(len(app.get("download_button")), 0)

    def test_custom_description_and_amount_generate_and_reset(self):
        app = self.app()
        app.text_input(key="invoice_description").input("Consulting - November").run()
        app.number_input(key="invoice_amount_SGD").set_value(150.5).run()
        self.assertEqual(app.metric[0].value, "$150.50")
        app.button(key="invoice_generate").click().run()
        self.assertFalse(list(app.exception))
        result = app.session_state["invoice_result"]
        self.assertEqual(result["description"], "Consulting - November")
        self.assertEqual(result["amount_minor"], 15050)
        text = PdfReader(io.BytesIO(result["pdf"])).pages[0].extract_text()
        self.assertIn("Consulting - November", text)
        self.assertEqual(text.count("$150.50 SGD"), 3)
        # Editing either field discards the outdated download.
        app.text_input(key="invoice_description").input("Consulting - December").run()
        self.assertEqual(len(app.get("download_button")), 0)
        app.button(key="invoice_generate").click().run()
        self.assertEqual(len(app.get("download_button")), 1)
        app.number_input(key="invoice_amount_SGD").set_value(151.0).run()
        self.assertFalse(list(app.exception))
        self.assertEqual(len(app.get("download_button")), 0)
        app.button(key="invoice_generate").click().run()
        self.assertEqual(len(self.registry.rows), 3)
        app.button(key="invoice_new").click().run()
        self.assertEqual(app.text_input(key="invoice_description").value, invoice.DEFAULT_DESCRIPTION)
        self.assertEqual(app.number_input(key="invoice_amount_SGD").value, 85.0)

    def test_riel_and_us_dollar_invoices(self):
        app = self.app()
        self.assertEqual(app.radio(key="invoice_currency").value, "SGD")
        app.radio(key="invoice_currency").set_value("KHR").run()
        self.assertFalse(list(app.exception))
        # No converted default: the user must enter the riel amount.
        self.assertIsNone(app.number_input(key="invoice_amount_KHR").value)
        self.assertTrue(app.button(key="invoice_generate").disabled)
        self.assertEqual(len(app.info), 1)
        app.number_input(key="invoice_amount_KHR").set_value(350000).run()
        self.assertEqual(app.metric[0].value, "\u17db350,000")
        app.button(key="invoice_generate").click().run()
        self.assertFalse(list(app.exception))
        result = app.session_state["invoice_result"]
        self.assertEqual((result["currency"], result["amount_minor"]), ("KHR", 350000))
        self.assertEqual(pdf_text(result["pdf"]).count("\u17db350,000 KHR"), 3)
        # Switching currency discards the riel download; the SGD amount is back at its default.
        app.radio(key="invoice_currency").set_value("SGD").run()
        self.assertEqual(len(app.get("download_button")), 0)
        self.assertEqual(app.number_input(key="invoice_amount_SGD").value, 85.0)
        app.radio(key="invoice_currency").set_value("USD").run()
        self.assertIsNone(app.number_input(key="invoice_amount_USD").value)
        app.number_input(key="invoice_amount_USD").set_value(65.25).run()
        app.button(key="invoice_generate").click().run()
        result = app.session_state["invoice_result"]
        self.assertEqual((result["currency"], result["amount_minor"]), ("USD", 6525))
        self.assertEqual(PdfReader(io.BytesIO(result["pdf"])).pages[0].extract_text()
                         .count("$65.25 USD"), 3)
        app.button(key="invoice_new").click().run()
        self.assertEqual(app.radio(key="invoice_currency").value, "SGD")
        self.assertEqual(len(self.registry.rows), 2)

    def test_invalid_description_blocks_generation(self):
        app = self.app()
        app.text_input(key="invoice_description").input("   ").run()
        self.assertFalse(list(app.exception))
        self.assertEqual(len(app.error), 1)
        self.assertTrue(app.button(key="invoice_generate").disabled)
        app.text_input(key="invoice_description").input("Logo ✓").run()
        self.assertIn("cannot be printed", app.error[0].value)
        self.assertTrue(app.button(key="invoice_generate").disabled)
        self.assertFalse(self.registry.rows)

    def test_suffix_change_discards_old_download(self):
        app = self.app()
        app.button(key="invoice_generate").click().run()
        app.checkbox(key="invoice_append_date").check().run()
        self.assertFalse(list(app.exception))
        self.assertEqual(len(app.get("download_button")), 0)
        self.assertEqual(len(self.registry.rows), 1)

    def test_database_error_shows_no_download_and_can_be_retried(self):
        app = self.app()
        with patch("modules.database.init_db", side_effect=ServiceUnavailable("Private diagnostic")):
            app.button(key="invoice_generate").click().run()
        self.assertFalse(list(app.exception))
        self.assertEqual(len(app.get("download_button")), 0)
        self.assertEqual(len(app.error), 1)
        self.assertNotIn("Private diagnostic", app.error[0].value)
        app.button(key="invoice_generate").click().run()
        self.assertEqual(len(app.get("download_button")), 1)


if __name__ == "__main__":
    unittest.main()
