"""Markedsverdier i Black–Litterman: historisk antall aksjer, splittgrunnlag og reserve.

Kjør med:  python -m pytest tests
"""
import json

import numpy as np
import pandas as pd
import pytest

from pipeline.data import MarketData, clean_shares, fetch_shares_history, shares_on_price_basis
from pipeline.model import market_caps, shares_at

DATES = pd.bdate_range("2017-01-02", "2019-12-31")
SPLIT = pd.Timestamp("2018-06-01")      # spleis 100:1 (Yahoo: splittforhold 0,01)
ISSUE = pd.Timestamp("2019-01-15")      # emisjon: 10 mill. → 50 mill. aksjer
OTHERS = ["B", "C", "D", "E", "F"]


def yahoo_shares(points: dict) -> pd.Series:
    """Antall aksjer slik Yahoo leverer det: tidssone, og flere verdier på samme dato."""
    idx = pd.DatetimeIndex([pd.Timestamp(d) for d, _ in points]).tz_localize("Europe/Oslo")
    return pd.Series([v for _, v in points], index=idx, dtype="int64")


def make_md(extra_shares: dict | None = None) -> MarketData:
    tickers = ["X"] + OTHERS + ["NY"]
    # X: faktisk kurs 2 kr før spleisen og 200 kr etter. Yahoo justerer kursen bakover
    # for spleisen, så den justerte kursen er 200 kr hele perioden.
    close = pd.DataFrame(100.0, index=DATES, columns=tickers)
    close["X"] = 200.0
    vol = pd.DataFrame(1e5, index=DATES, columns=tickers)
    raw = {
        # Yahoo-antallet er ikke splittjustert: 1 000 mill. før spleisen, 10 mill. etter.
        # 25. og 28. mai melder Yahoo det nye antallet før spleisen trer i kraft.
        "X": yahoo_shares([
            ("2017-01-10", 1_000_000_000), ("2017-01-10", 1_000_000_000), ("2017-06-01", 1_000_000_000),
            ("2018-05-25", 10_000_000), ("2018-05-28", 10_000_000), ("2018-06-01", 10_000_000), ("2018-09-01", 10_000_000),
            ("2019-01-15", 50_000_000), ("2019-01-16", 50_000_000), ("2019-01-17", 50_000_000),
        ]),
        **{t: yahoo_shares([("2016-12-01", 100_000_000), ("2018-01-01", 100_000_000)]) for t in OTHERS},
    }
    raw.update(extra_shares or {})
    splits = {"X": pd.Series([0.01], index=[SPLIT])}
    shares = {t: shares_on_price_basis(clean_shares(s), splits.get(t)) for t, s in raw.items()}
    bench = pd.Series(1000.0, index=DATES)
    rf = pd.Series(0.03, index=DATES)
    return MarketData(close, close, vol, bench, shares, rf, "test")


def adv_mnok(md, tickers):
    return (md.close[tickers] * md.volume[tickers]).median() / 1e6


def caps(md, asof):
    tickers = list(md.close.columns)
    return market_caps(md, tickers, pd.Timestamp(asof), adv_mnok(md, tickers))


@pytest.mark.parametrize("asof, expected", [
    ("2018-03-01", 2e9),    # før spleisen: 2 kr × 1 000 mill. aksjer
    ("2018-05-29", 2e9),    # Yahoo har byttet grunnlag før spleisen – skal ikke gi 100 × feil
    ("2018-09-03", 2e9),    # etter spleisen: 200 kr × 10 mill. aksjer
    ("2019-03-01", 10e9),   # etter emisjonen: 200 kr × 50 mill. aksjer
])
def test_markedsverdi_med_spleis_og_emisjon(asof, expected):
    mcap, fallback, _ = caps(make_md(), asof)
    assert "X" not in fallback
    assert mcap["X"] == pytest.approx(expected, rel=1e-9)


def test_bruker_aldri_antall_fra_etter_beslutningsdatoen():
    md = make_md()
    # dagen før emisjonen er antallet fortsatt 10 mill., selv om Yahoo kjenner det nye antallet
    assert shares_at(md, "X", ISSUE - pd.Timedelta(days=1)) == pytest.approx(10e6)
    # før første observasjon finnes det ikke noe antall
    assert np.isnan(shares_at(md, "X", pd.Timestamp("2017-01-09")))


def test_dagens_antall_ville_gitt_feil_markedsverdi():
    # kontroll av selve feilen som er rettet: dagens antall × justert kurs før spleisen
    md = make_md()
    today = shares_at(md, "X", DATES[-1])
    assert 200.0 * today == pytest.approx(10e9)
    assert caps(md, "2018-03-01")[0]["X"] == pytest.approx(2e9)


def test_reserve_for_manglende_og_urimelig_antall():
    absurd = yahoo_shares([("2016-12-01", 10**15)])
    md = make_md({"NY": absurd})
    mcap, fallback, src = caps(md, "2018-03-01")
    assert "NY" in fallback
    tickers = list(md.close.columns)
    adv = adv_mnok(md, tickers)
    # reserven bruker medianen av markedsverdi/omsetning uten den avviste aksjen
    ok = [t for t in tickers if t != "NY"]
    ratio = (mcap[ok] / adv[ok]).median()
    assert mcap["NY"] == pytest.approx(adv["NY"] * ratio)
    assert mcap["NY"] < 1e12

    md = make_md({"NY": pd.Series(dtype="int64")})
    mcap, fallback, _ = caps(md, "2018-03-01")
    assert "NY" in fallback and np.isfinite(mcap["NY"])


def test_mellomlager_henter_ikke_paa_nytt(tmp_path):
    calls = []

    def fake_fetch(t, start):
        calls.append(t)
        return clean_shares(yahoo_shares([("2018-01-02", 5), ("2018-01-03", 5), ("2018-02-01", 7)]))

    path = tmp_path / "aksjer_historikk.json"
    first = fetch_shares_history(["A", "B"], path, "2011-01-01", fetch=fake_fetch)
    assert calls == ["A", "B"]
    assert json.loads(path.read_text())["A"]["aksjer"]["2018-02-01"] == 7
    second = fetch_shares_history(["A", "B"], path, "2011-01-01", fetch=fake_fetch)
    assert calls == ["A", "B"]          # ingen ny henting samme dag
    pd.testing.assert_series_equal(first["A"], second["A"])
