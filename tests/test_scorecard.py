"""The scorecard splits current results into the development set and the validation set, and freezes them."""
import json

import pytest

from src.evaluation.scorecard import save, scorecard, to_markdown


def test_scorecard_on_pipeline_output(pipeline_con, monkeypatch, tmp_path):
    import src.evaluation.scorecard as sc
    from src.reference_data import DevelopmentSet, EvaluationSets
    # the fixture company is out of sample unless the development set names it
    monkeypatch.setattr(sc, "evaluation_sets", lambda: EvaluationSets(
        version="t", development=DevelopmentSet(tickers=["TSLA"], why="test")))
    card = scorecard(pipeline_con)
    dev, oos = card["groups"]["development"], card["groups"]["validation"]
    assert dev == {"filings": 0} and oos["companies"] == 1 and oos["filings"] == 1
    assert oos["xbrl"] == {**oos["xbrl"], "compared": 5, "matched": 3, "agreement": 0.6}
    assert oos["xbrl"]["why_not"] == {"unit_scale_mismatch": 1, "material_difference": 1}
    assert oos["model_missed_a_tagged_value"] == 1                      # cash: tagged, not extracted
    assert oos["review"]["findings_by_method"] == {"rules": 2, "agent": 1}
    assert oos["review"]["findings_with_verified_citations"] == 3
    assert card["groups"]["all"]["filings"] == 1

    md = to_markdown(card)
    assert "| Match XBRL at printed precision |  | 3 / 5 (60.0%) | 3 / 5 (60.0%) |" in md
    assert oos["cost_per_filing_usd"] is None or oos["model_calls"] > 0
    json_path, md_path = save(card, tmp_path)
    assert json.loads(json_path.read_text())["groups"]["validation"]["filings"] == 1
    with pytest.raises(FileExistsError):  # a recorded scorecard is never overwritten
        save(card, tmp_path)


def test_cli_prints_and_saves(pipeline_con, monkeypatch, tmp_path, capsys):
    from src import cli
    import src.evaluation.scorecard as sc
    monkeypatch.setattr(sc, "REPORTS_DIR", tmp_path)
    monkeypatch.setattr(sc.save, "__defaults__", (tmp_path,))
    cli.main(["scorecard"])
    out = capsys.readouterr().out
    assert "# Scorecard" in out and "saved" in out
    assert len(list(tmp_path.glob("scorecard-*.md"))) == 1
