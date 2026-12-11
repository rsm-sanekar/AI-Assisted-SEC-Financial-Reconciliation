import pytest

from src.normalization.financial_normalizer import apply_scale, parse_number


@pytest.mark.parametrize("value,scale,neg,expected", [
    (97690, "millions", False, 97_690_000_000),
    (1.5, "billions", False, 1_500_000_000),
    (250, "thousands", True, -250_000),
    (42, None, False, 42),
])
def test_apply_scale(value, scale, neg, expected):
    assert apply_scale(value, scale, neg) == expected


def test_apply_scale_unknown_unit():
    with pytest.raises(ValueError):
        apply_scale(1, "lakhs")


@pytest.mark.parametrize("text,expected", [
    ("(1,234.5)", (1234.5, True)),
    ("$ 97,690", (97690.0, False)),
    ("-12", (12.0, True)),
])
def test_parse_number(text, expected):
    assert parse_number(text) == expected


def test_sign_convention_from_definitions():
    from src.config import METRICS
    from src.normalization.financial_normalizer import apply_sign_convention
    # capex shown as (9,041) in the cash flow statement is an amount paid: XBRL records it as positive
    assert METRICS["capital_expenditures"]["sign"] == "magnitude"
    assert apply_sign_convention(-9_041_000_000.0, "magnitude") == 9_041_000_000.0
    # a net loss keeps its sign, so a real sign error can still be caught
    assert METRICS["net_income"]["sign"] == "as_reported"
    assert apply_sign_convention(-5.0, "as_reported") == -5.0
    assert apply_sign_convention(None, "magnitude") is None
