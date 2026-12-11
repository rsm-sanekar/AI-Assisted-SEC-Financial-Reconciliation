import pytest

from src.reconciliation.reconciler import classify, review_reasons


REV = 394_328e6  # printed in millions


@pytest.mark.parametrize("llm,xbrl,period_ok,status,reason", [
    (REV, REV, True, "match", "exact"),
    (REV + 1e6, REV, True, "match", "within_rounding"),            # one printed step off: rounding
    (REV + 54e6, REV, True, "minor_difference", "small_difference"),  # 394,382 vs 394,328: a transposed digit
    (REV * 1.10, REV, True, "mismatch", "value_mismatch"),
    (100.0, 100_000.0, True, "mismatch", "unit_scale_mismatch"),
    (100_000_000.0, 100.0, True, "mismatch", "unit_scale_mismatch"),
    (-REV, REV, True, "mismatch", "sign_flip"),
    (REV, REV, False, "mismatch", "period_mismatch"),
    (None, 100.0, True, "missing_llm", "llm_not_found"),
    (100.0, None, True, "missing_xbrl", "no_matching_xbrl_fact"),
])
def test_classify(llm, xbrl, period_ok, status, reason):
    r = classify(llm, xbrl, period_ok)
    assert (r["status"], r["reason"]) == (status, reason)


def test_review_triggers():
    rec = classify(100.0, 100.0, True)
    assert review_reasons(rec, 0.95, True, False) == []
    # low confidence alone doesn't send an exact XBRL match to review, but does when unconfirmed
    assert "low_confidence" not in review_reasons(rec, 0.5, True, False)
    assert "low_confidence" in review_reasons(classify(110.0, 100.0, True), 0.5, True, False)
    assert "low_confidence" in review_reasons(classify(100.0, None, True), 0.5, True, False)
    assert review_reasons(classify(None, None, True), 0.2, None, False) == []
    assert "no_verified_citation" in review_reasons(rec, 0.95, False, False)
    assert "fallback_xbrl_concept" in review_reasons(rec, 0.95, True, True)
    assert "unit_mismatch" in review_reasons(classify(1.0, 1000.0, True), 0.95, True, False)


def test_missing_xbrl_always_needs_review():
    # a value we can't check against XBRL must not be auto-approved, even with high confidence and a verified quote
    rec = classify(100.0, None, True)
    assert "no_xbrl_to_verify" in review_reasons(rec, 0.99, True, False)


def test_precision_not_percentage():
    # 0.5% of $394 billion is about $2 billion: a percentage would call these matches
    assert classify(REV + 1.9e9, REV, True)["status"] != "match"
    assert classify(REV + 54e6, REV, True)["status"] != "match"
    # the rounding step comes from the XBRL decimals when known: in thousands, a million off is beyond it
    assert classify(1_234_567e3 + 1e6, 1_234_567e3, True, unit=1e3)["status"] != "match"


def test_materiality_sets_severity():
    m = 0.005 * REV  # 0.5% of revenue, about $1.97 billion
    assert classify(REV + 54e6, REV, True, materiality=m)["reason"] == "clearly_trivial_difference"
    assert classify(REV + 500e6, REV, True, materiality=m)["reason"] == "immaterial_difference"
    hi = classify(REV + 3e9, REV, True, materiality=m)
    assert (hi["severity"], hi["reason"]) == ("high", "material_difference")
    # every difference beyond rounding goes to review, however small: it is a different number
    assert "value_differs_from_xbrl" in review_reasons(classify(REV + 54e6, REV, True, materiality=m), 0.99, True, False)
