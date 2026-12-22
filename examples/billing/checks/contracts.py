import unittest

from packages.money import invoice_payload


class WebMoneyContract(unittest.TestCase):
    def test_display_amount(self):
        payload = invoice_payload(2500, "USD")
        self.assertEqual(
            f"{int(payload['amount_minor']) / 100:.2f} {payload['currency']}",
            "25.00 USD",
        )


class WorkerInvoiceContract(unittest.TestCase):
    def test_integer_minor_unit(self):
        payload = invoice_payload(2500, "USD")
        self.assertIs(type(payload["amount_minor"]), int)
        self.assertEqual(payload, {"amount_minor": 2500, "currency": "USD"})
