"""Shared invoice payload for the synthetic web and worker consumers."""


def invoice_payload(amount_minor: int, currency: str) -> dict[str, int | str]:
    return {"amount_minor": amount_minor, "currency": currency}
