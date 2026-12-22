"""Unit tests for api_v1.enforcement (custody/credit enforcement)."""
from decimal import Decimal

from django.test import SimpleTestCase, TestCase

from .enforcement import (
    ApiError,
    audit_override,
    cash_proof_required,
    check_credit_limit,
    check_stock_reservation,
    check_version,
    expense_receipt_required,
    validate_money_amount,
    validate_partial,
    validate_sender_receiver,
    validate_transition,
)
from .models import ApiRecord


class ApiErrorMixin:
    def assertApiError(self, status, code, fn, *args, **kwargs):
        with self.assertRaises(ApiError) as ctx:
            fn(*args, **kwargs)
        err = ctx.exception
        self.assertEqual(err.status, status)
        self.assertEqual(err.code, code)
        self.assertTrue(err.message)
        self.assertIsInstance(err.fields, dict)
        body = err.to_dict()
        self.assertEqual(body["code"], code)
        self.assertEqual(body["message"], err.message)
        self.assertEqual(body["fields"], err.fields)
        return err


class ApiErrorTests(SimpleTestCase, ApiErrorMixin):
    def test_attributes_and_to_dict(self):
        err = ApiError(422, "some_code", "Some message.", {"amount": ["Bad."]})
        self.assertEqual((err.status, err.code, err.message),
                         (422, "some_code", "Some message."))
        self.assertEqual(err.to_dict(), {"code": "some_code",
                                         "message": "Some message.",
                                         "fields": {"amount": ["Bad."]}})
        self.assertIn("some_code", repr(err))

    def test_fields_default_empty(self):
        self.assertEqual(ApiError(409, "x", "y").fields, {})


class TransitionTests(SimpleTestCase, ApiErrorMixin):
    def test_custody_happy_paths(self):
        cases = [
            ("finished-handovers", "pending", "accept", "received"),
            ("finished-handovers", "partially_received", "accept", "received"),
            ("finished-handovers", "pending", "partial", "partially_received"),
            ("finished-handovers", "partially_received", "partial", "partially_received"),
            ("sales-handovers", "pending", "dispute", "needs_review"),
            ("sales-handovers", "partially_received", "needs_review", "needs_review"),
            ("handovers", "needs_review", "resolve", "resolved"),
            ("finished-handovers", "pending", "return", "returned"),
            ("finished-handovers", "partially_received", "return", "returned"),
            ("finished-handovers", "needs_review", "return", "returned"),
            ("money-handovers", "pending", "accept", "received"),
            ("production-handovers", "pending", "accept", "received"),
            ("production-handovers", "pending", "return", "returned"),
        ]
        for resource, current, action, expected in cases:
            with self.subTest(resource=resource, current=current, action=action):
                self.assertEqual(validate_transition(resource, current, action), expected)

    def test_verify_staff_and_read(self):
        self.assertEqual(validate_transition("warehouse-deliveries", "pending", "verify"),
                         "delivered")
        self.assertEqual(validate_transition("staff", "active", "suspend"), "suspended")
        self.assertEqual(validate_transition("staff", "active", "dismiss"), "dismissed")
        self.assertEqual(validate_transition("staff", "suspended", "dismiss"), "dismissed")
        self.assertEqual(validate_transition("staff", "suspended", "reinstate"), "active")
        self.assertEqual(validate_transition("staff", "dismissed", "reinstate"), "active")
        self.assertEqual(validate_transition("notifications", "unread", "read"), "read")

    def test_real_model_status_aliases_as_input(self):
        # FinishedHandover partial/disputed, MoneyHandover review/confirmed,
        # ProductionTransfer accepted, generic recorded.
        self.assertEqual(validate_transition("finished-handovers", "partial", "accept"),
                         "received")
        self.assertEqual(validate_transition("finished-handovers", "disputed", "resolve"),
                         "resolved")
        self.assertEqual(validate_transition("money-handovers", "review", "resolve"),
                         "resolved")
        self.assertEqual(validate_transition("handovers", "recorded", "accept"), "received")
        self.assertApiError(409, "invalid_transition", validate_transition,
                            "money-handovers", "confirmed", "accept")
        self.assertApiError(409, "invalid_transition", validate_transition,
                            "production-handovers", "accepted", "return")
        # ProductionTransfer rejected == returned (terminal); warehouse
        # rejected == difference reported (own terminal status).
        self.assertApiError(409, "invalid_transition", validate_transition,
                            "production-handovers", "rejected", "accept")
        self.assertApiError(409, "invalid_transition", validate_transition,
                            "warehouse-deliveries", "rejected", "verify")

    def test_terminal_states_cannot_transition(self):
        for terminal in ("received", "resolved", "delivered", "returned",
                         "read", "approved", "rejected"):
            for action in ("accept", "partial", "dispute", "resolve",
                           "verify", "return", "read"):
                with self.subTest(terminal=terminal, action=action):
                    self.assertApiError(409, "invalid_transition",
                                        validate_transition, "handovers",
                                        terminal, action)
        # Dismissed is terminal except for reinstate.
        self.assertApiError(409, "invalid_transition", validate_transition,
                            "staff", "dismissed", "suspend")
        self.assertApiError(409, "invalid_transition", validate_transition,
                            "staff", "dismissed", "dismiss")

    def test_disputed_must_resolve_before_accept(self):
        self.assertApiError(409, "invalid_transition", validate_transition,
                            "finished-handovers", "needs_review", "accept")
        self.assertApiError(409, "invalid_transition", validate_transition,
                            "finished-handovers", "needs_review", "partial")
        self.assertApiError(409, "invalid_transition", validate_transition,
                            "finished-handovers", "pending", "resolve")

    def test_resource_action_restrictions(self):
        self.assertApiError(409, "invalid_transition", validate_transition,
                            "staff", "pending", "accept")
        self.assertApiError(409, "invalid_transition", validate_transition,
                            "notifications", "unread", "accept")
        self.assertApiError(409, "invalid_transition", validate_transition,
                            "finished-handovers", "active", "suspend")
        self.assertApiError(409, "invalid_transition", validate_transition,
                            "warehouse-deliveries", "pending", "suspend")

    def test_unknown_action_and_status(self):
        err = self.assertApiError(409, "invalid_transition", validate_transition,
                                  "handovers", "pending", "explode")
        self.assertEqual(err.fields["current_status"], ["pending"])
        self.assertApiError(409, "invalid_transition", validate_transition,
                            "handovers", "", "accept")
        self.assertApiError(409, "invalid_transition", validate_transition,
                            "handovers", None, "accept")
        self.assertApiError(409, "invalid_transition", validate_transition,
                            "handovers", "pending", None)

    def test_underscore_resource_and_case_insensitive(self):
        self.assertEqual(validate_transition("finished_handovers", "PENDING", "Accept"),
                         "received")

    def test_unknown_resource_uses_generic_table(self):
        self.assertEqual(validate_transition("some-new-thing", "pending", "accept"),
                         "received")
        self.assertEqual(validate_transition(None, "active", "suspend"), "suspended")


class PartialTests(SimpleTestCase, ApiErrorMixin):
    def test_full_and_partial(self):
        self.assertEqual(validate_partial(10, 10), "received")
        self.assertEqual(validate_partial(10, 4), "partially_received")
        self.assertEqual(validate_partial("10", "2.5"), "partially_received")
        self.assertEqual(validate_partial(Decimal("10.00"), Decimal("10.00")), "received")

    def test_cumulative_cap(self):
        self.assertEqual(validate_partial(10, 4, already_received=6), "received")
        self.assertEqual(validate_partial(10, 3, already_received=6),
                         "partially_received")
        err = self.assertApiError(422, "partial_exceeds_sent", validate_partial,
                                  10, 5, already_received=6)
        self.assertEqual(err.fields["cumulative"], ["11"])
        self.assertEqual(err.fields["sent_qty"], ["10"])
        self.assertApiError(422, "partial_exceeds_sent", validate_partial, 10, 11)
        # Already over-received before this receipt also exceeds.
        self.assertApiError(422, "partial_exceeds_sent", validate_partial,
                            10, 1, already_received=10)

    def test_decimal_quantities_no_float_drift(self):
        # 0.1 + 0.2 style drift must not push a completing receipt over.
        self.assertEqual(validate_partial("0.3", "0.2", already_received="0.1"),
                         "received")
        self.assertEqual(validate_partial(Decimal("100.10"), Decimal("0.10"),
                                          already_received=Decimal("100.00")),
                         "received")

    def test_invalid_quantities(self):
        for args, kwargs in [((0, 1), {}), ((-5, 1), {}), ((10, 0), {}),
                             ((10, -1), {}), ((10, 1), {"already_received": -1}),
                             (("abc", 1), {}), ((10, None), {}), ((True, 1), {}),
                             ((10, "NaN"), {}), ((10, "Infinity"), {})]:
            with self.subTest(args=args, kwargs=kwargs):
                self.assertApiError(422, "invalid_quantity", validate_partial,
                                    *args, **kwargs)


class SenderReceiverTests(SimpleTestCase, ApiErrorMixin):
    def test_receiver_can_accept_and_dispute(self):
        self.assertTrue(validate_sender_receiver(1, 2, 2, "accept"))
        self.assertTrue(validate_sender_receiver(1, 2, 2, "dispute"))
        self.assertTrue(validate_sender_receiver(1, 2, "2", "partial"))
        self.assertTrue(validate_sender_receiver("a", "b", "b", "return"))

    def test_sender_cannot_accept_own(self):
        err = self.assertApiError(403, "sender_cannot_accept",
                                  validate_sender_receiver, 1, 2, 1, "accept")
        self.assertEqual(err.fields["receiver_id"], ["2"])
        self.assertApiError(403, "wrong_receiver", validate_sender_receiver,
                            1, 2, 1, "dispute")

    def test_wrong_receiver(self):
        self.assertApiError(403, "wrong_receiver", validate_sender_receiver,
                            1, 2, 3, "accept")
        self.assertApiError(403, "wrong_receiver", validate_sender_receiver,
                            1, 2, None, "accept")
        self.assertApiError(403, "wrong_receiver", validate_sender_receiver,
                            1, 2, "", "dispute")

    def test_missing_and_same_person(self):
        self.assertApiError(422, "missing_receiver", validate_sender_receiver,
                            1, None, 2, "accept")
        self.assertApiError(422, "missing_receiver", validate_sender_receiver,
                            1, "", 2, "accept")
        self.assertApiError(422, "missing_sender", validate_sender_receiver,
                            None, 2, 2, "accept")
        self.assertApiError(422, "sender_is_receiver", validate_sender_receiver,
                            2, "2", 2, "accept")

    def test_third_party_actions_not_receiver_only(self):
        # GM/MD resolving or verifying need not be the receiver.
        self.assertTrue(validate_sender_receiver(1, 2, 9, "resolve"))
        self.assertTrue(validate_sender_receiver(1, 2, 9, "verify"))
        # But a malformed custody record still fails sanity checks.
        self.assertApiError(422, "missing_receiver", validate_sender_receiver,
                            1, None, 9, "resolve")


class StockReservationTests(SimpleTestCase, ApiErrorMixin):
    def test_within_and_exactly_free(self):
        result = check_stock_reservation(100, 40)
        self.assertEqual(result["remaining_after"], Decimal("60"))
        self.assertEqual(result["free"], Decimal("100"))
        result = check_stock_reservation(100, 70, already_reserved=30)
        self.assertEqual(result["remaining_after"], Decimal("0"))
        self.assertEqual(result["requested"], Decimal("70"))

    def test_insufficient(self):
        err = self.assertApiError(422, "insufficient_stock",
                                  check_stock_reservation, 100, 71,
                                  already_reserved=30)
        self.assertEqual(err.fields["free"], ["70"])
        self.assertApiError(422, "insufficient_stock", check_stock_reservation, 0, 1)
        # Reservations already beyond on-hand: nothing is free.
        self.assertApiError(422, "insufficient_stock", check_stock_reservation,
                            10, 1, already_reserved=15)

    def test_decimal_and_invalid(self):
        result = check_stock_reservation("10.5", "0.5", already_reserved="10")
        self.assertEqual(result["remaining_after"], Decimal("0.0"))
        for args, kwargs in [((100, 0), {}), ((100, -1), {}), ((-1, 1), {}),
                             ((100, 1), {"already_reserved": -1}),
                             (("x", 1), {}), ((100, None), {})]:
            with self.subTest(args=args):
                self.assertApiError(422, "invalid_quantity",
                                    check_stock_reservation, *args, **kwargs)


class CreditLimitTests(SimpleTestCase, ApiErrorMixin):
    def test_within_and_exactly_at_limit(self):
        result = check_credit_limit("40000", "10000", "100000")
        self.assertTrue(result["allowed"])
        self.assertFalse(result["override"])
        self.assertFalse(result["over_limit"])
        self.assertTrue(result["limit_configured"])
        self.assertEqual(result["projected_total"], Decimal("50000"))
        self.assertEqual(result["headroom"], Decimal("50000"))
        self.assertEqual(result["excess"], Decimal("0"))
        exact = check_credit_limit(90000, 10000, 100000)
        self.assertTrue(exact["allowed"])
        self.assertEqual(exact["headroom"], Decimal("0"))
        self.assertFalse(exact["override"])

    def test_over_limit_without_override(self):
        err = self.assertApiError(422, "credit_limit_exceeded", check_credit_limit,
                                  90000, "10000.01", 100000)
        self.assertEqual(err.fields["excess"], ["0.01"])
        self.assertEqual(err.fields["credit_limit"], ["100000"])
        # Even the MD must override explicitly.
        self.assertApiError(422, "credit_limit_exceeded", check_credit_limit,
                            90000, 20000, 100000, actor_role="md")

    def test_md_override(self):
        result = check_credit_limit(90000, 20000, 100000,
                                    override=True, actor_role="md")
        self.assertTrue(result["allowed"])
        self.assertTrue(result["override"])
        self.assertTrue(result["over_limit"])
        self.assertEqual(result["excess"], Decimal("10000"))
        self.assertEqual(result["headroom"], Decimal("-10000"))
        # Role matching is case-insensitive.
        self.assertTrue(check_credit_limit(0, 200000, 100000, override=True,
                                           actor_role="MD")["override"])

    def test_non_md_override_forbidden(self):
        for role in ("gm", "sales_manager", "finished_store", None, ""):
            with self.subTest(role=role):
                self.assertApiError(403, "credit_override_forbidden",
                                    check_credit_limit, 90000, 20000, 100000,
                                    override=True, actor_role=role)

    def test_override_flag_not_set_when_not_needed(self):
        result = check_credit_limit(0, 50000, 100000, override=True, actor_role="md")
        self.assertFalse(result["override"])
        self.assertFalse(result["over_limit"])

    def test_no_limit_configured_allows_and_flags(self):
        result = check_credit_limit(999999, 999999, None)
        self.assertTrue(result["allowed"])
        self.assertFalse(result["limit_configured"])
        self.assertFalse(result["override"])
        self.assertIsNone(result["limit"])
        self.assertIsNone(result["headroom"])
        self.assertEqual(result["projected_total"], Decimal("1999998"))

    def test_zero_new_credit_and_negative_outstanding(self):
        self.assertTrue(check_credit_limit(100000, 0, 100000)["allowed"])
        # Customer in credit: negative outstanding counts as zero owed.
        result = check_credit_limit(-5000, 100000, 100000)
        self.assertTrue(result["allowed"])
        self.assertEqual(result["outstanding"], Decimal("0"))

    def test_invalid_inputs(self):
        self.assertApiError(422, "invalid_amount", check_credit_limit, 0, -1, 100)
        self.assertApiError(422, "invalid_amount", check_credit_limit, 0, 1, -100)
        self.assertApiError(422, "invalid_amount", check_credit_limit, "x", 1, 100)
        self.assertApiError(422, "invalid_amount", check_credit_limit, 0, None, 100)
        self.assertApiError(422, "invalid_amount", check_credit_limit, 0, True, 100)


class MoneyAmountTests(SimpleTestCase, ApiErrorMixin):
    def test_valid_amounts_return_2dp_decimal(self):
        self.assertEqual(validate_money_amount("100"), Decimal("100.00"))
        self.assertEqual(validate_money_amount(Decimal("0.01")), Decimal("0.01"))
        self.assertEqual(validate_money_amount("999999999999.99"),
                         Decimal("999999999999.99"))
        self.assertEqual(validate_money_amount(5), Decimal("5.00"))

    def test_invalid_amounts(self):
        self.assertApiError(422, "amount_not_positive", validate_money_amount, 0)
        self.assertApiError(422, "amount_not_positive", validate_money_amount, "-0.01")
        self.assertApiError(422, "amount_too_precise", validate_money_amount, "10.001")
        self.assertApiError(422, "amount_too_precise", validate_money_amount, "0.005")
        self.assertApiError(422, "amount_too_large", validate_money_amount,
                            "1000000000000.00")
        for bad in ("abc", "", None, True, "NaN", "Infinity"):
            with self.subTest(bad=bad):
                self.assertApiError(422, "invalid_amount", validate_money_amount, bad)

    def test_custom_field_name(self):
        err = self.assertApiError(422, "amount_not_positive", validate_money_amount,
                                  0, field="cash_amount")
        self.assertIn("cash_amount", err.fields)


class ProofThresholdTests(SimpleTestCase, ApiErrorMixin):
    def test_cash_boundary_exactly_100000(self):
        self.assertTrue(cash_proof_required("100000", None))
        self.assertTrue(cash_proof_required("99999.99", None))
        self.assertTrue(cash_proof_required("100000.01", "att-1"))
        err = self.assertApiError(422, "cash_proof_required", cash_proof_required,
                                  "100000.01", None)
        self.assertEqual(err.fields["threshold"], ["100000"])
        self.assertApiError(422, "cash_proof_required", cash_proof_required,
                            200000, "")
        self.assertApiError(422, "cash_proof_required", cash_proof_required,
                            200000, 0)

    def test_expense_boundary_exactly_10000(self):
        self.assertTrue(expense_receipt_required("10000", None))
        self.assertTrue(expense_receipt_required("9999.99", None))
        self.assertTrue(expense_receipt_required("10000.01", "receipt-9"))
        err = self.assertApiError(422, "expense_receipt_required",
                                  expense_receipt_required, "10000.01", None)
        self.assertEqual(err.fields["threshold"], ["10000"])

    def test_custom_threshold_and_amount_validation(self):
        self.assertTrue(cash_proof_required(60000, None, threshold=Decimal("60000")))
        self.assertApiError(422, "cash_proof_required", cash_proof_required,
                            60001, None, threshold=60000)
        # Amount itself is validated even when proof is present.
        self.assertApiError(422, "amount_not_positive", cash_proof_required, 0, "att")
        self.assertApiError(422, "amount_too_precise", expense_receipt_required,
                            "10.001", "att")


class VersionTests(SimpleTestCase, ApiErrorMixin):
    def test_match_and_no_version_supplied(self):
        self.assertTrue(check_version(3, 3))
        self.assertTrue(check_version(3, "3"))
        self.assertTrue(check_version("3", 3))
        self.assertTrue(check_version(3, None))
        self.assertTrue(check_version(None, None))

    def test_conflict(self):
        err = self.assertApiError(409, "version_conflict", check_version, 4, 3)
        self.assertEqual(err.fields["current_version"], ["4"])
        self.assertEqual(err.fields["supplied_version"], ["3"])
        self.assertApiError(409, "version_conflict", check_version, 3, 4)
        self.assertApiError(422, "invalid_version", check_version, 3, True)


class AuditOverrideTests(TestCase):
    def test_writes_credit_override_record_from_result(self):
        result = check_credit_limit(90000, 20000, 100000,
                                    override=True, actor_role="md")
        record = audit_override(actor_id=7, actor_role="md", customer_id=42,
                                credit_result=result, reference="SALE-1",
                                reason="MD approved")
        self.assertIsNotNone(record)
        saved = ApiRecord.objects.get(pk=record.pk)
        self.assertEqual(saved.kind, "credit_override")
        self.assertEqual(saved.reference, "SALE-1")
        self.assertEqual(saved.parent_id, "42")
        self.assertEqual(saved.owner_id, 7)
        self.assertEqual(saved.owner_role, "md")
        self.assertEqual(saved.payload["customer_id"], "42")
        self.assertEqual(saved.payload["outstanding"], "90000")
        self.assertEqual(saved.payload["new_credit_amount"], "20000")
        self.assertEqual(saved.payload["credit_limit"], "100000")
        self.assertEqual(saved.payload["projected_total"], "110000")
        self.assertEqual(saved.payload["excess"], "10000")
        self.assertTrue(saved.payload["override"])
        self.assertEqual(saved.payload["reason"], "MD approved")

    def test_explicit_values_and_extra_fields(self):
        record = audit_override(actor_id="not-a-number", actor_role="md",
                                customer_id="C-9", outstanding=Decimal("1.50"),
                                new_credit_amount=Decimal("2.50"), limit=Decimal("3"),
                                projected_total=Decimal("4.00"), excess=Decimal("1.00"),
                                channel="counter")
        self.assertIsNone(record.owner_id)
        self.assertEqual(record.payload["outstanding"], "1.50")
        self.assertEqual(record.payload["channel"], "counter")
