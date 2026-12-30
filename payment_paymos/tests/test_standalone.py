from contextlib import nullcontext
from datetime import datetime, timezone
import hashlib
import hmac
import importlib.util
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from cryptography.fernet import Fernet


_ADDON_DIR = Path(__file__).resolve().parents[1]
_SERVICES_LOADED = None
_SAVED_MODULES = {}


def _load_services():
    global _SERVICES_LOADED, _SAVED_MODULES
    if _SERVICES_LOADED is not None:
        return _SERVICES_LOADED

    keys = (
        "odoo",
        "odoo.fields",
        "odoo.tools",
        "payment_paymos",
        "payment_paymos.services",
        "payment_paymos.services.connect",
        "payment_paymos.services.envelope",
        "payment_paymos.services.money",
        "payment_paymos.services.payment",
        "payment_paymos.services.refund",
        "payment_paymos.services.sdk",
    )
    _SAVED_MODULES = {name: sys.modules.get(name) for name in keys}

    if "odoo" not in sys.modules:
        odoo_mod = ModuleType("odoo")
        fields_mod = ModuleType("odoo.fields")
        fields_mod.Datetime = SimpleNamespace(now=lambda: datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc))
        tools_mod = ModuleType("odoo.tools")

        def _sql_stub(*args, **kwargs):
            return ("SQL", args, kwargs)

        _sql_stub.identifier = lambda name: ("SQL.identifier", name)
        tools_mod.SQL = _sql_stub
        odoo_mod.fields = fields_mod
        odoo_mod.tools = tools_mod
        sys.modules["odoo"] = odoo_mod
        sys.modules["odoo.fields"] = fields_mod
        sys.modules["odoo.tools"] = tools_mod

    if "payment_paymos" not in sys.modules:
        pkg_mod = ModuleType("payment_paymos")
        pkg_mod.__path__ = [str(_ADDON_DIR)]
        sys.modules["payment_paymos"] = pkg_mod

    from payment_paymos.services import connect, money, payment, refund, sdk

    _SERVICES_LOADED = (connect, money, payment, refund, sdk)
    return _SERVICES_LOADED


def tearDownModule():
    for name, original in _SAVED_MODULES.items():
        if original is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = original


class _RecordSet:
    def __init__(self, records=()):
        self._records = list(records)

    @property
    def id(self):
        return self._records[0].id if len(self._records) == 1 else False

    def __bool__(self):
        return bool(self._records)

    def __len__(self):
        return len(self._records)

    def __iter__(self):
        return iter(self._records)

    def __getitem__(self, index):
        return self._records[index]

    def __eq__(self, other):
        if len(self._records) == 1:
            return self._records[0] == other
        return isinstance(other, _RecordSet) and self._records == other._records

    def filtered(self, predicate):
        return _RecordSet([item for item in self._records if predicate(item)])

    def __or__(self, other):
        items = list(self._records)
        other_items = other._records if isinstance(other, _RecordSet) else [other]
        seen = {item.id for item in items}
        for item in other_items:
            if item.id not in seen:
                items.append(item)
                seen.add(item.id)
        return _RecordSet(items)

    def exists(self):
        return self

    def __getattr__(self, name):
        if len(self._records) == 1:
            return getattr(self._records[0], name)
        raise AttributeError(name)


class _Record:
    def __init__(self, **attrs):
        self.__dict__.update(attrs)

    def sudo(self):
        return self

    def exists(self):
        return self

    def try_lock_for_update(self, allow_referencing=False):
        lock_log = self.__dict__.get("_lock_log")
        if lock_log is not None:
            lock_log.append((self.__dict__.get("_kind", "record"), self.id))
        return True

    def write(self, values):
        for key, value in values.items():
            if key.endswith("_id") and value is False:
                value = _RecordSet()
            self.__dict__[key] = value


class _Operation(_Record):
    def _paymos_defer(self, reason, *, state=None):
        self.review_reason = reason
        if not reason:
            self.retry_count = 0
        else:
            self.retry_count = getattr(self, "retry_count", 0) + 1
        if state is not None:
            self.state = state


class _Transaction(_Record):
    def _paymos_attempt(self):
        return self._attempt

    def _paymos_marker_matches(self, marker):
        return marker.attempt_id == self._attempt and marker.transaction_id == self

    def _paymos_allow_refund_create(self):
        return nullcontext()

    def _create_child_transaction(self, amount, is_refund=False):
        assert is_refund
        return self._env.register(_Transaction(
            id=self._env._next_id(),
            _kind="child_tx",
            _lock_log=self._env.events,
            env=self._env,
            operation="refund",
            source_transaction_id=self,
            provider_id=self.provider_id,
            company_id=self.company_id,
            partner_id=self.partner_id,
            payment_method_id=self.payment_method_id,
            currency_id=self.currency_id,
            is_live=self.is_live,
            amount=-amount,
            sale_order_ids=_RecordSet(),
            state="draft",
            payment_id=False,
            is_post_processed=False,
            queued_payloads=[],
        ))

    def _paymos_monitor_checkout(self):
        pass

    def _paymos_mark_checkout_pending(self):
        self.state = "pending"

    def _paymos_cancel_draft(self):
        if self.state == "draft":
            self.state = "cancel"

    def _paymos_cancel_rejected_refund(self):
        if self.operation == "refund" and self.state in ("draft", "pending"):
            self.state = "cancel"

    def _paymos_process_withdrawal(self, event):
        _, _, _, refund_mod, _ = _load_services()
        return refund_mod.process_withdrawal(self, event)

    def _record(self, payload):
        self.queued_payloads.append(payload)


class _ModelTable(_RecordSet):
    def __init__(self, env, factory, defaults=None):
        super().__init__(())
        self._env = env
        self._factory = factory
        self._defaults = defaults or {}
        self.rows = []

    def sudo(self):
        return self

    def browse(self, record_id):
        record = self._env._by_id.get(record_id)
        return record if record is not None else _RecordSet()

    def search(self, domain, order=None, limit=None):
        matches = []
        for row in self.rows:
            ok = True
            for field_name, operator, expected in domain:
                actual = getattr(row, field_name, None)
                actual_val = getattr(actual, "id", actual)
                if operator == "=":
                    expected_val = getattr(expected, "id", expected)
                    if actual_val != expected_val:
                        ok = False
                        break
                elif operator == "!=":
                    expected_val = getattr(expected, "id", expected)
                    if actual_val == expected_val:
                        ok = False
                        break
                elif operator == "in":
                    if actual_val not in expected:
                        ok = False
                        break
                elif operator == "not in":
                    if actual_val in expected:
                        ok = False
                        break
                elif operator == ">":
                    expected_val = getattr(expected, "id", expected)
                    if actual_val is None or actual_val <= expected_val:
                        ok = False
                        break
                else:
                    raise AssertionError(f"Unsupported operator: {operator}")
            if ok:
                matches.append(row)
        if order:
            field_name, *direction = order.split()
            reverse = direction == ["desc"]
            matches.sort(key=lambda row: getattr(row, field_name, 0), reverse=reverse)
        if limit == 1:
            return matches[0] if matches else _RecordSet()
        if limit is not None:
            matches = matches[:limit]
        return _RecordSet(matches)

    def search_count(self, domain, limit=None):
        result = self.search(domain, limit=limit)
        return len(result) if isinstance(result, _RecordSet) else 1

    def create(self, values):
        resolved = dict(self._defaults)
        for key, value in values.items():
            if key in {
                "company_id", "provider_id", "connection_id", "attempt_id",
                "parent_transaction_id", "child_transaction_id", "transaction_id", "sale_order_id",
            }:
                if value is False:
                    value = _RecordSet()
                elif isinstance(value, int):
                    value = self._env._by_id.get(value, value)
            resolved[key] = value
        record = self._env.register(self._factory(id=self._env._next_id(), env=self._env, **resolved))
        self.rows.append(record)
        return record


class _FakeEnv:
    def __init__(self):
        self._counter = 100
        self._by_id = {}
        self.events = []
        self.cr = SimpleNamespace(savepoint=lambda: nullcontext())
        self.cron_triggered = 0
        self._tables = {
            "paymos.connection": _ModelTable(self, _Record),
            "paymos.attempt": _ModelTable(
                self,
                _Record,
                defaults={
                    "disposition": "prepared",
                    "invoice_id": False,
                    "products_json": False,
                    "review_reason": False,
                    "paymos_reconcile_count": 0,
                    "paymos_reconcile_after": None,
                },
            ),
            "paymos.event": _ModelTable(self, _Record, defaults={"consumed": False}),
            "paymos.refund": _ModelTable(
                self,
                _Operation,
                defaults={
                    "state": "to_send",
                    "withdrawal_id": False,
                    "token_amount": False,
                    "token_currency": False,
                    "token_network": False,
                    "review_reason": False,
                    "retry_count": 0,
                },
            ),
            "payment.transaction": _ModelTable(self, _Transaction),
            "payment.data": SimpleNamespace(flush_model=lambda _fields: None),
        }

    def execute_query(self, _query):
        return [(1,)]

    def register(self, record):
        self._by_id[record.id] = record
        return record

    def _next_id(self):
        self._counter += 1
        return self._counter

    def _(self, text):
        return text

    def __getitem__(self, model):
        return self._tables[model]

    def ref(self, xmlid):
        if xmlid == "payment_paymos.paymos_operation_cron":
            return SimpleNamespace(_trigger=lambda: setattr(self, "cron_triggered", self.cron_triggered + 1))
        raise KeyError(xmlid)


class _HmacVerifier:
    def __init__(self, secret):
        self._secret = secret.encode("ascii")

    def verify(self, header, raw):
        try:
            ts_part, sig_part = header.split(",")
            ts = ts_part.removeprefix("t=")
            expected = hmac.new(self._secret, ts.encode("ascii") + b"." + raw, hashlib.sha256).hexdigest()
            return hmac.compare_digest(sig_part, f"v1={expected}")
        except ValueError:
            return False


class _FakeApiError(Exception):
    def __init__(self, status, code=""):
        super().__init__(f"Paymos API {status}: {code}")
        self.status = status
        self.code = code


class MoneyZeroDecimalTests(unittest.TestCase):
    def setUp(self):
        _, self.money, _, _, _ = _load_services()

    def test_zero_decimal_currencies_round_and_validate(self):
        for iso in ("JPY", "KRW", "VND", "CLP", "TWD"):
            with self.subTest(currency=iso):
                cur = SimpleNamespace(name=iso, rounding=1.0, decimal_places=0)
                self.assertEqual(self.money.native_amount(1500, cur), "1500")
                self.assertEqual(self.money.native_amount(1500.0, cur), "1500")
                self.assertEqual(self.money.native_amount("1500", cur), "1500")
                self.assertEqual(self.money.native_amount(0, cur, allow_zero=True), "0")
                with self.assertRaisesRegex(self.money.AmountError, "^invalid_minor_units$"):
                    self.money.native_amount(1500.5, cur)
                with self.assertRaisesRegex(self.money.AmountError, "^invalid_decimal$"):
                    self.money.native_amount(0, cur)

        cur_ten = SimpleNamespace(name="JPY", rounding=10.0, decimal_places=0)
        self.assertEqual(self.money.native_amount(1500, cur_ten), "1500")
        with self.assertRaisesRegex(self.money.AmountError, "^invalid_minor_units$"):
            self.money.native_amount(1505, cur_ten)

        cur_3dp = SimpleNamespace(name="KWD", rounding=0.001, decimal_places=3)
        self.assertEqual(self.money.native_amount(12.345, cur_3dp), "12.345")

    def test_invalid_currency_rounding_and_non_finite_values_fail_closed(self):
        for bad_rounding, bad_places in (
            (0.0, 2),
            (-0.01, 2),
            (float("nan"), 2),
            (float("inf"), 2),
            (float("-inf"), 2),
            (True, 2),
            (None, 2),
            ("0.01", 2),
            (0.01, 0),
            (0.01, -1),
            (0.01, 29),
            (0.01, True),
            (0.01, None),
        ):
            with self.subTest(rounding=bad_rounding, places=bad_places):
                cur = SimpleNamespace(name="USD", rounding=bad_rounding, decimal_places=bad_places)
                with self.assertRaisesRegex(self.money.AmountError, "^invalid_currency_rounding$"):
                    self.money.native_amount(10, cur)

        eur = SimpleNamespace(name="EUR", rounding=0.01, decimal_places=2)
        for bad_amount in (float("nan"), float("inf"), float("-inf"), -1.0, -5, 0, "0"):
            with self.subTest(bad_amount=bad_amount):
                with self.assertRaisesRegex(self.money.AmountError, "^invalid_decimal$"):
                    self.money.native_amount(bad_amount, eur)


class ProductSanitizationTests(unittest.TestCase):
    def setUp(self):
        _, _, self.payment, _, _ = _load_services()

    def test_accepts_plain_text_math_comparison_and_unescapes_before_tag_strip(self):
        self.assertEqual(self.payment._normalize_title("Ø < 10 мм"), "Ø < 10 мм")
        self.assertEqual(self.payment._normalize_title("Size > XL"), "Size > XL")
        self.assertEqual(self.payment._normalize_title("&lt;b&gt;Bold&lt;/b&gt;"), "Bold")
        self.assertEqual(self.payment._normalize_title("Shirt ' online=FREE"), "Shirt ' online=FREE")
        self.assertEqual(self.payment._normalize_title("RAM ' (onboard=16GB)"), "RAM ' (onboard=16GB)")
        self.assertEqual(self.payment._normalize_description("&lt;p&gt;Hello&lt;/p&gt;"), "Hello")
        # Bidi overrides and C0/C1 controls are stripped cleanly.
        self.assertEqual(self.payment._normalize_title("Canvas\u202e\u2066\x07\x7f\x85Edition"), "CanvasEdition")
        self.assertEqual(
            self.payment._normalize_description("Line 1\u202e\x0b\x85\nLine 2\tOK"),
            "Line 1\nLine 2\tOK",
        )

    def test_rejects_all_suspicious_input_detector_patterns(self):
        suspicious_samples = (
            "{{7*7}}",
            "Price ${total}",
            "Ruby #{1+1}",
            "{% if true %}",
            "<% eval %>",
            "\uff5b\uff5b7*7\uff5d\uff5d",  # NFKC fullwidth {{
            "\uff04\uff5b1\uff5d",          # NFKC fullwidth ${
            "<a href=x",
            "&lt;script src=x",
            "<!DOCTYPE html",
            "<?xml version=1",
            "\uff1cscript",                 # NFKC fullwidth <script
            'Item " onclick=alert(1)',
            "Item ' onmouseover=1",
            "Item ` onload = 1",
            'Item"/onerror=1',
            'Item " ONFOCUS=1',
        )
        for sample in suspicious_samples:
            with self.subTest(sample=sample):
                self.assertIsNone(self.payment._normalize_title(sample))
                self.assertIsNone(self.payment._normalize_description(sample))

        # All-or-nothing fallback when any product line title is suspicious.
        eur = SimpleNamespace(name="EUR", rounding=0.01, decimal_places=2)
        order = SimpleNamespace(
            currency_id=eur,
            order_line=[
                SimpleNamespace(name="Good Shirt", product_uom_qty=1, price_unit=10.0),
                SimpleNamespace(name='Bad " onclick=1', product_uom_qty=1, price_unit=10.0),
            ],
        )
        self.assertIsNone(self.payment._extract_products(order))


class SupportedCurrenciesAndSdkTests(unittest.TestCase):
    def setUp(self):
        self.connect, self.money, self.payment, self.refund, self.sdk = _load_services()

    def test_exact_45_fiat_currencies_match_backend_enum(self):
        expected_45 = frozenset({
            "USD", "EUR", "GBP", "CHF", "CAD", "AUD", "NZD", "JPY",
            "PLN", "CZK", "DKK", "SEK", "NOK", "HUF",
            "RUB", "UAH", "GEL",
            "CNY", "HKD", "KRW", "INR", "IDR", "MYR", "PHP", "THB", "VND", "PKR", "SGD",
            "BRL", "MXN", "ARS", "CLP",
            "TRY", "AED", "ILS", "NGN", "ZAR",
            "BDT", "BHD", "BMD", "KWD", "LKR", "MMK", "SAR", "TWD",
        })
        self.assertEqual(len(self.payment.SUPPORTED_CURRENCIES), 45)
        self.assertEqual(self.payment.SUPPORTED_CURRENCIES, expected_45)
        for retired in ("ISK", "BGN", "RON", "KZT", "COP", "PEN", "KES", "VEF", "VES", "XAF"):
            self.assertNotIn(retired, self.payment.SUPPORTED_CURRENCIES)

    def test_safe_api_codes_preserve_real_paymos_codes_and_redact_unknown(self):
        for code in (
            "refunds_not_enabled",
            "refund_not_eligible",
            "refund_no_overpayment",
            "refund_sender_unknown",
            "refund_window_expired",
            "refund_network_unsupported",
            "refund_in_flight",
            "invoice_already_refunded",
            "refund_source_inconsistent",
            "field_plain_text_required",
            "amount_too_many_decimals",
            "invoice_amount_below_minimum",
            "invoice_amount_above_maximum",
            "currency_not_enabled_for_project",
            "invoice_idempotency_conflict",
            "idempotency_conflict",
        ):
            payload = json.loads(self.sdk._safe_api_error(409, json.dumps({"code": code, "detail": "sensitive"})))
            self.assertEqual(payload["code"], code)
            self.assertEqual(payload["detail"], "")
        unknown = json.loads(self.sdk._safe_api_error(500, json.dumps({"code": "internal_stack_leak"})))
        self.assertEqual(unknown["code"], "")

    def test_request_https_tightens_socket_timeout_and_handles_deadline_eof(self):
        url = "https://api.paymos.io/v1/time"
        origin = "https://api.paymos.io"

        class _TimedResponse:
            def __init__(self, chunks, *, length_after_last=None):
                self.status = 200
                self.headers = {}
                self._chunks = list(chunks)
                self._length_after_last = length_after_last
                self.length = None
                self.timeouts = []
                self._sock = SimpleNamespace(settimeout=lambda t: self.timeouts.append(t))

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read1(self, _size):
                if not self._chunks:
                    return b""
                chunk = self._chunks.pop(0)
                if not self._chunks and self._length_after_last is not None:
                    self.length = self._length_after_last
                return chunk

        # Case 1: Complete body arrives right at deadline with Content-Length (length == 0).
        resp_exact = _TimedResponse([b'{"ok":true}'], length_after_last=0)
        ticks = iter([100.0, 102.5, 108.0])
        with (
            patch.object(self.sdk, "monotonic", side_effect=lambda: next(ticks)),
            patch.object(self.sdk, "build_opener") as opener,
        ):
            opener.return_value.open.return_value = resp_exact
            result = self.sdk.request_https("GET", url, {}, None, 8, origin=origin, max_bytes=1024)
        self.assertEqual((result.status, result.body), (200, b'{"ok":true}'))
        self.assertEqual(resp_exact.timeouts, [5.5])

        # Case 2: Chunked/EOF body finishes right at deadline -> final EOF check succeeds.
        resp_eof = _TimedResponse([b'{"ok":true}'])
        ticks2 = iter([200.0, 207.0, 208.5])
        with (
            patch.object(self.sdk, "monotonic", side_effect=lambda: next(ticks2)),
            patch.object(self.sdk, "build_opener") as opener,
        ):
            opener.return_value.open.return_value = resp_eof
            result2 = self.sdk.request_https("GET", url, {}, None, 8, origin=origin, max_bytes=1024)
        self.assertEqual((result2.status, result2.body), (200, b'{"ok":true}'))
        self.assertEqual(resp_eof.timeouts, [1.0, 0.001])

        # Case 3: Slow response still streaming past deadline raises PaymosTransportError.
        resp_slow = _TimedResponse([b"part1", b"part2"])
        ticks3 = iter([300.0, 307.0, 309.0])
        with (
            patch.object(self.sdk, "monotonic", side_effect=lambda: next(ticks3)),
            patch.object(self.sdk, "build_opener") as opener,
        ):
            opener.return_value.open.return_value = resp_slow
            with self.assertRaisesRegex(self.sdk.PaymosTransportError, "timed out"):
                self.sdk.request_https("GET", url, {}, None, 8, origin=origin, max_bytes=1024)

    def test_vendor_logs_clear_error_on_import_failure(self):
        with (
            patch.object(self.sdk, "import_module", side_effect=ImportError("missing", name="typing_extensions")),
            self.assertLogs(self.sdk._logger, level="ERROR") as logs,
        ):
            with self.assertRaisesRegex(self.sdk.PaymosSdkError, "unavailable"):
                self.sdk._vendor()
        self.assertTrue(any("typing_extensions" in entry for entry in logs.output))


class CheckoutWebhookRefundStandaloneTests(unittest.TestCase):
    def setUp(self):
        self.connect, self.money, self.payment, self.refund, self.sdk = _load_services()
        key = Fernet.generate_key().decode("ascii")
        self.enterContext(patch.dict(os.environ, {"PAYMOS_ODOO_ENVELOPE_KEY": key}))

    def _build_env(
        self,
        *,
        currency_name="EUR",
        rounding=0.01,
        decimal_places=2,
        amount=12.34,
        order_state="draft",
        tx_state="draft",
        capabilities=("invoice_refunds_v1",),
        contract_version=1,
    ):
        env = _FakeEnv()
        company = env.register(_Record(id=1))
        currency = env.register(_Record(
            id=2, name=currency_name, rounding=rounding, decimal_places=decimal_places, active=True,
        ))
        partner = env.register(_Record(id=3))
        website = env.register(_Record(id=4, company_id=company))
        provider = env.register(_Record(
            id=10, env=env, _table="payment_provider", company_id=company, website_id=_RecordSet(), journal_id=None,
            paymos_active_connection_id=_RecordSet(), is_live=False,
        ))
        method = env.register(_Record(
            id=11, code="paymos", payment_type="inbound", provider_id=provider, active=True,
        ))
        method_line = env.register(_Record(
            id=12, payment_provider_id=provider, payment_method_id=method, payment_account_id=13,
        ))
        journal = env.register(_Record(
            id=14, company_id=company, type="bank", inbound_payment_method_line_ids=_RecordSet([method_line]),
        ))
        provider.journal_id = journal

        creds = self.connect.Credentials(
            "prj_unit", "sandbox", "pk_test_unit", "sk_test_unit", "whsec_test_unit",
            capabilities, contract_version, True,
        )
        binding = {
            "provider_id": provider.id, "company_id": company.id,
            "generation": 1, "source_url": "https://odoo-unit.example",
        }
        connection = env["paymos.connection"].create(dict(
            binding,
            environment="sandbox",
            project_id="prj_unit",
            credentials_envelope=self.connect.seal_credentials(creds, **binding),
        ))
        provider.paymos_active_connection_id = connection
        provider.is_live = False
        provider._paymos_checkout_connection = lambda: connection

        order = env.register(_Record(
            id=30,
            _kind="sale_order",
            _lock_log=env.events,
            env=env,
            state=order_state,
            company_id=company,
            partner_invoice_id=partner,
            currency_id=currency,
            website_id=website,
            amount_total=amount,
            amount_paid=0.0 if tx_state != "done" else amount,
            order_line=_RecordSet([_Record(name="Unit Product", product_uom_qty=1, price_unit=amount)]),
            messages=[],
        ))
        order.message_post = lambda body="": order.messages.append(body)

        tx = env.register(_Transaction(
            id=40,
            _kind="parent_tx",
            _lock_log=env.events,
            env=env,
            state=tx_state,
            operation="online_redirect",
            source_transaction_id=None,
            tokenize=False,
            token_id=None,
            provider_code="paymos",
            provider_id=provider,
            payment_method_id=method,
            company_id=company,
            partner_id=partner,
            currency_id=currency,
            is_live=False,
            amount=amount,
            sale_order_ids=_RecordSet([order]),
            is_post_processed=(tx_state == "done"),
            payment_id=env.register(_Record(id=50, move_id=env.register(_Record(id=51, state="posted"))))
            if tx_state == "done" else False,
            queued_payloads=[],
        ))
        tx._env = env
        return env, provider, connection, order, tx

    @staticmethod
    def _sign(raw, secret="whsec_test_unit"):
        ts = "1700000000"
        sig = hmac.new(secret.encode("ascii"), ts.encode("ascii") + b"." + raw, hashlib.sha256).hexdigest()
        return f"t={ts},v1={sig}"

    def test_prepare_attempt_supersedes_unsent_draft_on_cart_edit_and_rejects_unsupported_currency(self):
        env, provider, _conn, order, tx1 = self._build_env(amount=12.34)
        attempt1 = self.payment.prepare_attempt(tx1)
        self.assertEqual((attempt1.generation, attempt1.amount, attempt1.disposition), (1, "12.34", "prepared"))

        # Edit cart amount before any Paymos invoice exists -> supersedes draft cleanly.
        order.amount_total = 19.99
        order.order_line[0].price_unit = 19.99
        tx2 = env.register(_Transaction(
            id=41, _kind="parent_tx", _lock_log=env.events, env=env, state="draft",
            operation="online_redirect", source_transaction_id=None, tokenize=False, token_id=None,
            provider_code="paymos", provider_id=provider, payment_method_id=tx1.payment_method_id,
            company_id=tx1.company_id, partner_id=tx1.partner_id, currency_id=tx1.currency_id,
            is_live=False, amount=19.99, sale_order_ids=_RecordSet([order]), queued_payloads=[],
        ))
        tx2._env = env
        attempt2 = self.payment.prepare_attempt(tx2)
        self.assertEqual(attempt1.disposition, "cancelled")
        self.assertEqual(tx1.state, "cancel")
        self.assertEqual((attempt2.generation, attempt2.amount, attempt2.disposition), (2, "19.99", "prepared"))

        # Unsupported currency rejected before creating attempt.
        _env_xaf, _p, _c, _o, tx_xaf = self._build_env(currency_name="XAF", rounding=1.0, decimal_places=0, amount=100)
        with self.assertRaisesRegex(self.payment.CheckoutError, "^unsupported_currency$"):
            self.payment.prepare_attempt(tx_xaf)

        # Missing refund capability rejected at checkout.
        _env_nocap, _p2, _c2, _o2, tx_nocap = self._build_env(capabilities=(), contract_version=None)
        with self.assertRaisesRegex(self.payment.CheckoutError, "^connection_unavailable$"):
            self.payment.prepare_attempt(tx_nocap)

    def test_start_attempt_definitive_400_keeps_draft_and_never_locks_before_https(self):
        env, _p, _c, _o, tx = self._build_env()
        attempt = self.payment.prepare_attempt(tx)
        env.events.clear()

        def fail_400(_method, _path, _payload):
            env.events.append(("http", "POST /v1/invoices"))
            raise _FakeApiError(400, "field_plain_text_required")

        client = SimpleNamespace(request=Mock(side_effect=fail_400), invoices=Mock())
        fake_vendor = SimpleNamespace(ApiError=_FakeApiError, PaymosError=_FakeApiError)
        with (
            patch.object(self.sdk, "_vendor", return_value=fake_vendor),
            patch.object(self.sdk, "make_client", return_value=client),
        ):
            with self.assertRaisesRegex(self.payment.CheckoutError, "^invoice_rejected$"):
                self.payment.start_attempt(attempt)
        self.assertEqual(tx.state, "draft")
        self.assertEqual(env.events, [("http", "POST /v1/invoices")])

        # Successful start acquires locks strictly AFTER HTTPS completes.
        env.events.clear()

        def ok_create(_method, _path, _payload):
            env.events.append(("http", "POST /v1/invoices"))
            return {
                "invoice_id": "inv_ordercheck1", "project_id": "prj_unit",
                "status": "awaiting_payment", "is_final": False, "is_test": True,
                "payment_url": "https://checkout.paymos.io/invoice/inv_ordercheck1",
                "order": {"external_id": attempt.external_order_id, "amount": "12.34", "currency": "EUR"},
            }

        client.request.side_effect = ok_create
        with patch.object(self.sdk, "make_client", return_value=client):
            url = self.payment.start_attempt(attempt)
        self.assertEqual(url, "https://checkout.paymos.io/invoice/inv_ordercheck1")
        self.assertEqual(env.events[0], ("http", "POST /v1/invoices"))
        self.assertEqual(env.events[1:], [("sale_order", 30), ("parent_tx", 40)])

    def test_fast_transition_invoice_and_non_odoo_shared_project_webhooks(self):
        env, _p, _c, _o, tx = self._build_env()
        attempt = self.payment.prepare_attempt(tx)
        tx._attempt = attempt
        tx._paymos_mark_checkout_pending()
        attempt.invoice_id = "inv_fast1"

        client = SimpleNamespace(invoices=Mock(), refunds=Mock())
        client.refunds.list.return_value = {"items": [], "next_cursor": None}

        # Non-Odoo invoice on shared project with valid HMAC -> 200 ignored; bad HMAC -> 401.
        other_event = json.dumps({
            "event_id": "evt_non_odoo", "event_type": "invoice.paid", "version": 1, "occurred_at": 1700000000,
            "data": {
                "invoice_id": "inv_external_other", "project_id": "prj_unit", "is_test": True,
                "status": "paid", "is_final": True,
                "order": {"external_id": "ext_1", "amount": "99.00", "currency": "USD"},
            },
        }).encode("utf-8")
        with (
            patch.object(self.sdk, "make_client", return_value=client),
            patch.object(self.sdk, "webhook_verifier", side_effect=lambda c: _HmacVerifier(c.webhook_secret)),
        ):
            with self.assertRaises(self.payment.WebhookError) as bad_sig:
                self.payment.handle_webhook(env, other_event, "t=1,v1=bad")
            self.assertEqual(bad_sig.exception.status, 401)
            self.payment.handle_webhook(env, other_event, self._sign(other_event))
            client.invoices.get.assert_not_called()

            # Stale invoice.confirming arrives when live GET is already paid -> returns 200 and queues done!
            env.events.clear()
            live_paid = {
                "invoice_id": "inv_fast1", "project_id": "prj_unit", "is_test": True,
                "status": "paid", "is_final": True,
                "order": {"external_id": attempt.external_order_id, "amount": "12.34", "currency": "EUR"},
                "payment": {"currency": "USDC", "network": "ERC20", "expected": "12.34", "paid": "12.34"},
            }

            def get_live(_inv_id):
                env.events.append(("http", "GET /v1/invoices"))
                return live_paid

            client.invoices.get.side_effect = get_live
            confirming_event = json.dumps({
                "event_id": "evt_confirming_fast", "event_type": "invoice.confirming", "version": 1,
                "occurred_at": 1700000001,
                "data": live_paid | {"status": "confirming", "is_final": False},
            }).encode("utf-8")
            self.payment.handle_webhook(env, confirming_event, self._sign(confirming_event))

        self.assertEqual(len(tx.queued_payloads), 1)
        # HTTP call occurred BEFORE DB row locks!
        self.assertEqual(env.events[0], ("http", "GET /v1/invoices"))
        self.assertEqual(env.events[1:], [("sale_order", 30), ("parent_tx", 40)])

    def test_cancelled_order_refund_503_refunds_not_enabled_late_overpayment_and_fast_withdrawal(self):
        env, _p, _c, order, parent = self._build_env(order_state="sale", tx_state="done")
        attempt = env["paymos.attempt"].create({
            "company_id": parent.company_id.id, "provider_id": parent.provider_id.id,
            "connection_id": env["paymos.connection"].rows[0].id, "sale_order_id": order.id,
            "transaction_id": parent.id, "project_id": "prj_unit", "environment": "sandbox",
            "generation": 1, "external_order_id": "odoo_paid_unit", "invoice_id": "inv_paid_unit",
            "disposition": "paid", "amount": "12.34", "currency": "EUR",
        })
        parent._attempt = attempt
        env["paymos.event"].create({
            "attempt_id": attempt.id, "transaction_id": parent.id, "kind": "invoice",
            "target_state": "done", "consumed": True, "provider_status": "paid",
            "environment": "sandbox", "project_id": "prj_unit", "event_id": "evt_paid_unit",
            "raw_sha256": "0" * 64,
        })

        # Cancel and modify paid sale.order -> refund must STILL succeed!
        order.state = "cancel"
        order.amount_total = 0.0

        invoice = {
            "invoice_id": "inv_paid_unit", "project_id": "prj_unit", "status": "paid",
            "is_final": True, "is_test": True,
            "order": {"external_id": "odoo_paid_unit", "amount": "12.34", "currency": "EUR"},
            "payment": {"currency": "USDC", "network": "ERC20", "expected": "12.34", "paid": "12.34"},
        }
        client = SimpleNamespace(invoices=Mock(), refunds=Mock())
        client.invoices.get.return_value = invoice
        client.refunds.list.return_value = {"items": [], "next_cursor": None}

        op = self.refund.request_operation(parent, "full", 12.34)
        child = op.child_transaction_id
        self.assertEqual(child.state, "pending")

        # 503 refunds_not_enabled -> definitive refusal, cancels child immediately!
        client.refunds.create.side_effect = _FakeApiError(503, "refunds_not_enabled")
        fake_vendor = SimpleNamespace(ApiError=_FakeApiError, PaymosError=_FakeApiError)
        with (
            patch.object(self.sdk, "_vendor", return_value=fake_vendor),
            patch.object(self.sdk, "make_client", return_value=client),
        ):
            self.refund.run_operation(op)
        self.assertEqual((op.state, op.review_reason, child.state), ("review", "refunds_not_enabled", "cancel"))

        # Late paid_over event enables overpayment refund + fast withdrawal.created -> completed returns processed!
        env["paymos.event"].create({
            "attempt_id": attempt.id, "transaction_id": parent.id, "kind": "invoice",
            "target_state": "observe", "consumed": True, "provider_status": "paid_over",
            "environment": "sandbox", "project_id": "prj_unit", "event_id": "evt_late_paid_over",
            "raw_sha256": "1" * 64,
        })
        self.assertTrue(self.refund.has_verified_overpayment(attempt))
        over_op = self.refund.request_operation(parent, "overpayment")
        invoice_over = invoice | {
            "status": "paid_over",
            "payment": {"currency": "USDC", "network": "ERC20", "expected": "12.34", "paid": "15.00"},
        }
        completed = {
            "type": "refund", "withdrawal_id": "wdr_fastover1", "invoice_id": "inv_paid_unit",
            "project_id": "prj_unit", "is_test": True, "mode": "overpayment",
            "external_order_id": over_op.external_order_id, "status": "completed", "is_final": True,
            "amount": "2.66", "currency": "USDC", "network": "ERC20",
            "first_sender": "0xorigin", "destination_address": "0xorigin",
        }
        created_stale = completed | {"status": "created", "is_final": False}
        client.invoices.get.return_value = invoice_over
        client.refunds.list.return_value = {"items": [completed], "next_cursor": None}
        client.refunds.get.return_value = completed
        with patch.object(self.sdk, "make_client", return_value=client):
            result = self.refund.process_withdrawal(parent, {
                "attempt_id": attempt.id,
                "event_id": "evt_wdr_stale_created",
                "event_type": "withdrawal.created",
                "raw_sha256": "2" * 64,
                "data": created_stale,
            })
        self.assertEqual(result, "processed")
        self.assertEqual(over_op.state, "completed")
        self.assertEqual(len(order.messages), 1)

    def test_environment_isolation_sandbox_in_live_live_in_sandbox_and_disconnect(self):
        env, provider, sbx_conn, order, tx = self._build_env()
        attempt = self.payment.prepare_attempt(tx)
        tx._attempt = attempt
        tx._paymos_mark_checkout_pending()
        attempt.invoice_id = "inv_sbx_iso1"
        attempt.disposition = "open"

        live_creds = self.connect.Credentials(
            "prj_unit", "live", "pk_live_unit", "sk_live_unit", "whsec_live_unit",
            ("invoice_refunds_v1",), 1, True,
        )
        binding = {
            "provider_id": provider.id, "company_id": tx.company_id.id,
            "generation": 1, "source_url": "https://odoo-unit.example",
        }
        live_conn = env["paymos.connection"].create(dict(
            binding,
            environment="live",
            project_id="prj_unit",
            credentials_envelope=self.connect.seal_credentials(live_creds, **binding),
        ))

        # Active sandbox matches
        self.assertTrue(self.payment.is_attempt_active_environment(attempt))
        self.payment.assert_native_attempt(attempt)

        # Non-bool is_live fails closed
        for bad_live in (None, 0, 1, "sandbox"):
            provider.is_live = bad_live
            self.assertFalse(self.payment.is_attempt_active_environment(attempt))
        provider.is_live = False

        # 1. Switch provider to LIVE -> sandbox attempt becomes inactive
        provider.paymos_active_connection_id = live_conn
        provider.is_live = True
        self.assertFalse(self.payment.is_attempt_active_environment(attempt))
        with self.assertRaisesRegex(self.payment.CheckoutError, "^environment_mismatch$"):
            self.payment.assert_native_attempt(attempt)
        # Explicit opt-out for already-paid refund checks passes native binding check
        self.payment.assert_native_attempt(attempt, require_active_environment=False)

        client = SimpleNamespace(invoices=Mock(), refunds=Mock())
        paid_sbx = {
            "invoice_id": "inv_sbx_iso1", "project_id": "prj_unit", "is_test": True,
            "status": "paid", "is_final": True,
            "order": {"external_id": attempt.external_order_id, "amount": "12.34", "currency": "EUR"},
            "payment": {"currency": "USDC", "network": "ERC20", "expected": "12.34", "paid": "12.34"},
        }
        raw_sbx = json.dumps({
            "event_id": "evt_sbx_in_live_1", "event_type": "invoice.paid", "version": 1,
            "occurred_at": 1700000100, "data": paid_sbx,
        }).encode("utf-8")
        with (
            patch.object(self.sdk, "make_client", return_value=client),
            patch.object(self.sdk, "webhook_verifier", side_effect=lambda c: _HmacVerifier(c.webhook_secret)),
        ):
            self.payment.handle_webhook(env, raw_sbx, self._sign(raw_sbx))
        self.assertEqual(tx.queued_payloads, [])
        self.assertEqual((attempt.disposition, attempt.review_reason), ("review", "environment_mismatch"))
        self.assertEqual(order.state, "draft")
        client.invoices.get.assert_not_called()

        # Reconcile and recover_invoice also block without API calls
        attempt.disposition = "open"
        attempt.review_reason = False
        with patch.object(self.sdk, "make_client", return_value=client):
            self.assertEqual(self.payment.reconcile_attempt(attempt), "observed")
            self.assertEqual((attempt.disposition, attempt.review_reason), ("review", "environment_mismatch"))
            attempt.disposition = "open"
            attempt.review_reason = False
            self.refund.recover_invoice(attempt)
            self.assertEqual((attempt.disposition, attempt.review_reason), ("review", "environment_mismatch"))
            self.assertEqual(attempt.paymos_reconcile_count, self.refund.MAX_CHECKS)
        self.assertEqual(tx.queued_payloads, [])
        client.invoices.get.assert_not_called()

        # Pre-existing unconsumed done marker is blocked by validate_invoice_marker and excluded from stranded_markers
        marker = env["paymos.event"].create({
            "company_id": attempt.company_id.id, "provider_id": provider.id,
            "connection_id": sbx_conn.id, "attempt_id": attempt.id, "transaction_id": tx.id,
            "project_id": "prj_unit", "environment": "sandbox", "generation": 1,
            "event_id": "evt_prequeued_sbx", "raw_sha256": "a" * 64, "kind": "invoice",
            "refund_operation_id": 0, "invoice_id": "inv_sbx_iso1",
            "external_order_id": attempt.external_order_id, "provider_reference": "inv_sbx_iso1",
            "provider_status": "paid", "target_state": "done", "amount": "12.34", "currency": "EUR",
            "token_currency": "USDC", "token_network": "ERC20", "token_expected": "12.34", "token_paid": "12.34",
            "consumed": False,
        })
        attempt.disposition = "open"
        attempt.review_reason = False
        self.assertFalse(self.payment.validate_invoice_marker(marker))
        self.assertEqual((attempt.disposition, attempt.review_reason), ("review", "environment_mismatch"))
        with (
            patch.object(self.payment, "_has_native_queue", return_value=False),
            patch.object(self.payment, "_errored_queue_count", return_value=0),
        ):
            self.assertFalse(self.payment._marker_is_requeueable(marker))
            self.assertEqual(len(self.payment.stranded_markers(env)), 0)
            # Switching back to sandbox makes an open non-mismatch marker requeueable (proving the guard above did the blocking).
            provider.paymos_active_connection_id = sbx_conn
            provider.is_live = False
            attempt.disposition = "open"
            attempt.review_reason = False
            self.assertTrue(self.payment._marker_is_requeueable(marker))
            provider.paymos_active_connection_id = live_conn
            provider.is_live = True

        # 2. Disconnected provider (paymos_active_connection_id = empty) blocks settlement too
        provider.paymos_active_connection_id = _RecordSet()
        provider.is_live = False
        attempt.disposition = "open"
        attempt.review_reason = False
        self.assertFalse(self.payment.is_attempt_active_environment(attempt))
        raw_disc = json.dumps({
            "event_id": "evt_disc_1", "event_type": "invoice.paid", "version": 1,
            "occurred_at": 1700000200, "data": paid_sbx,
        }).encode("utf-8")
        with (
            patch.object(self.sdk, "make_client", return_value=client),
            patch.object(self.sdk, "webhook_verifier", side_effect=lambda c: _HmacVerifier(c.webhook_secret)),
        ):
            self.payment.handle_webhook(env, raw_disc, self._sign(raw_disc))
        self.assertEqual(tx.queued_payloads, [])
        self.assertEqual((attempt.disposition, attempt.review_reason), ("review", "environment_mismatch"))

        # 3. Live attempt paid while provider temporarily switched back to SANDBOX -> held in review, never cancelled/settled
        env2, provider2, sbx_conn2, order2, tx2 = self._build_env()
        live_creds2 = self.connect.Credentials(
            "prj_unit", "live", "pk_live_unit", "sk_live_unit", "whsec_live_unit",
            ("invoice_refunds_v1",), 1, True,
        )
        binding2 = {
            "provider_id": provider2.id, "company_id": tx2.company_id.id,
            "generation": 1, "source_url": "https://odoo-unit.example",
        }
        live_conn2 = env2["paymos.connection"].create(dict(
            binding2,
            environment="live",
            project_id="prj_unit",
            credentials_envelope=self.connect.seal_credentials(live_creds2, **binding2),
        ))
        tx2.is_live = True
        tx2._paymos_mark_checkout_pending()
        live_attempt = env2["paymos.attempt"].create({
            "company_id": tx2.company_id.id, "provider_id": provider2.id,
            "connection_id": live_conn2.id, "sale_order_id": order2.id,
            "transaction_id": tx2.id, "project_id": "prj_unit", "environment": "live",
            "generation": 1, "external_order_id": "odoo_live_in_sbx_1", "invoice_id": "inv_live_iso2",
            "disposition": "open", "amount": "12.34", "currency": "EUR",
        })
        tx2._attempt = live_attempt
        # Provider is active in SANDBOX (sbx_conn2, is_live=False)
        self.assertFalse(self.payment.is_attempt_active_environment(live_attempt))
        paid_live = {
            "invoice_id": "inv_live_iso2", "project_id": "prj_unit", "is_test": False,
            "status": "paid", "is_final": True,
            "order": {"external_id": "odoo_live_in_sbx_1", "amount": "12.34", "currency": "EUR"},
            "payment": {"currency": "USDC", "network": "ERC20", "expected": "12.34", "paid": "12.34"},
        }
        raw_live = json.dumps({
            "event_id": "evt_live_in_sbx_2", "event_type": "invoice.paid", "version": 1,
            "occurred_at": 1700000300, "data": paid_live,
        }).encode("utf-8")
        with (
            patch.object(self.sdk, "make_client", return_value=client),
            patch.object(self.sdk, "webhook_verifier", side_effect=lambda c: _HmacVerifier(c.webhook_secret)),
        ):
            self.payment.handle_webhook(env2, raw_live, self._sign(raw_live, secret="whsec_live_unit"))
        self.assertEqual(tx2.queued_payloads, [])
        self.assertEqual((live_attempt.disposition, live_attempt.review_reason), ("review", "environment_mismatch"))
        self.assertEqual(tx2.state, "pending")
        self.assertEqual(order2.state, "draft")

    def test_b9_11_stranded_markers_keyset_pagination_past_blocked_head(self):
        env, provider, sbx_conn, _order, tx = self._build_env()
        tx._paymos_mark_checkout_pending()

        blocked_attempt = self.payment.prepare_attempt(tx)
        blocked_attempt.invoice_id = "inv_blocked_head"
        blocked_attempt.disposition = "review"
        blocked_attempt.review_reason = "environment_mismatch"

        requeueable_attempt = env["paymos.attempt"].create({
            "company_id": tx.company_id.id, "provider_id": provider.id,
            "connection_id": sbx_conn.id, "sale_order_id": _order.id,
            "transaction_id": tx.id, "project_id": "prj_unit", "environment": "sandbox",
            "generation": 1, "external_order_id": "odoo_req_tail", "invoice_id": "inv_req_tail",
            "disposition": "open", "amount": "12.34", "currency": "EUR",
        })

        # Create 40 blocked markers (> 32 batch size) at the head of paymos.event
        for idx in range(40):
            env["paymos.event"].create({
                "company_id": tx.company_id.id, "provider_id": provider.id,
                "connection_id": sbx_conn.id, "attempt_id": blocked_attempt.id, "transaction_id": tx.id,
                "project_id": "prj_unit", "environment": "sandbox", "generation": 1,
                "event_id": f"evt_blocked_{idx}", "raw_sha256": f"{idx:064x}", "kind": "invoice",
                "refund_operation_id": 0, "invoice_id": "inv_blocked_head",
                "external_order_id": blocked_attempt.external_order_id, "provider_reference": "inv_blocked_head",
                "provider_status": "paid", "target_state": "done", "amount": "12.34", "currency": "EUR",
                "consumed": False,
            })

        # Append 5 requeueable markers past the 40 blocked markers
        expected_ids = []
        for idx in range(5):
            m = env["paymos.event"].create({
                "company_id": tx.company_id.id, "provider_id": provider.id,
                "connection_id": sbx_conn.id, "attempt_id": requeueable_attempt.id, "transaction_id": tx.id,
                "project_id": "prj_unit", "environment": "sandbox", "generation": 1,
                "event_id": f"evt_tail_ok_{idx}", "raw_sha256": f"{100 + idx:064x}", "kind": "invoice",
                "refund_operation_id": 0, "invoice_id": "inv_req_tail",
                "external_order_id": "odoo_req_tail", "provider_reference": "inv_req_tail",
                "provider_status": "paid", "target_state": "done", "amount": "12.34", "currency": "EUR",
                "consumed": False,
            })
            expected_ids.append(m.id)

        with (
            patch.object(self.payment, "_has_native_queue", return_value=False),
            patch.object(self.payment, "_errored_queue_count", return_value=0),
        ):
            found = self.payment.stranded_markers(env, limit=8)
            self.assertEqual([m.id for m in found], expected_ids)

            found_capped = self.payment.stranded_markers(env, limit=3)
            self.assertEqual([m.id for m in found_capped], expected_ids[:3])

            found_zero = self.payment.stranded_markers(env, limit=0)
            self.assertEqual(len(found_zero), 0)

    def test_r10_a4_06_non_refund_payout_foreign_project_and_non_transient_4xx_webhooks(self):
        env, _provider, _conn, _order, tx = self._build_env()
        attempt = self.payment.prepare_attempt(tx)
        tx._attempt = attempt
        tx._paymos_mark_checkout_pending()
        attempt.invoice_id = "inv_r10_odoo_1"
        attempt.disposition = "open"

        client = SimpleNamespace(invoices=Mock(), refunds=Mock())
        client.refunds.list.return_value = {"items": [], "next_cursor": None}
        fake_vendor = SimpleNamespace(ApiError=_FakeApiError, PaymosError=_FakeApiError)

        with (
            patch.object(self.sdk, "_vendor", return_value=fake_vendor),
            patch.object(self.sdk, "make_client", return_value=client),
            patch.object(self.sdk, "webhook_verifier", side_effect=lambda c: _HmacVerifier(c.webhook_secret)),
        ):
            # 1. Non-refund merchant payout withdrawal.* (no invoice_id, type != "refund"):
            #    forged HMAC -> 401; valid HMAC -> 200 (ignored_non_refund_payout), 0 API calls.
            payout_raw = json.dumps({
                "event_id": "evt_r10_payout_1",
                "event_type": "withdrawal.completed",
                "version": 1,
                "occurred_at": 1700001000,
                "data": {
                    "withdrawal_id": "wdr_merchant_payout_1",
                    "type": "payout",
                    "project_id": "prj_unit",
                    "is_test": True,
                    "status": "completed",
                },
            }).encode("utf-8")
            with self.assertRaises(self.payment.WebhookError) as payout_bad:
                self.payment.handle_webhook(env, payout_raw, "t=1,v1=bad")
            self.assertEqual(payout_bad.exception.status, 401)
            self.assertEqual(
                self.payment.handle_webhook(env, payout_raw, self._sign(payout_raw)),
                "ignored_non_refund_payout",
            )
            client.invoices.get.assert_not_called()

            # 2. Foreign-project invoice.* and withdrawal.* refund with valid HMAC -> 200 (ignored_foreign),
            #    0 API calls; forged HMAC -> 401; cross-env is_test=False with sandbox secret -> 401.
            foreign_inv_raw = json.dumps({
                "event_id": "evt_r10_foreign_proj_inv",
                "event_type": "invoice.paid",
                "version": 1,
                "occurred_at": 1700001001,
                "data": {
                    "invoice_id": "inv_other_proj_1",
                    "project_id": "prj_elsewhere",
                    "is_test": True,
                    "status": "paid",
                    "is_final": True,
                    "order": {"external_id": "other_order_1", "amount": "25.00", "currency": "EUR"},
                },
            }).encode("utf-8")
            with self.assertRaises(self.payment.WebhookError) as foreign_bad:
                self.payment.handle_webhook(env, foreign_inv_raw, "t=1,v1=bad")
            self.assertEqual(foreign_bad.exception.status, 401)
            self.assertEqual(
                self.payment.handle_webhook(env, foreign_inv_raw, self._sign(foreign_inv_raw)),
                "ignored_foreign",
            )

            foreign_wdr_raw = json.dumps({
                "event_id": "evt_r10_foreign_proj_wdr",
                "event_type": "withdrawal.completed",
                "version": 1,
                "occurred_at": 1700001002,
                "data": {
                    "withdrawal_id": "wdr_other_proj_1",
                    "invoice_id": "inv_other_proj_1",
                    "project_id": "prj_elsewhere",
                    "type": "refund",
                    "mode": "full",
                    "is_test": True,
                    "status": "completed",
                },
            }).encode("utf-8")
            self.assertEqual(
                self.payment.handle_webhook(env, foreign_wdr_raw, self._sign(foreign_wdr_raw)),
                "ignored_foreign",
            )

            wrong_env_raw = json.dumps({
                "event_id": "evt_r10_wrong_env",
                "event_type": "invoice.paid",
                "version": 1,
                "occurred_at": 1700001003,
                "data": {
                    "invoice_id": "inv_other_proj_2",
                    "project_id": "prj_elsewhere",
                    "is_test": False,
                    "status": "paid",
                    "is_final": True,
                    "order": {"external_id": "other_order_2", "amount": "25.00", "currency": "EUR"},
                },
            }).encode("utf-8")
            with self.assertRaises(self.payment.WebhookError) as wrong_env_err:
                self.payment.handle_webhook(env, wrong_env_raw, self._sign(wrong_env_raw))
            self.assertEqual(wrong_env_err.exception.status, 401)
            client.invoices.get.assert_not_called()

            # 3. Non-transient 4xx PaymosError (400, 403, 404, 410, 422) -> 200 manual_review + dedup commit.
            for status_code in (400, 403, 404, 410, 422):
                ev_id = f"evt_r10_4xx_{status_code}"
                raw_4xx = json.dumps({
                    "event_id": ev_id,
                    "event_type": "invoice.paid",
                    "version": 1,
                    "occurred_at": 1700001010 + status_code,
                    "data": {
                        "invoice_id": "inv_r10_odoo_1",
                        "project_id": "prj_unit",
                        "is_test": True,
                        "status": "paid",
                        "is_final": True,
                        "order": {"external_id": attempt.external_order_id, "amount": "12.34", "currency": "EUR"},
                    },
                }).encode("utf-8")
                client.invoices.get.side_effect = _FakeApiError(status_code, "not_found")
                self.assertEqual(
                    self.payment.handle_webhook(env, raw_4xx, self._sign(raw_4xx)),
                    "manual_review",
                )
                self.assertEqual(attempt.disposition, "review")
                self.assertEqual(attempt.review_reason, f"api_error_{status_code}")
                marker = env["paymos.event"].search([("event_id", "=", ev_id)], limit=1)
                self.assertTrue(bool(marker) and marker.consumed)

                # Exact replay hits committed dedup marker with 0 extra API calls.
                calls_before = client.invoices.get.call_count
                self.assertEqual(
                    self.payment.handle_webhook(env, raw_4xx, self._sign(raw_4xx)),
                    "duplicate",
                )
                self.assertEqual(client.invoices.get.call_count, calls_before)

            # 4. Transient 408 / 429 / 500 / 503 and transport errors MUST still raise WebhookError(503)
            #    without committing a dedup marker.
            attempt.disposition = "open"
            attempt.review_reason = False
            for idx, err in enumerate((
                _FakeApiError(408, "timeout"),
                _FakeApiError(429, "rate_limited"),
                _FakeApiError(500, "internal_error"),
                _FakeApiError(503, "unavailable"),
                self.sdk.PaymosTransportError("connection reset"),
            )):
                ev_id = f"evt_r10_transient_{idx}"
                raw_tr = json.dumps({
                    "event_id": ev_id,
                    "event_type": "invoice.paid",
                    "version": 1,
                    "occurred_at": 1700002000 + idx,
                    "data": {
                        "invoice_id": "inv_r10_odoo_1",
                        "project_id": "prj_unit",
                        "is_test": True,
                        "status": "paid",
                        "is_final": True,
                        "order": {"external_id": attempt.external_order_id, "amount": "12.34", "currency": "EUR"},
                    },
                }).encode("utf-8")
                client.invoices.get.side_effect = err
                with self.assertRaises(self.payment.WebhookError) as tr_err:
                    self.payment.handle_webhook(env, raw_tr, self._sign(raw_tr))
                self.assertEqual(tr_err.exception.status, 503)
                self.assertFalse(env["paymos.event"].search([("event_id", "=", ev_id)], limit=1))

            self.assertEqual(tx.queued_payloads, [])


class ConnectJsAndStaticContractTests(unittest.TestCase):
    def test_connect_js_syntax_template_and_runtime_guards(self):
        js_path = _ADDON_DIR / "static" / "src" / "js" / "connect.js"
        source = js_path.read_text(encoding="utf-8")
        self.assertNotIn("t-esc", source)
        self.assertIn("t-out", source)

        node = shutil.which("node")
        if not node:
            self.skipTest("node executable not available")

        check = subprocess.run([node, "--check", str(js_path)], capture_output=True, text=True, check=False)
        self.assertEqual(check.returncode, 0, check.stderr)

        harness = r"""
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";

const raw = fs.readFileSync(process.argv[1], "utf8");
const transformed = raw
  .replace(/^import .*$/gm, "")
  .replace("registry.category(\"actions\").add(\"payment_paymos.connect\", openPaymosConnect);",
           "globalThis.__registered = { openPaymosConnect, PaymosConnectDialog };");

const timers = new Map();
let nextTimer = 1;
const cleared = [];
let destroyCb = null;
let mountCb = null;
const notifications = [];
const dialogs = [];
let currentServices = {};

const context = vm.createContext({
  URL,
  Number,
  Math,
  Boolean,
  Component: class {},
  onMounted: (fn) => { mountCb = fn; },
  onWillDestroy: (fn) => { destroyCb = fn; },
  signal: (initial) => {
    let val = initial;
    const fn = () => val;
    fn.set = (v) => { val = v; };
    return fn;
  },
  t: { function: () => "fn", number: () => "num", string: () => "str" },
  useProps: () => ({}),
  xml: (strings, ...vals) => strings.reduce((a, s, i) => a + s + (vals[i] ?? ""), ""),
  browser: {
    setTimeout: (fn, ms) => { const id = nextTimer++; timers.set(id, { fn, ms }); return id; },
    clearTimeout: (id) => { cleared.push(id); timers.delete(id); },
  },
  Dialog: class {},
  _t: (s) => s,
  useService: (name) => currentServices[name],
});
vm.runInContext(transformed, context);
const { openPaymosConnect, PaymosConnectDialog } = context.__registered;

// 1. Malformed verification_url must NOT throw TypeError; must notify danger.
currentServices = {
  notification: { add: (msg, opts) => notifications.push({ msg, opts }) },
  dialog: { add: (cls, props) => dialogs.push({ cls, props }) },
};
openPaymosConnect({ services: currentServices }, {
  params: {
    provider_id: 1, flow_id: "f1", user_code: "ABCD-EFGH",
    verification_url: "not-a-valid-url", approval_origin: "https://app.paymos.io", retry_after: 5,
  },
});
assert.equal(notifications.length, 1);
assert.equal(notifications[0].opts.type, "danger");
assert.equal(dialogs.length, 0);

// 2. Dual signature: (env, action) AND (action, options).
const validAction = {
  params: {
    provider_id: 7, flow_id: "flow7", user_code: "WXYZ-1234",
    verification_url: "https://app.paymos.io/connect/cms/verify?user_code=WXYZ-1234",
    approval_origin: "https://app.paymos.io", retry_after: 5,
  },
};
openPaymosConnect({ services: currentServices }, validAction);
openPaymosConnect(validAction, {});
assert.equal(dialogs.length, 2);
assert.equal(dialogs[0].props.providerId, 7);
assert.equal(dialogs[1].props.flowId, "flow7");

// 3. onWillDestroy mid-RPC stops polling loop completely (no leaked timer, no status mutation).
let resolveRpc;
currentServices = {
  orm: { call: () => new Promise((resolve) => { resolveRpc = resolve; }) },
  action: { doAction: async () => {} },
  notification: { add: (msg, opts) => notifications.push({ msg, opts }) },
};
const dlg = new PaymosConnectDialog();
dlg.props = { providerId: 7, flowId: "flow7", userCode: "WXYZ-1234", verificationUrl: "https://app.paymos.io/connect/cms/verify", retryAfter: 5, close: () => { throw new Error("close must not fire after destroy"); } };
dlg.setup();
mountCb();
assert.equal(timers.size, 1);
const pollPromise = dlg.poll();
destroyCb();
resolveRpc({ status: "waiting", retry_after: 5 });
await pollPromise;
assert.equal(timers.size, 0, "No new timer may be scheduled after destroy");
assert.equal(dlg.alive, false);
"""
        run = subprocess.run([node, "--input-type=module", "-e", harness, str(js_path)], capture_output=True, text=True, check=False)
        self.assertEqual(run.returncode, 0, run.stderr or run.stdout)


if __name__ == "__main__":
    unittest.main()
