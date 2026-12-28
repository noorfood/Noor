"""Decimal money parsing for legacy web forms: exact, never float,
invalid input is a validation error, never a crash or silent zero."""
from decimal import Decimal

from django.test import SimpleTestCase

from accounts.decimal_input import parse_decimal


class ParseDecimalTests(SimpleTestCase):
    def test_parses_exact_decimal(self):
        self.assertEqual(parse_decimal("5000.50", "Amount"), Decimal("5000.50"))
        self.assertEqual(parse_decimal("0.1", "Amount") + parse_decimal("0.2", "Amount"),
                         Decimal("0.3"))
        self.assertIsInstance(parse_decimal("10", "Amount"), Decimal)

    def test_accepts_grouped_and_naira_prefixed(self):
        self.assertEqual(parse_decimal("1,250,000", "Amount"), Decimal("1250000"))
        self.assertEqual(parse_decimal("₦5000", "Amount"), Decimal("5000"))

    def test_empty_uses_explicit_default_only(self):
        self.assertEqual(parse_decimal("", "Amount", default=0), Decimal("0"))
        self.assertEqual(parse_decimal(None, "Amount", default=0), Decimal("0"))
        with self.assertRaises(ValueError):
            parse_decimal("", "Amount")

    def test_invalid_is_validation_error_not_zero(self):
        for bad in ("abc", "12x", "1.2.3", "NaN", "Infinity", "-Infinity", True):
            with self.assertRaises(ValueError, msg=repr(bad)):
                parse_decimal(bad, "Amount", default=0)

    def test_error_names_the_field(self):
        with self.assertRaisesMessage(ValueError, "Expense amount must be a number"):
            parse_decimal("oops", "Expense amount", default=0)
