"""Tests for cod-money-check. Run: python3 -m unittest test_cod_money_check -v"""

import csv
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import cod_money_check as cmc  # noqa: E402
from cod_money_check import (ORDER_ALIASES, STATEMENT_ALIASES, detect_mapping,  # noqa: E402
                             normalize_status)
from cod_money_check import (DELIVERED, IN_TRANSIT, RETURNED, RTO, UNKNOWN,  # noqa: E402
                             Order, Rates, StatementLine)
from cod_money_check import InputError, load_orders, load_statement, read_table  # noqa: E402
from cod_money_check import to_date, to_number  # noqa: E402

HERE = Path(__file__).resolve().parent
SAMPLES = HERE


def write_temp(name, text, encoding="utf-8"):
    handle = tempfile.NamedTemporaryFile("w", suffix=name, delete=False, encoding=encoding, newline="")
    handle.write(text)
    handle.close()
    return handle.name


class NumberTests(unittest.TestCase):
    def test_plain(self):
        self.assertEqual(to_number("850"), 850.0)
        self.assertEqual(to_number("1,234.50"), 1234.5)

    def test_currency_words(self):
        self.assertEqual(to_number("EGP 97"), 97.0)
        self.assertEqual(to_number("97 ج.م"), 97.0)

    def test_arabic_digits(self):
        self.assertEqual(to_number("١٢٣٤"), 1234.0)
        self.assertEqual(to_number("٨٥٠٫٥"), 850.5)

    def test_negative_in_brackets(self):
        self.assertEqual(to_number("(87)"), -87.0)

    def test_empty_is_none(self):
        self.assertIsNone(to_number(""))
        self.assertIsNone(to_number("-"))

    def test_dates_are_day_first(self):
        self.assertEqual(to_date("05/03/2026").isoformat(), "2026-03-05")
        self.assertEqual(to_date("2026-11-18").isoformat(), "2026-11-18")


class StatusTests(unittest.TestCase):
    def test_english(self):
        self.assertEqual(normalize_status("Delivered"), DELIVERED)
        self.assertEqual(normalize_status("Returned to origin"), RTO)
        self.assertEqual(normalize_status("Returned"), RETURNED)
        self.assertEqual(normalize_status("In Transit"), IN_TRANSIT)

    def test_arabic(self):
        self.assertEqual(normalize_status("تم التسليم"), DELIVERED)
        self.assertEqual(normalize_status("رفض الاستلام"), RTO)
        self.assertEqual(normalize_status("مرتجع"), RETURNED)
        self.assertEqual(normalize_status("جاري التوصيل"), IN_TRANSIT)

    def test_unknown_is_not_guessed(self):
        self.assertEqual(normalize_status("something else"), UNKNOWN)


class MappingTests(unittest.TestCase):
    def test_english_headers(self):
        mapping, unmatched = detect_mapping(
            ["Order ID", "Tracking Number", "Status", "COD Amount", "Governorate"], ORDER_ALIASES)
        self.assertEqual(mapping["tracking"], "Tracking Number")
        self.assertEqual(mapping["status"], "Status")
        self.assertEqual(mapping["cod_amount"], "COD Amount")
        self.assertEqual(unmatched, [])

    def test_arabic_headers(self):
        mapping, _ = detect_mapping(["رقم الشحنة", "حالة الشحنة", "المبلغ المحصل", "رسوم الشحن"],
                                    STATEMENT_ALIASES)
        self.assertEqual(mapping["tracking"], "رقم الشحنة")
        self.assertEqual(mapping["collected"], "المبلغ المحصل")
        self.assertEqual(mapping["shipping_fee"], "رسوم الشحن")

    def test_missing_required_column_is_explained(self):
        path = write_temp(".csv", "Name,Notes\nAli,hello\n")
        with self.assertRaises(InputError):
            load_orders(path)

    def test_windows_arabic_encoding(self):
        text = "رقم الشحنة,حالة الشحنة,المبلغ المحصل\nBST-1,تم التسليم,500\n"
        path = write_temp(".csv", text, encoding="cp1256")
        lines, mapping, _ = load_statement(path)
        self.assertEqual(lines[0].tracking, "BST-1")
        self.assertEqual(lines[0].collected, 500.0)


class SettlementTests(unittest.TestCase):
    def setUp(self):
        self.rates = Rates.from_file(SAMPLES / "sample_rates.json")
        self.orders, _, _ = load_orders(SAMPLES / "sample_orders.csv")
        self.lines, _, _ = load_statement(SAMPLES / "sample_statement.csv")
        self.findings = cmc.run_checks(self.orders, self.lines, self.rates,
                                         today=to_date("2026-12-07"))
        self.by_reason = {}
        for finding in self.findings:
            self.by_reason.setdefault(finding.reason, []).append(finding)

    def test_every_expected_problem_is_found(self):
        self.assertEqual(set(self.by_reason), {
            "MISSING_FROM_STATEMENT", "DELIVERED_NOT_PAID", "SHORT_PAYMENT",
            "FEE_ABOVE_RATE", "RETURN_FEE_ON_DELIVERED", "PAID_FOR_UNKNOWN_ORDER",
            "DUPLICATE_LINE"})

    def test_claim_total(self):
        # 900 missing + 780 never collected + 200 short + 13 overcharged + 87 return fee
        self.assertAlmostEqual(cmc.totals(self.findings)["claimable"], 1980.0, places=2)

    def test_short_payment_amount(self):
        finding = self.by_reason["SHORT_PAYMENT"][0]
        self.assertEqual(finding.order_id, "EG-1002")
        self.assertAlmostEqual(finding.difference, 200.0, places=2)

    def test_fee_above_rate_uses_the_governorate(self):
        finding = self.by_reason["FEE_ABOVE_RATE"][0]
        self.assertEqual(finding.order_id, "EG-1003")
        self.assertAlmostEqual(finding.difference, 13.0, places=2)

    def test_refusal_is_not_a_claim(self):
        finding = self.by_reason["MISSING_FROM_STATEMENT"][0]
        self.assertEqual(finding.order_id, "EG-1004")
        self.assertTrue(finding.claimable)

    def test_tolerance_absorbs_one_pound(self):
        rates = Rates({"tolerance_egp": 5.0, "delivery_fee_default": 97})
        orders = [Order(order_id="A", tracking="T1", status=DELIVERED,
                               cod_amount=100, governorate="Cairo")]
        lines = [StatementLine(tracking="T1", collected=100, shipping_fee=99)]
        self.assertEqual(cmc.run_checks(orders, lines, rates), [])

    def test_order_in_transit_is_ignored(self):
        trackings = {finding.tracking for finding in self.findings}
        self.assertNotIn("BST-90009", trackings)


class LossTests(unittest.TestCase):
    def test_refusal_cost_uses_the_rate_card(self):
        rates = Rates.from_file(SAMPLES / "sample_rates.json")
        orders, _, _ = load_orders(SAMPLES / "sample_orders.csv")
        result = cmc.analyze_losses(orders, rates)
        self.assertEqual(result["refused"], 3)
        self.assertEqual(result["attempted"], 10)
        self.assertAlmostEqual(result["refusal_rate"], 0.3, places=3)
        self.assertAlmostEqual(result["rto_cost"], 261.0, places=2)
        self.assertEqual(len(result["repeat_refusers"]), 1)
        self.assertEqual(result["repeat_refusers"][0]["phone"], "01001112237")

    def test_worst_governorate_first(self):
        rates = Rates.from_file(SAMPLES / "sample_rates.json")
        orders, _, _ = load_orders(SAMPLES / "sample_orders.csv")
        result = cmc.analyze_losses(orders, rates)
        self.assertGreaterEqual(result["governorates"][0]["refused"], 1)


class EndToEndTests(unittest.TestCase):
    def test_report_files_are_written(self):
        out = tempfile.mkdtemp()
        code = cmc.main(["check", "--orders", str(SAMPLES / "sample_orders.csv"),
                         "--statement", str(SAMPLES / "sample_statement.csv"),
                         "--rates", str(SAMPLES / "sample_rates.json"), "--out", out,
                         "--today", "2026-12-07"])
        self.assertEqual(code, 1)  # 1 means "problems found"
        self.assertTrue((Path(out) / "report.html").exists())
        self.assertTrue((Path(out) / "claims.csv").exists())
        text = (Path(out) / "report.html").read_text(encoding="utf-8")
        self.assertIn("Money to claim", text)
        with (Path(out) / "claims.csv").open(encoding="utf-8-sig") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(len(rows), 5)

    def test_clean_statement_exits_zero(self):
        out = tempfile.mkdtemp()
        code = cmc.main(["check", "--orders", str(SAMPLES / "sample_orders.csv"),
                         "--out", out, "--today", "2026-12-07"])
        self.assertEqual(code, 0)  # no statement, so nothing to claim


class MessyStatementTests(unittest.TestCase):
    """Real exports are not tidy: they open with a title row and end with a total."""

    def test_header_found_under_a_title_row(self):
        text = ("كشف حساب - نوفمبر 2026\n"
                "رقم الشحنة,المبلغ المحصل,سعر الشحن\n"
                "BST-1,500,97\n")
        path = write_temp(".csv", text)
        lines, mapping, _ = load_statement(path)
        self.assertEqual(mapping["tracking"], "رقم الشحنة")
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].collected, 500.0)

    def test_title_row_with_semicolons(self):
        text = ("كشف حساب - نوفمبر 2026\n"
                "رقم الشحنة;المبلغ المحصل;سعر الشحن\n"
                "BST-1;500;97\n")
        path = write_temp(".csv", text)
        lines, _, _ = load_statement(path)
        self.assertEqual(len(lines), 1)

    def test_totals_row_is_skipped_and_counted(self):
        text = ("رقم الشحنة,المبلغ المحصل,سعر الشحن\n"
                "BST-1,500,97\n"
                "الإجمالي,500,97\n")
        path = write_temp(".csv", text)
        stats = {}
        lines, _, _ = load_statement(path, stats=stats)
        self.assertEqual([line.tracking for line in lines], ["BST-1"])
        self.assertEqual(stats["skipped"], 1)

    def test_english_total_row_is_skipped(self):
        text = ("Tracking Number,Collected,Shipping Fee\n"
                "BST-1,500,97\n"
                "Total,500,97\n")
        path = write_temp(".csv", text)
        lines, _, _ = load_statement(path)
        self.assertEqual([line.tracking for line in lines], ["BST-1"])

    def test_totals_row_is_not_a_claim(self):
        orders = [Order(order_id="SO-1", tracking="BST-1", status=DELIVERED,
                        cod_amount=500.0, row_number=2)]
        text = ("رقم الشحنة,المبلغ المحصل,سعر الشحن\n"
                "BST-1,500,97\n"
                "الإجمالي,500,97\n")
        path = write_temp(".csv", text)
        lines, _, _ = load_statement(path)
        findings = cmc.run_checks(orders, lines, Rates({}), today=to_date("2026-12-07"))
        self.assertEqual(findings, [])


class NegatedStatusTests(unittest.TestCase):
    """A delivery that failed must never be read as a delivery."""

    def test_failed_delivery_is_not_delivered(self):
        for raw in ("لم يتم التسليم", "تعذر التسليم", "فشل التسليم",
                    "undelivered", "delivery failed", "not delivered"):
            self.assertNotEqual(normalize_status(raw), DELIVERED, raw)
            self.assertEqual(normalize_status(raw), RTO, raw)

    def test_plain_delivery_still_delivered(self):
        self.assertEqual(normalize_status("تم التسليم"), DELIVERED)
        self.assertEqual(normalize_status("Delivered"), DELIVERED)
        self.assertEqual(normalize_status("تم التسليم للعميل"), DELIVERED)


if __name__ == "__main__":
    unittest.main()
