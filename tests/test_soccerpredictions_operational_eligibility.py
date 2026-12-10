from __future__ import annotations

from edgefactory import consensus_contracts as cc


def test_soccerpredictions_can_be_a_1x2_voter_but_not_an_1x2_price_source():
    row = {"p1": 51, "px": 26, "p2": 23, "tip_odds": 1.75}

    assert "soccerpredictions" in cc.REMINE_SOURCES
    side, probabilities = cc._remine_signal(row, "1x2")
    assert side == "home"
    assert probabilities == {"home": 0.51, "draw": 0.26, "away": 0.23}
    assert cc._remine_odds([row], "1x2", side) is None

    # Eligibility is wired into the existing contract validator. Publishing
    # still requires a mined contract to pass the existing sample/stat gates.
    contract = cc.contract_spec({
        "market": "1x2", "sources": ["soccerpredictions"],
        "strategy": "single", "follow_source": None, "threshold": 0,
    })
    assert contract["sources"] == ["soccerpredictions"]
