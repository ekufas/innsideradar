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


# --- Formater funnet i ekte Newsweb-data (backfill 2023–2026) ---------------

def test_related_party_company_role_before_person():
    t = one("PBB Protection ApS, a close associate of CEO of Scanfiber Composites A/S and primary insider "
            "Peter Bjørn Bertelsen, has today, 26 November 2026, purchased 121,573 shares in Fjord Defence "
            "Group ASA at an average price of NOK 12.11857279 per share. Following the transaction, Peter "
            "Bjørn Bertelsen owns a total of 121,573 shares in Fjord Defence Group ASA through PBB Protection ApS.")
    assert t.insider == "Peter Bjørn Bertelsen"
    assert t.holding_after == 121573


def test_vice_chairman_is_board_and_name_after_company():
    t = one("AWC AS, a related party to vice chairman in Protector Forsikring ASA Arve Ree, has today "
            "1 December 2026 acquired 92,367 shares in Protector Forsikring ASA at a price of NOK 496.0283 "
            "per share. Following this transaction, AWC AS holds 18,481,942 shares in Protector Forsikring ASA.")
    assert t.role == "BOARD"
    assert t.insider == "Arve Ree"
    assert t.holding_after == 18_481_942


def test_gjennomsnittskurs():
    t = one("Knut Jacob Jakobsen, nærstående til Sandra Holm, Organisasjonsdirektør i Måsøval AS (MAS), har i "
            "dag den 12. mars 2024 kjøpt 1.700 aksjer i MAS til en gjennomsnittskurs på NOK 29,3 per aksje. "
            "Beholdningen etter denne transaksjonen er 1.700 i MAS.")
    assert (t.shares, t.price, t.holding_after) == (1700, 29.3, 1700)
    assert t.insider == "Sandra Holm"


def test_kurs_without_currency():
    t = one("AHB Invest AS, nærstående foretak til styreleder Arild Bødal, har 28. mars 2023 kjøpt "
            "11 500 egenkapitalbevis i Sparebanken Vest til kurs 85,7. Se vedlegg for mer informasjon.")
    assert (t.shares, t.price, t.role, t.insider) == (11500, 85.7, "CHAIR", "Arild Bødal")


def test_at_the_average_price():
    t = one("Kabara Invest AS, fully owned by Chief Executive Officer (CEO) Klara-Lise Aasen in SpareBank 1 "
            "Østlandet, has today purchased 2,000 equity certificates in SPOL at the average price NOK 152.90 "
            "per EC (NOK 305,792). New holding for Klara-Lise Aasen and Kabara Invest AS is 12,086 equity certificates.")
    assert (t.shares, t.price, t.role) == (2000, 152.9, "CEO")
    assert t.insider == "Klara-Lise Aasen"


def test_foreign_currency_converted():
    t = one("Henrik Gertz, Vice President, Global Operations of Asetek A/S, and a closely related individual "
            "have on 19 June 2023 purchased 41,453 shares in the open market at an average price of DKK 5,28 per share.")
    assert t.price == pytest.approx(5.28 * 1.6)


def test_shares_without_price_gets_flag():
    t = one("Yngvil Åsheim is a board member in WAWI. Yngvil Åsheim bought 4 250 shares today, 4 May, "
            "as described in the attached notification.")
    assert (t.shares, t.price) == (4250, 0.0)
    assert "kurs fra børs" in t.flags


def test_apostrophe_thousands_and_another():
    t = one("AWC AS, a related party to vice chairman in Protector Forsikring ASA Arve Ree, has today 19 March "
            "2026 acquired another 23'285 shares in Protector Forsikring ASA at a price of NOK 505 per share. "
            "Following this transaction, AWC AS holds 16'938'402 shares in Protector Forsikring ASA.")
    assert (t.shares, t.price, t.holding_after) == (23285, 505, 16_938_402)


def test_yesterday_and_mr():
    t = one("Trond Fiskum, President & CEO of Kongsberg Automotive ASA and a primary insider, purchased yesterday "
            "300,000 shares at an average price of NOK 1.99 per share. After this transaction, Mr. Fiskum owns "
            "1,200,000 shares in Kongsberg Automotive ASA.")
    assert (t.shares, t.price, t.holding_after, t.role) == (300000, 1.99, 1_200_000, "CEO")


def test_etter_denne_transaksjonen():
    t = one("Jaro Invest AS, et selskap deleid av Robert Burud, styremedlem i Matvareexpressen AS har 9. oktober "
            "2023 kjøpt 100 aksjer i Matvareexpressen AS til en gjennomsnittskurs på 65 kroner per aksje. Etter "
            "denne transaksjonen eier Jaro Invest AS 122 742 aksjer.")
    assert (t.shares, t.price, t.holding_after) == (100, 65, 122742)
