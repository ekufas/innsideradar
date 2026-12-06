"""Parsertester. Eksempel 1–3 er basert på ekte Newsweb-meldinger (Telenor, SpareBank 1 Nord-Norge)."""

import pytest

from innsideradar.parser import parse_price, parse_shares, parse_text


def one(text):
    trades = parse_text(text)
    assert len(trades) == 1, trades
    return trades[0]


def test_telenor_english():
    t = one("On 6 February 2026 Dan Ouchterlony, a member of Telenor ASA's Group Management "
            "Team and a primary insider, acquired 5,550 Telenor shares at NOK 173.5 per share. "
            "Updated shareholding after the transaction is 30,146 shares.")
    assert (t.action, t.shares, t.price) == ("buy", 5550, 173.5)
    assert t.holding_after == 30146
    assert t.insider == "Dan Ouchterlony"
    assert t.role == "EXEC"
    assert t.kind == "market"


def test_telenor_norwegian():
    t = one("Dan Ouchterlony, medlem av konsernledelsen i Telenor ASA og primærinnsider, har den "
            "6. februar 2026 kjøpt 5.550 aksjer i Telenor til kurs 173,5 kroner per aksje. "
            "Ny beholdning etter transaksjonen er 30.146 aksjer.")
    assert (t.action, t.shares, t.price, t.holding_after) == ("buy", 5550, 173.5, 30146)
    assert t.role == "EXEC"


def test_equity_certificate_norwegian_decimal_in_english_text():
    t = one("Ola Hansen, CFO in SpareBank 1 Nord-Norge, acquired 2,892 NONG at Oslo Børs at "
            "NOK 155,58 per Equity Certificate. Updated holding after the transaction is 3,078 certificates.")
    assert (t.shares, t.price, t.holding_after) == (2892, 155.58, 3078)
    assert t.role == "CFO"
    assert t.insider == "Ola Hansen"


def test_board_fee_purchase_is_program():
    t = one("Board members of Mowi ASA have today purchased shares in accordance with the resolution "
            "of the AGM that 20 % of the board remuneration shall be used to buy shares. Leif Teksum, "
            "Chairman of the Board, bought 484 shares at NOK 206.20 per share.")
    assert t.kind == "program"


def test_norwegian_sale_with_holding():
    t = one("Ola Nordmann, finansdirektør i Eksempel ASA, har i dag solgt 140 350 aksjer til en "
            "gjennomsnittlig kurs på NOK 36,1528. Etter salget eier Nordmann 10 000 aksjer.")
    assert (t.action, t.shares, t.price) == ("sell", 140350, 36.1528)
    assert t.holding_after == 10000
    assert t.role == "CFO"


def test_related_party_takes_person_and_role():
    t = one("Saturn AS, a company closely associated with Kari Hansen, Chair of the Board of Fjord "
            "Defence Group ASA, has on 26 November 2026 purchased 79,000 shares in the company at an "
            "average price of NOK 11.8515 per share. Following the transaction, Saturn AS and close "
            "associates hold 1,250,000 shares.")
    assert t.insider == "Kari Hansen"
    assert t.role == "CHAIR"
    assert "nærstående" in t.flags
    assert t.holding_after == 1_250_000
    assert t.price == 11.8515


def test_private_placement():
    t = one("In connection with the private placement announced on 3 March, CEO Per Olsen has "
            "subscribed for 200,000 new shares at NOK 5.00 per share.")
    assert t.kind == "placement"
    assert t.role == "CEO"
    assert t.insider == "Per Olsen"


def test_total_amount_converted_to_price():
    t = one("Board member Anne Berg bought 10,000 shares for a total amount of NOK 1,250,000.")
    assert t.price == pytest.approx(125.0)


def test_norwegian_a_kr():
    t = one("Styremedlem Anne Berg har kjøpt 10 000 aksjer à kr 12,50.")
    assert (t.shares, t.price, t.role, t.insider) == (10000, 12.5, "BOARD", "Anne Berg")


def test_employee_rep():
    t = one("Hilde Karlsen, employee-elected board member of Aker Solutions ASA, has bought "
            "7,400 shares at NOK 40.50 per share.")
    assert t.role == "EMPLOYEE_REP"


def test_option_exercise_sale_is_program():
    trades = parse_text("John Smith, CTO, has exercised 50,000 options at NOK 10.00 and sold "
                        "20,000 shares at NOK 30.00 to cover tax.")
    assert trades and all(t.kind == "program" for t in trades)


def test_no_trade_text():
    assert parse_text("Ex-dividend NOK 2.50 today.") == []


@pytest.mark.parametrize("raw,expected", [
    ("173,5", 173.5), ("173.5", 173.5), ("1 234,56", 1234.56), ("1.234,56", 1234.56),
    ("1,234.56", 1234.56), ("83,7879", 83.7879), ("12", 12.0), ("206.20.", 206.2),
])
def test_parse_price(raw, expected):
    assert parse_price(raw) == pytest.approx(expected)


@pytest.mark.parametrize("raw,expected", [
    ("5.550", 5550), ("5,550", 5550), ("140 350", 140350), ("1,250,000", 1250000), ("484", 484),
])
def test_parse_shares(raw, expected):
    assert parse_shares(raw) == expected
