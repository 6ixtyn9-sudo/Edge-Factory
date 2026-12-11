from __future__ import annotations

from edgefactory import consensus_contracts as cc


def test_soccerpredictions_tip_odds_price_certification_math_not_execution():
    row = {"p1": 51, "px": 26, "p2": 23, "tip": "Home win", "tip_odds": 1.75}

    assert "soccerpredictions" in cc.REMINE_SOURCES
    side, probabilities = cc._remine_signal(row, "1x2")
    assert side == "home"
    assert probabilities == {"home": 0.51, "draw": 0.26, "away": 0.23}
    # The quote is admitted for certification math only when its tip names the side.
    assert cc._remine_odds([row], "1x2", side) == 1.75
    # Preserve the existing fractional-confidence convention for other
    # categorical sources; only Feedinco's tagged tip is on a 0–100 scale.
    assert cc._remine_signal({"tip": "1", "p_pick": 0.7}, "1x2") == (
        "home", {"home": 0.7})

    # Eligibility is wired into the existing contract validator. Publishing
    # still requires a mined contract to pass the existing sample/stat gates.
    contract = cc.contract_spec({
        "market": "1x2", "sources": ["soccerpredictions"],
        "strategy": "single", "follow_source": None, "threshold": 0,
    })
    assert contract["sources"] == ["soccerpredictions"]
